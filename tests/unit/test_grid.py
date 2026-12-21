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
    edge_between,
    edge_ids,
    geometry,
    locate,
    neighbours,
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


# Areas: the shoelace formula, whatever the orientation and the origin.


@pytest.mark.parametrize(
    ("nrow", "ncol", "dx", "dy", "x0", "y0"),
    [
        (2, 3, 10.0, 20.0, 0.0, 0.0),
        (1, 1, 25.0, 25.0, 700_000.0, 6_800_000.0),
        (4, 5, 3.0, 7.0, -40.0, 12.0),
    ],
)
def test_cell_areas_sum_to_the_domain_area(nrow, ncol, dx, dy, x0, y0):
    g = quads(nrow, ncol, dx, dy, x0, y0)
    assert g.area.tolist() == [dx * dy] * (nrow * ncol)
    assert g.area.sum() == pytest.approx(nrow * ncol * dx * dy, rel=1e-12)
    geo = geometry(g)
    np.testing.assert_allclose(geo.area_centroids, g.centres, atol=1e-9)


def test_areas_do_not_depend_on_the_orientation():
    vertices = np.array([[0.0, 0.0], [4.0, 0.0], [4.0, 3.0], [0.0, 3.0]])
    one_cell = lambda ring: Grid(  # noqa: E731
        vertices=vertices, cells=ring, centres=vertices[ring].mean(axis=1), engine="catchment"
    )
    assert one_cell(np.array([[0, 1, 2, 3]])).area[0] == 12.0
    assert one_cell(np.array([[3, 2, 1, 0]])).area[0] == 12.0


def test_areas_of_a_triangle_and_a_padded_row():
    vertices = np.array([[0.0, 0.0], [4.0, 0.0], [0.0, 3.0], [4.0, 3.0]])
    cells = np.array([[0, 1, 2, -1], [1, 3, 2, 0]])
    g = Grid(
        vertices=vertices, cells=cells, centres=vertices[cells].mean(axis=1), engine="catchment"
    )
    np.testing.assert_allclose(g.area, [6.0, 12.0])


# Faces: every inner face has two cells, the table is symmetric, lengths and distances.


def test_every_inner_face_has_two_cells_and_the_table_is_symmetric(grid):
    cells, nodes = geometry(grid).edge_cells, geometry(grid).edge_nodes
    inner = cells[:, 1] >= 0
    assert (cells[inner, 0] < cells[inner, 1]).all()
    # the same pair appears once, from both directions, and edge_between finds it
    pairs = {tuple(p) for p in cells[inner].tolist()}
    assert len(pairs) == inner.sum()
    for a, b in pairs:
        assert edge_between(grid, [a], [b])[0] == edge_between(grid, [b], [a])[0]
        assert b in neighbours(grid, a) and a in neighbours(grid, b)
    assert (cells[~inner, 1] == -1).all()
    # every face is the edge joining its two nodes, with its length
    geo = geometry(grid)
    np.testing.assert_allclose(
        geo.edge_length,
        np.hypot(*(grid.vertices[geo.edge_nodes[:, 1]] - grid.vertices[geo.edge_nodes[:, 0]]).T),
    )


def test_interior_faces_join_neighbours_with_their_length_and_distance(grid):
    pairs = {tuple(sorted(p)) for p in grid.face_cells.tolist()}
    assert pairs == {(0, 1), (1, 2), (3, 4), (4, 5), (0, 3), (1, 4), (2, 5)}
    geo = geometry(grid)
    inner = np.flatnonzero(geo.edge_cells[:, 1] >= 0)
    for edge in inner:
        a, b = geo.edge_cells[edge]
        length = geo.edge_length[edge]
        distance = float(np.hypot(*(grid.centres[b] - grid.centres[a])))
        if abs(a - b) == 1:  # side by side: the face is 20 m high, centres 10 m apart
            assert (length, distance) == (20.0, 10.0)
        else:  # one above the other: the face is 10 m wide, centres 20 m apart
            assert (length, distance) == (10.0, 20.0)


def test_one_cell_has_no_interior_face():
    g = quads(1, 1, 1.0, 1.0, 0.0, 0.0)
    assert g.face_cells.shape == (0, 2)


def test_geometry_is_kept_on_the_grid_and_read_only(grid):
    geo = geometry(grid)
    assert geometry(grid) is geo
    with pytest.raises(ValueError, match="read-only"):
        geo.areas[0] = 1.0
    other = amend(grid, notes=("a",))
    assert other.notes == ("a",) and geometry(other) is geo
    with pytest.raises(ValueError, match="amend keeps the nodes"):
        amend(grid, cells=grid.cells)


def test_edge_ids_and_box_sides(grid):
    assert edge_ids(grid, [0, 1, 0, 5], [1, 0, 5, 0]).tolist() == [0, 0, -1, -1]
    assert edge_ids(grid, [1], [5]).tolist() == [3]
    assert edge_ids(grid, [-1, 3], [2, 99]).tolist() == [-1, -1]
    geo = geometry(grid)
    outer = geo.edge_cells[:, 1] < 0
    side = box_side_of_edges(grid.vertices, geo.edge_nodes[:, 0], geo.edge_nodes[:, 1])
    assert (side[outer] >= 0).all() and (side[~outer] == -1).all()
    assert np.bincount(side[outer]).tolist() == [2, 2, 3, 3]


# Location: a point is in the cell that contains it.

# Cell numbers run along a row from the north west: row 0 is y in 20..40.
LOCATE = [
    ((5.0, 35.0), 0),
    ((15.0, 25.0), 1),
    ((29.0, 39.0), 2),
    ((5.0, 5.0), 3),
    ((25.0, 15.0), 5),
    ((30.0, 40.0), 2),  # the north and east borders belong to the last row and column
    ((30.0, 0.0), 5),
    ((-1.0, 10.0), -1),
    ((31.0, 10.0), -1),
    ((10.0, 41.0), -1),
    ((10.0, -0.5), -1),
    ((np.nan, 5.0), -1),
]


@pytest.mark.parametrize(("point", "cell"), LOCATE)
def test_locate_on_the_structured_grid(grid, point, cell):
    assert locate(grid, [point]).tolist() == [cell]


@pytest.mark.parametrize(("point", "cell"), LOCATE)
def test_locate_through_polygons_gives_the_same_cells(point, cell):
    other = quads(2, 3, 10.0, 20.0, 0.0, 0.0, engine="catchment")
    assert locate(other, [point]).tolist() == [cell]


def test_a_point_on_a_shared_edge_goes_to_the_smallest_cell_on_polygons():
    other = quads(2, 3, 10.0, 20.0, 0.0, 0.0, engine="catchment")
    assert locate(other, [(10.0, 30.0), (10.0, 20.0)]).tolist() == [0, 0]


def test_locate_on_a_shifted_grid():
    g = quads(2, 2, 25.0, 25.0, 700_000.0, 6_800_000.0)
    assert locate(g, [[700_030.0, 6_800_040.0], [700_010.0, 6_800_010.0]]).tolist() == [1, 2]


# Types, families, keys, rings, polygons.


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
    xy = np.array([[0.0, 0.0], [0.0004, 0.0], [0.0006, 0.0], [1.0, 2.0]])
    keys = vertex_keys(xy)
    assert keys[0] == keys[1] != keys[2] and keys[3] != keys[0]
    with pytest.raises(MeshError, match="HMPY.E301: the local frame spans more than 2"):
        vertex_keys(np.array([[270_000.0, 6_700_000.0]]))


def test_cell_polygons_drop_the_degenerate_and_the_invalid():
    vertices = np.array([[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]])
    cells = np.array([[0, 1, 2, 3], [0, 1, -1, -1], [0, 2, 1, 3]])
    polygons = cell_polygons(vertices, cells)
    assert polygons[0].area == 1.0
    assert polygons[1] is None and polygons[2] is None
    assert cell_polygons(vertices, cells, keep_invalid=True)[2] is not None


def test_polygon_rings_list_the_exterior_then_the_holes_and_skip_none():
    from shapely.geometry import MultiPolygon, box

    holed = box(0, 0, 10, 10).difference(box(2, 2, 3, 3))
    rings = polygon_rings(holed, None, MultiPolygon([box(20, 0, 21, 1), box(30, 0, 31, 1)]))
    assert [r.length for r in rings] == [40.0, 4.0, 4.0, 4.0]


# Refusals: one row per refusal, error class and code.


REFUSALS = [
    (
        "a third cell on one edge",
        np.array([[0.0, 0.0], [1.0, 0.0], [0.0, 1.0], [0.0, -1.0], [1.0, 1.0]]),
        np.array([[0, 1, 2], [0, 1, 3], [0, 1, 4]]),
        r"HMPY.E300: edge \(0, 1\) is shared by 3 cells",
    ),
    (
        "a cell using one edge twice",
        np.array([[0.0, 0.0], [1.0, 0.0], [0.0, 1.0]]),
        np.array([[0, 1, 2, 1]]),
        "HMPY.E300: cell 0 uses one edge twice",
    ),
]


@pytest.mark.parametrize(("name", "vertices", "cells", "message"), REFUSALS)
def test_a_broken_mesh_is_refused(name, vertices, cells, message):
    bad = Grid(
        vertices=vertices, cells=cells, centres=np.zeros((len(cells), 2)), engine="catchment"
    )
    with pytest.raises(MeshError, match=message):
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
