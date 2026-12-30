"""The lakes of the MODFLOW 6 solver (LAK).

The written records are read back from flopy and compared with the `Model`. Then the laws on small
real runs: the budget of a lake that leaks and spills closes, each term being its rate over the
lake, and a lake solved in the matrix has the stage of the default.
"""

from __future__ import annotations

import csv
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.call import Call
from hydromodpy.errors import SolverError
from hydromodpy.model.barriers import Barrier
from hydromodpy.model.initial import SolvedState
from hydromodpy.model.lake_cells import apply_lake_mask
from hydromodpy.model.lakes import Lake, Outlet, lake_connections, release_key
from hydromodpy.solvers.modflow6.lakes import apply_lake_stages, write_lakes
from hydromodpy.solvers.modflow6.libmf6_process import band_runoff
from hydromodpy.solvers.modflow6.options import Options
from hydromodpy.time import TimeAxis
from tests.small_lakes_and_streams import (
    EVAP_M_S,
    INFLOW_M3_S,
    RAIN_M_S,
    RUNOFF_M3_S,
    STEP_S,
    WITHDRAWAL_M3_S,
    base_model,
    gwf_of,
    one_lake,
    plain_column,
    row_grid,
    small_model,
    solve_model,
    spilling_lake_model,
    two_periods,
)

# --- the runoff of the emerged band ----------------------------------------------------------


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


# --- the written records ----------------------------------------------------------------------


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
    write_lakes(gwf, small_model(lakes=(releasing_lake(rates),)), "m", Options())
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
    write_lakes(gwf, small_model(lakes=(lake,)), "m", Options())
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


def test_a_held_lake_is_constant_in_the_steady_period_then_active(scratch: Path):
    time = replace(two_periods(), steady=np.array([True, False]))
    lake = replace(one_lake(), steady_hold=True)
    gwf = gwf_of(scratch, nper=2)
    write_lakes(gwf, small_model(time=time, lakes=(lake,)), "m", Options())
    periods = gwf.get_package("LAK").perioddata.get_data()
    status = {
        kper: [str(row[2]).upper() for row in rows if str(row[1]).lower() == "status"]
        for kper, rows in periods.items()
    }
    assert status == {0: ["CONSTANT"], 1: ["ACTIVE"]}


def test_apply_lake_stages_sets_only_the_named_lake(scratch: Path):
    gwf = gwf_of(scratch)
    write_lakes(gwf, small_model(lakes=(one_lake(),)), "m", Options())
    lak = gwf.get_package("LAK")
    apply_lake_stages(lak, {"another": 1.0})
    assert lak.packagedata.get_data()["strt"].tolist() == [6.0]
    apply_lake_stages(lak, {"l0": 7.5})
    assert lak.packagedata.get_data()["strt"].tolist() == [7.5]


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
    options = Options(forcing_mode="ts6")
    gwf = gwf_of(scratch, nper=2)
    write_lakes(gwf, model, "m", options)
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
    options = Options(forcing_mode="inline")
    gwf = gwf_of(scratch, nper=nper)
    write_lakes(gwf, model, "m", options)
    lak = gwf.get_package("LAK")
    periods = lak.perioddata.get_data()
    rows = [row for kper in periods.values() for row in kper]
    assert any(row[1] == "runoff" and isinstance(row[2], float) for row in rows)
    assert len(periods) > 1


def test_the_lake_observations_carry_what_the_reader_reads(scratch: Path):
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
    model = small_model(lakes=(lake,))
    lak_meta = write_lakes(gwf_of(scratch), model, "m", Options())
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


def test_only_a_lake_with_a_wall_has_wall_faces(scratch: Path):
    lake = one_lake()
    bed = lake.conn_kind == "VERTICAL"  # no bank connection, so every shore face is dry
    names = ("layer", "cell", "kind", "bedleak", "belev", "telev", "len", "width")
    sealed = replace(lake, **{f"conn_{n}": getattr(lake, f"conn_{n}")[bed] for n in names})
    wall = Barrier("l0", np.array([4]), np.array([5]), np.array([0]), np.array([1.0e-12]))

    def walls(name: str, **kwargs) -> dict:
        folder = scratch / name
        folder.mkdir()
        return write_lakes(gwf_of(folder), small_model(lakes=(sealed,), **kwargs), "m", Options())[
            "cutoff_walls"
        ]

    assert walls("bare") == {}
    assert walls("walled", barriers=(wall,))["l0"][0] == [4, 5]


# --- the laws on real MODFLOW 6 runs ----------------------------------------------------------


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
