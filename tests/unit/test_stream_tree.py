"""The river network as a tree: order, links, pruning and lines on a tree drawn by hand."""

from __future__ import annotations

import numpy as np
import pytest

from hydromodpy.terrain import stream_tree as tree
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.engine import NODATA

TRANSFORM = (10.0, 0.0, 0.0, 0.0, -10.0, 60.0)

# Two streams of order 1 meet and make an order 2. A third of order 1 joins it further down.
# The river leaves by the last column, where the pointer is 0.
POINTER = [
    [4, 0, 16, 0, 0, 0],
    [0, 4, 0, 0, 16, 0],
    [0, 0, 2, 2, 2, 0],
    [0, 0, 0, 0, 0, 0],
]
STREAMS = [
    [1, 0, 0, 0, 0, 0],
    [0, 1, 0, 1, 0, 0],
    [0, 0, 1, 1, 1, 1],
    [0, 0, 0, 0, 0, 0],
]
SOUTH = 8


def rasters() -> tuple[Raster, Raster]:
    pointer = np.array(POINTER, dtype=np.int16)
    streams = np.array(STREAMS, dtype=np.int16)
    streams[0, 2] = 0
    streams[1, 2], pointer[1, 2] = 1, SOUTH  # the second headwater, just north of the junction
    pointer[1, 3] = 4  # the third joins at (2, 4)
    return (
        Raster(pointer, TRANSFORM, "EPSG:2154", float(NODATA)),
        Raster(streams, TRANSFORM, "EPSG:2154", float(NODATA)),
    )


def test_the_order_rises_only_where_two_equal_orders_meet():
    order = tree.strahler_order(*rasters()).values
    assert order[0, 0] == order[1, 1] == order[1, 2] == order[1, 3] == 1
    assert order[2].tolist() == [0, 0, 2, 2, 2, 2]  # not 3 where the order 1 joins


def test_the_order_does_not_rise_where_the_river_leaves_the_dem():
    pointer = Raster(np.array([[2, 2, 0]], dtype=np.int16), TRANSFORM, None, float(NODATA))
    streams = Raster(np.ones((1, 3), dtype=np.int16), TRANSFORM, None, float(NODATA))
    assert tree.strahler_order(pointer, streams).values.tolist() == [[1, 1, 1]]


def test_a_link_runs_from_one_junction_to_the_next():
    links = tree.stream_links(*rasters()).values
    assert links[0, 0] == links[1, 1]
    assert links[2, 2] == links[2, 3] and links[2, 4] == links[2, 5]
    assert len({links[0, 0], links[1, 2], links[1, 3], links[2, 2], links[2, 4]}) == 5


@pytest.mark.parametrize(
    ("min_length", "gone"),
    [
        (9.0, []),
        (10.0, [(1, 2)]),  # one cell south: 10 m, and a stream of just that length goes
        (15.0, [(1, 2), (1, 3)]),  # one diagonal: 14.1 m
    ],
)
def test_the_short_headwater_streams_are_pruned(min_length, gone):
    pointer, streams = rasters()
    kept = tree.remove_short_streams(pointer, streams, min_length).values
    assert [tuple(at) for at in np.argwhere(kept != streams.values)] == gone


@pytest.mark.parametrize(("all_vertices", "points"), [(False, 2), (True, 3)])
def test_a_line_joins_the_centres_and_keeps_its_bends(all_vertices, points):
    lines = tree.streams_to_lines(*reversed(rasters()), all_vertices).geometry
    assert len(lines) == 5
    first = next(line for line in lines if line.coords[0] == (5.0, 55.0))
    assert len(first.coords) == points
    assert first.coords[-1] == (25.0, 35.0)
    assert sum(line.length for line in lines) == pytest.approx(3 * 200**0.5 + 10.0 + 30.0)


def test_a_dem_with_no_stream_gives_an_empty_network():
    pointer, streams = rasters()
    dry = Raster(np.zeros_like(streams.values), TRANSFORM, "EPSG:2154", float(NODATA))
    assert len(tree.streams_to_lines(dry, pointer, False)) == 0
    assert tree.strahler_order(pointer, dry).values.max() == 0
