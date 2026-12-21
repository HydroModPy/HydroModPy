"""Reading the MODFLOW 6 flow outputs: the store write, observe, locate, face-flow sign.

A tiny 1x3 DIS run is written and solved with the mf6 binary, so `write`, `observe`,
`locate`, `top_active_layer` and the face-flow sign run on real solver files without the
oracle. The three oracle cases compare the store against the v2 snapshot; they are skipped
when the oracle or the lot harness is missing.
"""

from __future__ import annotations

import dataclasses
import json
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.call import Call
from hydromodpy.grid import Grid
from hydromodpy.model import Model
from hydromodpy.model.column import Column
from hydromodpy.model.initial import HeadRule
from hydromodpy.model.wells import Well
from hydromodpy.platform import bin_dir, binary_name
from hydromodpy.solvers import Request, Sim, _mf6_read, mf6
from hydromodpy.store import MemoryStore
from hydromodpy.time import TimeAxis

NOTES = Path("/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21")
ORACLE = NOTES / "oracle"
HARNESS = NOTES / "work/L04/shared/oracle_run.py"
CASES = ORACLE / "cases"
EXE = bin_dir() / binary_name("mf6")

FIELD_KEYS = (
    r"^fields/(head|budget/.*|derived/.*|mesh/(idomain|layer_thickness)"
    r"|final_state/.*|lake_state_final/.*|face_flow|connection_cells)$"
)
OWN_TABLES = ("budgets", "mass_balance", "metrics", "timeseries", "sfr_reaches")

# reference values computed with the v2 extractors on the raw run folders (v2_ref.py)
V2_HEAD = {"c0": [20.906604797576314], "c1": [20.906604669396412], "c2": [20.001852057412783]}
V2_DISCHARGE = [0.009260348792038187]
V2_STAGE = [1.1709181551273047, 1.2327443431874732, 1.241007580947482]
V2_VOLUME = [117367.34524101844, 117861.95474549978, 117928.06064757986]
V2_REACH_NET0_22 = [0.0007801290351492769, 0.0007800470230702293]


def row_grid() -> Grid:
    """One row of three 10 m x 10 m cells, row 0 north."""
    vertices = np.array(
        [
            (0.0, 10.0),
            (10.0, 10.0),
            (20.0, 10.0),
            (30.0, 10.0),
            (0.0, 0.0),
            (10.0, 0.0),
            (20.0, 0.0),
            (30.0, 0.0),
        ]
    )
    cells = np.array([[0, 1, 5, 4], [1, 2, 6, 5], [2, 3, 7, 6]], dtype=np.int64)
    return Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine="regular",
        shape=(1, 3),
        crs="EPSG:2154",
    )


def one_period_time() -> TimeAxis:
    t0 = np.datetime64("2003-01-01T00:00:00", "s")
    return TimeAxis(
        start=t0,
        ends=np.array([t0 + np.timedelta64(1, "D")], dtype="datetime64[s]"),
        steady=np.array([False]),
        nstp=np.ones(1, dtype=np.int64),
        tsmult=np.ones(1),
    )


def small_model() -> Model:
    """A Model on the three-cell row, one layer of 5 m under a 10 m ground."""
    grid = row_grid()
    n = grid.n_cells
    return Model(
        grid=grid,
        column=Column(
            ground=np.full(n, 10.0),
            top=np.full(n, 10.0),
            botm=np.full((1, n), 5.0),
            idomain=np.ones((1, n), dtype=np.int32),
        ),
        ground=np.full(n, 10.0),
        K=np.full((1, n), 1e-4),
        K33=None,
        Sy=np.full((1, n), 0.2),
        Ss=np.full((1, n), 1e-5),
        time=one_period_time(),
        recharge=np.full((1, n), 1.0e-8),
        initial=HeadRule("top"),
    )


def write_and_run_tiny(folder: Path) -> Path:
    """A 1x3 DIS model solved by the mf6 binary: CHD 8 m west, 6 m east, a drain in the middle."""
    import flopy

    sim = flopy.mf6.MFSimulation(sim_name="tiny", sim_ws=str(folder), exe_name=str(EXE))
    flopy.mf6.ModflowTdis(sim, nper=1, perioddata=[(86400.0, 1, 1.0)], time_units="seconds")
    ims = flopy.mf6.ModflowIms(
        sim,
        print_option="NONE",
        outer_dvclose=1e-8,
        inner_dvclose=1e-10,
        outer_maximum=50,
        inner_maximum=50,
    )
    gwf = flopy.mf6.ModflowGwf(sim, modelname="tiny", save_flows=True)
    sim.register_ims_package(ims, [gwf.name])
    flopy.mf6.ModflowGwfdis(gwf, nlay=1, nrow=1, ncol=3, delr=10.0, delc=10.0, top=10.0, botm=5.0)
    flopy.mf6.ModflowGwfic(gwf, strt=8.0)
    flopy.mf6.ModflowGwfnpf(gwf, icelltype=0, k=1e-4)
    flopy.mf6.ModflowGwfsto(gwf, sy=0.2, ss=1e-5, iconvert=1, transient={0: True})
    flopy.mf6.ModflowGwfrcha(gwf, recharge={0: 1e-8})
    flopy.mf6.ModflowGwfchd(gwf, stress_period_data={0: [[(0, 0, 0), 8.0], [(0, 0, 2), 6.0]]})
    flopy.mf6.ModflowGwfdrn(gwf, stress_period_data={0: [[(0, 0, 1), 7.0, 1e-3]]}, save_flows=True)
    flopy.mf6.ModflowGwfoc(
        gwf,
        head_filerecord="tiny.hds",
        budget_filerecord="tiny.cbc",
        saverecord=[("HEAD", "ALL"), ("BUDGET", "ALL")],
    )
    sim.write_simulation(silent=True)
    subprocess.run([str(EXE)], cwd=folder, check=True, capture_output=True, text=True)
    return folder


def tiny_sim(scratch: Path, run: Path) -> Sim:
    return Sim(
        small_model(),
        mf6.Options(name="tiny"),
        Call.local(scratch),
        "hydromodpy.solvers.mf6",
        native={"name": "tiny", "sim_name": "tiny"},
        folder=run,
    )


def test_connection_pairs_of_a_1x3_strip():
    ia = np.array([0, 2, 5, 7])
    ja = np.array([0, 1, 1, 0, 2, 2, 1])
    cells, positions = _mf6_read.connection_pairs(ia, ja)
    assert cells.tolist() == [[0, 1], [1, 2]]
    # the position of a pair is the `ja` entry of the larger cell pointing at the smaller one,
    # and FLOW-JA-FACE there is positive from the smaller to the larger flat cell index
    assert positions.tolist() == [3, 6]


@pytest.mark.skipif(not EXE.exists(), reason="no mf6 binary")
def test_face_flow_sign_on_a_1x3_strip(scratch: Path):
    run = write_and_run_tiny(scratch / "run")
    grid = _mf6_read.grid_connections(run, "tiny")
    assert grid is not None
    cells, positions = _mf6_read.connection_pairs(grid[0], grid[1])
    assert cells.tolist() == [[0, 1], [1, 2]]
    _, _, stamps = _mf6_read.heads(run / "tiny.hds", 1, 3)
    flows = _mf6_read.face_flows(run / "tiny.cbc", stamps, positions)
    assert flows.shape == (len(stamps), 2)
    assert (flows > 0.0).all()  # the head falls west to east, so the flow runs to larger indices


@pytest.mark.skipif(not EXE.exists(), reason="no mf6 binary")
def test_write_and_observe_on_a_tiny_run(scratch: Path):
    run = write_and_run_tiny(scratch / "run")
    sim = tiny_sim(scratch, run)
    store = MemoryStore()
    _mf6_read.write(sim, store)
    assert set(("head", "drain", "recharge", "constant_head", "face_flow", "idomain")) <= set(
        store.fields
    )
    assert set(("budgets", "mass_balance", "metrics")) <= set(store.tables)
    assert set(("head", "lake_stage")) <= set(store.state)
    assert store.fields["head"].shape[1:] == (1, 3)

    got = _mf6_read.observe(
        sim,
        [
            Request("h", "head", "cell", cell=(0, 0, 1)),
            Request("q", "discharge", "domain"),
            Request("d", "drain", "domain"),
        ],
    )
    assert np.allclose(got["h"], store.fields["head"][:, 0, 1])
    assert got["q"].shape == got["d"].shape == (store.fields["head"].shape[0],)
    assert (got["q"] >= 0.0).all()

    assert _mf6_read.locate(sim, 15.0, 5.0) == (0, 0, 1)
    assert _mf6_read.locate(sim, 15.0, 500.0) is None
    assert _mf6_read.top_active_layer(sim, 0, 1) == 0
    assert _mf6_read.top_active_layer(sim, 5, 0) is None


@pytest.mark.skipif(not EXE.exists(), reason="no mf6 binary")
def test_write_honours_keep(scratch: Path):
    run = write_and_run_tiny(scratch / "run")
    sim = tiny_sim(scratch, run)
    store = MemoryStore()
    _mf6_read.write(sim, store, keep=frozenset({"head", "face_flow", "connection_cells"}))
    assert set(store.fields) == {"head", "face_flow", "connection_cells"}
    assert store.fields["connection_cells"].tolist() == [[0, 1], [1, 2]]


def solver_copy(case: str, dest: Path) -> dict:
    """Copy the raw v2 solver folder of one oracle case, return its `native` dict."""
    man = json.loads((CASES / case / "manifest.json").read_text())
    run = Path(man["source_run"]) if man.get("source_run") else None
    if run is None:
        runs = man["runs"]
        run = Path(runs[0] if isinstance(runs, list) else next(iter(runs.values()))["source_run"])
    src = next(d for d in (run / "solver").iterdir() if d.is_dir())
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(src, dest)
    name = src.name
    lsts = [p for p in dest.glob("*.lst") if p.name != "mfsim.lst"]
    native = {"name": name, "sim_name": lsts[0].stem}
    return native


def sim_of_case(case: str, scratch: Path) -> Sim:
    sys.path.insert(0, str(NOTES / "work/L04/shared"))
    from oracle_run import model_of_case

    config, call, model, backend, options, module = model_of_case(case, scratch / "proj")
    folder = scratch / "run"
    native = solver_copy(case, folder)
    return Sim(model, options, call, "hydromodpy.solvers.mf6", native=native, folder=folder)


@pytest.mark.skipif(
    not (HARNESS.is_file() and (CASES / "projects/demo_transient/demo_mf6").is_dir()),
    reason="oracle or lot harness missing",
)
@pytest.mark.parametrize(
    "case",
    [
        "projects/demo_transient/demo_mf6",
        "projects/lake_island/a6_lake_and_wall",
        "projects/cheze_valley/cheze_valley",
    ],
)
def test_write_against_the_oracle(case: str, scratch: Path):
    sys.path.insert(0, str(ORACLE))
    sys.path.insert(0, str(NOTES / "work/L04/shared"))
    import compare
    from oracle_run import snapshot_of

    from hydromodpy.fields import FIELDS

    sim = sim_of_case(case, scratch)
    snap, _ = snapshot_of(case)
    with np.load(snap / "fields.npz", allow_pickle=False) as z:
        precision = "compact" if "quantization_info" in z.files else "exact"
    store = MemoryStore(precision=precision)
    _mf6_read.write(sim, store)

    fields = {FIELDS[k].path: v for k, v in store.fields.items()}
    for k, v in store.state.items():
        key = k if k.startswith(("final_state/", "lake_state_final/")) else "final_state/" + k
        fields[key] = v
    rows = compare.compare(snap, {"fields": fields}, groups=("fields",), keys=FIELD_KEYS)
    bad = [r for r in rows if r.status != "ok"]
    assert not bad, f"{case}: {[(r.key, r.status, r.shape) for r in bad]}"

    import pandas as pd

    my_tables = scratch / "tables"
    my_tables.mkdir()
    for tname, frame in store.tables.items():
        frame.to_parquet(my_tables / f"{tname}.parquet")
    ref_tables = scratch / "refcase" / "tables"
    ref_tables.mkdir(parents=True)
    for tname in OWN_TABLES:
        src = snap / "tables" / f"{tname}.parquet"
        if not src.is_file():
            continue
        if tname == "sfr_reaches":
            assert tname in store.tables, f"{case}: table {tname} missing from the store"
        elif tname not in store.tables:
            continue
        df = pd.read_parquet(src)
        if tname == "timeseries":
            mine = store.tables["timeseries"]
            pairs = set(zip(mine["station_id"], mine["variable"]))
            df = df[[(a, b) in pairs for a, b in zip(df["station_id"], df["variable"])]]
        if tname == "metrics":
            store.tables["metrics"]["station_id"] = df["station_id"].iloc[0]
            store.tables["metrics"].to_parquet(my_tables / "metrics.parquet")
            df = df[df["metric"].isin(store.tables["metrics"]["metric"])]
        df.to_parquet(ref_tables / f"{tname}.parquet")
    trows = [
        r
        for r in compare.compare_tables(scratch / "refcase", my_tables)
        if r.key.split("/")[1] in OWN_TABLES
    ]
    tbad = [r for r in trows if r.status != "ok"]
    assert not tbad, f"{case}: {[(r.key, r.status, r.shape) for r in tbad]}"

    if case.endswith("cheze_valley"):  # the sfr_reaches rows, exactly, column by column
        ref = pd.read_parquet(snap / "tables" / "sfr_reaches.parquet").sort_values("reach_id")
        got = store.tables["sfr_reaches"].sort_values("reach_id")
        assert len(got) == len(ref), f"{len(got)} sfr_reaches rows against {len(ref)}"
        for col in ("reach_id", "network_id", "reach", "cell2d", "layer", "strahler", "downstream"):
            mine = [list(v) if isinstance(v, (list, np.ndarray)) else v for v in got[col]]
            theirs = [list(v) if isinstance(v, (list, np.ndarray)) else v for v in ref[col]]
            assert mine == theirs, f"sfr_reaches/{col} differs"


@pytest.mark.skipif(
    not (HARNESS.is_file() and (CASES / "projects/demo_transient/demo_mf6").is_dir()),
    reason="oracle or lot harness missing",
)
def test_observe_against_the_v2_reference(scratch: Path):
    sim = sim_of_case("projects/demo_transient/demo_mf6", scratch / "demo")
    got = _mf6_read.observe(
        sim,
        [
            Request("c0", "head", "cell", cell=(0, 0, 0)),
            Request("c1", "head", "cell", cell=(0, 5, 0)),
            Request("c2", "head", "cell", cell=(0, 19, 19)),
            Request("q", "discharge", "domain"),
        ],
    )
    for key, ref in V2_HEAD.items():
        assert np.allclose(got[key], ref, rtol=1e-6, atol=1e-9), key
    assert np.allclose(got["q"], V2_DISCHARGE, rtol=1e-9, atol=1e-12)

    sim = sim_of_case("projects/lake_island/a6_lake_and_wall", scratch / "lake")
    got = _mf6_read.observe(
        sim,
        [
            Request("stage", "stage", "lake", key="reservoir"),
            Request("volume", "volume", "lake", key="reservoir"),
        ],
    )
    assert np.allclose(got["stage"], V2_STAGE, rtol=1e-9, atol=1e-12)
    assert np.allclose(got["volume"], V2_VOLUME, rtol=1e-9, atol=1e-9)

    sim = sim_of_case("projects/cheze_valley/cheze_valley", scratch / "cheze")
    got = _mf6_read.observe(sim, [Request("r", "discharge", "reach", key="net0:22")])
    assert np.allclose(got["r"], V2_REACH_NET0_22, rtol=1e-9, atol=1e-12)
    assert _mf6_read.locate(sim, *map(float, sim.model.grid.centres[150])) == (0, 0, 150)
    assert _mf6_read.top_active_layer(sim, 5, 0) == 0


def write_and_run_well_tiny(folder: Path) -> Path:
    """A 1x3 DIS model with one well pumping far beyond what the cell can give, so
    MODFLOW 6 dries the cell and AUTO_FLOW_REDUCE throttles it below the requested rate."""
    import flopy

    sim = flopy.mf6.MFSimulation(sim_name="tiny", sim_ws=str(folder), exe_name=str(EXE))
    flopy.mf6.ModflowTdis(sim, nper=1, perioddata=[(86400.0, 1, 1.0)], time_units="seconds")
    ims = flopy.mf6.ModflowIms(
        sim,
        print_option="NONE",
        outer_dvclose=1e-8,
        inner_dvclose=1e-10,
        outer_maximum=50,
        inner_maximum=50,
    )
    gwf = flopy.mf6.ModflowGwf(sim, modelname="tiny", save_flows=True)
    sim.register_ims_package(ims, [gwf.name])
    flopy.mf6.ModflowGwfdis(gwf, nlay=1, nrow=1, ncol=3, delr=10.0, delc=10.0, top=10.0, botm=5.0)
    flopy.mf6.ModflowGwfic(gwf, strt=[8.0, 0.0, 6.0])  # the well cell starts dry
    flopy.mf6.ModflowGwfnpf(gwf, icelltype=1, k=1e-4)  # convertible, so the cell can dry
    flopy.mf6.ModflowGwfsto(gwf, sy=0.2, ss=1e-5, iconvert=1, transient={0: True})
    flopy.mf6.ModflowGwfrcha(gwf, recharge={0: 1e-8})
    flopy.mf6.ModflowGwfchd(gwf, stress_period_data={0: [[(0, 0, 0), 8.0], [(0, 0, 2), 6.0]]})
    flopy.mf6.ModflowGwfwel(
        gwf,
        stress_period_data={0: [[(0, 0, 1), -1.0e4]]},
        auto_flow_reduce=0.1,
        save_flows=True,
    )
    flopy.mf6.ModflowGwfoc(
        gwf,
        head_filerecord="tiny.hds",
        budget_filerecord="tiny.cbc",
        saverecord=[("HEAD", "ALL"), ("BUDGET", "ALL")],
    )
    sim.write_simulation(silent=True)
    subprocess.run([str(EXE)], cwd=folder, check=True, capture_output=True, text=True)
    return folder


@pytest.mark.skipif(not EXE.exists(), reason="no mf6 binary")
def test_wells_pumped_percent_of_a_throttled_well(scratch: Path):
    """The metrics row 100 * applied / requested, both weighted by the step length read
    from the cbc times (v2 _well_volumes + pumped_percent): one throttled well on a 1x3
    strip pins the row."""
    import flopy

    run = write_and_run_well_tiny(scratch / "well")
    rate = -1.0e4
    model = dataclasses.replace(
        small_model(), wells=(Well(name="w0", layer=0, cell=1, rate=np.array([rate])),)
    )
    got = _mf6_read.wells_pumped_percent(run / "tiny.cbc", model, 3)
    assert got is not None and 0.0 <= got < 100.0  # the dried cell throttled the well off

    cbc = flopy.utils.CellBudgetFile(str(run / "tiny.cbc"), precision="double")
    times = np.asarray(cbc.get_times(), dtype=float)
    dt = float(np.diff(np.concatenate(([0.0], times)))[0])
    recs = cbc.get_data(text="WEL")
    applied = sum(float(item["q"]) for rec in recs for item in np.atleast_1d(rec))
    expected = 100.0 * abs(applied * dt) / abs(rate * dt)
    assert got == expected
