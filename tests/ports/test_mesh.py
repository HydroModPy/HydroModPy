"""Port of the mesh engines: every engine of ENGINES meshes one plan into a valid Grid."""

from __future__ import annotations

from importlib import metadata

import numpy as np
import pytest

from hydromodpy import registry
from hydromodpy.call import Call
from hydromodpy.errors import ConfigError
from hydromodpy.grid import Grid
from hydromodpy.mesh import ENGINES, MeshOptions
from hydromodpy.mesh.inputs import MeshInputs, RasterGrid
from hydromodpy.mesh.plan import plan

NAMES = sorted(ENGINES)
SIDE = 600.0


def square_plan(engine: str):
    """The plan of a 600 m square on a 10 m DEM grid, meshed at 100 m."""
    from shapely.geometry import box

    grid = RasterGrid(0.0, SIDE, 0.0, SIDE, 10.0, 10.0, 60, 60, "EPSG:2154")
    options = MeshOptions(engine=engine, cell_size=100.0)
    domain = box(0.0, 0.0, SIDE, SIDE)
    inputs = MeshInputs(domain=domain, grid=grid, catchment=domain)
    return options, plan(options, inputs)


def test_the_four_engines_are_served():
    assert {"regular", "triangle", "voronoi", "catchment"} <= set(NAMES)


@pytest.mark.parametrize("name", NAMES)
def test_an_engine_covers_its_domain(name):
    options, mesh_plan = square_plan(name)
    grid = ENGINES[name](options, mesh_plan)
    assert isinstance(grid, Grid) and grid.engine == name
    assert grid.n_cells >= 1 and grid.centres.shape == (grid.n_cells, 2)
    areas = grid.area
    assert np.all(areas > 0.0)
    assert areas.sum() == pytest.approx(SIDE * SIDE, rel=1e-9)
    if grid.faces is not None:
        assert np.all(grid.faces.cell_a < grid.n_cells)


def test_an_external_engine_is_served(monkeypatch):
    ep = metadata.EntryPoint("outside", "hydromodpy.mesh.regular:regular", "hydromodpy.mesh.engine")
    monkeypatch.setattr(registry, "entry_points", lambda group: [ep])
    served = registry.with_plugins("mesh.engine", ENGINES)
    options, mesh_plan = square_plan("regular")
    assert (
        served["outside"](options, mesh_plan).n_cells
        == ENGINES["regular"](options, mesh_plan).n_cells
    )


def test_an_unknown_engine_is_refused(scratch):
    from hydromodpy.pipeline.mesh import mesh_of
    from hydromodpy.terrain.delineate import synthetic_domain
    from hydromodpy.terrain.site import SiteOptions

    geographic = SiteOptions.model_validate(
        {"synthetic": {"size": [600.0, 600.0], "cells": [60, 60], "shape": "flat"}}
    )
    with pytest.raises(ConfigError) as caught:
        mesh_of(
            MeshOptions(engine="hexagon"),
            geographic,
            synthetic_domain(geographic),
            Call.local(scratch),
        )
    assert caught.value.code == "E101"
    assert "[mesh] engine 'hexagon' is not one of" in str(caught.value)
