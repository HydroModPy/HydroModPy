"""The MODFLOW 6 groundwater flow solver.

MODFLOW 6 solves, by control volumes on a layered mesh of polygons (DISV),

    div(K sat grad h) + q = Ss sat dh/dt + Sy d(sat)/dt

with h the head (m), K the conductivity tensor (m/s), sat the saturated fraction of the
cell, Ss (1/m) and Sy (-) the storage, and q the recharge, wells, drains, fixed heads, lakes
and reaches (m3/s per m3 of aquifer). This file writes these terms from the `Model`, which is
in SI already, runs the program and hands its results over.

Each term is a package, a text file of its own. One function writes each, in this order:

    TDIS, ATS       the periods and the time steps                     write_time
    IMS             the solution of the linear system                  write_matrix_solver
    DISV            the mesh, the layers and the active cells          disv_arguments
    IC              the head the run starts from                       start_head
    NPF             K, its tensor, and how water crosses a face        write_conductivity
    STO             Ss and Sy                                          write_storage
    RCHA, EVTA      the recharge and the uptake from the water table   write_recharge, write_evaporation
    CHD, DRN        the fixed heads and the drains                     write_fixed_heads, write_drains
    WEL, HFB        the wells and the walls                            write_wells, write_barriers
    LAK, SFR, MVR   the lakes, the reaches, the water they exchange    `_mf6_lak_sfr.py`
    OC              what the run saves                                 write_outputs

`assemble` calls them, `build` adds the start state and writes the files, `run` plays the
program, `read` puts the results in the store. `rerun`, the last section, changes a few numbers
of a run already played; a reader who wants the physics can leave it out.

Two options change the scheme. Newton-Raphson (the default) weights the conductance by the
upstream saturation, so a cell can dry and rewet. XT3D computes the full gradient at each
face; a tilted tensor needs it, and so does a mesh of triangles, whose faces are not
perpendicular to the line between two centres.

Two numbers written here are not the ones of the Model, both in the first layer. Its top is
raised so that Newton gives the right flow on a slope, `computational_top` says why. With
several layers its K33 is raised as much, so that the vertical flow does not change, except for
a tilted tensor, see `vertical_conductivity`.

Counting starts at 0 here as in the Model. flopy adds 1 when it writes the files.
References: Langevin et al. (2017), USGS TM 6-A55; Provost et al. (2017), TM 6-A56 for XT3D.
"""

from __future__ import annotations

import dataclasses
import hashlib
import os
import re
import shutil
import threading
import warnings
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Literal

import numpy as np
from pydantic import Field

from hydromodpy.call import Call, check_stop
from hydromodpy.errors import SolverError
from hydromodpy.mesh.quality import NONORTHOGONALITY_LIMIT_DEG, nonorthogonality_summary
from hydromodpy.model import Model, changed
from hydromodpy.model import column as columns
from hydromodpy.model.boundaries import Drain, FixedHead, merge_fixed_heads
from hydromodpy.model.column import layered_column
from hydromodpy.model.descent import catchment_cells
from hydromodpy.model.initial import (
    CyclicStart,
    HeadRule,
    PriorState,
    SolvedState,
    SteadyStart,
    cycles_settled,
    first_period,
    restart_heads,
    restart_reaches,
    start_heads,
    steady_forcing,
)
from hydromodpy.model.properties import k33_of
from hydromodpy.options import Options as OptionsBase
from hydromodpy.platform import WINDOWS_PATH_LIMIT, bin_dir, binary_name
from hydromodpy.solvers import (
    LABEL_FIELDS,
    Sim,
    StepView,
    bring,
    execute,
    time_limit,
    work_folder,
)
from hydromodpy.solvers import _mf6_lak_sfr as lak_sfr
from hydromodpy.solvers import _mf6_read as out
from hydromodpy.solvers import _mf6_run as runner
from hydromodpy.solvers import forcing as forcing_mod
from hydromodpy.solvers.transport import Duration
from hydromodpy.store import mask_sentinels
from hydromodpy.time import lengths

KIND = "flow"
REQUIRES = ()
SUPPORTS = frozenset(
    {
        "west",
        "east",
        "north",
        "south",
        "ocean",
        "drain",
        "lake",
        "sfr",
        "skip_depressions",
        "drain_band_depth",
        "drain_bed_thickness",
        "drain_floor",
        "drain_cells",
        "head_rule",
        "start_level",
        "steady_start",
        "cyclic_start",
        "prior_state",
        "recharge",
        "wells",
        "etp",
        "flow_barriers",
        "cutoff_wall",
        "soil",
        "k_tensor",
        "properties",
        "layers",
        "pass_through",
    }
)
MESHES = frozenset({"regular", "triangle", "voronoi"})
COLUMN = layered_column
MODEL_NAME = "model"
"""Name of the flow model in the files of MODFLOW 6, 16 letters at most."""
MUTABLE = frozenset({"K", "K33", "K22", "angles", "Sy", "Ss", "boundaries", "recharge"})
"""Model fields `rerun` can rewrite in place. NPF and STO carry the properties, DRN the
`boundaries` (only when they differ by nothing but the conductance of the drains), RCHA the
`recharge` (only when its shape and form did not change); `rerun` refuses any other form
of these two fields and `solve` builds."""
WRITES = (
    "head",
    "water_table_altitude",
    "connection_flow",
    "connection_cells",
    "budget_recharge",
    "budget_evapotranspiration",
    "budget_drain",
    "budget_drain_to_mover",
    "budget_well",
    "budget_lake",
    "budget_stream",
    "budget_constant_head",
    "constant_head_stream",
    "budget_storage_elastic",
    "budget_storage_yield",
    "hydraulic_conductivity",
    "hydraulic_conductivity_k22",
    "hydraulic_conductivity_k33",
    "specific_yield",
    "specific_storage",
    "budgets",
    "mass_balance",
    "checks",
    "timeseries",
    "stream_reaches",
)

BINARIES = ("mf6", "libmf6")
FORCINGS = forcing_mod.FORCING_NAMES
"""What a function may change at each step of a run, see `solvers/forcing.py`."""

THICKNESS_TOLERANCE_M = 1.0e-3
"""Cells whose thicknesses differ by less than 1 mm have the same thickness."""

ATS_GROWTH = 1.0
"""The adaptive step never grows over the declared step, it only cuts a step that fails."""
ATS_CUT = 5.0
"""Factor that cuts a time step that did not converge."""

WELL_FLOW_REDUCE = 0.1
"""Fraction of the cell thickness under which MODFLOW 6 starts to reduce a pumping rate."""

START_CLOSURE_M = 1.0e-3
START_MAX_ITERATIONS = 1000
"""Closure and iterations of the run that only gives a start state: 1 mm is enough there."""

ANISOTROPY_RTOL = 1.0e-6
ALIGNED_WITHIN_DEG = 1.0e-6
"""Differences under which K22 equals K, and an angle is along the axes of the grid."""

SKEW_SHARE = 0.05
"""Share of the faces crossed at more than 30 degrees from the normal above which the flux
between two centres is no longer consistent and XT3D is switched on. It is also switched on
when the 95th percentile of the angle goes over `NONORTHOGONALITY_LIMIT_DEG`."""

FLOAT_DECIMALS = 15
FLOAT_WIDTH = 24
"""Digits of a number in the input files. flopy writes 9 digits by default, which moves a
vertex by up to 5 mm in Lambert-93 (northings near 6.8e6 m); 16 digits are exact to 1e-15."""

STRUCTURE_LOCK = threading.Lock()
"""flopy fills a shared description of the packages at its first use, without a lock."""

# --- the options ------------------------------------------------------------------------------


class Options(OptionsBase):
    """[solver] with name = "modflow6": the MODFLOW 6 flow solver, flat.

    The words are the ones of the MODFLOW 6 input files, lower case: the IMS package reads
    `outer_dvclose`, `inner_maximum`, `linear_acceleration`, ..., the GWF one `newton`, the
    NPF one `xt3d`, `rewet`, the ATS utility `ats`, the OC one saves every step or the last
    one. `time_limit` bounds one solve; the clock of the call bounds the whole run.
    """

    name: Literal["modflow6"] = "modflow6"
    runner: Literal["api", "subprocess"] = Field(
        "api", description='Run libmf6 in a process of its own ("api") or the mf6 program.'
    )
    every_step: bool = Field(False, description="Save every time step, not one value per period.")
    profile: bool = Field(False, description="Write the timing profile in the listing.")
    save_specific_discharge: bool = Field(True, description="NPF saves the specific discharge.")
    save_saturation: bool = Field(True, description="NPF saves the saturated fraction.")
    complexity: Literal["simple", "moderate", "complex"] = Field(
        "complex", description="Preset of the linear solver (IMS)."
    )
    outer_dvclose: float = Field(1e-4, gt=0, description="Outer head closure, m.")
    inner_dvclose: float = Field(1e-4, gt=0, description="Inner head closure, m.")
    outer_maximum: int = Field(500, gt=0, description="Outer iterations of one step.")
    inner_maximum: int = Field(500, gt=0, description="Inner iterations of one outer one.")
    inner_rclose: float | None = Field(None, gt=0, description="Inner flow closure, m3/s.")
    backtracking_number: int | None = Field(None, ge=0, description="IMS backtracking steps.")
    linear_acceleration: Literal["cg", "bicgstab"] | None = Field(
        None, description="IMS linear acceleration."
    )
    preconditioner_levels: int | None = Field(None, gt=0, description="IMS preconditioner levels.")
    preconditioner_drop_tolerance: float | None = Field(
        None, ge=0, description="IMS drop tolerance."
    )
    reordering_method: Literal["none", "rcm", "md"] = Field("none", description="IMS reordering.")
    under_relaxation: Literal["none", "simple", "cooley", "dbd"] | None = Field(
        None, description="IMS under-relaxation."
    )
    newton: bool = Field(True, description="Newton-Raphson, so a cell can dry and rewet.")
    newton_under_relaxation: bool = Field(True, description="Under-relax the Newton update.")
    rewet: bool | None = Field(None, description="NPF rewetting of dry cells, without Newton.")
    rewet_wetfct: float = Field(0.1, gt=0, description="NPF WETFCT.")
    rewet_iwetit: int = Field(1, gt=0, description="NPF IWETIT.")
    rewet_ihdwet: int = Field(0, description="NPF IHDWET.")
    rewet_wetdry: float = Field(0.1, gt=0, description="NPF WETDRY.")
    xt3d: bool | None = Field(None, description="Full gradient at each face (NPF XT3D).")
    ats: bool = Field(False, description="Adaptive time step (ATS).")
    ats_dtmin: float = Field(60.0, gt=0, description="Least adaptive step, s.")
    lak_forcing_mode: Literal["auto", "inline", "ts6"] = Field(
        "auto", description="LAK and SFR forcings: inline rows or TS6 files."
    )
    lak_implicit: bool = Field(
        False,
        description="Solve the lake stages in the matrix of the heads (LAK IMPLICIT), not by turns.",
    )
    ts6_min_periods: int = Field(120, gt=0, description="Periods above which auto writes TS6.")
    time_limit: Duration | None = Field(
        None, gt=0, description='Solve time limit, e.g. "2 h"; never above the seconds of the call.'
    )


# --- time and linear system (TDIS, ATS, IMS) --------------------------------------------------


def write_time(sim, model: Model, options: Options) -> None:
    """TDIS: the length of each period in s, its number of steps and how they grow. ATS, when
    asked: the step that fails is cut."""
    import flopy

    time, seconds = model.time, lengths(model.time)
    tdis = flopy.mf6.ModflowTdis(
        sim,
        nper=seconds.size,
        perioddata=list(
            zip(seconds.tolist(), time.nstp.tolist(), time.tsmult.tolist(), strict=True)
        ),
        time_units="seconds",
        start_date_time=str(time.start.astype("datetime64[s]")) if time.dated else None,
    )
    if options.ats and (rows := ats_perioddata(seconds, time.nstp, time.steady, options.ats_dtmin)):
        flopy.mf6.ModflowUtlats(tdis, maxats=len(rows), perioddata=rows)


def ats_perioddata(
    perlen: np.ndarray, nstp: np.ndarray, steady: np.ndarray, dtmin_s: float
) -> list[tuple[int, float, float, float, float, float]]:
    """The adaptive time step of each transient period: a step that fails is cut and retried.

    Rows are (period, first step, least step, longest step, growth, cut), steps in s.
    """
    step = np.asarray(perlen, dtype=float) / np.asarray(nstp, dtype=float)
    return [
        (i, float(step[i]), float(dtmin_s), float(step[i]), ATS_GROWTH, ATS_CUT)
        for i in np.flatnonzero(~np.asarray(steady, dtype=bool)).tolist()
    ]


def write_matrix_solver(sim, options: Options, name: str, xt3d: bool):
    """IMS: the closures, in m of head, and the iterations of the linear system. Returns it."""
    import flopy

    return flopy.mf6.ModflowIms(
        sim,
        print_option="NONE",
        complexity=ims_complexity(options, xt3d),
        outer_dvclose=options.outer_dvclose,
        inner_dvclose=options.inner_dvclose,
        outer_maximum=options.outer_maximum,
        inner_maximum=options.inner_maximum,
        filename=f"{name}_gwf.ims",
        pname="IMS_GWF",
        csv_outer_output_filerecord=[f"{name}_gwf.ims.outer.csv"],
        **ims_options(options),
    )


def ims_complexity(options: Options, xt3d: bool) -> str:
    """The preset of the linear solver, in the case MODFLOW 6 writes. SIMPLE is raised for the
    matrices it cannot solve."""
    if options.complexity != "simple":
        return options.complexity.upper()
    if xt3d:
        return "COMPLEX"
    return "MODERATE" if options.newton else "SIMPLE"


def ims_options(options: Options) -> dict:
    """The settings of the linear solver the user wrote, in the case MODFLOW 6 writes; the
    preset gives the others."""
    chosen = {
        "backtracking_number": options.backtracking_number,
        "linear_acceleration": options.linear_acceleration.upper()
        if options.linear_acceleration
        else None,
        "preconditioner_levels": options.preconditioner_levels,
        "preconditioner_drop_tolerance": options.preconditioner_drop_tolerance,
        "under_relaxation": options.under_relaxation.upper() if options.under_relaxation else None,
    }
    if options.inner_rclose is not None:
        chosen["rcloserecord"] = [(options.inner_rclose, "")]
    if options.reordering_method != "none":
        chosen["reordering_method"] = options.reordering_method
    return {name: value for name, value in chosen.items() if value is not None}


# --- the mesh, and its raised top (DISV) ------------------------------------------------------


def disv_arguments(model: Model) -> dict:
    """The arguments of the DISV package: the mesh, the layers and the active cells."""
    column = model.column
    nlay, n = column.botm.shape
    vertices, cell2d = disv_geometry(model)
    return {
        "nlay": nlay,
        "nvert": len(vertices),
        "vertices": vertices,
        "ncpl": n,
        "cell2d": cell2d,
        "top": computational_top(column.top, column.botm[0], raised_cells(model)),
        "botm": np.asarray(column.botm, dtype=float),
        "idomain": np.asarray(column.idomain, dtype=int),
        "length_units": "METERS",
    }


def disv_geometry(model: Model) -> tuple[list, list]:
    """The vertices and the cells of the mesh, as rows of the DISV package.

    The centre of a Voronoi cell is its seed, because the line between two seeds is
    perpendicular to their face. The centre of any other cell is the mean of its nodes.
    """
    grid = model.grid
    points = np.asarray(grid.vertices, dtype=float)
    cells = [oriented(cell, points) for cell in grid.cells]
    seeds = grid.engine == "voronoi"
    centres = grid.centres if seeds else [points[nodes].mean(axis=0) for nodes in cells]
    return (
        [[i, float(x), float(y)] for i, (x, y) in enumerate(points)],
        [
            [i, float(x), float(y), len(nodes), *nodes]
            for i, (nodes, (x, y)) in enumerate(zip(cells, centres, strict=True))
        ],
    )


def oriented(nodes: np.ndarray, vertices: np.ndarray) -> list[int]:
    """The nodes of a cell clockwise, as DISV wants them, without the -1 that pad the row."""
    nodes = np.asarray(nodes, dtype=np.int64)
    nodes = nodes[nodes >= 0]
    x, y = vertices[nodes].T
    counterclockwise = np.dot(x, np.roll(y, -1)) > np.dot(y, np.roll(x, -1))
    return [int(nodes[0]), *nodes[:0:-1].tolist()] if counterclockwise else nodes.tolist()


def computational_top(ground: np.ndarray, bottom: np.ndarray, raised: np.ndarray) -> np.ndarray:
    """The top of the first layer given to MODFLOW 6, raised so that every cell is as thick, m.

    With Newton the transmissivity of a face is the saturated fraction of the upstream cell
    times the mean thickness of the two cells. On a slope where the thickness varies, this
    is not the water depth. With one thickness D for all, sat * D is exactly the water depth.
    The added volume is over the ground: it holds water only where a head goes over the ground,
    which the drains prevent where there are some. `vertical_conductivity` takes the added length
    back out of the vertical flow.
    """
    top = np.array(ground, dtype=float)
    if raised.any():
        thickness = ground[raised] - bottom[raised]
        missing = thickness.max() - thickness
        top[raised] += np.where(missing < THICKNESS_TOLERANCE_M, 0.0, missing)
    return top


def raised_cells(model: Model) -> np.ndarray:
    """The cells of the first layer whose top may be raised: active, and not under a lake."""
    raised = columns.top_active_layer(model.column.idomain) == 0
    if model.descent is not None:
        raised &= np.asarray(model.descent.lake_of) < 0
    return raised


def raised_ratio(model: Model) -> np.ndarray:
    """The thickness of each first cell under the computational top over its real one, (n,)."""
    column, raised = model.column, raised_cells(model)
    ground, bottom = np.asarray(column.top, dtype=float), np.asarray(column.botm[0], dtype=float)
    top = computational_top(ground, bottom, raised)
    ratio = np.ones(ground.size)
    ratio[raised] = (top - bottom)[raised] / (ground - bottom)[raised]
    return ratio


# --- conductivity and storage (NPF, STO) ------------------------------------------------------


def write_conductivity(gwf, model: Model, options: Options, xt3d: bool) -> None:
    """NPF: K in m/s, on layers that can all drain, and how the water crosses a face."""
    import flopy

    flopy.mf6.ModflowGwfnpf(
        gwf,
        icelltype=[1] * model.column.botm.shape[0],  # every layer can drain
        k=np.asarray(model.K, dtype=float),
        k33=vertical_conductivity(model),
        **k_tensor_kwargs(model),
        **rewet_kwargs(model, options),
        xt3doptions=["XT3D"] if xt3d else None,
        save_specific_discharge=options.save_specific_discharge,
        save_saturation=options.save_saturation,
    )


def vertical_conductivity(model: Model) -> np.ndarray:
    """The K33 written to NPF, (nlay, n) m/s: it cancels the raised top in the vertical flow.

    MODFLOW 6 takes the resistance between the centres of two layers from the thicknesses
    b1 and b2 of the grid it reads,

        A / C = b1 / (2 K33_1) + b2 / (2 K33_2).

    The computational top makes b1 longer than the real thickness of the first layer. K33_1
    times the ratio of the two thicknesses gives back the resistance of the real layer, with
    XT3D as with the standard conductance. A tilted tensor keeps its K33: XT3D also takes the
    lateral flow from it there, and no factor on K33 alone is right for both.
    """
    k33 = k33_of(np.asarray(model.K, dtype=float), model.K33, model.K_over_Kv)
    if k33.shape[0] == 1 or tensor_is_tilted(model):
        return k33
    k33 = np.array(k33, dtype=float)
    k33[0] *= raised_ratio(model)
    return k33


def k_tensor_kwargs(model: Model) -> dict[str, np.ndarray]:
    """K22 and the angles of the conductivity tensor, when the model has them."""
    kw = out.tensor_angles(model)
    if model.K22 is not None:
        kw["k22"] = np.asarray(model.K22, dtype=float)
    return kw


def rewet_kwargs(model: Model, options: Options) -> dict:
    """The rewetting of dry cells, for the scheme without Newton."""
    if not options.rewet:
        return {}
    if options.newton:
        raise SolverError(
            "Newton already lets a dry cell rewet, set newton = false to use rewet",
            code="E405",
        )
    record = ["WETFCT", options.rewet_wetfct, "IWETIT", options.rewet_iwetit]
    record += ["IHDWET", options.rewet_ihdwet]
    active = np.asarray(model.column.idomain) > 0
    return {"rewet_record": record, "wetdry": np.where(active, options.rewet_wetdry, 0.0)}


def xt3d_enabled(model: Model, options: Options) -> bool:
    """Whether the flow between two cells takes the full gradient (XT3D).

    The option of the user wins. Else it is on for a K tensor that needs it, for triangles,
    and for a mesh whose lines between centres cross the faces far from the right angle.
    """
    if options.xt3d is not None:
        return options.xt3d
    if tensor_needs_xt3d(model):
        return True
    if model.grid.shape is not None:
        return False
    if model.grid.engine == "triangle":
        return True
    skew = nonorthogonality_summary(model.grid, centres=model.grid.centres)
    return skew["frac_gt_30"] > SKEW_SHARE or skew["p95"] > NONORTHOGONALITY_LIMIT_DEG


def tensor_needs_xt3d(model: Model) -> bool:
    """Whether the K tensor is tilted, or anisotropic off the faces of the cells.

    MODFLOW 6 reads angle2 and angle3 only under XT3D, and the flux between two cells drops
    the cross terms of a tensor turned in the plane.
    """
    if tensor_is_tilted(model):
        return True
    angles = model.angles or {}
    rows_and_columns = model.grid.shape is not None
    if model.K22 is not None:
        anisotropic = ~np.isclose(model.K22, model.K, rtol=ANISOTROPY_RTOL, atol=0.0)
        if rows_and_columns:
            turned = np.remainder(angles.get("angle1", 0.0), 90.0)
            anisotropic &= np.minimum(turned, 90.0 - turned) > ALIGNED_WITHIN_DEG
        return bool(anisotropic.any())
    return False


def tensor_is_tilted(model: Model) -> bool:
    """Whether a main axis of the K tensor leaves the horizontal (angle2 or angle3)."""
    angles = model.angles or {}
    return any(np.any(angles[name] != 0.0) for name in ("angle2", "angle3") if name in angles)


def warn_of_a_wrong_tensor(model: Model, xt3d: bool) -> None:
    """Warn of the two cases where MODFLOW 6 gives a K tensor a flow that is off."""
    if not xt3d and tensor_needs_xt3d(model):
        warnings.warn(
            "xt3d = false with a K tensor that is tilted or off the cell faces: the "
            "heads are off by a share of the drawdown that refinement does not reduce, remove "
            "the option",
            UserWarning,
            stacklevel=3,
        )
    ratio = raised_ratio(model).max()
    if tensor_is_tilted(model) and model.column.botm.shape[0] > 1 and ratio > 1.0:
        warnings.warn(
            "the K tensor is tilted and the thickness of the first layer varies: MODFLOW 6 reads "
            f"this layer up to {ratio:.2g} times too thick, so the vertical head differences are "
            "too large (at 20 degrees, 8 % of the head rise for a ratio of 3 and 20 % for 7); give "
            "the first layer one thickness",
            UserWarning,
            stacklevel=3,
        )


def write_storage(gwf, model: Model) -> None:
    """STO: Ss in 1/m under the water table, Sy at the water table, none in a steady period."""
    import flopy

    steady = np.asarray(model.time.steady, dtype=bool)
    changes = changing_periods(steady[:, None])
    flopy.mf6.ModflowGwfsto(
        gwf,
        sy=np.asarray(model.Sy, dtype=float),
        ss=np.asarray(model.Ss, dtype=float),
        iconvert=[1] * model.column.botm.shape[0],
        steady_state={kper: True for kper in changes if steady[kper]},
        transient={kper: True for kper in changes if not steady[kper]},
    )


# --- recharge and evaporation (RCHA, EVTA) ----------------------------------------------------


def write_recharge(gwf, model: Model) -> None:
    """RCHA: the recharge of each cell, m/s."""
    import flopy

    flopy.mf6.ModflowGwfrcha(
        gwf,
        recharge={0: 0.0} if model.recharge is None else areal_rates(model.recharge),
        pname="RCHA",
        irch=recharged_layer(model.column.idomain),
    )


def write_evaporation(gwf, model: Model) -> None:
    """EVTA: the uptake falls linearly from its rate at the surface to zero at `depth`."""
    import flopy

    evaporation = model.evaporation
    if evaporation is None:
        return
    flopy.mf6.ModflowGwfevta(
        gwf,
        surface=np.asarray(evaporation.surface, dtype=float),
        depth=float(evaporation.depth),
        rate=areal_rates(evaporation.rate),
        pname="EVTA",
        ievt=recharged_layer(model.column.idomain),
    )


def areal_rates(rates: np.ndarray) -> dict[int, float | np.ndarray]:
    """A rate per cell (nper, n) in m/s by period, one number when it is the same everywhere."""
    rates = np.asarray(rates, dtype=float)
    return {
        kper: float(rates[kper, 0]) if np.ptp(rates[kper]) == 0.0 else rates[kper]
        for kper in changing_periods(rates)
    }


def changing_periods(series: np.ndarray) -> list[int]:
    """The first period, and each period whose values differ from the period before.

    MODFLOW 6 keeps the last values it read, so the other periods are not written.
    """
    series = np.atleast_2d(series)
    return [0, *(1 + np.flatnonzero((series[1:] != series[:-1]).any(axis=1))).tolist()]


def recharged_layer(idomain: np.ndarray) -> np.ndarray | None:
    """The layer that takes the recharge of each column, None to let MODFLOW 6 find it.

    MODFLOW 6 looks under the inactive cells by itself, but it stops on a pass-through cell (idomain < 0,
    a layer of zero thickness), which holds no water.
    """
    if not (np.asarray(idomain) < 0).any():
        return None
    return np.maximum(columns.top_active_layer(idomain), 0)


# --- fixed heads and drains (CHD, DRN) --------------------------------------------------------


def write_fixed_heads(gwf, model: Model, rows: list[FixedHead]) -> None:
    """CHD: one head per cell and period, m. `merge_fixed_heads` says who wins on a shared cell."""
    import flopy

    merged = merge_fixed_heads(tuple(rows), int(model.time.ends.size))
    if merged is None or merged.layers.size == 0:
        return
    where = list(zip(merged.layers.tolist(), merged.cells.tolist(), strict=True))
    flopy.mf6.ModflowGwfchd(
        gwf,
        stress_period_data={
            kper: [[*cell, h] for cell, h in zip(where, merged.head[kper].tolist(), strict=True)]
            for kper in changing_periods(merged.head)
        },
    )


def write_drains(gwf, model: Model, rows: list[Drain]) -> None:
    """DRN: outflow = conductance * (head - elevation) while the head is above, m3/s.

    `mover` lets the drained water go to a lake or a reach.
    """
    import flopy

    moved = any(transfer.from_kind == "drain" for transfer in model.transfers)
    flopy.mf6.ModflowGwfdrn(
        gwf,
        pname="DRN",
        stress_period_data=drain_period_data(model, rows),
        mover=True if moved else None,
    )


def drain_period_data(model: Model, rows: list[Drain]) -> dict[int, list]:
    """The DRN rows of each period: layer, cell, elevation and conductance of every row.

    Every row of the Model is written, in its order: a mover names a drain by its row.
    """
    periods = {id(d): np.array([0]) if d.periods is None else np.asarray(d.periods) for d in rows}
    data = {}
    for kper in np.unique(np.concatenate(list(periods.values()))).tolist():
        data[kper] = []
        for drain in rows:
            known = np.searchsorted(periods[id(drain)], kper, side="right") - 1
            conductance = np.atleast_2d(drain.conductance)[known]
            data[kper] += [
                [int(layer), int(cell), float(elevation), float(c)]
                for layer, cell, elevation, c in zip(
                    drain.layers, drain.cells, drain.elevation, conductance, strict=True
                )
            ]
    return data


BOUNDARY_PACKAGES = {FixedHead: write_fixed_heads, Drain: write_drains}
"""Class of a boundary of the Model -> the function `(gwf, model, rows)` that writes its package."""
BOUNDARY_TYPES = BOUNDARY_PACKAGES
"""The boundaries this solver reads: the ones that have a writer."""


# --- wells and walls (WEL, HFB) ---------------------------------------------------------------


def write_wells(gwf, model: Model, options: Options, top: np.ndarray) -> None:
    """WEL: a rate per well and period, m3/s, negative when it pumps."""
    import flopy

    wells = model.wells
    if not wells:
        return
    rates = np.array([well.rate for well in wells], dtype=float).T
    where = [[int(well.layer), int(well.cell)] for well in wells]
    column = model.column
    flopy.mf6.ModflowGwfwel(
        gwf,
        stress_period_data={
            kper: [[*cell, float(q)] for cell, q in zip(where, rates[kper], strict=True)]
            for kper in changing_periods(rates)
        },
        auto_flow_reduce=(
            well_flow_reduce_fraction(wells, column.top, top, column.botm[0])
            if options.newton
            else None
        ),
    )


def well_flow_reduce_fraction(
    wells, ground: np.ndarray, top: np.ndarray, bottom: np.ndarray
) -> float:
    """The AUTO_FLOW_REDUCE that starts at a tenth of the real thickness of the first layer.

    MODFLOW 6 counts the fraction on the raised top. There is one value for all the wells, so
    the most raised cell gives it.
    """
    cells = [int(well.cell) for well in wells if int(well.layer) == 0]
    real = (ground[cells] - bottom[cells]) / (top[cells] - bottom[cells])
    return WELL_FLOW_REDUCE * float(np.min(real, initial=1.0))


def write_barriers(gwf, model: Model) -> None:
    """HFB: the conductance per unit area `hydchr` (1/s) of each face a wall crosses."""
    import flopy

    rows = [
        [(int(layer), int(a)), (int(layer), int(b)), float(hydchr)]
        for wall in model.barriers
        for a, b, layer, hydchr in zip(
            wall.cell_a, wall.cell_b, wall.layer, wall.hydchr, strict=True
        )
    ]
    if rows:
        flopy.mf6.ModflowGwfhfb(gwf, pname="HFB", maxhfb=len(rows), stress_period_data={0: rows})


# --- the whole simulation ---------------------------------------------------------------------


def assemble(
    model: Model, options: Options, call: Call, folder: Path, name: str, heads_only: bool = False
) -> Sim:
    """The flopy simulation of a Model, in memory. `heads_only` saves the heads and no flow.

    The packages are written in the order of the list at the head of the file. The Sim keeps in
    `sim.native` what the other functions need:

    - `name`, `sim_name`: the name of the run, and its form of 16 characters that MODFLOW 6 takes
    - `flopy`, `gwf`, `ic`: the flopy simulation, its flow model and its initial condition
    - `lak_sfr`: what `_mf6_lak_sfr.add_packages` noted of the lakes and the reaches
    - `written`: whether the input files are on the disk
    - `cyclic_spinup`: `settled`, `cycles` and `max_head_diff_m`, when a cyclic start ran
    - after `run`, `heads` (T, nlay, n) in m, `times` (T,) in s, `stamps` the (kstp, kper) of each
      from 0, and `means` the `PeriodMeans` of the flows (`_mf6_read.mean_of` opens one)
    - `spent`: True once a `rerun` took the flopy objects, see there
    """
    import flopy
    from flopy.mf6.data.mfstructure import MFStructure

    if model.K is None or not np.all(np.isfinite(model.K)):
        raise SolverError("modflow6 reads K on every cell, set [model.K]", code="E405")
    if model.grid.engine == "catchment":
        raise SolverError(
            "modflow6 needs a mesh of several cells, not catchment; use linear_reservoir",
            code="E407",
        )
    sim_name = safe_name(name)
    if options.runner == "subprocess" and lak_sfr.lake_bands(model):
        raise SolverError(
            "exposed_band_runoff sets the lake runoff at each step, which the mf6 program cannot "
            'do; use runner = "api" or set exposed_band_runoff = false',
            code="E407",
        )
    if options.lak_implicit and model.lakes:
        refuse_implicit_lakes(model, options)
    folder.mkdir(parents=True, exist_ok=True)
    with STRUCTURE_LOCK:
        MFStructure()
    sim = flopy.mf6.MFSimulation(
        sim_name=sim_name,
        sim_ws=str(folder),
        exe_name=str(bin_dir() / binary_name("mf6")),
        profile_option="DETAIL" if options.profile else None,
    )
    write_all_digits(sim)

    write_time(sim, model, options)
    xt3d = xt3d_enabled(model, options)
    warn_of_a_wrong_tensor(model, xt3d)
    ims = write_matrix_solver(sim, options, sim_name, xt3d)
    newton = ["NEWTON", "UNDER_RELAXATION"] if options.newton_under_relaxation else ["NEWTON"]
    gwf = flopy.mf6.ModflowGwf(
        sim,
        modelname=sim_name,
        save_flows=True,
        print_input=False,
        print_flows=False,
        newtonoptions=newton if options.newton else None,
    )
    sim.register_ims_package(ims, [gwf.name])

    mesh = disv_arguments(model)
    flopy.mf6.ModflowGwfdisv(gwf, **mesh)
    ic = flopy.mf6.ModflowGwfic(gwf, strt=start_head(model))
    write_conductivity(gwf, model, options, xt3d)
    write_storage(gwf, model)
    write_recharge(gwf, model)
    write_evaporation(gwf, model)
    for boundary, writer in BOUNDARY_PACKAGES.items():
        if rows := [b for b in model.boundaries if isinstance(b, boundary)]:
            writer(gwf, model, rows)
    write_wells(gwf, model, options, mesh["top"])
    write_barriers(gwf, model)
    lakes_and_reaches = lak_sfr.add_packages(gwf, model, name, options)

    write_outputs(gwf, options, name, heads_only)
    native = {
        "name": name,
        "sim_name": sim_name,
        "flopy": sim,
        "gwf": gwf,
        "ic": ic,
        "lak_sfr": lakes_and_reaches,
        "written": False,
    }
    return Sim(model, options, call, solver=__name__, native=native, folder=folder)


def write_outputs(gwf, options: Options, name: str, heads_only: bool) -> None:
    """OC: the heads of the last step of each period, or of every step. libmf6 hands the flows
    over in memory, so only the mf6 program writes them."""
    import flopy

    save = [("HEAD", "ALL" if options.every_step and not heads_only else "LAST")]
    if options.runner == "subprocess" and not heads_only:
        save.append(("BUDGET", "ALL"))
    flopy.mf6.ModflowGwfoc(
        gwf,
        head_filerecord=f"{name}.hds",
        budget_filerecord=f"{name}.cbc" if len(save) > 1 else None,
        saverecord=save,
        printrecord=[("BUDGET", "ALL")],
    )


def start_head(model: Model) -> np.ndarray:
    """The head the run starts from, (nlay, n) m."""
    initial, column = model.initial, model.column
    if isinstance(initial, SolvedState):
        return np.asarray(initial.head, dtype=float).reshape(column.botm.shape)
    if isinstance(initial, PriorState):
        return restart_heads(initial.head, top=column.top, shape=column.botm.shape)
    return start_heads(initial, column.top, column.botm)


def refuse_implicit_lakes(model: Model, options: Options) -> None:
    """Refuse what MODFLOW 6 cannot solve with the option IMPLICIT of its LAK package.

    The matrix is not symmetric, so the conjugate gradient (CG) does not apply, and a lake
    without a connection to the aquifer has no equation.
    """
    cg = ims_complexity(options, xt3d=xt3d_enabled(model, options)) == "SIMPLE"
    if options.linear_acceleration == "cg" or (options.linear_acceleration is None and cg):
        raise SolverError(
            'lak_implicit makes the matrix asymmetric, set linear_acceleration = "bicgstab"',
            code="E405",
        )
    if alone := [lake.id for lake in model.lakes if lake.conn_cell.size == 0]:
        raise SolverError(
            f"lak_implicit needs a connection to the aquifer, lake {alone[0]} has none; "
            "remove lak_implicit",
            code="E405",
        )


def safe_name(name: str, max_len: int = 16) -> str:
    """Sanitize a MODFLOW 6 model name to lowercase <= `max_len` chars with a stable hash."""
    text = re.sub(r"\s+", "_", str(name).strip()).lower()
    if len(text) <= max_len:
        return text
    if max_len <= 6:
        return text[:max_len]
    digest = hashlib.sha1(str(name).encode("utf-8")).hexdigest()[:6]
    return f"{text[: max_len - 7]}_{digest}"


def write_all_digits(sim) -> None:
    """Make flopy write the numbers of a simulation without rounding them."""
    sim.simulation_data.float_precision = FLOAT_DECIMALS
    sim.simulation_data.float_characters = FLOAT_WIDTH


def write(sim: Sim) -> None:
    """Write the input files of MODFLOW 6 in the folder of the simulation."""
    refuse_long_paths(sim.native["flopy"])
    sim.native["flopy"].write_simulation(silent=True)
    sim.native["written"] = True


def refuse_long_paths(sim, *, windows: bool = os.name == "nt") -> None:
    """Refuse a path the Fortran runtime of Windows cannot open."""
    longest = max(workspace_paths(sim), key=len)
    if windows and len(longest) > WINDOWS_PATH_LIMIT:
        raise SolverError(
            f"the path {longest} has {len(longest)} characters and Windows opens "
            f"{WINDOWS_PATH_LIMIT}, move the project to a shorter folder",
            code="E406",
        )


def workspace_paths(sim) -> list[str]:
    """Every file MODFLOW 6 opens for a flopy simulation, inputs and outputs."""
    folder = Path(sim.simulation_data.mfpath.get_sim_path()).absolute()
    names = ["mfsim.nam", "mfsim.lst"]
    packages = list(sim.sim_package_list)
    for model in (sim.get_model(name) for name in sim.model_names):
        namefile = model.name_file.filename
        names += [namefile, str(Path(namefile).with_suffix(".lst"))]
        packages += model.packagelist
    for package in packages:
        names += [package.filename, f"{package.filename}.grb"]
        for block in package.blocks.values():
            for option, dataset in block.datasets.items():
                if option.endswith("filerecord") or option == "continuous":
                    rows = dataset.get_data()
                    names += [str(row if option == "continuous" else row[0]) for row in rows or ()]
    return [str(folder / name) for name in names]


# --- the start state --------------------------------------------------------------------------


def set_start_state(sim: Sim) -> None:
    """Compute the start state a transient run asks for, and put it in its packages."""
    start, native = sim.model.initial, sim.native
    if np.all(sim.model.time.steady):
        return  # a steady run does not depend on its start
    if isinstance(start, SteadyStart):
        start = steady_start(sim)
        native["ic"].strt.set_data(start.head)
    elif isinstance(start, CyclicStart):
        start = cyclic_start(sim)
        native["ic"].strt.set_data(start.head)
        if start.lake_stages:
            lak_sfr.apply_lake_stages(native["gwf"].get_package("LAK"), start.lake_stages)
    if lak_sfr.stores_water(sim.model):
        stages = reach_start(sim, start)
        lak_sfr.put_reach_stages(native["gwf"].get_package("SFR"), sim.model.rivers[0], stages)


def reach_start(sim: Sim, start) -> dict[str, float]:
    """The stage of each reach before the first transient step, by id, m.

    It is the one of the state the run starts from. The stages of the first period, held until
    nothing moves, serve in two cases: this period is steady and sets them, or the start is only
    a head (`top`, a depth) and says nothing of the channels.
    """
    restart_reaches(sim.model)
    stages = getattr(start, "reach_stages", None)
    if stages and not sim.model.time.steady[0]:
        return stages
    folder = sim.folder / "first_period"
    return out.final_reach_stages(
        solve_start(first_period(sim.model), sim.options, sim.call, folder)
    )


def steady_start(sim: Sim) -> SolvedState:
    """The steady head (nlay, n) and reach stages under the mean forcing of the run, m."""
    folder = sim.folder / "steady_start"
    done = solve_start(steady_forcing(sim.model), sim.options, sim.call, folder)
    return SolvedState(
        done.native["heads"][-1], "modflow6", reach_stages=out.final_reach_stages(done)
    )


def cyclic_start(sim: Sim) -> SolvedState:
    """The heads, lake and reach stages once the forcing of the run was repeated until they settle.

    Each cycle starts from the end of the one before. They have settled when no head and no
    stage moves by more than `tol_head_m` between the ends of two cycles.
    """
    strategy = sim.model.initial.strategy
    start = HeadRule("top")
    if strategy.first_cycle_from == "steady_state":
        start = steady_start(sim)
    head, stages, change = None, {}, np.inf
    for cycle in range(1, strategy.max_cycles + 1):
        check_stop(sim.call)
        before, stages_before = head, stages
        model = dataclasses.replace(sim.model, initial=start)
        done = solve_start(model, sim.options, sim.call, sim.folder / f"cycle{cycle}")
        head, stages = done.native["heads"][-1], out.final_lake_stages(done)
        settled = cycles_settled(
            before,
            head,
            tol_head_m=strategy.tol_head_m,
            previous_stages=stages_before,
            current_stages=stages,
        )
        if before is not None:
            change = float(np.max(np.abs(head - before)))
        if settled:
            break
        start = SolvedState(head=head, solver="modflow6", lake_stages=stages)
    else:
        warnings.warn(
            f"the cyclic start did not settle: the head still moves by {change:.3g} m after "
            f"{cycle} cycles, for a tolerance of {strategy.tol_head_m} m; raise model.initial.cycles.max",
            stacklevel=2,
        )
    sim.native["cyclic_spinup"] = {"settled": settled, "cycles": cycle, "max_head_diff_m": change}
    return SolvedState(head, "modflow6", stages, out.final_reach_stages(done))


def solve_start(model: Model, options: Options, call: Call, folder: Path) -> Sim:
    """Run a model only to get the head it ends with, with a loose closure.

    It starts far from the answer, so it takes Newton with under-relaxation, whatever the
    options of the run say, and it runs the mf6 program, which writes nothing but the heads.
    A lake with exposed-band runoff needs libmf6, which sets its runoff at each step. The reaches
    store no water here: what a channel holds is gone in hours, long before the heads settle.
    """
    rivers = tuple(dataclasses.replace(net, storage=False) for net in model.rivers)
    model = dataclasses.replace(model, rivers=rivers)
    start = options.model_copy(
        update={
            "outer_dvclose": max(options.outer_dvclose, START_CLOSURE_M),
            "inner_dvclose": max(options.inner_dvclose, START_CLOSURE_M),
            "outer_maximum": max(options.outer_maximum, START_MAX_ITERATIONS),
            "inner_maximum": max(options.inner_maximum, START_MAX_ITERATIONS),
            "newton": True,
            "newton_under_relaxation": True,
            "rewet": False,
            "ats": False,
            "linear_acceleration": "bicgstab",
        }
    )
    options = start
    sim = assemble(model, options, call, folder, folder.name, heads_only=True)
    write(sim)
    if bands := lak_sfr.lake_bands(model):
        for _ in runner.library_steps(
            folder,
            sim.native["sim_name"],
            model.column.botm.shape,
            call,
            time_limit(options, call),
            keep=frozenset(),
            bands=bands,
        ):
            pass
    else:
        exe = bin_dir() / binary_name("mf6")
        execute([exe], folder, call, time_limit(options, call), "MODFLOW 6")
    read_heads(sim)
    return sim


# --- the solver contract: build, run, read ----------------------------------------------------


def build(model: Model, options: Options, call: Call, upstream=()) -> Sim:
    """Write the simulation of a Model, after the runs its start state needs."""
    with work_folder(call, MODEL_NAME) as folder:
        sim = assemble(model, options, call, folder, MODEL_NAME)
        set_start_state(sim)
        write(sim)
    return sim


def run(sim: Sim, on_step=None, keep: frozenset[str] | None = None, forcing=None) -> Sim:
    """Run MODFLOW 6 and average its flows, period by period.

    `keep` names the flows to read, so a calibration trial pays only for what it scores; the
    heads are always there. `on_step` sees the head of each time step as it ends with
    libmf6, and the saved heads after the run with the mf6 program. `forcing` is a function
    that sets the forcings of each step from the state of the previous one
    (`solvers/forcing.py`); what it set is recorded in `applied_forcing.npz` of the work
    folder and `sim.applied_forcing` gives its path. The runs that find a steady or a cyclic
    start state are played without the function.
    """
    native, options, folder = sim.native, sim.options, sim.folder
    if not native["written"]:
        write(sim)
    sim.applied_forcing = None  # the record of an earlier run is not the water of this one
    session = forcing_mod.begin(sim, forcing, folder) if forcing is not None else None
    if options.runner == "api":
        played = steps(sim, folder, keep, with_head=on_step is not None, session=session)
    else:
        exe = bin_dir() / binary_name("mf6")
        played = runner.binary_steps(
            folder,
            native["name"],
            exe,
            sim.model.column.botm.shape,
            sim.call,
            time_limit(sim.options, sim.call),
            keep=keep,
            with_head=on_step is not None,
        )
    try:
        with closing(played):
            native["means"] = out.average_periods(
                played if on_step is None else shown(played, on_step),
                folder,
                grb=folder / f"{native['sim_name']}.disv.grb",
                catchment=catchment_cells(sim.model.descent),
                every_step=options.every_step,
            )
        refuse_a_short_run(sim)
        read_heads(sim)
        if options.profile:
            runner.add_profile(sim.call.clock, runner.profile_tree(folder / "mfsim.lst"))
    finally:
        if session is not None:
            session.close()
            sim.applied_forcing = session.recorder.path
    return sim


read = out.write
"""Put the results in the store. The files of MODFLOW 6 are read in `_mf6_read.py`."""
observe = out.observe
locate = out.locate
top_active_layer = out.top_active_layer


def steps(
    sim: Sim, folder: Path, keep: frozenset[str] | None, with_head: bool, session=None
) -> Iterator[out.Step]:
    """The steps libmf6 plays in `folder`, which holds the simulation of `sim`, alone or with a transport.

    `session` is the `solvers/forcing.Forcing` of a run with a forcing function, None without one.
    """
    return runner.library_steps(
        folder,
        sim.native["sim_name"],
        sim.model.column.botm.shape,
        sim.call,
        time_limit(sim.options, sim.call),
        keep=keep,
        with_head=with_head,
        bands=lak_sfr.lake_bands(sim.model),
        forcing=session,
    )


def shown(steps: Iterator[out.Step], on_step) -> Iterator[out.Step]:
    """The same steps, each one shown to `on_step` when its head is there."""
    for number, step in enumerate(steps):
        if step.head is not None:
            head = mask_sentinels(step.head)  # a dry cell reads NaN, as in the store
            head.setflags(write=False)
            on_step(
                StepView(
                    time=step.time,
                    dt=step.dt,
                    iteration=number,
                    head=head,
                    residual=None,
                    native=None,
                )
            )
        yield step


def read_heads(sim: Sim) -> None:
    """Put the saved heads, their times and their stamps in `sim.native`."""
    native = sim.native
    heads = out.heads(sim.folder / f"{native['name']}.hds", *sim.model.column.botm.shape)
    native["heads"], native["times"], native["stamps"] = heads


def refuse_a_short_run(sim: Sim) -> None:
    """Refuse a run whose last step ends before the last period.

    The mf6 program marks the end of the simulation when it starts the last step. If the
    adaptive time step then cuts this step, the program stops after the first piece and says
    that all went well. The loop on libmf6 goes to the end.
    """
    reached, asked = sim.native["means"].step_ends[-1], lengths(sim.model.time).sum()
    if reached < asked * (1.0 - out.SAME_TIME):
        raise SolverError(
            f"MODFLOW 6 stopped at {reached:g} s of {asked:g} s, because it cut a step of the "
            'last period; use runner = "api"',
            code="E401",
        )


# --- a rerun with a few numbers changed -------------------------------------------------------


# A calibration plays the same mesh and the same periods hundreds of times. `rerun` keeps the
# input files of a run and writes again only the packages whose numbers moved.

STEADY_START_FIELDS = frozenset({"K", "K33", "K22", "angles", "boundaries", "recharge"})
"""The MUTABLE fields that reach the steady solve behind a `SteadyStart`. A change of Sy or
Ss alone leaves its start head alone: in a steady period the storage does not enter."""

OUTPUTS = shutil.ignore_patterns(
    "*.hds",
    "*.cbc",
    "*.lst",
    "*.grb",
    "*.csv",
    "*.obs.bin",
    "*.lak.stage",
    "*.stdout",
    "*.stderr",
    "lake_bands.json",
    forcing_mod.APPLIED_FORCING,
    out.MEANS_FOLDER,
)
"""What a rerun never links from the folder of the run it starts from: MODFLOW 6 and the
runners truncate their outputs in place, so a hard link would let the new run write into
the files of the old one."""


def rerun(sim: Sim, model: Model, call: Call) -> Sim | None:
    """A copy of a solved simulation where only the rerunnable fields of the Model moved.

    `MUTABLE` is served, plus two finer forms: `boundaries` that differ only by the
    conductance of the drains (the DRN package is rewritten), and a `recharge` whose shape
    and form did not change (the RCHA package is rewritten). A `SteadyStart` is computed
    again by the same code as `build` when a field that reaches the steady solve moved.
    Anything else gives None, and `solve` builds.

    The flopy objects of `sim` are reused, so they move to the folder of the rerun and hold
    its values: `sim` keeps its heads, its means and its files on disk, but `spent` marks
    it and a rerun from a spent Sim is refused, because the objects no longer hold the
    values of `sim`.
    """
    native, options = sim.native, sim.options
    if native.get("spent", False):
        raise SolverError(
            "a rerun already took the flopy objects of this Sim, they write in the folder of "
            "that rerun now; rerun from that Sim or build again",
            code="E407",
        )
    moved = changed(sim.model, model) - LABEL_FIELDS
    if not (
        "heads" in native
        and moved <= MUTABLE
        and isinstance(model.initial, HeadRule | PriorState | SteadyStart)
        and k_tensor_kwargs(model).keys() == k_tensor_kwargs(sim.model).keys()
        and xt3d_enabled(model, options) == xt3d_enabled(sim.model, options)
        and ("boundaries" not in moved or drains_only(sim.model.boundaries, model.boundaries))
        and (
            "recharge" not in moved
            or recharge_form(sim.model.recharge) == recharge_form(model.recharge)
        )
        # the start stages of the reaches come from a steady solve that these fields reach
        and not (lak_sfr.stores_water(model) and moved & STEADY_START_FIELDS)
    ):
        return None
    # from here the flopy objects of `sim` belong to the rerun, win or fail
    native["spent"] = True
    with work_folder(call, native["name"]) as folder:
        flopy_sim, gwf, ic = native["flopy"], native["gwf"], native["ic"]
        packages = changed_packages(model, moved)
        # the same rule as `set_start_state`: a steady run does not depend on its start
        restart = (
            not np.all(model.time.steady)
            and isinstance(model.initial, SteadyStart)
            and bool(moved & STEADY_START_FIELDS)
        )
        skip = frozenset(gwf.get_package(pname).filename for pname in packages) | (
            frozenset({ic.filename}) if restart else frozenset()
        )
        flopy_sim.simulation_data.mfpath.set_sim_path(str(folder), True)
        link_run_files(sim.folder, folder, skip)
        for pname, arrays in packages.items():
            write_package(gwf.get_package(pname), folder, arrays)
        fresh = {
            "name": native["name"],
            "sim_name": native["sim_name"],
            "flopy": flopy_sim,
            "gwf": gwf,
            "ic": ic,
            "lak_sfr": native["lak_sfr"],
            "written": True,
        }
        new = Sim(model, options, call, solver=__name__, native=fresh, folder=folder)
        if restart:
            ic.strt.set_data(steady_start(new).head)
            write_package(ic, folder, {})
    return new


def changed_packages(after: Model, moved: set[str]) -> dict[str, dict]:
    """The flopy packages the moved fields reach, with their new data, by package name."""
    packages = {}
    if moved & {"K", "K33", "K22", "angles"}:
        packages["NPF"] = {
            "k": np.asarray(after.K, dtype=float),
            "k33": vertical_conductivity(after),
        } | k_tensor_kwargs(after)
    if moved & {"Sy", "Ss"}:
        packages["STO"] = {
            "sy": np.asarray(after.Sy, dtype=float),
            "ss": np.asarray(after.Ss, dtype=float),
        }
    if "boundaries" in moved:
        rows = [b for b in after.boundaries if isinstance(b, Drain)]
        packages["DRN"] = {"stress_period_data": drain_period_data(after, rows)}
    if "recharge" in moved:
        packages["RCHA"] = {"recharge": areal_rates(after.recharge)}
    return packages


def recharge_form(rates: np.ndarray | None) -> tuple | None:
    """The shape and form of a recharge field: None, or (shape, written periods, uniform flags).

    `areal_rates` writes only the periods whose values differ from the period before, and
    one number when a period is the same everywhere, so a rerun may rewrite RCHA only when
    this does not change: steady or by period, by cell or uniform.
    """
    if rates is None:
        return None
    rates = np.atleast_2d(np.asarray(rates, dtype=float))
    return (
        rates.shape,
        tuple(changing_periods(rates)),
        tuple(bool(np.ptp(rates[kper]) == 0.0) for kper in range(rates.shape[0])),
    )


def drains_only(before: tuple, after: tuple) -> bool:
    """Whether `after` differs from `before` only by the conductance of the drain rows.

    Same kinds in the same order, and for each drain the same layers, cells, elevations
    and periods. Any other difference in `boundaries` needs a new build.
    """
    if len(before) != len(after):
        return False
    for a, b in zip(before, after, strict=True):
        if type(a) is not type(b):
            return False
        if isinstance(a, Drain):
            same = (
                np.array_equal(a.layers, b.layers)
                and np.array_equal(a.cells, b.cells)
                and np.array_equal(a.elevation, b.elevation)
                and np.shape(a.conductance) == np.shape(b.conductance)
                and (a.periods is None) == (b.periods is None)
                and (a.periods is None or np.array_equal(a.periods, b.periods))
            )
            if not same:
                return False
        elif not same_boundary(a, b):
            return False
    return True


def same_boundary(a, b) -> bool:
    """Whether two boundary rows of another kind than a drain are equal, arrays by value."""
    if type(a) is not type(b):
        return False
    for f in dataclasses.fields(a):
        x, y = getattr(a, f.name), getattr(b, f.name)
        if isinstance(x, np.ndarray) or isinstance(y, np.ndarray):
            if np.shape(x) != np.shape(y) or not np.array_equal(np.asarray(x), np.asarray(y)):
                return False
        elif x != y:
            return False
    return True


def link_run_files(source: Path, folder: Path, skip: frozenset[str]) -> None:
    """Hard-link the input files of a solved run into `folder`, never an output.

    `skip` names the inputs of the packages rewritten in `folder`, they are written fresh
    there. An output is never linked: MODFLOW 6 truncates it in place, so a link would let
    the new run write into the files of the old one.
    """
    bring(
        (
            path
            for path in source.iterdir()
            if path.is_file()
            and path.name not in skip
            and path.name not in OUTPUTS(str(source), [path.name])
        ),
        folder,
    )


def write_package(package, folder: Path, arrays: dict) -> None:
    """Set the new data of one package and write it in `folder`, by the same writer and digits.

    Its file is unlinked first, so a rewritten input can never stay linked to the folder of
    the run it comes from.
    """
    for name, values in arrays.items():
        getattr(package, name).set_data(values)
    (folder / package.filename).unlink(missing_ok=True)
    package.write()
