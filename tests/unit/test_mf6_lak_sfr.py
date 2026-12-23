"""The LAK, SFR and MVR packages of the MODFLOW 6 solver: the kernels in tables, the
refusals, and the three laws of the packages on small real runs.

The written records are read back from flopy and compared with the `Model`. The laws: the
budget of a lake that leaks and spills closes, each term being its rate over the lake; a
downstream SFR reach receives the outflow its upstream reach routes; the MVR package moves
exactly what it takes from the provider to the receiver, a FACTOR share of the available flow.
"""

from __future__ import annotations

import csv
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from hydromodpy.call import Call
from hydromodpy.errors import SolverError
from hydromodpy.model import Model
from hydromodpy.model.boundaries import FixedHead
from hydromodpy.model.column import Column
from hydromodpy.model.initial import SolvedState
from hydromodpy.model.lake_cells import apply_lake_mask
from hydromodpy.model.lakes import Lake, Outlet, lake_connections, release_key
from hydromodpy.model.streams import ReachNetwork, diversion_records, resolve_network
from hydromodpy.model.streams_options import ReachNetworkOptions
from hydromodpy.model.transfers import Transfer
from hydromodpy.solvers.modflow6.lakes_streams import (
    Ts6Series,
    add_packages,
    apply_lake_stages,
    attach_time_series,
    build_ts6_table,
    sfr_diversion_rows,
    sfr_period_rows,
)
from hydromodpy.solvers.modflow6.library import band_runoff
from hydromodpy.solvers.modflow6.packages import Options
from hydromodpy.time import TimeAxis

RAIN_M_S = 1.0e-7
EVAP_M_S = 5.0e-8
RUNOFF_M3_S = 4.0e-4
WITHDRAWAL_M3_S = 2.0e-4
INFLOW_M3_S = 1.0e-3
STEP_S = 86400.0


# --- small models on a 3x3 row-major grid, two layers -------------------------------


def row_grid():
    from hydromodpy.grid import Grid

    cell = 10.0
    vertices = np.array([(x, y) for y in np.arange(4) * cell for x in np.arange(4) * cell])
    cells = np.array(
        [
            [r * 4 + c, r * 4 + c + 1, r * 4 + c + 5, r * 4 + c + 4]
            for r in range(3)
            for c in range(3)
        ],
        dtype=np.int64,
    )
    return Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine="regular",
        shape=(3, 3),
        crs="EPSG:2154",
    )


def two_periods() -> TimeAxis:
    t0 = np.datetime64("2003-01-01T00:00:00", "s")
    return TimeAxis(
        start=t0,
        ends=t0 + np.arange(1, 3, dtype="timedelta64[D]"),
        steady=np.array([False, False]),
        nstp=np.ones(2, dtype=np.int64),
        tsmult=np.ones(2),
    )


def base_model(grid, column, **kwargs) -> Model:
    n = grid.n_cells
    nlay = column.botm.shape[0]
    chd = FixedHead(
        name="sides",
        where="west",
        layers=np.array([0, 0, 1, 1][: 2 * nlay]),
        cells=np.array([0, n - 1] * nlay),
        head=np.tile(np.array([8.0, 6.0, 2.0, 1.0][: 2 * nlay]), (2, 1)),
    )
    base = {
        "grid": grid,
        "column": column,
        "ground": np.asarray(column.top, dtype=float),
        "K": np.full((nlay, n), 1e-4),
        "K33": np.full((nlay, n), 1e-5),
        "Sy": np.full((nlay, n), 0.2),
        "Ss": np.full((nlay, n), 1e-5),
        "time": two_periods(),
        "recharge": np.full((2, n), 1e-9),
        "boundaries": (chd,),
        "initial": SolvedState(head=np.full((nlay, n), 5.0), solver="modflow6"),
    }
    base.update(kwargs)
    return Model(**base)


def plain_column(grid):
    n = grid.n_cells
    return Column(
        ground=np.full(n, 10.0),
        top=np.full(n, 10.0),
        botm=np.stack([np.full(n, 5.0), np.full(n, 0.0)]),
        idomain=np.ones((2, n), dtype=np.int32),
    )


def spilling_lake_model() -> Model:
    """A lake on the centre cell that stands above the aquifer and above its MANNING outlet."""
    outlet = Outlet(
        index=0,
        lake=0,
        kind="MANNING",
        invert=8.0,
        width=2.0,
        rough=0.05,
        slope=0.01,
        receiver=-1,
    )
    forcings = {
        "rainfall": np.full(2, RAIN_M_S),
        "evaporation": np.full(2, EVAP_M_S),
        "runoff": np.full(2, RUNOFF_M3_S),
        "inflow": np.full(2, INFLOW_M3_S),
        "withdrawal": np.full(2, WITHDRAWAL_M3_S),
    }
    lake = replace(one_lake((outlet,)), start_stage=9.0, forcings=forcings)
    grid = row_grid()
    column = apply_lake_mask(plain_column(grid), {"l0": [4]}, occupied_layers=1)
    model = base_model(grid, column, lakes=(lake,))
    # aquifer heads between the lake bed (5 m) and the stage, so both layers stay wet
    (chd,) = model.boundaries
    wet = replace(chd, head=np.tile([7.0, 6.0, 7.0, 6.0], (2, 1)))
    start = SolvedState(head=np.full((2, grid.n_cells), 7.0), solver="modflow6")
    return replace(model, boundaries=(wet,), initial=start)


def sfr_model(factor: float | None) -> Model:
    """Two reaches chained 0 -> 1, 0.05 m3/s inflow on reach 0; a FACTOR mover 0 -> 1 when
    `factor` is not None."""
    grid = row_grid()
    net = ReachNetwork(
        name="net0",
        cell=np.array([3, 4], dtype=np.int64),
        layer=np.array([0, 0], dtype=np.int64),
        rlen=np.array([10.0, 10.0]),
        rwid=np.array([2.0, 2.0]),
        rgrd=np.array([0.01, 0.01]),
        rtp=np.array([9.5, 8.5]),
        rbth=np.array([1.0, 1.0]),
        rhk=np.array([1e-7, 1e-7]),
        man=np.array([0.03, 0.03]),
        ustrf=np.array([1.0, 1.0]),
        strahler=np.array([1, 1], dtype=np.int64),
        area_km2=np.array([1.0, 1.0]),
        headwater=np.array([True, False]),
        terminal=np.array([False, True]),
        terminal_lake=np.array([-1, -1], dtype=np.int64),
        up_ptr=np.array([0, 0, 1], dtype=np.int64),
        up_val=np.array([0], dtype=np.int64),
        down_ptr=np.array([0, 1, 1], dtype=np.int64),
        down_val=np.array([1], dtype=np.int64),
        inflow=np.array([[5e-2, 0.0], [5e-2, 0.0]]),
    )
    transfers = () if factor is None else (Transfer("reach", 0, "reach", 1, "FACTOR", factor),)
    return base_model(grid, plain_column(grid), rivers=(net,), transfers=transfers)


def solve_model(model: Model, scratch: Path, forcing_mode: str = "auto", **options):
    """Solve with the target modflow6 solver on a lenient IMS, return the Sim."""
    from hydromodpy.call import Call
    from hydromodpy.solvers import solve

    asked = {
        "complexity": "simple",
        "outer_dvclose": 1e-8,
        "inner_dvclose": 1e-9,
        "linear_acceleration": "bicgstab",
        "outer_maximum": 100,
        "inner_maximum": 100,
        "newton": False,
        "lak_forcing_mode": forcing_mode,
    }
    options = Options(**(asked | options))
    return solve(model, "modflow6", options, Call.local(scratch / "m"))


def gwf_of(scratch: Path, nper: int = 1):
    """A bare flopy GWF model in its own simulation, as mf6.build makes it."""
    import flopy

    sim = flopy.mf6.MFSimulation(sim_name="t", sim_ws=str(scratch), verbosity_level=0)
    flopy.mf6.ModflowTdis(
        sim, nper=nper, perioddata=[(STEP_S, 1, 1.0)] * nper, time_units="seconds"
    )
    return flopy.mf6.ModflowGwf(sim, modelname="t")


def small_model(**kwargs) -> Model:
    """A Model on the 3x3 grid with whatever `kwargs` replaces."""
    grid = row_grid()
    return base_model(grid, plain_column(grid), **kwargs)


def one_lake(outlets: tuple = ()) -> Lake:
    grid = row_grid()
    column = apply_lake_mask(plain_column(grid), {"l0": [4]}, occupied_layers=1)
    conn = lake_connections(
        grid, column, lake_index=0, lake_id="l0", cells=[4], bedleak=1e-5, occupied_layers=1
    )
    return Lake(
        id="l0",
        cells=np.array([4], dtype=np.int64),
        conn_layer=conn[0],
        conn_cell=conn[1],
        conn_kind=conn[2],
        conn_bedleak=conn[3],
        conn_belev=conn[4],
        conn_telev=conn[5],
        conn_len=conn[6],
        conn_width=conn[7],
        table_stage=np.array([5.0, 7.0, 10.0]),
        table_volume=np.array([0.0, 200.0, 500.0]),
        table_sarea=np.array([100.0, 100.0, 100.0]),
        start_stage=6.0,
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


# --- the emerged-band runoff kernel -------------------------------------------------


# (surface, stage, cells, areas, recharge, runoff) -- the law: the emerged band, the cells
# whose surface stands at or above the stage, sheds recharge * its area.
BAND_RUNOFF = [
    (
        np.array([10.0, 12.0, 14.0]),
        12.0,
        np.array([0, 1, 2]),
        np.array([100.0, 200.0, 300.0]),
        1.0e-8,
        1.0e-8 * 500.0,
    ),
    (
        np.array([10.0, 12.0, 14.0]),
        9.0,
        np.array([0, 1, 2]),
        np.array([100.0, 200.0, 300.0]),
        1.0e-8,
        1.0e-8 * 600.0,
    ),
    (
        np.array([5.0, 10.0, 6.0, 12.0, 7.0, 14.0]),
        12.0,
        np.array([1, 3, 5]),
        np.array([10.0, 100.0, 20.0, 200.0, 30.0, 300.0]),
        3.0e-9,
        3.0e-9 * 500.0,
    ),
]


@pytest.mark.parametrize(
    ("surface", "stage", "cells", "areas", "recharge", "expected"), BAND_RUNOFF
)
def test_band_runoff_sheds_the_emerged_area(surface, stage, cells, areas, recharge, expected):
    assert band_runoff(surface[cells], areas[cells], stage, recharge) == expected


def test_band_runoff_never_grows_with_the_stage():
    """The higher the lake stage, the smaller the emerged band, so the less runoff."""
    from hypothesis import given, settings
    from hypothesis import strategies as st

    surfaces = st.lists(st.floats(0.0, 20.0, width=64), min_size=6, max_size=6)
    areas = st.lists(st.floats(1.0, 100.0, width=64), min_size=6, max_size=6)

    @settings(deadline=None)
    @given(surface=surfaces, area=areas)
    def law(surface, area):
        surface = np.asarray(surface)
        area = np.asarray(area)
        stages = np.linspace(0.0, 20.0, 41)
        runoff = [band_runoff(surface, area, s, 1e-8) for s in stages]
        assert all(a >= b for a, b in zip(runoff, runoff[1:]))

    law()


# --- TS6 series -----------------------------------------------------------------------


def series(name="s", times=(0.0, 1.0), values=(1.0, 2.0), interpolation="stepwise") -> Ts6Series:
    return Ts6Series(
        name=name, times=tuple(times), values=tuple(values), interpolation=interpolation
    )


def test_build_ts6_table_packs_series_sharing_one_axis():
    rows, names, methods = build_ts6_table(
        [series("a", (0.0, 10.0), (1.0, 2.0)), series("b", (0.0, 10.0), (3.0, 4.0), "linear")]
    )
    assert rows == [[0.0, 1.0, 3.0], [10.0, 2.0, 4.0]]
    assert names == ["a", "b"]
    assert methods == ["stepwise", "linear"]


# (series, ) -- one row per refusal, all E405.
TS6_REFUSALS = [
    [],
    [series("a"), series("a")],
    [series("a" * 17)],
    [series("")],
    [series(times=(1.0, 1.0))],
    [series(times=())],
    [series("a"), series("b", times=(0.0, 2.0))],
    [series("a", values=(1.0,))],
]


@pytest.mark.parametrize("series_list", TS6_REFUSALS)
def test_ts6_table_refusals(series_list):
    with pytest.raises(SolverError) as err:
        build_ts6_table(series_list)
    assert err.value.code == "E405"


def test_attach_time_series_refuses_a_package_without_ts():
    class NoTs:
        pass

    with pytest.raises(SolverError) as err:
        attach_time_series(NoTs(), [series()], filename="m.ts")
    assert err.value.code == "E405"


# --- the SFR period rows ----------------------------------------------------------------


def test_a_constant_forcing_is_one_row_per_reach_in_period_0():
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
    rows, series = sfr_period_rows(net, time, mode="inline", ts6_min_periods=1000)
    assert series == []
    assert rows == {0: [[0, "rainfall", 1.0e-9], [1, "rainfall", 2.0e-9]]}


def test_a_transient_forcing_writes_one_row_per_period_and_reach():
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
    got = {(kper, r[0]): r[2] for kper, period in rows.items() for r in period}
    assert got == {(k, j): rain[k, j] for k in range(nper) for j in range(3)}


# --- the refusals of add_packages ---------------------------------------------------------


def test_add_packages_refuses_several_networks(scratch: Path):
    model = small_model(rivers=(one_network(), one_network()))
    with pytest.raises(SolverError) as err:
        add_packages(gwf_of(scratch), model, "m", Options())
    assert err.value.code == "E405"


def releasing_lake(rates) -> Lake:
    """The lake of `one_lake` with one specified release, (nper,) in m3/s, negative out."""
    outlet = Outlet(
        index=0,
        lake=0,
        kind="SPECIFIED",
        invert=0.0,
        width=0.0,
        rough=0.0,
        slope=0.0,
        receiver=-1,
    )
    return replace(one_lake((outlet,)), forcings={release_key(0): np.asarray(rates, dtype=float)})


# (rates, the rows written as (period, rate))
RELEASES = [
    pytest.param([-1.0e-4, -1.0e-4], [(0, -1.0e-4)], id="constant"),
    pytest.param([-1.0e-4, -2.0e-4], [(0, -1.0e-4), (1, -2.0e-4)], id="transient"),
]


@pytest.mark.parametrize(("rates", "written"), RELEASES)
def test_a_release_is_the_rate_of_its_outlet(scratch: Path, rates, written):
    gwf = gwf_of(scratch, nper=2)
    add_packages(gwf, small_model(lakes=(releasing_lake(rates),)), "m", Options())
    periods = gwf.get_package("LAK").perioddata.get_data()
    got = [
        (kper, float(row[2]))
        for kper, rows in sorted(periods.items())
        for row in rows
        if str(row[1]).lower() == "rate"
    ]
    assert got == written


@pytest.mark.mf6
@pytest.mark.binary
@pytest.mark.allow_subprocess
@pytest.mark.parametrize("runner", ["api", "subprocess"])
@pytest.mark.parametrize("forcing_mode", ["inline", "ts6"])
def test_a_lake_releases_what_each_period_says(scratch: Path, forcing_mode: str, runner: str):
    lake = replace(releasing_lake([-1.0e-4, -2.0e-4]), start_stage=9.0)
    grid = row_grid()
    column = apply_lake_mask(plain_column(grid), {"l0": [4]}, occupied_layers=1)
    time = replace(two_periods(), nstp=np.full(2, 3, dtype=np.int64))
    model = base_model(grid, column, lakes=(lake,), time=time)
    sim = solve_model(model, scratch, forcing_mode, runner=runner)
    with (sim.folder / "model.lak.budget.csv").open(newline="") as fh:
        rows = [{k: float(v) for k, v in row.items()} for row in csv.DictReader(fh)]
    released = [row["EXT-OUTFLOW_OUT"] for row in rows]
    assert released == pytest.approx([1.0e-4] * 3 + [2.0e-4] * 3)


# --- the records, read back from flopy by column name ---------------------------------------


def test_the_lak_records_are_the_lake_of_the_model(scratch: Path):
    outlet = Outlet(
        index=0,
        lake=0,
        kind="MANNING",
        invert=8.0,
        width=2.5,
        rough=0.05,
        slope=0.01,
        receiver=-1,
    )
    lake = one_lake((outlet,))
    n = lake.conn_layer.size
    # every connection column takes its own values, so a swap or a factor shows
    lake = replace(
        lake,
        conn_bedleak=1.0e-5 * np.arange(1, n + 1),
        conn_belev=np.full(n, 5.5),
        conn_telev=np.full(n, 9.5),
        conn_len=np.arange(1.0, n + 1),
        conn_width=np.arange(11.0, n + 11),
    )
    gwf = gwf_of(scratch)
    add_packages(gwf, small_model(lakes=(lake,)), "m", Options())
    lak = gwf.get_package("LAK")

    packagedata = lak.packagedata.get_data()
    assert packagedata["strt"].tolist() == [lake.start_stage]
    assert packagedata["nlakeconn"].tolist() == [n]
    rows = lak.connectiondata.get_data()
    for column, expected in (
        ("bedleak", lake.conn_bedleak),
        ("belev", lake.conn_belev),
        ("telev", lake.conn_telev),
        ("connlen", lake.conn_len),
        ("connwidth", lake.conn_width),
    ):
        assert rows[column].tolist() == expected.tolist(), column
    assert rows["claktype"].tolist() == lake.conn_kind.tolist()
    cellids = list(zip(lake.conn_layer.tolist(), lake.conn_cell.tolist(), strict=True))
    assert [tuple(c) for c in rows["cellid"].tolist()] == cellids
    written = lak.outlets.get_data()[0]
    assert written["couttype"] == "MANNING"
    assert [written[c] for c in ("invert", "width", "rough", "slope")] == [8.0, 2.5, 0.05, 0.01]


def test_the_sfr_records_are_the_network_of_the_model(scratch: Path):
    net = sfr_model(None).rivers[0]
    net = replace(net, rbth=np.array([1.2, 1.4]), ustrf=np.array([1.0, 0.8]))
    gwf = gwf_of(scratch, nper=2)
    add_packages(gwf, replace(sfr_model(None), rivers=(net,)), "m", Options())
    sfr = gwf.get_package("SFR")
    rows = sfr.packagedata.get_data()
    for column in ("rlen", "rwid", "rgrd", "rtp", "rbth", "rhk", "man", "ustrf"):
        assert rows[column].tolist() == getattr(net, column).tolist(), column
    assert [tuple(c) for c in rows["cellid"].tolist()] == [(0, 3), (0, 4)]
    # an upstream reach is positive, a downstream one negative (-1 is reach 1, 0-based)
    connections = sfr.connectiondata.get_data()
    assert [int(v) for v in list(connections[0])[1:] if v is not None] == [-1]
    assert [int(v) for v in list(connections[1])[1:] if v is not None] == [0]


def test_a_held_lake_is_constant_in_the_steady_period_then_active(scratch: Path):
    time = replace(two_periods(), steady=np.array([True, False]))
    lake = replace(one_lake(), steady_hold=True)
    gwf = gwf_of(scratch, nper=2)
    add_packages(gwf, small_model(time=time, lakes=(lake,)), "m", Options())
    periods = gwf.get_package("LAK").perioddata.get_data()
    status = {
        kper: [str(row[2]).upper() for row in rows if str(row[1]).lower() == "status"]
        for kper, rows in periods.items()
    }
    assert status == {0: ["CONSTANT"], 1: ["ACTIVE"]}


def test_apply_lake_stages_sets_only_the_named_lake(scratch: Path):
    gwf = gwf_of(scratch)
    add_packages(gwf, small_model(lakes=(one_lake(),)), "m", Options())
    lak = gwf.get_package("LAK")
    apply_lake_stages(lak, {"another": 1.0})
    assert lak.packagedata.get_data()["strt"].tolist() == [6.0]
    apply_lake_stages(lak, {"l0": 7.5})
    assert lak.packagedata.get_data()["strt"].tolist() == [7.5]


# --- inline versus TS6 forcings ------------------------------------------------------------


def test_a_transient_lake_forcing_goes_to_a_ts6_file_in_ts6_mode(scratch: Path):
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
    options = Options(lak_forcing_mode="ts6")
    gwf = gwf_of(scratch, nper=2)
    add_packages(gwf, model, "m", options)
    lak = gwf.get_package("LAK")
    names = [str(v[0]) for v in np.atleast_1d(lak.ts.time_series_namerecord.get_data())]
    assert "lak0_runoff" in names
    rows = lak.perioddata.get_data()[0]
    assert any(row[1] == "runoff" and isinstance(row[2], str) for row in rows)


def test_inline_mode_expands_the_periods_without_a_ts6_file(scratch: Path):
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
    options = Options(lak_forcing_mode="inline")
    gwf = gwf_of(scratch, nper=nper)
    add_packages(gwf, model, "m", options)
    lak = gwf.get_package("LAK")
    periods = lak.perioddata.get_data()
    rows = [row for kper in periods.values() for row in kper]
    assert any(row[1] == "runoff" and isinstance(row[2], float) for row in rows)
    assert len(periods) > 1


# --- the observation entries the reader names the series with -------------------------------


def test_the_observation_entries_carry_what_the_reader_reads(scratch: Path):
    outlet = Outlet(
        index=0,
        lake=0,
        kind="SPECIFIED",
        invert=1.0,
        width=2.0,
        rough=0.0,
        slope=0.0,
        receiver=-1,
    )
    lake = replace(one_lake((outlet,)), forcings={release_key(0): np.full(2, 1.0e-3)})
    model = small_model(lakes=(lake,), rivers=(one_network(),))
    out = add_packages(gwf_of(scratch), model, "m", Options())
    lak_meta = out["meta"]["m.lak.meta.json"]
    assert lak_meta["obs_file"] == "m.lak.obs.bin"
    assert [e["quantity"] for e in lak_meta["entries"][:10]] == [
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
    assert set(lak_meta["connections"]) == {str(lake.id)}
    assert lak_meta["connections"][str(lake.id)][0] is True  # VERTICAL connection
    assert any(e["quantity"] == "outlet" for e in lak_meta["entries"])
    sfr_meta = out["meta"]["m.sfr.meta.json"]
    assert sfr_meta["obs_file"] == "m.sfr.obs.bin"
    assert sfr_meta["network_id"] == "net0"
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


# --- the laws on real MODFLOW 6 runs --------------------------------------------------------


@pytest.mark.mf6
@pytest.mark.binary
@pytest.mark.allow_subprocess
def test_the_budget_of_a_leaking_and_spilling_lake_closes(scratch: Path):
    """Rain, runoff, inflow and storage release equal evaporation, withdrawal, leakage and
    outflow, per step. Each forcing term is its rate, storage is the laktab volume change, and
    the leakage through the bed follows the bed in series with half the aquifer cell."""
    from hydromodpy.solvers.modflow6 import results as mf6_read

    model = spilling_lake_model()
    lake = model.lakes[0]
    sim = solve_model(model, scratch)
    with (sim.folder / "model.lak.budget.csv").open(newline="") as fh:
        rows = [{k: float(v) for k, v in row.items()} for row in csv.DictReader(fh)]
    header, obs = mf6_read.read_obs(sim.folder / "model.lak.obs.bin")
    volume = [float(row[header.index("L0_VOLUME")]) for row in obs]
    volume.insert(0, float(np.interp(lake.start_stage, lake.table_stage, lake.table_volume)))
    area = float(lake.table_sarea[0])
    stage = [float(row[header.index("L0_STAGE")]) for row in obs]
    through_bed = -mf6_read.lake_series(sim)["lake:l0", "lake_bed_vertical_exchange"]
    cell_area, half_cell, k33 = 100.0, 2.5, model.K33[1, 4]
    bed_in_series = 1.0 / (1.0 / (1.0e-5 * cell_area) + half_cell / (k33 * cell_area))
    assert len(rows) == 2
    for k, budget in enumerate(rows):
        assert budget["GWF_OUT"] > 0.0 and budget["EXT-OUTFLOW_OUT"] > 0.0
        assert budget["RAINFALL_IN"] == pytest.approx(RAIN_M_S * area, rel=1e-9)
        assert budget["EVAPORATION_OUT"] == pytest.approx(EVAP_M_S * area, rel=1e-9)
        assert budget["RUNOFF_IN"] == pytest.approx(RUNOFF_M3_S, rel=1e-9)
        assert budget["EXT-INFLOW_IN"] == pytest.approx(INFLOW_M3_S, rel=1e-9)
        assert budget["WITHDRAWAL_OUT"] == pytest.approx(WITHDRAWAL_M3_S, rel=1e-9)
        gained = sum(budget[key] for key in ("RAINFALL_IN", "RUNOFF_IN", "EXT-INFLOW_IN", "GWF_IN"))
        lost = sum(
            budget[key]
            for key in ("EVAPORATION_OUT", "WITHDRAWAL_OUT", "GWF_OUT", "EXT-OUTFLOW_OUT")
        )
        head_below = sim.native["heads"][k, 1, 4]
        assert through_bed[k] == pytest.approx(bed_in_series * (stage[k] - head_below), rel=1e-4)
        dv_dt = (volume[k + 1] - volume[k]) / STEP_S
        assert gained - lost == pytest.approx(dv_dt, abs=1e-6 * lost)


@pytest.mark.mf6
@pytest.mark.binary
@pytest.mark.allow_subprocess
@pytest.mark.parametrize("runner", ["api", "subprocess"])
def test_the_lake_solved_in_the_matrix_has_the_stage_of_the_default(scratch: Path, runner: str):
    from hydromodpy.solvers.modflow6 import results as mf6_read

    by_turns, in_matrix = (
        mf6_read.lake_series(
            solve_model(
                spilling_lake_model(), scratch / name, runner=runner, lak_implicit=name == "i"
            )
        )
        for name in ("t", "i")
    )
    for name, atol in (("stage", 1e-6), ("aquifer_to_lake", 1e-9), ("outlet_outflow", 1e-9)):
        there, here = by_turns["lake:l0", name], in_matrix["lake:l0", name]
        np.testing.assert_allclose(here, there, atol=atol, rtol=1e-6)
    listing = next((scratch / "i").rglob("model.lak")).read_text().lower()
    assert "implicit" in listing


@pytest.mark.mf6
@pytest.mark.binary
@pytest.mark.allow_subprocess
def test_a_step_reads_the_heads_of_the_cells_with_the_lakes_in_the_matrix(scratch: Path):
    """The matrix then holds one row per lake after the cells, which is no head of the aquifer."""
    from hydromodpy.solvers.modflow6 import flow as mf6

    heads = []
    for implicit in (False, True):
        options = Options(
            complexity="simple",
            outer_dvclose=1e-8,
            inner_dvclose=1e-9,
            linear_acceleration="bicgstab",
            outer_maximum=100,
            inner_maximum=100,
            newton=False,
            lak_implicit=implicit,
        )
        sim = mf6.build(spilling_lake_model(), options, Call.local(scratch / str(implicit)))
        seen = []
        mf6.run(sim, on_step=lambda view: seen.append(np.array(view.head)), forcing=lambda s: {})  # noqa: B023
        heads.append(np.stack(seen))
    assert heads[0].shape[0] == 2
    np.testing.assert_allclose(heads[1], heads[0], atol=1e-6)


@pytest.mark.mf6
@pytest.mark.binary
@pytest.mark.allow_subprocess
@pytest.mark.parametrize("runner", ["api", "subprocess"])
def test_each_of_two_lakes_receives_the_flow_of_its_own_connections(scratch: Path, runner: str):
    """The names are not in the order of the lakes, and each volume closes with its own flow."""
    from hydromodpy.solvers.modflow6 import results as mf6_read

    grid, cells = row_grid(), {"zz": [4], "aa": [2]}
    column = apply_lake_mask(plain_column(grid), cells, occupied_layers=1)
    lakes = []
    for index, (name, start) in enumerate((("zz", 6.0), ("aa", 7.0))):
        layer, cell, kind, bedleak, belev, telev, length, width = lake_connections(
            grid,
            column,
            lake_index=index,
            lake_id=name,
            cells=cells[name],
            bedleak=1e-5,
            occupied_layers=1,
        )
        lakes.append(
            replace(
                one_lake(),
                id=name,
                cells=np.array(cells[name]),
                conn_layer=layer,
                conn_cell=cell,
                conn_kind=kind,
                conn_bedleak=bedleak,
                conn_belev=belev,
                conn_telev=telev,
                conn_len=length,
                conn_width=width,
                start_stage=start,
            )
        )
    wet = replace(small_model().boundaries[0], head=np.full((2, 4), 9.0))
    start = SolvedState(head=np.full((2, 9), 9.0), solver="modflow6")
    model = base_model(grid, column, lakes=tuple(lakes), boundaries=(wet,), initial=start)
    sim = solve_model(model, scratch, newton=True, runner=runner, outer_maximum=500)
    series = mf6_read.lake_series(sim)
    for lake in lakes:
        first = np.interp(lake.start_stage, lake.table_stage, lake.table_volume)
        volume = np.concatenate([[first], series[f"lake:{lake.id}", "lake_volume"]])
        given = series[f"lake:{lake.id}", "aquifer_to_lake"]
        np.testing.assert_allclose(given, np.diff(volume) / STEP_S, atol=1e-5 * given.max())
    one, two = (series[f"lake:{name}", "aquifer_to_lake"] for name in cells)
    assert np.abs(one - two).min() > 1e-3 * one.max()


def test_lakes_in_the_matrix_refuse_the_conjugate_gradient(scratch: Path):
    with pytest.raises(SolverError, match='set linear_acceleration = "bicgstab"') as refusal:
        solve_model(spilling_lake_model(), scratch, lak_implicit=True, linear_acceleration="cg")
    assert refusal.value.code == "E405"


@pytest.mark.mf6
@pytest.mark.binary
@pytest.mark.allow_subprocess
@pytest.mark.parametrize("runner", ["api", "subprocess"])
def test_the_aquifer_feeds_a_low_lake_through_banks_above_its_stage(scratch: Path, runner: str):
    """Water enters by the banks while the stage is below them: what the series say the aquifer
    gives closes the volume of the lake. The `lak` observations of MODFLOW 6 give too much."""
    from hydromodpy.solvers.modflow6 import results as mf6_read

    lake = one_lake()
    banks = lake.conn_kind == "HORIZONTAL"
    lake = replace(
        lake,
        start_stage=5.5,
        conn_belev=np.where(banks, 7.0, lake.conn_belev),
        forcings={"withdrawal": np.full(2, 5.0e-4)},
    )
    wet = replace(small_model().boundaries[0], head=np.full((2, 4), 9.0))
    start = SolvedState(head=np.full((2, 9), 9.0), solver="modflow6")
    model = small_model(lakes=(lake,), boundaries=(wet,), initial=start)
    sim = solve_model(model, scratch, newton=True, runner=runner)
    series = mf6_read.lake_series(sim)
    assert (series["lake:l0", "stage"] < 7.0).all()
    volume = np.concatenate([[50.0], series["lake:l0", "lake_volume"]])
    given = series["lake:l0", "aquifer_to_lake"]
    np.testing.assert_allclose(given - 5.0e-4, np.diff(volume) / STEP_S, atol=1e-6 * given.max())
    assert (series["lake:l0", "lake_bed_vertical_exchange"] < 0.5 * given).all()


@pytest.mark.mf6
@pytest.mark.binary
@pytest.mark.allow_subprocess
def test_a_downstream_reach_receives_the_outflow_of_its_upstream_reach(scratch: Path):
    """Without a mover, what reach 0 routes downstream arrives at reach 1 (minus the reach
    leakage to the aquifer, which the gw exchange carries)."""
    from hydromodpy.solvers.modflow6 import results as mf6_read

    sim = solve_model(sfr_model(None), scratch)
    header, obs = mf6_read.read_obs(sim.folder / "model.sfr.obs.bin")
    col = {name: i for i, name in enumerate(header)}
    for row in obs:
        routed = -float(row[col["R0_DOWNSTREAM_FLOW"]])
        arrived = -float(row[col["R1_EXT_OUTFLOW"]]) + float(row[col["R1_GW_EXCHANGE"]])
        assert routed == pytest.approx(arrived, rel=1e-3)


@pytest.mark.mf6
@pytest.mark.binary
@pytest.mark.allow_subprocess
@pytest.mark.parametrize("factor", [1.0, 0.5])
def test_the_mover_moves_exactly_what_it_takes(scratch: Path, factor: float):
    """The receiver gets exactly the provider's to-mvr, a FACTOR share of the flow the
    provider routes downstream."""
    from hydromodpy.solvers.modflow6 import results as mf6_read

    sim = solve_model(sfr_model(factor), scratch)
    header, obs = mf6_read.read_obs(sim.folder / "model.sfr.obs.bin")
    col = {name: i for i, name in enumerate(header)}
    for row in obs:
        taken = -float(row[col["R0_TO_MVR"]])
        delivered = float(row[col["R1_FROM_MVR"]])
        available = -float(row[col["R0_DOWNSTREAM_FLOW"]])
        assert delivered == pytest.approx(taken, rel=1e-9)  # what is taken is delivered
        assert taken == pytest.approx(factor * available, rel=1e-3)  # the FACTOR share


# --- diversions --------------------------------------------------------------------


def split_network(cprior: str, divflow: float) -> ReachNetwork:
    """Reach 1 feeds the main reach 2 and, by one diversion, the branch 3; no aquifer cell."""
    reach = {"length": 10.0, "width": 2.0, "slope": 0.01, "top": 9.0}
    options = ReachNetworkOptions.model_validate(
        {
            "connected_to_aquifer": False,
            "reaches": [
                {**reach, "downstream": [2, 3]},
                {**reach, "upstream": [1]},
                {**reach, "upstream": [1], "upstream_fraction": 0.0},
            ],
            "diversions": [{"reach": 1, "to_reach": 3, "rule": cprior.lower(), "value": divflow}],
        }
    )
    grid = row_grid()
    net = resolve_network(grid, plain_column(grid), options, name="net0", location="t")
    records = diversion_records(options, net, two_periods(), Path("."), location="t")
    inflow = np.tile([SPLIT_INFLOW_M3_S, 0.0, 0.0], (2, 1))
    return replace(net, inflow=inflow, **records)


SPLIT_INFLOW_M3_S = 5.0e-2

# (rule, divflow, the flow of the branch): a share of the 0.05 m3/s of reach 1, or at most divflow
DIVERSIONS = [
    pytest.param("FRACTION", 0.3, 0.3 * SPLIT_INFLOW_M3_S, id="share"),
    pytest.param("UPTO", 0.02, 0.02, id="upto below the flow"),
    pytest.param("UPTO", 1.0, SPLIT_INFLOW_M3_S, id="upto capped by the flow"),
]


@pytest.mark.mf6
@pytest.mark.binary
@pytest.mark.allow_subprocess
@pytest.mark.parametrize(("cprior", "divflow", "diverted"), DIVERSIONS)
def test_a_diversion_splits_the_flow_and_the_stream_budget_closes(
    scratch: Path, cprior: str, divflow: float, diverted: float
):
    from hydromodpy.solvers.modflow6 import results as mf6_read

    grid = row_grid()
    model = base_model(grid, plain_column(grid), rivers=(split_network(cprior, divflow),))
    sim = solve_model(model, scratch)
    header, obs = mf6_read.read_obs(sim.folder / "model.sfr.obs.bin")
    col = {name: i for i, name in enumerate(header)}
    for row in obs:
        entered = float(row[col["R0_EXT_INFLOW"]])
        branch = -float(row[col["R2_EXT_OUTFLOW"]])
        main = -float(row[col["R1_EXT_OUTFLOW"]])
        assert branch == pytest.approx(diverted, rel=1e-6)
        assert main + branch == pytest.approx(entered, rel=1e-6)


def test_a_diversion_flow_gets_a_period_row_only_when_it_changes():
    net = replace(
        one_network(),
        diversion_source=np.array([0, 0]),
        diversion_target=np.array([1, 2]),
        diversion_rule=np.array(["UPTO", "FRACTION"]),
        diversion_flow=np.array([[0.1, 0.5], [0.1, 0.5], [0.2, 0.5]]),
    )
    declared, count, rows = sfr_diversion_rows(net)
    assert declared == [[0, 0, 1, "UPTO"], [0, 1, 2, "FRACTION"]]
    assert count == {0: 2}
    assert rows == {
        0: [[0, "diversion", 0, 0.1], [0, "diversion", 1, 0.5]],
        2: [[0, "diversion", 0, 0.2]],
    }
