"""The MODFLOW 6 groundwater flow solver.

MODFLOW 6 solves, by control volumes on a layered mesh of polygons (DISV),

    div(K sat grad h) + q = Ss sat dh/dt + Sy d(sat)/dt

with h the head (m), K the conductivity tensor (m/s), sat the saturated fraction of the
cell, Ss (1/m) and Sy (-) the storage, and q the recharge, wells, drains, fixed heads, lakes
and reaches (1/s per unit volume). This file writes these packages from the `Model`, which is
in SI already, runs the program and hands its results over.

Two options change the scheme. Newton-Raphson (the default) weights the conductance by the
upstream saturation, so a cell can dry and rewet. XT3D computes the full gradient at each
face; a tilted tensor needs it, and so does a mesh of triangles, whose faces are not
perpendicular to the line between two centres.
References: Langevin et al. (2017), USGS TM 6-A55; Provost et al. (2017), TM 6-A56 for XT3D.

The keys of `sim.native`:

- `name`, `sim_name`: the name of the run, and its form of 16 characters that MODFLOW 6 takes
- `flopy`, `gwf`, `ic`: the flopy simulation, its flow model and its initial condition
- `lak_sfr`: what `_mf6_lak_sfr.add_packages` noted of the lakes and the reaches
- `written`: whether the input files are on the disk
- `cyclic_spinup`: `settled`, `cycles` and `max_head_diff_m`, when a cyclic start ran
- after `run`, `heads` (T, nlay, n) in m, `times` (T,) in s, `stamps` the (kstp, kper) of each
  from 0, and `means` the `PeriodMeans` of the flows (`_mf6_read.mean_of` opens one)

A run may also take a `forcing` function that changes a forcing at each step from the head of
the previous one (`solvers/forcing.py`); what it set is recorded in `applied_forcing.npz` of
the work folder, and `sim.applied_forcing` gives its path. The runs that find a steady or a
cyclic start state are played without the function.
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
from pydantic import BaseModel, ConfigDict, Field, field_validator

from hydromodpy.call import Call, check_stop
from hydromodpy.errors import SolverError
from hydromodpy.mesh.quality import NONORTHOGONALITY_LIMIT_DEG, nonorthogonality_summary
from hydromodpy.model import Model, changed
from hydromodpy.model import column as columns
from hydromodpy.model.boundaries import Drain, FixedHead, merge_fixed_heads
from hydromodpy.model.column import SgridOptions, modflow_column
from hydromodpy.model.initial import (
    CyclicStart,
    HeadRule,
    PriorState,
    SolvedState,
    SteadyStart,
    cycles_settled,
    restart_heads,
    start_heads,
    steady_forcing,
)
from hydromodpy.model.properties import k33_of
from hydromodpy.platform import WINDOWS_PATH_LIMIT, bin_dir, binary_name
from hydromodpy.solvers import (
    DEPTH_REFUSAL,
    EXTINCTION_DEPTH_M,
    Sim,
    StepView,
    execute,
    work_folder,
)
from hydromodpy.solvers import _mf6_lak_sfr as lak_sfr
from hydromodpy.solvers import _mf6_read as out
from hydromodpy.solvers import _mf6_run as runner
from hydromodpy.solvers import forcing as forcing_mod
from hydromodpy.store import mask_sentinels
from hydromodpy.time import lengths

KIND = "flow"
REQUIRES = ()
SUPPORTS = frozenset(
    {
        "west_side",
        "east_side",
        "north_side",
        "south_side",
        "ocean",
        "drainage",
        "stream",
        "lake",
        "sfr",
        "sink_fill",
        "drain_band_depth_m",
        "drain_bed_thickness_m",
        "drain_conductance_floor_m2_s",
        "head_rule",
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
COLUMN = modflow_column
MUTABLE = frozenset({"K", "K33", "K22", "angles", "Sy", "Ss"})
"""Model fields that `rerun` can update in place on NPF and STO without rebuilding."""
WRITES = (
    "head",
    "face_flow",
    "recharge",
    "evapotranspiration",
    "drain",
    "drain_to_mover",
    "well",
    "lake",
    "stream",
    "constant_head",
    "constant_head_stream",
    "storage_ss",
    "storage_sy",
    "hydraulic_conductivity",
    "hydraulic_conductivity_k22",
    "hydraulic_conductivity_k33",
    "specific_yield",
    "specific_storage",
    "budgets",
    "mass_balance",
    "metrics",
    "timeseries",
    "sfr_reaches",
)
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
between two centres is no longer consistent and XT3D is switched on."""

FLOAT_DECIMALS = 15
FLOAT_WIDTH = 24
"""Digits of a number in the input files. flopy writes 9 digits by default, which moves a
vertex by up to 5 mm in Lambert-93 (northings near 6.8e6 m); 16 digits are exact to 1e-15."""

STRUCTURE_LOCK = threading.Lock()
"""flopy fills a shared description of the packages at its first use, without a lock."""

OUTPUTS = shutil.ignore_patterns(
    "*.hds", "*.cbc", "*.lst", "*.grb", "*.csv", "*.obs.bin", "*.lak.stage", out.MEANS_FOLDER
)
"""What a rerun does not copy from the folder of the run it starts from."""


# --- geometry, tensor and discretization helpers --------------------------------------------


def safe_name(name: str, max_len: int = 16) -> str:
    """Sanitize a MODFLOW 6 model name to lowercase <= `max_len` chars with a stable hash."""
    text = re.sub(r"\s+", "_", str(name).strip()).lower()
    if len(text) <= max_len:
        return text
    if max_len <= 6:
        return text[:max_len]
    digest = hashlib.sha1(str(name).encode("utf-8")).hexdigest()[:6]
    return f"{text[: max_len - 7]}_{digest}"


def tensor_needs_xt3d(model: Model) -> bool:
    """Whether the K tensor is tilted, or anisotropic off the faces of the cells.

    MODFLOW 6 reads angle2 and angle3 only under XT3D, and the flux between two cells drops
    the cross terms of a tensor turned in the plane.
    """
    angles = model.angles or {}
    if any(np.any(angles[name] != 0.0) for name in ("angle2", "angle3") if name in angles):
        return True
    rows_and_columns = model.grid.shape is not None
    if model.K22 is not None:
        anisotropic = ~np.isclose(model.K22, model.K, rtol=ANISOTROPY_RTOL, atol=0.0)
        if rows_and_columns:
            turned = np.remainder(angles.get("angle1", 0.0), 90.0)
            anisotropic &= np.minimum(turned, 90.0 - turned) > ALIGNED_WITHIN_DEG
        return bool(anisotropic.any())
    return False


def xt3d_enabled(model: Model, runtime: Runtime) -> bool:
    """Whether the flow between two cells takes the full gradient (XT3D).

    The option of the user wins. Else it is on for a K tensor that needs it, for triangles,
    and for a mesh whose lines between centres cross the faces far from the right angle.
    """
    if runtime.mf6_enable_xt3d is not None:
        return runtime.mf6_enable_xt3d
    if tensor_needs_xt3d(model):
        return True
    if model.grid.shape is not None:
        return False
    if model.grid.engine == "triangle":
        return True
    skew = nonorthogonality_summary(model.grid, centres=model.grid.centres)
    return skew["frac_gt_30"] > SKEW_SHARE or skew["p95"] > NONORTHOGONALITY_LIMIT_DEG


def ims_complexity(runtime: Runtime, xt3d: bool) -> str:
    """The preset of the linear solver. SIMPLE is raised for the matrices it cannot solve."""
    if runtime.mf6_ims_complexity != "SIMPLE":
        return runtime.mf6_ims_complexity
    if xt3d:
        return "COMPLEX"
    return "MODERATE" if runtime.mf6_newton else "SIMPLE"


def ims_options(runtime: Runtime) -> dict:
    """The settings of the linear solver the user wrote; the preset gives the others."""
    chosen = {
        "backtracking_number": runtime.mf6_backtracking_number,
        "linear_acceleration": runtime.mf6_linear_acceleration,
        "preconditioner_levels": runtime.mf6_preconditioner_levels,
        "preconditioner_drop_tolerance": runtime.mf6_preconditioner_drop_tolerance,
        "under_relaxation": runtime.mf6_under_relaxation,
    }
    if runtime.mf6_inner_rclose is not None:
        chosen["rcloserecord"] = [(runtime.mf6_inner_rclose, "")]
    if runtime.mf6_reordering_method != "none":
        chosen["reordering_method"] = runtime.mf6_reordering_method
    return {name: value for name, value in chosen.items() if value is not None}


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


def rewet_kwargs(model: Model, runtime: Runtime) -> dict:
    """The rewetting of dry cells, for the scheme without Newton."""
    if not runtime.mf6_enable_rewet:
        return {}
    if runtime.mf6_newton:
        raise SolverError(
            "Newton already lets a dry cell rewet, set mf6_newton = false to use mf6_enable_rewet",
            code="E405",
        )
    record = ["WETFCT", runtime.mf6_rewet_wetfct, "IWETIT", runtime.mf6_rewet_iwetit]
    record += ["IHDWET", runtime.mf6_rewet_ihdwet]
    active = np.asarray(model.column.idomain) > 0
    return {"rewet_record": record, "wetdry": np.where(active, runtime.mf6_rewet_wetdry, 0.0)}


def k_tensor_kwargs(model: Model) -> dict[str, np.ndarray]:
    """K22 and the angles of the conductivity tensor, when the model has them."""
    kw = out.tensor_angles(model)
    if model.K22 is not None:
        kw["k22"] = np.asarray(model.K22, dtype=float)
    return kw


def recharged_layer(idomain: np.ndarray) -> np.ndarray | None:
    """The layer that takes the recharge of each column, None when it is the first everywhere.

    MODFLOW 6 looks for it under inactive cells, but stops on a pass-through cell (idomain < 0,
    a layer of zero thickness), which holds no water.
    """
    if not (np.asarray(idomain) < 0).any():
        return None
    return np.maximum(columns.top_active_layer(idomain), 0)


def raised_cells(model: Model) -> np.ndarray:
    """The cells of the first layer whose top may be raised: active, and not under a lake."""
    raised = columns.top_active_layer(model.column.idomain) == 0
    if model.descent is not None:
        raised &= np.asarray(model.descent.lake_of) < 0
    return raised


def computational_top(ground: np.ndarray, bottom: np.ndarray, raised: np.ndarray) -> np.ndarray:
    """The top of the first layer given to MODFLOW 6, raised so that every cell is as thick, m.

    With Newton the transmissivity of a face is the saturated fraction of the upstream cell
    times the mean thickness of the two cells. On a slope where the thickness varies, this
    is not the water depth. With one thickness D for all, sat * D is exactly the water depth.
    The heads stay under the ground, so the added volume never holds water.
    """
    top = np.array(ground, dtype=float)
    if raised.any():
        thickness = ground[raised] - bottom[raised]
        missing = thickness.max() - thickness
        top[raised] += np.where(missing < THICKNESS_TOLERANCE_M, 0.0, missing)
    return top


def oriented(nodes: np.ndarray, vertices: np.ndarray) -> list[int]:
    """The nodes of a cell clockwise, as DISV wants them, without the -1 that pad the row."""
    nodes = np.asarray(nodes, dtype=np.int64)
    nodes = nodes[nodes >= 0]
    x, y = vertices[nodes].T
    counterclockwise = np.dot(x, np.roll(y, -1)) > np.dot(y, np.roll(x, -1))
    return [int(nodes[0]), *nodes[:0:-1].tolist()] if counterclockwise else nodes.tolist()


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


# --- boundaries and forcings ----------------------------------------------------------------


def changing_periods(series: np.ndarray) -> list[int]:
    """The first period, and each period whose values differ from the period before.

    MODFLOW 6 keeps the last values it read, so the other periods are not written.
    """
    series = np.atleast_2d(series)
    return [0, *(1 + np.flatnonzero((series[1:] != series[:-1]).any(axis=1))).tolist()]


def areal_rates(rates: np.ndarray) -> dict[int, float | np.ndarray]:
    """A rate per cell (nper, n) in m/s by period, one number when it is the same everywhere."""
    rates = np.asarray(rates, dtype=float)
    return {
        kper: float(rates[kper, 0]) if np.ptp(rates[kper]) == 0.0 else rates[kper]
        for kper in changing_periods(rates)
    }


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

    Every row of the Model is written, in its order: a mover names a drain by its row. `mover`
    lets the drained water go to a lake or a reach.
    """
    import flopy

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
    moved = any(transfer.from_kind == "drain" for transfer in model.transfers)
    flopy.mf6.ModflowGwfdrn(
        gwf, pname="DRN", stress_period_data=data, mover=True if moved else None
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


def write_wells(gwf, model: Model, runtime: Runtime, top: np.ndarray) -> None:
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
            if runtime.mf6_newton
            else None
        ),
    )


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


# --- the whole simulation -------------------------------------------------------------------


def start_head(model: Model) -> np.ndarray:
    """The head the run starts from, (nlay, n) m."""
    initial, column = model.initial, model.column
    if isinstance(initial, SolvedState):
        return np.asarray(initial.head, dtype=float).reshape(column.botm.shape)
    if isinstance(initial, PriorState):
        return restart_heads(initial.head, top=column.top, shape=column.botm.shape)
    return start_heads(initial, column.top, column.botm)


def write_all_digits(sim) -> None:
    """Make flopy write the numbers of a simulation without rounding them."""
    sim.simulation_data.float_precision = FLOAT_DECIMALS
    sim.simulation_data.float_characters = FLOAT_WIDTH


def assemble(
    model: Model, options: Options, call: Call, folder: Path, name: str, heads_only: bool = False
) -> Sim:
    """The flopy simulation of a Model, in memory. `heads_only` saves the heads and no flow."""
    import flopy
    from flopy.mf6.data.mfstructure import MFStructure

    if model.K is None or not np.all(np.isfinite(model.K)):
        raise SolverError("modflow6 reads K on every cell, set [flow.param.K]", code="E405")
    if model.grid.engine == "catchment":
        raise SolverError(
            "modflow6 needs a mesh of several cells, not catchment; use linear_reservoir",
            code="E407",
        )
    rt, sim_name = options.runtime, safe_name(name)
    if rt.mf6_runner == "subprocess" and lak_sfr.lake_bands(model):
        raise SolverError(
            "exposed_band_runoff sets the lake runoff at each step, which the mf6 program cannot "
            'do; use mf6_runner = "api" or set exposed_band_runoff = false',
            code="E407",
        )
    folder.mkdir(parents=True, exist_ok=True)
    with STRUCTURE_LOCK:
        MFStructure()
    sim = flopy.mf6.MFSimulation(
        sim_name=sim_name,
        sim_ws=str(folder),
        exe_name=str(bin_dir() / binary_name(rt.mf6_executable_name)),
        profile_option="DETAIL" if rt.mf6_profile else None,
    )
    write_all_digits(sim)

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
    if rt.mf6_ats and (rows := ats_perioddata(seconds, time.nstp, time.steady, rt.mf6_ats_dtmin_s)):
        flopy.mf6.ModflowUtlats(tdis, maxats=len(rows), perioddata=rows)
    xt3d = xt3d_enabled(model, rt)
    if not xt3d and tensor_needs_xt3d(model):
        warnings.warn(
            "mf6_enable_xt3d = false with a K tensor that is tilted or off the cell faces: the "
            "heads are off by a share of the drawdown that refinement does not reduce, remove "
            "the option",
            UserWarning,
            stacklevel=2,
        )
    ims = flopy.mf6.ModflowIms(
        sim,
        print_option=rt.ims_print_option,
        complexity=ims_complexity(rt, xt3d),
        outer_dvclose=rt.mf6_outer_dvclose,
        inner_dvclose=rt.mf6_inner_dvclose,
        outer_maximum=rt.mf6_outer_maximum,
        inner_maximum=rt.mf6_inner_maximum,
        filename=f"{sim_name}_gwf.ims",
        pname="IMS_GWF",
        csv_outer_output_filerecord=[f"{sim_name}_gwf.ims.outer.csv"],
        **ims_options(rt),
    )
    newton = ["NEWTON", "UNDER_RELAXATION"] if rt.mf6_newton_under_relaxation else ["NEWTON"]
    gwf = flopy.mf6.ModflowGwf(
        sim,
        modelname=sim_name,
        save_flows=True,
        print_input=rt.mf_verbose,
        print_flows=rt.mf_verbose,
        newtonoptions=newton if rt.mf6_newton else None,
    )
    sim.register_ims_package(ims, [gwf.name])

    nlay = model.column.botm.shape[0]
    mesh = disv_arguments(model)
    flopy.mf6.ModflowGwfdisv(gwf, **mesh)
    ic = flopy.mf6.ModflowGwfic(gwf, strt=start_head(model))
    k = np.asarray(model.K, dtype=float)
    flopy.mf6.ModflowGwfnpf(
        gwf,
        icelltype=[1] * nlay,  # every layer can drain
        k=k,
        k33=k33_of(k, model.K33, options.process_specific.vka),
        **k_tensor_kwargs(model),
        **rewet_kwargs(model, rt),
        xt3doptions=["XT3D"] if xt3d else None,
        save_specific_discharge=rt.save_specific_discharge,
        save_saturation=rt.save_saturation,
    )
    steady = np.asarray(time.steady, dtype=bool)
    changes = changing_periods(steady[:, None])
    flopy.mf6.ModflowGwfsto(
        gwf,
        sy=np.asarray(model.Sy, dtype=float),
        ss=np.asarray(model.Ss, dtype=float),
        iconvert=[1] * nlay,
        steady_state={kper: True for kper in changes if steady[kper]},
        transient={kper: True for kper in changes if not steady[kper]},
    )
    write_recharge(gwf, model)
    write_evaporation(gwf, model)
    for boundary, writer in BOUNDARY_PACKAGES.items():
        if rows := [b for b in model.boundaries if isinstance(b, boundary)]:
            writer(gwf, model, rows)
    write_wells(gwf, model, rt, mesh["top"])
    write_barriers(gwf, model)
    lakes_and_reaches = lak_sfr.add_packages(gwf, model, name, options)

    save = [("HEAD", "ALL" if rt.output_level == "step" and not heads_only else "LAST")]
    if rt.mf6_runner == "subprocess" and not heads_only:
        save.append(("BUDGET", "ALL"))
    flopy.mf6.ModflowGwfoc(
        gwf,
        head_filerecord=f"{name}.hds",
        budget_filerecord=f"{name}.cbc" if len(save) > 1 else None,
        saverecord=save,
        printrecord=[("HEAD", "LAST")] * rt.print_head + [("BUDGET", "ALL")],
    )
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


def write(sim: Sim) -> None:
    """Write the input files of MODFLOW 6 in the folder of the simulation."""
    refuse_long_paths(sim.native["flopy"])
    sim.native["flopy"].write_simulation(silent=True)
    sim.native["written"] = True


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


def refuse_long_paths(sim, *, windows: bool = os.name == "nt") -> None:
    """Refuse a path the Fortran runtime of Windows cannot open."""
    longest = max(workspace_paths(sim), key=len)
    if windows and len(longest) > WINDOWS_PATH_LIMIT:
        raise SolverError(
            f"the path {longest} has {len(longest)} characters and Windows opens "
            f"{WINDOWS_PATH_LIMIT}, move the project to a shorter folder",
            code="E406",
        )


# --- the start state ------------------------------------------------------------------------


def solve_start(model: Model, options: Options, call: Call, folder: Path) -> Sim:
    """Run a model only to get the head it ends with, with a loose closure.

    It starts far from the answer, so it takes Newton with under-relaxation, whatever the
    options of the run say, and it runs the mf6 program, which writes nothing but the heads.
    A lake with exposed-band runoff needs libmf6, which sets its runoff at each step.
    """
    rt = options.runtime
    start = rt.model_copy(
        update={
            "mf6_outer_dvclose": max(rt.mf6_outer_dvclose, START_CLOSURE_M),
            "mf6_inner_dvclose": max(rt.mf6_inner_dvclose, START_CLOSURE_M),
            "mf6_outer_maximum": max(rt.mf6_outer_maximum, START_MAX_ITERATIONS),
            "mf6_inner_maximum": max(rt.mf6_inner_maximum, START_MAX_ITERATIONS),
            "mf6_newton": True,
            "mf6_newton_under_relaxation": True,
            "mf6_enable_rewet": False,
            "mf6_ats": False,
            "mf6_linear_acceleration": "BICGSTAB",
        }
    )
    options = options.model_copy(update={"runtime": start})
    sim = assemble(model, options, call, folder, folder.name, heads_only=True)
    write(sim)
    if bands := lak_sfr.lake_bands(model):
        for _ in runner.library_steps(
            folder,
            sim.native["sim_name"],
            model.column.botm.shape,
            call,
            time_limit(sim),
            keep=frozenset(),
            bands=bands,
        ):
            pass
    else:
        exe = bin_dir() / binary_name(start.mf6_executable_name)
        execute([exe], folder, call, time_limit(sim), "MODFLOW 6")
    read_heads(sim)
    return sim


def steady_start(sim: Sim) -> np.ndarray:
    """The steady head under the mean forcing of the run, (nlay, n) m."""
    folder = sim.folder / "steady_start"
    return solve_start(steady_forcing(sim.model), sim.options, sim.call, folder).native["heads"][-1]


def cyclic_start(sim: Sim) -> tuple[np.ndarray, dict[str, float]]:
    """The heads and lake stages after the forcing of the run is repeated until they settle.

    Each cycle starts from the end of the one before. They have settled when no head and no
    stage moves by more than `tol_head_m` between the ends of two cycles.
    """
    strategy = sim.model.initial.strategy
    start = HeadRule("top")
    if strategy.first_cycle_from == "steady_state":
        start = SolvedState(head=steady_start(sim), solver="modflow6", lake_stages={})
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
            f"{cycle} cycles, for a tolerance of {strategy.tol_head_m} m; raise flow.ic.max_cycles",
            stacklevel=2,
        )
    sim.native["cyclic_spinup"] = {"settled": settled, "cycles": cycle, "max_head_diff_m": change}
    return head, stages


def set_start_state(sim: Sim) -> None:
    """Compute the start state a transient run asks for, and put it in its packages."""
    initial, native = sim.model.initial, sim.native
    if np.all(sim.model.time.steady):
        return  # a steady run does not depend on its start
    if isinstance(initial, SteadyStart):
        native["ic"].strt.set_data(steady_start(sim))
    elif isinstance(initial, CyclicStart):
        head, stages = cyclic_start(sim)
        native["ic"].strt.set_data(head)
        if stages:
            lak_sfr.apply_lake_stages(native["gwf"].get_package("LAK"), stages)


# --- the solver contract --------------------------------------------------------------------


def build(model: Model, options: Options, call: Call, upstream=()) -> Sim:
    """Write the simulation of a Model, after the runs its start state needs."""
    with work_folder(call, options.name) as folder:
        sim = assemble(model, options, call, folder, options.name)
        set_start_state(sim)
        write(sim)
    return sim


def rerun(sim: Sim, model: Model, call: Call) -> Sim | None:
    """A copy of a solved simulation where only the conductivity and the storage change.

    None when the change needs a new build: a start state that depends on K, or a tensor or an
    XT3D that appears or goes away.
    """
    import flopy

    native, options = sim.native, sim.options
    moved = changed(sim.model, model)
    if not (
        "heads" in native
        and moved <= MUTABLE
        and isinstance(model.initial, HeadRule | PriorState)
        and k_tensor_kwargs(model).keys() == k_tensor_kwargs(sim.model).keys()
        and xt3d_enabled(model, options.runtime) == xt3d_enabled(sim.model, options.runtime)
    ):
        return None
    with work_folder(call, native["name"]) as folder:
        shutil.copytree(sim.folder, folder, ignore=OUTPUTS, dirs_exist_ok=True)
        with STRUCTURE_LOCK:
            loaded = flopy.mf6.MFSimulation.load(
                sim_name=native["sim_name"], sim_ws=str(folder), verbosity_level=0
            )
        write_all_digits(loaded)
        gwf = loaded.get_model(native["sim_name"])
        k = np.asarray(model.K, dtype=float)
        npf = {"k": k, "k33": k33_of(k, model.K33, options.process_specific.vka)}
        storage = {"sy": np.asarray(model.Sy, dtype=float), "ss": np.asarray(model.Ss, dtype=float)}
        for package, arrays in (("NPF", npf | k_tensor_kwargs(model)), ("STO", storage)):
            changed_package = gwf.get_package(package)
            for name, values in arrays.items():
                getattr(changed_package, name).set_data(values)
            changed_package.write()
    fresh = {
        "name": native["name"],
        "sim_name": native["sim_name"],
        "flopy": loaded,
        "gwf": gwf,
        "ic": gwf.get_package("IC"),
        "lak_sfr": native["lak_sfr"],
        "written": True,
    }
    return Sim(model, options, call, solver=__name__, native=fresh, folder=folder)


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
        time_limit(sim),
        keep=keep,
        with_head=with_head,
        bands=lak_sfr.lake_bands(sim.model),
        forcing=session,
    )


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
    native, rt, folder = sim.native, sim.options.runtime, sim.folder
    if not native["written"]:
        write(sim)
    sim.applied_forcing = None  # the record of an earlier run is not the water of this one
    session = forcing_mod.begin(sim, forcing, folder) if forcing is not None else None
    if rt.mf6_runner == "api":
        played = steps(sim, folder, keep, with_head=on_step is not None, session=session)
    else:
        exe = bin_dir() / binary_name(rt.mf6_executable_name)
        played = runner.binary_steps(
            folder,
            native["name"],
            exe,
            sim.model.column.botm.shape,
            sim.call,
            time_limit(sim),
            keep=keep,
            with_head=on_step is not None,
        )
    try:
        with closing(played):
            native["means"] = out.average_periods(
                played if on_step is None else shown(played, on_step),
                folder,
                grb=folder / f"{native['sim_name']}.disv.grb",
                catchment=catchment_cells(sim.model),
                every_step=rt.output_level == "step",
            )
        refuse_a_short_run(sim)
        read_heads(sim)
        if rt.mf6_profile:
            runner.add_profile(sim.call.clock, runner.profile_tree(folder / "mfsim.lst"))
    finally:
        if session is not None:
            session.close()
            sim.applied_forcing = session.recorder.path
    return sim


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
            'last period; use mf6_runner = "api"',
            code="E401",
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


def time_limit(sim: Sim) -> float | None:
    """The seconds the solver may take: its option, else the bound of the call."""
    rt = sim.options.runtime
    of_library = rt.mf6_api_timeout_s if rt.mf6_runner == "api" else None
    limits = (of_library, rt.solve_time_limit_s, sim.call.bounds.seconds)
    return next((float(limit) for limit in limits if limit is not None), None)


def catchment_cells(model: Model) -> np.ndarray | None:
    """The cells of the catchment (n,) bool, None when the user gave no outlet to find it."""
    descent = model.descent
    if descent is None or descent.basin is None or descent.basin_rule == "largest_basin":
        return None
    basin = np.asarray(descent.basin, dtype=bool)
    return basin if basin.any() else None


read = out.write
observe = out.observe
locate = out.locate
top_active_layer = out.top_active_layer


# --- the options ----------------------------------------------------------------------------


class Runtime(BaseModel):
    """[solver.modflow6.runtime] execution backend, output cadence and IMS settings."""

    model_config = ConfigDict(extra="forbid")
    mf6_executable_name: str = "mf6"
    ims_print_option: Literal["NONE", "SUMMARY", "ALL"] = "NONE"
    print_head: bool = False
    save_specific_discharge: bool = True
    save_saturation: bool = True
    mf6_runner: Literal["api", "subprocess"] = "api"
    output_level: Literal["period", "step"] = Field(
        "period", description="Store delt-weighted period means or every time step."
    )
    mf6_profile: bool = False
    mf6_api_timeout_s: float | None = Field(None, gt=0, description="API time limit, s.")
    solve_time_limit_s: float | None = Field(None, gt=0, description="Solve time limit, s.")
    mf6_ims_complexity: Literal["SIMPLE", "MODERATE", "COMPLEX"] = "COMPLEX"
    mf_verbose: bool = False
    mf6_outer_dvclose: float = Field(1e-4, gt=0, description="Outer head closure, m.")
    mf6_inner_dvclose: float = Field(1e-4, gt=0, description="Inner head closure, m.")
    mf6_outer_maximum: int = Field(500, gt=0)
    mf6_inner_maximum: int = Field(500, gt=0)
    mf6_inner_rclose: float | None = Field(None, gt=0, description="Inner flow closure, m3/s.")
    mf6_backtracking_number: int | None = Field(None, ge=0)
    mf6_linear_acceleration: Literal["CG", "BICGSTAB"] | None = None
    mf6_preconditioner_levels: int | None = Field(None, gt=0)
    mf6_preconditioner_drop_tolerance: float | None = Field(None, ge=0)
    mf6_reordering_method: Literal["none", "rcm", "md"] = "none"
    mf6_under_relaxation: Literal["NONE", "SIMPLE", "COOLEY", "DBD"] | None = None
    mf6_enable_rewet: bool | None = None
    mf6_newton: bool = True
    mf6_newton_under_relaxation: bool = True
    mf6_ats: bool = False
    mf6_ats_dtmin_s: float = Field(60.0, gt=0, description="Minimum ATS step length, s.")
    mf6_enable_xt3d: bool | None = None
    mf6_rewet_wetfct: float = Field(0.1, gt=0)
    mf6_rewet_iwetit: int = Field(1, gt=0)
    mf6_rewet_ihdwet: int = 0
    mf6_rewet_wetdry: float = Field(0.1, gt=0)


class ProcessSpecific(BaseModel):
    """[solver.modflow6.process_specific] physical package constants."""

    model_config = ConfigDict(extra="forbid")
    vka: float = Field(1.0, gt=0, description="Vertical anisotropy ratio K / K33.")
    evt_extinction_depth: float = Field(
        1.0, description="Kept at 1 m, see [flow.sinks_sources.etp]."
    )
    lak_forcing_mode: Literal["auto", "inline", "ts6"] = "auto"
    ts6_min_periods: int = Field(120, gt=0)

    @field_validator("evt_extinction_depth")
    @classmethod
    def _depth_belongs_to_the_model(cls, value: float) -> float:
        if value != EXTINCTION_DEPTH_M:
            raise ValueError(DEPTH_REFUSAL)
        return value


class Options(BaseModel):
    """[solver.modflow6] MODFLOW 6 flow solver configuration."""

    model_config = ConfigDict(extra="forbid")
    name: str = "model"
    runtime: Runtime = Field(default_factory=Runtime)
    process_specific: ProcessSpecific = Field(default_factory=ProcessSpecific)
    sgrid: SgridOptions = Field(
        default_factory=SgridOptions, description="How the solver grid is read from the DEM."
    )


BOUNDARY_PACKAGES = {
    FixedHead: write_fixed_heads,
    Drain: write_drains,
}
"""Class of a boundary of the Model -> the function `(gwf, model, rows)` that writes its package."""
