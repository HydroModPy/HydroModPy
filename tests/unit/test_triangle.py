"""The triangle engine against the v2: a read `.msh`, gmsh, line families, chains and zones.

The read cases of the oracle (every validation case that reads a `.msh` and the regression
mesh net) are compared to the bit with the stored `mesh.npz`. The two generated oracle projects
are compared to the bit too when gmsh is the build the oracle was made with, else on counts, area
and face rows. `EXPECTED` holds what the v2 (74654eb1d) returned on the small meshes of this
file, each computed once with the v2 Python: a 4 x 4 square grid cut in triangles that is read
with physical groups, read and matched to plan lines, and a 400 m square generated with gmsh.
"""

from __future__ import annotations

import hashlib
from importlib.util import find_spec
from pathlib import Path

import numpy as np
import pytest
from shapely.geometry import LineString, Polygon, box

from hydromodpy.errors import MeshError
from hydromodpy.grid import geometry
from hydromodpy.mesh import plan as P
from hydromodpy.mesh.options import MeshOptions
from hydromodpy.mesh.plan import (
    LineFamily,
    MeshInputs,
    MeshPlan,
    RasterGrid,
    SizeField,
    Triangulation,
)
from hydromodpy.mesh.triangle import (
    ENGINES,
    algorithm_of,
    embedded_lines,
    triangle,
    triangulate,
)

ORACLE = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle/cases"
)
HAS_GMSH = find_spec("gmsh") is not None
ORACLE_GMSH = "4.15.2"
needs_gmsh = pytest.mark.skipif(not HAS_GMSH, reason="gmsh is not installed")
FACE_COLUMNS = ("family", "cell_a", "cell_b", "node_a", "node_b", "zone_left", "zone_right")


def sha(array, dtype=None) -> str:
    array = np.asarray(array) if dtype is None else np.asarray(array, dtype=dtype)
    return hashlib.sha256(np.ascontiguousarray(array).tobytes()).hexdigest()


def gmsh_version() -> str:
    import gmsh

    return gmsh.__version__


# -- what the v2 returned -------------------------------------------------------------------------

# fmt: off
EXPECTED = {'labels': {'names': ['geology', 'rivers', 'watershed_boundary', 'boundary:west', 'boundary:east', 'boundary:south', 'boundary:north'], 'zone_names': ['a', 'b'], 'family': [0, 0, 0, 0, 1, 1, 1, 1, 1, 2, 2, 2, 2, 2, 2, 2, 2, 3, 3, 3, 3, 4, 4, 4, 4, 5, 5, 5, 5, 6, 6, 6, 6], 'cell_a': [2, 10, 18, 26, 16, 18, 20, 22, 22, 10, 12, 12, 20, 21, 19, 19, 11, 1, 9, 17, 25, 6, 14, 22, 30, 0, 2, 4, 6, 25, 27, 29, 31], 'cell_b': [5, 13, 21, 29, 9, 11, 13, 15, -1, 3, 5, 15, 23, 28, 26, 16, 8, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1], 'node_a': [2, 7, 12, 17, 10, 11, 12, 13, 14, 6, 7, 8, 13, 18, 17, 16, 11, 5, 10, 15, 20, 4, 9, 14, 19, 0, 1, 2, 3, 21, 22, 23, 24], 'node_b': [7, 12, 17, 22, 11, 12, 13, 14, 19, 7, 8, 13, 18, 17, 16, 11, 6, 0, 5, 10, 15, 9, 14, 19, 24, 1, 2, 3, 4, 20, 21, 22, 23], 'zone_left': [-1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1], 'zone_right': [-1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1], 'chains': [('rivers', 0, [16, 19, 18, 21, 20, 23, 22])], 'cell_zone': [-1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1], 'notes': ['triangle read the input triangulation; family lines were not embedded', '2 interior edges of the .msh group of boundary:mid are not a boundary face and are left out', 'a side head applies to the triangles that have an edge on the side: their centre is the vertex mean, inside the domain']}, 'zoned': {'names': ['geology', 'boundary:west', 'boundary:east', 'boundary:south', 'boundary:north'], 'zone_names': ['a', 'b', 'c'], 'family': [0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 1, 1, 2, 2, 2, 2, 3, 3, 3, 3, 4, 4, 4, 4], 'cell_a': [2, 10, 18, 26, 4, 12, 20, 28, 1, 9, 17, 25, 6, 14, 22, 30, 0, 2, 4, 6, 25, 27, 29, 31], 'cell_b': [5, 13, 21, 29, 7, 15, 23, 31, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1], 'node_a': [2, 7, 12, 17, 3, 8, 13, 18, 5, 10, 15, 20, 4, 9, 14, 19, 0, 1, 2, 3, 21, 22, 23, 24], 'node_b': [7, 12, 17, 22, 8, 13, 18, 23, 0, 5, 10, 15, 9, 14, 19, 24, 1, 2, 3, 4, 20, 21, 22, 23], 'zone_left': [0, 0, 0, 0, 1, 1, 1, 1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1], 'zone_right': [1, 1, 1, 1, 2, 2, 2, 2, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1], 'chains': [], 'cell_zone': [0, 0, 0, 0, 1, 1, 2, 2, 0, 0, 0, 0, 1, 1, 2, 2, 0, 0, 0, 0, 1, 1, 2, 2, 0, 0, 0, 0, 1, 1, 2, 2], 'notes': ['triangle read the input triangulation; family lines were not embedded', 'a side head applies to the triangles that have an edge on the side: their centre is the vertex mean, inside the domain']}, 'match': {'names': ['barriers', 'geology', 'lakes', 'rivers', 'boundary:west', 'boundary:east', 'boundary:south', 'boundary:north'], 'zone_names': ['a', 'b'], 'family': [0, 0, 1, 1, 1, 1, 2, 2, 2, 2, 2, 2, 2, 2, 3, 3, 3, 3, 3, 4, 4, 4, 4, 5, 5, 5, 5, 6, 6, 6, 6, 7, 7, 7, 7], 'cell_a': [1, 11, 2, 10, 18, 26, 10, 12, 12, 8, 20, 21, 19, 19, 16, 18, 20, 22, 22, 1, 9, 17, 25, 6, 14, 22, 30, 0, 2, 4, 6, 25, 27, 29, 31], 'cell_b': [0, 10, 5, 13, 21, 29, 3, 5, 15, 11, 23, 28, 26, 16, 9, 11, 13, 15, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1], 'node_a': [0, 6, 2, 7, 12, 17, 6, 7, 8, 6, 13, 18, 17, 16, 10, 11, 12, 13, 14, 5, 10, 15, 20, 4, 9, 14, 19, 0, 1, 2, 3, 21, 22, 23, 24], 'node_b': [6, 12, 7, 12, 17, 22, 7, 8, 13, 11, 18, 17, 16, 11, 11, 12, 13, 14, 19, 0, 5, 10, 15, 9, 14, 19, 24, 1, 2, 3, 4, 20, 21, 22, 23], 'zone_left': [-1, -1, 0, 0, 0, 0, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1], 'zone_right': [-1, -1, 1, 1, 1, 1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1], 'chains': [('rivers', 0, [16, 19, 18, 21, 20, 23, 22])], 'cell_zone': [0, 0, 0, 0, 1, 1, 1, 1, 0, 0, 0, 0, 1, 1, 1, 1, 0, 0, 0, 0, 1, 1, 1, 1, 0, 0, 0, 0, 1, 1, 1, 1], 'notes': ['triangle read the input triangulation; family lines were not embedded', 'a side head applies to the triangles that have an edge on the side: their centre is the vertex mean, inside the domain']}, 'gen': {'delaunay': {'n_cells': 106, 'n_vertices': 66, 'names': ['barriers', 'geology', 'lakes', 'rivers', 'boundary:west', 'boundary:east', 'boundary:south', 'boundary:north'], 'rows': [2, 7, 3, 6, 6, 6, 6, 6], 'cell_zone_sha': '559007dee566899cabd0364b9b105e588ceaeec9d6beb5540c9bb20e9c670b58', 'cell_a_sha': '9ba105d9e3a24e991900dec4af0f00b60526b6c9f6a4b56369aaf70a2ce11ec7', 'node_a_sha': '9c5aaa366c587c3de96ac35a81b5f1c6acb3e3cd9ff558744569489f2dce13e5', 'chains': [('rivers', 0, [2, 80, 12, 33, 5, 29, 103, 87, 32, 20, 40, 9])], 'zone_names': ['a', 'b'], 'vertices_sha': '4b830148c8c7137d1fb18bf4d43c5a836ad2b848f895658ab23a48fcf114800f', 'centres_sha': 'cdfd51adf34b088542fb7ac5b27ace591f42605928d0d03b1f59aba9a8fe1704'}, 'frontal': {'n_cells': 110, 'n_vertices': 68, 'names': ['barriers', 'geology', 'lakes', 'rivers', 'boundary:west', 'boundary:east', 'boundary:south', 'boundary:north'], 'rows': [3, 6, 3, 6, 6, 6, 6, 6], 'cell_zone_sha': 'aed50bb804faf741ae7abb30ee324b2f565049670a7268007e8d351d87e6f3af', 'cell_a_sha': '629b6bdb8aa95ce6ddb46604ad1297cc549420ada2cc655035df9c08927ddc33', 'node_a_sha': '5eba2c9c674b466c1257da5ed234464a73dbd857600cf397c971929c447be3b5', 'chains': [('rivers', 0, [12, 23, 5, 30, 19, 33, 14, 69, 7, 11, 27, 42])], 'zone_names': ['a', 'b'], 'vertices_sha': 'b5046d584686767c342312a61d6a98bb04f629c569a91460d0b52d6f687d1403', 'centres_sha': '78ed574ba92ace7ed24b049258a58059a716ee4ceba16ba3e5a771288b6a633f'}}}
# fmt: on


# -- inputs of the small scenarios ----------------------------------------------------------------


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


LABELS = {
    "river::1": edges_along([(0, 2), (1, 2), (2, 2), (3, 2), (4, 2), (4, 3)]),
    "interface::a::b": edges_along([(2, 0), (2, 1), (2, 2), (2, 3), (2, 4)]),
    "watershed::w": edges_along(
        [(1, 1), (2, 1), (3, 1), (3, 2), (3, 3), (2, 3), (1, 3), (1, 2), (1, 1)]
    ),
    "boundary::mid": edges_along([(0, 1), (1, 1), (2, 1)]),
}
ZONED_LABELS = {
    "interface::a::b": edges_along([(2, 0), (2, 1), (2, 2), (2, 3), (2, 4)]),
    "interface::b::c": edges_along([(3, 0), (3, 1), (3, 2), (3, 3), (3, 4)]),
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
    return MeshOptions(engine="triangle", triangle={"algorithm": algorithm}), plan


READ = MeshOptions(engine="triangle")
NOTES_SIDE = (
    "a side head applies to the triangles that have an edge on the side: their centre is "
    "the vertex mean, inside the domain"
)


# -- read triangulations, small scenarios ---------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "labels", "lines"),
    [
        ("labels", LABELS, ()),
        ("zoned", ZONED_LABELS, ()),
        ("match", {}, families(MATCH_LINES)),
    ],
)
def test_the_families_of_a_read_triangulation_are_the_v2_ones(key, labels, lines):
    grid = triangle(READ, read_plan(labels, lines))
    want = EXPECTED[key]
    assert grid.faces.names == tuple(want["names"])
    for column in FACE_COLUMNS[:1]:
        assert grid.faces.family.tolist() == want[column]
    for column in FACE_COLUMNS[1:]:
        assert getattr(grid.faces, column).tolist() == want[column]
    assert grid.zone_names == tuple(want["zone_names"])
    assert [(c.family, c.chain_id, c.cells.tolist()) for c in grid.chains] == want["chains"]
    assert grid.cell_zone.tolist() == want["cell_zone"]
    assert grid.notes == (*want["notes"],)
    assert grid.seed is None


def test_the_dtypes_of_a_read_triangulation_are_the_stored_ones():
    grid = triangle(READ, read_plan(LABELS))
    assert (grid.vertices.dtype, grid.cells.dtype, grid.centres.dtype) == (
        np.float64,
        np.int64,
        np.float64,
    )
    assert grid.faces.family.dtype == np.int16
    assert grid.faces.cell_a.dtype == grid.faces.node_b.dtype == np.int64
    assert grid.faces.zone_left.dtype == grid.cell_zone.dtype == np.int32
    assert grid.center_kind == "vertex_mean"
    assert grid.engine == "triangle"


def test_the_centres_are_the_vertex_means():
    grid = triangle(READ, read_plan({}))
    assert np.array_equal(grid.centres, grid.vertices[grid.cells].mean(axis=1))


def test_a_group_named_as_a_box_side_does_not_repeat_the_family():
    west = {"boundary::west": edges_along([(0, 0), (0, 1), (0, 2), (0, 3), (0, 4)])}
    grid = triangle(READ, read_plan(west))
    assert len(set(grid.faces.names)) == len(grid.faces.names)
    assert grid.faces.names[0] == "boundary:west"
    assert int((grid.faces.family == 0).sum()) == 4


def test_a_group_edge_off_the_mesh_is_refused():
    bad = {"river::1": np.array([[0, 24]])}
    with pytest.raises(MeshError, match=r"HMPY\.E301.*not a triangle edge"):
        triangle(READ, read_plan(bad))


def test_the_triangulated_stage_holds_the_grid_and_the_families():
    stage = triangulate(READ, read_plan(LABELS))
    assert stage.read
    assert stage.grid.faces is None
    assert stage.families.cell_families == ("rivers",)
    names = [f.name for f in stage.families.families]
    assert names[:4] == ["boundary:mid", "geology", "rivers", "watershed_boundary"]
    assert names[4:] == ["boundary:west", "boundary:east", "boundary:south", "boundary:north"]


def test_the_lines_of_a_read_triangulation_are_those_of_the_plan():
    plan = read_plan({}, families(MATCH_LINES))
    assert embedded_lines(READ, plan) is plan.lines


def test_the_algorithm_is_delaunay_without_a_section():
    assert algorithm_of(READ) == "delaunay"
    assert (
        algorithm_of(MeshOptions(engine="triangle", triangle={"algorithm": "frontal"})) == "frontal"
    )
    assert ENGINES == {"triangle": triangle}


# -- read triangulations, oracle ------------------------------------------------------------------


def read_cases() -> list[Path]:
    validation = sorted((ORACLE / "validation").glob("*irregular_tri*"))
    net = ORACLE / "projects" / "regression_mesh_net" / "mesh_net_island_triangle"
    return [*validation, net]


def case_id(path: Path) -> str:
    return path.name.split("__")[0] + ("+" + path.name.split("_irregular_tri")[-1]).rstrip("+")


@pytest.mark.parametrize("case", read_cases(), ids=case_id)
def test_a_read_triangulation_equals_the_stored_mesh_to_the_bit(case: Path):
    import tomllib

    from hydromodpy.mesh.msh import read_msh, triangulation_domain

    if not (case / "mesh.npz").exists():
        pytest.skip("oracle case missing")
    path = Path(tomllib.loads((case / "config.toml").read_text())["mesh"]["triangle"]["path"])
    if not path.exists():
        pytest.skip("mesh bundle missing")
    triangulation = read_msh(path)
    plan = MeshPlan(
        domain=triangulation_domain(triangulation),
        grid=RasterGrid(0, 1, 0, 1, 1, 1, 1, 1, None),
        nominal_size=1.0,
        triangulation=triangulation,
    )
    grid = triangle(MeshOptions(engine="triangle", triangle={"path": str(path)}), plan)
    stored = np.load(case / "mesh.npz")
    for key, array in (
        ("vertices", grid.vertices),
        ("connectivity", grid.cells),
        ("centers", grid.centres),
    ):
        assert stored[key].dtype == array.dtype
        assert np.array_equal(stored[key], array)
    if "faces/family" in stored.files:
        for column in FACE_COLUMNS:
            assert stored[f"faces/{column}"].dtype == getattr(grid.faces, column).dtype
            assert np.array_equal(stored[f"faces/{column}"], getattr(grid.faces, column))
    else:
        assert grid.faces is None
    assert len(grid.chains) == len(stored["chain_id"])
    assert grid.cell_zone is None
    assert "cell_zone" not in stored.files


# -- generated triangulations ---------------------------------------------------------------------


def lake_island():
    sizing = pytest.importorskip("hydromodpy.mesh.sizing")
    g = RasterGrid(0.0, 610.0, 0.0, 610.0, 610.0 / 31, 610.0 / 31, 31, 31, "EPSG:2154")
    wall = LineString([(420, 300), (360, 300), (260, 300), (250, 300)])
    return (
        MeshInputs(
            domain=box(0, 0, 610, 610),
            grid=g,
            lakes=(("reservoir", Polygon([(360, 300), (360, 260), (260, 260), (260, 300)])),),
            cutoff_walls=(("reservoir", wall),),
            barriers=(("dam", LineString([(480, 200), (480, 420)])),),
            lake_structures=(sizing.LakeStructure("voile", "reservoir", wall, 15.0, 120.0),),
        ),
        MeshOptions(
            engine="triangle",
            cell_size=60.0,
            lake_refinement={
                "enabled": True,
                "cell_size": 30.0,
                "dam_cell_size": 15.0,
                "dam_buffer": 60.0,
            },
        ),
    )


def island():
    g = RasterGrid(0.0, 610.0, 0.0, 610.0, 610.0 / 31, 610.0 / 31, 31, 31, "EPSG:2154")
    return MeshInputs(domain=box(0, 0, 610, 610), grid=g), MeshOptions(
        engine="triangle", cell_size=30.0
    )


@needs_gmsh
@pytest.mark.parametrize(
    ("project", "build", "counts"),
    [
        ("island_boussinesq/boussinesq", island, (434, 244, 4)),
        ("lake_island/a6_lake_and_wall", lake_island, (477, 254, 58)),
    ],
)
def test_a_generated_project_mesh_equals_the_stored_one(project, build, counts):
    inputs, options = build()
    grid = triangle(options, P.plan(options, inputs))
    n_rows = 0 if grid.faces is None else len(grid.faces.family)
    assert (grid.n_cells, len(grid.vertices)) == counts[:2]
    assert n_rows == counts[2] or project.startswith("island")
    assert np.isclose(grid.area.sum(), 610.0 * 610.0)
    stored = ORACLE / "projects" / project / "mesh.npz"
    if not stored.exists():
        pytest.skip("oracle case missing")
    stored = np.load(stored)
    assert stored["connectivity"].shape == grid.cells.shape
    assert len(stored["faces/family"]) == n_rows
    if gmsh_version() != ORACLE_GMSH:
        pytest.skip(f"the oracle was made with gmsh {ORACLE_GMSH}")
    for key, array in (
        ("vertices", grid.vertices),
        ("connectivity", grid.cells),
        ("centers", grid.centres),
    ):
        assert stored[key].dtype == array.dtype
        assert np.array_equal(stored[key], array)
    for column in FACE_COLUMNS:
        assert np.array_equal(stored[f"faces/{column}"], getattr(grid.faces, column))
    assert len(grid.chains) == len(stored["chain_id"]) == 0


@needs_gmsh
@pytest.mark.parametrize("algorithm", ["delaunay", "frontal"])
def test_a_generated_mesh_follows_its_lines(algorithm):
    options, plan = generated_plan(algorithm)
    grid = triangle(options, plan)
    want = EXPECTED["gen"][algorithm]
    assert grid.seed == 0
    assert grid.notes[0].startswith("generated by gmsh")
    assert grid.notes[-1] == NOTES_SIDE
    assert np.isclose(grid.area.sum(), GEN_SIDE**2)
    assert grid.faces.names == tuple(want["names"])
    assert grid.zone_names == tuple(want["zone_names"])
    # Each row of a family lies on its line, and a river chain steps from face to face.
    lines = {f.name: f.lines for f in plan.lines}
    for index, name in enumerate(grid.faces.names):
        if name not in lines:
            continue
        rows = grid.faces.family == index
        ends = np.concatenate([grid.faces.node_a[rows], grid.faces.node_b[rows]])
        import shapely

        union = shapely.union_all(lines[name])
        assert shapely.distance(shapely.points(grid.vertices[ends]), union).max() < 1e-6
    geo = geometry(grid)
    shared = {tuple(pair) for pair in geo.edge_cells[geo.edge_cells[:, 1] >= 0].tolist()}
    for chain in grid.chains:
        for a, b in zip(chain.cells[:-1].tolist(), chain.cells[1:].tolist(), strict=True):
            assert (min(a, b), max(a, b)) in shared
    assert (grid.cell_zone >= 0).all()
    assert set(grid.cell_zone.tolist()) == {0, 1}


@needs_gmsh
@pytest.mark.parametrize("algorithm", ["delaunay", "frontal"])
def test_a_generated_mesh_equals_the_v2_one(algorithm):
    if gmsh_version() != ORACLE_GMSH:
        pytest.skip(f"the v2 numbers were computed with gmsh {ORACLE_GMSH}")
    options, plan = generated_plan(algorithm)
    grid = triangle(options, plan)
    want = EXPECTED["gen"][algorithm]
    assert (grid.n_cells, len(grid.vertices)) == (want["n_cells"], want["n_vertices"])
    assert sha(grid.vertices) == want["vertices_sha"]
    assert sha(grid.centres) == want["centres_sha"]
    assert np.bincount(grid.faces.family).tolist() == want["rows"]
    assert sha(grid.faces.cell_a, np.int64) == want["cell_a_sha"]
    assert sha(grid.faces.node_a, np.int64) == want["node_a_sha"]
    assert sha(grid.cell_zone, np.int32) == want["cell_zone_sha"]
    assert [(c.family, c.chain_id, c.cells.tolist()) for c in grid.chains] == want["chains"]


@needs_gmsh
def test_the_lines_gmsh_follows_are_resampled_at_the_edge_length():
    options, plan = generated_plan()
    lines = embedded_lines(options, plan)
    assert [f.name for f in lines] == [f.name for f in plan.lines]
    rivers = lambda fams: next(f for f in fams if f.name == "rivers").lines[0]  # noqa: E731
    assert len(rivers(lines).coords) > len(rivers(plan.lines).coords)
    # The barrier keeps its corner.
    barrier = next(f for f in lines if f.name == "barriers").lines[0]
    assert (300.0 + GEN_ORIGIN[0], 120.0 + GEN_ORIGIN[1]) in [tuple(c) for c in barrier.coords]


@needs_gmsh
def test_a_plan_without_a_size_field_is_meshed_at_the_nominal_size():
    x0, y0 = GEN_ORIGIN
    plan = MeshPlan(
        domain=box(x0, y0, x0 + 200, y0 + 200),
        grid=RasterGrid(x0, x0 + 200, y0, y0 + 200, 200, 200, 1, 1, None),
        nominal_size=50.0,
    )
    grid = triangle(MeshOptions(engine="triangle"), plan)
    assert np.isclose(grid.area.sum(), 200.0**2)
    assert 0.5 * 200.0**2 / 50.0**2 < grid.n_cells < 2.0 * 200.0**2 / 50.0**2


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
