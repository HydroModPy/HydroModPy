"""Grid: areas, faces, location. The grids are built by hand, row 0 at the north."""

from __future__ import annotations

import numpy as np
import pytest

from hydromodpy.errors import MeshError
from hydromodpy.grid import (
    Chain,
    FaceTable,
    Grid,
    amend,
    box_side_of_edges,
    cell_polygons,
    cell_type,
    cells_in,
    edge_between,
    edge_ids,
    faces,
    geometry,
    locate,
    neighbours,
    polygon_areas,
    polygon_rings,
    vertex_keys,
)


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


def test_geometry_of_the_regular_grid(grid):
    geo = geometry(grid)
    assert geo.padded.dtype == np.int32
    np.testing.assert_array_equal(geo.areas, np.full(6, 200.0))
    np.testing.assert_array_equal(geo.area_centroids, grid.centres)
    assert geo.edge_nodes.shape == (17, 2) and geo.edge_nodes.dtype == np.int64
    assert geo.edge_nodes[:4].tolist() == [[0, 1], [0, 4], [1, 2], [1, 5]]
    assert geo.edge_cells[:4].tolist() == [[0, -1], [0, -1], [1, -1], [0, 1]]
    keys = geo.edge_nodes[:, 0] * 12 + geo.edge_nodes[:, 1]
    assert np.all(np.diff(keys) > 0)
    assert geo.edge_length[:4].tolist() == [10.0, 20.0, 10.0, 20.0]
    assert geo.edge_midpoint[3].tolist() == [10.0, 30.0]
    assert neighbours(grid, 1).tolist() == [0, 2, 4]
    assert neighbours(grid, 0).tolist() == [1, 3]
    assert geo.adjacency_indptr.tolist() == [0, 2, 5, 7, 9, 12, 14]


def test_geometry_is_kept_on_the_grid_and_read_only(grid):
    geo = geometry(grid)
    assert geometry(grid) is geo
    with pytest.raises(ValueError, match="read-only"):
        geo.areas[0] = 1.0
    other = amend(grid, notes=("a",))
    assert other.notes == ("a",) and geometry(other) is geo
    with pytest.raises(ValueError, match="amend keeps the nodes"):
        amend(grid, cells=grid.cells)


def test_edge_ids_and_edge_between(grid):
    assert edge_ids(grid, [0, 1, 0, 5], [1, 0, 5, 0]).tolist() == [0, 0, -1, -1]
    assert edge_ids(grid, [1], [5]).tolist() == [3]
    assert edge_ids(grid, [-1, 3], [2, 99]).tolist() == [-1, -1]
    assert edge_between(grid, [0, 1, 0], [1, 0, 2]).tolist() == [3, 3, -1]
    assert edge_between(grid, [0, 4], [3, 4]).tolist() == [7, -1]


def test_box_side_of_edges(grid):
    geo = geometry(grid)
    outer = geo.edge_cells[:, 1] < 0
    side = box_side_of_edges(grid.vertices, geo.edge_nodes[:, 0], geo.edge_nodes[:, 1])
    assert (side[outer] >= 0).all() and (side[~outer] == -1).all()
    assert np.bincount(side[outer]).tolist() == [2, 2, 3, 3]


def test_cell_polygons_drop_the_degenerate_and_the_invalid():
    vertices = np.array([[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]])
    cells = np.array([[0, 1, 2, 3], [0, 1, -1, -1], [0, 2, 1, 3]])
    polygons = cell_polygons(vertices, cells)
    assert polygons[0].area == 1.0
    assert polygons[1] is None and polygons[2] is None
    assert cell_polygons(vertices, cells, keep_invalid=True)[2] is not None


def test_a_third_cell_on_one_edge_is_refused():
    vertices = np.array([[0.0, 0.0], [1.0, 0.0], [0.0, 1.0], [0.0, -1.0], [1.0, 1.0]])
    cells = np.array([[0, 1, 2], [0, 1, 3], [0, 1, 4]])
    bad = Grid(vertices=vertices, cells=cells, centres=np.zeros((3, 2)), engine="catchment")
    with pytest.raises(MeshError, match=r"HMPY.E300: edge \(0, 1\) is shared by 3 cells"):
        geometry(bad)


def test_a_cell_using_one_edge_twice_is_refused():
    vertices = np.array([[0.0, 0.0], [1.0, 0.0], [0.0, 1.0]])
    cells = np.array([[0, 1, 2, 1]])
    bad = Grid(vertices=vertices, cells=cells, centres=np.zeros((1, 2)), engine="catchment")
    with pytest.raises(MeshError, match="HMPY.E300: cell 0 uses one edge twice"):
        geometry(bad)


def test_a_repeated_corner_gives_no_face():
    vertices = np.array([[0.0, 0.0], [1.0, 0.0], [0.0, 1.0]])
    g = Grid(
        vertices=vertices,
        cells=np.array([[0, 1, 1, 2]]),
        centres=np.zeros((1, 2)),
        engine="catchment",
    )
    assert geometry(g).edge_nodes.tolist() == [[0, 1], [0, 2], [1, 2]]


def test_the_borders_east_and_south_belong_to_the_last_column_and_row(grid):
    points = [(30.0, 40.0), (30.0, 0.0), (0.0, 0.0), (0.0, 40.0), (10.0, 20.0)]
    assert locate(grid, points).tolist() == [2, 5, 3, 0, 4]
    assert locate(grid, [(np.nan, 5.0)]).tolist() == [-1]


def test_a_point_on_a_shared_edge_goes_to_the_smallest_cell_on_polygons():
    other = quads(2, 3, 10.0, 20.0, 0.0, 0.0, engine="catchment")
    assert locate(other, [(10.0, 30.0), (10.0, 20.0)]).tolist() == [0, 0]


def test_family_gathers_chains_and_both_sides_of_the_faces(grid):
    table = FaceTable(
        names=("lakes", "boundary:west"),
        family=np.array([0, 0, 1], dtype=np.int16),
        cell_a=np.array([4, 4, 0]),
        cell_b=np.array([5, 1, -1]),
        node_a=np.array([9, 6, 0]),
        node_b=np.array([10, 5, 4]),
        zone_left=np.full(3, -1, dtype=np.int32),
        zone_right=np.full(3, -1, dtype=np.int32),
    )
    g = amend(grid, faces=table, chains=(Chain("lakes", 0, np.array([2, 2, 3])),))
    assert g.family("lakes").tolist() == [1, 2, 3, 4, 5]
    assert g.family("boundary:west").tolist() == [0]
    assert g.family("rivers").size == 0


def test_vertex_keys_merge_points_within_a_millimetre():
    xy = np.array([[0.0, 0.0], [0.0004, 0.0], [0.0006, 0.0], [270.0, -6.7], [1.0, 2.0]])
    expected = [2147483648, 2147483648, 6442450944, 1159643317396948, 4297114781648]
    assert vertex_keys(xy).tolist() == expected
    with pytest.raises(MeshError, match="HMPY.E301: the local frame spans more than 2"):
        vertex_keys(np.array([[270_000.0, 6_700_000.0]]))


def test_polygon_rings_list_the_exterior_then_the_holes_and_skip_none():
    from shapely.geometry import MultiPolygon, box

    holed = box(0, 0, 10, 10).difference(box(2, 2, 3, 3))
    rings = polygon_rings(holed, None, MultiPolygon([box(20, 0, 21, 1), box(30, 0, 31, 1)]))
    assert [r.length for r in rings] == [40.0, 4.0, 4.0, 4.0]
