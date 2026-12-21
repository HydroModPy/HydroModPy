"""Grid: areas, faces, location. The grids are built by hand, row 0 at the north."""

from __future__ import annotations

import numpy as np
import pytest

from hydromodpy.grid import Grid, cell_type, cells_in, faces, locate, polygon_areas


def quads(nrow: int, ncol: int, dx: float, dy: float, x0: float, y0: float, engine="regular"):
    """Nodes by rows from the north edge, cells as [NW, NE, SE, SW]."""
    nodes = [(x0 + i * dx, y0 + (nrow - j) * dy) for j in range(nrow + 1) for i in range(ncol + 1)]
    cells = []
    for r in range(nrow):
        for c in range(ncol):
            nw = r * (ncol + 1) + c
            cells.append([nw, nw + 1, nw + ncol + 2, nw + ncol + 1])
    vertices = np.array(nodes, dtype=float)
    cells = np.array(cells, dtype=np.int64)
    return Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine=engine,
        shape=(nrow, ncol),
    )


@pytest.fixture
def grid():
    """2 rows by 3 columns, cells 10 m wide and 20 m high, lower left corner at the origin."""
    return quads(2, 3, 10.0, 20.0, 0.0, 0.0)


def test_areas_of_a_regular_grid(grid):
    assert grid.n_cells == 6
    np.testing.assert_array_equal(grid.area, np.full(6, 200.0))


def test_areas_of_a_shifted_lambert93_square_are_exact():
    g = quads(1, 1, 25.0, 25.0, 700_000.0, 6_800_000.0)
    assert g.area[0] == 625.0


def test_areas_do_not_depend_on_the_orientation():
    vertices = np.array([[0.0, 0.0], [4.0, 0.0], [4.0, 3.0], [0.0, 3.0]])
    ccw = np.array([[0, 1, 2, 3]])
    cw = np.array([[3, 2, 1, 0]])
    assert polygon_areas(vertices, ccw)[0] == 12.0
    assert polygon_areas(vertices, cw)[0] == 12.0


def test_areas_of_a_triangle_and_a_padded_row():
    vertices = np.array([[0.0, 0.0], [4.0, 0.0], [0.0, 3.0], [4.0, 3.0]])
    cells = np.array([[0, 1, 2, -1], [1, 3, 2, 0]])
    np.testing.assert_allclose(polygon_areas(vertices, cells)[:1], [6.0])


def test_faces_count_and_ownership(grid):
    cells, nodes = faces(grid)
    # 2 x 3 cells: 4 faces between columns, 3 between rows, 10 on the border.
    assert cells.shape == (17, 2) and nodes.shape == (17, 2)
    assert (cells[:, 1] >= 0).sum() == 7
    assert (cells[:, 1] < 0).sum() == 10
    assert (cells[:, 0] >= 0).all()


def test_interior_faces_join_neighbours_with_their_length_and_distance(grid):
    pairs = {tuple(sorted(p)) for p in grid.face_cells.tolist()}
    assert pairs == {(0, 1), (1, 2), (3, 4), (4, 5), (0, 3), (1, 4), (2, 5)}
    for (a, b), length, dist in zip(
        grid.face_cells.tolist(), grid.face_length, grid.face_distance, strict=True
    ):
        if abs(a - b) == 1:  # side by side: the face is 20 m high, centres 10 m apart
            assert (length, dist) == (20.0, 10.0)
        else:  # one above the other: the face is 10 m wide, centres 20 m apart
            assert (length, dist) == (10.0, 20.0)


def test_one_cell_has_no_interior_face():
    g = quads(1, 1, 1.0, 1.0, 0.0, 0.0)
    assert g.face_cells.shape == (0, 2)
    assert g.face_length.size == 0


# Cell numbers run along a row from the north west: row 0 is y in 20..40.
LOCATE = [
    ((5.0, 35.0), 0),
    ((15.0, 25.0), 1),
    ((29.0, 39.0), 2),
    ((5.0, 5.0), 3),
    ((25.0, 15.0), 5),
    ((-1.0, 10.0), -1),
    ((31.0, 10.0), -1),
    ((10.0, 41.0), -1),
    ((10.0, -0.5), -1),
]


@pytest.mark.parametrize(("point", "cell"), LOCATE)
def test_locate_on_the_structured_grid(grid, point, cell):
    assert locate(grid, [point]).tolist() == [cell]


@pytest.mark.parametrize(("point", "cell"), LOCATE)
def test_locate_through_polygons_gives_the_same_cells(point, cell):
    other = quads(2, 3, 10.0, 20.0, 0.0, 0.0, engine="catchment")
    assert locate(other, [point]).tolist() == [cell]


def test_locate_many_points_at_once(grid):
    pts = np.array([[5.0, 35.0], [25.0, 5.0], [100.0, 100.0]])
    assert locate(grid, pts).tolist() == [0, 5, -1]


def test_locate_on_a_shifted_grid():
    g = quads(2, 2, 25.0, 25.0, 700_000.0, 6_800_000.0)
    assert locate(g, [[700_030.0, 6_800_040.0], [700_010.0, 6_800_010.0]]).tolist() == [1, 2]


def test_cell_type_by_node_count(grid):
    assert cell_type(grid) == "quadrilateral"
    tri = Grid(
        vertices=np.array([[0.0, 0.0], [1.0, 0.0], [0.0, 1.0]]),
        cells=np.array([[0, 1, 2]]),
        centres=np.array([[1 / 3, 1 / 3]]),
        engine="catchment",
    )
    assert cell_type(tri) == "triangle"
    mixed = Grid(
        vertices=np.array([[0.0, 0.0], [1.0, 0.0], [0.0, 1.0], [1.0, 1.0]]),
        cells=np.array([[0, 1, 2, -1], [0, 1, 3, 2]]),
        centres=np.zeros((2, 2)),
        engine="catchment",
    )
    assert cell_type(mixed) == "polygon"


def test_family_is_empty_when_absent(grid):
    assert grid.family("rivers").size == 0


def test_cells_in_a_polygon_takes_the_centres_inside(grid):
    from shapely import box

    assert cells_in(grid, box(0.0, 20.0, 20.0, 40.0)).tolist() == [0, 1]
