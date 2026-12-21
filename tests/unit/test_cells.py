"""Cells of a grid: sides, rivers, points, rasters, polygons, lines, barriers, regions.

The small grid is 2 rows by 3 columns of 10 m by 20 m cells, row 0 at the north. Expected
values of the line, zonal and mask rows come from the v2 functions run on the same arrays.
The lake_island oracle mesh (477 triangles) gives the rows on an unstructured mesh.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.errors import MeshError
from hydromodpy.grid import Chain, Grid, amend, box_side_of_edges, geometry
from hydromodpy.mesh import cells as C
from hydromodpy.mesh.families import stack_faces

CRS = "EPSG:2154"
ORACLE = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle/cases/projects"
)
LAKE = ORACLE / "lake_island" / "a6_lake_and_wall"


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


def test_unknown_side_is_refused(grid):
    with pytest.raises(MeshError, match="HMPY.E303: unsupported side id 'up_side'"):
        C.side_cells(grid, "up_side")


def test_side_center_offset_is_half_a_cell_on_a_regular_grid(grid):
    offsets = C.side_center_offset_m(grid)
    assert offsets.tolist() == [5.0] * 4 + [10.0] * 6


def test_generator_mesh_takes_the_cells_centred_on_the_side():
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


POINTS = [(5.0, 35.0), (30.0, 40.0), (31.0, 10.0), (-4.0, 30.0), (15.0, -3.0)]


def test_locate_nearest_takes_the_nearest_centre_outside(grid):
    assert C.locate_nearest(grid, POINTS).tolist() == [0, 2, 5, 0, 4]


def test_locate_near_refuses_what_is_farther_than_one_cell():
    grid = quads()
    xy = [(5.0, 35.0), (31.0, 10.0), (500.0, 500.0)]
    with pytest.warns(UserWarning, match=r"point \(500.00, 500.00\) lies"):
        assert C.locate_near(grid, xy).tolist() == [0, 5, -1]


# A 4 by 3 raster of 10 m by 20 m pixels whose north row lies off the grid.
DEM = np.arange(12, dtype=float).reshape(3, 4)
DEM[0, 0] = np.nan
TRANSFORM = (10.0, 0.0, 0.0, 0.0, -20.0, 60.0)
LABELS = [[-1, -1, -1, -1], [0, 1, 2, -1], [3, 4, 5, -1]]


def test_regular_grid_cell_ids():
    ids = C.regular_grid_cell_ids(
        dem_transform=TRANSFORM, dem_shape=(3, 4), grid_bounds=(0, 30, 0, 40), grid_shape=(2, 3)
    )
    assert ids.tolist() == LABELS
    assert ids.dtype == np.int32


@pytest.mark.parametrize("stat", ["mean", "median", "min", "max", "p10", "p25"])
def test_grouped_reduce_of_one_pixel_cells(stat):
    out = C.grouped_reduce(np.array(LABELS), DEM, n_cells=6, stat=stat)
    assert out.tolist() == [4.0, 5.0, 6.0, 8.0, 9.0, 10.0]


def test_grouped_reduce_leaves_an_empty_cell_nan_and_refuses_an_unknown_stat():
    assert np.isnan(C.grouped_reduce(np.array(LABELS), DEM, n_cells=7, stat="mean")[6])
    with pytest.raises(MeshError, match="unsupported zonal stat 'mode'"):
        C.grouped_reduce(np.array(LABELS), DEM, n_cells=6, stat="mode")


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
    )
    np.testing.assert_allclose(out.top, [4.1, 5.0, 6.0, 5.0, 5.0, 5.0], atol=1e-12)
    assert out.n_pixels.tolist() == [1] * 6
    assert out.is_channel.tolist() == [False, True, False, False, False, False]
    assert out.used_zonal.tolist() == [True, True, True, False, False, False]
    assert out.info["n_spike_reverted"] == 3.0
    assert out.info["n_thickness_clamped"] == 1.0
    assert out.info["n_lowered"] == 1.0
    assert out.info["max_lowered_m"] == pytest.approx(0.9)


def test_zonal_top_needs_a_grid_or_labels():
    with pytest.raises(MeshError, match="needs a grid or the pixel labels"):
        C.zonal_top(dem=DEM, transform=TRANSFORM, out_shape=(3, 4), centroid_top=np.zeros(6))


def test_rasterize_cell_ids_burns_the_cell_numbers(grid):
    transform = (10.0, 0.0, 0.0, 0.0, -20.0, 40.0)
    ids = C.rasterize_cell_ids(grid, transform=transform, out_shape=(2, 3))
    assert ids.tolist() == [[0, 1, 2], [3, 4, 5]]
    assert ids.dtype == np.int32


def test_vector_cell_masks(grid):
    from shapely.geometry import LineString, box

    vertical = LineString([(15, -5), (15, 45)])
    short = LineString([(12, 28), (13, 30)])
    assert np.flatnonzero(C.vector_cell_mask(grid, [vertical], geometry_crs=CRS)).tolist() == [1, 4]
    near = C.vector_cell_mask(grid, [short], geometry_crs=CRS, distance_m=3.0)
    assert np.flatnonzero(near).tolist() == [0, 1]
    area = C.vector_cell_mask(grid, [box(0, 20, 15, 40)], geometry_crs=CRS, rule="centroid")
    assert np.flatnonzero(area).tolist() == [0]


def test_vector_cell_mask_refusals(grid):
    from shapely.geometry import box

    with pytest.raises(MeshError, match="cannot go with rule='centroid'"):
        C.vector_cell_mask(grid, [box(0, 0, 1, 1)], geometry_crs=CRS, rule="centroid", distance_m=1)
    with pytest.raises(MeshError, match="needs the geometry CRS"):
        C.vector_cell_mask(grid, [box(0, 0, 1, 1)], geometry_crs=None)
    with pytest.raises(MeshError, match="rule must be"):
        C.vector_cell_mask(grid, [box(0, 0, 1, 1)], geometry_crs=CRS, rule="inside")


def test_vector_cell_mask_reprojects_to_the_grid_crs():
    from pyproj import Transformer
    from shapely.geometry import box
    from shapely.ops import transform

    grid = quads(crs=CRS)
    shifted = dataclasses.replace(grid, vertices=grid.vertices + [700_000.0, 6_600_000.0])
    shifted = dataclasses.replace(shifted, centres=shifted.centres + [700_000.0, 6_600_000.0])
    wgs = Transformer.from_crs(CRS, "EPSG:4326", always_xy=True).transform
    cell0 = transform(wgs, box(700_000.0, 6_600_020.0, 700_010.0, 6_600_040.0))
    mask = C.vector_cell_mask(shifted, [cell0.buffer(-1e-7)], geometry_crs="EPSG:4326")
    assert np.flatnonzero(mask).tolist() == [0]


def test_cell_area_fraction_of_a_box_over_four_cells(grid):
    from shapely.geometry import box

    fraction = C.cell_area_fraction(grid, [box(5, 10, 25, 30)], geometry_crs=CRS)
    assert fraction.tolist() == [0.25, 0.5, 0.25, 0.25, 0.5, 0.25]
    assert C.cell_area_fraction(grid, [box(-1, -1, 31, 41)], geometry_crs=CRS).tolist() == [1.0] * 6


LINES = [
    ("vertical", [(15, -5), (15, 45)], [1, 4], 0, 0),
    ("diagonal", [(1, 1), (29, 39)], [1, 2, 3, 4], 0, 0),
    ("through_centres", [(0, 30), (30, 30)], [0, 1, 2], 0, 0),
    ("short", [(12, 28), (13, 30)], [1], 0, 0),
    ("outside", [(100, 100), (110, 100)], [], 0, 1),
]


@pytest.mark.parametrize(("name", "xy", "cells", "fallback", "outside"), LINES)
def test_line_crossing_cell_mask(grid, name, xy, cells, fallback, outside):
    from shapely.geometry import LineString

    out = C.line_crossing_cell_mask(grid, [LineString(xy)], geometry_crs=CRS)
    assert np.flatnonzero(out.mask).tolist() == cells
    assert (out.n_fallback_parts, out.n_outside_parts) == (fallback, outside)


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


def test_components_and_family_regions(grid):
    geo = geometry(grid)
    cut = C.components_without(geo, np.array([0, 1, 2]), np.array([1, 2, 5]))
    assert cut.tolist() == [0, 0, 1, 0, 0, 0]
    split = C.components_without(geo, np.array([0, 1, 2, 3]), np.array([3, 4, 5, 4]))
    assert split.tolist() == [0, 0, 0, 1, 2, 2]
    assert C.family_regions(grid, "boundary:west").tolist() == [0] * 6
    assert C.family_regions(grid, "absent").tolist() == [0] * 6


@pytest.fixture(scope="module")
def lake():
    """The lake_island oracle mesh with its barrier, lake and side families."""
    import pandas as pd

    from hydromodpy.grid import FaceTable

    if not (LAKE / "mesh.npz").exists():
        pytest.skip("oracle snapshot of lake_island is missing")
    m = np.load(LAKE / "mesh.npz")
    names = tuple(
        dict.fromkeys(pd.read_parquet(LAKE / "tables" / "mesh_face_families.parquet").family)
    )
    table = FaceTable(
        names,
        *(
            m[f"faces/{k}"]
            for k in ("family", "cell_a", "cell_b", "node_a", "node_b", "zone_left", "zone_right")
        ),
    )
    return Grid(
        vertices=m["vertices"],
        cells=m["connectivity"],
        centres=m["centers"],
        engine="triangle",
        crs=CRS,
        center_kind="vertex_mean",
        faces=table,
    )


LAKE_SIDES = {
    "west_side": (7, 2066),
    "east_side": (8, 1425),
    "south_side": (7, 1294),
    "north_side": (7, 1787),
}


@pytest.mark.parametrize(("side", "expected"), LAKE_SIDES.items())
def test_lake_side_cells(lake, side, expected):
    cells = C.side_cells(lake, side)
    assert (cells.size, int(cells.sum())) == expected


def test_lake_side_offset_and_regions(lake):
    offsets = C.side_center_offset_m(lake)
    assert offsets.size == 29
    assert float(np.median(offsets)) == pytest.approx(20.170654930608748, rel=1e-12)
    assert np.bincount(C.family_regions(lake, "lakes")).tolist() == [453, 24]
    assert C.family_regions(lake, "barriers").max() == 0


def test_lake_barrier_follows_the_family_faces_where_the_mesh_does(lake):
    import shapely
    from shapely.geometry import LineString

    rows = lake.faces.family == lake.faces.names.index("barriers")
    v = lake.vertices
    segments = [
        LineString(v[[a, b]]) for a, b in zip(lake.faces.node_a[rows], lake.faces.node_b[rows])
    ]
    merged = shapely.line_merge(shapely.union_all(segments))
    wall = max(getattr(merged, "geoms", [merged]), key=lambda g: g.length)
    half = LineString(list(wall.coords)[: len(wall.coords) // 2 + 1])
    for line, n_faces, edge_sum in ((wall, 7, 531), (half, 5, 354)):
        edges = C.barrier_edges(lake, line, exact_faces=True)
        assert (edges.size, int(edges.sum())) == (n_faces, edge_sum)
    faces = C.barrier_faces_from_line(lake, wall, exact_faces=True)
    assert len(faces) == 7
    assert sum(f.length for f in faces) == pytest.approx(220.0)
    assert faces[0].s == pytest.approx(0.071163, abs=1e-6)


def test_lake_line_masks(lake):
    from shapely.geometry import LineString

    lo, hi = lake.vertices.min(0), lake.vertices.max(0)
    w = hi - lo
    line = LineString(
        [
            (lo[0] + 0.1 * w[0], lo[1] + 0.2 * w[1]),
            (lo[0] + 0.55 * w[0], lo[1] + 0.7 * w[1]),
            (hi[0] - 0.1 * w[0], lo[1] + 0.5 * w[1]),
        ]
    )
    assert int(C.vector_cell_mask(lake, [line], geometry_crs=CRS).sum()) == 49
    assert (
        int(C.vector_cell_mask(lake, [line], geometry_crs=CRS, distance_m=0.07 * w[0]).sum()) == 190
    )
    assert int(C.line_crossing_cell_mask(lake, [line], geometry_crs=CRS).mask.sum()) == 22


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
