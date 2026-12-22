"""The score of a run against a record, and the same score from a solve that was not recorded."""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from hydromodpy.call import Call
from hydromodpy.errors import NotFoundError, ResultsError
from hydromodpy.pipeline.prepare import prepare, solver_of
from hydromodpy.pipeline.record import catchment_rows
from hydromodpy.pipeline.run import run
from hydromodpy.runs.score import (
    ground_of_model,
    ground_of_run,
    how_of,
    outputs_of_run,
    outputs_of_store,
    place_of,
    simulated,
)
from hydromodpy.scoring import rmse
from hydromodpy.solvers import read, solve
from hydromodpy.store import MemoryStore
from hydromodpy.time import observed_on_periods
from tests.small_project import small, write_record


@pytest.fixture(scope="module")
def project():
    root = Path(os.environ.get("HMP_TEST_SCRATCH_ROOT", Path.home() / ".cache/hmp-test-scratch"))
    folder = root / uuid.uuid4().hex[:12]
    folder.mkdir(parents=True)
    days = pd.date_range("2001-01-01", "2001-12-31")
    land = pd.Series(0.2 + 0.1 * np.sin(days.dayofyear / 58), days)
    return small(folder, write_record(folder, "runoff", "mm/day", {"R": (500, 500, land)}))


@pytest.fixture(scope="module")
def done(project):
    return run(project)


@pytest.fixture(scope="module")
def trial(project):
    """The same solve, handed to a store in memory."""
    model = prepare(project).model
    name, options = solver_of(project)
    sim = solve(model, name, options, Call.local(project.root))
    store = MemoryStore()
    read(sim, store)
    for rows in catchment_rows(store.tables, store.time, model):
        store.write_table("timeseries", rows)
    return model, outputs_of_store(store)


PLACES = {
    "the catchment": ("discharge", None, False),
    "a gauge inside": ("discharge", (550.0, 550.0), True),
    "a well": ("head", (350.0, 650.0), False),
}


@pytest.mark.parametrize("where", PLACES)
def test_a_trial_and_the_run_it_becomes_read_the_same_series(done, trial, where):
    variable, at, inside = PLACES[where]
    model, outputs = trial
    of_run, of_model = ground_of_run(done), ground_of_model(model)
    a = simulated(
        outputs_of_run(done), variable, place_of(of_run, variable, "P", at, inside=inside)
    )
    b = simulated(outputs, variable, place_of(of_model, variable, "P", at, inside=inside))
    assert a.size == 12 and np.isfinite(a).all()
    np.testing.assert_array_equal(a, b)


def test_the_gauges_of_the_outlets_share_the_discharge_of_the_catchment(done):
    """Each row of the plane drains to a cell of its own on the low side."""
    ground, outputs = ground_of_run(done), outputs_of_run(done)
    whole = simulated(outputs, "discharge", place_of(ground, "discharge", "Q", None))
    lows = np.flatnonzero(ground.receiver < 0)
    places = [
        place_of(ground, "discharge", "Q", tuple(ground.grid.centres[low]), inside=True, snap=1.0)
        for low in lows
    ]
    assert sum(place.area_share for place in places) == pytest.approx(1.0)
    parts = sum(simulated(outputs, "discharge", place) for place in places)
    np.testing.assert_allclose(parts, whole, rtol=1e-4)


def test_a_record_is_scored_by_name_by_function_and_by_period(done):
    series = done.series("discharge")
    stamps = pd.date_range("2001-01-01", periods=12, freq="MS")
    record = pd.Series(series.to_numpy() * 1.1, stamps)
    assert done.score(observed=record) < 1.0
    assert done.score(observed=record, metric="rmse") == pytest.approx(
        rmse(series, record.to_numpy())
    )
    ratio = done.score(observed=record, metric=lambda sim, obs: sim.sum() / obs.sum())
    assert ratio == pytest.approx(1 / 1.1)
    half = done.score(
        observed=record, metric=lambda s, o: s.size, period=("2001-03-01", "2001-08-31")
    )
    assert half == 6


def test_a_run_without_the_record_says_what_to_load(done):
    with pytest.raises(NotFoundError, match="data.discharge"):
        done.score()
    with pytest.raises(ResultsError, match="no observation"):
        done.score(observed=pd.Series([1.0], pd.DatetimeIndex(["1990-01-01"])))


NAN = float("nan")
MONTHS = pd.date_range("2001-01-01", "2001-04-01", freq="MS").to_numpy("datetime64[s]")
DAYS = pd.date_range("2001-01-01", "2001-01-06", freq="D").to_numpy("datetime64[s]")
PAIRINGS = {
    "daily flow on months": (
        "mean",
        MONTHS,
        pd.date_range("2001-01-01", "2001-02-28"),
        np.repeat([1.0, 3.0], [31, 28]),
        [1.0, 3.0, NAN],
    ),
    "monthly flow on days": ("mean", DAYS, ["2001-01-01", "2001-02-01"], [2.0, 9.0], [2.0] * 5),
    "a missing day is not filled": (
        "mean",
        DAYS,
        ["2001-01-01", "2001-01-02", "2001-01-04", "2001-01-05"],
        [1, 2, 4, 5],
        [1, 2, NAN, 4, 5],
    ),
    "head at the end of the day": (
        "point",
        DAYS,
        ["2001-01-02", "2001-01-03T06:00", "2001-01-20"],
        [1, 2, 9],
        [1, 2, 2, NAN, NAN],
    ),
    "an empty sample counts for nothing": (
        "mean",
        DAYS,
        pd.date_range("2001-01-01", periods=5),
        [1, NAN, 3, 4, 5],
        [1, NAN, 3, 4, 5],
    ),
}


@pytest.mark.parametrize("case", PAIRINGS)
def test_a_record_is_put_on_the_steps(case):
    how, edges, stamps, values, expected = PAIRINGS[case]
    got = observed_on_periods(edges[:-1], edges[1:], pd.DatetimeIndex(stamps), values, how)
    np.testing.assert_allclose(got, expected)


def test_a_head_is_a_state_and_a_discharge_a_mean():
    assert (how_of("head"), how_of("discharge")) == ("point", "mean")
