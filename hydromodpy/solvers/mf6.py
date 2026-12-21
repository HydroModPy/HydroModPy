"""MODFLOW 6 flow: a DISV groundwater flow model written by flopy and run as a subprocess.

The build writes the simulation into a work folder, `<root>/.hmp/work/<id>/<name>`, which
`runs.record` moves into the run folder as `solver/<name>`. The inputs follow the v2 to
the digit: 15 decimals per float, Newton with under relaxation, drains on the ground,
recharge as arrays, one saved head per period and the budget of every step.

`sim.native` is a dict: `name` (raw model name), `sim_name` (the MODFLOW name, 16
characters at most), `ground` (n,), `chd` (cells with a fixed head), then after the run
`heads` (time, nlay, n) float64, `stamps` (kstp, kper of each saved head), `stdout`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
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
from hydromodpy.model import Model
from hydromodpy.model.boundaries import Drain, FixedHead
from hydromodpy.model.column import modflow_column
from hydromodpy.model.initial import HeadRule, start_heads
from hydromodpy.model.properties import k33_of
from hydromodpy.platform import bin_dir, binary_name, group_options, kill_process_tree
from hydromodpy.solvers import Sim, StepView
from hydromodpy.solvers import _mf6_read as out
from hydromodpy.time import ends_epoch_s, lengths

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
        "drain_band_depth_m",
        "drain_bed_thickness_m",
        "drain_conductance_floor_m2_s",
        "recharge",
        "head_rule",
        "properties",
        "layers",
    }
)
MESHES = frozenset({"regular"})
COLUMN = modflow_column
MUTABLE = frozenset()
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

# flopy publishes its MFStructure singleton before it fills it, so two threads building
# a first simulation race and one gets empty structures. One load under this lock first.
STRUCTURE_LOCK = threading.Lock()
"""A thickness deficit below this counts as zero when the computational top is raised."""

HEAD_ORDER = ("top", "west", "east", "north", "south")
"""Order in which the v2 merges the fixed heads (sea first, then the sides), a later one wins a cell."""


class Runtime(BaseModel):
    """[solver.modflow6.runtime] how MODFLOW 6 is called and how IMS converges."""

    model_config = ConfigDict(extra="forbid")
    mf6_executable_name: str = Field("mf6", description="Name of the binary in the binary folder.")
    ims_print_option: Literal["NONE", "SUMMARY", "ALL"] = "NONE"
    print_head: bool = Field(False, description="Print the head of each period in the listing.")
    save_specific_discharge: bool = True
    save_saturation: bool = True
    mf6_runner: Literal["subprocess", "api"] = "subprocess"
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
    digest = hashlib.sha1(str(name).encode("utf-8")).hexdigest()[:6]
    return f"{text[: max_len - 7]}_{digest}"


def ims_complexity(runtime: Runtime) -> str:
    """The IMS complexity: a SIMPLE asked under Newton becomes MODERATE, as in the v2."""
    if runtime.mf6_ims_complexity == "SIMPLE" and runtime.mf6_newton:
        return "MODERATE"
    return runtime.mf6_ims_complexity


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
    """Nodes of a cell in the clockwise order DISV reads."""
    xy = vertices[nodes]
    x, y = xy[:, 0], xy[:, 1]
    area = 0.5 * float(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1)))
    if area <= 0:
        return [int(v) for v in nodes]
    return [int(nodes[0]), *(int(v) for v in nodes[:0:-1])]


def disv_geometry(model: Model) -> tuple[list, list]:
    """Vertices and cell2d rows of the DISV package."""
    verts = np.asarray(model.grid.vertices, dtype=float)
    vertices = [[int(i), float(x), float(y)] for i, (x, y) in enumerate(verts)]
    cell2d = []
    for ic, cell in enumerate(model.grid.cells):
        nodes = oriented(np.asarray(cell, dtype=np.int64), verts)
        xc, yc = verts[nodes][:, 0].mean(), verts[nodes][:, 1].mean()
        cell2d.append([ic, float(xc), float(yc), len(nodes), *nodes])
    return vertices, cell2d


def fixed_heads(model: Model) -> dict[tuple[int, int], np.ndarray]:
    """(layer, cell) -> head of each period of every fixed head, merged in the v2 side order."""
    heads = [b for b in model.boundaries if isinstance(b, FixedHead)]
    heads.sort(key=lambda b: HEAD_ORDER.index(b.where))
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


def build(model: Model, options: Options, call: Call, upstream=()) -> Sim:
    """Write the MODFLOW 6 simulation of a Model into a fresh work folder."""
    import flopy

    if not isinstance(model.initial, HeadRule):
        raise SolverError(
            "modflow6 starts from a head rule in this version, a steady start comes later",
            code="E407",
        )
    if options.runtime.mf6_ats or options.runtime.mf6_runner != "subprocess":
        raise SolverError("modflow6 runs as a subprocess without ATS in this version", code="E407")
    if model.K is None or not np.all(np.isfinite(model.K)):
        raise SolverError("modflow6 reads K on every cell, set [flow.param.K]", code="E405")
    if model.evaporation is not None and np.any(np.asarray(model.evaporation.rate) != 0.0):
        raise SolverError(
            "modflow6 writes no EVT package in this version, so the evaporation of this project "
            "(a negative recharge or an ETP) would be lost: make the recharge non-negative and "
            "remove the ETP.",
            code="E407",
        )
    name = options.name
    sim_name = safe_name(name)
    folder = Path(call.root) / ".hmp" / "work" / uuid.uuid4().hex[:12] / name
    folder.mkdir(parents=True)
    rt, ps = options.runtime, options.process_specific
    col = model.column
    nlay, n = col.botm.shape
    ground = np.asarray(col.ground, dtype=float)
    exe = bin_dir() / binary_name(rt.mf6_executable_name)

    from flopy.mf6.data.mfstructure import MFStructure

    with STRUCTURE_LOCK:
        MFStructure()
    sim = flopy.mf6.MFSimulation(sim_name=sim_name, sim_ws=str(folder), exe_name=str(exe))
    sim.simulation_data.float_precision = FLOAT_PRECISION
    sim.simulation_data.float_characters = FLOAT_CHARACTERS
    t = model.time
    per = lengths(t)
    tdis = (
        {"start_date_time": t.start.astype("datetime64[s]").item().isoformat()} if t.dated else {}
    )
    flopy.mf6.ModflowTdis(
        sim,
        nper=int(per.size),
        perioddata=[(float(per[i]), int(t.nstp[i]), float(t.tsmult[i])) for i in range(per.size)],
        time_units="seconds",
        **tdis,
    )
    ims = flopy.mf6.ModflowIms(
        sim,
        print_option=rt.ims_print_option,
        complexity=ims_complexity(rt),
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
    raised = col.idomain[0] > 0
    top = computational_top(ground, col.botm[0], raised)
    flopy.mf6.ModflowGwfdisv(
        gwf,
        nlay=nlay,
        nvert=len(vertices),
        vertices=vertices,
        ncpl=n,
        cell2d=cell2d,
        top=top,
        botm=np.asarray(col.botm, dtype=float),
        idomain=np.asarray(col.idomain, dtype=int),
        xorigin=0.0,
        yorigin=0.0,
        length_units="METERS",
    )
    np.savez(folder / f"{name}.ground.npz", ground=ground)

    chd = fixed_heads(model)
    strt = start_heads(model.initial, ground, np.asarray(col.botm, dtype=float))
    for (k, c), h in chd.items():
        strt[k, c] = h[0]
    flopy.mf6.ModflowGwfic(gwf, strt=strt)

    k = np.asarray(model.K, dtype=float)
    flopy.mf6.ModflowGwfnpf(
        gwf,
        icelltype=np.ones((nlay,), dtype=int),
        k=k,
        k33=k33_of(k, model.K33, ps.vka),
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
    np.savez(
        folder / f"{name}.flow_properties.npz",
        hydraulic_conductivity=np.atleast_2d(k),
        hydraulic_conductivity_k33=np.atleast_2d(k33_of(k, model.K33, ps.vka)),
        specific_yield=np.atleast_2d(np.asarray(model.Sy, dtype=float)),
        specific_storage=np.atleast_2d(np.asarray(model.Ss, dtype=float)),
    )
    flopy.mf6.ModflowGwfrcha(
        gwf,
        recharge=recharge_periods(model),
        auxiliary=["CONCENTRATION"],
        aux={0: [np.zeros(n)]},
        pname="RCHA",
    )
    drains = [b for b in model.boundaries if isinstance(b, Drain)]
    # the v2 drains every open column but the sea; a side head keeps its drain
    sea = {
        int(c)
        for b in model.boundaries
        if isinstance(b, FixedHead) and b.where == "top"
        for c in b.cells
    }
    if drains:
        # MF6 replaces the whole list at a period, so each period lists every drain row in force.
        sets = [
            (
                [0] if d.periods is None else [int(k) for k in d.periods],
                np.atleast_2d(d.conductance),
            )
            for d in drains
        ]
        drn = {}
        for kper in sorted({k for periods, _ in sets for k in periods}):
            drn[kper] = [
                [0, int(c), float(e), float(q)]
                for d, (periods, rows) in zip(drains, sets, strict=True)
                for c, e, q in zip(
                    d.cells,
                    d.elevation,
                    rows[np.searchsorted(periods, kper, "right") - 1],
                    strict=True,
                )
                if col.idomain[0, c] > 0 and int(c) not in sea
            ]
        flopy.mf6.ModflowGwfdrn(gwf, pname="DRN", stress_period_data=drn, save_flows=True)
    if chd:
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
        roles = {"cells_by_role": {"ocean": sorted(sea), "stream": []}, "n_cells": int(n)}
        (folder / f"{name}.chd_roles.json").write_text(json.dumps(roles))
    printrecord = [("HEAD", "LAST"), ("BUDGET", "ALL")] if rt.print_head else [("BUDGET", "ALL")]
    flopy.mf6.ModflowGwfoc(
        gwf,
        head_filerecord=f"{name}.hds",
        budget_filerecord=f"{name}.cbc",
        saverecord=[("HEAD", "LAST"), ("BUDGET", "ALL")],
        printrecord=printrecord,
    )
    sim.write_simulation(silent=True)
    native = {
        "name": name,
        "sim_name": sim_name,
        "ground": ground,
        "chd": sorted({c for _, c in chd}),
        "exe": exe,
    }
    return Sim(
        model=model, options=options, call=call, solver=__name__, native=native, folder=folder
    )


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
    """Run MODFLOW 6 and read the saved heads. `on_step` sees each saved period after the run."""
    nat = sim.native
    limit = sim.options.runtime.solve_time_limit_s
    if limit is None and sim.call.bounds.seconds is not None:
        limit = float(sim.call.bounds.seconds)
    nat["stdout"] = execute(nat["exe"], sim.folder, sim.call, limit)
    nlay, n = sim.model.column.botm.shape
    heads, times, stamps = out.heads(sim.folder / f"{nat['name']}.hds", nlay, n)
    nat["heads"], nat["times"], nat["stamps"] = heads, times, stamps
    if on_step is not None:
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
    """Hand the heads, the per-cell budget, the budget tables and the metrics to the store."""
    import pandas as pd

    nat = sim.native
    model = sim.model
    nlay, n = model.column.botm.shape
    heads = nat["heads"]
    store.write_time(ends_epoch_s(model.time)[: heads.shape[0]])
    if keep is None or "head" in keep:
        store.write_field("head", heads)
    terms, order = out.budget(sim.folder / f"{nat['name']}.cbc", nat["stamps"], nlay, n)
    for term in order:
        if keep is None or term in keep:
            store.write_field(term, terms[term])
    store.write_table("budgets", out.budget_rows(terms, order))
    listing = sim.folder / f"{nat['sim_name']}.lst"
    store.write_table("mass_balance", out.listing_balance(listing, nat["stamps"]))
    found = out.listing_discrepancies(listing)
    if found:
        # station_id is the process of the run, which the record of the run knows
        metrics = pd.DataFrame(
            {
                "metric": [
                    "water_budget_percent_discrepancy",
                    "water_budget_worst_percent_discrepancy",
                ],
                "value": [found[-1], max(found, key=abs)],
            }
        )
        store.write_table("metrics", metrics.assign(station_id=None, variable="runtime"))
    flow = {
        "hydraulic_conductivity": model.K,
        "hydraulic_conductivity_k33": k33_of(
            np.asarray(model.K, dtype=float), model.K33, sim.options.process_specific.vka
        ),
        "specific_yield": model.Sy,
        "specific_storage": model.Ss,
    }
    for name, values in flow.items():
        if keep is None or name in keep:
            store.write_field(name, np.asarray(values, dtype=np.float64))
    at = str(model.time.ends[-1].astype("datetime64[s]")) if model.time.dated else None
    store.write_state("head", heads[-1], {"at": at})
    store.write_state("lake_stage", np.zeros(0), {"at": at})
