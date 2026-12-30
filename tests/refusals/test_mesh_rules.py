"""Rules that read [mesh] beside [model] or [site], one input per row."""

from __future__ import annotations

import pytest

from hydromodpy.mesh import MeshOptions
from hydromodpy.model import ModelOptions
from hydromodpy.model.recharge_options import refuse_a_point_method_under_a_lumped_mesh
from hydromodpy.model.streams import (
    refuse_a_river_mesh_without_a_threshold,
    refuse_a_size_by_order_without_orders,
)
from hydromodpy.model.wells import refuse_a_cell_address_on_an_irregular_mesh
from hydromodpy.terrain.site import SiteOptions
from hydromodpy.terrain.streams import Streams

CELL_WELL = {"w1": {"cell": [1, 1], "rate": -1.0e-4}}


def model(**sections) -> ModelOptions:
    return ModelOptions.model_validate(sections)


def standard() -> SiteOptions:
    # No [site.streams]: the rule asks for a threshold the site does not give.
    return SiteOptions.model_construct()


@pytest.mark.parametrize(
    ("mesh", "interpolation", "words"),
    [
        ({"engine": "catchment"}, "nearest", "one cell"),
        ({"engine": "catchment"}, "idw", '"area"'),
    ],
)
def test_a_point_method_under_a_lumped_mesh_is_refused(mesh, interpolation, words):
    found = refuse_a_point_method_under_a_lumped_mesh(
        model(recharge={"interpolation": interpolation, "value": "0.8 mm/day"}),
        MeshOptions.model_validate(mesh),
    )
    assert found is not None and words in found


@pytest.mark.parametrize(
    ("mesh", "recharge"),
    [
        ({"engine": "catchment"}, {"value": "0.8 mm/day"}),
        ({"engine": "catchment"}, {"interpolation": "area", "value": "0.8 mm/day"}),
        ({"engine": "regular"}, {"interpolation": "idw", "value": "0.8 mm/day"}),
    ],
)
def test_the_default_or_area_or_a_cell_mesh_passes(mesh, recharge):
    found = refuse_a_point_method_under_a_lumped_mesh(
        model(recharge=recharge), MeshOptions.model_validate(mesh)
    )
    assert found is None


def test_a_cell_address_on_a_voronoi_mesh_is_refused():
    found = refuse_a_cell_address_on_an_irregular_mesh(
        model(wells=CELL_WELL), MeshOptions.model_validate({"engine": "voronoi"})
    )
    assert found is not None
    assert "model.wells.w1.cell" in found and "'voronoi'" in found


def test_a_cell_address_on_a_regular_mesh_passes():
    found = refuse_a_cell_address_on_an_irregular_mesh(
        model(wells=CELL_WELL), MeshOptions.model_validate({"engine": "regular"})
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
                "zones": [{"above_stream": 2.0, "cell_size": 50.0}],
            },
            "[[mesh.zones]] above_stream",
        ),
    ],
)
def test_a_river_mesh_without_a_threshold_is_refused(mesh, needed_by):
    found = refuse_a_river_mesh_without_a_threshold(
        standard(), MeshOptions.model_validate(mesh), model()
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
        standard(), MeshOptions.model_validate(mesh), model()
    )
    assert found is None


@pytest.mark.parametrize(
    ("order", "mesh", "stream", "named"),
    [
        (False, {"by_order": {1: 10.0}}, {}, "mesh.rivers.by_order"),
        (False, 10.0, {"width": {"by_order": {1: 1.0}}}, "model.streams.brook.width.by_order"),
        (
            False,
            10.0,
            {"bed_incision": {"by_order": {1: 0.3}}},
            "model.streams.brook.bed_incision.by_order",
        ),
        (False, 10.0, {}, None),
        (True, {"by_order": {1: 10.0}}, {"width": {"by_order": {1: 1.0}}}, None),
    ],
)
def test_a_size_by_order_needs_the_orders(order, mesh, stream, named):
    found = refuse_a_size_by_order_without_orders(
        SiteOptions.model_construct(streams=Streams(threshold="1 km2", order=order)),
        MeshOptions.model_validate({"engine": "voronoi", "cell_size": 50.0, "rivers": mesh}),
        model(streams={"brook": stream}),
    )
    assert found is None if named is None else found.startswith(named)
