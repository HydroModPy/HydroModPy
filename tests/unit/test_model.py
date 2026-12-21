"""Model invariants: frozen dataclass, read-only arrays, replace, pickle, and sea level."""

from __future__ import annotations

import dataclasses
import pickle
import shutil
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.call import Call
from hydromodpy.config.load import load
from hydromodpy.data.source import Loaded, Record
from hydromodpy.model import changed
from hydromodpy.model.flow import FlowOptions
from hydromodpy.model.model import with_sea_level
from hydromodpy.pipeline.data import data_of
from hydromodpy.pipeline.mesh import mesh_of
from hydromodpy.pipeline.run import model_of, solver_of
from hydromodpy.pipeline.site import site_of

PROJECTS = Path(__file__).parents[1] / "scenarios" / "projects"


@pytest.fixture
def model(scratch):
    shutil.copy(PROJECTS / "demo_mf6.toml", scratch / "project.toml")
    config = load(scratch / "project.toml")
    call = Call.local(scratch)
    site = site_of(config.geographic, config.data, call)
    name, options = solver_of(config)
    grid = mesh_of(config.mesh, config.geographic, site, call)
    return model_of(config, call, site, grid, name, options, data_of(config, site, call))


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
    bc = FlowOptions.model_validate({"bc": {"ocean": {"enabled": True, "value": 0.0}}}).bc
    stamps = np.arange(len(values)).astype("datetime64[D]").astype("datetime64[s]")
    record = Record(stamps, np.array(values), "m", "test", variable=variable)
    out = with_sea_level(bc, Loaded("oceanic", records=(record,)))
    assert out["ocean"].value == level
    assert bc["ocean"].value == 0.0
    assert with_sea_level(bc, None) is bc
