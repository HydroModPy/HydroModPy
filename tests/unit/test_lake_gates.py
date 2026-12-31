"""The outlets that follow the stage: the gate of an operator, and a weir the lake below drowns.

The laws are checked in tables. Then small real runs: a gate without a target releases its law, a
gate with one brings the lake back to it, and two lakes over a drowned weir end level.
"""

from __future__ import annotations

import math
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.model.lake_cells import apply_lake_mask
from hydromodpy.model.lakes import (
    Gate,
    Lake,
    LakeOptions,
    Outlet,
    gate_key,
    lake_connections,
    lake_outlets,
    lake_releases,
)
from hydromodpy.solvers.modflow6.libmf6_process import (
    backflow,
    common_level,
    gate_release,
    mean_inflow,
)
from hydromodpy.solvers.modflow6.results import lake_series
from tests.small_lakes_and_streams import (
    STEP_S,
    base_model,
    one_lake,
    plain_column,
    row_grid,
    solve_model,
    two_periods,
)

# %% the laws

LAW = {"coefficient": 2.0, "origin": 10.0, "exponent": 0.5, "stage": [], "discharge": []}
CURVE = {**LAW, "stage": [10.0, 12.0], "discharge": [0.0, 8.0]}
FREE = {"opening": None, "target": None, "minimum": None, "response": 10.0 * STEP_S}
HELD = {**FREE, "target": [1000.0]}

# (gate, stage m, volume m3, inflow m3/s, release m3/s), step of one day
RELEASES = [
    pytest.param({**LAW, **FREE}, 14.0, 0.0, 0.0, 4.0, id="law"),
    pytest.param({**LAW, **FREE}, 9.0, 0.0, 0.0, 0.0, id="under-the-origin"),
    pytest.param({**CURVE, **FREE}, 11.0, 0.0, 0.0, 4.0, id="curve"),
    pytest.param({**CURVE, **FREE}, 15.0, 0.0, 0.0, 8.0, id="past-the-curve"),
    pytest.param({**LAW, **FREE, "opening": [0.25]}, 14.0, 0.0, 0.0, 1.0, id="opening"),
    pytest.param({**LAW, **HELD}, 14.0, 1000.0 + STEP_S, 0.0, 0.1, id="a-tenth-per-day"),
    pytest.param({**LAW, **HELD}, 14.0, 1000.0, 0.3, 0.3, id="at-target-passes-the-inflow"),
    pytest.param({**LAW, **HELD}, 14.0, 500.0, 0.0, 0.0, id="under-target-closed"),
    pytest.param({**LAW, **HELD, "minimum": [0.09]}, 14.0, 500.0, 0.0, 0.09, id="minimum"),
    pytest.param({**LAW, **HELD, "minimum": [9.0]}, 14.0, 500.0, 0.0, 4.0, id="no-more-than-open"),
    pytest.param({**LAW, **HELD}, 14.0, 1e9, 0.0, 4.0, id="flood"),
    pytest.param(
        {**LAW, **HELD, "response": 60.0}, 14.0, 1000.0 + STEP_S, 0.0, 1.0, id="not-under-one-step"
    ),
]


@pytest.mark.parametrize(("gate", "stage", "volume", "inflow", "expected"), RELEASES)
def test_the_release_of_a_gate(gate, stage, volume, inflow, expected):
    assert gate_release(gate, 0, STEP_S, stage, volume, inflow) == pytest.approx(expected)


def test_the_inflow_a_gate_counts_on_is_a_mean_over_its_response():
    assert mean_inflow(None, 2.0, STEP_S, 5 * STEP_S) == 2.0
    assert mean_inflow(2.0, 2.0, STEP_S, 5 * STEP_S) == pytest.approx(2.0)
    # after one response, 1/e of the old inflow is left, however the time is cut in steps
    mean = 3.0
    for _ in range(5):
        mean = mean_inflow(mean, 0.0, STEP_S, 5 * STEP_S)
    assert mean == pytest.approx(3.0 / math.e)
    assert mean == pytest.approx(mean_inflow(3.0, 0.0, 5 * STEP_S, 5 * STEP_S))


# (stage m, stage of the forebay m, room m3, discharge back m3/s) over a crest at 10 m, 2 m wide
BACKFLOWS = [
    pytest.param(9.0, 8.0, 1e9, 0.0, id="under-the-crest"),
    pytest.param(11.0, 8.0, 1e9, 3.602, id="weir-law"),
    pytest.param(11.0, 10.75, 1e9, 3.602 / 8.0, id="drowned"),
    pytest.param(11.0, 12.0, 1e9, 0.0, id="the-other-way"),
    pytest.param(11.0, 8.0, STEP_S, 1.0, id="no-more-than-level"),
]


@pytest.mark.parametrize(("stage", "other", "room", "expected"), BACKFLOWS)
def test_the_way_back_over_a_drowned_weir(stage, other, room, expected):
    sill = {"crest": 10.0, "width": 2.0}
    assert backflow(sill, STEP_S, stage, other, room) == pytest.approx(expected, rel=2e-3)


def test_two_lakes_share_one_level():
    small, large = [[0.0, 10.0], [0.0, 100.0]], [[2.0, 12.0], [0.0, 900.0]]
    level = common_level(8.0, 5.0, small, large)
    assert 5.0 < level < 8.0
    held = 80.0 + 270.0
    assert np.interp(level, *small) + np.interp(level, *large) == pytest.approx(held)
    assert common_level(5.0, 8.0, large, small) == pytest.approx(level)
    assert common_level(6.0, 6.0, small, large) == 6.0


# %% from the options to the outlets


def _options(**kw) -> LakeOptions:
    return LakeOptions.model_validate({"bed_leakance": 1e-6, "initial_stage": 9.0, **kw})


GATE = {"type": "gate", "law": {"coefficient": 2.0, "origin": 5.0}}


def test_a_drowned_weir_gives_the_lake_below_a_way_back():
    weir = {"type": "weir", "crest": 8.0, "width": 3.0, "to": "main", "drowned": True}
    outlets = lake_outlets({"forebay": _options(outlets=[weir]), "main": _options(outlets=[GATE])})
    assert [(o.index, o.kind, o.lake, o.receiver, o.drowned_by) for o in outlets] == [
        (0, "WEIR", 0, 1, 1),
        (1, "GATE", 1, -1, None),
        (2, "BACKFLOW", 1, 0, 0),
    ]
    assert (outlets[2].invert, outlets[2].width) == (8.0, 3.0)


def test_the_series_of_a_gate_are_in_si():
    options = _options(outlets=[{**GATE, "target": "800 cm", "minimum": "90 L/s", "opening": 0.5}])
    got = lake_releases(options, "main", lake_outlets({"main": options}), two_periods(), Path())
    assert {key: values.tolist() for key, values in got.items()} == {
        "gate.0.opening": [0.5, 0.5],
        "gate.0.target": [8.0, 8.0],
        "gate.0.minimum": [0.09, 0.09],
    }


def test_an_opening_in_percent_is_refused():
    options = _options(outlets=[{**GATE, "opening": 50}])
    with pytest.raises(ConfigError, match="a share between 0 and 1"):
        lake_releases(options, "main", lake_outlets({"main": options}), two_periods(), Path())


def test_a_gate_lets_no_water_in():
    options = _options(outlets=[{**GATE, "target": 8.0, "minimum": -1.0}])
    with pytest.raises(ConfigError, match="a gate lets no water in"):
        lake_releases(options, "main", lake_outlets({"main": options}), two_periods(), Path())


@pytest.mark.parametrize("target", [{"target": 8.0}, {}], ids=["target", "law"])
def test_a_gate_in_a_steady_period_needs_a_held_lake(target):
    options = _options(outlets=[{**GATE, **target}])
    steady = replace(two_periods(), steady=np.array([True, False]))
    with pytest.raises(ConfigError, match="steady_stage_hold = true"):
        lake_releases(options, "main", lake_outlets({"main": options}), steady, Path())


# %% small real runs


def gated_lake(**series) -> Lake:
    """The lake of `one_lake` from 9 m, tight bed, with one gate 0.01 (stage - 5)^0.5."""
    gate = Gate(0.01, 5.0, 0.5, np.zeros(0), np.zeros(0), response=2.0 * STEP_S)
    outlet = Outlet(0, 0, "GATE", 0.0, 0.0, 0.0, 0.0, receiver=-1, gate=gate)
    lake = one_lake((outlet,))
    forcings = {gate_key(0, name): np.full(2, value) for name, value in series.items()}
    return replace(
        lake,
        start_stage=9.0,
        conn_bedleak=np.full_like(lake.conn_bedleak, 1e-14),
        forcings=forcings | {"inflow": np.full(2, 1.0e-3)},
    )


def model_with(*lakes: Lake, days: int = 20):
    grid = row_grid()
    cells = {lake.id: lake.cells.tolist() for lake in lakes}
    column = apply_lake_mask(plain_column(grid), cells, occupied_layers=1)
    time = replace(two_periods(), nstp=np.full(2, days, dtype=np.int64))
    ends = time.start + np.array([1, 2]) * np.timedelta64(days, "D")
    return base_model(grid, column, lakes=lakes, time=replace(time, ends=ends))


def stages_of(sim) -> np.ndarray:
    """The stage of each lake at each step, (steps, lakes), in m."""
    import flopy

    (path,) = sim.folder.glob("*.lak.obs.bin")
    data = flopy.utils.Mf6Obs(path, isBinary=True).get_data()
    return np.array([data[name] for name in data.dtype.names if name.lower().endswith("stage")]).T


@pytest.mark.mf6
@pytest.mark.binary
@pytest.mark.allow_subprocess
def test_a_gate_holds_the_lake_at_its_target(scratch: Path):
    sim = solve_model(model_with(gated_lake(target=8.0)), scratch)
    stage = stages_of(sim)[:, 0]
    # the first day the gate does not know the inflow yet, then half the excess leaves each day
    assert np.all(np.diff(stage[1:]) <= 1e-6)
    assert np.all(stage > 7.999)
    assert stage[-1] == pytest.approx(8.0, abs=1e-3)


@pytest.mark.mf6
@pytest.mark.binary
@pytest.mark.allow_subprocess
def test_a_gate_without_a_target_releases_its_law(scratch: Path):
    sim = solve_model(model_with(gated_lake(opening=0.2), days=3), scratch)
    stage = np.r_[9.0, stages_of(sim)[:, 0]]
    volume = np.interp(stage, [5.0, 7.0, 10.0], [0.0, 200.0, 500.0])
    released = 1.0e-3 - np.diff(volume) / STEP_S
    assert released == pytest.approx(0.2 * 0.01 * np.sqrt(stage[:-1] - 5.0), rel=1e-4)
    series = lake_series(sim)
    assert np.array_equal(series["lake:l0", "gate_outflow"], series["lake:l0", "outlet_outflow"])
    assert np.all(series["lake:l0", "gate_outflow"] > 0.0)


@pytest.mark.mf6
@pytest.mark.binary
@pytest.mark.allow_subprocess
@pytest.mark.parametrize("sizes", [(1e3, 1e4), (1e3, 1e3), (1e4, 1e3)], ids=["1:10", "1:1", "10:1"])
@pytest.mark.parametrize("start", [(9.0, 7.5), (7.5, 9.0)], ids=["forebay-high", "main-high"])
def test_two_lakes_over_a_drowned_weir_end_level(scratch: Path, start, sizes):
    """A forebay and a lake, of 10 ha or 100 ha each, over a crest of 50 m at 7 m."""
    grid = row_grid()
    column = apply_lake_mask(plain_column(grid), {"a": [3], "b": [5]}, occupied_layers=1)
    outlets = (
        Outlet(0, 0, "WEIR", 7.0, 50.0, 0.0, 0.0, receiver=1, drowned_by=1),
        Outlet(1, 1, "BACKFLOW", 7.0, 50.0, 0.0, 0.0, receiver=0, drowned_by=0),
    )
    lakes = []
    for index, (name, cell, larger) in enumerate(zip("ab", (3, 5), sizes, strict=True)):
        conn = lake_connections(
            grid, column, lake_index=index, lake_id=name, cells=[cell], bedleak=1e-14
        )
        lake = one_lake((outlets[index],))
        lakes.append(
            replace(
                lake,
                id=name,
                cells=np.array([cell]),
                start_stage=start[index],
                table_volume=lake.table_volume * larger,
                table_sarea=lake.table_sarea * larger,
                **conn._asdict(),
            )
        )
    stage = stages_of(solve_model(model_with(*lakes), scratch, outer_dvclose=1e-5))
    level = np.average(start, weights=sizes)
    assert stage[-1] == pytest.approx([level, level], abs=2e-3)
    # they go to their common level and do not pass each other
    gap = (stage[:, 0] - stage[:, 1]) * np.sign(start[0] - start[1])
    assert np.all(gap > -2e-3)
    assert np.all(np.diff(gap) < 2e-3)


@pytest.mark.mf6
@pytest.mark.binary
@pytest.mark.allow_subprocess
@pytest.mark.parametrize("held_first", [True, False])
def test_a_gate_with_a_target_makes_up_for_the_others(scratch: Path, held_first):
    lake = gated_lake()
    held, free = (replace(lake.outlets[0], index=i) for i in ((0, 1) if held_first else (1, 0)))
    series = {
        gate_key(held.index, "target"): np.full(2, 8.0),
        gate_key(free.index, "opening"): np.full(2, 0.02),
    }
    outlets = tuple(sorted((held, free), key=lambda o: o.index))
    lake = replace(lake, outlets=outlets, forcings=lake.forcings | series)
    stage = stages_of(solve_model(model_with(lake), scratch))[:, 0]
    assert stage[-1] == pytest.approx(8.0, abs=1e-3)


@pytest.mark.mf6
def test_the_mf6_program_cannot_move_a_gate(scratch: Path):
    with pytest.raises(SolverError, match="follows the stage of the lake at each step"):
        solve_model(model_with(gated_lake()), scratch, runner="subprocess")
