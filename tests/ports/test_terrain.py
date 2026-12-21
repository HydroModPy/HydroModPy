"""Port of the terrain engines: every engine of TERRAIN_ENGINES meets the contract, by name.

Whitebox runs in this process: run this file alone, never under xdist.
"""

from __future__ import annotations

import dataclasses
from importlib import metadata

import numpy as np
import pytest

from hydromodpy import registry
from hydromodpy.terrain import TERRAIN_ENGINES
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.engine import D8_WBT, NODATA, Engine

NAMES = sorted(TERRAIN_ENGINES)
MEMBERS = [f.name for f in dataclasses.fields(Engine)]


def valley() -> Raster:
    """A 12 x 12 valley that drains south to one outlet cell, with one pit."""
    rows, cols = np.mgrid[0:12, 0:12]
    z = 10.0 + np.abs(cols - 6) * 1.0 + (11 - rows) * 0.5
    z[5, 6] -= 3.0
    z[0, :] = np.nan
    return Raster(z.astype(np.float32), (10.0, 0.0, 1000.0, 0.0, -10.0, 2120.0), "EPSG:2154", None)


def test_both_engines_are_served():
    assert {"whitebox_workflows", "numpy_d8"} <= set(NAMES)


@pytest.mark.parametrize("name", NAMES)
def test_an_engine_has_the_seven_members(name):
    engine = TERRAIN_ENGINES[name]
    assert isinstance(engine, Engine)
    assert all(callable(getattr(engine, m)) for m in MEMBERS)


@pytest.mark.parametrize("name", NAMES)
def test_fill_route_and_delineate(scratch, name):
    engine = TERRAIN_ENGINES[name]
    dem = valley()
    filled = engine.condition(dem, "fill", scratch)
    inside = np.isfinite(dem.values)
    assert np.all(filled.values[inside] >= dem.values[inside])
    assert filled.values[5, 6] > dem.values[5, 6]
    pointer = engine.d8_pointer(filled, scratch)
    codes = set(np.unique(pointer.values).tolist())
    assert codes <= set(D8_WBT) | {0, int(NODATA)}
    acc = engine.accumulation(pointer, scratch, log=False)
    assert acc.values[11, 6] == np.nanmax(acc.values)
    xy = (1000.0 + 6.5 * 10.0, 2120.0 - 11.5 * 10.0)
    outlet, mask = engine.delineate(pointer, acc, xy, 20.0, scratch)
    assert mask.shape == dem.shape and mask[11, 6] and mask[5, 6]


def test_the_two_engines_give_one_pointer(scratch):
    dem = valley()
    pointers = []
    for name in ("whitebox_workflows", "numpy_d8"):
        engine = TERRAIN_ENGINES[name]
        pointers.append(engine.d8_pointer(engine.condition(dem, "fill", scratch), scratch).values)
    assert np.array_equal(pointers[0], pointers[1])


def test_an_external_engine_is_served(monkeypatch):
    ep = metadata.EntryPoint(
        "outside", "hydromodpy.terrain.numpy_d8:ENGINE", "hydromodpy.terrain.engine"
    )
    monkeypatch.setattr(registry, "entry_points", lambda group: [ep])
    served = registry.with_plugins("terrain.engine", TERRAIN_ENGINES)
    assert served["outside"] is TERRAIN_ENGINES["numpy_d8"]
    with pytest.raises(TypeError):
        served["other"] = served["outside"]
