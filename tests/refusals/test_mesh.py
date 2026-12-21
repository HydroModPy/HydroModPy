"""Mesh refusals: one input per row, its error class, its code and the start of its sentence.

The `[mesh]` rows are the cross checks of the v2 `MeshConfig` (code E101). The planner rows
are the E303 refusals of the v2 mesh planning.
"""

from __future__ import annotations

import pytest
from shapely.geometry import LineString, Polygon, box

from hydromodpy.errors import ConfigError, MeshError
from hydromodpy.mesh import linework as W
from hydromodpy.mesh import plan as P
from hydromodpy.mesh.options import MeshOptions

# (options, start of the sentence after "HMPY.E101: ")
OPTIONS = [
    pytest.param(
        {"engine": "triangle", "gap_cells": 0.5},
        "mesh.gap_cells = 0.5 asks for less than one cell across a gap: give 1 or more",
        id="gap_under_one_cell",
    ),
    pytest.param(
        {"engine": "triangle", "regular": {"shape": [3, 3]}},
        '[mesh.regular] gives the grid shape of the "regular" engine, and mesh.engine is '
        "'triangle'",
        id="regular_table_on_triangle",
    ),
    pytest.param(
        {"cell_size": 30.0, "regular": {"shape": [3, 3]}},
        "[mesh.regular] shape and mesh.cell_size both size the regular grid: keep one.",
        id="shape_and_cell_size",
    ),
    pytest.param(
        {"engine": "regular", "triangle": {"algorithm": "frontal"}},
        "[mesh.triangle] is read by the triangle and voronoi engines, and mesh.engine is 'regular'",
        id="triangle_table_on_regular",
    ),
    pytest.param(
        {"engine": "triangle", "voronoi": {"seeds": "generated"}},
        "[mesh.voronoi] is read by the voronoi engine, and mesh.engine is 'triangle'",
        id="voronoi_table_on_triangle",
    ),
    pytest.param(
        {"engine": "voronoi", "voronoi": {"seeds": "triangulation"}},
        '[mesh.voronoi] seeds = "triangulation" takes the generators from the triangulation '
        "read from [mesh.triangle] path, and no path is given.",
        id="triangulation_seeds_without_path",
    ),
    pytest.param(
        {
            "engine": "voronoi",
            "triangle": {"path": "x.msh"},
            "voronoi": {"lloyd_tolerance": 0.05},
        },
        "[mesh.voronoi] lloyd_tolerance relaxes generated generators, and the generators are "
        "the vertices of the triangulation read: drop it.",
        id="lloyd_on_a_file",
    ),
    pytest.param(
        {
            "engine": "voronoi",
            "triangle": {"path": "x.msh"},
            "voronoi": {"seeds": "generated"},
        },
        '[mesh.voronoi] seeds = "generated" contradicts [mesh.triangle] path',
        id="generated_seeds_with_a_path",
    ),
    pytest.param(
        {"engine": "triangle", "cell_size": 50.0, "river_cell_size": 80.0},
        "mesh.river_cell_size (80.0 m) is coarser than mesh.cell_size (50.0 m)",
        id="river_coarser_than_the_rest",
    ),
    pytest.param(
        {"refinement_zone": [{"path": "z.gpkg", "cell_size": 30.0, "buffer": 10.0}]},
        "buffer must be >= cell_size: a corridor thinner than one target cell",
        id="zone_buffer_under_cell_size",
    ),
    pytest.param(
        {"refinement_zone": [{"cell_size": 30.0}]},
        "[[mesh.refinement_zone]] gives either path (a vector layer) or where",
        id="zone_without_source",
    ),
    pytest.param(
        {"refinement_zone": [{"path": "z.gpkg", "cell_size": 30.0, "below": 2.0}]},
        "[[mesh.refinement_zone]] path = 'z.gpkg' reads a vector layer, and below, above and "
        "run only go with where: drop below.",
        id="zone_layer_with_a_threshold",
    ),
    pytest.param(
        {"refinement_zone": [{"where": "seepage", "cell_size": 30.0, "run": "r"}]},
        "[[mesh.refinement_zone]] where = 'seepage' needs one threshold: below or above",
        id="zone_without_threshold",
    ),
    pytest.param(
        {"refinement_zone": [{"where": "height_above_stream", "cell_size": 30.0, "above": 2.0}]},
        "[[mesh.refinement_zone]] where = 'height_above_stream' refines low ground",
        id="zone_height_above_needs_below",
    ),
    pytest.param(
        {
            "refinement_zone": [
                {"where": "height_above_stream", "cell_size": 30.0, "below": 2.0, "run": "r"}
            ]
        },
        "[[mesh.refinement_zone]] where = 'height_above_stream' is computed from the DEM",
        id="zone_height_above_reads_no_run",
    ),
    pytest.param(
        {"refinement_zone": [{"where": "watertable_depth", "cell_size": 30.0, "above": 2.0}]},
        "[[mesh.refinement_zone]] where = 'watertable_depth' reads an earlier run",
        id="zone_field_needs_a_run",
    ),
    pytest.param(
        {"lake_refinement": {"enabled": True, "cell_size": 40.0, "interior_size": 20.0}},
        "interior_size refines the lake interior below the shoreline band",
        id="lake_interior_finer_than_shore",
    ),
    pytest.param(
        {"lake_refinement": {"enabled": True, "cell_size": 40.0, "shoreline_band": 20.0}},
        "shoreline_band must be >= cell_size",
        id="lake_band_thinner_than_a_cell",
    ),
    pytest.param(
        {"lake_refinement": {"enabled": True, "dam_cell_size": 30.0, "hfb_buffer": 10.0}},
        "hfb_buffer must be >= dam_cell_size",
        id="lake_wall_zone_thinner_than_a_cell",
    ),
]


@pytest.mark.parametrize(("options", "start"), OPTIONS)
def test_a_refused_mesh_table(options, start):
    with pytest.raises(ConfigError) as raised:
        P.check(MeshOptions.model_validate(options))
    assert raised.value.code == "E101"
    assert str(raised.value).startswith("HMPY.E101: " + start)
    assert raised.value.exit_code == 14


def test_plan_runs_the_cross_checks_first():
    inputs = P.MeshInputs(
        domain=box(0, 0, 10, 10), grid=P.RasterGrid(0.0, 10.0, 0.0, 10.0, 1.0, 1.0, 10, 10, None)
    )
    with pytest.raises(ConfigError, match="HMPY.E101: mesh.gap_cells = 0.5"):
        P.plan(MeshOptions(engine="triangle", gap_cells=0.5), inputs)


def planner_inputs(**members):
    grid = P.RasterGrid(0.0, 100.0, 0.0, 100.0, 10.0, 10.0, 10, 10, None)
    return P.MeshInputs(**{"domain": box(0, 0, 100, 100), "grid": grid, **members})


PLANNER = [
    pytest.param(
        lambda: P.plan(MeshOptions(engine="catchment"), planner_inputs()),
        "mesh.engine = 'catchment' meshes the catchment as one cell, and the run has no "
        "delineated catchment polygon (watershed.shp)",
        id="lumped_engine_without_a_catchment",
    ),
    pytest.param(
        lambda: P.plan(
            MeshOptions(), planner_inputs(domain=Polygon([(0, 0), (10, 10), (10, 0), (0, 10)]))
        ),
        "the mesh domain must be a valid polygon with an area > 0",
        id="self_crossing_domain",
    ),
    pytest.param(
        lambda: W.contact_lines([("a", LineString([(0, 0), (1, 1)]))]),
        "geology zone 'a' holds a LineString",
        id="geology_zone_is_a_line",
    ),
    pytest.param(
        lambda: W.band_zones("x", [1.5], ["a", "b"], (0, 0, 100, 100), relative=True),
        "the breaks of the generated_bands support lie outside (0, 100)",
        id="band_break_outside",
    ),
    pytest.param(
        lambda: W.ring_zones([60.0], ["a", "b"], (0, 0, 100, 100), relative=False),
        "the radii of the generated_rings support must lie inside the largest circle",
        id="ring_radius_outside",
    ),
    pytest.param(
        lambda: W.ring_zones(
            [1.0], ["a", "b"], (0, 0, 100, 100), centre=(200.0, 50.0), relative=True
        ),
        "the centre of the generated_rings support lies outside its domain",
        id="ring_centre_outside",
    ),
]


@pytest.mark.parametrize(("call", "start"), PLANNER)
def test_a_refused_plan(call, start):
    with pytest.raises(MeshError) as raised:
        call()
    assert raised.value.code == "E303"
    assert str(raised.value).startswith("HMPY.E303: " + start)
