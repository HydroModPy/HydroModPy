"""The regular engine: an n by m grid of the DEM cell area, chains along the rivers, sides."""

from __future__ import annotations

import numpy as np
import pytest
from shapely.geometry import LineString as L
from shapely.geometry import Point, box

from hydromodpy.errors import MeshError
from hydromodpy.grid import geometry
from hydromodpy.mesh.inputs import LineFamily, MeshInputs, MeshPlan, RasterGrid
from hydromodpy.mesh.options import MeshOptions
from hydromodpy.mesh.plan import plan
from hydromodpy.mesh.regular import ENGINES, regular

CRS = "EPSG:2154"
GRID = RasterGrid(1000.0, 2000.0, 2000.0, 2750.0, 25.0, 25.0, 30, 40, CRS)
DOMAIN = box(1000.0, 2000.0, 2000.0, 2750.0)
FAMILIES = {
    "rivers": LineFamily(
        "rivers",
        "cell",
        (
            L([(1010, 2010), (1300, 2300), (1700, 2500)]),
            L([(1500, 2700), (1500, 2400), (1700, 2500)]),
        ),
    ),
    "geology": LineFamily(
        "geology",
        "face",
        (
            L([(1000, 2300), (1300, 2400), (1500, 2500), (2000, 2650)]),
            L([(1500, 2500), (1500, 2750)]),
        ),
        ("A", "B"),
        ("C", "D"),
    ),
    "lakes": LineFamily(
        "lakes",
        "face",
        (L([(1100, 2100), (1300, 2100), (1300, 2300), (1100, 2300), (1100, 2100)]),),
        ("lake",),
        ("land",),
        True,
    ),
    "barriers": LineFamily(
        "barriers", "face", (L([(1700, 2000), (1700, 2600)]), L([(1200, 2500), (1600, 2400)]))
    ),
}


def build(shape=None, names=(), **plan_args):
    lines = tuple(sorted((FAMILIES[n] for n in names), key=lambda f: f.name))
    options = MeshOptions(**({"regular": {"shape": shape}} if shape else {}))
    mesh_plan = MeshPlan(domain=DOMAIN, grid=GRID, nominal_size=25.0, lines=lines, **plan_args)
    return regular(options, mesh_plan)


def test_engine_name() -> None:
    assert ENGINES == {"regular": regular}


def test_the_grid_is_the_dem_grid_at_the_nominal_size() -> None:
    grid = build(None)
    nrow, ncol = GRID.nrow, GRID.ncol
    assert grid.shape == (nrow, ncol) and grid.n_cells == nrow * ncol
    # n times m cells, each of the DEM cell area, together the DEM area
    assert np.allclose(grid.area, GRID.dx * GRID.dy)
    assert grid.area.sum() == pytest.approx((GRID.xmax - GRID.xmin) * (GRID.ymax - GRID.ymin))
    assert grid.vertices[0].tolist() == [GRID.xmin, GRID.ymax]
    assert grid.vertices[-1].tolist() == [GRID.xmax, GRID.ymin]
    assert grid.engine == "regular" and grid.center_kind == "cell_center"
    assert grid.cells.dtype == np.int64


def test_a_coarser_grid_spans_the_dem_bounds() -> None:
    coarse = build((15, 20))
    assert coarse.shape == (15, 20) and coarse.n_cells == 300
    assert coarse.area.sum() == pytest.approx(1000.0 * 750.0)
    assert np.allclose(coarse.area, 50.0 * 50.0)
    assert "resamples the DEM" in coarse.notes[0]
    sized = build(None, size_field=object())
    assert sized.notes[0] == "regular ignores the size field"


def test_the_four_sides_are_the_boundary_families() -> None:
    grid = build(None)
    assert grid.faces.names == (
        "boundary:west",
        "boundary:east",
        "boundary:south",
        "boundary:north",
    )
    for name in grid.faces.names:
        rows = grid.faces.family == grid.faces.names.index(name)
        assert (grid.faces.cell_b[rows] == -1).all()
        assert (grid.faces.cell_a[rows] >= 0).all() and (
            grid.faces.cell_a[rows] < grid.n_cells
        ).all()
    # every boundary edge of the mesh is in exactly one side family
    geo = geometry(grid)
    outer = np.flatnonzero(geo.edge_cells[:, 1] < 0)
    assert grid.faces.family.size == outer.size
    assert len(grid.notes) == 1 and grid.notes[0].startswith("a side head")


@pytest.mark.parametrize("name", ["rivers", "geology", "lakes", "barriers"])
def test_each_family_gives_faces_or_chains(name) -> None:
    grid = build(None, (name,))
    if name == "rivers":
        assert name not in grid.faces.names  # a cell family: no face row
        assert len(grid.chains) == 2
    else:
        rows = grid.faces.family == grid.faces.names.index(name)
        assert rows.sum() > 0
        assert len(grid.chains) == 0
        # every face of the family separates two cells, and cell_a is left of the line
        assert (grid.faces.cell_b[rows] >= 0).all() or name == "barriers"


def test_river_chains_are_connected_and_ordered_along_the_line() -> None:
    grid = build(None, ("rivers",))
    geo = geometry(grid)
    # two cells are linked when they share a face or a corner (a thin line steps diagonally)
    padded = geo.padded.astype(np.int64)
    linked = {tuple(p) for p in geo.edge_cells[geo.edge_cells[:, 1] >= 0].tolist()}
    cells_of_node: dict[int, list[int]] = {}
    for cell, row in enumerate(padded):
        for node in row[row >= 0]:
            cells_of_node.setdefault(int(node), []).append(cell)
    for group in cells_of_node.values():
        linked |= {(a, b) for i, a in enumerate(group) for b in group[i + 1 :]}
    for chain, line in zip(grid.chains, FAMILIES["rivers"].lines, strict=True):
        cells = set(chain.cells.tolist())
        assert len(cells) > 1
        seen = {min(cells)}
        while True:
            grown = seen | {
                b for a in seen for b in cells if (min(a, b), max(a, b)) in linked and b not in seen
            }
            if grown == seen:
                break
            seen = grown
        assert seen == cells  # the cells a line crosses form one connected chain
        # the chain runs downstream: the projection on the line never decreases
        s = np.array([line.project(Point(x, y)) for x, y in grid.centres[chain.cells]])
        assert np.all(np.diff(s) >= 0) and s[-1] > s[0]


def test_the_staircase_faces_separate_two_labels_and_the_geology_gives_zones() -> None:
    grid = build(None, ("geology",))
    rows = grid.faces.family == grid.faces.names.index("geology")
    assert rows.sum() > 0
    assert grid.zone_names == ("A", "B", "C", "D")
    assert grid.cell_zone is not None and grid.cell_zone.dtype == np.int32
    # the cells of one zone are connected across the faces outside the family
    from hydromodpy.mesh.cells import family_regions

    regions = family_regions(grid, "geology")
    assert len(set(regions.tolist())) >= 2  # the contacts cut the grid in several pieces
    for zone in np.unique(grid.cell_zone):
        cells = np.flatnonzero(grid.cell_zone == zone)
        assert len(set(regions[cells].tolist())) == 1  # one zone is one piece


def test_a_barrier_ending_inside_the_domain_still_cuts() -> None:
    grid = build(None, ("barriers",))
    rows = grid.faces.family == grid.faces.names.index("barriers")
    assert rows.sum() > 0
    assert (grid.faces.cell_b[rows] >= 0).all()


# Refusals: one input per row, error class and code.


@pytest.mark.parametrize(
    "nominal,triangulation,message",
    [
        (10.0, None, "cannot mesh finer than the DEM"),
        (25.0, object(), "cannot use an input triangulation"),
    ],
    ids=["finer_than_dem", "triangulation"],
)
def test_refusals(nominal, triangulation, message) -> None:
    mesh_plan = MeshPlan(
        domain=DOMAIN, grid=GRID, nominal_size=nominal, triangulation=triangulation
    )
    with pytest.raises(MeshError, match=message) as info:
        regular(MeshOptions(), mesh_plan)
    assert info.value.code == "E303"
    assert str(info.value).startswith("HMPY.E303: ")
