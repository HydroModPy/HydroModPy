"""Rules that read [mesh] beside [flow] or [geographic], one input per row (v2 cross_checks)."""

from __future__ import annotations

import pytest

from hydromodpy.mesh import MeshOptions
from hydromodpy.model import FlowOptions
from hydromodpy.model.recharge import refuse_a_point_method_under_a_lumped_mesh
from hydromodpy.model.streams import refuse_a_river_mesh_without_a_threshold
from hydromodpy.model.wells import refuse_a_cell_address_on_an_irregular_mesh
from hydromodpy.terrain.site import GeographicOptions
from hydromodpy.terrain.streams import RiverNetwork

CELL_WELL = {
    "w1": {
        "enabled": True,
        "location": {"kind": "cell", "cell": [0, 1, 1]},
        "flux": -1.0e-4,
    }
}


def flow(sinks_sources: dict) -> FlowOptions:
    return FlowOptions.model_validate({"sinks_sources": sinks_sources})


def standard(river_network: dict) -> GeographicOptions:
    # The catchment of a standard site is not read by the rule, so it is not built here.
    return GeographicOptions.model_construct(
        source_mode="standard", river_network=RiverNetwork.model_validate(river_network)
    )


@pytest.mark.parametrize(
    ("mesh", "method", "words"),
    [
        ({"engine": "catchment"}, "nearest", "meshes the catchment as one cell"),
        ({"engine": "catchment"}, "idw", 'Set "area"'),
    ],
)
def test_a_point_method_under_a_lumped_mesh_is_refused(mesh, method, words):
    found = refuse_a_point_method_under_a_lumped_mesh(
        flow({"recharge": {"enabled": True, "interpolation_method": method}}),
        MeshOptions.model_validate(mesh),
    )
    assert found is not None and words in found


@pytest.mark.parametrize(
    ("mesh", "recharge"),
    [
        ({"engine": "catchment"}, {"enabled": True}),
        ({"engine": "catchment"}, {"enabled": True, "interpolation_method": "area"}),
        ({"engine": "regular"}, {"enabled": True, "interpolation_method": "idw"}),
    ],
)
def test_the_default_or_area_or_a_cell_mesh_passes(mesh, recharge):
    found = refuse_a_point_method_under_a_lumped_mesh(
        flow({"recharge": recharge}), MeshOptions.model_validate(mesh)
    )
    assert found is None


def test_a_cell_address_on_a_voronoi_mesh_is_refused():
    found = refuse_a_cell_address_on_an_irregular_mesh(
        flow({"wells": CELL_WELL}), MeshOptions.model_validate({"engine": "voronoi"})
    )
    assert found is not None
    assert "flow.sinks_sources.wells.w1.location" in found and "'voronoi'" in found


def test_a_cell_address_on_a_regular_mesh_passes():
    found = refuse_a_cell_address_on_an_irregular_mesh(
        flow({"wells": CELL_WELL}), MeshOptions.model_validate({"engine": "regular"})
    )
    assert found is None


@pytest.mark.parametrize(
    ("mesh", "needed_by"),
    [
        (
            {"engine": "triangle", "families": {"rivers": "cell"}},
            "[mesh] engine = 'triangle' with families.rivers = 'cell'",
        ),
        (
            {
                "engine": "voronoi",
                "families": {"rivers": "none"},
                "refinement_zone": [
                    {"where": "height_above_stream", "below": 2.0, "cell_size": 50.0}
                ],
            },
            "[[mesh.refinement_zone]] where = 'height_above_stream'",
        ),
    ],
)
def test_a_river_mesh_without_a_threshold_is_refused(mesh, needed_by):
    found = refuse_a_river_mesh_without_a_threshold(
        standard({"enabled": False}), MeshOptions.model_validate(mesh), flow({})
    )
    assert found is not None and found.startswith(needed_by)


@pytest.mark.parametrize(
    "mesh",
    [
        {"engine": "regular"},
        {"engine": "catchment"},
        {"engine": "triangle", "families": {"rivers": "none"}},
    ],
)
def test_a_mesh_that_does_not_follow_the_rivers_passes(mesh):
    found = refuse_a_river_mesh_without_a_threshold(
        standard({"enabled": False}), MeshOptions.model_validate(mesh), flow({})
    )
    assert found is None


def test_a_stream_boundary_on_a_read_triangulation_needs_a_threshold():
    mesh = MeshOptions.model_validate({"engine": "triangle", "triangle": {"path": "mesh.msh"}})
    stream = FlowOptions.model_validate({"bc": {"stream": {"enabled": True}}})
    found = refuse_a_river_mesh_without_a_threshold(standard({"enabled": False}), mesh, stream)
    assert found is not None
    assert found.startswith("The 'stream' boundary on a [mesh.triangle] path mesh")
    assert (
        refuse_a_river_mesh_without_a_threshold(standard({"enabled": False}), mesh, flow({}))
        is None
    )
