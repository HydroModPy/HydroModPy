"""The LAK, SFR and MVR packages of the MODFLOW 6 solver: record shaping against the oracle,
the emerged-band runoff kernel, and the refusals this module keeps.

The oracle rows run the lot harness (build the Model, solve build-only, add the packages
to the flopy model, harvest the folder) and compare the lak/sfr/mvr/laktab/obs keys with
the v2 snapshot; they are skipped when the oracle or the harness is missing.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.errors import SolverError
from hydromodpy.model import Model
from hydromodpy.model.column import Column
from hydromodpy.model.dated import ConstantForcing
from hydromodpy.model.lakes import Lake, Outlet
from hydromodpy.model.streams import ReachNetwork
from hydromodpy.solvers._mf6_lak_sfr import (
    Ts6Series,
    add_packages,
    attach_time_series,
    band_runoff,
    build_ts6_table,
    sfr_period_rows,
)
from hydromodpy.solvers.mf6 import Options, ProcessSpecific
from hydromodpy.time import TimeAxis

NOTES = Path("/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21")
ORACLE = NOTES / "oracle"
HARNESS = NOTES / "work/L04/shared/oracle_run.py"
CASES = ORACLE / "cases"


def row_grid():
    """One row of three 10 m x 10 m cells."""
    from hydromodpy.grid import Grid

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


def small_model(**kwargs) -> Model:
    """A Model on the three-cell row, one layer, with whatever `kwargs` replaces."""
    grid = row_grid()
    n = grid.n_cells
    column = Column(
        ground=np.full(n, 10.0),
        top=np.full(n, 10.0),
        botm=np.stack([np.full(n, 5.0), np.full(n, 0.0)]),
        idomain=np.ones((2, n), dtype=np.int32),
    )
    base = dict(
        grid=grid,
        column=column,
        ground=np.full(n, 10.0),
        K=np.full((2, n), 1e-5),
        K33=np.full((2, n), 1e-5),
        Sy=np.full((2, n), 0.1),
        Ss=np.full((2, n), 1e-5),
        time=one_period_time(),
    )
    base.update(kwargs)
    return Model(**base)


def one_lake(outlets: tuple = ()) -> Lake:
    return Lake(
        id="l0",
        cells=np.array([1], dtype=np.int64),
        conn_layer=np.array([1], dtype=np.int64),
        conn_cell=np.array([1], dtype=np.int64),
        conn_kind=np.array(["VERTICAL"]),
        conn_bedleak=np.array([1e-6]),
        conn_belev=np.array([0.0]),
        conn_telev=np.array([0.0]),
        conn_len=np.array([0.0]),
        conn_width=np.array([0.0]),
        table_stage=np.array([0.0, 2.0]),
        table_volume=np.array([0.0, 20.0]),
        table_sarea=np.array([10.0, 10.0]),
        start_stage=1.0,
        surfdep=None,
        outlets=outlets,
        forcings={},
        steady_hold=False,
    )


def one_network() -> ReachNetwork:
    return ReachNetwork(
        name="net0",
        cell=np.array([0], dtype=np.int64),
        layer=np.array([0], dtype=np.int64),
        rlen=np.array([10.0]),
        rwid=np.array([2.0]),
        rgrd=np.array([0.01]),
        rtp=np.array([9.0]),
        rbth=np.array([1.0]),
        rhk=np.array([1e-5]),
        man=np.array([0.035]),
        ustrf=np.array([1.0]),
        strahler=np.array([1], dtype=np.int64),
        area_km2=np.array([1.0]),
        headwater=np.array([True]),
        terminal=np.array([True]),
        terminal_lake=np.array([-1], dtype=np.int64),
        up_ptr=np.array([0, 0], dtype=np.int64),
        up_val=np.array([], dtype=np.int64),
        down_ptr=np.array([0, 0], dtype=np.int64),
        down_val=np.array([], dtype=np.int64),
    )


def gwf_of(scratch: Path, nper: int = 1):
    """A bare flopy GWF model in its own simulation, as mf6.build makes it."""
    import flopy

    sim = flopy.mf6.MFSimulation(sim_name="t", sim_ws=str(scratch), verbosity_level=0)
    perlen = np.full(nper, 86400.0)
    flopy.mf6.ModflowTdis(
        sim,
        nper=nper,
        perioddata=[(float(perlen[i]), 1, 1.0) for i in range(nper)],
        time_units="seconds",
    )
    return flopy.mf6.ModflowGwf(sim, modelname="t")


# (surface, stage, band cells, band areas, recharge, runoff) -- the expected values are
# recharge * v2 exposed_band_area(surface[cells], areas, stage), computed with the v2
# support/lake_band_runoff.py on the frozen tree.
BAND_RUNOFF = [
    (
        np.array([10.0, 12.0, 14.0]),
        12.0,
        np.array([0, 1, 2]),
        np.array([100.0, 200.0, 300.0]),
        1.0e-8,
        5.0e-6,
    ),
    (
        np.array([10.0, 12.0, 14.0]),
        9.0,
        np.array([0, 1, 2]),
        np.array([100.0, 200.0, 300.0]),
        1.0e-8,
        6.0e-6,
    ),
    (
        np.array([5.0, 10.0, 6.0, 12.0, 7.0, 14.0]),
        12.0,
        np.array([1, 3, 5]),
        np.array([10.0, 100.0, 20.0, 200.0, 30.0, 300.0]),
        3.0e-9,
        1.5e-6,
    ),
]


@pytest.mark.parametrize(
    ("surface", "stage", "cells", "areas", "recharge", "expected"), BAND_RUNOFF
)
def test_band_runoff(surface, stage, cells, areas, recharge, expected):
    assert band_runoff(surface, stage, cells, areas, recharge) == expected


def test_add_packages_refuses_several_networks(scratch: Path):
    model = small_model(rivers=(one_network(), one_network()))
    with pytest.raises(SolverError, match="several networks; one SFR network per model") as err:
        add_packages(gwf_of(scratch), model, "m", Options())
    assert err.value.code == "E405"


def test_add_packages_refuses_specified_outlet_with_forcing(scratch: Path):
    outlet = Outlet(
        index=0,
        lake=0,
        kind="SPECIFIED",
        invert=0.0,
        width=0.0,
        rough=0.0,
        slope=0.0,
        receiver=-1,
        rate=None,
        forcing=ConstantForcing(value=1.0, units="m3/s"),
    )
    model = small_model(lakes=(one_lake((outlet,)),))
    with pytest.raises(SolverError, match="SPECIFIED with a transient forcing") as err:
        add_packages(gwf_of(scratch), model, "m", Options())
    assert err.value.code == "E405"


def test_add_packages_writes_a_ts6_file_in_ts6_mode(scratch: Path):
    """A non-constant lake forcing goes to a TS6 file when lak_forcing_mode = 'ts6'."""
    import flopy

    t0 = np.datetime64("2003-01-01T00:00:00", "s")
    time = TimeAxis(
        start=t0,
        ends=t0 + np.arange(1, 3, dtype="timedelta64[D]"),
        steady=np.array([False, False]),
        nstp=np.ones(2, dtype=np.int64),
        tsmult=np.ones(2),
    )
    lake = one_lake()
    lake = type(lake)(**{**lake.__dict__, "forcings": {"runoff": np.array([1.0e-3, 2.0e-3])}})
    model = small_model(time=time, lakes=(lake,))
    options = Options(process_specific=ProcessSpecific(lak_forcing_mode="ts6"))
    gwf = gwf_of(scratch, nper=2)
    add_packages(gwf, model, "m", options)
    lak = gwf.get_package("LAK")
    names = [str(v[0]) for v in np.atleast_1d(lak.ts.time_series_namerecord.get_data())]
    assert "lak0_runoff" in names
    rows = lak.perioddata.get_data()[0]
    assert any(row[1] == "runoff" and isinstance(row[2], str) for row in rows)


def test_add_packages_keeps_inline_forcings_in_inline_mode(scratch: Path):
    """lak_forcing_mode = 'inline' expands the periods, no TS6 file even above ts6_min_periods."""
    t0 = np.datetime64("2003-01-01T00:00:00", "s")
    nper = 130
    time = TimeAxis(
        start=t0,
        ends=t0 + np.arange(1, nper + 1, dtype="timedelta64[D]"),
        steady=np.zeros(nper, dtype=bool),
        nstp=np.ones(nper, dtype=np.int64),
        tsmult=np.ones(nper),
    )
    lake = one_lake()
    lake = type(lake)(
        **{**lake.__dict__, "forcings": {"runoff": np.linspace(1.0e-3, 2.0e-3, nper)}}
    )
    model = small_model(time=time, lakes=(lake,))
    options = Options(process_specific=ProcessSpecific(lak_forcing_mode="inline"))
    gwf = gwf_of(scratch, nper=nper)
    add_packages(gwf, model, "m", options)
    lak = gwf.get_package("LAK")
    periods = lak.perioddata.get_data()
    rows = [row for kper in periods.values() for row in kper]
    assert any(row[1] == "runoff" and isinstance(row[2], float) for row in rows)
    assert len(periods) > 1  # one row per period the value changes on


def test_a_transient_forcing_on_every_reach_keeps_every_period():
    """A rainfall that changes each period on all reaches writes a row per period and reach."""
    from types import SimpleNamespace

    t0 = np.datetime64("2003-01-01T00:00:00", "s")
    nper = 4
    time = TimeAxis(
        start=t0,
        ends=t0 + np.arange(1, nper + 1, dtype="timedelta64[D]"),
        steady=np.zeros(nper, dtype=bool),
        nstp=np.ones(nper, dtype=np.int64),
        tsmult=np.ones(nper),
    )
    rain = np.arange(12, dtype=float).reshape(nper, 3) * 1.0e-9
    net = SimpleNamespace(n=3, inflow=None, runoff=None, rainfall=rain, evaporation=None)
    rows, series = sfr_period_rows(net, time, mode="inline", ts6_min_periods=1000)
    assert series == []
    assert sorted(rows) == [0, 1, 2, 3]
    got = {(kper, r[0]): r[2] for kper, period in rows.items() for r in period}
    assert got == {(k, j): rain[k, j] for k in range(nper) for j in range(3)}


def test_a_constant_forcing_is_one_row_per_reach_in_period_0():
    from types import SimpleNamespace

    t0 = np.datetime64("2003-01-01T00:00:00", "s")
    time = TimeAxis(
        start=t0,
        ends=t0 + np.arange(1, 4, dtype="timedelta64[D]"),
        steady=np.zeros(3, dtype=bool),
        nstp=np.ones(3, dtype=np.int64),
        tsmult=np.ones(3),
    )
    rain = np.tile([1.0e-9, 2.0e-9], (3, 1))
    net = SimpleNamespace(n=2, inflow=None, runoff=None, rainfall=rain, evaporation=None)
    rows, _ = sfr_period_rows(net, time, mode="inline", ts6_min_periods=1000)
    assert rows == {0: [[0, "rainfall", 1.0e-9], [1, "rainfall", 2.0e-9]]}


def series(name="s", times=(0.0, 1.0), values=(1.0, 2.0)) -> Ts6Series:
    return Ts6Series(name=name, times=tuple(times), values=tuple(values))


# (series, message start) -- the TS6 refusals kept from v2 support/time_series.py.
TS6_REFUSALS = [
    ([], "build_ts6_table requires at least one series"),
    ([series("a"), series("a")], "TS6 series names must be unique"),
    ([series("a" * 17)], "exceeds the 16-char TS6 name convention"),
    ([series("")], "TS6 series name must be non-empty"),
    ([series(times=(1.0, 1.0))], "TS6 times must be strictly increasing"),
    ([series(times=())], "TS6 series must declare at least one time"),
    ([series("a"), series("b", times=(0.0, 2.0))], "must share the same time axis"),
    ([series("a", values=(1.0,))], "has 1 values for 2 times"),
]


@pytest.mark.parametrize(("series_list", "message"), TS6_REFUSALS)
def test_ts6_table_refusals(series_list, message):
    with pytest.raises(SolverError, match=re.escape(message)) as err:
        build_ts6_table(series_list)
    assert err.value.code == "E405"


def test_attach_time_series_refuses_a_package_without_ts():
    class NoTs:
        pass

    with pytest.raises(SolverError, match="has no '.ts' child package") as err:
        attach_time_series(NoTs(), [series()], filename="m.ts")
    assert err.value.code == "E405"


@pytest.mark.skipif(
    not (HARNESS.is_file() and (CASES / "projects/lake_island/a6_lake_and_wall").is_dir()),
    reason="oracle or lot harness missing",
)
@pytest.mark.parametrize(
    "case",
    [
        "projects/lake_island/a6_lake_and_wall",
        "projects/cheze_valley/cheze_valley",
        "projects/sfr_cheze_e2e/sfr_cheze_e2e_",
    ],
)
def test_packages_against_the_oracle(case: str, scratch: Path):
    sys.path.insert(0, str(NOTES / "work/L04/shared"))
    sys.path.insert(0, str(ORACLE))
    import compare
    import harvest
    from oracle_run import model_of_case, snapshot_of

    from hydromodpy.solvers import solve

    config, call, model, backend, options, module = model_of_case(case, scratch)
    sim = solve(model, "modflow6", options, call, build_only=True)  # build wires LAK/SFR/MVR
    arrays, scalars, _ = harvest.solver_inputs(sim.folder)
    snap, _ = snapshot_of(case)
    rows = compare.compare(snap, {"inputs": arrays}, groups=("inputs",))
    rows = [r for r in rows if re.search(r"lak|sfr|mvr|obs", r.key) and "/hmp/" not in r.key]
    got = {f"scalars/{k}": v for k, v in scalars.items()}
    rows += [
        r
        for r in compare.compare_scalars(compare.read_scalars(snap), got)
        if re.search(r"lak|sfr|mvr", r.key)
    ]
    bad = [r for r in rows if r.status != "ok"]
    assert not bad, f"{case}: {[(r.key, r.status) for r in bad]}"


def test_add_packages_returns_the_meta_sidecar_payloads(scratch: Path):
    """`add_packages` returns the {name}.lak/sfr.meta.json payloads `mf6.write_sidecars`
    writes beside the solver files (v2 builders/sidecar.py)."""
    outlet = Outlet(
        index=0,
        lake=0,
        kind="SPECIFIED",
        invert=1.0,
        width=2.0,
        rough=0.0,
        slope=0.0,
        receiver=-1,
        rate=1.0e-3,
        forcing=None,
    )
    model = small_model(lakes=(one_lake((outlet,)),), rivers=(one_network(),))
    out = add_packages(gwf_of(scratch), model, "m", Options())
    lak_meta = out["meta"]["m.lak.meta.json"]
    assert lak_meta["obs_file"] == "m.lak.obs.bin"
    assert lak_meta["budgetcsv"] == "m.lak.budget.csv"
    assert lak_meta["budget_bin"] == "m.lak.cbc"
    assert lak_meta["gwf_budget_bin"] == "m.cbc"
    entries = lak_meta["entries"]
    assert [e["quantity"] for e in entries[:10]] == [
        "stage",
        "volume",
        "surface_area",
        "inflow",
        "outlet_inflow",
        "rainfall",
        "evaporation",
        "runoff",
        "withdrawal",
        "lake_storage",
    ]
    assert entries[10] == {
        "obsname": "l0_lak_0",
        "lake_id": "l0",
        "quantity": "lak_connection",
        "iconn": 0,
        "under_dam": True,  # the one connection of one_lake is VERTICAL
    }
    assert entries[11] == {"obsname": "l0_outlet_0", "lake_id": "l0", "quantity": "outlet"}
    assert entries[12] == {
        "obsname": "l0_ext_outflow_0",
        "lake_id": "l0",
        "quantity": "ext_outflow",
    }
    sfr_meta = out["meta"]["m.sfr.meta.json"]
    assert sfr_meta["obs_file"] == "m.sfr.obs.bin"
    assert sfr_meta["network_id"] == "net0" and sfr_meta["reach_count"] == 1
    assert [e["quantity"] for e in sfr_meta["entries"]] == [
        "stage",
        "depth",
        "downstream_flow",
        "ext_inflow",
        "ext_outflow",
        "runoff",
        "gw_exchange",
    ]
    assert sfr_meta["reaches"] == [
        {
            "ifno": 0,
            "layer": 0,
            "cell2d": 0,
            "rlen": 10.0,
            "rwid": 2.0,
            "rgrd": 0.01,
            "rtp": 9.0,
            "rbth": 1.0,
            "rhk": 1e-5,
            "manning": 0.035,
            "strahler": 1,
            "ustrf": 1.0,
            "downstream": [],
        }
    ]


@pytest.mark.skipif(
    not (HARNESS.is_file() and (CASES / "projects/lake_island/a6_lake_and_wall").is_dir()),
    reason="oracle or lot harness missing",
)
@pytest.mark.parametrize(
    "case",
    [
        "projects/lake_island/a6_lake_and_wall",
        "projects/cheze_valley/cheze_valley",
        "projects/spinup_e2e/spinup_0",
    ],
)
def test_the_meta_sidecars_match_the_v2_run(case: str, scratch: Path):
    """The written {name}.lak/sfr.meta.json are the v2 sidecars key for key (the raw v2 run
    folder carries them); cutoff_walls holds the same faces as unordered pairs, because the
    Model keeps no wall line, so the wing-face orientation and the list order are not the
    v2 station order along the line."""
    import json

    sys.path.insert(0, str(NOTES / "work/L04/shared"))
    sys.path.insert(0, str(ORACLE))
    from oracle_run import model_of_case, snapshot_of

    from hydromodpy.solvers import solve

    config, call, model, backend, options, module = model_of_case(case, scratch)
    sim = solve(model, module, options, call, build_only=True)
    module.write(sim)
    name = sim.native["name"]
    _snap, manifest = snapshot_of(case)
    man = json.loads(Path(manifest).read_text())
    runs = man.get("runs") or {}
    if man.get("source_run"):
        run = Path(man["source_run"])
    elif isinstance(runs, list):
        run = Path(runs[0])
    else:
        entry = runs[name]
        run = Path(entry["source_run"] if isinstance(entry, dict) else entry)
    raw = next(d for d in (run / "solver").iterdir() if d.is_dir())
    for suffix in ("lak.meta.json", "sfr.meta.json"):
        theirs = raw / f"{name}.{suffix}"
        mine = sim.folder / f"{name}.{suffix}"
        if not theirs.is_file():
            assert not mine.is_file(), f"{case}: wrote {mine.name} with no v2 sidecar"
            continue
        got = json.loads(mine.read_text())
        ref = json.loads(theirs.read_text())
        assert sorted(got) == sorted(ref)
        for key in ref:
            if key == "cutoff_walls":
                g = {lk: sorted(tuple(sorted(p)) for p in v) for lk, v in got[key].items()}
                r = {lk: sorted(tuple(sorted(p)) for p in v) for lk, v in ref[key].items()}
                assert g == r, f"{case}: cutoff_walls faces differ"
            else:
                assert got[key] == ref[key], f"{case}: {key} differs"
