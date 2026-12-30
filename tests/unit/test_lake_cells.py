"""Lake cells, wall drops and the lake mask, on small quad grids.

The expected cells and overlap areas are read off the grid geometry by hand: 2 x 3 cells
of 10 m x 20 m, row 0 at the north (cell (r, c) = r * 3 + c, spanning x in [10c, 10c+10],
y in [40 - 20(r+1), 40 - 20r]).
"""

from __future__ import annotations

import numpy as np
import pytest
from hypothesis import given
from hypothesis import strategies as st
from shapely.geometry import LineString, Polygon, box

from hydromodpy.grid import Grid
from hydromodpy.model.column import Column
from hydromodpy.model.lake_bed import carve_lake_bed, regrade_column_to_bed
from hydromodpy.model.lake_cells import (
    apply_lake_mask,
    covered_cells,
    downstream_of_wall,
    lake_cells_of_lakes,
    polygon_overlap,
    resolve_occupied_layers,
)
from hydromodpy.model.lakes import LakeFootprint, LakeOptions
from hydromodpy.terrain.dem import Raster

CRS = "EPSG:2154"


def quads(nrow=2, ncol=3, dx=10.0, dy=20.0) -> Grid:
    nodes = [(i * dx, (nrow - j) * dy) for j in range(nrow + 1) for i in range(ncol + 1)]
    cells = []
    for r in range(nrow):
        for c in range(ncol):
            nw = r * (ncol + 1) + c
            cells.append([nw, nw + 1, nw + ncol + 2, nw + ncol + 1])
    vertices, cells = np.array(nodes, dtype=float), np.array(cells, dtype=np.int64)
    return Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine="regular",
        shape=(nrow, ncol),
        crs=CRS,
    )


def column_of(grid: Grid, nlay: int = 2) -> Column:
    n = grid.n_cells
    return Column(
        ground=np.full(n, 5.0),
        top=np.full(n, 5.0),
        botm=np.stack([np.full(n, -5.0), np.full(n, -10.0)])[:nlay],
        idomain=np.ones((nlay, n), dtype=np.int32),
    )


# (polygon, expected cells, expected overlap areas in m2), read off the grid geometry.
OVERLAP = [
    (box(5.0, 15.0, 45.0, 55.0), [0, 1, 2, 3, 4, 5], [100.0, 200.0, 200.0, 25.0, 50.0, 50.0]),
    (box(15.0, 25.0, 35.0, 45.0), [1, 2], [75.0, 150.0]),
]


@pytest.mark.parametrize(("polygon", "cells", "areas"), OVERLAP)
def test_polygon_overlap(polygon, cells, areas):
    got_cells, got_areas = polygon_overlap(quads(), polygon)
    assert got_cells.tolist() == cells
    assert np.array_equal(got_areas, np.asarray(areas, dtype=float))


def test_the_share_of_a_covered_cell_is_a_key():
    polygon = box(5.0, 15.0, 45.0, 55.0)
    less = covered_cells(quads(), polygon, LakeFootprint(covered_share=0.05))
    more = covered_cells(quads(), polygon, LakeFootprint(covered_share=0.95))
    assert set(more) <= {1, 2} <= set(less)
    assert less.size > more.size


def test_covered_cells():
    # Only cells 1 and 2 are covered for more than half of their 200 m2.
    assert covered_cells(quads(), box(5.0, 15.0, 45.0, 55.0)).tolist() == [1, 2]


def test_shared_cells_go_to_the_largest_overlap():
    # lacA covers cell 2 by 100 m2, lacB by 200 m2: cell 2 goes to lacB.
    cells, areas = lake_cells_of_lakes(
        quads(),
        column_of(quads()),
        {"lacA": box(0.0, 0.0, 25.0, 40.0), "lacB": box(15.0, 20.0, 35.0, 60.0)},
    )
    assert cells["lacA"] == [0, 1, 3, 4, 5]
    assert cells["lacB"] == [2]
    assert areas["lacB"][2] == 200.0


def test_enclosed_cell_is_absorbed():
    # A donut footprint: the ring cells overlap, the centre cell 4 is enclosed by them and
    # absorbed with its full 100 m2.
    grid = quads(3, 3, 10.0, 10.0)
    donut = Polygon(box(0, 0, 30, 30).exterior.coords, [box(10, 10, 20, 20).exterior.coords])
    cells, areas = lake_cells_of_lakes(grid, column_of(grid), {"lac": donut})
    assert cells["lac"] == [0, 1, 2, 3, 5, 6, 7, 8, 4]
    assert areas["lac"][4] == 100.0


def test_wall_drops_the_downstream_cells():
    # The wall runs along y = 20 from (30, 20) to (0, 0-side): with the lake on its left
    # (north), the cells south of it (0, 1, 2) are downstream and dropped.
    grid = quads(3, 3, 10.0, 10.0)
    line = LineString([(30.0, 20.0), (0.0, 20.0)])
    cells, areas = lake_cells_of_lakes(
        grid, column_of(grid), {"lac": box(0, 0, 30, 30)}, wall_lines={"lac": line}
    )
    assert cells["lac"] == [3, 4, 5, 6, 7, 8]
    assert set(areas["lac"]) == {3, 4, 5, 6, 7, 8}


def test_downstream_of_wall():
    # The line runs from (60, 20) to (0, 20), i.e. westwards; its left side is the south
    # (y < 20). Points strictly on the line are not downstream.
    line = LineString([(60.0, 20.0), (0.0, 20.0)])
    points = np.array([[30.0, 30.0], [30.0, 10.0], [30.0, 20.0]])
    assert downstream_of_wall(line, points).tolist() == [True, False, False]


def test_apply_lake_mask():
    grid = quads()
    masked = apply_lake_mask(column_of(grid), {"lac": [1, 4]}, occupied_layers=1)
    assert masked.idomain.tolist() == [[1, 0, 1, 1, 0, 1], [1, 1, 1, 1, 1, 1]]
    assert masked.idomain.dtype == np.int32


def test_resolve_occupied_layers():
    lakes = {
        "a": LakeOptions.model_validate({"bed_leakance": 1e-6, "initial_stage": 1.0}),
        "b": LakeOptions.model_validate(
            {"bed_leakance": 1e-6, "initial_stage": 1.0, "occupied_layers": 3}
        ),
    }
    assert resolve_occupied_layers(lakes) == {"a": 1, "b": 3}


def _flat_raster(value: float, shape=(4, 4)) -> Raster:
    """A raster of `value` over the whole grid extent, 10 m pixels."""
    return Raster(
        np.full(shape, value),
        (10.0, 0.0, 0.0, 0.0, -10.0, 40.0),
        None,
        None,
    )


def test_carve_puts_the_flat_bed_at_the_occupied_layer_bottom():
    # Constant bathymetry 2 m over the whole grid: every lake cell's bed is 2 m. With
    # occupied_layers = 1, top 5, botm [-5, -10], min_thickness 0.5, the re-grade puts the
    # bed at botm[0] = 2 m and re-proportions the layer below down to the base -10 m.
    grid = quads()
    column = column_of(grid)
    options = LakeOptions.model_validate(
        {
            "bed_leakance": 1e-6,
            "initial_stage": 10.0,
            "bed": {"reconcile_to_abacus": False},
        }
    )
    carved, beds = carve_lake_bed(
        column,
        grid,
        {"lac": [1]},
        {"lac": {1: 200.0}},
        {"lac": options},
        bathymetry={"lac": _flat_raster(2.0)},
        abacus={},
    )
    bed = beds["lac"]
    assert bed.bed_by_cell == {1: 2.0}
    assert bed.occupied_by_cell == {1: 1}
    assert not bed.moving_shore
    np.testing.assert_allclose(carved.top, column.top)
    np.testing.assert_allclose(carved.botm[:, 1], [2.0, -10.0])
    np.testing.assert_allclose(carved.botm[:, 0], column.botm[:, 0])
    assert np.array_equal(carved.idomain, column.idomain)


@given(bed=st.floats(-9.0, 4.5))
def test_regrade_keeps_the_bed_at_the_cap_and_the_min_thickness(bed):
    # Column top 5, bottoms [-5, -10], one occupied layer, min_thickness 0.5: the bed is
    # clamped into [base + min_thickness, top - min_thickness] = [-9.5, 4.5], lands on
    # botm[0], and both re-graded layers stay at least min_thickness thick.
    botm = regrade_column_to_bed(
        top=5.0,
        botm_col=np.array([-5.0, -10.0]),
        bed=bed,
        occupied_layers=1,
        min_thickness=0.5,
    )
    expected = float(np.clip(bed, -9.5, 4.5))
    assert botm[0] == expected
    assert botm[1] == -10.0
    tops = np.concatenate(([5.0], botm[:-1]))
    thicknesses = tops - botm
    assert np.all(thicknesses >= 0.5 - 1e-12)


def test_two_lakes_that_share_a_cell_are_said():
    lakes = {"lacA": box(0.0, 0.0, 25.0, 40.0), "lacB": box(15.0, 20.0, 35.0, 60.0)}
    with pytest.warns(UserWarning, match=r"lacA, lacB share 2 cell"):
        lake_cells_of_lakes(quads(), column_of(quads()), lakes)


@pytest.mark.parametrize(("bathymetry", "said"), [(2.0, 0), (-9.9, 1)])
def test_a_bed_moved_by_the_least_thickness_is_said(bathymetry, said, recwarn):
    grid = quads()
    bed = {"reconcile_to_abacus": False}
    lake = LakeOptions.model_validate({"bed_leakance": 1e-6, "initial_stage": 10.0, "bed": bed})
    carve_lake_bed(
        column_of(grid),
        grid,
        {"lac": [1]},
        {"lac": {1: 200.0}},
        {"lac": lake},
        bathymetry={"lac": _flat_raster(bathymetry)},
        abacus={},
    )
    assert len([w for w in recwarn if "the bed is moved" in str(w.message)]) == said
