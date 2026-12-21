"""Lake catchments on the D8 grid: the laws of the shares, on a synthetic east grid.

The grid is 6 x 6 cells of 10 m, every cell drains east (D8 code 2), the last column is a
pit. A cell belongs to the first lake its D8 path meets, so the shares are disjoint, a lake
downstream of another takes only the ground between the two, and the shares sum to the part
of the basin that drains to a lake.
"""

from __future__ import annotations

import numpy as np
import pytest
from shapely.geometry import box

from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.lakes import burn, lake_catchments

CELL = 100.0  # m2, a 10 m cell


def east_grid() -> Raster:
    """A 6 x 6 grid of 10 m cells where every cell drains east."""
    pointer = np.full((6, 6), 2, dtype="int16")
    return Raster(pointer, (10.0, 0.0, 0.0, 0.0, -10.0, 60.0), "EPSG:2154", -32768.0)


# (lakes, watershed, expected areas in m2), counted by hand on the east grid
CASES = [
    # rows 2-3, cols 0-2 drain into the lake (cols 3-4, not counted): 6 cells
    ({"a": box(30, 20, 50, 40)}, [], {"a": 6 * CELL}),
    # the second lake covers its whole row, no ground drains to it
    ({"a": box(30, 20, 50, 40), "b": box(0, 0, 60, 10)}, [], {"a": 6 * CELL, "b": 0.0}),
    # b is upstream of a: b keeps the ground before it, a only the ground between the two
    ({"a": box(40, 20, 60, 40), "b": box(10, 20, 20, 40)}, [], {"a": 4 * CELL, "b": 2 * CELL}),
    # the watershed keeps only cols 0-1, so the lake counts 4 cells
    ({"a": box(30, 20, 50, 40)}, [box(0, 0, 24, 60)], {"a": 4 * CELL}),
    # smaller than a cell: the cell it touches is the lake, with 3 upstream cells
    ({"a": box(32, 22, 35, 25)}, [], {"a": 3 * CELL}),
    # off the grid: no D8 path ends there
    ({"a": box(500, 500, 510, 510)}, [], {"a": 0.0}),
]


@pytest.mark.parametrize(("lakes", "watershed", "expected"), CASES)
def test_lake_catchments_on_the_east_grid(lakes, watershed, expected):
    assert lake_catchments(east_grid(), lakes, watershed) == expected


def test_shares_are_disjoint_and_bounded_by_the_basin():
    lakes = {"a": box(40, 20, 60, 40), "b": box(10, 20, 20, 40), "c": box(0, 50, 60, 60)}
    areas = lake_catchments(east_grid(), lakes)
    assert set(areas) == {"a", "b", "c"}
    assert areas["c"] == 0.0  # the lake covers the whole top row
    # the shares never overlap: with the 12 lake cells, the sum stays inside the basin
    assert sum(areas.values()) <= (36 - 12) * CELL


def test_no_lake_gives_no_area():
    assert lake_catchments(east_grid(), {}) == {}


def test_a_lake_downstream_takes_only_the_ground_between():
    upstream = lake_catchments(east_grid(), {"b": box(10, 20, 20, 40)})
    both = lake_catchments(east_grid(), {"a": box(40, 20, 60, 40), "b": box(10, 20, 20, 40)})
    # adding the downstream lake does not grow the upstream share
    assert both["b"] == upstream["b"]
    # and the downstream lake holds the ground between the two
    assert both["a"] == 4 * CELL


def test_burn_marks_the_touched_cells():
    from affine import Affine

    grid = east_grid()
    transform = Affine(*grid.transform)
    marked = burn([(box(30, 20, 50, 40), 1)], grid.shape, transform)
    assert marked.sum() == 4  # cols 3-4, rows 2-3
    # a footprint that holds no cell centre marks nothing until all_touched is set
    small = box(31, 21, 32, 22)
    assert burn([(small, 1)], grid.shape, transform).sum() == 0
    assert burn([(small, 1)], grid.shape, transform, all_touched=True).sum() == 1
