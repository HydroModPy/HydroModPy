"""MODFLOW-NWT flow on a regular grid, run as the `mfnwt` binary in a subprocess.

MODFLOW-NWT (Niswonger, Prudic & Regan 2011, USGS TM 6-A37) solves the saturated flow
equation on the DIS grid,

    d/dx (K dh/dx) + d/dy (K dh/dy) + d/dz (Kv dh/dz) + R = Ss dh/dt (+ Sy dh/dt unconfined),

through the packages written here: BAS6 (active cells, start heads), UPW (K, Kv, Sy, Ss),
RCH (recharge rate), EVT (evapotranspiration, its extinction depth the Model's), DRN
(Q = C (h - elev), one row per drain the Model holds), CHD (fixed head), WEL (well rate),
OC, and LMT, the flow between the cells, when `runtime.lmt.write` asks it for MT3DMS. A `SteadyStart` first
solves one auxiliary steady model in `<folder>/_steady_state_initialization`, forced by
the duration-weighted mean of every time-varying forcing of the run
(`model.initial.steady_forcing`), and starts the run from its final head.

Units are SI end to end: the run is in seconds (ITMUNI 1), so heads are in m, rates in
m/s, well rates and budget fluxes in m3/s, and the Model arrays go into the packages
unchanged. `build` returns a Sim whose `native` holds "flopy" (the in-memory model),
"name", "sim_name" (whitespace collapsed, the Fortran runtime truncates a name file at
the first blank), "exe", "ibound", then after the run "heads", "times", "stamps",
"stdout". `write(sim)` writes the input files; `run` writes
them when they are not written yet, runs `mfnwt` in its own process group and reads the
saved heads.
"""

from __future__ import annotations

import re
from pathlib import Path

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator

from hydromodpy.call import Call
from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.model import Model
from hydromodpy.model.boundaries import Drain, FixedHead, by_precedence
from hydromodpy.model.column import SgridOptions, modflow_column
from hydromodpy.model.column import top_active_layer as column_top_active_layer
from hydromodpy.model.initial import SteadyStart, start_heads, steady_forcing
from hydromodpy.platform import bin_dir, binary_name
from hydromodpy.solvers import (
    DEPTH_REFUSAL,
    EXTINCTION_DEPTH_M,
    Request,
    Sim,
    StepView,
    execute,
    work_folder,
)
from hydromodpy.solvers import _mf6_read as mf6_read
from hydromodpy.time import ends_epoch_s, lengths
from hydromodpy.units import Length

KIND = "flow"
REQUIRES = ()
SUPPORTS = frozenset(
    "west_side east_side north_side south_side ocean drainage sink_fill "
    "drain_band_depth_m drain_bed_thickness_m drain_conductance_floor_m2_s "
    "head_rule steady_start recharge wells etp properties layers".split()
)
"""The traits of [flow] and [domain] this solver honors; the rest are refused by `rules`."""

MESHES = frozenset({"regular"})
COLUMN = modflow_column
MUTABLE = frozenset()
WRITES = tuple(
    "head recharge drain evapotranspiration constant_head well storage "
    "idomain layer_thickness budgets mass_balance metrics".split()
)

ITMUNI_SECONDS = 1
"""The DIS time unit the run writes: seconds, the launcher unit, so SI rates go unchanged."""

LENUNI_METERS = 2
"""The DIS length unit the run writes: metres."""

FLUXTOL_M3_S = 500.0 / 86400.0
"""The NWT flux closure in m3/s: 500 m3/day, the MODFLOW-NWT default."""

NOT_A_FLUX_RECORDS = frozenset(
    (
        "FLOW RIGHT FACE",
        "FLOW FRONT FACE",
        "FLOW LOWER FACE",
        "FLOW-JA-FACE",
        "DATA-SPDIS",
        "DATA-SAT",
    )
)
"""Budget records that are intercell flows or diagnostics, not a volumetric stress flux."""

Z_INTERFACE_ATTRS = {
    "long_name": "Altitude of layer interfaces",
    "units": "m",
    "standard_name": "altitude",
    "positive": "up",
}
"""The attrs of `mesh/z_interfaces`, as the pipeline writes them for the other solvers."""


def safe_name(name: str) -> str:
    """The MODFLOW-NWT name of a model: whitespace collapsed to underscores."""
    return re.sub(r"\s+", "_", str(name).strip())


def _grid_geometry(model: Model) -> tuple[int, int, np.ndarray, np.ndarray, float, float]:
    """(nrow, ncol, delr, delc, xul, yul) of the regular grid the DIS package reads."""
    grid = model.grid
    nrow, ncol = grid.shape
    verts = np.asarray(grid.vertices, dtype=float)
    xmin, xmax = float(verts[:, 0].min()), float(verts[:, 0].max())
    ymin, ymax = float(verts[:, 1].min()), float(verts[:, 1].max())
    delr = np.full(ncol, (xmax - xmin) / ncol, dtype=float)
    delc = np.full(nrow, (ymax - ymin) / nrow, dtype=float)
    return nrow, ncol, delr, delc, xmin, ymax


def _package_periods(rates: np.ndarray, nrow: int, ncol: int) -> dict[int, object]:
    """One entry per stress period of a rate array: a float when the row is uniform, else its (nrow, ncol) array."""
    rates = np.asarray(rates, dtype=float)
    by_period: dict[int, object] = {}
    for kper, row in enumerate(rates):
        row = np.asarray(row, dtype=float).reshape(-1)
        by_period[kper] = float(row[0]) if np.all(row == row[0]) else row.reshape(nrow, ncol).copy()
    return by_period


def _bas_payload(model: Model, nrow: int, ncol: int) -> tuple[np.ndarray, np.ndarray, dict | None]:
    """The BAS6 ibound and strt arrays, and the CHD stress periods of the fixed heads.

    A side whose head comes from a scalar value (`FixedHead.static`) is constant-head:
    its cells get ibound -1 and no CHD package, even when a forcing repeats the same head
    every period. A head that changes writes CHD rows, one per layer, cell and period.
    They are written in the order of `by_precedence`: the sea wins a cell that a stream or a
    side also claims. A constant head holds its whole column. Side cells always start at
    their first head.
    """
    col = model.column
    nlay, n = col.botm.shape
    idomain = np.asarray(col.idomain)
    if (idomain < 0).any():
        raise ConfigError(
            "idomain -1 pass-through cells are a MODFLOW 6 feature; set "
            '[domain.layers] pinch_out = "keep_min_thickness" or run MODFLOW 6',
            code="E101",
        )
    ibound = np.where(idomain > 0, 1, 0).astype(np.int64).reshape(nlay, nrow, ncol)
    strt = np.asarray(start_heads(model.initial, col.top, col.botm), dtype=float).reshape(
        nlay, nrow, ncol
    )
    strt = np.where(ibound > 0, strt, 0.0)
    nper = int(model.time.ends.size)
    heads = [b for b in model.boundaries if isinstance(b, FixedHead)]
    chd: dict[int, dict[tuple[int, int, int], list[float]]] = {k: {} for k in range(nper)}
    for boundary in by_precedence(tuple(heads)):
        cells = np.asarray(boundary.cells, dtype=np.int64)
        head = np.asarray(boundary.head, dtype=float)
        static = bool(np.all(head == head[0])) if boundary.where == "top" else bool(boundary.static)
        rows = [
            (int(lay), int(c) // ncol, int(c) % ncol)
            for lay, c in zip(boundary.layers, cells, strict=True)
        ]
        if boundary.where != "top" or static:
            strt.reshape(nlay, -1)[:, cells] = head[0][None, :]
        if static:
            ibound.reshape(nlay, -1)[:, cells] = -1
            held = {(int(c) // ncol, int(c) % ncol) for c in cells}
            for kper, written in chd.items():
                chd[kper] = {key: row for key, row in written.items() if key[1:] not in held}
            continue
        for kper in range(nper):
            for i, (lay, row, c) in enumerate(rows):
                chd[kper][(lay, row, c)] = [lay, row, c, float(head[kper, i]), float(head[kper, i])]
    chd_spd = {kper: list(cells.values()) for kper, cells in chd.items() if cells} or None
    return ibound, strt, chd_spd


def _refuse_heads_below_bottom(model: Model, ibound: np.ndarray, strt: np.ndarray, chd) -> None:
    """Refuse a constant head below the bottom of its cell: the cell holds no saturated thickness there."""
    col = model.column
    nlay, n = col.botm.shape
    nrow, ncol = model.grid.shape
    botm = np.asarray(col.botm, dtype=float).reshape(nlay, nrow, ncol)
    below: list[str] = []
    for lay, row, c in zip(*np.nonzero(ibound < 0), strict=True):
        if float(strt[lay, row, c]) < float(botm[lay, row, c]):
            below.append(f"layer {lay} row {row} column {c}")
    for kper in sorted(chd or {}):
        for rec in chd[kper]:
            lay, row, c = int(rec[0]), int(rec[1]), int(rec[2])
            if min(float(rec[3]), float(rec[4])) < float(botm[lay, row, c]):
                below.append(f"layer {lay} row {row} column {c} (period {kper + 1})")
    if below:
        raise SolverError(
            f"a constant head lies below the bottom of its cell ({', '.join(below[:5])}); raise "
            "the head above the aquifer bottom there or set enabled = false in its table",
            code="E405",
        )


def _drain_spd(model: Model, nrow: int, ncol: int) -> dict[int, list[list[float]]] | None:
    """The DRN stress periods: the drain rows the Model holds, written as they are.

    One row per drain cell, at its layer, row, column and elevation, with the
    conductance of the period (`periods` says which rows apply where, the first is
    period 0; MODFLOW-NWT repeats the last written period, as MODFLOW 6 does). A
    zero-conductance row, the closed depression kept by `sink_fill`, is written too.
    """
    drains = [b for b in model.boundaries if isinstance(b, Drain)]
    if not drains:
        return None
    periods = {
        id(drain): np.array([0]) if drain.periods is None else np.asarray(drain.periods)
        for drain in drains
    }
    spd: dict[int, list[list[float]]] = {}
    for kper in np.unique(np.concatenate(list(periods.values()))).tolist():
        rows: list[list[float]] = []
        for drain in drains:
            known = int(np.searchsorted(periods[id(drain)], kper, side="right") - 1)
            conductance = np.atleast_2d(np.asarray(drain.conductance, dtype=float))[known]
            rows += [
                [int(lay), int(cell) // ncol, int(cell) % ncol, float(elev), float(cond)]
                for lay, cell, elev, cond in zip(
                    drain.layers, drain.cells, drain.elevation, conductance, strict=True
                )
            ]
        spd[kper] = rows
    return spd


def _well_spd(model: Model, ncol: int) -> dict[int, list[list[float]]] | None:
    """The WEL stress periods, one row per well and period, in m3/s."""
    if not model.wells:
        return None
    nper = int(model.time.ends.size)
    return {
        kper: [
            [int(w.layer), int(w.cell) // ncol, int(w.cell) % ncol, float(w.rate[kper])]
            for w in model.wells
        ]
        for kper in range(nper)
    }


def output_control_words(nstp) -> dict[tuple[int, int], list[str]]:
    """The OC words of every saved (kper, kstp): a period cut into steps saves them all."""
    words: dict[tuple[int, int], list[str]] = {}
    for kper, count in enumerate(int(v) for v in nstp):
        if count > 1:
            for kstp in range(count):
                words[(kper, kstp)] = ["save head", "save budget", "print budget"]
        else:
            words[(kper, 0)] = ["save head", "save budget"]
    return words


def writes_recharge(model: Model) -> bool:
    """True when the flow has an RCH package, which MT3DMS must know to read its sources."""
    return model.recharge is not None and (
        bool(np.any(np.asarray(model.recharge) != 0.0)) or model.recharge_deficit is not None
    )


def _flopy_model(model: Model, options: Options, folder: Path, sim_name: str, link: bool):
    """Build every package of the flopy `Modflow` model in `folder`, and return it with ibound."""
    import flopy

    r = options.runtime
    exe = bin_dir() / binary_name("mfnwt")
    nrow, ncol, delr, delc, xul, yul = _grid_geometry(model)
    col = model.column
    nlay, n = col.botm.shape
    top = np.asarray(col.top, dtype=float).reshape(nrow, ncol)
    botm = np.asarray(col.botm, dtype=float).reshape(nlay, nrow, ncol)
    t = model.time
    per = lengths(t)
    start = t.start.astype("datetime64[s]").item() if t.dated else None
    mf = flopy.modflow.Modflow(
        sim_name,
        exe_name=str(exe),
        version=r.nwt.version,
        listunit=r.nwt.listunit,
        verbose=r.nwt.verbose,
        model_ws=str(folder),
    )
    flopy.modflow.ModflowNwt(
        mf,
        headtol=r.nwt.headtol,
        fluxtol=r.nwt.fluxtol,
        maxiterout=r.nwt.maxiterout,
        thickfact=r.nwt.thickfact,
        linmeth=r.nwt.linmeth,
        iprnwt=r.nwt.iprnwt,
        ibotav=r.nwt.ibotav,
        options=r.nwt.options,
        Continue=r.nwt.continue_run,
        backflag=r.nwt.backflag,
        stoptol=r.nwt.stoptol,
    )
    flopy.modflow.ModflowDis(
        mf,
        nlay=nlay,
        nrow=nrow,
        ncol=ncol,
        delr=delr,
        delc=delc,
        top=top,
        botm=botm,
        lenuni=LENUNI_METERS,
        xul=xul,
        yul=yul,
        itmuni=ITMUNI_SECONDS,
        nper=int(per.size),
        perlen=per,
        nstp=np.asarray(t.nstp, dtype=np.int64),
        steady=np.asarray(t.steady, dtype=bool),
        start_datetime=start,
    )
    ibound, strt, chd = _bas_payload(model, nrow, ncol)
    _refuse_heads_below_bottom(model, ibound, strt, chd)
    flopy.modflow.ModflowBas(mf, ibound=ibound, strt=strt, hnoflo=r.bas.hnoflo)
    if chd:
        flopy.modflow.ModflowChd(mf, stress_period_data=chd)
    hk = np.asarray(model.K, dtype=float).reshape(nlay, nrow, ncol)
    sy = np.asarray(model.Sy, dtype=float).reshape(nlay, nrow, ncol)
    ss = np.asarray(model.Ss, dtype=float).reshape(nlay, nrow, ncol)
    if model.K33 is not None:
        ratio = float(options.process_specific.vka)
        if ratio != 1.0:
            raise ConfigError(
                f"A flow Kv and a vertical anisotropy ratio vka={ratio} both set the vertical "
                "conductivity of MODFLOW-NWT. Remove one of them.",
                code="E101",
            )
        layvka, vka = np.zeros(nlay, dtype=int), model.K33.reshape(nlay, nrow, ncol)
    else:
        layvka, vka = r.upw.layvka, float(options.process_specific.vka)
    flopy.modflow.ModflowUpw(
        mf,
        laytyp=np.ones(nlay, dtype=int),
        laywet=np.zeros(nlay, dtype=int),
        hk=hk,
        sy=sy,
        ss=ss,
        vka=vka,
        iphdry=r.upw.iphdry,
        hdry=r.upw.hdry,
        layvka=layvka,
        extension="upw",
        unitnumber=None,
        noparcheck=False,
    )
    if writes_recharge(model):
        flopy.modflow.ModflowRch(mf, rech=_package_periods(model.recharge, nrow, ncol))
    evaporation = model.evaporation
    if evaporation is not None:
        flopy.modflow.ModflowEvt(
            mf,
            evtr=_package_periods(evaporation.rate, nrow, ncol),
            surf=np.asarray(evaporation.surface, dtype=float).reshape(nrow, ncol),
            nevtop=r.evt.nevtop,
            exdp=float(evaporation.depth),
            ievt=r.evt.ievt,
            ipakcb=r.evt.ipakcb,
        )
    drn = _drain_spd(model, nrow, ncol)
    if drn is not None:
        flopy.modflow.ModflowDrn(mf, stress_period_data=drn)
    wel = _well_spd(model, ncol)
    if wel is not None:
        flopy.modflow.ModflowWel(mf, ipakcb=r.wel.ipakcb, stress_period_data=wel)
    oc = flopy.modflow.ModflowOc(
        mf,
        stress_period_data=output_control_words(t.nstp),
        extension=["oc", "hds", "cbc"],
        unitnumber=None,
        compact=r.oc.compact,
    )
    oc.reset_budgetunit(fname=f"{sim_name}.cbc")
    if link:
        flopy.modflow.ModflowLmt(
            mf,
            output_file_name=r.lmt.output_file_name,
            extension=r.lmt.extension,
            output_file_format=r.lmt.output_format,
            unitnumber=None,
        )
    return mf, ibound


def build(model: Model, options: Options, call: Call, upstream=()) -> Sim:
    """Build the MODFLOW-NWT model of a Model in memory, without writing its files."""
    if model.grid.engine != "regular" or model.grid.shape is None:
        raise SolverError(
            f"modflow_nwt builds its grid on a regular raster, and this mesh engine is "
            f'{model.grid.engine!r}: write [mesh] engine = "regular"',
            code="E407",
        )
    if model.K is None or not np.all(np.isfinite(model.K)):
        raise SolverError("modflow_nwt reads K on every cell, set [flow.param.K]", code="E405")
    name = options.name
    sim_name = safe_name(name)
    with work_folder(call, name) as folder:
        link = options.runtime.lmt.write
        mf, ibound = _flopy_model(model, options, folder, sim_name, link=link)
    native = {
        "name": name,
        "sim_name": sim_name,
        "flopy": mf,
        "exe": bin_dir() / binary_name("mfnwt"),
        "ibound": ibound,
    }
    return Sim(
        model=model, options=options, call=call, solver=__name__, native=native, folder=folder
    )


def write(sim: Sim) -> None:
    """Write the input files, once."""
    native = sim.native
    native["flopy"].write_input()
    native["written"] = True


def _steady_start(sim: Sim) -> np.ndarray:
    """Solve one auxiliary steady NWT model and return its final head, (nlay, nrow, ncol)."""
    import flopy

    native = sim.native
    model = sim.model
    nlay, n = model.column.botm.shape
    nrow, ncol = model.grid.shape
    steady = steady_forcing(model)
    aux_name = f"{native['sim_name']}_steady_ic"
    root = sim.folder / "_steady_state_initialization" / aux_name
    root.mkdir(parents=True, exist_ok=True)
    mf, _ = _flopy_model(steady, sim.options, root, aux_name, link=False)
    mf.write_input()
    limit = sim.options.solve_time_limit_s
    if limit is None and sim.call.bounds.seconds is not None:
        limit = float(sim.call.bounds.seconds)
    execute([native["exe"], f"{aux_name}.nam"], root, sim.call, limit, "MODFLOW-NWT")
    head_file = flopy.utils.HeadFile(str(root / f"{aux_name}.hds"))
    try:
        times = head_file.get_times()
        if not times:
            raise SolverError(
                f"the steady start of {native['name']} wrote no head in {root}", code="E401"
            )
        head = np.asarray(head_file.get_data(totim=times[-1]), dtype=np.float64)
    finally:
        head_file.close()
    head = head.reshape(nlay, nrow, ncol)
    np.savez(
        sim.folder / "_steady_state_initial_conditions.npz",
        head_m=head,
        solver=np.asarray(["modflow_nwt"]),
        source=np.asarray(["flow.ic.steady_state"]),
    )
    return head


def run(sim: Sim, on_step=None) -> Sim:
    """Write the files if needed, solve, and read the saved heads. `on_step` sees each saved step."""
    native = sim.native
    model = sim.model
    steady = isinstance(model.initial, SteadyStart) and not bool(
        np.all(np.asarray(model.time.steady))
    )
    if steady:
        native["flopy"].bas6.strt = _steady_start(sim)
    if not native.get("written"):
        write(sim)
    elif steady:
        native["flopy"].write_input()
    limit = sim.options.solve_time_limit_s
    if limit is None and sim.call.bounds.seconds is not None:
        limit = float(sim.call.bounds.seconds)
    native["stdout"] = execute(
        [native["exe"], f"{native['sim_name']}.nam"], sim.folder, sim.call, limit, "MODFLOW-NWT"
    )
    nlay, n = model.column.botm.shape
    heads, times, stamps = mf6_read.heads(sim.folder / f"{native['sim_name']}.hds", nlay, n)
    # The OC saves every step of a period cut into several; the store keeps one slice per
    # period, the head at the step that closes it.
    ends = _period_ends(stamps)
    native["heads"] = heads[ends]
    native["times"] = times[ends]
    native["stamps"] = [stamps[i] for i in ends]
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


def _period_ends(stamps: list) -> list[int]:
    """Positions of the last saved step of each period: a stamp closes its period."""
    keys = [(int(kstp), int(kper)) for kstp, kper in stamps]
    return [i for i in range(len(keys)) if i + 1 == len(keys) or keys[i + 1][1] != keys[i][1]]


def _groups(steps: list[tuple[int, int]], stamps: list[tuple[int, int]]) -> list[list[int]]:
    """The saved steps each stamp closes, in time order (a stamp closes its period)."""
    groups, start = [], 0
    for stamp in stamps:
        stop = steps.index(stamp) + 1
        groups.append(list(range(start, stop)))
        start = stop
    return groups


def budget(cbc: Path, stamps: list, nlay: int, n: int) -> tuple[dict[str, np.ndarray], list[str]]:
    """Per-cell budget terms (time, nlay, n) in m3/s, one slice per stamp, steps weighted by length."""
    import flopy

    f = flopy.utils.CellBudgetFile(str(cbc), precision="single")
    keys, where, texts = [], {}, []
    seen = set()
    for index, row in enumerate(f.recordarray):
        key = (
            int(row["kstp"]) - 1,
            int(row["kper"]) - 1,
        )  # the file is 1-based, the stamps 0-based
        if key not in seen:
            seen.add(key)
            keys.append(key)
        text = row["text"]
        text = text.decode().strip() if isinstance(text, bytes) else str(text).strip()
        if " ".join(text.upper().split()) in NOT_A_FLUX_RECORDS:
            continue
        if text not in texts:
            texts.append(text)
        where.setdefault((text, key), index)
    times = np.asarray(f.get_times(), dtype=float)
    delt = np.diff(np.concatenate(([0.0], times)))
    groups = _groups(keys, [tuple(int(v) for v in s) for s in stamps])
    terms: dict[str, np.ndarray] = {}
    order = []
    for text in texts:
        term = mf6_read.component(text)
        stack = np.full((len(groups), nlay, n), np.nan)
        for g, steps in enumerate(groups):
            found: list[tuple[float, np.ndarray]] = []
            for step in steps:
                index = where.get((text, keys[step]))
                if index is None:
                    continue
                cell = np.asarray(
                    np.ma.filled(f.get_record(index, full3D=True), 0.0), dtype=np.float64
                ).reshape(nlay, n)
                found.append((delt[step], cell))
            if not found:
                continue  # a stamp no saved step reaches stays NaN
            total = sum(w for w, _ in found)
            stack[g] = sum((w / total) * cell for w, cell in found)
        terms[term] = stack
        order.append(term)
    f.close()
    return terms, order


def budget_rows(terms: dict[str, np.ndarray], order: list[str], catchment=None):
    """One row per saved stamp and term, in m3/s; a stamp a term was not saved at has no row."""
    import pandas as pd

    rows = []
    n_time = next(iter(terms.values())).shape[0] if terms else 0
    for t in range(n_time):
        for term in order:
            a = terms[term][t]
            if np.all(np.isnan(a)):
                continue
            zones = [("domain", a)]
            if catchment is not None:
                zones.append(("catchment", a[:, catchment]))
            for zone_id, block in zones:
                rows.append(
                    (
                        t,
                        zone_id,
                        term,
                        float(np.sum(np.maximum(block, 0.0))),
                        abs(float(np.sum(np.minimum(block, 0.0)))),
                    )
                )
    cols = ["timestep", "zone_id", "component", "flux_in", "flux_out"]
    return pd.DataFrame(rows, columns=cols).assign(unit="m3 s-1")


def listing_balance(lst: Path, stamps: list):
    """The water balance of the listing, one row per stamp, from its RATES table, in m3/s."""
    import flopy
    import pandas as pd

    from hydromodpy.budget import percent_error

    inc, _ = flopy.utils.MfListBudget(str(lst)).get_budget()
    keys = [int(r["stress_period"]) for r in inc]
    rows = []
    for g, stamp in enumerate(stamps):
        sel = [i for i, kper in enumerate(keys) if kper == int(stamp[1])]
        if not sel:
            continue
        w = np.asarray([float(inc[i]["tslen"]) for i in sel], dtype=float)
        w = w / w.sum()

        def mean(key, sel=sel, w=w):
            values = [float(inc[i][key]) for i in sel]
            return values[0] if len(values) == 1 else float(np.dot(w, values))

        total_in, total_out = mean("TOTAL_IN"), mean("TOTAL_OUT")
        rows.append(
            {
                "timestep": g,
                "quantity": "water",
                "total_in": total_in,
                "total_out": total_out,
                "storage_in": mean("STORAGE_IN"),
                "storage_out": mean("STORAGE_OUT"),
                "percent_error": percent_error(total_in, total_out, mean("IN-OUT")),
                "unit": "m3 s-1",
            }
        )
    return pd.DataFrame(rows)


def _dis_readback(sim: Sim, nlay: int, n: int):
    """top, botm and ibound as the written DIS and BAS6 files read back (they carry E15.6 values)."""
    import flopy

    name = str(sim.native["sim_name"])
    m = flopy.modflow.Modflow.load(
        f"{name}.nam",
        model_ws=str(sim.folder),
        load_only=["DIS", "BAS6"],
        check=False,
        verbose=False,
        version="mfnwt",
    )
    top = np.asarray(m.dis.top.array, dtype=np.float64).reshape(-1)
    botm = np.asarray(m.dis.botm.array, dtype=np.float64).reshape(nlay, n)
    ibound = np.asarray(m.bas6.ibound.array, dtype=np.int64).reshape(nlay, n)
    return top, botm, ibound


def read(sim: Sim, store, keep=None) -> None:
    """Hand the heads, the per-cell budget, the budget tables and the metrics to the store."""
    import pandas as pd

    native = sim.native
    model = sim.model
    nlay, n = model.column.botm.shape
    name = str(native["sim_name"])
    folder = sim.folder
    heads = native.get("heads")
    if heads is None:
        all_heads, _times, all_stamps = mf6_read.heads(folder / f"{name}.hds", nlay, n)
        ends = _period_ends(all_stamps)
        heads, stamps = all_heads[ends], [all_stamps[i] for i in ends]
    else:
        stamps = native["stamps"]
    heads = np.array(heads, dtype=np.float64, copy=True)
    hdry = float(sim.options.runtime.upw.hdry)
    hnoflo = float(sim.options.runtime.bas.hnoflo)
    heads[np.isclose(heads, hdry, atol=1.0) | np.isclose(heads, hnoflo, atol=1.0)] = np.nan
    written = set(WRITES) if keep is None else keep
    store.write_time(ends_epoch_s(model.time)[: heads.shape[0]])
    if "head" in written:
        store.write_field("head", heads)
    cbc = folder / f"{name}.cbc"
    terms, order = budget(cbc, stamps, nlay, n) if cbc.is_file() else ({}, [])
    descent = model.descent
    catchment = None
    if descent is not None and descent.basin is not None and descent.basin_rule != "largest_basin":
        mask = np.asarray(descent.basin, dtype=bool).reshape(-1)
        catchment = mask if mask.size == n and mask.any() else None
    for term in order:
        if term in written:
            store.write_field(term, terms[term])
    if terms:
        store.write_table("budgets", budget_rows(terms, order, catchment))
    if "idomain" in written:
        store.write_field("idomain", np.asarray(model.column.idomain, dtype=np.int8))
    # The DIS the run wrote carries E15.6 values, so the solver reads it back and has
    # the last word on the vertical mesh.
    if (folder / f"{name}.nam").is_file():
        top, botm, _ibound = _dis_readback(sim, nlay, n)
        interfaces = np.vstack([top.reshape(1, -1), botm])
        if keep is None or "topography" in keep:
            store.write_field("topography", top)
            store.write_array(
                "mesh/z_interfaces", interfaces, ("layer_interface", "face"), Z_INTERFACE_ATTRS
            )
        if "layer_thickness" in written:
            store.write_field("layer_thickness", interfaces[:-1] - interfaces[1:])
    lst = folder / f"{name}.list"
    if lst.is_file():
        store.write_table("mass_balance", listing_balance(lst, stamps))
        found = mf6_read.listing_discrepancies(lst)
        if found:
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
    at = str(model.time.ends[-1].astype("datetime64[s]")) if model.time.dated else None
    store.write_state("head", heads[-1], {"at": at})
    store.write_state("lake_stage", np.zeros(0), {"at": at})


def _flat_cell(grid, cell: tuple[int, int, int]) -> int:
    _, row, col = (int(v) for v in cell)
    if grid.shape is not None:
        nrow, ncol = grid.shape
        if not (0 <= row < nrow and 0 <= col < ncol):
            raise SolverError(f"cell {(row, col)} is outside the {nrow} x {ncol} grid", code="E407")
        return row * ncol + col
    if row != 0:
        raise SolverError(
            f"an unstructured mesh addresses a cell as (layer, 0, cell_id); got row={row}",
            code="E407",
        )
    return col


def observe(sim: Sim, requests) -> dict[str, np.ndarray]:
    """One batch of `solvers.Request` after a run: head at a cell, a budget term, the drain discharge."""
    from hydromodpy.budget import outflow_per_cell
    from hydromodpy.store import mask_sentinels

    native = sim.native
    model = sim.model
    grid = model.grid
    nlay, n = model.column.botm.shape
    heads = native["heads"]
    stamps = native["stamps"]
    cbc = sim.folder / f"{native['sim_name']}.cbc"
    terms, _ = budget(cbc, stamps, nlay, n) if cbc.is_file() else ({}, [])
    answers: dict[str, np.ndarray] = {}
    for request in requests:
        if not isinstance(request, Request):
            raise SolverError(
                f"observe takes solvers.Request items, got {type(request)}", code="E407"
            )
        mode = request.times
        idx = (
            list(range(heads.shape[0]))
            if mode in ("all", None)
            else [heads.shape[0] - 1]
            if mode == "last"
            else [int(i) for i in mode]
        )
        if request.name == "head" and request.support in ("cell", "station"):
            if request.cell is None:
                raise SolverError(
                    f"a head request needs a cell, request {request.id!r} has none", code="E407"
                )
            flat = _flat_cell(grid, request.cell)
            answers[request.id] = mask_sentinels(
                np.asarray([heads[i, request.cell[0], flat] for i in idx], dtype=np.float64)
            )
        elif request.name == "discharge" and request.support == "domain":
            if "drain" not in terms:
                raise SolverError("the budget of this run holds no drain term", code="E406")
            answers[request.id] = outflow_per_cell(terms["drain"])[idx]
        elif request.name in terms:
            stack = terms[request.name]
            if request.support == "domain":
                answers[request.id] = stack[idx].sum(axis=(1, 2))
            elif request.support in ("cell", "station") and request.cell is not None:
                answers[request.id] = stack[idx][:, :, _flat_cell(grid, request.cell)].sum(axis=1)
            else:
                raise SolverError(
                    f"a budget term on support {request.support!r} needs a cell", code="E407"
                )
        elif request.name in ("stage", "routed_discharge"):
            package = "LAK" if request.name == "stage" else "SFR"
            raise SolverError(
                f"MODFLOW-NWT builds no {package} package, so there is no {request.name} to "
                "read; a backend that honors it serves it.",
                code="E407",
            )
        else:
            raise SolverError(
                f"modflow_nwt cannot observe {request.name!r} on support {request.support!r}",
                code="E407",
            )
    return answers


def locate(sim: Sim, x: float, y: float) -> tuple[int, int, int] | None:
    """The (0, row, col) of the cell whose centre is nearest to (x, y), within one cell size."""
    grid = sim.model.grid
    nrow, ncol = grid.shape
    centres = np.asarray(grid.centres, dtype=float).reshape(nrow, ncol, 2)
    flat = int(np.argmin((centres[..., 0] - x) ** 2 + (centres[..., 1] - y) ** 2))
    row, col = flat // ncol, flat % ncol
    verts = np.asarray(grid.vertices, dtype=float)
    width = (float(verts[:, 0].max()) - float(verts[:, 0].min())) / ncol
    height = (float(verts[:, 1].max()) - float(verts[:, 1].min())) / nrow
    gap_x = max(abs(float(x) - float(centres[row, col, 0])) - 0.5 * width, 0.0)
    gap_y = max(abs(float(y) - float(centres[row, col, 1])) - 0.5 * height, 0.0)
    if float(np.hypot(gap_x, gap_y)) > float(np.sqrt(width * height)):
        return None
    return (0, row, col)


def top_active_layer(sim: Sim, row: int, col: int) -> int | None:
    """The top active layer of the column at (row, col), 0 when the column has none."""
    grid = sim.model.grid
    layers = column_top_active_layer(sim.model.column.idomain)
    if grid.shape is not None:
        nrow, ncol = grid.shape
        if not (0 <= row < nrow and 0 <= col < ncol):
            return None
        cell = row * ncol + col
    else:
        if row != 0 or not 0 <= col < layers.size:
            return None
        cell = col
    return max(int(layers[cell]), 0)


class NwtOptions(BaseModel):
    """[solver.modflow_nwt.runtime.nwt] the NWT solver package."""

    model_config = ConfigDict(extra="forbid")
    version: str = "mfnwt"
    listunit: int = 2
    verbose: bool = False
    headtol: float = Field(1e-4, description="Head closure of the outer loop, m.")
    fluxtol: float = Field(FLUXTOL_M3_S, description="Flux closure, m3/s.")
    maxiterout: int = 5000
    thickfact: float = Field(1e-5, ge=0, lt=0.5)
    linmeth: int = Field(2, description="1 GMRES, 2 chi-MD.")
    iprnwt: int = 1
    ibotav: int = 1
    options: str = Field("MODERATE", description="SIMPLE, MODERATE or COMPLEX.")
    continue_run: bool = False
    backflag: int = 0
    stoptol: float = 1e-10


class DisOptions(BaseModel):
    """[solver.modflow_nwt.runtime.dis] recorded, not obeyed: the run writes seconds."""

    model_config = ConfigDict(extra="forbid")
    itmuni: int = 0


class BasOptions(BaseModel):
    """[solver.modflow_nwt.runtime.bas] the BAS6 package."""

    model_config = ConfigDict(extra="forbid")
    hnoflo: float = Field(-9999.0, description="Head of an inactive cell, m.")


class UpwOptions(BaseModel):
    """[solver.modflow_nwt.runtime.upw] the UPW package."""

    model_config = ConfigDict(extra="forbid")
    iphdry: int = 1
    hdry: float = Field(-100.0, description="Head of a dry cell, m.")
    layvka: int = 1


class EvtOptions(BaseModel):
    """[solver.modflow_nwt.runtime.evt] the EVT package."""

    model_config = ConfigDict(extra="forbid")
    nevtop: int = 3
    ievt: int = 1
    ipakcb: int = 1


class OcOptions(BaseModel):
    """[solver.modflow_nwt.runtime.oc] the OC package."""

    model_config = ConfigDict(extra="forbid")
    compact: bool = True


class WelOptions(BaseModel):
    """[solver.modflow_nwt.runtime.wel] the WEL package."""

    model_config = ConfigDict(extra="forbid")
    ipakcb: int = 1


class LmtOptions(BaseModel):
    """[solver.modflow_nwt.runtime.lmt] the LMT link file for MT3DMS."""

    model_config = ConfigDict(extra="forbid")
    write: bool = Field(False, description="Write the file; a run with mt3dms turns it on.")
    output_file_name: str = "mt3d_link.ftl"
    extension: str = "lmt8"
    output_format: str = "unformatted"


class Runtime(BaseModel):
    """[solver.modflow_nwt.runtime] the package options, grouped by package."""

    model_config = ConfigDict(extra="forbid")
    nwt: NwtOptions = Field(default_factory=NwtOptions)
    dis: DisOptions = Field(default_factory=DisOptions)
    bas: BasOptions = Field(default_factory=BasOptions)
    upw: UpwOptions = Field(default_factory=UpwOptions)
    evt: EvtOptions = Field(default_factory=EvtOptions)
    oc: OcOptions = Field(default_factory=OcOptions)
    wel: WelOptions = Field(default_factory=WelOptions)
    lmt: LmtOptions = Field(default_factory=LmtOptions)


class ProcessSpecific(BaseModel):
    """[solver.modflow_nwt.process_specific] constants of the flow packages."""

    model_config = ConfigDict(extra="forbid")
    vka: float = Field(1.0, gt=0, description="Ratio K / K33 of the vertical conductivity.")
    exdp: Length = Field(1.0, description="Kept at 1 m, see [flow.sinks_sources.etp].")

    @field_validator("exdp")
    @classmethod
    def _depth_belongs_to_the_model(cls, value: float) -> float:
        if value != EXTINCTION_DEPTH_M:
            raise ValueError(DEPTH_REFUSAL)
        return value


class Options(BaseModel):
    """[solver.modflow_nwt]"""

    model_config = ConfigDict(extra="forbid")
    name: str = Field("model", description="Model name, the run fills it with [simulation] name.")
    runtime: Runtime = Field(default_factory=Runtime)
    process_specific: ProcessSpecific = Field(default_factory=ProcessSpecific)
    sgrid: SgridOptions = Field(
        default_factory=SgridOptions, description="How the solver grid is read from the DEM."
    )
    wall_clock_limit_s: float | None = Field(None, gt=0)
    solve_time_limit_s: float | None = Field(
        None, gt=0, description="Wall-clock limit of each NWT process, s."
    )

    @field_validator("sgrid")
    @classmethod
    def _zonal_top_reads_no_channel(cls, sgrid: SgridOptions) -> SgridOptions:
        sampling = sgrid.top_sampling
        if sampling.mode == "zonal" and sampling.channel_source != "none":
            raise ValueError(
                "MODFLOW-NWT reads no channel for a zonal top, set "
                "top_sampling.channel_source = 'none' or run MODFLOW 6"
            )
        return sgrid
