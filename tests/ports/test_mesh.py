"""Port of the mesh engines: every engine of ENGINES meshes one plan into a valid Grid."""

from __future__ import annotations

import logging
import os
import signal
from importlib import metadata
from pathlib import Path

import numpy as np
import pytest
from pydantic import BaseModel, ValidationError

from hydromodpy import registry
from hydromodpy.call import Call
from hydromodpy.errors import ConfigError
from hydromodpy.grid import Grid, TouchNumbers
from hydromodpy.mesh import ENGINES, MeshOptions
from hydromodpy.mesh.inputs import MeshInputs, RasterGrid
from hydromodpy.mesh.plan import plan

NAMES = sorted(ENGINES)
SIDE = 600.0


def _process_state() -> dict[str, object]:
    """What rule 15 forbids a mesh engine to alter in its process."""
    return {
        "cwd": str(Path.cwd()),
        "environ": dict(os.environ),
        "signals": {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)},
        "root_handlers": list(logging.root.handlers),
    }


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


def test_mesh_options_forbids_extra_keys_and_describes_every_field():
    assert issubclass(MeshOptions, BaseModel)
    assert MeshOptions.model_config.get("extra") == "forbid"
    for field_name, info in MeshOptions.model_fields.items():
        assert info.description and info.description.strip(), field_name
    with pytest.raises(ValidationError):
        MeshOptions.model_validate({"no_such_key_xyz": 1})


@pytest.mark.parametrize("name", NAMES)
def test_an_engine_refuses_a_non_positive_cell_size(name):
    assert callable(ENGINES[name])
    with pytest.raises(ValidationError):
        MeshOptions(engine=name, cell_size=-10.0)


@pytest.mark.parametrize("name", NAMES)
def test_an_engine_covers_its_domain(name):
    options, mesh_plan = square_plan(name)
    before = _process_state()
    grid = ENGINES[name](options, mesh_plan)
    assert _process_state() == before
    assert isinstance(grid, Grid) and grid.engine == name
    assert grid.n_cells >= 1 and grid.centres.shape == (grid.n_cells, 2)
    areas = grid.area
    assert np.all(areas > 0.0)
    assert areas.sum() == pytest.approx(SIDE * SIDE, rel=1e-9)
    if grid.faces is not None:
        assert np.all(grid.faces.cell_a < grid.n_cells)


@pytest.mark.parametrize("name", NAMES)
def test_a_grid_keeps_the_touch_distances_of_its_options(name):
    options, mesh_plan = square_plan(name)
    options = options.model_copy(update={"touch": TouchNumbers(barrier_side=0.4)})
    assert ENGINES[name](options, mesh_plan).touch.barrier_side == 0.4


@pytest.mark.parametrize(
    ("name", "table"),
    [
        ("triangle", {"triangle": {"edge_per_cell": 1.2}}),
        ("voronoi", {"mirror_pairs": {"outline_sample": 1.0}, "voronoi": {"lloyd_steps": 1}}),
    ],
)
def test_the_numbers_of_an_engine_reach_its_mesh(name, table):
    options, mesh_plan = square_plan(name)
    asked = MeshOptions(engine=name, cell_size=100.0, **table)
    one, two = (ENGINES[name](o, mesh_plan).centres for o in (options, asked))
    assert one.shape != two.shape or not np.allclose(one, two)


def test_an_external_engine_is_served(monkeypatch):
    ep = metadata.EntryPoint("outside", "hydromodpy.mesh.regular:regular", "hydromodpy.mesh.engine")
    monkeypatch.setattr(registry, "entry_points", lambda group: [ep])
    served = registry.with_plugins("mesh.engine", ENGINES)
    options, mesh_plan = square_plan("regular")
    assert (
        served["outside"](options, mesh_plan).n_cells
        == ENGINES["regular"](options, mesh_plan).n_cells
    )


def _outside_engine(options, mesh_plan):
    import dataclasses

    return dataclasses.replace(ENGINES["regular"](options, mesh_plan), engine="outside")


def _declared_engine(options, mesh_plan):
    import dataclasses

    return dataclasses.replace(ENGINES["regular"](options, mesh_plan), engine="declared")


_declared_engine.declarations = {
    "graded": False,
    "exact_faces": True,
    "deterministic": True,
}


def test_an_external_engine_runs_through_mesh_of(monkeypatch, scratch):
    from hydromodpy.pipeline.mesh import mesh_of
    from hydromodpy.terrain.delineate import synthetic_domain
    from hydromodpy.terrain.site import SiteOptions

    entries = [
        metadata.EntryPoint("outside", f"{__name__}:_outside_engine", "hydromodpy.mesh.engine"),
        metadata.EntryPoint("declared", f"{__name__}:_declared_engine", "hydromodpy.mesh.engine"),
    ]
    monkeypatch.setattr(registry, "entry_points", lambda group: entries)
    geographic = SiteOptions.model_validate(
        {"synthetic": {"size": [600.0, 600.0], "cells": [6, 6], "shape": "flat"}}
    )
    site = synthetic_domain(geographic)
    for name in ("outside", "declared"):
        grid = mesh_of(MeshOptions(engine=name), geographic, site, Call.local(scratch))
        assert grid.engine == name and grid.n_cells == 36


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
