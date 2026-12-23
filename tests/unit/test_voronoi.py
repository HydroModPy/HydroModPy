"""Laws of a valid Voronoi mesh, in a table of small domains.

Each scene builds a mesh through the engine and the tests check the laws a Voronoi
mesh of a domain with constraint lines must hold: the cells tile the domain, every
cell is convex, two neighbours share exactly one face, a face is perpendicular to
the segment joining the two generators, every face line of the plan is a chain of
faces, and every cell line is a chain of neighbouring cells. The refusals keep one
row per refusal with its error class and code.
"""

from __future__ import annotations

import subprocess
import sys

import numpy as np
import pytest
from shapely.geometry import LineString, box

from hydromodpy.errors import MeshError
from hydromodpy.grid import Grid, TouchNumbers, edge_between, geometry
from hydromodpy.mesh.inputs import LineFamily, MeshPlan, RasterGrid, SizeField
from hydromodpy.mesh.options import MeshOptions
from hydromodpy.mesh.voronoi import (
    cell_topology,
    morton_order,
    padded,
    tessellate,
    voronoi,
    voronoi_cells,
    voronoi_envelope,
)
from hydromodpy.mesh.voronoi_lines import local_frame

CRS = "EPSG:2154"
SIZE = 20.0
W, H = 240.0, 160.0


def line(*points):
    return LineString([(x, y) for x, y in points])


def ring(cx, cy, r, n=16):
    angle = np.linspace(0, 2 * np.pi, n, endpoint=False)
    points = [(cx + r * np.cos(t), cy + r * np.sin(t)) for t in angle]
    return LineString([*points, points[0]])


# name -> (face lines as (family, closed, line, zone_left, zone_right), cell lines as (family, line))
SCENES = {
    "band": ([("geology", False, line((120, 0), (120, H)), ("east",), ("west",))], []),
    "ring": ([("lakes", True, ring(120, 80, 50), (), ())], []),
    "river": ([], [("rivers", line((0, 80), (80, 90), (160, 70), (W, 80)))]),
    "cross": (
        [
            ("geology", False, line((120, 0), (120, H)), ("east",), ("west",)),
            ("barriers", False, line((180, 30), (180, 70), (210, 90)), (), ()),
        ],
        [("rivers", line((0, 80), (120, 80), (W, 90)))],
    ),
}


def scene_plan(name: str) -> tuple[MeshOptions, MeshPlan]:
    """The plan of a scene: a box domain on a constant size field, its lines as families."""
    face_specs, cell_specs = SCENES[name]
    families = tuple(
        LineFamily(fam, "face", (ln,), zl, zr, closed) for fam, closed, ln, zl, zr in face_specs
    ) + tuple(LineFamily(fam, "cell", (ln,)) for fam, ln in cell_specs)
    grid = RasterGrid(0.0, W, 0.0, H, 10.0, 10.0, 16, 24, CRS)
    plan = MeshPlan(
        domain=box(0.0, 0.0, W, H),
        grid=grid,
        nominal_size=SIZE,
        lines=tuple(sorted(families, key=lambda f: f.name)),
        size_field=SizeField(np.full((16, 24), SIZE), grid),
    )
    return MeshOptions(engine="voronoi", cell_size=SIZE), plan


# -- the laws -----------------------------------------------------------------------


def cell_rings(grid) -> list[np.ndarray]:
    """The vertex ring of each cell, without the -1 padding."""
    rows = np.asarray(grid.cells)
    return [row[row >= 0] for row in rows]


def assert_cells_tile_the_domain(grid, domain) -> None:
    """The sum of the cell areas equals the domain area at 1e-9 relative."""
    rel = abs(float(grid.area.sum()) - domain.area) / domain.area
    assert rel <= 1.0e-9, rel


def assert_every_cell_is_convex(grid) -> None:
    """All cross products of consecutive edges of a ring have one sign (collinear allowed)."""
    for ring in cell_rings(grid):
        pts = grid.vertices[ring]
        edge = np.roll(pts, -1, axis=0) - pts
        cross = edge[:, 0] * np.roll(edge[:, 1], -1) - edge[:, 1] * np.roll(edge[:, 0], -1)
        assert (cross >= -1.0e-9).all() or (cross <= 1.0e-9).all()


def assert_neighbours_share_exactly_one_face(grid) -> None:
    """Each unordered cell pair appears once in the interior edge table."""
    geo = geometry(grid)
    pairs = geo.edge_cells[geo.edge_cells[:, 1] >= 0]
    keys = np.sort(pairs, axis=1)
    assert len(np.unique(keys, axis=0)) == len(keys)


def assert_faces_are_perpendicular_to_the_seed_segment(grid) -> None:
    """A face is the perpendicular bisector of its two generators.

    Up to the 1 mm vertex merge: a merged vertex tilts a face by at most
    `vertex_merge` over the face length, so the cosine of the angle between the
    face and the seed segment is under 2 * vertex_merge / face_length.
    """
    geo = geometry(grid)
    inner = geo.edge_cells[:, 1] >= 0
    nodes, cells = geo.edge_nodes[inner], geo.edge_cells[inner]
    face = grid.vertices[nodes[:, 1]] - grid.vertices[nodes[:, 0]]
    segment = grid.centres[cells[:, 1]] - grid.centres[cells[:, 0]]
    dot = np.abs((face * segment).sum(axis=1))
    norm = np.hypot(*face.T) * np.hypot(*segment.T)
    assert (dot / norm <= 2.0 * TouchNumbers().vertex_merge / np.hypot(*face.T)).all()


def assert_face_lines_are_chains_of_faces(grid, plan, scene: str) -> None:
    """The faces of each face family lie on its line within 1 mm and form one chain.

    A segment that yields to a river, a barrier or the boundary keeps no face, so the
    chain need not cover the whole line; what must hold is that every face of the
    family sits on the line and the faces touch each other in one piece. On the
    scenes without a crossing ("band", "ring") nothing yields, so the faces must
    cover the line.
    """
    import shapely

    assert grid.faces is not None
    for family in plan.lines:
        if family.intent != "face":
            continue
        rows = grid.faces.family == grid.faces.names.index(family.name)
        assert rows.any(), family.name
        nodes = np.concatenate([grid.faces.node_a[rows], grid.faces.node_b[rows]])
        segments = shapely.linestrings(
            np.stack(
                [
                    grid.vertices[grid.faces.node_a[rows]],
                    grid.vertices[grid.faces.node_b[rows]],
                ],
                axis=1,
            )
        )
        merged = shapely.line_merge(shapely.union_all(segments))
        assert shapely.get_type_id(merged) == 1  # one LineString, the faces touch
        for ln in family.lines:
            assert shapely.distance(shapely.points(grid.vertices[nodes]), ln).max() <= 1.0e-3
            if scene in ("band", "ring"):
                covered = shapely.length(shapely.intersection(ln, shapely.buffer(merged, 1.0e-3)))
                assert covered / ln.length >= 0.99, (family.name, covered / ln.length)


def assert_cell_lines_are_chains_of_neighbours(grid, plan) -> None:
    """Each cell line has at least one chain, and consecutive cells of a chain share a face."""
    for family in plan.lines:
        if family.intent != "cell":
            continue
        chains = [c for c in grid.chains if c.family == family.name]
        assert chains, family.name
        for chain in chains:
            shared = edge_between(grid, chain.cells[:-1], chain.cells[1:])
            assert (shared >= 0).all(), (family.name, chain.chain_id)


@pytest.mark.parametrize("name", sorted(SCENES))
def test_a_scene_mesh_holds_the_laws_of_a_valid_mesh(name):
    options, plan = scene_plan(name)
    grid = voronoi(options, plan)
    assert_cells_tile_the_domain(grid, plan.domain)
    assert_every_cell_is_convex(grid)
    assert_neighbours_share_exactly_one_face(grid)
    assert_faces_are_perpendicular_to_the_seed_segment(grid)
    assert_face_lines_are_chains_of_faces(grid, plan, name)
    assert_cell_lines_are_chains_of_neighbours(grid, plan)


# -- the seeds-to-grid path the validation helpers use ------------------------------


def test_a_grid_built_from_raw_seeds_holds_the_laws():
    """`voronoi_cells` + `cell_topology` + `padded`: the dual of seeds clipped to a box."""
    rng = np.random.Generator(np.random.PCG64(7))
    domain = box(0.0, 0.0, 100.0, 60.0)
    seeds = rng.uniform(5.0, 95.0, size=(40, 2))
    seeds[:, 1] = rng.uniform(5.0, 55.0, size=40)
    frame = local_frame(domain)
    local_domain = frame.to_local(domain)
    cells = voronoi_cells(frame.to_local(seeds), local_domain, voronoi_envelope(local_domain, 0.0))
    topology = cell_topology(cells, frame)

    grid = Grid(
        vertices=frame.to_world(topology.vertices),
        cells=padded(topology.rings),
        centres=seeds,
        engine="voronoi",
    )
    assert_cells_tile_the_domain(grid, domain)
    assert_every_cell_is_convex(grid)
    assert_neighbours_share_exactly_one_face(grid)
    assert_faces_are_perpendicular_to_the_seed_segment(grid)


# -- determinism ----------------------------------------------------------------------


def test_the_same_plan_gives_the_same_mesh_and_another_seed_another_one():
    options, plan = scene_plan("band")
    first, second = voronoi(options, plan), voronoi(options, plan)
    assert np.array_equal(first.vertices, second.vertices)
    assert np.array_equal(first.centres, second.centres)
    other = voronoi(options, MeshPlan(**{**plan.__dict__, "seed": 1}))
    assert not np.array_equal(first.centres, other.centres)


# -- refusals -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("make", "match"),
    [
        (
            lambda: tessellate(
                np.array([[2.0, 2.0], [2.0, 2.0], [7.0, 7.0]]),
                3,
                box(0.0, 0.0, 10.0, 10.0),
                voronoi_envelope(box(0.0, 0.0, 10.0, 10.0), 1.0),
            ),
            "coincide",
        ),
        (
            lambda: morton_order(np.array([[0.0, 0.0], [1.0e10, 1.0]])),
            "span more than",
        ),
    ],
)
def test_a_generation_that_cannot_go_on_is_refused(make, match):
    with pytest.raises(MeshError, match=rf"HMPY\.E301:.*{match}") as caught:
        make()
    assert caught.value.code == "E301"


def test_a_cell_with_fewer_than_three_corners_is_refused():
    from shapely.geometry import Polygon

    sliver = np.array([Polygon([(0, 0), (1e-4, 0), (0, 1e-4)])], dtype=object)
    with pytest.raises(MeshError, match=r"HMPY\.E301:.*fewer than 3 corners") as caught:
        cell_topology(sliver, local_frame(sliver[0]))
    assert caught.value.code == "E301"


# -- imports --------------------------------------------------------------------------


def test_importing_the_engine_loads_no_heavy_library():
    code = (
        "import sys, hydromodpy.mesh.voronoi;"
        "bad = [m for m in ('scipy', 'shapely', 'rasterio', 'pandas', 'geopandas', 'xarray')"
        " if m in sys.modules];"
        "assert not bad, bad"
    )
    subprocess.run([sys.executable, "-c", code], check=True, timeout=120)
