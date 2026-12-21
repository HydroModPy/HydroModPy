"""MODFLOW 6 flow: a DISV groundwater flow model built by flopy and run as a subprocess.

`build` makes the flopy `MFSimulation` and its GWF model in memory on any mesh engine of
`MESHES`, and returns a Sim whose `native` holds `"flopy"`, `"gwf"`, `"ic"`, `"name"`,
`"sim_name"`, `"ground"`, `"chd"`, `"exe"`, `"lak_sfr"`, then after the run `"heads"`,
`"stamps"`, `"stdout"`. `write(sim)` writes the simulation files once and the sidecars;
`build` calls it, `run` only when they are not written yet. A `SteadyStart` or `CyclicStart`
runs its auxiliary solves first, in folders beside the main one. The build writes into
`<root>/.hmp/work/<id>/<name>`, moved by `runs.record` as `solver/<name>`. Inputs follow
the v2 to the digit: 15 decimals per float, Newton with under relaxation, drains on the
ground, recharge and EVT as arrays, one saved head per period, the budget of every step.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time as clock_time
import uuid
from pathlib import Path
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from hydromodpy.call import Call, check_stop
from hydromodpy.errors import SolverError
from hydromodpy.model import Model, changed
from hydromodpy.model import column as columns
from hydromodpy.model.boundaries import Drain, FixedHead
from hydromodpy.model.column import modflow_column
from hydromodpy.model.initial import (
    CyclicStart,
    HeadRule,
    PriorState,
    SolvedState,
    SteadyStart,
    cycles_settled,
    restart_heads,
    start_heads,
    steady_period,
)
from hydromodpy.model.properties import k33_of
from hydromodpy.platform import (
    WINDOWS_PATH_LIMIT,
    bin_dir,
    binary_name,
    group_options,
    kill_process_tree,
)
from hydromodpy.solvers import Sim, StepView
from hydromodpy.solvers import _mf6_lak_sfr as lak_sfr
from hydromodpy.solvers import _mf6_read as out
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
"""The Model fields a rerun may change: they reach only the NPF and STO packages."""
WRITES = (
    "head",
    "recharge",
    "drain",
    "storage_ss",
    "storage_sy",
    "constant_head",
    "hydraulic_conductivity",
    "hydraulic_conductivity_k33",
    "specific_yield",
    "specific_storage",
    "budgets",
    "mass_balance",
    "metrics",
)

FLOAT_PRECISION = 15
FLOAT_CHARACTERS = 24
THICKNESS_TOLERANCE_M = 1.0e-3

STEADY_FOLDER = "_ssic"
"""The folder of the auxiliary steady solve, inside the folder of the run (v2)."""

CYCLE_FOLDER_PREFIX = "_cyc"
"""The folder of spin-up cycle `n` is `_cyc<n>`, inside the folder of the run (v2)."""

ATS_DTADJ = 1.0
"""ATS cuts the step after a failed solve, never grows it: MF6 wants a positive dtadj."""

ATS_DTFAILADJ = 5.0
"""The factor ATS cuts the step by after a failed solve (v2 _ATS_DTFAILADJ)."""

ATS_API_REFUSAL = (
    "ATS is not supported on the MF6 API path: the modflowapi loop skips the ATS step "
    "retry, so the time step would never be cut. Remove the ATS6 file from TDIS or run "
    "with the mf6 executable."
)
"""The refusal of ATS with the api runner, the v2 api_runner.py wording."""

# flopy publishes its MFStructure singleton before it fills it, so two threads building
# a first simulation race and one gets empty structures. One load under this lock first.
STRUCTURE_LOCK = threading.Lock()

HEAD_ORDER = ("top", "west", "east", "north", "south")
"""Order in which the v2 merges the fixed heads (sea first, then the sides), a later one wins a cell."""

GRID_PACKAGE_TYPES = frozenset({"dis", "disv", "disu"})
"""The packages whose binary grid file mf6 writes beside them, opened through the Fortran runtime."""

_TENSOR_SIDECAR_NAMES = {
    "k22": "hydraulic_conductivity_k22",
    "angle1": "conductivity_tensor_angle1",
    "angle2": "conductivity_tensor_angle2",
    "angle3": "conductivity_tensor_angle3",
}
"""Stored name of each NPF tensor array of the flow properties sidecar."""


class Runtime(BaseModel):
    """[solver.modflow6.runtime] how MODFLOW 6 is called and how IMS converges."""

    model_config = ConfigDict(extra="forbid")
    mf6_executable_name: str = Field("mf6", description="Name of the binary in the binary folder.")
    ims_print_option: Literal["NONE", "SUMMARY", "ALL"] = "NONE"
    print_head: bool = Field(False, description="Print the head of each period in the listing.")
    save_specific_discharge: bool = True
    save_saturation: bool = True
    mf6_runner: Literal["subprocess", "api"] = "subprocess"
    mf6_profile: bool = Field(
        False, description="Ask MODFLOW for its timing tree and add it to the clock of the call."
    )
    mf6_api_timeout_s: float | None = Field(
        None, gt=0, description="Wall-clock limit of an api run, s."
    )
    solve_time_limit_s: float | None = Field(
        None, gt=0, description="Wall-clock limit of the solve, s."
    )
    mf6_ims_complexity: Literal["SIMPLE", "MODERATE", "COMPLEX"] = "COMPLEX"
    mf_verbose: bool = Field(False, description="Print the inputs and flows in the listing.")
    mf6_outer_dvclose: float = Field(1e-4, gt=0, description="Head closure of the outer loop, m.")
    mf6_inner_dvclose: float = Field(1e-4, gt=0, description="Head closure of the inner loop, m.")
    mf6_outer_maximum: int = Field(500, gt=0)
    mf6_inner_maximum: int = Field(500, gt=0)
    mf6_inner_rclose: float | None = Field(None, gt=0, description="Flow residual closure, m3/s.")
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
    mf6_ats_dtmin_s: float = Field(60.0, gt=0, description="Least adaptive step, s.")
    mf6_enable_xt3d: bool | None = None
    mf6_rewet_wetfct: float = Field(0.1, gt=0)
    mf6_rewet_iwetit: int = Field(1, gt=0)
    mf6_rewet_ihdwet: int = 0
    mf6_rewet_wetdry: float = Field(0.1, gt=0)


class ProcessSpecific(BaseModel):
    """[solver.modflow6.process_specific] constants of the flow packages."""

    model_config = ConfigDict(extra="forbid")
    vka: float = Field(1.0, gt=0, description="Ratio K / K33 of the vertical conductivity.")
    evt_extinction_depth: float = Field(1.0, gt=0, description="Extinction depth of EVT, m.")
    lak_forcing_mode: Literal["auto", "inline", "ts6"] = "auto"
    ts6_min_periods: int = Field(120, gt=0)


class Options(BaseModel):
    """[solver.modflow6]"""

    model_config = ConfigDict(extra="forbid")
    name: str = Field("model", description="Model name, the run fills it with [simulation] name.")
    runtime: Runtime = Field(default_factory=Runtime)
    process_specific: ProcessSpecific = Field(default_factory=ProcessSpecific)
    sgrid: dict = Field(
        default_factory=dict, description="Sampling of the top on a coarse mesh (later lot)."
    )


def safe_name(name: str, max_len: int = 16) -> str:
    """The MODFLOW name of a model: lower case, no blank, a hash when longer than 16."""
    text = re.sub(r"\s+", "_", str(name).strip()).lower()
    if len(text) <= max_len:
        return text
    if max_len <= 6:
        return text[:max_len]
    digest = hashlib.sha1(str(name).encode("utf-8")).hexdigest()[:6]
    return f"{text[: max_len - 7]}_{digest}"


def xt3d_enabled(model: Model, runtime: Runtime) -> bool:
    """Whether NPF runs XT3D: the explicit option, else the v2 triggers (tilted or off-axis K, triangles)."""
    if runtime.mf6_enable_xt3d is not None:
        return bool(runtime.mf6_enable_xt3d)
    angles = model.angles or {}
    if any(
        np.any(np.asarray(angles[n], float) != 0.0) for n in ("angle2", "angle3") if n in angles
    ):
        return True
    if model.K22 is not None and model.K is not None:
        anisotropic = ~np.isclose(
            np.asarray(model.K22, dtype=float),
            np.asarray(model.K, dtype=float),
            rtol=1e-6,
            atol=0.0,
        )
        if model.grid.shape is None:
            if anisotropic.any():
                return True
        else:
            angle1 = angles.get("angle1")
            if angle1 is not None:
                offset = np.remainder(np.asarray(angle1, dtype=float), 90.0)
                off_axis = np.minimum(offset, 90.0 - offset) > 1e-6
                if (anisotropic & off_axis).any():
                    return True
    if model.grid.shape is not None:
        return False
    return model.grid.engine == "triangle"


def ims_complexity(runtime: Runtime, xt3d: bool) -> str:
    """The IMS complexity: SIMPLE under XT3D becomes COMPLEX, under Newton at least MODERATE, as in the v2."""
    if runtime.mf6_ims_complexity != "SIMPLE":
        return runtime.mf6_ims_complexity
    if xt3d:
        return "COMPLEX"
    if runtime.mf6_newton:
        return "MODERATE"
    return "SIMPLE"


def ims_options(runtime: Runtime) -> dict:
    """The optional IMS settings, only those set, so flopy keeps its presets."""
    r = runtime
    kw: dict = {}
    if r.mf6_backtracking_number is not None:
        kw["backtracking_number"] = int(r.mf6_backtracking_number)
    if r.mf6_inner_rclose is not None:
        kw["rcloserecord"] = [(float(r.mf6_inner_rclose), "")]
    if r.mf6_linear_acceleration is not None:
        kw["linear_acceleration"] = r.mf6_linear_acceleration
    if r.mf6_preconditioner_levels is not None:
        kw["preconditioner_levels"] = int(r.mf6_preconditioner_levels)
    if r.mf6_preconditioner_drop_tolerance is not None:
        kw["preconditioner_drop_tolerance"] = float(r.mf6_preconditioner_drop_tolerance)
    if r.mf6_reordering_method != "none":
        kw["reordering_method"] = r.mf6_reordering_method
    if r.mf6_under_relaxation is not None:
        kw["under_relaxation"] = r.mf6_under_relaxation
    return kw


def ats_perioddata(
    perlen: np.ndarray, nstp: np.ndarray, steady: np.ndarray, dtmin_s: float
) -> list:
    """The ATS period records of the transient periods, 0-based (v2 build_ats_perioddata):
    `(iper, dt0, dtmin, dtmax, dtadj, dtfailadj)`, dt0 and dtmax the step NSTP asked for,
    so ATS can only cut below it. Steady periods are left out.
    """
    declared = np.asarray(perlen, dtype=float) / np.asarray(nstp, dtype=float)
    return [
        (i, float(declared[i]), float(dtmin_s), float(declared[i]), ATS_DTADJ, ATS_DTFAILADJ)
        for i in range(int(declared.size))
        if not bool(steady[i])
    ]


def k_tensor_kwargs(model: Model) -> dict[str, np.ndarray]:
    """The K22 and angle arrays the flow sets, as NPF takes them; a tilt writes the three angles."""
    angles = model.angles or {}
    kw: dict[str, np.ndarray] = {
        name: np.asarray(angles[name], float)
        for name in ("angle1", "angle2", "angle3")
        if name in angles
    }
    if model.K22 is not None:
        kw["k22"] = np.asarray(model.K22, dtype=float)
    if any(name in kw for name in ("angle2", "angle3")):
        for name in ("angle1", "angle2", "angle3"):
            kw.setdefault(name, np.zeros_like(next(iter(kw.values()))))
    return kw


def areal_layer(idomain: np.ndarray) -> np.ndarray | None:
    """The top active layer per column when a pass-through cell needs one, else None (layer 0 serves)."""
    idomain = np.asarray(idomain)
    if not (idomain < 0).any():
        return None
    return np.maximum(columns.top_active_layer(idomain), 0)


def raised_cells(model: Model) -> np.ndarray:
    """Cells whose DISV top is raised: top active cell in layer 0, not open water (a lake keeps its ground)."""
    col = model.column
    raised = columns.top_active_layer(col.idomain) == 0
    if model.descent is not None:
        raised &= np.asarray(model.descent.lake_of) < 0
    return raised


def computational_top(ground: np.ndarray, bottom: np.ndarray, raised: np.ndarray) -> np.ndarray:
    """T' = G + (Dmax - D) on the raised cells, so every raised cell has the largest thickness.

    D = G - bottom. A deficit under 1 mm is zero, so a constant thickness gives G back.
    """
    top = np.asarray(ground, dtype=float).copy()
    if not raised.any():
        return top
    thickness = ground[raised] - bottom[raised]
    deficit = thickness.max() - thickness
    deficit[deficit < THICKNESS_TOLERANCE_M] = 0.0
    top[raised] = ground[raised] + deficit
    return top


def oriented(nodes: np.ndarray, vertices: np.ndarray) -> list[int]:
    """Nodes of a cell, padding dropped, in the clockwise order DISV reads."""
    nodes = np.asarray(nodes, dtype=np.int64)
    nodes = nodes[nodes >= 0]
    xy = vertices[nodes]
    x, y = xy[:, 0], xy[:, 1]
    area = 0.5 * float(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1)))
    if area <= 0:
        return [int(v) for v in nodes]
    return [int(nodes[0]), *(int(v) for v in nodes[:0:-1])]


def disv_geometry(model: Model) -> tuple[list, list]:
    """Vertices and cell2d rows of the DISV package, on any mesh engine.

    A Voronoi mesh is centered on its generators, so their seeds are the DISV centres;
    any other mesh writes the mean of the cell vertices, in the oriented order.
    """
    verts = np.asarray(model.grid.vertices, dtype=float)
    vertices = [[int(i), float(x), float(y)] for i, (x, y) in enumerate(verts)]
    centres = np.asarray(model.grid.centres, dtype=float)
    voronoi = model.grid.engine == "voronoi"
    cell2d = []
    for ic, cell in enumerate(model.grid.cells):
        nodes = oriented(cell, verts)
        if voronoi:
            xc, yc = float(centres[ic, 0]), float(centres[ic, 1])
        else:
            xy = verts[nodes]
            xc, yc = float(xy[:, 0].mean()), float(xy[:, 1].mean())
        cell2d.append([ic, xc, yc, len(nodes), *nodes])
    return vertices, cell2d


def fixed_heads(rows: list[FixedHead]) -> dict[tuple[int, int], np.ndarray]:
    """(layer, cell) -> head of each period of every fixed head, merged in the v2 side order."""
    heads = sorted(rows, key=lambda b: HEAD_ORDER.index(b.where))
    out: dict[tuple[int, int], np.ndarray] = {}
    for b in heads:
        for i, (layer, cell) in enumerate(zip(b.layers, b.cells, strict=True)):
            out[(int(layer), int(cell))] = np.asarray(b.head, dtype=float)[:, i]
    return out


def changing_periods(series: np.ndarray) -> list[int]:
    """Period 0 and each period whose row differs from the one before (MF6 keeps the last)."""
    series = np.atleast_2d(series)
    return [0] + [
        k for k in range(1, series.shape[0]) if not np.array_equal(series[k], series[k - 1])
    ]


def recharge_periods(model: Model) -> dict[int, float | np.ndarray]:
    """Recharge of each period that changes, a constant when uniform. A rate keeps its sign."""
    rates = np.asarray(model.recharge, dtype=float)
    spd: dict[int, float | np.ndarray] = {}
    previous = None
    for kper, row in enumerate(rates):
        if previous is not None and np.array_equal(row, previous):
            continue
        previous = row
        spd[kper] = float(row[0]) if np.all(row == row[0]) else row.copy()
    return spd


RECHARGE_BINARY_MIN_PERIODS = 64
"""Array periods of a long recharge or EVT record go to binary files from this count (v2)."""


def externalize_periods(spd: dict[int, float | np.ndarray], *, basename: str, package: str) -> dict:
    """The array periods of a record of 64 or more go to `basename.<package>.<kper>.bin`
    binary files with factor 1.0, read by MODFLOW 6 as OPEN/CLOSE (BINARY) with every digit;
    a period equal on every cell stays one CONSTANT value (v2 externalize_recharge_spd)."""
    if sum(1 for row in spd.values() if isinstance(row, np.ndarray)) < RECHARGE_BINARY_MIN_PERIODS:
        return spd
    return {
        kper: (
            row
            if not isinstance(row, np.ndarray)
            else {
                "factor": 1.0,
                "data": row,
                "filename": f"{basename}.{package}.{kper}.bin",
                "binary": True,
            }
        )
        for kper, row in spd.items()
    }


def sea_cells(model: Model) -> set[int]:
    """The cells of the fixed heads on the top (the sea and the streams): no drain there."""
    return {
        int(c)
        for b in model.boundaries
        if isinstance(b, FixedHead) and b.where == "top"
        for c in b.cells
    }


def well_flow_reduce_fraction(
    wells, base_top: np.ndarray, comp_top: np.ndarray, bottom: np.ndarray
) -> float:
    """The WEL AUTO_FLOW_REDUCE fraction that keeps 10% of the aquifer under a raised top."""
    cells = sorted({int(w.cell) for w in wells if int(w.layer) == 0})
    if not cells:
        return 0.1
    fraction = np.ones(np.asarray(base_top).size)
    raised = comp_top > base_top
    fraction[raised] = (base_top[raised] - bottom[raised]) / (comp_top[raised] - bottom[raised])
    return 0.1 * float(np.min(fraction[cells]))


def write_fixed_heads(gwf, model: Model, rows: list[FixedHead]) -> None:
    """The CHD package of the fixed heads, one period per head that changes."""
    import flopy

    chd = fixed_heads(rows)
    if not chd:
        return
    cells = list(chd)
    series = np.stack([chd[key] for key in cells], axis=1)
    flopy.mf6.ModflowGwfchd(
        gwf,
        stress_period_data={
            kper: [[kk, c, float(series[kper, j])] for j, (kk, c) in enumerate(cells)]
            for kper in changing_periods(series)
        },
        save_flows=True,
    )


def write_drains(gwf, model: Model, rows: list[Drain]) -> None:
    """The DRN package: every drain row in force at each period it changes. `mover` is
    set when a transfer starts from a drain, so the MVR rows can index the period-0 rows."""
    import flopy

    if not rows:
        return
    col = model.column
    sea = sea_cells(model)
    sets = [
        (
            [0] if d.periods is None else [int(k) for k in d.periods],
            np.atleast_2d(d.conductance),
        )
        for d in rows
    ]
    drn = {}
    for kper in sorted({k for periods, _ in sets for k in periods}):
        drn[kper] = [
            [0, int(c), float(e), float(q)]
            for d, (periods, conds) in zip(rows, sets, strict=True)
            for c, e, q in zip(
                d.cells,
                d.elevation,
                conds[np.searchsorted(periods, kper, "right") - 1],
                strict=True,
            )
            if col.idomain[0, c] > 0 and int(c) not in sea
        ]
    kw = {"mover": True} if any(t.from_kind == "drain" for t in model.transfers) else {}
    flopy.mf6.ModflowGwfdrn(gwf, pname="DRN", stress_period_data=drn, save_flows=True, **kw)


def write_wells(gwf, model: Model, runtime: Runtime, comp_top: np.ndarray) -> None:
    """The WEL package, every period, with the Newton flow reduction."""
    import flopy

    wells = model.wells
    if not wells:
        return
    nper = int(model.time.ends.size)
    spd = {
        kper: [[int(w.layer), int(w.cell), float(w.rate[kper])] for w in wells]
        for kper in range(nper)
    }
    kw: dict = {"stress_period_data": spd, "save_flows": True}
    if runtime.mf6_newton:
        col = model.column
        base = np.asarray(col.top, dtype=float)
        kw["auto_flow_reduce"] = well_flow_reduce_fraction(
            wells, base, comp_top, np.asarray(col.botm[0], dtype=float)
        )
    flopy.mf6.ModflowGwfwel(gwf, **kw)


def write_evaporation(gwf, model: Model, areal: np.ndarray | None, basename: str) -> None:
    """The EVTA package of the evaporation, one array per period that changes, externalized
    like the recharge when the record is long."""
    import flopy

    ev = model.evaporation
    if ev is None:
        return
    rate = np.asarray(ev.rate, dtype=float)
    spd: dict[int, np.ndarray] = {}
    previous = None
    for kper in range(rate.shape[0]):
        row = rate[kper]
        if previous is not None and np.array_equal(row, previous):
            continue
        previous = row
        spd[kper] = row.copy()
    kw: dict = {}
    if areal is not None:
        kw["ievt"] = areal
    flopy.mf6.ModflowGwfevta(
        gwf,
        surface=np.asarray(ev.surface, dtype=float),
        depth=float(ev.depth),
        rate=externalize_periods(spd, basename=basename, package="evta"),
        save_flows=True,
        pname="EVTA",
        **kw,
    )


def write_barriers(gwf, model: Model) -> None:
    """The HFB package: one row per barred (face, layer) of every barrier, period 0."""
    import flopy

    rows = [
        [(int(lay), int(ca)), (int(lay), int(cb)), float(h)]
        for b in model.barriers
        for ca, cb, lay, h in zip(b.cell_a, b.cell_b, b.layer, b.hydchr, strict=True)
    ]
    if rows:
        flopy.mf6.ModflowGwfhfb(gwf, pname="HFB", maxhfb=len(rows), stress_period_data={0: rows})


def _package_output_names(package) -> list[str]:
    """The files a package declares for MODFLOW 6 to write or read."""
    names: list[str] = []
    for block in package.blocks.values():
        for name, dataset in block.datasets.items():
            if name == "continuous":
                names.extend(str(n) for n in (dataset.get_data() or {}))
            elif name.endswith("filerecord"):
                rows = dataset.get_data()
                if rows is not None:
                    names.extend(str(row[0]) for row in rows)
    return names


def workspace_paths(sim) -> list[str]:
    """The absolute path of every file MODFLOW 6 opens for the flopy simulation `sim`."""
    sim_ws = str(sim.simulation_data.mfpath.get_sim_path())
    paths = [os.path.join(sim_ws, name) for name in ("mfsim.nam", "mfsim.lst")]
    for package in sim.sim_package_list:
        names = [package.filename, *_package_output_names(package)]
        paths.extend(os.path.join(sim_ws, name) for name in names)
    for model_name in sim.model_names:
        model = sim.get_model(model_name)
        model_ws = str(model.model_ws)
        namefile = str(model.name_file.filename)
        names = [namefile, f"{os.path.splitext(namefile)[0]}.lst"]
        for package in model.packagelist:
            names.append(package.filename)
            if package.package_type in GRID_PACKAGE_TYPES:
                names.append(f"{package.filename}.grb")
            names.extend(_package_output_names(package))
        paths.extend(os.path.join(model_ws, name) for name in names)
    return [os.path.abspath(path) for path in paths]


def refuse_long_paths(sim, *, windows: bool | None = None) -> None:
    """Refuse, on Windows, a workspace whose paths mf6 cannot open through its Fortran runtime."""
    on_windows = os.name == "nt" if windows is None else windows
    if not on_windows:
        return
    longest = max(workspace_paths(sim), key=len)
    if len(longest) <= WINDOWS_PATH_LIMIT:
        return
    raise SolverError(
        f"MODFLOW 6 cannot open {longest}: the path is {len(longest)} characters, and on "
        f"Windows mf6 opens no path longer than {WINDOWS_PATH_LIMIT}. Move the project to a "
        "shorter folder (for example C:\\hmp\\<project>) or give the simulation a shorter name.",
        code="E406",
    )


def write_sidecars(sim: Sim, *, auxiliary: bool = False) -> None:
    """The npz and json files the v2 leaves beside the MODFLOW files, for the extractor.

    An auxiliary model (the steady solve, a spin-up cycle) leaves no ground and no
    descent sidecar, as the v2 does; it keeps its flow properties and its chd roles.
    """
    model = sim.model
    folder = sim.folder
    name = sim.native["name"]
    col = model.column
    if not auxiliary:
        np.savez(folder / f"{name}.ground.npz", ground=np.asarray(col.top, dtype=np.float64))
    k = np.asarray(model.K, dtype=float)
    arrays = {
        "hydraulic_conductivity": k,
        "hydraulic_conductivity_k33": k33_of(k, model.K33, sim.options.process_specific.vka),
        "specific_yield": np.asarray(model.Sy, dtype=float),
        "specific_storage": np.asarray(model.Ss, dtype=float),
    }
    for key, values in k_tensor_kwargs(model).items():
        arrays[_TENSOR_SIDECAR_NAMES[key]] = values
    np.savez(
        folder / f"{name}.flow_properties.npz",
        **{
            key: np.atleast_2d(np.asarray(values, dtype=np.float64))
            for key, values in arrays.items()
        },
    )
    descent = model.descent
    if descent is not None and not auxiliary:
        payload: dict[str, np.ndarray] = {
            "receiver": np.asarray(descent.receiver, dtype=np.int64),
            "surface": np.asarray(descent.surface, dtype=np.float64),
            "base_level": np.asarray(descent.base_level, dtype=bool),
            "constant_head": np.asarray(descent.constant_head, dtype=bool),
            "raised": np.asarray(descent.raised, dtype=bool),
            "channel": np.asarray(descent.channel, dtype=bool),
            "pinned": np.asarray(descent.pinned, dtype=bool),
            "adjacency": np.asarray("shared_nodes"),
            "epsilon": np.asarray(float(descent.epsilon), dtype=np.float64),
            "dam_foot": np.asarray(descent.dam_foot, dtype=np.int64),
            "n_raised": np.asarray(int(descent.n_raised), dtype=np.int64),
            "n_lake_flooded": np.asarray(int(descent.n_lake_flooded), dtype=np.int64),
            "n_pinned_raised": np.asarray(int(descent.n_pinned_raised), dtype=np.int64),
            "n_channel": np.asarray(int(np.count_nonzero(descent.channel)), dtype=np.int64),
            "n_pinned": np.asarray(int(np.count_nonzero(descent.pinned)), dtype=np.int64),
            "max_raise_m": np.asarray(float(descent.max_raise_m), dtype=np.float64),
            "max_lake_flood_m": np.asarray(float(descent.max_lake_flood_m), dtype=np.float64),
            "max_pinned_raise_m": np.asarray(float(descent.max_pinned_raise_m), dtype=np.float64),
        }
        if descent.basin is not None:
            payload["basin"] = np.asarray(descent.basin, dtype=bool)
            payload["basin_outlet"] = np.asarray(
                -1 if descent.basin_outlet is None else int(descent.basin_outlet), dtype=np.int64
            )
            payload["basin_rule"] = np.asarray(str(descent.basin_rule))
            payload["basin_area_m2"] = np.asarray(
                float("nan") if descent.basin_area_m2 is None else float(descent.basin_area_m2),
                dtype=np.float64,
            )
            payload["basin_seeded_at_outlet"] = np.asarray(bool(descent.basin_seeded_at_outlet))
            if descent.catchment_fraction is not None:
                payload["catchment_fraction"] = np.asarray(
                    descent.catchment_fraction, dtype=np.float64
                )
        np.savez(folder / f"{name}.descent.npz", **payload)
    chd = [c for b in model.boundaries if isinstance(b, FixedHead) for c in b.cells]
    if chd:
        roles = {
            "cells_by_role": {"ocean": sorted(sea_cells(model)), "stream": []},
            "n_cells": int(col.botm.shape[1]),
        }
        (folder / f"{name}.chd_roles.json").write_text(json.dumps(roles))
    lak_sfr_meta = (sim.native.get("lak_sfr") or {}).get("meta") or {}
    for filename, payload in lak_sfr_meta.items():
        # the LAK and SFR observation sidecars the v2 writes at build (builders/sidecar.py)
        (folder / filename).write_text(json.dumps(payload, sort_keys=True))


def write(sim: Sim, *, auxiliary: bool = False) -> None:
    """Write the simulation files once and the sidecars beside them."""
    nat = sim.native
    refuse_long_paths(nat["flopy"])
    nat["flopy"].write_simulation(silent=True)
    write_sidecars(sim, auxiliary=auxiliary)
    nat["written"] = True


def start_record(model: Model, sim_name: str, top: np.ndarray, botm: np.ndarray, chd: dict):
    """What `ModflowGwfic` takes as `strt` for the start state (v2 build_start_heads).

    A `SolvedState` is set as it is, without the constant heads laid over it. A
    `PriorState` leaves as the record of a double precision binary file
    `<sim_name>.ic_strt.bin`, so a restart keeps every digit; the other states start
    from the rule they name, the top for a steady or cyclic start, all with the
    constant heads laid over.
    """
    initial = model.initial
    nlay, n = np.asarray(botm).shape
    if isinstance(initial, SolvedState):
        return np.array(initial.head, dtype=float).reshape(nlay, n)
    if isinstance(initial, PriorState):
        strt = restart_heads(initial.head, top=top, shape=(nlay, n))
    else:
        strt = start_heads(initial, top, botm)
    for (k, c), h in chd.items():
        strt[k, c] = h[0]
    if isinstance(initial, PriorState):
        return {
            "filename": f"{sim_name}.ic_strt.bin",
            "binary": True,
            "data": np.asarray(strt, dtype=np.float64),
            "iprn": -1,
        }
    return strt


def _assemble(
    model: Model, options: Options, call: Call, folder: Path, name: str, packages=None
) -> Sim:
    """Build the MODFLOW 6 simulation of a Model in memory, in `folder`, without writing."""
    import flopy

    if model.K is None or not np.all(np.isfinite(model.K)):
        raise SolverError("modflow6 reads K on every cell, set [flow.param.K]", code="E405")
    if model.grid.engine == "catchment":
        raise SolverError(
            "modflow6 solves a mesh of cells, and this model has the one-cell catchment mesh: "
            'use the linear_reservoir solver ([solver] backend = "linear_reservoir") for it',
            code="E407",
        )
    if options.runtime.mf6_ats and options.runtime.mf6_runner != "subprocess":
        raise SolverError(ATS_API_REFUSAL, code="E407")
    sim_name = safe_name(name)
    folder.mkdir(parents=True, exist_ok=True)
    rt, ps = options.runtime, options.process_specific
    col = model.column
    nlay, n = col.botm.shape
    top = np.asarray(col.top, dtype=float)
    ground = np.asarray(col.ground, dtype=float)
    exe = bin_dir() / binary_name(rt.mf6_executable_name)

    from flopy.mf6.data.mfstructure import MFStructure

    with STRUCTURE_LOCK:
        MFStructure()
    profile = {"profile_option": "DETAIL"} if options.runtime.mf6_profile else {}
    sim = flopy.mf6.MFSimulation(
        sim_name=sim_name, sim_ws=str(folder), exe_name=str(exe), **profile
    )
    sim.simulation_data.float_precision = FLOAT_PRECISION
    sim.simulation_data.float_characters = FLOAT_CHARACTERS
    t = model.time
    per = lengths(t)
    tdis_kw = (
        {"start_date_time": t.start.astype("datetime64[s]").item().isoformat()} if t.dated else {}
    )
    tdis = flopy.mf6.ModflowTdis(
        sim,
        nper=int(per.size),
        perioddata=[(float(per[i]), int(t.nstp[i]), float(t.tsmult[i])) for i in range(per.size)],
        time_units="seconds",
        **tdis_kw,
    )
    if rt.mf6_ats:
        ats = ats_perioddata(per, t.nstp, t.steady, rt.mf6_ats_dtmin_s)
        if ats:
            flopy.mf6.ModflowUtlats(tdis, maxats=len(ats), perioddata=ats)
    xt3d = xt3d_enabled(model, rt)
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
    newton = (
        (["NEWTON", "UNDER_RELAXATION"] if rt.mf6_newton_under_relaxation else ["NEWTON"])
        if rt.mf6_newton
        else None
    )
    gwf = flopy.mf6.ModflowGwf(
        sim,
        modelname=sim_name,
        save_flows=True,
        print_input=rt.mf_verbose,
        print_flows=rt.mf_verbose,
        newtonoptions=newton,
    )
    sim.register_ims_package(ims, [gwf.name])

    vertices, cell2d = disv_geometry(model)
    raised = raised_cells(model)
    comp_top = computational_top(top, col.botm[0], raised)
    flopy.mf6.ModflowGwfdisv(
        gwf,
        nlay=nlay,
        nvert=len(vertices),
        vertices=vertices,
        ncpl=n,
        cell2d=cell2d,
        top=comp_top,
        botm=np.asarray(col.botm, dtype=float),
        idomain=np.asarray(col.idomain, dtype=int),
        xorigin=0.0,
        yorigin=0.0,
        length_units="METERS",
    )

    chd = fixed_heads([b for b in model.boundaries if isinstance(b, FixedHead)])
    ic = flopy.mf6.ModflowGwfic(gwf, strt=start_record(model, sim_name, top, col.botm, chd))

    k = np.asarray(model.K, dtype=float)
    k33 = k33_of(k, model.K33, ps.vka)
    areal = areal_layer(col.idomain)
    flopy.mf6.ModflowGwfnpf(
        gwf,
        icelltype=np.ones((nlay,), dtype=int),
        k=k,
        k33=k33,
        **k_tensor_kwargs(model),
        xt3doptions=["XT3D"] if xt3d else None,
        save_specific_discharge=rt.save_specific_discharge,
        save_saturation=rt.save_saturation,
    )
    steady = np.asarray(t.steady, dtype=bool)
    flags = {"steady_state": {0: True}} if steady[0] else {"transient": {0: True}}
    for kper in range(1, steady.size):
        if steady[kper] != steady[kper - 1]:
            flags.setdefault("steady_state" if steady[kper] else "transient", {})[kper] = True
    flopy.mf6.ModflowGwfsto(
        gwf,
        sy=np.asarray(model.Sy, dtype=float),
        ss=np.asarray(model.Ss, dtype=float),
        iconvert=np.ones((nlay,), dtype=int),
        **flags,
    )
    rch_kw: dict = {}
    if areal is not None:
        rch_kw["irch"] = areal
    flopy.mf6.ModflowGwfrcha(
        gwf,
        recharge=externalize_periods(recharge_periods(model), basename=sim_name, package="rcha"),
        auxiliary=["CONCENTRATION"],
        aux={0: [np.zeros(n)]},
        pname="RCHA",
        **rch_kw,
    )
    write_evaporation(gwf, model, areal, sim_name)
    for cls, writer in (packages if packages is not None else BOUNDARY_PACKAGES).items():
        rows = [b for b in model.boundaries if isinstance(b, cls)]
        if rows:
            writer(gwf, model, rows)
    write_wells(gwf, model, rt, comp_top)
    write_barriers(gwf, model)
    lak_sfr_out = lak_sfr.add_packages(gwf, model, name, options)
    printrecord = [("HEAD", "LAST"), ("BUDGET", "ALL")] if rt.print_head else [("BUDGET", "ALL")]
    flopy.mf6.ModflowGwfoc(
        gwf,
        head_filerecord=f"{name}.hds",
        budget_filerecord=f"{name}.cbc",
        saverecord=[("HEAD", "LAST"), ("BUDGET", "ALL")],
        printrecord=printrecord,
    )
    native = {
        "name": name,
        "sim_name": sim_name,
        "ground": ground,
        "chd": sorted({c for _, c in chd}),
        "exe": exe,
        "flopy": sim,
        "gwf": gwf,
        "ic": ic,
        "lak_sfr": lak_sfr_out,
    }
    return Sim(
        model=model, options=options, call=call, solver=__name__, native=native, folder=folder
    )


def _mean_periods(values: np.ndarray, weights: np.ndarray) -> np.ndarray:
    """The duration-weighted mean of a per-period array, reshaped to one period."""
    rows = np.asarray(values, dtype=float)
    w = np.asarray(weights, dtype=float)[: rows.shape[0]]
    return np.average(rows, axis=0, weights=w).reshape(1, *rows.shape[1:])


def steady_model(model: Model, start: SteadyStart) -> Model:
    """The model of the auxiliary steady solve (v2 steady_variant): one steady period
    spanning the run, the forcings averaged over the run's periods, a start from the top."""
    time = model.time
    n = np.asarray(model.column.botm).shape[1]
    rates = model.recharge if model.recharge is not None else np.zeros((time.ends.size, n))
    axis, row = steady_period(time, rates, start)
    w = lengths(time)
    lakes = tuple(
        dataclasses.replace(
            lake, forcings={k: _mean_periods(v, w) for k, v in lake.forcings.items()}
        )
        for lake in model.lakes
    )
    keys = ("inflow", "runoff", "rainfall", "evaporation")
    rivers = tuple(
        dataclasses.replace(
            net,
            **{
                k: _mean_periods(getattr(net, k), w)
                for k in keys
                if getattr(net, k, None) is not None
            },
        )
        for net in model.rivers
    )
    ev = model.evaporation
    evaporation = None if ev is None else dataclasses.replace(ev, rate=_mean_periods(ev.rate, w))
    wells = tuple(
        dataclasses.replace(well, rate=_mean_periods(well.rate, w)) for well in model.wells
    )
    drains = []
    others = []
    for b in model.boundaries:
        if isinstance(b, Drain):
            cond = np.asarray(b.conductance)
            mean = _mean_periods(cond, w) if cond.ndim == 2 and cond.shape[0] == w.size else cond
            drains.append(dataclasses.replace(b, conductance=mean, periods=None))
        else:
            others.append(b)
    return dataclasses.replace(
        model,
        time=axis,
        recharge=row,
        initial=HeadRule("top"),
        lakes=lakes,
        rivers=rivers,
        evaporation=evaporation,
        wells=wells,
        boundaries=tuple(others + drains),
    )


def _auxiliary_options(options: Options, name: str, exe: Path) -> Options:
    """The options of an auxiliary solve (v2 _modflow_config_for_steady_initialization):
    its IMS closes at a millimetre and iterates at least 1000 times, Newton with BICGSTAB."""
    rt = options.runtime
    update = {
        "mf6_executable_name": str(exe),
        "mf6_outer_dvclose": max(rt.mf6_outer_dvclose, 1e-3),
        "mf6_inner_dvclose": max(rt.mf6_inner_dvclose, 1e-3),
        "mf6_outer_maximum": max(rt.mf6_outer_maximum, 1000),
        "mf6_inner_maximum": max(rt.mf6_inner_maximum, 1000),
        "mf6_newton": True,
        "mf6_newton_under_relaxation": True,
        "mf6_enable_rewet": False,
        "mf6_linear_acceleration": "BICGSTAB",
    }
    return options.model_copy(update={"name": name, "runtime": rt.model_copy(update=update)})


def _solve_auxiliary(
    model: Model, options: Options, call: Call, folder: Path, name: str
) -> np.ndarray:
    """Build, write and run one auxiliary simulation in `folder`, return its final heads."""
    exe = bin_dir() / binary_name(options.runtime.mf6_executable_name)
    aux_options = _auxiliary_options(options, name, exe)
    sim = _assemble(model, aux_options, call, folder, name)
    write(sim, auxiliary=True)
    limit = aux_options.runtime.solve_time_limit_s
    if limit is None and call.bounds.seconds is not None:
        limit = float(call.bounds.seconds)
    sim.native["stdout"] = execute(sim.native["exe"], folder, call, limit)
    nlay, n = np.asarray(model.column.botm).shape
    heads, _, _ = out.heads(folder / f"{name}.hds", nlay, n)
    return heads[-1]


def _steady_start_heads(sim: Sim, model: Model, options: Options, call: Call) -> np.ndarray:
    """Run the auxiliary steady solve and return its final heads (v2 steady initialization)."""
    folder = sim.folder / STEADY_FOLDER / "ssic"
    head = _solve_auxiliary(steady_model(model, model.initial), options, call, folder, "ssic")
    np.savez(
        sim.folder / "_steady_state_initial_conditions.npz",
        head_m=head,
        solver=np.asarray(["modflow6"]),
        source=np.asarray(["flow.ic.steady_state"]),
    )
    return head


def _cyclic_spinup(sim: Sim, model: Model, options: Options, call: Call) -> tuple[np.ndarray, dict]:
    """Repeat the run's own periods until heads and lake stages settle (v2 spin-up): each
    cycle runs in its own folder beside the main one, from the final state of the cycle
    before, its lakes at the stages that cycle ended on."""
    strategy = model.initial.strategy
    lake_ids = [lake.id for lake in model.lakes]
    seed = None
    if strategy.first_cycle_from == "steady_state":
        seed = _steady_start_heads(sim, model, options, call)
    previous = None
    previous_stages: dict[str, float] = {}
    stages: dict[str, float] = {}
    head = None
    for cycle in range(int(strategy.max_cycles)):
        check_stop(call)
        start = (
            SolvedState(head=seed, solver="modflow6", lake_stages=stages)
            if seed is not None
            else HeadRule("top")
        )
        name = f"cyc{cycle}"
        folder = sim.folder / f"{CYCLE_FOLDER_PREFIX}{cycle}" / name
        head = _solve_auxiliary(
            dataclasses.replace(model, initial=start), options, call, folder, name
        )
        if lake_ids:
            stages = dict(zip(lake_ids, out.final_lake_stages(folder, name, lake_ids), strict=True))
        if cycles_settled(
            previous,
            head,
            tol_head_m=strategy.tol_head_m,
            previous_stages=previous_stages,
            current_stages=stages,
        ):
            break
        previous, previous_stages = head, stages
        seed = head
    return head, stages


def _apply_initial_states(sim: Sim) -> None:
    """Run the auxiliary solves a steady or cyclic start asks for, set their state on the built model."""
    model = sim.model
    initial = model.initial
    if not isinstance(initial, SteadyStart | CyclicStart):
        return
    if bool(np.all(np.asarray(model.time.steady, dtype=bool))):
        return  # a steady run needs no auxiliary solve
    if isinstance(initial, SteadyStart):
        head = _steady_start_heads(sim, model, sim.options, sim.call)
        sim.native["ic"].strt.set_data(head)
        return
    head, stages = _cyclic_spinup(sim, model, sim.options, sim.call)
    sim.native["ic"].strt.set_data(head)
    lak = sim.native["gwf"].get_package("LAK")
    if lak is not None and stages:
        lak_sfr.apply_lake_stages(lak, stages)


def build(model: Model, options: Options, call: Call, upstream=(), packages=None) -> Sim:
    """Build the MODFLOW 6 simulation of a Model, run its auxiliary starts, write its files."""
    folder = Path(call.root) / ".hmp" / "work" / uuid.uuid4().hex[:12] / options.name
    sim = _assemble(model, options, call, folder, options.name, packages)
    _apply_initial_states(sim)
    write(sim)
    return sim


def _tensor_set(model: Model) -> dict[str, bool]:
    angles = model.angles or {}
    return {
        "K22": model.K22 is not None,
        **{a: a in angles for a in ("angle1", "angle2", "angle3")},
    }


def rerun(sim: Sim, model: Model, call: Call) -> Sim | None:
    """Solve `model` again from a solved `sim` when only K or Sy moved, else None (v2 rerun).

    The copied folder is loaded again with flopy, so the rerun never shares the flopy
    objects of `sim`; only NPF and STO are rewritten, so the files are a build of `model`.
    None means a build is needed (unsolved run, K-dependent start, another member moved,
    K tensor shape change, an XT3D switch).
    """
    nat = sim.native
    if not nat.get("written") or nat.get("heads") is None:
        return None
    if not isinstance(model.initial, HeadRule | PriorState) or len(nat["flopy"].model_names) > 1:
        return None
    moved = changed(sim.model, model)
    rt = sim.options.runtime
    if not moved <= MUTABLE or _tensor_set(model) != _tensor_set(sim.model):
        return None  # another member moved, or the K tensor gains or loses an array (v2)
    if xt3d_enabled(model, rt) != xt3d_enabled(sim.model, rt):
        return None
    import flopy

    name = nat["name"]
    folder = Path(call.root) / ".hmp" / "work" / uuid.uuid4().hex[:12] / name
    folder.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(sim.folder, folder)
    with STRUCTURE_LOCK:
        loaded = flopy.mf6.MFSimulation.load(
            sim_name=str(nat["sim_name"]), sim_ws=str(folder), verbosity_level=0
        )
        loaded.simulation_data.float_precision = FLOAT_PRECISION
        loaded.simulation_data.float_characters = FLOAT_CHARACTERS
    gwf = loaded.get_model(next(iter(loaded.model_names)))
    ps = sim.options.process_specific
    if moved & {"K", "K33", "K22", "angles"}:
        npf = gwf.get_package("NPF")
        k = np.asarray(model.K, dtype=float)
        npf.k.set_data(k)
        npf.k33.set_data(k33_of(k, model.K33, ps.vka))
        for key, values in k_tensor_kwargs(model).items():
            getattr(npf, key).set_data(values)
        npf.write()
    if moved & {"Sy", "Ss"}:
        sto = gwf.get_package("STO")
        sto.sy.set_data(np.asarray(model.Sy, dtype=float))
        sto.ss.set_data(np.asarray(model.Ss, dtype=float))
        sto.write()
    fresh = {k: v for k, v in nat.items() if k not in ("heads", "times", "stamps", "stdout")}
    fresh.update(flopy=loaded, gwf=gwf, ic=gwf.get_package("IC"), written=True)
    out_sim = Sim(
        model=model, options=sim.options, call=call, solver=__name__, native=fresh, folder=folder
    )
    write_sidecars(out_sim)
    return out_sim


def execute(exe: Path, folder: Path, call: Call, limit_s: float | None) -> str:
    """Run the binary in its folder, polling the stop flag. Return its output."""
    if not exe.is_file():
        raise SolverError(
            f"the MODFLOW 6 binary {exe} is missing, install it in {exe.parent}", code="E403"
        )
    proc = subprocess.Popen(  # its own process group, so a stop or a time limit kills it all
        [str(exe)],
        cwd=folder,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env={**os.environ, "FORT_BUFFERED": "TRUE"},
        text=True,
        **group_options(),
    )
    started = clock_time.monotonic()
    try:
        while True:
            try:
                text, _ = proc.communicate(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                if limit_s is not None and clock_time.monotonic() - started > limit_s:
                    raise SolverError(
                        f"MODFLOW 6 ran over {limit_s} s, "
                        "raise solve_time_limit_s or the seconds of the call",
                        code="E402",
                    ) from None
                check_stop(call)
    except BaseException:
        # a time limit, a stop or Ctrl-C (which its own group no longer receives) ends it all
        kill_process_tree(proc.pid)
        proc.communicate()
        raise
    if "normal termination" not in text.lower():
        tail = " ".join(text.strip().splitlines()[-3:])
        raise SolverError(
            f"MODFLOW 6 did not end normally ({tail}), read the listing in {folder}", code="E401"
        )
    return text


def run(sim: Sim, on_step=None) -> Sim:
    """Run MODFLOW 6 and read the saved heads.

    The subprocess runner shows `on_step` each saved period after the run. The api runner
    (libmf6) shows it each time step while the run goes on.
    """
    if not sim.native.get("written"):
        write(sim)
    nat, rt = sim.native, sim.options.runtime
    nlay, n = sim.model.column.botm.shape
    if rt.mf6_runner == "api":
        from hydromodpy.solvers._mf6_run import run_api

        limit = rt.mf6_api_timeout_s
        if limit is None and sim.call.bounds.seconds is not None:
            limit = float(sim.call.bounds.seconds)
        lib = bin_dir() / binary_name("libmf6", library=True)
        nat["stdout"] = run_api(sim.folder, lib, sim.call, nlay, n, on_step=on_step, limit_s=limit)[
            "stdout"
        ]
    else:
        limit = rt.solve_time_limit_s
        if limit is None and sim.call.bounds.seconds is not None:
            limit = float(sim.call.bounds.seconds)
        nat["stdout"] = execute(nat["exe"], sim.folder, sim.call, limit)
    heads, times, stamps = out.heads(sim.folder / f"{nat['name']}.hds", nlay, n)
    nat["heads"], nat["times"], nat["stamps"] = heads, times, stamps
    if rt.mf6_profile:
        from hydromodpy.solvers._mf6_run import add_profile, profile_tree

        add_profile(sim.call.clock, profile_tree(sim.folder / "mfsim.lst"))
    if on_step is not None and rt.mf6_runner != "api":
        previous = 0.0
        for i, t in enumerate(times):
            view = heads[i].view()
            view.setflags(write=False)
            on_step(
                StepView(
                    time=float(t),
                    dt=float(t - previous),
                    iteration=i,
                    head=view,
                    residual=None,
                    native=None,
                )
            )
            previous = float(t)
    return sim


def read(sim: Sim, store, keep=None) -> None:
    """Hand every output of the run to the store (`_mf6_read.write`)."""
    out.write(sim, store, keep)


def observe(sim: Sim, requests) -> dict[str, np.ndarray]:
    """One batch of `Request` after a run (`_mf6_read.observe`)."""
    return out.observe(sim, requests)


def locate(sim: Sim, x: float, y: float) -> tuple[int, int, int] | None:
    """The (layer, 0, cell) that holds (x, y) on the mesh the run wrote."""
    return out.locate(sim, x, y)


def top_active_layer(sim: Sim, row: int, col: int) -> int | None:
    """The first active layer of a column, from the run's idomain."""
    return out.top_active_layer(sim, row, col)


BOUNDARY_PACKAGES = {FixedHead: write_fixed_heads, Drain: write_drains}
"""Boundary class of a `model.boundaries` row -> the function that writes its package."""
