"""Cells of a grid: sides, rivers, labels, rasters, polygons, lines, barriers, regions.

The small grid is 2 rows by 3 columns of 10 m by 20 m cells, row 0 at the north. Expected
cells of the line and raster rows are read off the grid by hand.
"""

from __future__ import annotations

import numpy as np
import pytest

from hydromodpy.errors import MeshError
from hydromodpy.grid import Chain, Grid, amend, box_side_of_edges, geometry
from hydromodpy.mesh import cells as C
from hydromodpy.mesh.families import stack_faces

CRS = "EPSG:2154"


def quads(nrow=2, ncol=3, dx=10.0, dy=20.0, **kw) -> Grid:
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
        engine=kw.pop("engine", "regular"),
        shape=(nrow, ncol),
        crs=kw.pop("crs", CRS),
        **kw,
    )


def with_sides(grid: Grid) -> Grid:
    """The grid with its four `boundary:<side>` families, as an engine would give it."""
    geo = geometry(grid)
    outer = np.flatnonzero(geo.edge_cells[:, 1] < 0)
    pairs, owner = geo.edge_nodes[outer], geo.edge_cells[outer, 0]
    side = box_side_of_edges(grid.vertices, pairs[:, 0], pairs[:, 1])
    families = []
    for index, name in enumerate(("west", "east", "south", "north")):
        on = side == index
        families.append(
            (
                f"boundary:{name}",
                {
                    "cell_a": owner[on],
                    "cell_b": np.full(int(on.sum()), -1),
                    "node_a": pairs[on, 0],
                    "node_b": pairs[on, 1],
                },
            )
        )
    return amend(grid, faces=stack_faces(families))


@pytest.fixture
def grid():
    return with_sides(quads())


# Sides and labels: the side cells are the cells with a face on the side.


SIDES = [
    ("west_side", [0, 3]),
    ("east_side", [2, 5]),
    ("south_side", [3, 4, 5]),
    ("north_side", [0, 1, 2]),
]


@pytest.mark.parametrize(("side", "cells"), SIDES)
def test_side_cells_of_a_regular_grid(grid, side, cells):
    assert C.side_cells(grid, side).tolist() == cells
    assert C.label_cells(grid, side).tolist() == cells


def test_boundary_label_and_unknown_labels(grid):
    assert C.label_cells(grid, "boundary:north").tolist() == [0, 1, 2]
    assert C.label_cells(grid, "stream").size == 0
    assert C.label_cells(grid, "nothing").size == 0


def test_side_center_offset_is_half_a_cell_on_a_regular_grid(grid):
    offsets = C.side_center_offset_m(grid)
    assert offsets.tolist() == [5.0] * 4 + [10.0] * 6


def test_generator_mesh_takes_the_cells_centred_on_the_side():
    import dataclasses

    centres = quads().centres.copy()
    centres[0, 0] = 0.0  # cell 0 gets its generator on the west side
    grid = with_sides(quads(center_kind="generator", engine="voronoi"))
    grid = dataclasses.replace(grid, centres=centres)
    assert C.side_cells(grid, "west_side").tolist() == [0]


def test_generator_mesh_falls_back_to_faces_with_a_warning():
    grid = with_sides(quads(center_kind="generator", engine="voronoi"))
    with pytest.warns(UserWarning, match="no cell of the mesh is centred on west_side"):
        assert C.side_cells(grid, "west_side").tolist() == [0, 3]


def test_stream_cells_from_chains_and_from_faces(grid):
    chain = Chain("rivers", 0, np.array([1, 4, 5], dtype=np.int64))
    assert C.stream_cells(amend(grid, chains=(chain,))).tolist() == [1, 4, 5]
    assert C.label_cells(amend(grid, chains=(chain,)), "river").tolist() == [1, 4, 5]
    rows = stack_faces(
        [
            (
                "rivers",
                {
                    "cell_a": np.array([2, 0]),
                    "cell_b": np.array([5, -1]),
                    "node_a": np.array([6, 0]),
                    "node_b": np.array([7, 1]),
                },
            )
        ]
    )
    assert C.stream_cells(amend(grid, faces=rows, chains=(chain,))).tolist() == [0, 2, 5]


def test_annotate_side_cells_adds_the_statement_and_keeps_geometry(grid):
    geometry(grid)
    noted = C.annotate_side_cells(grid, "a side head applies to the edge cells")
    assert noted.notes == ("a side head applies to the edge cells",)
    assert noted.__dict__["_geometry"] is grid.__dict__["_geometry"]


# Raster on cells: a pixel belongs to the cell whose polygon holds its centre.

# A 3 by 4 raster of 10 m by 20 m pixels, its north row off the grid.
DEM = np.arange(12, dtype=float).reshape(3, 4)
DEM[0, 0] = np.nan
TRANSFORM = (10.0, 0.0, 0.0, 0.0, -20.0, 60.0)
LABELS = [[-1, -1, -1, -1], [0, 1, 2, -1], [3, 4, 5, -1]]


def test_rasterize_cell_ids_burns_the_cell_numbers(grid):
    transform = (10.0, 0.0, 0.0, 0.0, -20.0, 40.0)
    ids = C.rasterize_cell_ids(grid, transform=transform, out_shape=(2, 3))
    assert ids.tolist() == [[0, 1, 2], [3, 4, 5]]
    assert ids.dtype == np.int32


def test_zonal_top_lowers_the_channel_cell_and_guards_spikes():
    channel = np.zeros((3, 4), dtype=bool)
    channel[1, 1] = True
    out = C.zonal_top(
        labels=np.array(LABELS),
        dem=DEM,
        transform=None,
        out_shape=(3, 4),
        centroid_top=np.full(6, 5.0),
        channel_mask=channel,
        min_pixels=1,
        bottom=np.full(6, 4.0),
        min_thickness_m=0.1,
    )
    # the hillslope cell 0 takes the median of its one pixel, clamped above bottom + thickness
    assert out.top[0] == pytest.approx(4.1)
    # the channel cell takes the min of its pixels
    assert out.top[1] == pytest.approx(5.0) and out.top[2] == pytest.approx(6.0)
    # the spike guard reverts the cells whose zonal value strays from the centre sample
    assert out.top[3:] == pytest.approx([5.0, 5.0, 5.0])
    assert out.is_channel.tolist() == [False, True, False, False, False, False]
    assert out.info["n_spike_reverted"] == 3.0
    assert out.info["n_thickness_clamped"] == 1.0
    assert out.n_pixels.tolist() == [1] * 6


def test_zonal_top_needs_a_grid_or_labels():
    with pytest.raises(MeshError, match="needs a grid or the pixel labels"):
        C.zonal_top(dem=DEM, transform=TRANSFORM, out_shape=(3, 4), centroid_top=np.zeros(6))


def test_zonal_top_of_one_pixel_cells_takes_that_pixel():
    out = C.zonal_top(
        labels=np.array(LABELS),
        dem=DEM,
        transform=None,
        out_shape=(3, 4),
        centroid_top=np.array([4.0, 5.0, 6.0, 8.0, 9.0, 10.0]),
        min_pixels=1,
    )
    np.testing.assert_allclose(out.top, [4.0, 5.0, 6.0, 8.0, 9.0, 10.0])
    assert out.used_zonal.all()


# Vector layers on cells: touch, centroid, distance.


def test_vector_cell_masks(grid):
    from shapely.geometry import LineString, box

    vertical = LineString([(15, -5), (15, 45)])
    short = LineString([(12, 28), (13, 30)])
    assert np.flatnonzero(C.vector_cell_mask(grid, [vertical], geometry_crs=CRS)).tolist() == [1, 4]
    near = C.vector_cell_mask(grid, [short], geometry_crs=CRS, distance_m=3.0)
    assert np.flatnonzero(near).tolist() == [0, 1]
    area = C.vector_cell_mask(grid, [box(0, 20, 15, 40)], geometry_crs=CRS, rule="centroid")
    assert np.flatnonzero(area).tolist() == [0]


def test_watershed_cell_mask_keeps_the_cells_whose_centre_it_covers(grid):
    from shapely.geometry import box

    # a watershed over the two northern cells: only the cells whose centre it holds are kept
    watershed = box(0, 20, 30, 40)
    assert np.flatnonzero(C.watershed_cell_mask(grid, [watershed], geometry_crs=CRS)).tolist() == [
        0,
        1,
        2,
    ]
    # a sliver that holds no centre keeps nothing, unlike the touch rule
    sliver = box(9, 20, 11, 40)
    assert C.vector_cell_mask(grid, [sliver], geometry_crs=CRS).any()
    assert not C.watershed_cell_mask(grid, [sliver], geometry_crs=CRS).any()


def test_cell_area_fraction_is_the_shared_area_over_the_cell_area(grid):
    from shapely.geometry import box

    fraction = C.cell_area_fraction(grid, [box(5, 10, 25, 30)], geometry_crs=CRS)
    assert fraction.tolist() == [0.25, 0.5, 0.25, 0.25, 0.5, 0.25]
    assert C.cell_area_fraction(grid, [box(-1, -1, 31, 41)], geometry_crs=CRS).tolist() == [1.0] * 6
    assert (
        C.cell_area_fraction(grid, [box(100, 100, 110, 110)], geometry_crs=CRS).tolist()
        == [0.0] * 6
    )


# Lines on cells: the crossed cells form a connected chain along the line.


LINES = [
    ("vertical", [(15, -5), (15, 45)], [1, 4]),
    ("diagonal", [(1, 1), (29, 39)], [1, 2, 3, 4]),
    ("through_centres", [(0, 30), (30, 30)], [0, 1, 2]),
    ("short", [(12, 28), (13, 30)], [1]),
    ("outside", [(100, 100), (110, 100)], []),
]


@pytest.mark.parametrize(("name", "xy", "cells"), LINES)
def test_line_crossing_cell_mask(grid, name, xy, cells):
    from shapely.geometry import LineString

    out = C.line_crossing_cell_mask(grid, [LineString(xy)], geometry_crs=CRS)
    assert np.flatnonzero(out.mask).tolist() == cells
    if name == "outside":
        assert out.n_outside_parts == 1


def test_the_crossed_cells_of_a_line_form_a_connected_chain(grid):
    from shapely.geometry import LineString

    out = C.line_crossing_cell_mask(grid, [LineString([(1, 1), (29, 39)])], geometry_crs=CRS)
    cells = set(np.flatnonzero(out.mask).tolist())
    geo = geometry(grid)
    linked = {tuple(p) for p in geo.edge_cells[geo.edge_cells[:, 1] >= 0].tolist()}
    # the graph of the crossed cells, joined by the faces they share, is connected
    seen = {min(cells)}
    while True:
        grown = seen | {
            b for a in seen for b in cells if (min(a, b), max(a, b)) in linked and b not in seen
        }
        if grown == seen:
            break
        seen = grown
    assert seen == cells


def test_line_crossing_refuses_a_polygon_and_honours_active(grid):
    from shapely.geometry import LineString, box

    with pytest.raises(MeshError, match="rasterizes lines, got a Polygon"):
        C.line_crossing_cell_mask(grid, [box(0, 0, 5, 5)], geometry_crs=CRS)
    line = LineString([(1, 1), (29, 39)])
    active = np.array([1, 1, 1, 0, 1, 0], dtype=bool)
    out = C.line_crossing_cell_mask(grid, [line], geometry_crs=CRS, active=active)
    assert np.flatnonzero(out.mask).tolist() == [1, 2, 4]


CROSSED = [
    ("vertical", [(15, -5), (15, 45)], [(0, 1), (3, 4)]),
    ("diagonal", [(1, 1), (29, 39)], [(1, 2), (1, 4), (3, 4)]),
    ("through_centres", [(0, 30), (30, 30)], []),
]


@pytest.mark.parametrize(("name", "xy", "pairs"), CROSSED)
def test_crossed_edges_are_the_faces_between_the_cells(grid, name, xy, pairs):
    from shapely.geometry import LineString

    edges = C.crossed_edges(grid, LineString(xy))
    assert [tuple(p) for p in geometry(grid).edge_cells[edges].tolist()] == pairs


def test_a_barrier_on_a_staircase_engine_takes_the_crossed_faces(grid):
    from shapely.geometry import LineString

    faces = C.barrier_faces_from_line(grid, LineString([(15, -5), (15, 45)]), exact_faces=False)
    assert [(f.cell_a, f.cell_b) for f in faces] == [(3, 4), (0, 1)]
    assert [f.length for f in faces] == [20.0, 20.0]
    assert [round(f.s, 6) for f in faces] == [0.3, 0.7]
    # ordered along the line, the crossing positions increase
    assert faces[0].s < faces[1].s


def test_components_and_family_regions(grid):
    geo = geometry(grid)
    cut = C.components_without(geo, np.array([0, 1, 2]), np.array([1, 2, 5]))
    assert cut.tolist() == [0, 0, 1, 0, 0, 0]
    split = C.components_without(geo, np.array([0, 1, 2, 3]), np.array([3, 4, 5, 4]))
    assert split.tolist() == [0, 0, 0, 1, 2, 2]
    assert C.family_regions(grid, "boundary:west").tolist() == [0] * 6
    assert C.family_regions(grid, "absent").tolist() == [0] * 6


def test_cutting_the_rivers_family_splits_the_grid_in_two(grid):
    rows = stack_faces(
        [
            (
                "rivers",
                {
                    "cell_a": np.array([0, 1, 2]),
                    "cell_b": np.array([3, 4, 5]),
                    "node_a": np.array([4, 5, 6]),
                    "node_b": np.array([5, 6, 7]),
                },
            )
        ]
    )
    regions = C.family_regions(amend(grid, faces=rows), "rivers")
    assert set(regions.tolist()) == {0, 1}
    assert (regions[[0, 1, 2]] == regions[0]).all() and (regions[[3, 4, 5]] == regions[3]).all()
    assert regions[0] != regions[3]


# Refusals: one row per refusal, error class and code.


REFUSALS = [
    (
        "unknown side",
        lambda g: C.side_cells(g, "up_side"),
        "HMPY.E303: unsupported side id 'up_side'",
    ),
    (
        "centroid with a distance",
        lambda g: C.vector_cell_mask(g, [], geometry_crs=CRS, rule="centroid", distance_m=1.0),
        "cannot go with rule='centroid'",
    ),
    (
        "missing geometry CRS",
        lambda g: C.vector_cell_mask(g, [], geometry_crs=None),
        "needs the geometry CRS",
    ),
    (
        "unknown rule",
        lambda g: C.vector_cell_mask(g, [], geometry_crs=CRS, rule="inside"),
        "rule must be",
    ),
]


@pytest.mark.parametrize(("name", "call", "message"), REFUSALS)
def test_refusals(grid, name, call, message):
    with pytest.raises(MeshError, match=message) as info:
        call(grid)
    assert info.value.code == "E303"
    assert "\n" not in str(info.value)


def test_no_science_import_costs_at_module_level():
    import subprocess
    import sys

    code = (
        "import sys, hydromodpy.mesh.cells, hydromodpy.mesh.quality, hydromodpy.mesh.layout, "
        "hydromodpy.mesh.families\n"
        "heavy = {'scipy', 'shapely', 'rasterio', 'pandas', 'pyproj', 'geopandas', 'xarray'}\n"
        "print(sorted(heavy & set(sys.modules)))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"
