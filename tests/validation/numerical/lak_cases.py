"""Case builders for the ported v2 numerical LAK / SFR / MVR validation tests.

v2 origin (REF = ~/.cache/hmp-frozen/74654eb1d):
`validation_cases/numerical/steady/lak_merritt_konikow_p01/` (geometry.py, runtime_lak.py,
reference.py, tolerances.toml), `validation_cases/numerical/transient/lak_pleasant_transient/`
(geometry.py, runtime_lak.py, grid_equivalence.py, cross_grid.py, tolerances*.toml),
`validation_cases/numerical/transient/sfr_lak_mvr/case.py` and `validation_cases/shared/lake_inputs.py`.

Each case assembles the target `Model` by hand (hydromodpy.model, hydromodpy.grid,
hydromodpy.time) exactly as the v2 case assembled its own inputs, then solves it with
`hydromodpy.solvers.solve(model, "modflow6", options, call)`. The pure flopy reference of the
Merritt case is test code, ported as the v2 wrote it (feet/days DIS + get_lak_connections).

The oracle part harvests the target workspace with NOTES/oracle/harvest.py and compares it
with the v2 snapshot: integer arrays bit for bit, float arrays at the 9 significant digits the
v2 hand-built sims wrote (flopy default precision), and the saved heads within 1e-9 relative.
Package labels are normalized across `-`/`_` suffixes, so `lak-1` of the pure flopy p02
snapshot and `lak` of the target are the same key. `compare_with_snapshot(gap_keys=...)`
exempts the keys of a known, asserted gap (the p02 LAK connections) from the equality check.
Floats are compared at 5e-9 abs/rel, not bit for bit: the snapshots went through flopy's
default 8-decimal text format, so a snapshot float carries up to 5e-9 of rounding.
"""

from __future__ import annotations

import csv
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from hydromodpy.call import Call
from hydromodpy.grid import Grid
from hydromodpy.model import Model
from hydromodpy.model.boundaries import FixedHead
from hydromodpy.model.column import Column
from hydromodpy.model.initial import SolvedState
from hydromodpy.model.lake_cells import apply_lake_mask, polygon_overlap
from hydromodpy.model.lakes import Lake, lake_connections
from hydromodpy.model.model import frozen
from hydromodpy.model.streams import ReachNetwork
from hydromodpy.model.transfers import Transfer
from hydromodpy.solvers import mf6, solve
from hydromodpy.time import TimeAxis

REF = Path("/home/bb/.cache/hmp-frozen/74654eb1d")
"""The frozen v2, read only: case data files (abacus csv, lake maps) are read from here."""

NOTES = Path("/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21")
ORACLE = NOTES / "oracle"
ORACLE_CASES = ORACLE / "cases" / "projects"

FEET_TO_M = 0.3048
SECONDS_PER_DAY = 86400.0
CFD_TO_M3_PER_S = FEET_TO_M**3 / SECONDS_PER_DAY  # one ft3/day in m3/s

ORACLE_PACKAGES = ("lak", "mvr", "sfr", "dis", "disv", "npf", "chd", "evta")
"""Snapshot packages compared against the target workspace (label without its `-N`/`_N` suffix)."""

HEADS_RTOL = 1e-9
"""Relative tolerance of the saved heads against the snapshot outputs."""


# --- mesh, column, lake, heads -------------------------------------------------


def quad_grid(delr: np.ndarray, delc: np.ndarray) -> Grid:
    """A structured quad grid, row 0 north, flat cell ids row-major (v2 `_variable_spacing_planar_mesh`)."""
    nrow, ncol = int(delc.size), int(delr.size)
    x_edges = np.concatenate([[0.0], np.cumsum(np.asarray(delr, dtype=float))])
    y_edges = np.concatenate([[0.0], np.cumsum(np.asarray(delc, dtype=float)[::-1])])[::-1]
    vertices = np.array(
        [[x_edges[i], y_edges[j]] for j in range(nrow + 1) for i in range(ncol + 1)], dtype=float
    )
    cells = np.empty((nrow * ncol, 4), dtype=np.int64)
    for r in range(nrow):
        for c in range(ncol):
            n0 = r * (ncol + 1) + c
            cells[r * ncol + c] = [n0, n0 + 1, n0 + ncol + 2, n0 + ncol + 1]
    return Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine="regular",
        shape=(nrow, ncol),
    )


def column_of(grid: Grid, top_m: float, botm_m: list[float]) -> Column:
    """An all-active column of uniform top and layer bottoms."""
    n = grid.n_cells
    nlay = len(botm_m)
    top = np.full(n, float(top_m))
    return Column(
        ground=top.copy(),
        top=top,
        botm=np.stack([np.full(n, float(b)) for b in botm_m]),
        idomain=np.ones((nlay, n), dtype=int),
    )


def lake_record(
    grid: Grid,
    column: Column,
    *,
    lake_id: str,
    lake_index: int,
    cells: list[int],
    bedleak_s: float,
    abacus_rows: list[tuple[float, float, float]],
    start_stage: float,
    surfdep: float,
    forcings: dict[str, np.ndarray],
    occupied_layers: int = 1,
    occupied_by_cell: dict[int, int] | None = None,
    outlets: tuple = (),
) -> Lake:
    """One `Lake` record: the home-grown connections (`lake_connections`), the abacus table."""
    conn = lake_connections(
        grid,
        column,
        lake_index=lake_index,
        lake_id=lake_id,
        cells=cells,
        bedleak=bedleak_s,
        occupied_layers=occupied_layers,
        occupied_layers_by_cell=occupied_by_cell,
    )
    rows = sorted((float(s), float(v), float(a)) for s, v, a in abacus_rows)
    return Lake(
        id=lake_id,
        cells=np.asarray(sorted(int(c) for c in cells), dtype=np.int64),
        conn_layer=conn[0],
        conn_cell=conn[1],
        conn_kind=conn[2],
        conn_bedleak=conn[3],
        conn_belev=conn[4],
        conn_telev=conn[5],
        conn_len=conn[6],
        conn_width=conn[7],
        table_stage=np.array([r[0] for r in rows]),
        table_volume=np.array([r[1] for r in rows]),
        table_sarea=np.array([r[2] for r in rows]),
        start_stage=float(start_stage),
        surfdep=float(surfdep),
        outlets=outlets,
        forcings={k: np.asarray(v, dtype=float) for k, v in forcings.items()},
        steady_hold=False,
    )


def side_heads(
    nlay: int,
    nrow: int,
    ncol: int,
    head_left: float,
    head_right: float,
    *,
    only_above_botm: list[float] | None = None,
) -> FixedHead:
    """The left/right constant heads in the v2 row order: per layer, per row, left then right
    (the v2 Merritt and Pleasant cases interleave the two sides row by row).

    With `only_above_botm` (the layer bottoms), a side is skipped on the layers whose bottom
    sits above its head, as the v2 Pleasant case does (MF6 rejects a CHD below the cell bottom).
    """
    layers: list[int] = []
    cells: list[int] = []
    heads: list[float] = []
    for lay in range(nlay):
        left_ok = only_above_botm is None or head_left > only_above_botm[lay]
        right_ok = only_above_botm is None or head_right > only_above_botm[lay]
        for r in range(nrow):
            if left_ok:
                layers.append(lay)
                cells.append(r * ncol)
                heads.append(float(head_left))
            if right_ok:
                layers.append(lay)
                cells.append(r * ncol + ncol - 1)
                heads.append(float(head_right))
    return FixedHead(
        name="sides",
        where="west",
        layers=np.asarray(layers, dtype=np.int64),
        cells=np.asarray(cells, dtype=np.int64),
        head=np.asarray([heads], dtype=float),
    )


def time_axis(
    perlen_s: list[float], nstp: list[int], tsmult: list[float], steady: list[bool]
) -> TimeAxis:
    """An undated axis of the given periods (seconds)."""
    t0 = np.datetime64("1970-01-01T00:00:00", "s")
    ends = [t0]
    for length in perlen_s:
        ends.append(ends[-1] + np.timedelta64(int(length), "s"))
    return TimeAxis(
        start=t0,
        ends=np.asarray(ends[1:], dtype="datetime64[s]"),
        steady=np.asarray(steady, dtype=bool),
        nstp=np.asarray(nstp, dtype=np.int64),
        tsmult=np.asarray(tsmult, dtype=float),
        dated=False,
    )


def solve_case(model: Model, name: str, root: Path, **runtime_kw) -> object:
    """Solve the model with the target modflow6 solver in `root`, return the Sim."""
    options = mf6.Options(name=name, runtime=mf6.Runtime(**runtime_kw))
    call = Call.local(root)
    return solve(model, "modflow6", options, call)


def base_runtime(**kw) -> dict:
    """The IMS settings the v2 hand-built sims used, as modflow6 Runtime keywords."""
    base = dict(
        ims_print_option="SUMMARY",
        mf6_ims_complexity="MODERATE",
        mf6_linear_acceleration="BICGSTAB",
        mf6_outer_maximum=500,
        mf6_inner_maximum=200,
        mf6_outer_dvclose=1.0e-7,
        mf6_inner_dvclose=1.0e-8,
        mf6_inner_rclose=1.0e-4,
        mf6_newton=True,
        mf6_newton_under_relaxation=False,
    )
    base.update(kw)
    return base


# --- run readers (v2 comparison.py / runtime_lak.py ports) ----------------------


def stage_per_period(sim, n_periods: int) -> tuple[float, ...]:
    """The lake stage at the end of every stress period (v2 `_stage_per_period`)."""
    stage_obj = sim.native["gwf"].lak.output.stage()
    last_by_period: dict[int, tuple[int, int]] = {}
    for kstp, kper in stage_obj.get_kstpkper():
        last_by_period[int(kper)] = (int(kstp), int(kper))
    return tuple(
        float(np.ravel(stage_obj.get_data(kstpkper=last_by_period[p]))[-1])
        for p in range(n_periods)
    )


def read_lake_budget_csv(path: Path) -> tuple[float, float, float]:
    """`(GWF_IN, GWF_OUT, PERCENT_DIFFERENCE)` of the last row of a LAK budget CSV (v2 reference.py)."""
    with path.open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    if not rows:
        raise ValueError(f"Empty LAK budget CSV: {path}")
    last = rows[-1]
    return float(last["GWF_IN"]), float(last["GWF_OUT"]), float(last["PERCENT_DIFFERENCE"])


def budget_percent_per_period(path: Path, n_periods: int) -> tuple[float, ...]:
    """The LAK percent discrepancy at the end of every period (v2 `_budget_percent_per_period`)."""
    with path.open("r", encoding="utf-8", newline="") as fh:
        percents = [float(r["PERCENT_DIFFERENCE"]) for r in csv.DictReader(fh)]
    return _last_value_per_period(percents, n_periods)


def exchange_flux_per_period(path: Path, n_periods: int) -> tuple[float, ...]:
    """The net lake-aquifer GWF exchange per period (v2 `_exchange_flux_per_period`)."""
    with path.open("r", encoding="utf-8", newline="") as fh:
        net = [float(r["GWF_IN"]) - float(r["GWF_OUT"]) for r in csv.DictReader(fh)]
    return _last_value_per_period(net, n_periods)


def max_budget_percent(path: Path) -> float:
    """Worst absolute LAK percent discrepancy across all steps (v2 `_max_budget_percent`)."""
    with path.open("r", encoding="utf-8", newline="") as fh:
        return max(abs(float(r["PERCENT_DIFFERENCE"])) for r in csv.DictReader(fh))


def _last_value_per_period(values: list[float], n_periods: int) -> tuple[float, ...]:
    """Split an equally periodic per-step series into per-period last values (v2)."""
    total = len(values)
    transient = n_periods - 1
    if transient <= 0:
        return (values[-1],)
    remaining = total - 1
    if remaining % transient != 0:
        return tuple([values[-1]] * n_periods)
    per_transient = remaining // transient
    out = [values[0]]
    for p in range(transient):
        out.append(values[1 + (p + 1) * per_transient - 1])
    return tuple(out)


# --- the oracle comparison ------------------------------------------------------


def _norm_key(key: str) -> str:
    """Normalize a harvested key: `|` separators, package label without its `-N`/`_N` suffix."""
    parts = key.replace("/", "|").split("|")
    if len(parts) > 2:
        parts[2] = re.sub(r"[-_]\d+$", "", parts[2])
    return "|".join(parts)


def _same_at_snapshot_precision(a: np.ndarray, b: np.ndarray) -> bool:
    """Equality at the precision the v2 hand-built sims wrote (flopy default format).

    The v2 wrote fixed 8 decimals for most list data and 9 significant digits in E format
    for the large ones, so a snapshot value carries an error of up to 5e-9 absolute or
    5e-9 relative; integers are compared bit for bit.
    """
    if a.dtype.kind in "biuM":
        return bool(np.array_equal(a, b))
    if a.shape != b.shape:
        return False
    if a.size == 0:
        return True
    if np.array_equal(a, b, equal_nan=True):
        return True
    return bool(
        np.allclose(
            np.asarray(a, dtype=float),
            np.asarray(b, dtype=float),
            rtol=5e-9,
            atol=5e-9,
            equal_nan=True,
        )
    )


def compare_with_snapshot(
    snapshot_dir: Path,
    sim_folder: Path,
    heads: np.ndarray,
    *,
    scale: float = 1.0,
    heads_shape: tuple[int, ...] | None = None,
    convert=None,
    heads_rtol: float = HEADS_RTOL,
    gap_keys: set[str] | None = None,
) -> list[str]:
    """Compare the target workspace with a v2 snapshot; return the list of problems.

    Every snapshot key of the LAK, MVR, SFR, DIS/DISV, NPF, CHD and EVTA packages is
    compared (integers bit for bit, floats at the snapshot's write precision); the saved
    heads are compared within `heads_rtol` relative after reshaping and scaling (`scale`
    converts the target SI value to the snapshot's unit). `convert(key, array)` may
    rewrite a snapshot array before the comparison (unit or cellid conversion), or return
    None to skip the key. Normalized keys listed in `gap_keys` must exist on both sides but
    are not compared: they belong to a gap the caller asserts separately, with its cause
    (the p02 LAK connections, 45 per lake on the target against 57 on the pure flopy
    snapshot). Missing snapshot: no problems (skipped).
    """
    inputs = snapshot_dir / "inputs.npz"
    outputs = snapshot_dir / "outputs.npz"
    if not inputs.is_file():
        return []
    sys.path.insert(0, str(ORACLE))
    import harvest

    snapshot = np.load(inputs)
    target_arrays, _, _ = harvest.solver_inputs(sim_folder)
    target = {_norm_key(k): v for k, v in target_arrays.items()}
    problems: list[str] = []
    for key in sorted(snapshot.files):
        parts = key.split("|")
        if len(parts) < 3 or parts[0] != "mf6" or parts[2].endswith("_obs"):
            continue
        if re.split(r"[-_]", parts[2])[0] not in ORACLE_PACKAGES:
            continue
        ref = snapshot[key]
        if convert is not None:
            ref = convert(key, ref)
            if ref is None:
                continue
        normed = _norm_key(key)
        if normed not in target:
            problems.append(f"missing key {key}")
            continue
        if gap_keys is not None and normed in gap_keys:
            continue
        if not _same_at_snapshot_precision(np.asarray(ref), target[normed]):
            problems.append(f"different key {key}")
    if outputs.is_file() and "hds|head" in np.load(outputs):
        ref = np.load(outputs)["hds|head"]
        got = np.asarray(heads, dtype=float) * scale
        if heads_shape is not None:
            ref = ref.reshape(ref.shape[0], *heads_shape)
            got = got.reshape(got.shape[0], *heads_shape)
        if ref.shape != got.shape:
            problems.append(f"heads shape {ref.shape} vs {got.shape}")
        else:
            wet = np.abs(ref) < 1e29  # heads of dry cells carry the 1e30 sentinel
            rel = np.abs(ref - got) / np.maximum(np.abs(ref), 1e-300)
            worst = float(np.nanmax(rel[wet])) if wet.any() else 0.0
            if worst > heads_rtol:
                problems.append(f"heads max relative difference {worst:.3g}")
    return problems


# --- Merritt & Konikow p01 (steady LAK, ex-gwf-lak-p01) -------------------------


@dataclass(frozen=True)
class MerrittP01:
    """The p01 case numbers, in SI (v2 geometry.py / metadata.toml, feet/days converted)."""

    nlay: int
    nrow: int
    ncol: int
    delr_ft: np.ndarray
    top_ft: float
    botm_ft: tuple[float, ...]
    lake_rows: tuple[int, int]
    lake_cols: tuple[int, int]
    bed_ft: float
    stage_init_ft: float
    bedleak_day: float
    abacus_ft: tuple[float, ...]
    rain_day: float
    evap_day: float
    k11_day: float
    k33_day: tuple[float, ...]
    ss_day: float
    sy: float
    strt_ft: float
    head_left_ft: float
    head_right_ft: float
    recharge_day: float
    perlen_day: float
    nstp: int
    tsmult: float

    @property
    def lake_cells(self) -> list[int]:
        r0, r1 = self.lake_rows
        c0, c1 = self.lake_cols
        return [r * self.ncol + c for r in range(r0, r1) for c in range(c0, c1)]

    @property
    def bed_elevation_m(self) -> float:
        return self.bed_ft * FEET_TO_M

    def abacus_rows_m(self) -> list[tuple[float, float, float]]:
        """The vertical-walled abacus in SI: area constant, volume linear above the bed (v2)."""
        r0, r1 = self.lake_rows
        c0, c1 = self.lake_cols
        area_ft2 = float(
            sum(self.delr_ft[c] * self.delr_ft[r] for r in range(r0, r1) for c in range(c0, c1))
        )
        area = area_ft2 * FEET_TO_M**2
        bed = self.bed_elevation_m
        return [(s * FEET_TO_M, area * (s * FEET_TO_M - bed), area) for s in self.abacus_ft]


MERRITT_P01 = MerrittP01(
    nlay=5,
    nrow=17,
    ncol=17,
    delr_ft=np.array(
        [
            250.0,
            1000.0,
            1000.0,
            1000.0,
            1000.0,
            1000.0,
            500.0,
            500.0,
            500.0,
            500.0,
            500.0,
            1000.0,
            1000.0,
            1000.0,
            1000.0,
            1000.0,
            250.0,
        ]
    ),
    top_ft=500.0,
    botm_ft=(107.0, 97.0, 87.0, 77.0, 67.0),
    lake_rows=(6, 11),
    lake_cols=(6, 11),
    bed_ft=107.0,
    stage_init_ft=110.0,
    bedleak_day=0.1,
    abacus_ft=(107.0, 110.0, 120.0, 140.0, 160.0, 180.0, 200.0),
    rain_day=0.0116,
    evap_day=0.0103,
    k11_day=30.0,
    k33_day=(1179.0, 30.0, 30.0, 30.0, 30.0),
    ss_day=3.0e-4,
    sy=0.2,
    strt_ft=115.0,
    head_left_ft=160.0,
    head_right_ft=140.0,
    recharge_day=0.0116,
    perlen_day=5000.0,
    nstp=100,
    tsmult=1.02,
)

MERRITT_TOLERANCES = {
    "structural": {"n_connections": 45, "n_vertical": 25, "n_horizontal": 20},
    "stage": {"final_stage_abs_error_m": 0.5, "rmse_stage_m": 0.5},
    "exchange": {"lake_gwf_exchange_rel_err": 0.05},
    "budget": {"budget_percent_discrepancy": 1.0},
}
"""v2 lak_merritt_konikow_p01/tolerances.toml, kept verbatim."""


def merritt_model(case: MerrittP01 = MERRITT_P01) -> Model:
    """The target Model of the p01 HMP side, in SI (v2 runtime_lak.py `_hmp_model` + flopy build)."""
    grid = quad_grid(case.delr_ft * FEET_TO_M, case.delr_ft * FEET_TO_M)
    n = grid.n_cells
    nlay = case.nlay
    column = column_of(grid, case.top_ft * FEET_TO_M, [b * FEET_TO_M for b in case.botm_ft])
    column = apply_lake_mask(column, {"lac0": case.lake_cells}, occupied_layers=1)
    lake = lake_record(
        grid,
        column,
        lake_id="lac0",
        lake_index=0,
        cells=case.lake_cells,
        bedleak_s=case.bedleak_day / SECONDS_PER_DAY,
        abacus_rows=case.abacus_rows_m(),
        start_stage=case.stage_init_ft * FEET_TO_M,
        surfdep=0.1,
        forcings={
            "rainfall": np.array([case.rain_day * FEET_TO_M / SECONDS_PER_DAY]),
            "evaporation": np.array([case.evap_day * FEET_TO_M / SECONDS_PER_DAY]),
        },
    )
    chd = side_heads(
        nlay,
        case.nrow,
        case.ncol,
        case.head_left_ft * FEET_TO_M,
        case.head_right_ft * FEET_TO_M,
    )
    model = Model(
        grid=grid,
        column=column,
        ground=np.asarray(column.top, dtype=float).copy(),
        K=np.full((nlay, n), case.k11_day * FEET_TO_M / SECONDS_PER_DAY),
        K33=np.stack([np.full(n, k * FEET_TO_M / SECONDS_PER_DAY) for k in case.k33_day]),
        Sy=np.full((nlay, n), case.sy),
        Ss=np.full((nlay, n), case.ss_day / SECONDS_PER_DAY),
        time=time_axis([case.perlen_day * SECONDS_PER_DAY], [case.nstp], [case.tsmult], [False]),
        recharge=np.full((1, n), case.recharge_day * FEET_TO_M / SECONDS_PER_DAY),
        initial=SolvedState(head=np.full((nlay, n), case.strt_ft * FEET_TO_M), solver="modflow6"),
        boundaries=(chd,),
        lakes=(lake,),
    )
    return frozen(model)


def merritt_reference_simulation(workspace: Path, case: MerrittP01 = MERRITT_P01):
    """The pure flopy upstream reference (feet/days DIS + `get_lak_connections`), v2 reference.py."""
    import flopy

    from hydromodpy.platform import bin_dir, binary_name

    exe = str(bin_dir() / binary_name("mf6"))
    nlay, nrow, ncol = case.nlay, case.nrow, case.ncol
    shape3d = (nlay, nrow, ncol)
    sim = flopy.mf6.MFSimulation(sim_name="lakp01ref", sim_ws=str(workspace), exe_name=exe)
    flopy.mf6.ModflowTdis(
        sim,
        nper=1,
        perioddata=((case.perlen_day, case.nstp, case.tsmult),),
        time_units="days",
    )
    flopy.mf6.ModflowIms(
        sim,
        print_option="summary",
        complexity="MODERATE",
        linear_acceleration="bicgstab",
        outer_maximum=500,
        outer_dvclose=1.0e-7,
        inner_maximum=200,
        inner_dvclose=1.0e-8,
        rcloserecord="1.0e-4 strict",
    )
    gwf = flopy.mf6.ModflowGwf(sim, modelname="lakp01ref", newtonoptions="newton", save_flows=True)
    flopy.mf6.ModflowGwfdis(
        gwf,
        length_units="feet",
        nlay=nlay,
        nrow=nrow,
        ncol=ncol,
        delr=case.delr_ft,
        delc=case.delr_ft,
        idomain=np.ones(shape3d, dtype=int),
        top=case.top_ft,
        botm=list(case.botm_ft),
    )
    flopy.mf6.ModflowGwfnpf(
        gwf,
        icelltype=1,
        k=case.k11_day,
        k33=list(case.k33_day),
        save_specific_discharge=True,
    )
    flopy.mf6.ModflowGwfsto(gwf, iconvert=1, sy=case.sy, ss=case.ss_day)
    flopy.mf6.ModflowGwfic(gwf, strt=case.strt_ft)
    chd_spd = []
    for k in range(nlay):
        chd_spd += [[k, i, 0, case.head_left_ft] for i in range(nrow)]
        chd_spd += [[k, i, ncol - 1, case.head_right_ft] for i in range(nrow)]
    flopy.mf6.ModflowGwfchd(gwf, stress_period_data=chd_spd)
    flopy.mf6.ModflowGwfrcha(gwf, recharge=case.recharge_day)

    lake_map = np.ones(shape3d, dtype=np.int32) * -1
    r0, r1 = case.lake_rows
    c0, c1 = case.lake_cols
    lake_map[0, r0:r1, c0:c1] = 0
    lake_map = np.ma.masked_where(lake_map < 0, lake_map)
    idomain_wlakes, pakdata_dict, lak_conn = flopy.mf6.utils.get_lak_connections(
        gwf.modelgrid, lake_map, bedleak=case.bedleak_day
    )
    area_ft2 = float(
        sum(case.delr_ft[c] * case.delr_ft[r] for r in range(r0, r1) for c in range(c0, c1))
    )
    table = [
        (float(s), float(area_ft2 * (s - case.bed_ft)), float(area_ft2)) for s in case.abacus_ft
    ]
    lak = flopy.mf6.ModflowGwflak(
        gwf,
        pname="LAK",
        boundnames=True,
        print_stage=True,
        save_flows=True,
        nlakes=1,
        ntables=1,
        packagedata=[[0, case.stage_init_ft, pakdata_dict[0], "lac0"]],
        connectiondata=lak_conn,
        tables=[[0, "lac0.laktab"]],
        perioddata={
            0: [
                [0, "RAINFALL", case.rain_day],
                [0, "EVAPORATION", case.evap_day],
            ]
        },
        surfdep=0.1,
        stage_filerecord="lakp01ref.lak.stage",
        budget_filerecord="lakp01ref.lak.cbc",
        budgetcsv_filerecord="lakp01ref.lak.budget.csv",
    )
    flopy.mf6.ModflowUtllaktab(
        gwf, nrow=len(table), ncol=3, table=table, filename="lac0.laktab", parent_file=lak
    )
    gwf.dis.idomain = idomain_wlakes
    flopy.mf6.ModflowGwfoc(
        gwf,
        head_filerecord="lakp01ref.hds",
        budget_filerecord="lakp01ref.cbc",
        saverecord=[("HEAD", "LAST"), ("BUDGET", "LAST")],
    )
    return sim, gwf, lak_conn


# --- Plainfield transient LAK (lak_pleasant_transient) --------------------------


@dataclass(frozen=True)
class Pleasant:
    """The transient multi-layer LAK case, in SI (v2 geometry.py / metadata.toml)."""

    nlay: int = 4
    nrow: int = 15
    ncol: int = 15
    cell_m: float = 40.0
    top_m: float = 340.0
    botm_m: tuple[float, ...] = (336.0, 332.0, 328.0, 324.0)
    occupied_layers: int = 2
    lake_rows: tuple[int, int] = (5, 10)
    lake_cols: tuple[int, int] = (5, 10)
    bedleak_day: float = 0.1
    stage_init_m: float = 336.0
    k11_m_day: float = 5.0
    k33_m_day: tuple[float, ...] = (5.0, 0.5, 0.5, 0.5)
    ss_per_m: float = 1.0e-5
    sy: float = 0.2
    strt_m: float = 336.0
    head_left_m: float = 337.0
    head_right_m: float = 335.0
    recharge_m_day: float = 0.0015
    steady_days: float = 1000.0
    transient_days: float = 30.0
    transient_n_steps: int = 10
    n_transient_periods: int = 3
    rainfall_m_day: tuple[float, ...] = (0.0030, 0.0060, 0.0010, 0.0005)
    evaporation_m_day: tuple[float, ...] = (0.0025, 0.0020, 0.0040, 0.0050)
    runoff_m3_day: tuple[float, ...] = (500.0, 1500.0, 200.0, 50.0)

    @property
    def n_periods(self) -> int:
        return 1 + self.n_transient_periods

    @property
    def n_cells(self) -> int:
        return self.nrow * self.ncol

    @property
    def lake_cells(self) -> list[int]:
        r0, r1 = self.lake_rows
        c0, c1 = self.lake_cols
        return [r * self.ncol + c for r in range(r0, r1) for c in range(c0, c1)]

    @property
    def bed_elevation_m(self) -> float:
        return float(self.botm_m[self.occupied_layers - 1])

    @property
    def abacus_rows(self) -> list[tuple[float, float, float]]:
        return pleasant_abacus()

    def time(self) -> TimeAxis:
        perlen = [self.steady_days * SECONDS_PER_DAY] + [
            self.transient_days * SECONDS_PER_DAY
        ] * self.n_transient_periods
        nstp = [1] + [self.transient_n_steps] * self.n_transient_periods
        steady = [True] + [False] * self.n_transient_periods
        return time_axis(perlen, nstp, [1.0] * self.n_periods, steady)


PLEASANT = Pleasant()

PLEASANT_TOLERANCES = {
    "structural": {
        "n_connections": 65,
        "n_vertical": 25,
        "n_horizontal": 40,
        "horizontal_layer_0": 20,
        "horizontal_layer_1": 20,
        "occupied_layers": 2,
    },
    "stage": {"period_stage_abs_error_m": 0.05, "min_stage_swing_m": 0.1},
    "budget": {"budget_percent_discrepancy": 1.0},
}
"""v2 lak_pleasant_transient/tolerances.toml, kept verbatim."""

GRID_EQUIVALENCE_TOLERANCES = {
    "triangle": {
        "stage": {"max_abs_stage_diff_m": 0.06},
        "exchange": {"steady_exchange_rel_diff": 0.05},
        "budget": {"budget_percent_discrepancy": 1.0},
        "mesh": {"min_irregular_lake_cells": 25},
    },
    "voronoi": {
        "stage": {"max_abs_stage_diff_m": 0.059},
        "exchange": {"steady_exchange_rel_diff": 0.05},
        "budget": {"budget_percent_discrepancy": 1.0},
        "mesh": {"min_irregular_lake_cells": 100},
    },
}
"""v2 tolerances_grid_equivalence{,_voronoi}.toml, kept verbatim."""


def pleasant_abacus() -> list[tuple[float, float, float]]:
    """The Plainfield stage/volume/area table, thinned every 10 rows (v2 geometry.py)."""
    path = (
        REF
        / "validation_cases/numerical/transient/lak_pleasant_transient/data/stage_area_volume.csv"
    )
    with path.open("r", encoding="utf-8", newline="") as fh:
        rows = [r for r in csv.DictReader(fh) if r["name"] == "Plainfield"]
    rows.sort(key=lambda r: float(r["stage"]))
    selected = rows[::10]
    if rows[-1] not in selected:
        selected.append(rows[-1])
    return [(float(r["stage"]), float(r["volume"]), float(r["area"])) for r in selected]


def pleasant_model(
    case: Pleasant = PLEASANT,
    grid: Grid | None = None,
    name: str = "lakplsnt",
    lake_cells: list[int] | None = None,
) -> Model:
    """The target Model of the transient case on `grid` (the quad grid by default)."""
    if grid is None:
        grid = quad_grid(np.full(case.ncol, case.cell_m), np.full(case.nrow, case.cell_m))
    if lake_cells is None:
        lake_cells = case.lake_cells if grid.shape is not None else irregular_lake_cells(grid, case)
    n = grid.n_cells
    nlay = case.nlay
    column = column_of(grid, case.top_m, list(case.botm_m))
    column = apply_lake_mask(
        column, {"plainfield": lake_cells}, occupied_layers=case.occupied_layers
    )
    lake = lake_record(
        grid,
        column,
        lake_id="plainfield",
        lake_index=0,
        cells=lake_cells,
        bedleak_s=case.bedleak_day / SECONDS_PER_DAY,
        abacus_rows=case.abacus_rows,
        start_stage=case.stage_init_m,
        surfdep=0.1,
        forcings={
            "rainfall": np.asarray(case.rainfall_m_day) / SECONDS_PER_DAY,
            "evaporation": np.asarray(case.evaporation_m_day) / SECONDS_PER_DAY,
            "runoff": np.asarray(case.runoff_m3_day) / SECONDS_PER_DAY,
        },
        occupied_layers=case.occupied_layers,
    )
    chd = side_heads(
        nlay,
        case.nrow,
        case.ncol,
        case.head_left_m,
        case.head_right_m,
        only_above_botm=list(case.botm_m) if grid.shape is not None else None,
    )
    if grid.shape is None:
        chd = _irregular_chd(case, grid, column)
    model = Model(
        grid=grid,
        column=column,
        ground=np.asarray(column.top, dtype=float).copy(),
        K=np.full((nlay, n), case.k11_m_day / SECONDS_PER_DAY),
        K33=np.stack([np.full(n, k / SECONDS_PER_DAY) for k in case.k33_m_day]),
        Sy=np.full((nlay, n), case.sy),
        Ss=np.full((nlay, n), case.ss_per_m),
        time=case.time(),
        recharge=np.full((case.n_periods, n), case.recharge_m_day / SECONDS_PER_DAY),
        initial=SolvedState(head=np.full((nlay, n), case.strt_m), solver="modflow6"),
        boundaries=(chd,),
        lakes=(lake,),
    )
    return frozen(model)


def _irregular_chd(case: Pleasant, grid: Grid, column: Column) -> FixedHead:
    """Constant heads on the left/right edges of an unstructured grid (v2 `_irregular_chd`)."""
    domain = case.ncol * case.cell_m
    margin = case.cell_m * 0.6
    centres = np.asarray(grid.centres, dtype=float)
    layers: list[int] = []
    cells: list[int] = []
    heads: list[float] = []
    for cell in range(grid.n_cells):
        x = float(centres[cell, 0])
        if x < margin:
            head = case.head_left_m
        elif x > domain - margin:
            head = case.head_right_m
        else:
            continue
        for lay in range(case.nlay):
            if head > case.botm_m[lay] and int(column.idomain[lay, cell]) == 1:
                layers.append(lay)
                cells.append(cell)
                heads.append(head)
    return FixedHead(
        name="sides",
        where="west",
        layers=np.asarray(layers, dtype=np.int64),
        cells=np.asarray(cells, dtype=np.int64),
        head=np.asarray([heads], dtype=float),
    )


# --- grid equivalence (triangle / voronoi legs, v2 grid_equivalence.py, cross_grid.py)


def lake_polygon(case: Pleasant):
    """The lake footprint polygon in mesh coordinates (v2 `_lake_polygon`)."""
    from shapely.geometry import Polygon

    cell = case.cell_m
    x0, x1 = case.lake_cols[0] * cell, case.lake_cols[1] * cell
    y_top = case.nrow * cell
    y1 = y_top - case.lake_rows[0] * cell
    y0 = y_top - case.lake_rows[1] * cell
    return Polygon([(x0, y0), (x1, y0), (x1, y1), (x0, y1)])


def irregular_lake_cells(grid: Grid, case: Pleasant) -> list[int]:
    """The lake cells on an unstructured mesh: every cell the polygon overlaps (v2 `resolve_lake_cells`)."""
    cells, _ = polygon_overlap(grid, lake_polygon(case))
    return [int(c) for c in cells]


def triangle_grid(case: Pleasant) -> Grid:
    """The jittered Delaunay triangle mesh of the v2 leg (v2 `_triangular_solver_mesh`, seed 42)."""
    from scipy.spatial import Delaunay, cKDTree

    domain = case.ncol * case.cell_m
    poly = lake_polygon(case)
    x0, y0, x1, y1 = poly.bounds
    halo, fine_m = 40.0, 20.0
    rng = np.random.default_rng(42)
    coarse = case.cell_m
    g = np.arange(0.0, domain + 1.0, coarse)
    gx, gy = np.meshgrid(g, g)
    background = np.column_stack([gx.ravel(), gy.ravel()]).astype(float)
    away = (
        (background[:, 0] < x0 - halo)
        | (background[:, 0] > x1 + halo)
        | (background[:, 1] < y0 - halo)
        | (background[:, 1] > y1 + halo)
    )
    background = background[away]
    interior = (
        (background[:, 0] > 0.0)
        & (background[:, 0] < domain)
        & (background[:, 1] > 0.0)
        & (background[:, 1] < domain)
    )
    background[interior] += rng.uniform(-8.0, 8.0, size=background[interior].shape)
    fine_x = np.unique(np.concatenate([np.arange(x0 - halo, x1 + halo + 1.0, fine_m), [x0, x1]]))
    fine_y = np.unique(np.concatenate([np.arange(y0 - halo, y1 + halo + 1.0, fine_m), [y0, y1]]))
    fx, fy = np.meshgrid(fine_x, fine_y)
    fine = np.column_stack([fx.ravel(), fy.ravel()]).astype(float)
    on_boundary = (
        np.isclose(fine[:, 0], x0)
        | np.isclose(fine[:, 0], x1)
        | np.isclose(fine[:, 1], y0)
        | np.isclose(fine[:, 1], y1)
    )
    movable = (
        ~on_boundary
        & (fine[:, 0] > 0.0)
        & (fine[:, 0] < domain)
        & (fine[:, 1] > 0.0)
        & (fine[:, 1] < domain)
    )
    fine[movable] += rng.uniform(-fine_m * 0.2, fine_m * 0.2, size=fine[movable].shape)
    points = _dedupe_points(np.vstack([background, fine]), fine_m * 0.45)
    simplices = Delaunay(points).simplices.astype(np.int64)
    return Grid(
        vertices=points,
        cells=simplices,
        centres=points[simplices].mean(axis=1),
        engine="triangle",
    )


def voronoi_grid(case: Pleasant) -> Grid:
    """The mirrored-seed Voronoi mesh of the v2 leg (v2 cross_grid.py `_voronoi_solver_mesh`, seed 7)."""
    from shapely.geometry import box

    from hydromodpy.mesh.voronoi import cell_topology, voronoi_cells, voronoi_envelope
    from hydromodpy.mesh.voronoi_lines import local_frame

    domain = case.ncol * case.cell_m
    cell = case.cell_m
    poly = lake_polygon(case)
    x0, y0, x1, y1 = poly.bounds
    halo, fine_m = 40.0, 20.0
    rng = np.random.default_rng(7)
    centres = np.arange(cell / 2.0, domain, cell)
    bx, by = np.meshgrid(centres, centres)
    background = np.column_stack([bx.ravel(), by.ravel()]).astype(float)
    away = (
        (background[:, 0] < x0 - halo)
        | (background[:, 0] > x1 + halo)
        | (background[:, 1] < y0 - halo)
        | (background[:, 1] > y1 + halo)
    )
    background = background[away]
    edge_col = np.isclose(background[:, 0], cell / 2.0) | np.isclose(
        background[:, 0], domain - cell / 2.0
    )
    jitter = rng.uniform(-8.0, 8.0, size=background.shape)
    jitter[edge_col, 0] = 0.0
    background += jitter
    half = fine_m / 2.0
    fine_x = np.arange(x0 - halo + half, x1 + halo, fine_m)
    fine_y = np.arange(y0 - halo + half, y1 + halo, fine_m)
    fx, fy = np.meshgrid(fine_x, fine_y)
    fine = np.column_stack([fx.ravel(), fy.ravel()]).astype(float)
    fine += rng.uniform(-fine_m * 0.2, fine_m * 0.2, size=fine.shape)
    inside = (fine[:, 0] > x0) & (fine[:, 0] < x1) & (fine[:, 1] > y0) & (fine[:, 1] < y1)
    near = (
        (fine[:, 0] < x0 + fine_m)
        | (fine[:, 0] > x1 - fine_m)
        | (fine[:, 1] < y0 + fine_m)
        | (fine[:, 1] > y1 - fine_m)
    )
    outside_near = (
        ~inside
        & (fine[:, 0] > x0 - fine_m)
        & (fine[:, 0] < x1 + fine_m)
        & (fine[:, 1] > y0 - fine_m)
        & (fine[:, 1] < y1 + fine_m)
    )
    mirrors = _mirror_across_lake_lines(fine[inside & near], (x0, y0, x1, y1))
    points = _dedupe_points(np.vstack([background, fine[~outside_near], mirrors]), fine_m * 0.45)
    domain_box = box(0.0, 0.0, domain, domain)
    frame = local_frame(domain_box)
    local_domain = frame.to_local(domain_box)
    cells = voronoi_cells(frame.to_local(points), local_domain, voronoi_envelope(local_domain, 0.0))
    topology = cell_topology(cells, frame)
    vertices = frame.to_world(topology.vertices)
    rings = topology.rings
    width = max(len(r) for r in rings)
    table = np.full((len(rings), width), -1, dtype=np.int32)
    for i, ring in enumerate(rings):
        table[i, : len(ring)] = ring
    return Grid(
        vertices=np.asarray(vertices, dtype=float),
        cells=table,
        centres=np.asarray(points, dtype=float),
        engine="voronoi",
    )


def _mirror_across_lake_lines(
    seeds: np.ndarray, bounds: tuple[float, float, float, float]
) -> np.ndarray:
    """Seeds plus their images across the four lake boundary lines (v2 `_mirror_across_lake_lines`)."""
    x0, y0, x1, y1 = bounds
    out = [seeds]
    for line, axis in ((x0, 0), (x1, 0), (y0, 1), (y1, 1)):
        near = np.abs(seeds[:, axis] - line) < 20.0
        image = seeds[near].copy()
        image[:, axis] = 2.0 * line - image[:, axis]
        out.append(image)
    for xline in (x0, x1):
        for yline in (y0, y1):
            near = (np.abs(seeds[:, 0] - xline) < 20.0) & (np.abs(seeds[:, 1] - yline) < 20.0)
            image = seeds[near].copy()
            image[:, 0] = 2.0 * xline - image[:, 0]
            image[:, 1] = 2.0 * yline - image[:, 1]
            out.append(image)
    return np.vstack(out)


def _dedupe_points(points: np.ndarray, radius: float) -> np.ndarray:
    """Drop points closer than `radius` (v2 `_dedupe_points`)."""
    from scipy.spatial import cKDTree

    keep = np.ones(len(points), dtype=bool)
    tree = cKDTree(points)
    for i in range(len(points)):
        if not keep[i]:
            continue
        for j in tree.query_ball_point(points[i], radius):
            if j > i:
                keep[j] = False
    return points[keep]


# --- ex-gwf-lak-p02 (SFR + LAK + MVR) -------------------------------------------


P02 = dict(
    nlay=5,
    nrow=27,
    ncol=17,
    top_ft=200.0,
    botm_ft=(102.0, 97.0, 87.0, 77.0, 67.0),
    strt_ft=115.0,
    k_ft_day=30.0,
    ss_day=3.0e-4,
    sy=0.2,
    head_left_ft=160.0,
    head_right_ft=140.0,
    recharge_ft_day=0.0116,
    etv_rate_ft_day=0.0141,
    etv_depth_ft=15.0,
    lak_strt_ft=130.0,
    lak_etr_ft_day=0.0103,
    lak_bedleak_day=0.1,
    perlen_day=1500.0,
    nstp=200,
    tsmult=1.005,
    delr_ft=np.array(
        [
            250.0,
            1000.0,
            1000.0,
            1000.0,
            1000.0,
            1000.0,
            500.0,
            500.0,
            500.0,
            500.0,
            500.0,
            1000.0,
            1000.0,
            1000.0,
            1000.0,
            1000.0,
            250.0,
        ]
    ),
    delc_ft=np.array(
        [250.0] + [1000.0] * 5 + [500.0] * 5 + [1000.0] * 5 + [500.0] * 5 + [1000.0] * 5 + [250.0]
    ),
)
"""The p02 example numbers in feet/days (v2 sfr_lak_mvr/case.py, copied verbatim)."""

P02_LAK_OUTLETS = [
    # (outlet index, lake, invert_ft, width_ft, rough, slope)
    (0, 0, 114.85, 5.0, 0.05, 8.206324419006205e-4),
    (1, 1, 109.4286, 5.0, 0.05, 9.458197164349258e-4),
]

P02_SFR_PAKDATA = [
    [0, 1, 4, 1000, 5, 0.001103448, 123.94827, 0.5, 0.5, 0.050000001, 1, 1, 0],
    [1, 2, 4, 1000, 5, 0.001103448, 122.84483, 0.5, 0.5, 0.050000001, 2, 1, 0],
    [2, 3, 4, 1000, 5, 0.001103448, 121.74138, 0.5, 0.5, 0.050000001, 2, 1, 0],
    [3, 3, 5, 1000, 5, 0.001103448, 120.63793, 0.5, 0.5, 0.050000001, 2, 1, 0],
    [4, 3, 6, 500, 5, 0.001103448, 119.81035, 0.5, 0.5, 0.050000001, 2, 1, 0],
    [5, 3, 7, 750, 5, 0.001103448, 119.12069, 0.5, 0.5, 0.050000001, 2, 1, 0],
    [6, 4, 7, 1000, 5, 0.001103448, 118.15517, 0.5, 0.5, 0.050000001, 2, 1, 0],
    [7, 5, 7, 1000, 5, 0.001103448, 117.05173, 0.5, 0.5, 0.050000001, 1, 1, 0],
    [8, 11, 8, 1000, 5, 0.000820632, 114.43968, 0.5, 0.5, 0.050000001, 1, 1, 0],
    [9, 12, 8, 1000, 5, 0.000820632, 113.61905, 0.5, 0.5, 0.050000001, 2, 1, 0],
    [10, 13, 9, 559, 5, 0.000820632, 112.97937, 0.5, 0.5, 0.050000001, 2, 1, 0],
    [11, 13, 9, 559, 5, 0.000820632, 112.52063, 0.5, 0.5, 0.050000001, 2, 1, 0],
    [12, 14, 9, 1000, 5, 0.000820632, 111.88095, 0.5, 0.5, 0.050000001, 2, 1, 0],
    [13, 15, 9, 1000, 5, 0.000820632, 111.06032, 0.5, 0.5, 0.050000001, 1, 1, 0],
    [14, 21, 9, 1000, 5, 0.00094582, 108.95569, 0.5, 0.5, 0.050000001, 1, 1, 0],
    [15, 22, 9, 750, 5, 0.00094582, 108.1281, 0.5, 0.5, 0.050000001, 2, 1, 0],
    [16, 22, 10, 500, 5, 0.00094582, 107.53696, 0.5, 0.5, 0.050000001, 2, 1, 0],
    [17, 22, 11, 1000, 5, 0.00094582, 106.82759, 0.5, 0.5, 0.050000001, 2, 1, 0],
    [18, 22, 12, 1000, 5, 0.00094582, 105.88177, 0.5, 0.5, 0.050000001, 2, 1, 0],
    [19, 22, 13, 1000, 5, 0.00094582, 104.93595, 0.5, 0.5, 0.050000001, 2, 1, 0],
    [20, 22, 14, 1000, 5, 0.00094582, 103.99014, 0.5, 0.5, 0.050000001, 2, 1, 0],
    [21, 22, 15, 1000, 5, 0.00094582, 103.04431, 0.5, 0.5, 0.050000001, 1, 1, 0],
]
"""v2 `_SFR_PAKDATA` as [ifno, row, col, rlen, rwid, rgrd, rtp, rbth, rhk, man, nconn, ustrf, ndv], feet."""

P02_SFR_CONN = [
    [0, -1],
    [1, 0, -2],
    [2, 1, -3],
    [3, 2, -4],
    [4, 3, -5],
    [5, 4, -6],
    [6, 5, -7],
    [7, 6],
    [8, -9],
    [9, 8, -10],
    [10, 9, -11],
    [11, 10, -12],
    [12, 11, -13],
    [13, 12],
    [14, -15],
    [15, 14, -16],
    [16, 15, -17],
    [17, 16, -18],
    [18, 17, -19],
    [19, 18, -20],
    [20, 19, -21],
    [21, 20],
]
"""v2 `_SFR_CONN`: upstream ids positive, downstream negative (v2 writes them back negated)."""

P02_SFR_INFLOW_FT3_DAY = 691200.0
"""v2 `_SFR_SPD` inflow of reach 0, ft3/day."""

PUBLISHED_MVR_SPD = [
    ["SFR-1", 7, "LAK-1", 0, "FACTOR", 1.0],
    ["LAK-1", 0, "SFR-1", 8, "FACTOR", 1.0],
    ["SFR-1", 13, "LAK-1", 1, "FACTOR", 1.0],
    ["LAK-1", 1, "SFR-1", 14, "FACTOR", 0.5],
]
"""The published MVR period block (v2 case.py `_PUBLISHED_MVR_SPD`); the target names its packages SFR/LAK."""

P02_TRANSFERS = [
    Transfer("reach", 7, "lake", 0, "FACTOR", 1.0),
    Transfer("lake", 0, "reach", 8, "FACTOR", 1.0),
    Transfer("reach", 13, "lake", 1, "FACTOR", 1.0),
    Transfer("lake", 1, "reach", 14, "FACTOR", 0.5),
]
"""The four published transfers as target `Transfer` rows (0-based ids)."""

P02_TOLERANCES = {
    "published": {"lake1_final_stage_ft": 116.98, "lake2_final_stage_ft": 111.93},
    "stage": {"final_stage_abs_error_ft": 0.05},
    "mvr": {"min_transfer_cfd": 1000.0},
    "budget": {"budget_percent_discrepancy": 1.0},
}
"""v2 sfr_lak_mvr/tolerances.toml, kept verbatim."""


def p02_lake_maps() -> tuple[np.ndarray, np.ndarray]:
    """The two lake maps of layers 0 and 1, 0-based lake numbers, -1 outside (v2 `_lake_map`)."""
    data = REF / "validation_cases/numerical/transient/sfr_lak_mvr/data"
    a = np.loadtxt(data / "lakes-01.txt", dtype=int)
    b = np.loadtxt(data / "lakes-02.txt", dtype=int)
    return a - 1, b - 1


def p02_lake_cells_and_beds(lake_no: int) -> tuple[list[int], dict[int, int]]:
    """The cells of one p02 lake and its per-cell occupied-layer count (v2 lake maps)."""
    a, b = p02_lake_maps()
    nrow, ncol = P02["nrow"], P02["ncol"]
    cells = [i * ncol + j for i in range(nrow) for j in range(ncol) if a[i, j] == lake_no]
    occ = {
        i * ncol + j: (2 if b[i, j] == lake_no else 1)
        for i in range(nrow)
        for j in range(ncol)
        if a[i, j] == lake_no
    }
    return cells, occ


def p02_lake_table(
    lake_no: int, top_m: float, botm_m: list[float]
) -> list[tuple[float, float, float]]:
    """The stage/volume/area table MF6 derives itself when LAK has no tables (v2 p02).

    Volume = sum over the lake columns of cell area x (min(stage, top) - bed), sarea = the
    same sum of areas above the bed; sampled every 0.05 ft with the bed and top kinks as
    rows, so the linear interpolation of the table is exact. Verified against the v2 run:
    the stages come out identical to the no-table LAK (116.9837114 / 111.9329417 ft).
    """
    cells, occ = p02_lake_cells_and_beds(lake_no)
    ncol = P02["ncol"]
    delr = P02["delr_ft"] * FEET_TO_M
    delc = P02["delc_ft"] * FEET_TO_M
    area = np.outer(delc, delr)
    cols = [
        (area[i, j], botm_m[occ[i * ncol + j] - 1])
        for i in range(P02["nrow"])
        for j in range(ncol)
        if i * ncol + j in occ
    ]
    bed_min = min(bed for _, bed in cols)
    step = 0.05 * FEET_TO_M
    stages = sorted(set(np.round(np.arange(bed_min, top_m + 1e-9, step), 9)) | {top_m})
    rows = []
    for s in stages:
        vol = sum(a * (min(s, top_m) - bed) for a, bed in cols if s > bed)
        sar = sum(a for a, bed in cols if s > bed)
        rows.append((float(s), float(vol), float(sar)))
    return rows


def p02_model() -> Model:
    """The target Model of ex-gwf-lak-p02, in SI (v2 sfr_lak_mvr/case.py)."""
    from hydromodpy.model.lakes import Outlet
    from hydromodpy.model.recharge import Evaporation

    nlay, nrow, ncol = P02["nlay"], P02["nrow"], P02["ncol"]
    top_m = P02["top_ft"] * FEET_TO_M
    botm_m = [b * FEET_TO_M for b in P02["botm_ft"]]
    grid = quad_grid(P02["delr_ft"] * FEET_TO_M, P02["delc_ft"] * FEET_TO_M)
    n = grid.n_cells
    column = column_of(grid, top_m, botm_m)
    lake_ids = ("lake1", "lake2")
    cells_by_lake = {}
    occ_by_lake = {}
    for lake_no, lake_id in enumerate(lake_ids):
        cells, occ = p02_lake_cells_and_beds(lake_no)
        cells_by_lake[lake_id] = cells
        occ_by_lake[lake_id] = occ
    column = apply_lake_mask(column, cells_by_lake, occupied_layers_by_cell=occ_by_lake)

    outlets = tuple(
        Outlet(
            index=index,
            lake=lake,
            kind="MANNING",
            invert=invert_ft * FEET_TO_M,
            width=width_ft * FEET_TO_M,
            rough=rough,
            slope=slope,
            receiver=-1,
        )
        for index, lake, invert_ft, width_ft, rough, slope in P02_LAK_OUTLETS
    )
    lakes = tuple(
        lake_record(
            grid,
            column,
            lake_id=lake_id,
            lake_index=lake_no,
            cells=cells_by_lake[lake_id],
            bedleak_s=P02["lak_bedleak_day"] / SECONDS_PER_DAY,
            abacus_rows=p02_lake_table(lake_no, top_m, botm_m),
            start_stage=P02["lak_strt_ft"] * FEET_TO_M,
            surfdep=0.0,
            forcings={
                "rainfall": np.array([P02["recharge_ft_day"] * FEET_TO_M / SECONDS_PER_DAY]),
                "evaporation": np.array([P02["lak_etr_ft_day"] * FEET_TO_M / SECONDS_PER_DAY]),
            },
            occupied_layers=1,
            occupied_by_cell=occ_by_lake[lake_id],
            outlets=tuple(o for o in outlets if o.lake == lake_no),
        )
        for lake_no, lake_id in enumerate(lake_ids)
    )

    # SFR: the 22 published reaches (v2 _SFR_PAKDATA / _SFR_CONN / _SFR_SPD), SI.
    nreach = len(P02_SFR_PAKDATA)
    cell = np.array([row * ncol + col for _, row, col, *_ in P02_SFR_PAKDATA], dtype=np.int64)
    up_ptr = np.zeros(nreach + 1, dtype=np.int64)
    down_ptr = np.zeros(nreach + 1, dtype=np.int64)
    up: list[int] = []
    down: list[int] = []
    for ifno, conn in enumerate(P02_SFR_CONN):
        ups = [int(v) for v in conn[1:] if v >= 0]
        downs = [-int(v) for v in conn[1:] if v < 0]
        up_ptr[ifno + 1] = up_ptr[ifno] + len(ups)
        down_ptr[ifno + 1] = down_ptr[ifno] + len(downs)
        up.extend(ups)
        down.extend(downs)
    inflow = np.zeros((1, nreach))
    inflow[0, 0] = P02_SFR_INFLOW_FT3_DAY * CFD_TO_M3_PER_S
    net = ReachNetwork(
        name="sfr",
        cell=cell,
        layer=np.zeros(nreach, dtype=np.int64),
        rlen=np.array([r[3] for r in P02_SFR_PAKDATA], dtype=float) * FEET_TO_M,
        rwid=np.array([r[4] for r in P02_SFR_PAKDATA], dtype=float) * FEET_TO_M,
        rgrd=np.array([r[5] for r in P02_SFR_PAKDATA], dtype=float),
        rtp=np.array([r[6] for r in P02_SFR_PAKDATA], dtype=float) * FEET_TO_M,
        rbth=np.array([r[7] for r in P02_SFR_PAKDATA], dtype=float) * FEET_TO_M,
        rhk=np.array([r[8] for r in P02_SFR_PAKDATA], dtype=float) * FEET_TO_M / SECONDS_PER_DAY,
        man=np.array([r[9] for r in P02_SFR_PAKDATA], dtype=float),
        ustrf=np.array([r[11] for r in P02_SFR_PAKDATA], dtype=float),
        strahler=np.ones(nreach, dtype=np.int64),
        area_km2=np.ones(nreach, dtype=float),
        headwater=np.eye(1, nreach, 0, dtype=bool)[0],
        terminal=np.zeros(nreach, dtype=bool),
        terminal_lake=np.full(nreach, -1, dtype=np.int64),
        up_ptr=up_ptr,
        up_val=np.asarray(up, dtype=np.int64),
        down_ptr=down_ptr,
        down_val=np.asarray(down, dtype=np.int64),
        inflow=inflow,
    )

    # CHD: per layer, all left rows then all right rows (v2 chd_spd order).
    layers: list[int] = []
    cells: list[int] = []
    heads: list[float] = []
    for lay in range(nlay):
        for i in range(nrow):
            layers.append(lay)
            cells.append(i * ncol)
            heads.append(P02["head_left_ft"] * FEET_TO_M)
        for i in range(nrow):
            layers.append(lay)
            cells.append(i * ncol + ncol - 1)
            heads.append(P02["head_right_ft"] * FEET_TO_M)
    chd = FixedHead(
        name="sides",
        where="west",
        layers=np.asarray(layers, dtype=np.int64),
        cells=np.asarray(cells, dtype=np.int64),
        head=np.asarray([heads], dtype=float),
    )

    # EVT surface: linear 160 -> 140 ft across the columns, lake cells two feet under their bed.
    s1d = np.linspace(P02["head_left_ft"], P02["head_right_ft"], ncol)
    surf_ft = np.tile(s1d, (nrow, 1))
    a, b = p02_lake_maps()
    surf_ft[a > -1] = P02["botm_ft"][0] - 2
    surf_ft[b > -1] = P02["botm_ft"][1] - 2
    evaporation = Evaporation(
        rate=np.full((1, n), P02["etv_rate_ft_day"] * FEET_TO_M / SECONDS_PER_DAY),
        surface=surf_ft.ravel() * FEET_TO_M,
        depth=P02["etv_depth_ft"] * FEET_TO_M,
    )

    model = Model(
        grid=grid,
        column=column,
        ground=np.asarray(column.top, dtype=float).copy(),
        K=np.full((nlay, n), P02["k_ft_day"] * FEET_TO_M / SECONDS_PER_DAY),
        K33=np.full((nlay, n), P02["k_ft_day"] * FEET_TO_M / SECONDS_PER_DAY),
        Sy=np.full((nlay, n), P02["sy"]),
        Ss=np.full((nlay, n), P02["ss_day"] / SECONDS_PER_DAY),
        time=time_axis(
            [P02["perlen_day"] * SECONDS_PER_DAY], [P02["nstp"]], [P02["tsmult"]], [False]
        ),
        recharge=np.full((1, n), P02["recharge_ft_day"] * FEET_TO_M / SECONDS_PER_DAY),
        evaporation=evaporation,
        initial=SolvedState(head=np.full((nlay, n), P02["strt_ft"] * FEET_TO_M), solver="modflow6"),
        boundaries=(chd,),
        lakes=lakes,
        rivers=(net,),
        transfers=tuple(P02_TRANSFERS),
    )
    return frozen(model)


def p02_runtime() -> dict:
    """The p02 IMS settings (v2 case.py): 500/100 outer/inner, rclose 1e-6.

    The v2 closed the outer and inner loops at 1e-9; on the target's DISV path that does
    not converge (failure at time step 54, also with COMPLEX, backtracking or
    under-relaxation variants), so the port closes at 1e-8, which converges and gives the
    published stages to 2e-4 ft. The cause of the 1e-9 non-convergence is unproven: a
    one-off probe with flopy-like same-layer lake connections built in test code (57
    connections per lake, as in the snapshot) still failed at 1e-9, so the connection gap
    is not the cause.
    """
    return base_runtime(
        mf6_outer_dvclose=1.0e-8,
        mf6_inner_dvclose=1.0e-8,
        mf6_inner_rclose=1.0e-6,
        mf6_inner_maximum=100,
    )
