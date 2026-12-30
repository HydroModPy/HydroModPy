"""Refusals of the network score (`runs/network.py`), one input per row.

Each row gives the exception class, its code, and the words the refusal says. The options
refusals raise pydantic `ValidationError` at the build of `NetworkOptions`; the geometry
refusals raise `TerrainError` with their code from `prepare_network` or `score_release`.
"""

from __future__ import annotations

from dataclasses import replace

import geopandas as gpd
import numpy as np
import pytest
from pydantic import ValidationError
from shapely.geometry import LineString, box

from hydromodpy.errors import TerrainError
from hydromodpy.grid import Grid
from hydromodpy.runs.network import NetworkGround, prepare_network, score_release
from hydromodpy.runs.network_options import NetworkOptions
from tests.scenarios.test_network_score import _ground, _hillslope, _monthly_bounds_2001, _release


def _ground_with_catchment(polygon) -> NetworkGround:
    return replace(_ground(_hillslope()), catchment=polygon)


def _lines(*parts, crs="EPSG:2154") -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame(
        {"FID": list(range(1, len(parts) + 1))},
        geometry=[LineString(part) for part in parts],
        crs=crs,
    )


EAST = _lines([(36.0, 5.0), (44.0, 5.0)])  # inside the mesh, on cells 2 and 3


def test_no_line_inside_the_catchment_is_refused():
    """Lines that the cut to the catchment removes entirely leave no map to draw."""
    west = box(0.0, 0.0, 25.0, 10.0)  # the western part of the hillslope only
    far_east = _lines([(46.0, 5.0), (54.0, 5.0)])
    with pytest.raises(TerrainError, match="E1002.*no line inside the catchment"):
        prepare_network(_ground_with_catchment(west), far_east, NetworkOptions())


def test_an_empty_map_is_refused():
    """An empty GeoDataFrame draws no cell."""
    empty = _lines()
    with pytest.raises(TerrainError, match="E1002.*lands on no active cell"):
        prepare_network(_ground(_hillslope()), empty, NetworkOptions())


def test_a_mask_of_no_cell_is_refused():
    with pytest.raises(TerrainError, match="E1002.*lands on no active cell"):
        prepare_network(_ground(_hillslope()), np.zeros(5, dtype=bool), NetworkOptions())


def test_the_catchment_veto_is_refused():
    """A polygon of 250 m2 against a scored catchment of 500 m2 is a 100% mismatch."""
    west = box(0.0, 0.0, 25.0, 10.0)
    with pytest.raises(TerrainError, match="E1002.*differs from the delineated polygon"):
        prepare_network(_ground_with_catchment(west), _mask((4,)), NetworkOptions())


def test_the_catchment_veto_can_be_lifted():
    west = box(0.0, 0.0, 25.0, 10.0)
    prepared = prepare_network(
        _ground_with_catchment(west), _mask((4,)), NetworkOptions(max_catchment_mismatch=False)
    )
    assert prepared.geometry.outlet == 4


def test_a_period_with_no_complete_year_is_refused():
    """Three months of 2001 hold no complete calendar year, so no maximal extent exists."""
    from hydromodpy.time import axis

    quarter = axis("2001-01-01", "2001-03-31", "1 month")
    ends = quarter.ends.astype("datetime64[s]").astype(np.int64)
    starts = np.concatenate([[quarter.start.astype("datetime64[s]").astype(np.int64)], ends[:-1]])
    bounds = np.column_stack([starts, ends])
    prepared = prepare_network(
        _ground(_hillslope()), _mask((3, 4)), NetworkOptions(state="maximal", visible_flow="0 L/s")
    )
    with pytest.raises(TerrainError, match="E1002.*complete calendar years"):
        score_release(prepared, _release(n_times=3), bounds)


def test_heads_keys_without_the_heads_rule_are_refused():
    with pytest.raises(ValidationError, match='heads_radius needs drawn_by = "heads"'):
        NetworkOptions(drawn_by="crossing", heads_radius="200 m")
    with pytest.raises(ValidationError, match='heads_min_area needs drawn_by = "heads"'):
        NetworkOptions(drawn_by="touch", heads_min_area="0.05 km2")


def test_the_heads_rule_needs_lines_not_a_mask():
    with pytest.raises(TerrainError, match="E1003.*GeoDataFrame of lines"):
        prepare_network(_ground(_hillslope()), _mask((3, 4)), NetworkOptions(drawn_by="heads"))


def test_the_heads_rule_draws_the_map_from_its_free_ends():
    """A line whose free ends land on cells 2 and 3 is traced down to the outlet 4."""
    prepared = prepare_network(
        _ground(_hillslope()), EAST, NetworkOptions(drawn_by="heads", heads_min_area="0.0001 km2")
    )
    traced = prepared.geometry.observed
    assert traced[2] and traced[3] and traced[4]  # cell 2 down to the outlet 4
    assert not traced[0] and not traced[1]


HEADS = {"drawn_by": "heads", "heads_min_area": "0.0001 km2"}


def test_the_foot_of_a_dam_is_a_head_of_the_map():
    """The stream under a dam has no free end, so its first cell is given by the descent."""
    ground = replace(_ground(_hillslope()), dam_foot=np.array([1]))
    prepared = prepare_network(ground, EAST, NetworkOptions(**HEADS))
    assert prepared.geometry.observed.tolist() == [False, True, True, True, True]
    assert score_release(prepared, _release(), None).components["n_forced_heads"] == 1.0


def test_a_head_that_lands_nowhere_is_said_and_counted():
    """Both ends of the west line drain 300 m2 and are lost, so only the east one is drawn."""
    two = _lines([(18.0, 5.0), (22.0, 5.0)], [(36.0, 5.0), (44.0, 5.0)])
    options = NetworkOptions(drawn_by="heads", heads_min_area="0.00035 km2", heads_radius="6 m")
    prepared = prepare_network(_ground(_hillslope()), two, options)
    assert prepared.geometry.observed.tolist() == [False, False, True, True, True]
    assert any("landed on no cell draining at least 0.00035 km2" in t for t in prepared.verdict)
    assert score_release(prepared, _release(), None).components["n_heads_lost"] == 2.0


def _mask(cells) -> np.ndarray:
    mask = np.zeros(5, dtype=bool)
    mask[list(cells)] = True
    return mask


def test_a_mapped_line_off_the_mesh_is_in_the_verdict():
    """The catchment goes 20 m past the last cell, and one line is drawn there."""
    wide = _ground_with_catchment(box(0.0, 0.0, 70.0, 10.0))
    options = NetworkOptions(max_catchment_mismatch=False)
    both = _lines([(36.0, 5.0), (44.0, 5.0)], [(62.0, 5.0), (66.0, 5.0)])
    assert any("1 line(s) of the map" in s for s in prepare_network(wide, both, options).verdict)
    assert not any("line(s) of the map" in s for s in prepare_network(wide, EAST, options).verdict)
