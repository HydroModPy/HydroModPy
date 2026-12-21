"""MO01: the Model is frozen, its arrays are read-only, and it survives pickle."""

from __future__ import annotations

import dataclasses
import pickle
import shutil
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.call import Call
from hydromodpy.config.load import load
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


def test_the_model_is_frozen(model):
    with pytest.raises(dataclasses.FrozenInstanceError):
        model.K = None  # type: ignore[misc]


@pytest.mark.parametrize("name", ["K", "Sy", "Ss", "recharge"])
def test_an_array_of_the_model_is_read_only(model, name):
    values = getattr(model, name)
    assert isinstance(values, np.ndarray) and not values.flags.writeable
    with pytest.raises(ValueError, match="read-only"):
        values.flat[0] = 1.0


def test_a_hypothesis_is_a_replace(model):
    other = dataclasses.replace(model, K=np.full_like(model.K, 2e-4))
    assert other.K[0, 0] == 2e-4 and model.K[0, 0] == 1e-4


def test_the_model_survives_pickle(model):
    copy = pickle.loads(pickle.dumps(model))
    for f in ("K", "Sy", "Ss", "recharge"):
        np.testing.assert_array_equal(getattr(copy, f), getattr(model, f))
    np.testing.assert_array_equal(copy.column.botm, model.column.botm)
    assert copy.time.ends.tolist() == model.time.ends.tolist()


@pytest.mark.parametrize(
    ("variable", "values", "level"),
    [("mean_sea_level", [3.0, 3.0], 3.0), ("sea_level", [1.0, 2.0, float("nan")], 1.5)],
)
def test_the_loaded_sea_level_sets_the_ocean_value(variable, values, level):
    import numpy as np

    from hydromodpy.data.source import Loaded, Record
    from hydromodpy.model.flow import FlowOptions
    from hydromodpy.model.model import with_sea_level

    bc = FlowOptions.model_validate({"bc": {"ocean": {"enabled": True, "value": 0.0}}}).bc
    stamps = np.arange(len(values)).astype("datetime64[D]").astype("datetime64[s]")
    record = Record(stamps, np.array(values), "m", "test", variable=variable)
    out = with_sea_level(bc, Loaded("oceanic", records=(record,)))
    assert out["ocean"].value == level
    assert bc["ocean"].value == 0.0
    assert with_sea_level(bc, None) is bc
