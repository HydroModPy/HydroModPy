"""Model invariants: frozen dataclass, read-only arrays, replace, pickle, and sea level."""

from __future__ import annotations

import dataclasses
import pickle

import numpy as np
import pytest

from hydromodpy.data.source import Loaded, Record
from hydromodpy.model import ModelOptions, changed
from hydromodpy.model.model import with_sea_level
from hydromodpy.pipeline.prepare import prepare
from hydromodpy.time import TimeAxis
from tests.small_project import small


@pytest.fixture
def model(scratch):
    return prepare(small(scratch)).model


def test_model_is_frozen(model):
    with pytest.raises(dataclasses.FrozenInstanceError):
        model.K = None  # type: ignore[misc]


@pytest.mark.parametrize("name", ["K", "Sy", "Ss", "recharge"])
def test_model_arrays_are_read_only(model, name):
    values = getattr(model, name)
    assert isinstance(values, np.ndarray) and not values.flags.writeable
    with pytest.raises(ValueError, match="read-only"):
        values.flat[0] = 1.0


def test_hypothesis_uses_replace_and_changed(model):
    other = dataclasses.replace(model, K=np.full_like(model.K, 2e-4))
    assert other.K[0, 0] == 2e-4 and model.K[0, 0] == 1e-4
    assert changed(model, other) == {"K"}
    assert changed(model, model) == set()


def test_changed_compares_two_models_by_value(model):
    """A copy holds other arrays with the same values, down to its grid and boundaries."""
    copy = pickle.loads(pickle.dumps(model))
    assert changed(model, copy) == set()


def test_model_survives_pickle(model):
    copy = pickle.loads(pickle.dumps(model))
    for field_name in ("K", "Sy", "Ss", "recharge"):
        np.testing.assert_array_equal(getattr(copy, field_name), getattr(model, field_name))
    np.testing.assert_array_equal(copy.column.botm, model.column.botm)
    assert copy.time.ends.tolist() == model.time.ends.tolist()


@pytest.mark.parametrize(
    ("variable", "values", "level"),
    [("mean_sea_level", [3.0, 3.0], 3.0), ("sea_level", [1.0, 2.0, float("nan")], 1.5)],
)
def test_loaded_sea_level_updates_ocean_boundary(variable, values, level):
    bc = ModelOptions(boundaries={"ocean": {"level": "mean"}}).boundaries
    stamps = np.arange(len(values)).astype("datetime64[D]").astype("datetime64[s]")
    record = Record(stamps, np.array(values), "m", "test", variable=variable)
    time = _two_months(steady=(False, False))
    out = with_sea_level(bc, Loaded("sea_level", records=(record,)), time, "refuse")
    assert out["ocean"].value == level
    assert bc["ocean"].value is None and bc["ocean"].level == "mean"
    assert with_sea_level(bc, None, time, "refuse") is bc


def _two_months(steady: tuple[bool, bool]) -> TimeAxis:
    """January and February 2001."""
    return TimeAxis(
        start=np.datetime64("2001-01-01", "s"),
        ends=np.array(["2001-02-01", "2001-03-01"], dtype="datetime64[s]"),
        steady=np.array(steady),
        nstp=np.ones(2, dtype=np.int64),
        tsmult=np.ones(2),
    )


@pytest.mark.parametrize(
    ("steady", "levels"), [((False, False), [1.0, 3.0]), ((True, False), [None, 3.0])]
)
def test_the_sea_follows_its_record_period_by_period(steady, levels):
    """A steady period holds the mean of the record, a transient one the mean of its days."""
    bc = ModelOptions(boundaries={"ocean": {"level": "record"}}).boundaries
    stamps = np.arange("2001-01-01", "2001-03-01", dtype="datetime64[D]").astype("datetime64[s]")
    values = np.where(stamps < np.datetime64("2001-02-01"), 1.0, 3.0)
    values[3] = np.nan
    loaded = Loaded("sea_level", records=(Record(stamps, values, "m", "t", variable="sea_level"),))
    out = with_sea_level(bc, loaded, _two_months(steady), "refuse")
    mean = np.nanmean(values)
    assert out["ocean"].values == [mean if level is None else level for level in levels]
