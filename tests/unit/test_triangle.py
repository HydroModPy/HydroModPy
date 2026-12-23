"""The triangle engine: a read `.msh` and a gmsh generation, checked by their laws.

The read case is a 4 x 4 square grid cut in triangles with physical line groups. The
generated case is a 400 m square with four families, meshed by gmsh.
"""

from __future__ import annotations

from importlib.util import find_spec

import numpy as np
import pytest
from shapely.geometry import LineString, box

from hydromodpy.errors import MeshError
from hydromodpy.grid import geometry
from hydromodpy.mesh import plan as P
from hydromodpy.mesh.inputs import LineFamily, MeshPlan, RasterGrid, SizeField, Triangulation
from hydromodpy.mesh.options import MeshOptions
from hydromodpy.mesh.triangle import (
    ENGINES,
    edge_per_cell,
    embedded_lines,
    triangle,
    triangulate,
)

HAS_GMSH = find_spec("gmsh") is not None
needs_gmsh = pytest.mark.skipif(not HAS_GMSH, reason="gmsh is not installed")


def grid_triangles(n: int = 4, h: float = 100.0) -> tuple[np.ndarray, np.ndarray]:
    """An n x n square grid, each square cut along its south-west to north-east diagonal."""
    xs = np.arange(n + 1) * h
    vertices = np.array([(x, y) for y in xs for x in xs], dtype=float)
    triangles = []
    for j in range(n):
        for i in range(n):
            a, b = j * (n + 1) + i, j * (n + 1) + i + 1
            c, d = (j + 1) * (n + 1) + i + 1, (j + 1) * (n + 1) + i
            triangles += [(a, b, c), (a, c, d)]
    return vertices, np.array(triangles, dtype=np.int64)


def edges_along(path, n: int = 4) -> np.ndarray:
    """Vertex pairs of the grid edges between consecutive (column, row) points of a path."""
    node = lambda i, j: j * (n + 1) + i  # noqa: E731
    return np.array([(node(*a), node(*b)) for a, b in zip(path[:-1], path[1:], strict=True)])


ZONED_LABELS = {
    "interface::a::b": edges_along([(2, 0), (2, 1), (2, 2), (2, 3), (2, 4)]),
    "interface::b::c": edges_along([(3, 0), (3, 1), (3, 2), (3, 3), (3, 4)]),
}
LABELS = {
    "river::1": edges_along([(0, 2), (1, 2), (2, 2), (3, 2), (4, 2), (4, 3)]),
    "interface::a::b": edges_along([(2, 0), (2, 1), (2, 2), (2, 3), (2, 4)]),
    "watershed::w": edges_along(
        [(1, 1), (2, 1), (3, 1), (3, 2), (3, 3), (2, 3), (1, 3), (1, 2), (1, 1)]
    ),
    "boundary::mid": edges_along([(0, 1), (1, 1), (2, 1)]),
}
MATCH_LINES = [
    ("rivers", "cell", False, [[(0, 200), (400, 200), (400, 300)]], (), ()),
    ("geology", "face", False, [[(200, 0), (200, 400)]], ("a",), ("b",)),
    ("lakes", "face", True, [[(100, 100), (300, 100), (300, 300), (100, 300), (100, 100)]], (), ()),
    ("barriers", "face", False, [[(0, 0), (100, 100), (200, 200)]], (), ()),
]
GEN_LINES = [
    ("rivers", "cell", False, [[(0, 130), (150, 150), (260, 250), (400, 270)]], (), ()),
    ("geology", "face", False, [[(200, 0), (200, 400)]], ("a",), ("b",)),
    ("lakes", "face", True, [[(60, 60), (120, 60), (120, 110), (60, 110), (60, 60)]], (), ()),
    ("barriers", "face", False, [[(300, 40), (300, 120), (360, 160)]], (), ()),
]
GEN_ORIGIN = (350000.0, 6780000.0)
GEN_SIDE = 400.0


def families(specs, shift=(0.0, 0.0)) -> tuple[LineFamily, ...]:
    out = []
    for name, intent, closed, lines, zone_left, zone_right in specs:
        shifted = tuple(LineString([(x + shift[0], y + shift[1]) for x, y in ln]) for ln in lines)
        out.append(LineFamily(name, intent, shifted, zone_left, zone_right, closed))
    return tuple(sorted(out, key=lambda family: family.name))


def read_plan(labels, lines=()) -> MeshPlan:
    vertices, triangles = grid_triangles()
    return MeshPlan(
        domain=box(0, 0, 400, 400),
        grid=RasterGrid(0, 400, 0, 400, 400, 400, 1, 1, None),
        nominal_size=100.0,
        lines=lines,
        triangulation=Triangulation(vertices, triangles, labels),
    )


def generated_plan(algorithm: str = "delaunay") -> tuple[MeshOptions, MeshPlan]:
    x0, y0 = GEN_ORIGIN
    grid = RasterGrid(x0, x0 + GEN_SIDE, y0, y0 + GEN_SIDE, 25.0, 25.0, 16, 16, None)
    plan = MeshPlan(
        domain=box(x0, y0, x0 + GEN_SIDE, y0 + GEN_SIDE),
        grid=grid,
        nominal_size=50.0,
        lines=families(GEN_LINES, GEN_ORIGIN),
        size_field=SizeField(np.full((16, 16), 50.0), grid),
    )
    return MeshOptions(engine="triangle", algorithm=algorithm), plan


READ = MeshOptions(engine="triangle")


# -- a read triangulation ------------------------------------------------------------------------


def test_a_read_triangulation_carries_its_labelled_families():
    grid = triangle(READ, read_plan(LABELS))
    names = set(grid.faces.names)
    assert {"rivers", "geology", "watershed_boundary"} <= names
    assert {"boundary:west", "boundary:east", "boundary:south", "boundary:north"} <= names
    # the mid group lies inside the domain: its edges are left out with a note
    assert "boundary:mid" not in names
    assert any("not a boundary face" in note for note in grid.notes)
    assert len(set(grid.faces.names)) == len(grid.faces.names)
    assert grid.zone_names == ("a", "b")
    # a boundary row has no cell on its right
    for name in ("boundary:west", "boundary:east", "boundary:south", "boundary:north"):
        rows = grid.faces.family == grid.faces.names.index(name)
        assert (grid.faces.cell_b[rows] == -1).all()
    assert grid.notes[0] == "triangle read the input triangulation; family lines were not embedded"


def test_a_read_triangulation_gives_connected_river_chains():
    grid = triangle(READ, read_plan(LABELS))
    assert len(grid.chains) == 1 and grid.chains[0].family == "rivers"
    cells = grid.chains[0].cells
    geo = geometry(grid)
    linked = {tuple(p) for p in geo.edge_cells[geo.edge_cells[:, 1] >= 0].tolist()}
    for a, b in zip(cells[:-1].tolist(), cells[1:].tolist(), strict=True):
        assert (min(a, b), max(a, b)) in linked  # a river chain steps from face to face


def test_a_read_triangulation_gives_the_zones_of_its_interfaces():
    grid = triangle(READ, read_plan(ZONED_LABELS))
    assert grid.zone_names == ("a", "b", "c")
    assert grid.cell_zone is not None
    assert set(grid.cell_zone.tolist()) == {0, 1, 2}  # every cell got zone a, b or c
    # the two cells of an interface row lie in two different zones
    rows = grid.faces.family == grid.faces.names.index("geology")
    assert (
        grid.cell_zone[grid.faces.cell_a[rows]] != grid.cell_zone[grid.faces.cell_b[rows]]
    ).all()
    # each interface row names both zones on its two sides
    assert (grid.faces.zone_left[rows] >= 0).all() and (grid.faces.zone_right[rows] >= 0).all()


def test_a_read_triangulation_keeps_the_stored_dtypes_and_vertex_mean_centres():
    grid = triangle(READ, read_plan(LABELS))
    assert (grid.vertices.dtype, grid.cells.dtype, grid.centres.dtype) == (
        np.float64,
        np.int64,
        np.float64,
    )
    assert grid.faces.family.dtype == np.int16
    assert grid.faces.cell_a.dtype == grid.faces.node_b.dtype == np.int64
    assert grid.faces.zone_left.dtype == grid.cell_zone.dtype == np.int32
    assert grid.center_kind == "vertex_mean" and grid.engine == "triangle" and grid.seed is None
    assert np.array_equal(grid.centres, grid.vertices[grid.cells].mean(axis=1))
    # the triangles cover the domain
    assert grid.area.sum() == pytest.approx(400.0 * 400.0)


def test_families_of_a_read_triangulation_matched_to_plan_lines():
    grid = triangle(READ, read_plan({}, families(MATCH_LINES)))
    assert set(grid.faces.names) >= {"rivers", "geology", "lakes", "barriers"}
    import shapely

    lines = {f.name: f.lines for f in families(MATCH_LINES)}
    for index, name in enumerate(grid.faces.names):
        if name not in lines:
            continue
        rows = grid.faces.family == index
        ends = np.concatenate([grid.faces.node_a[rows], grid.faces.node_b[rows]])
        union = shapely.union_all(lines[name])
        assert shapely.distance(shapely.points(grid.vertices[ends]), union).max() < 1e-6
    assert len(grid.chains) == 1  # the rivers line


def test_the_triangulated_stage_holds_the_grid_and_the_families():
    stage = triangulate(READ, read_plan(LABELS))
    assert stage.read and stage.grid.faces is None
    assert stage.families.cell_families == ("rivers",)
    names = [f.name for f in stage.families.families]
    assert names[:4] == ["boundary:mid", "geology", "rivers", "watershed_boundary"]
    assert names[4:] == ["boundary:west", "boundary:east", "boundary:south", "boundary:north"]


def test_a_group_edge_off_the_mesh_is_refused():
    bad = {"river::1": np.array([[0, 24]])}
    with pytest.raises(MeshError, match=r"HMPY\.E301.*not a triangle edge"):
        triangle(READ, read_plan(bad))


def test_the_triangle_side_follows_the_algorithm_unless_it_is_asked():
    assert READ.algorithm == "delaunay" and edge_per_cell(READ) == 1.62
    assert edge_per_cell(MeshOptions(engine="triangle", algorithm="frontal")) == 1.52
    asked = MeshOptions(engine="triangle", triangle={"edge_per_cell": 1.4})
    assert edge_per_cell(asked) == 1.4
    assert ENGINES == {"triangle": triangle}


def test_the_lines_of_a_read_triangulation_are_those_of_the_plan():
    plan = read_plan({}, families(MATCH_LINES))
    assert embedded_lines(READ, plan) is plan.lines


# -- a generated triangulation -------------------------------------------------------------------


@needs_gmsh
@pytest.mark.parametrize("algorithm", ["delaunay", "frontal"])
def test_a_generated_mesh_covers_its_domain_and_follows_its_lines(algorithm):
    import shapely

    options, plan = generated_plan(algorithm)
    grid = triangle(options, plan)
    assert grid.seed == 0 and grid.notes[0].startswith("generated by gmsh")
    assert np.isclose(grid.area.sum(), GEN_SIDE**2)
    assert set(grid.faces.names) == {
        "barriers",
        "geology",
        "lakes",
        "rivers",
        "boundary:west",
        "boundary:east",
        "boundary:south",
        "boundary:north",
    }
    # every row of a family lies on its source line
    lines = {f.name: f.lines for f in plan.lines}
    for index, name in enumerate(grid.faces.names):
        if name not in lines:
            continue
        rows = grid.faces.family == index
        ends = np.concatenate([grid.faces.node_a[rows], grid.faces.node_b[rows]])
        union = shapely.union_all(lines[name])
        assert shapely.distance(shapely.points(grid.vertices[ends]), union).max() < 1e-6
    # a river chain steps from face to face, and the zones cover the domain
    geo = geometry(grid)
    linked = {tuple(p) for p in geo.edge_cells[geo.edge_cells[:, 1] >= 0].tolist()}
    for chain in grid.chains:
        for a, b in zip(chain.cells[:-1].tolist(), chain.cells[1:].tolist(), strict=True):
            assert (min(a, b), max(a, b)) in linked
    assert (grid.cell_zone >= 0).all() and set(grid.cell_zone.tolist()) == {0, 1}


@needs_gmsh
def test_the_lines_gmsh_follows_are_resampled_at_the_edge_length():
    options, plan = generated_plan()
    lines = embedded_lines(options, plan)
    assert [f.name for f in lines] == [f.name for f in plan.lines]
    rivers = lambda fams: next(f for f in fams if f.name == "rivers").lines[0]  # noqa: E731
    assert len(rivers(lines).coords) > len(rivers(plan.lines).coords)
    # the barrier keeps its corner
    barrier = next(f for f in lines if f.name == "barriers").lines[0]
    assert (300.0 + GEN_ORIGIN[0], 120.0 + GEN_ORIGIN[1]) in [tuple(c) for c in barrier.coords]


@needs_gmsh
def test_a_plan_without_a_size_field_is_meshed_at_the_nominal_size():
    x0, y0 = GEN_ORIGIN
    plan = MeshPlan(
        domain=box(x0, y0, x0 + 200, y0 + 200),
        grid=RasterGrid(x0, x0 + 200, y0, y0 + 200, 200, 200, 1, 1, None),
        nominal_size=50.0,
        notes=("size clipped to the DEM pixel",),
    )
    grid = triangle(MeshOptions(engine="triangle"), plan)
    assert np.isclose(grid.area.sum(), 200.0**2)
    assert 0.5 * 200.0**2 / 50.0**2 < grid.n_cells < 2.0 * 200.0**2 / 50.0**2
    assert "size clipped to the DEM pixel" in grid.notes


@needs_gmsh
def test_two_threads_triangulate_without_crashing():
    import threading

    x0, y0 = GEN_ORIGIN
    plans = {
        size: MeshPlan(
            domain=box(x0, y0, x0 + size, y0 + size),
            grid=RasterGrid(
                x0, x0 + size, y0, y0 + size, 50.0, 50.0, int(size // 50), int(size // 50), None
            ),
            nominal_size=30.0,
        )
        for size in (600.0, 450.0)
    }
    options = MeshOptions(engine="triangle")
    serial = {size: triangle(options, mesh_plan).n_cells for size, mesh_plan in plans.items()}
    gate = threading.Barrier(2)
    threaded: dict[float, int] = {}
    errors: dict[float, BaseException] = {}

    def work(size: float) -> None:
        try:
            gate.wait(timeout=30)
            threaded[size] = triangle(options, plans[size]).n_cells
        except BaseException as exc:  # noqa: BLE001
            errors[size] = exc

    threads = [threading.Thread(target=work, args=(size,)) for size in plans]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert errors == {}
    assert threaded == serial


# -- refusals -------------------------------------------------------------------------------------


@needs_gmsh
def test_a_line_that_leaves_the_domain_is_refused():
    options, plan = generated_plan()
    x0, y0 = GEN_ORIGIN
    outside = LineFamily(
        "rivers", "cell", (LineString([(x0 + 100, y0 + 100), (x0 + 500, y0 + 100)]),)
    )
    plan = MeshPlan(**{**plan.__dict__, "lines": (outside,)})
    with pytest.raises(MeshError, match=r"HMPY\.E303.*leaves the mesh domain"):
        triangle(options, plan)


@needs_gmsh
def test_a_line_shorter_than_a_millimetre_is_refused():
    options, plan = generated_plan()
    x0, y0 = GEN_ORIGIN
    stub = LineFamily(
        "rivers", "cell", (LineString([(x0 + 100, y0 + 100), (x0 + 100.0004, y0 + 100)]),)
    )
    plan = MeshPlan(**{**plan.__dict__, "lines": (stub,)})
    with pytest.raises(MeshError, match=r"HMPY\.E303.*shorter than 1 mm"):
        triangle(options, plan)
