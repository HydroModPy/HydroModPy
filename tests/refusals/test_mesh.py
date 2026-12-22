"""Mesh refusals: one input per row, its error class and code.

The `OPTIONS` rows are the cross checks of the options (code E101, run by `plan.check`).
The `TABLES` rows are the Pydantic validators of the tables themselves; the loader turns
a ValidationError into ConfigError E101. The `PLANNER` rows are the E303 refusals of the
planning itself.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from shapely.geometry import LineString, Polygon, box

from hydromodpy.errors import ConfigError, MeshError
from hydromodpy.mesh import linework as W
from hydromodpy.mesh import plan as P
from hydromodpy.mesh.inputs import MeshInputs, RasterGrid
from hydromodpy.mesh.options import MeshOptions

OPTIONS = [
    pytest.param({"engine": "triangle", "gap_cells": 0.5}, id="gap_under_one_cell"),
    pytest.param({"engine": "triangle", "shape": [3, 3]}, id="shape_on_triangle"),
    pytest.param({"shape": [3, 3], "cell_size": 30.0}, id="shape_and_cell_size"),
    pytest.param({"engine": "regular", "path": "x.msh"}, id="path_on_regular"),
    pytest.param({"engine": "regular", "algorithm": "frontal"}, id="algorithm_on_regular"),
    pytest.param({"engine": "triangle", "seeds": "generated"}, id="seeds_on_triangle"),
    pytest.param(
        {"engine": "voronoi", "seeds": "triangulation"}, id="triangulation_seeds_without_path"
    ),
    pytest.param(
        {"engine": "voronoi", "path": "x.msh", "lloyd_tolerance": 0.05}, id="lloyd_on_a_file"
    ),
    pytest.param(
        {"engine": "voronoi", "path": "x.msh", "seeds": "generated"},
        id="generated_seeds_with_a_path",
    ),
    pytest.param(
        {"engine": "triangle", "cell_size": 50.0, "rivers": "80 m"},
        id="river_coarser_than_the_rest",
    ),
    pytest.param(
        {
            "engine": "triangle",
            "cell_size": 40.0,
            "lakes": {"cell_size": 30.0, "interior_size": 20.0},
        },
        id="lake_interior_finer_than_shore",
    ),
    pytest.param(
        {"engine": "triangle", "lakes": {"cell_size": 40.0, "shoreline_band": "20 m"}},
        id="lake_band_thinner_than_a_cell",
    ),
    pytest.param(
        {"engine": "triangle", "lakes": {"dam_cell_size": 30.0, "hfb_buffer": "10 m"}},
        id="lake_wall_zone_thinner_than_a_cell",
    ),
    pytest.param({"engine": "regular", "rivers": "20 m"}, id="rivers_on_regular"),
    pytest.param({"engine": "regular", "lakes": "20 m"}, id="lakes_on_regular"),
    pytest.param({"engine": "regular", "wells": "20 m"}, id="wells_on_regular"),
    pytest.param(
        {"engine": "regular", "zones": [{"above_stream": "2 m", "cell_size": "20 m"}]},
        id="zones_on_regular",
    ),
    pytest.param({"engine": "catchment", "rivers": "20 m"}, id="rivers_on_catchment"),
    pytest.param({"engine": "catchment", "lakes": "20 m"}, id="lakes_on_catchment"),
    pytest.param({"engine": "catchment", "wells": "20 m"}, id="wells_on_catchment"),
    pytest.param(
        {"engine": "catchment", "zones": [{"above_stream": "2 m", "cell_size": "20 m"}]},
        id="zones_on_catchment",
    ),
    pytest.param(
        {"engine": "triangle", "path": "x.msh", "rivers": "20 m"},
        id="rivers_on_read_mesh",
    ),
]


def test_a_plugin_engine_is_not_refused_refinement_tables():
    P.check(MeshOptions.model_validate({"engine": "custom", "rivers": "20 m", "wells": "15 m"}))


@pytest.mark.parametrize("options", OPTIONS)
def test_a_refused_mesh_table(options):
    with pytest.raises(ConfigError) as raised:
        P.check(MeshOptions.model_validate(options))
    assert raised.value.code == "E101"
    assert str(raised.value).startswith("HMPY.E101: ")
    assert raised.value.exit_code == 14


TABLES = [
    pytest.param({"zones": [{"cell_size": 30.0}]}, "polygon", id="zone_without_source"),
    pytest.param(
        {"zones": [{"polygon": "z.gpkg", "run": "r", "cell_size": 30.0}]},
        "say the same thing",
        id="zone_with_two_sources",
    ),
    pytest.param(
        {"zones": [{"polygon": "z.gpkg", "cell_size": 30.0, "buffer": "10 m"}]},
        "buffer >= cell_size",
        id="zone_buffer_under_cell_size",
    ),
    pytest.param(
        {"zones": [{"run": "r", "cell_size": 30.0, "below": 2.0}]},
        "field",
        id="zone_run_without_field",
    ),
    pytest.param(
        {"zones": [{"run": "r", "field": "seepage", "cell_size": 30.0}]},
        "below or above",
        id="zone_run_without_threshold",
    ),
    pytest.param(
        {"zones": [{"run": "r", "field": "seepage", "cell_size": 30.0, "above": 1.0}]},
        "mm/day",
        id="zone_seepage_threshold_without_a_unit",
    ),
    pytest.param(
        {"zones": [{"above_stream": "2 m", "cell_size": 30.0, "field": "seepage"}]},
        "field goes with run, not with above_stream",
        id="zone_above_stream_with_a_run_key",
    ),
    pytest.param({"rivers": {"band": "200 m"}}, None, id="rivers_band_alone_is_legal"),
]


@pytest.mark.parametrize(("options", "words"), TABLES)
def test_a_refused_mesh_zone_table(options, words):
    if words is None:
        MeshOptions.model_validate(options)  # reads fine
        return
    with pytest.raises(ValidationError) as raised:
        MeshOptions.model_validate(options)
    assert words in str(raised.value)


def test_plan_runs_the_cross_checks_first():
    ip = MeshInputs(
        domain=box(0, 0, 10, 10), grid=RasterGrid(0.0, 10.0, 0.0, 10.0, 1.0, 1.0, 10, 10, None)
    )
    with pytest.raises(ConfigError, match="HMPY.E101: mesh.gap_cells = 0.5"):
        P.plan(MeshOptions(engine="triangle", gap_cells=0.5), ip)


def planner_inputs(**members):
    g = RasterGrid(0.0, 100.0, 0.0, 100.0, 10.0, 10.0, 10, 10, None)
    return MeshInputs(**{"domain": box(0, 0, 100, 100), "grid": g, **members})


PLANNER = [
    pytest.param(
        lambda: P.plan(MeshOptions(engine="catchment"), planner_inputs()),
        id="lumped_engine_without_a_catchment",
    ),
    pytest.param(
        lambda: P.plan(
            MeshOptions(), planner_inputs(domain=Polygon([(0, 0), (10, 10), (10, 0), (0, 10)]))
        ),
        id="self_crossing_domain",
    ),
    pytest.param(
        lambda: W.contact_lines([("a", LineString([(0, 0), (1, 1)]))]),
        id="geology_zone_is_a_line",
    ),
    pytest.param(
        lambda: W.band_zones("x", [1.5], ["a", "b"], (0, 0, 100, 100), relative=True),
        id="band_break_outside",
    ),
    pytest.param(
        lambda: W.ring_zones([60.0], ["a", "b"], (0, 0, 100, 100), relative=False),
        id="ring_radius_outside",
    ),
    pytest.param(
        lambda: W.ring_zones(
            [1.0], ["a", "b"], (0, 0, 100, 100), centre=(200.0, 50.0), relative=True
        ),
        id="ring_centre_outside",
    ),
]


@pytest.mark.parametrize("call", PLANNER)
def test_a_refused_plan(call):
    with pytest.raises(MeshError) as raised:
        call()
    assert raised.value.code == "E303"
    assert str(raised.value).startswith("HMPY.E303: ")
