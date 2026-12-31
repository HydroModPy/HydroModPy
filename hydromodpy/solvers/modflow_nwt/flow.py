"""MODFLOW-NWT flow on a regular grid, run as the `mfnwt` binary in a subprocess.

MODFLOW-NWT (Niswonger, Prudic & Regan 2011, USGS TM 6-A37) solves the saturated flow
equation on the DIS grid,

    d/dx (K dh/dx) + d/dy (K dh/dy) + d/dz (Kv dh/dz) + R = Ss dh/dt (+ Sy dh/dt unconfined),

through the packages written here: BAS6 (active cells, start heads), UPW (K, Kv, Sy, Ss),
RCH (recharge rate), EVT (evapotranspiration, its extinction depth the Model's), DRN
(Q = C (h - elev), one row per drain the Model holds), CHD (fixed head), WEL (well rate),
OC, and LMT, the flow between the cells, when `link` asks it for MT3DMS. A `SteadyStart` first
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

import dataclasses
import re
from pathlib import Path
from typing import Literal

import numpy as np

from hydromodpy.budget import budget_rows, outflow_per_cell, percent_error, water_table_altitude
from hydromodpy.call import Call
from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.model import Model
from hydromodpy.model.boundaries import Drain, FixedHead, by_precedence, traits_read
from hydromodpy.model.column import layered_column
from hydromodpy.model.column import top_active_layer as column_top_active_layer
from hydromodpy.model.descent import catchment_cells
from hydromodpy.model.initial import SteadyStart, start_heads, steady_forcing
from hydromodpy.options import Numbers, dev, expert, needs
from hydromodpy.options import Options as OptionsBase
from hydromodpy.platform import bin_dir, binary_name
from hydromodpy.solvers import (
    Request,
    Sim,
    StepView,
    execute,
    modflow_files,
    time_limit,
    work_folder,
)
from hydromodpy.solvers.transport import Duration
from hydromodpy.time import ends_epoch_s, lengths

# %% constants
KIND = "flow"
REQUIRES = ()
BOUNDARY_TYPES = (FixedHead, Drain)
SUPPORTS = traits_read(BOUNDARY_TYPES) | frozenset(
    "skip_depressions "
    "drain_band_depth drain_bed_thickness drain_floor drain_cells "
    "head_rule start_level steady_start recharge wells etp properties layers".split()
)
"""The traits of [model] this solver honors; the rest are refused by `rules`."""

MESHES = frozenset({"regular"})
COLUMN = layered_column
MODEL_NAME = "model"
MUTABLE = frozenset()
WRITES = tuple(
    "head water_table_altitude budget_recharge budget_drain budget_evapotranspiration "
    "budget_constant_head budget_well budget_storage cell_activity ground_altitude "
    "layer_top layer_bottom budgets mass_balance checks".split()
)
BINARIES = ("mfnwt",)

ITMUNI_SECONDS = 1
"""The DIS time unit the run writes: seconds, the launcher unit, so SI rates go unchanged."""

LENUNI_METERS = 2
"""The DIS length unit the run writes: metres."""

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

# %% the options


SPECIFIED = ("complexity", "specified")
"""The complexity that writes the numbers of the solver, the others hide them in the program."""


class UnderRelaxation(Numbers):
    """How NWT shortens the head change of an outer iteration that oscillates (delta-bar-delta)."""

    theta: float = expert(
        0.4,
        gt=0,
        le=1,
        unit="-",
        description="Factor on the weight of a head change that changes sign (DBDTHETA). A smaller one "
        "calms an oscillation and takes more iterations.",
    )
    kappa: float = expert(
        1.0e-5,
        ge=0,
        le=1,
        unit="-",
        description="Amount added to the weight when the change keeps its sign (DBDKAPPA).",
    )
    gamma: float = expert(
        0.0, ge=0, le=1, unit="-", description="Weight of the past head changes (DBDGAMMA)."
    )
    momentum: float = expert(
        0.1,
        ge=0,
        le=1,
        unit="-",
        description="Share of the past change added to the new one (MOMFACT).",
    )


class Backtracking(Numbers):
    """How NWT shortens a head change that made the residual larger."""

    iterations: int = expert(
        50, ge=1, description="Times a head change may be shortened (MAXBACKITER)."
    )
    tolerance: float = expert(
        1.1,
        gt=0,
        unit="-",
        description="Growth of the residual accepted before it is shortened (BACKTOL).",
    )
    reduction: float = expert(
        0.7, gt=0, lt=1, unit="-", description="Factor that shortens it (BACKREDUCE)."
    )


class Gmres(Numbers):
    """The linear solver GMRES."""

    iterations: int = expert(
        50, ge=1, description="Linear iterations in one outer iteration (MAXITINNER)."
    )
    factorization: Literal[1, 2] = expert(
        2,
        description="Incomplete factorisation (ILUMETHOD): 1 with a drop tolerance and a fill limit, 2 "
        "of order `fill_level`.",
    )
    fill_level: int = expert(
        5,
        ge=0,
        description="Fill limit of method 1, 5 to 10, or order of method 2, 0 to 2 (LEVFILL). More of it "
        "takes memory and saves iterations.",
    )
    restart: int = expert(15, ge=1, description="Iterations between two restarts (MSDR).")


class Xmd(Numbers):
    """The linear solver XMD."""

    acceleration: Literal["cg", "orthomin", "bicgstab"] = expert(
        "bicgstab",
        description="Method (IACL). The conjugate gradient (cg) is for a symmetric matrix only.",
    )
    ordering: Literal["none", "rcm", "md"] = expert(
        "rcm",
        description="Order of the unknowns (NORDER): as the cells come, reverse Cuthill McKee, or "
        "minimum degree.",
    )
    fill_level: int = expert(
        5, ge=0, description="Level of fill of the incomplete factorisation (LEVEL)."
    )
    orthogonalizations: int = expert(
        7,
        ge=1,
        description="Directions kept by orthomin (NORTH), 4 to 10. More of them take memory and save "
        "iterations.",
    )
    reduced_system: bool = expert(
        False, description="Eliminate half of the unknowns before the solve (IREDSYS)."
    )
    residual_reduction: float = expert(
        0.0,
        ge=0,
        unit="-",
        description="Share of the first residual at which the solve stops (RRCTOLS). At 0 only `closure` "
        "stops it.",
    )
    drop_terms: bool = expert(
        True, description="Drop the small terms of the preconditioner (IDROPTOL)."
    )
    drop_tolerance: float = expert(
        1.0e-4,
        ge=0,
        unit="-",
        description="Size under which a term is dropped (EPSRN). A smaller one keeps more terms.",
    )
    closure: float = expert(
        1.0e-4,
        gt=0,
        unit="m",
        description="Head change under which the linear solve stops (HCLOSEXMD).",
    )
    iterations: int = expert(
        50, ge=1, description="Linear iterations in one outer iteration (MXITERXMD)."
    )


class Options(OptionsBase):
    """[solver] with name = "modflow_nwt": MODFLOW-NWT on a regular grid, flat.

    The words are the ones of the MODFLOW-NWT input files, lower case, one per package where
    two packages share no word: the NWT package (`headtol`, `fluxtol`, `complexity` for its
    OPTIONS keyword, ...), BAS6 (`hnoflo`), UPW (`hdry`, `iphdry`), EVT (`nevtop`, `ievt`), OC
    (`compact`) and the LMT link file MT3D-USGS reads (`link`).
    """

    name: Literal["modflow_nwt"] = "modflow_nwt"
    ties = (
        needs("relaxation", SPECIFIED),
        needs("backflag", SPECIFIED),
        needs("backtracking", SPECIFIED, ("backflag", 1)),
        needs("gmres", SPECIFIED, ("linmeth", 1)),
        needs("stoptol", SPECIFIED, ("linmeth", 1)),
        needs("xmd", SPECIFIED, ("linmeth", 2)),
        needs("ievt", ("nevtop", 2)),
        needs("hdry", ("iphdry", 1)),
    )

    version: str = dev("mfnwt", description="Program version flopy writes the files for.")
    headtol: float = expert(
        1e-4,
        gt=0,
        unit="m",
        description="Largest head change of the last outer iteration of a step.",
    )
    fluxtol: float = expert(
        500.0 / 86400.0,
        gt=0,
        unit="m3/s",
        description="Largest norm of the flow left without balance at the end of a step. The "
        "default is the 500 m3/day of MODFLOW-NWT; a small catchment may want less.",
    )
    maxiterout: int = expert(
        5000, gt=0, description="Outer iterations of a time step before it counts as failed."
    )
    thickfact: float = expert(
        1e-5,
        ge=0,
        lt=0.5,
        unit="-",
        description="Share of the thickness of a cell over which its conductance and its storage go "
        "smoothly to zero as it dries.",
    )
    linmeth: Literal[1, 2] = expert(
        2, description="Method of the linear solver: 1 GMRES, 2 chi-MD."
    )
    ibotav: Literal[0, 1] = expert(
        1,
        description="1 corrects the head of a cell among dry cells from the altitude of its bottom, "
        "0 does not.",
    )
    complexity: Literal["simple", "moderate", "complex", "specified"] = expert(
        "moderate",
        description="Preset of the solver. A harder one takes more care and time on an aquifer "
        'whose cells dry. With "specified" the numbers come from `relaxation`, `backflag`, '
        "`backtracking`, and `gmres` or `xmd`, which no preset reads.",
    )
    relaxation: UnderRelaxation = expert(
        UnderRelaxation(), description="How an outer iteration that oscillates is shortened."
    )
    backtracking: Backtracking = expert(
        Backtracking(), description="How a head change that made the residual larger is shortened."
    )
    gmres: Gmres = expert(Gmres(), description="Numbers of the linear solver of linmeth = 1.")
    xmd: Xmd = expert(Xmd(), description="Numbers of the linear solver of linmeth = 2.")
    continue_run: bool = expert(
        False,
        description="Go on to the next step when a step did not converge. The heads are then "
        "not a solution.",
    )
    backflag: Literal[0, 1] = expert(
        0,
        description="1 shortens a head change that made the residual larger, 0 does not. A preset has "
        "its own.",
    )
    stoptol: float = expert(
        1e-10,
        gt=0,
        unit="-",
        description="Residual, as a share of the outer one, under which GMRES stops. A preset has its "
        "own.",
    )
    hnoflo: float = expert(
        -9999.0,
        unit="m",
        description="Head written in an inactive cell. Keep it far from the heads of the aquifer.",
    )
    iphdry: Literal[0, 1] = expert(
        1,
        description="1 writes `hdry` in a dry cell, 0 the head the solver found under its bottom.",
    )
    hdry: float = expert(
        -100.0,
        unit="m",
        description="Head written in a dry cell. Keep it far from the heads of the aquifer.",
    )
    mark_tolerance: float = dev(
        1.0,
        gt=0,
        unit="m",
        description="Distance to `hnoflo` or to `hdry` under which a saved head is that mark, and "
        "so no water level.",
    )
    nevtop: int = expert(
        3,
        description="Layer the evapotranspiration is taken from: 1 the first one, 2 the one of "
        "`ievt`, 3 the highest active one.",
    )
    ievt: int = expert(1, description="Layer of the evapotranspiration when nevtop = 2.")
    recharge_layer: Literal["highest", "first"] = expert(
        "highest",
        description="Layer that takes the recharge (NRCHOP): the highest active cell of the column, or "
        "the first layer, where the recharge of a dry cell is lost.",
    )
    cell_averaging: Literal["harmonic", "logarithmic", "arithmetic_logarithmic"] = expert(
        "harmonic",
        description="Mean of the K of two neighbour cells (LAYAVG). The harmonic one is for a sharp "
        "contact, the two others for a K that changes slowly; the last one takes the plain mean of "
        "the thicknesses.",
    )
    fixed_head_flow: bool = expert(
        False,
        description="Count the flow between two cells of fixed head in the water balance (CHTOCH).",
    )
    well_reduction: float | None = expert(
        None,
        gt=0,
        le=1,
        unit="-",
        unset="the value of MODFLOW",
        examples=[0.1],
        description="Share of the thickness of a cell under which MODFLOW-NWT reduces what a well pumps "
        "(PHIRAMP). A larger one helps to converge and pumps less.",
    )
    compact: bool = expert(
        True, description="Write the budget file in its compact form, which is smaller."
    )
    link: str | None = expert(
        None,
        unset="no file, or the one a [transport] with MT3D-USGS asks for",
        examples=["mt3d_link.ftl"],
        description="Name of the link file to write for MT3D-USGS.",
    )
    time_limit: Duration | None = expert(
        None,
        gt=0,
        unset="the seconds of the call",
        examples=["2 h"],
        description="Longest time one solve may take; never above the seconds of the call.",
    )


# %% the packages
def safe_name(name: str) -> str:
    """The MODFLOW-NWT name of a model: whitespace collapsed to underscores.

    Parameters
    ----------
    name : str
        Name of the model.

    Returns
    -------
    str
        Name with each run of whitespace replaced by an underscore.
    """
    return re.sub(r"\s+", "_", str(name).strip())


def _grid_geometry(model: Model) -> tuple[int, int, np.ndarray, np.ndarray, float, float]:
    """(nrow, ncol, delr, delc, xul, yul) of the regular grid the DIS package reads.

    Parameters
    ----------
    model : Model
        Model of the flow run.

    Returns
    -------
    nrow : int
        Number of rows.
    ncol : int
        Number of columns.
    delr : np.ndarray
        Width of each column, (ncol,), in m.
    delc : np.ndarray
        Width of each row, (nrow,), in m.
    xul : float
        West edge of the grid.
    yul : float
        North edge of the grid.
    """
    grid = model.grid
    nrow, ncol = grid.shape
    verts = np.asarray(grid.vertices, dtype=float)
    xmin, xmax = float(verts[:, 0].min()), float(verts[:, 0].max())
    ymin, ymax = float(verts[:, 1].min()), float(verts[:, 1].max())
    delr = np.full(ncol, (xmax - xmin) / ncol, dtype=float)
    delc = np.full(nrow, (ymax - ymin) / nrow, dtype=float)
    return nrow, ncol, delr, delc, xmin, ymax


def _package_periods(rates: np.ndarray, nrow: int, ncol: int) -> dict[int, object]:
    """Give one entry per stress period of a rate array.

    A uniform period is a float, else its (nrow, ncol) array.

    Parameters
    ----------
    rates : np.ndarray
        Rate of each cell and stress period, one row per period. From `Model.evaporation` or
        `Model.recharge`.
    nrow : int
        Number of rows. From `solvers.modflow_nwt.flow._grid_geometry`.
    ncol : int
        Number of columns. From `solvers.modflow_nwt.flow._grid_geometry`.

    Returns
    -------
    dict[int, object]
        By period index, a float when the period is uniform, else an (nrow, ncol) array.
    """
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
    side also claims. A constant head holds the active layers of its column. Side cells always start at
    their first head.

    Parameters
    ----------
    model : Model
        Model of the flow run.
    nrow : int
        Number of rows. From `solvers.modflow_nwt.flow._grid_geometry`.
    ncol : int
        Number of columns. From `solvers.modflow_nwt.flow._grid_geometry`.

    Returns
    -------
    ibound : np.ndarray
        BAS6 flags, (nlay, nrow, ncol): 1 active, 0 inactive, -1 constant head.
    strt : np.ndarray
        Start head of each cell, (nlay, nrow, ncol), in m, 0 where inactive.
    chd_spd : dict | None
        CHD rows by period, None without a changing head.

    Raises
    ------
    ConfigError
        When the column has pass-through cells (idomain -1).
    """
    col = model.column
    nlay, n = col.botm.shape
    idomain = np.asarray(col.idomain)
    if (idomain < 0).any():
        raise ConfigError(
            "idomain -1 pass-through cells are a MODFLOW 6 feature; set "
            '[model] layers pinch_out = "keep_min_thickness" or run MODFLOW 6',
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
        active = idomain[:, cells] > 0
        if boundary.where != "top" or static:
            strt.reshape(nlay, -1)[:, cells] = np.where(active, head[0], 0.0)
        if static:
            ibound.reshape(nlay, -1)[:, cells] = np.where(active, -1, 0)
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
    """Refuse a constant head below the bottom of its cell.

    The cell holds no saturated thickness there.

    Parameters
    ----------
    model : Model
        Model of the flow run.
    ibound : np.ndarray
        BAS6 flags, (nlay, nrow, ncol), from `solvers.modflow_nwt.flow._bas_payload`.
    strt : np.ndarray
        Start heads, (nlay, nrow, ncol), in m, from `solvers.modflow_nwt.flow._bas_payload`.
    chd : dict | None
        CHD rows by period, from `solvers.modflow_nwt.flow._bas_payload`.

    Raises
    ------
    SolverError
        When a constant head is below the bottom of its cell.
    """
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

    Parameters
    ----------
    model : Model
        Model of the flow run.
    nrow : int
        Number of rows. From `solvers.modflow_nwt.flow._grid_geometry`.
    ncol : int
        Number of columns. From `solvers.modflow_nwt.flow._grid_geometry`.

    Returns
    -------
    dict[int, list[list[float]]] | None
        DRN rows [layer, row, column, elevation, conductance] by period, None without a drain.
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
    """The WEL stress periods, one row per well and period, in m3/s.

    Parameters
    ----------
    model : Model
        Model of the flow run.
    ncol : int
        Number of columns. From `solvers.modflow_nwt.flow._grid_geometry`.

    Returns
    -------
    dict[int, list[list[float]]] | None
        WEL rows [layer, row, column, rate] by period, rate in m3/s, None without a well.
    """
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


# %% the solver, the output and the flopy model
def output_control_words(nstp) -> dict[tuple[int, int], list[str]]:
    """The OC words of every saved (kper, kstp): a period cut into steps saves them all.

    Parameters
    ----------
    nstp : array_like
        Number of time steps of each period. From `Model.time`.

    Returns
    -------
    dict[tuple[int, int], list[str]]
        Words of the OC file by saved (kper, kstp).
    """
    words: dict[tuple[int, int], list[str]] = {}
    for kper, count in enumerate(int(v) for v in nstp):
        if count > 1:
            for kstp in range(count):
                words[(kper, kstp)] = ["save head", "save budget", "print budget"]
        else:
            words[(kper, 0)] = ["save head", "save budget"]
    return words


def writes_recharge(model: Model) -> bool:
    """True when the flow has an RCH package, which MT3DMS must know to read its sources.

    Parameters
    ----------
    model : Model
        Model of the flow run.

    Returns
    -------
    bool
        True when the recharge is not all zero or a recharge deficit is set.
    """
    return model.recharge is not None and (
        bool(np.any(np.asarray(model.recharge) != 0.0)) or model.recharge_deficit is not None
    )


def solver_numbers(options: Options) -> dict:
    """The arguments of the NWT package that it writes with complexity = "specified".

    Parameters
    ----------
    options : Options
        Options of the flow solver, from `[solver]`.

    Returns
    -------
    dict
        Arguments of the NWT package by name.
    """
    relaxation, back = options.relaxation, options.backtracking
    gmres, xmd = options.gmres, options.xmd
    return {
        "dbdtheta": relaxation.theta,
        "dbdkappa": relaxation.kappa,
        "dbdgamma": relaxation.gamma,
        "momfact": relaxation.momentum,
        "backflag": options.backflag,
        "maxbackiter": back.iterations,
        "backtol": back.tolerance,
        "backreduce": back.reduction,
        "maxitinner": gmres.iterations,
        "ilumethod": gmres.factorization,
        "levfill": gmres.fill_level,
        "stoptol": options.stoptol,
        "msdr": gmres.restart,
        "iacl": XMD_METHODS[xmd.acceleration],
        "norder": XMD_ORDERINGS[xmd.ordering],
        "level": xmd.fill_level,
        "north": xmd.orthogonalizations,
        "iredsys": int(xmd.reduced_system),
        "rrctols": xmd.residual_reduction,
        "idroptol": int(xmd.drop_terms),
        "epsrn": xmd.drop_tolerance,
        "hclosexmd": xmd.closure,
        "mxiterxmd": xmd.iterations,
    }


def _flopy_model(model: Model, options: Options, folder: Path, sim_name: str, link: bool):
    """Build every package of the flopy `Modflow` model in `folder`, and return it with ibound.

    Parameters
    ----------
    model : Model
        Model of the flow run.
    options : Options
        Options of the flow solver, from `[solver]`.
    folder : Path
        Folder of the model files. From `solvers.work_folder` or set in
        `solvers.modflow_nwt.flow._steady_start`.
    sim_name : str
        Name of the model, the stem of its files. From `solvers.modflow_nwt.flow.safe_name` or set
        in `solvers.modflow_nwt.flow._steady_start`.
    link : bool
        Name of the link file for MT3D-USGS, None or False to write no LMT package.

    Returns
    -------
    tuple
        The flopy `Modflow` model and its BAS6 ibound.
    """
    import flopy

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
        version=options.version,
        listunit=2,
        verbose=False,
        model_ws=str(folder),
    )
    flopy.modflow.ModflowNwt(
        mf,
        headtol=options.headtol,
        fluxtol=options.fluxtol,
        maxiterout=options.maxiterout,
        thickfact=options.thickfact,
        linmeth=options.linmeth,
        iprnwt=1,
        ibotav=options.ibotav,
        options=options.complexity,
        Continue=options.continue_run,
        **solver_numbers(options),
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
        tsmult=np.asarray(t.tsmult, dtype=float),
        steady=np.asarray(t.steady, dtype=bool),
        start_datetime=start,
    )
    ibound, strt, chd = _bas_payload(model, nrow, ncol)
    _refuse_heads_below_bottom(model, ibound, strt, chd)
    flopy.modflow.ModflowBas(
        mf, ibound=ibound, strt=strt, hnoflo=options.hnoflo, ichflg=options.fixed_head_flow
    )
    if chd:
        flopy.modflow.ModflowChd(mf, stress_period_data=chd)
    hk = np.asarray(model.K, dtype=float).reshape(nlay, nrow, ncol)
    sy = np.asarray(model.Sy, dtype=float).reshape(nlay, nrow, ncol)
    ss = np.asarray(model.Ss, dtype=float).reshape(nlay, nrow, ncol)
    if model.K33 is not None:
        layvka, vka = np.zeros(nlay, dtype=int), model.K33.reshape(nlay, nrow, ncol)
    else:
        layvka, vka = 1, model.K_over_Kv  # LAYVKA 1: VKA is the ratio K / Kv
    flopy.modflow.ModflowUpw(
        mf,
        laytyp=np.ones(nlay, dtype=int),
        laywet=np.zeros(nlay, dtype=int),
        layavg=AVERAGINGS[options.cell_averaging],
        hk=hk,
        sy=sy,
        ss=ss,
        vka=vka,
        iphdry=options.iphdry,
        hdry=options.hdry,
        layvka=layvka,
        extension="upw",
        unitnumber=None,
        noparcheck=False,
    )
    if writes_recharge(model):
        flopy.modflow.ModflowRch(
            mf,
            rech=_package_periods(model.recharge, nrow, ncol),
            nrchop=3 if options.recharge_layer == "highest" else 1,
        )
    evaporation = model.evaporation
    if evaporation is not None:
        flopy.modflow.ModflowEvt(
            mf,
            evtr=_package_periods(evaporation.rate, nrow, ncol),
            surf=np.asarray(evaporation.surface, dtype=float).reshape(nrow, ncol),
            nevtop=options.nevtop,
            exdp=float(evaporation.depth),
            ievt=options.ievt,
            ipakcb=1,
        )
    drn = _drain_spd(model, nrow, ncol)
    if drn is not None:
        flopy.modflow.ModflowDrn(mf, stress_period_data=drn)
    wel = _well_spd(model, ncol)
    if wel is not None:
        flopy.modflow.ModflowWel(
            mf,
            ipakcb=1,
            stress_period_data=wel,
            options=None
            if options.well_reduction is None
            else [f"specify {options.well_reduction} 0"],
        )
    oc = flopy.modflow.ModflowOc(
        mf,
        stress_period_data=output_control_words(t.nstp),
        extension=["oc", "hds", "cbc"],
        unitnumber=None,
        compact=options.compact,
    )
    oc.reset_budgetunit(fname=f"{sim_name}.cbc")
    if link:
        flopy.modflow.ModflowLmt(
            mf,
            output_file_name=link,
            extension="lmt8",
            output_file_format="unformatted",
            unitnumber=None,
        )
    return mf, ibound


# %% building, writing and running
def build(model: Model, options: Options, call: Call, upstream=()) -> Sim:
    """Build the MODFLOW-NWT model of a Model in memory, without writing its files.

    Parameters
    ----------
    model : Model
        Model of the flow run.
    options : Options
        Options of the flow solver, from `[solver]`.
    call : Call
        Bounds and working folder of this run.
    upstream : tuple, optional
        Not used.

    Returns
    -------
    Sim
        Sim holding the flopy model in memory.

    Raises
    ------
    SolverError
        When the mesh is not regular or K is not finite on every cell.
    """
    if model.grid.engine != "regular" or model.grid.shape is None:
        raise SolverError(
            f"modflow_nwt builds its grid on a regular raster, and this mesh engine is "
            f'{model.grid.engine!r}: write [mesh] engine = "regular"',
            code="E407",
        )
    if model.K is None or not np.all(np.isfinite(model.K)):
        raise SolverError(
            'modflow_nwt reads K on every cell, set [model.K], or write mode = "prepare" in [run]',
            code="E405",
        )
    name = MODEL_NAME
    sim_name = safe_name(name)
    with work_folder(call, name) as folder:
        link = options.link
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
    """Write the input files, once.

    Parameters
    ----------
    sim : Sim
        Built flow run, from `solvers.modflow_nwt.flow.build`.
    """
    native = sim.native
    native["flopy"].write_input()
    native["written"] = True


def saved_heads(sim: Sim) -> tuple[np.ndarray, np.ndarray, list[tuple[int, int]]]:
    """Every saved head (T, nlay, n) in m, its time in s and its (kstp, kper).

    A dry cell and an inactive one are NaN: MODFLOW-NWT writes `hdry` and `hnoflo` there,
    which are no water level.

    Parameters
    ----------
    sim : Sim
        Solved flow run, from `solvers.modflow_nwt.flow.run`.

    Returns
    -------
    heads : np.ndarray
        Saved heads, (T, nlay, n), in m, NaN on dry and inactive cells.
    times : np.ndarray
        Their times, (T,), in s.
    stamps : list[tuple[int, int]]
        Their (kstp, kper), from 0.
    """
    file = sim.folder / f"{sim.native['sim_name']}.hds"
    heads, times, stamps = modflow_files.saved_heads(file, *sim.model.column.botm.shape)
    for mark in (sim.options.hdry, sim.options.hnoflo):
        heads[np.isclose(heads, mark, atol=sim.options.mark_tolerance)] = np.nan
    return heads, times, stamps


def _steady_start(sim: Sim) -> np.ndarray:
    """Solve one auxiliary steady NWT model and return its final head, (nlay, nrow, ncol).

    A cell that is dry at the steady state starts at its bottom.

    Parameters
    ----------
    sim : Sim
        Built flow run, from `solvers.modflow_nwt.flow.build`.

    Returns
    -------
    np.ndarray
        Final head of the steady model, (nlay, nrow, ncol), in m, the bottom of the cell where dry.
    """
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
    limit = time_limit(sim.options, sim.call)
    execute([native["exe"], f"{aux_name}.nam"], root, sim.call, limit, "MODFLOW-NWT")
    native_aux = {"sim_name": aux_name}
    heads, _, _ = saved_heads(dataclasses.replace(sim, native=native_aux, folder=root))
    head = np.where(np.isnan(heads[-1]), model.column.botm, heads[-1]).reshape(nlay, nrow, ncol)
    np.savez(
        sim.folder / "_steady_state_initial_conditions.npz",
        head_m=head,
        solver=np.asarray(["modflow_nwt"]),
        source=np.asarray(["model.initial.steady_state"]),
    )
    return head


def run(sim: Sim, on_step=None) -> Sim:
    """Write the files if needed, solve, and read the saved heads. `on_step` sees each saved step.

    Parameters
    ----------
    sim : Sim
        Built flow run, from `solvers.modflow_nwt.flow.build`.
    on_step : Callable | None, optional
        Function given a `StepView` for each saved step, once the solve is over.

    Returns
    -------
    Sim
        The same Sim, with the head at the end of each period in `native`.
    """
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
    limit = time_limit(sim.options, sim.call)
    native["stdout"] = execute(
        [native["exe"], f"{native['sim_name']}.nam"], sim.folder, sim.call, limit, "MODFLOW-NWT"
    )
    heads, times, stamps = saved_heads(sim)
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


# %% budgets
def _period_ends(stamps: list) -> list[int]:
    """Positions of the last saved step of each period: a stamp closes its period.

    Parameters
    ----------
    stamps : list
        (kstp, kper) of each saved step, from 0. From `solvers.modflow_nwt.flow.saved_heads`.

    Returns
    -------
    list[int]
        Position of the last saved step of each period.
    """
    keys = [(int(kstp), int(kper)) for kstp, kper in stamps]
    return [i for i in range(len(keys)) if i + 1 == len(keys) or keys[i + 1][1] != keys[i][1]]


def _groups(steps: list[tuple[int, int]], stamps: list[tuple[int, int]]) -> list[list[int]]:
    """The saved steps each stamp closes, in time order (a stamp closes its period).

    Parameters
    ----------
    steps : list[tuple[int, int]]
        (kstp, kper) of each saved step of the file, in time order. Set in
        `solvers.modflow_nwt.flow.budget`.
    stamps : list[tuple[int, int]]
        (kstp, kper) that close the wanted groups. Set in `solvers.modflow_nwt.flow.budget`.

    Returns
    -------
    list[list[int]]
        Positions of the steps each stamp closes.
    """
    groups, start = [], 0
    for stamp in stamps:
        stop = steps.index(stamp) + 1
        groups.append(list(range(start, stop)))
        start = stop
    return groups


def budget(cbc: Path, stamps: list, nlay: int, n: int) -> tuple[dict[str, np.ndarray], list[str]]:
    """Per-cell budget terms (time, nlay, n) in m3/s, one slice per stamp, steps weighted by length.

    Parameters
    ----------
    cbc : Path
        Cell budget file of the run. Set in `solvers.modflow_nwt.flow.observe` or
        `solvers.modflow_nwt.flow.read`.
    stamps : list
        (kstp, kper) of each kept slice, from 0. From `Sim.native` or set in
        `solvers.modflow_nwt.flow.read`.
    nlay : int
        Number of layers. Set in `solvers.modflow_nwt.flow.observe` or
        `solvers.modflow_nwt.flow.read`.
    n : int
        Number of cells in a layer. Set in `solvers.modflow_nwt.flow.observe` or
        `solvers.modflow_nwt.flow.read`.

    Returns
    -------
    terms : dict[str, np.ndarray]
        Flow of each budget term, (time, nlay, n), in m3/s, by name in `FIELDS`.
    order : list[str]
        Term names in the order of the file.
    """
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
        term = modflow_files.component(text)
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


def listing_balance(lst: Path, stamps: list):
    """The water balance of the listing, one row per stamp, from its RATES table, in m3/s.

    Parameters
    ----------
    lst : Path
        Listing file of the run. Set in `solvers.modflow_nwt.flow.read`.
    stamps : list
        (kstp, kper) of each kept slice, from 0. Set in `solvers.modflow_nwt.flow.read`.

    Returns
    -------
    pandas.DataFrame
        Rows of `mass_balance`, one per stamp found in the listing, in m3/s.
    """
    import flopy
    import pandas as pd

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
            """Average one column of the listing over the steps of a period.

            Parameters
            ----------
            key : str
                Name of the column, such as "TOTAL_IN".
            sel : list[int], optional
                Rows of the listing that belong to the period.
            w : np.ndarray, optional
                Weight of each row, the share of its step length.

            Returns
            -------
            float
                Weighted mean.
            """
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


# %% reading the results
def _dis_readback(sim: Sim, nlay: int, n: int):
    """top, botm and ibound as the written DIS and BAS6 files read back (they carry E15.6 values).

    Parameters
    ----------
    sim : Sim
        Solved flow run, from `solvers.modflow_nwt.flow.run`.
    nlay : int
        Number of layers. Set in `solvers.modflow_nwt.flow.read`.
    n : int
        Number of cells in a layer. Set in `solvers.modflow_nwt.flow.read`.

    Returns
    -------
    tuple
        top (n,), botm (nlay, n) and ibound (nlay, n) as the files hold them.
    """
    import flopy

    name = str(sim.native["sim_name"])
    m = flopy.modflow.Modflow.load(
        f"{name}.nam",
        exe_name=str(
            bin_dir() / binary_name("mfnwt")
        ),  # flopy warns of a missing mf2005 without it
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
    """Hand heads, water-table altitude, budgets, vertical mesh, and checks to the store.

    Parameters
    ----------
    sim : Sim
        Solved flow run, from `solvers.modflow_nwt.flow.run`.
    store : Store
        Store of the run that receives the results.
    keep : frozenset[str] | None, optional
        Names of the fields to keep, None for all.
    """
    import pandas as pd

    native = sim.native
    model = sim.model
    nlay, n = model.column.botm.shape
    name = str(native["sim_name"])
    folder = sim.folder
    heads = native.get("heads")
    if heads is None:
        all_heads, _times, all_stamps = saved_heads(sim)
        ends = _period_ends(all_stamps)
        heads, stamps = all_heads[ends], [all_stamps[i] for i in ends]
    else:
        stamps = native["stamps"]
    written = set(WRITES) if keep is None else keep
    ends_s = ends_epoch_s(model.time)[: heads.shape[0]]
    start_s = int(model.time.start.astype("datetime64[s]").astype(np.int64))
    starts_s = (
        np.concatenate([[start_s], ends_s[:-1]]) if ends_s.size else np.zeros(0, dtype=np.int64)
    )
    bounds_s = (
        np.column_stack([starts_s, ends_s]) if ends_s.size else np.zeros((0, 2), dtype=np.int64)
    )
    steady = np.asarray(model.time.steady, dtype=np.int8)[: ends_s.size]
    store.write_time(ends_s, bounds_s, steady, dated=model.time.dated)
    if "head" in written:
        store.write_field("head", heads)
    if "water_table_altitude" in written:
        store.write_field("water_table_altitude", water_table_altitude(heads, model.column.botm))
    cbc = folder / f"{name}.cbc"
    terms, order = budget(cbc, stamps, nlay, n) if cbc.is_file() else ({}, [])
    catchment = catchment_cells(model.descent)
    for term in order:
        if term in written:
            store.write_field(term, terms[term])
    if hasattr(store, "write_budget_policy"):
        kept_terms = sorted(t for t in order if t in written and t.startswith("budget_"))
        store.write_budget_policy("all" if keep is None else "subset", kept_terms)
    if terms:
        store.write_table("budgets", budget_rows({term: terms[term] for term in order}, catchment))
    if "cell_activity" in written:
        store.write_field("cell_activity", np.asarray(model.column.idomain, dtype=np.int8))
    # The DIS the run wrote carries E15.6 values, so the solver reads it back and has
    # the last word on the vertical mesh.
    if (folder / f"{name}.nam").is_file():
        top, botm, _ibound = _dis_readback(sim, nlay, n)
        layer_top = np.vstack([top.reshape(1, -1), botm[:-1]])
        if "ground_altitude" in written:
            store.write_field("ground_altitude", top)
        if "layer_top" in written:
            store.write_field("layer_top", layer_top)
        if "layer_bottom" in written:
            store.write_field("layer_bottom", botm)
    lst = folder / f"{name}.list"
    if lst.is_file():
        store.write_table("mass_balance", listing_balance(lst, stamps))
        found = modflow_files.listing_discrepancies(lst)
        if found:
            checks = pd.DataFrame(
                {
                    "solver": "modflow_nwt",
                    "name": [
                        "water_budget_percent_discrepancy",
                        "water_budget_worst_percent_discrepancy",
                    ],
                    "value": [found[-1], max(found, key=abs)],
                    "unit": "%",
                }
            )
            store.write_table("checks", checks)
    at = str(model.time.ends[-1].astype("datetime64[s]")) if model.time.dated else None
    store.write_state("head", heads[-1], {"at": at}, ("layer", "face"))


def _flat_cell(grid, cell: tuple[int, int, int]) -> int:
    """Give the index in its layer of a cell (layer, row, col).

    Parameters
    ----------
    grid : Grid
        Mesh of the run. From `Sim.model`.
    cell : tuple[int, int, int]
        Cell (layer, row, col), row 0 on a mesh without rows. Set in
        `solvers.modflow_nwt.flow.observe`.

    Returns
    -------
    int
        Index of the cell in its layer.

    Raises
    ------
    SolverError
        When the cell is outside the grid or has a row on a mesh without rows.
    """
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


# %% observing a cell
def observe(sim: Sim, requests) -> dict[str, np.ndarray]:
    """Answer a batch of `solvers.Request` after a run.

    A request is a head at a cell, a budget term or the drain discharge.

    Parameters
    ----------
    sim : Sim
        Solved flow run, from `solvers.modflow_nwt.flow.run`.
    requests : Iterable[Request]
        Quantities asked of the run.

    Returns
    -------
    dict[str, np.ndarray]
        Values of each request by its id, heads in m and flows in m3/s.

    Raises
    ------
    SolverError
        When a request cannot be served.
    """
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
            answers[request.id] = heads[idx, request.cell[0], flat]
        elif request.name == "discharge" and request.support == "domain":
            if "budget_drain" not in terms:
                raise SolverError("the budget of this run holds no drain term", code="E406")
            answers[request.id] = outflow_per_cell(terms["budget_drain"])[idx]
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
    """The (0, row, col) of the cell whose centre is nearest to (x, y), within one cell size.

    Parameters
    ----------
    sim : Sim
        Solved flow run, from `solvers.modflow_nwt.flow.run`.
    x : float
        Coordinate of the point in the CRS of the mesh.
    y : float
        Coordinate of the point in the CRS of the mesh.

    Returns
    -------
    tuple[int, int, int] | None
        Cell (0, row, col), None when the point is farther than one cell size from it.
    """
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
    """The top active layer of the column at (row, col), 0 when the column has none.

    Parameters
    ----------
    sim : Sim
        Solved flow run, from `solvers.modflow_nwt.flow.run`.
    row : int
        Row of the column, 0 on a mesh without rows.
    col : int
        Column, or cell number on a mesh without rows.

    Returns
    -------
    int | None
        Top active layer, 0 for an inactive column, None outside the mesh.
    """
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


# %% registry
AVERAGINGS = {"harmonic": 0, "logarithmic": 1, "arithmetic_logarithmic": 2}
"""`cell_averaging` -> LAYAVG of the UPW package."""

XMD_METHODS = {"cg": 0, "orthomin": 1, "bicgstab": 2}
"""`acceleration` of [solver.xmd] -> IACL of the NWT package."""

XMD_ORDERINGS = {"none": 0, "rcm": 1, "md": 2}
"""`ordering` of [solver.xmd] -> NORDER of the NWT package."""
