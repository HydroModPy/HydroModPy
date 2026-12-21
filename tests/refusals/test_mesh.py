"""Mesh refusals: one input per row, its error class and code.

The `[mesh]` rows are the cross checks of the options (code E101). The planner rows
are the E303 refusals of the planning itself.
"""

from __future__ import annotations

import pytest
from shapely.geometry import LineString, Polygon, box

from hydromodpy.errors import ConfigError, MeshError
from hydromodpy.mesh import linework as W
from hydromodpy.mesh import plan as P
from hydromodpy.mesh.inputs import MeshInputs, RasterGrid
from hydromodpy.mesh.options import MeshOptions

OPTIONS = [
    pytest.param({"engine": "triangle", "gap_cells": 0.5}, id="gap_under_one_cell"),
    pytest.param(
        {"engine": "triangle", "regular": {"shape": [3, 3]}}, id="regular_table_on_triangle"
    ),
    pytest.param({"cell_size": 30.0, "regular": {"shape": [3, 3]}}, id="shape_and_cell_size"),
    pytest.param(
        {"engine": "regular", "triangle": {"algorithm": "frontal"}}, id="triangle_table_on_regular"
    ),
    pytest.param(
        {"engine": "triangle", "voronoi": {"seeds": "generated"}}, id="voronoi_table_on_triangle"
    ),
    pytest.param(
        {"engine": "voronoi", "voronoi": {"seeds": "triangulation"}},
        id="triangulation_seeds_without_path",
    ),
    pytest.param(
        {"engine": "voronoi", "triangle": {"path": "x.msh"}, "voronoi": {"lloyd_tolerance": 0.05}},
        id="lloyd_on_a_file",
    ),
    pytest.param(
        {"engine": "voronoi", "triangle": {"path": "x.msh"}, "voronoi": {"seeds": "generated"}},
        id="generated_seeds_with_a_path",
    ),
    pytest.param(
        {"engine": "triangle", "cell_size": 50.0, "river_cell_size": 80.0},
        id="river_coarser_than_the_rest",
    ),
    pytest.param(
        {"refinement_zone": [{"path": "z.gpkg", "cell_size": 30.0, "buffer": 10.0}]},
        id="zone_buffer_under_cell_size",
    ),
    pytest.param({"refinement_zone": [{"cell_size": 30.0}]}, id="zone_without_source"),
    pytest.param(
        {"refinement_zone": [{"path": "z.gpkg", "cell_size": 30.0, "below": 2.0}]},
        id="zone_layer_with_a_threshold",
    ),
    pytest.param(
        {"refinement_zone": [{"where": "seepage", "cell_size": 30.0, "run": "r"}]},
        id="zone_without_threshold",
    ),
    pytest.param(
        {"refinement_zone": [{"where": "height_above_stream", "cell_size": 30.0, "above": 2.0}]},
        id="zone_height_above_needs_below",
    ),
    pytest.param(
        {
            "refinement_zone": [
                {"where": "height_above_stream", "cell_size": 30.0, "below": 2.0, "run": "r"}
            ]
        },
        id="zone_height_above_reads_no_run",
    ),
    pytest.param(
        {"refinement_zone": [{"where": "watertable_depth", "cell_size": 30.0, "above": 2.0}]},
        id="zone_field_needs_a_run",
    ),
    pytest.param(
        {"lake_refinement": {"enabled": True, "cell_size": 40.0, "interior_size": 20.0}},
        id="lake_interior_finer_than_shore",
    ),
    pytest.param(
        {"lake_refinement": {"enabled": True, "cell_size": 40.0, "shoreline_band": 20.0}},
        id="lake_band_thinner_than_a_cell",
    ),
    pytest.param(
        {"lake_refinement": {"enabled": True, "dam_cell_size": 30.0, "hfb_buffer": 10.0}},
        id="lake_wall_zone_thinner_than_a_cell",
    ),
]


@pytest.mark.parametrize("options", OPTIONS)
def test_a_refused_mesh_table(options):
    with pytest.raises(ConfigError) as raised:
        P.check(MeshOptions.model_validate(options))
    assert raised.value.code == "E101"
    assert str(raised.value).startswith("HMPY.E101: ")
    assert raised.value.exit_code == 14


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
