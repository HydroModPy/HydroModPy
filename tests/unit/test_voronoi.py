"""The Voronoi engine: generated seeds with constraints, and the dual of a triangulation.

The oracle cases are the meshes the v2 stored, compared key by key with dtype. The scenes
with rivers, lakes, barriers and contacts have no oracle case, so their expected numbers
(cell counts and a digest of the arrays) come from the v2 engine run once on the same lines.
"""

from __future__ import annotations

import hashlib
import heapq
import subprocess
import sys
import tomllib
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.errors import MeshError
from hydromodpy.grid import Grid
from hydromodpy.mesh import linework as W
from hydromodpy.mesh import plan as P
from hydromodpy.mesh.msh import read_msh, triangulation_domain
from hydromodpy.mesh.options import MeshOptions
from hydromodpy.mesh.voronoi import (
    cell_topology,
    check_gates,
    morton_order,
    tessellate,
    voronoi,
    voronoi_envelope,
)
from hydromodpy.mesh.voronoi_lines import local_frame

ORACLE = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle/cases"
)
BUNDLES = Path("/home/bb/.cache/hmp-frozen/74654eb1d/validation_cases/shared/mesh_bundles")
CRS = "EPSG:2154"


# -- helpers --------------------------------------------------------------------------


def assert_oracle_mesh(grid: Grid, folder: Path) -> None:
    """Every key of the stored mesh equals what the grid holds, dtype and shape included."""
    stored = np.load(folder / "mesh.npz")
    got = {"vertices": grid.vertices, "connectivity": grid.cells, "centers": grid.centres}
    got["chain_id"] = np.array([c.chain_id for c in grid.chains], dtype=np.int64)
    got["chain_length"] = np.array([len(c.cells) for c in grid.chains], dtype=np.int64)
    got["chain_cells"] = (
        np.concatenate([c.cells for c in grid.chains]) if grid.chains else np.empty(0, np.int64)
    )
    if grid.faces is not None:
        for key in ("family", "cell_a", "cell_b", "node_a", "node_b", "zone_left", "zone_right"):
            got[f"faces/{key}"] = getattr(grid.faces, key)
    if grid.cell_zone is not None:
        got["cell_zone"] = grid.cell_zone
    assert sorted(stored.files) == sorted(got)
    for key in stored.files:
        assert got[key].dtype == stored[key].dtype, key
        assert np.array_equal(got[key], stored[key]), key


def digest(grid: Grid) -> str:
    """Short sha256 of the arrays that define the mesh and its families."""
    h = hashlib.sha256()
    faces = grid.faces
    arrays = [grid.vertices, grid.cells, grid.centres, *(c.cells for c in grid.chains)]
    arrays += [faces.cell_a, faces.cell_b, faces.node_a, faces.family]
    for array in arrays:
        h.update(np.ascontiguousarray(array).tobytes())
    return h.hexdigest()[:16]


def dual_plan(config: Path) -> tuple[MeshOptions, P.MeshPlan]:
    """The plan of a dual case: the `.msh` it reads, its outline, and no line."""
    mesh = tomllib.loads(config.read_text())["mesh"]
    triangulation = read_msh(mesh["triangle"]["path"])
    domain = triangulation_domain(triangulation)
    xmin, ymin, xmax, ymax = domain.bounds
    grid = P.RasterGrid(
        xmin, xmax, ymin, ymax, 1.0, 1.0, round(ymax - ymin), round(xmax - xmin), CRS
    )
    options = MeshOptions.model_validate(mesh)
    return options, P.plan(
        options, P.MeshInputs(domain=domain, grid=grid, triangulation=triangulation)
    )


def cases(pattern: str, *, skip: str | None = None) -> list[str]:
    root = ORACLE / "validation"
    found = sorted(p.name for p in root.glob(pattern)) if root.is_dir() else []
    return [name for name in found if skip is None or skip not in name]


# -- oracle, dual of a triangulation --------------------------------------------------


@pytest.mark.parametrize("case", cases("*_voronoi*", skip="generated"))
def test_dual_of_a_bundle_is_the_oracle_mesh(case):
    folder = ORACLE / "validation" / case
    options, plan = dual_plan(folder / "config.toml")
    assert_oracle_mesh(voronoi(options, plan), folder)


def test_dual_of_the_island_bundle_is_the_oracle_mesh():
    folder = ORACLE / "projects/regression_mesh_net/mesh_net_island_voronoi"
    if not folder.is_dir():
        pytest.skip("oracle not on disk")
    options, plan = dual_plan(folder / "config.toml")
    assert_oracle_mesh(voronoi(options, plan), folder)


# -- oracle, generated seeds ----------------------------------------------------------

BOX_10 = (10.0, 10.0)


def synthetic_plan(bounds, pixel, nrow, ncol, zones, cell_size):
    """The plan the v2 planner gives a synthetic site with one analytic support."""
    xmin, ymin, xmax, ymax = bounds
    grid = P.RasterGrid(xmin, xmax, ymin, ymax, pixel, pixel, nrow, ncol, CRS)
    from shapely.geometry import box

    inputs = P.MeshInputs(domain=box(*bounds), grid=grid, geology=W.contact_lines(zones))
    options = MeshOptions(engine="voronoi", cell_size=cell_size)
    return options, P.plan(options, inputs)


def test_generated_bands_are_the_oracle_mesh():
    name = "patch_test_skewed_triangles"
    folder = next(iter(ORACLE.glob(f"validation/{name}__*_voronoi_generated")), None)
    if folder is None:
        pytest.skip("oracle not on disk")
    bounds = (0.0, 0.0, 100.0, 40.0)
    zones = W.band_zones("x", [0.5], ["west_half", "east_half"], bounds, relative=True)
    options, plan = synthetic_plan(bounds, 10.0, 4, 10, zones, 10.0)
    assert_oracle_mesh(voronoi(options, plan), folder)


def test_generated_rings_are_the_oracle_mesh():
    folder = next(
        iter(
            ORACLE.glob("validation/boussinesq_circular_island_piecewise_k_2d__*_voronoi_generated")
        ),
        None,
    )
    if folder is None:
        pytest.skip("oracle not on disk")
    bounds = (265400.0, 6784100.0, 266010.0, 6784710.0)
    zones = W.ring_zones(
        [70.0, 140.0], ["inner_ring", "middle_ring", "outer_ring"], bounds, relative=False
    )
    options, plan = synthetic_plan(bounds, 10.0, 61, 61, zones, 10.0)
    assert_oracle_mesh(voronoi(options, plan), folder)


# The river trace of the val_calibration case, in steps of 10 m from (300000, 6800000).
RIVERS = (
    "111,17 111,19 111,21 111,23 111,25 111,27 111,29 111,31 111,33 111,35 111,37 111,39 111,41 111,43 111,45 111,47 111,49 111,51 111,53 111,55 111,57 111,59 111,61 111,63 111,65 111,67",
    "111,67 113,67 115,67 117,67 119,67 121,67 123,67 125,67 127,67 129,67 131,67 133,67 135,67 137,67 139,67 141,67",
    "141,67 143,67 145,67 147,67 149,67 151,67 153,67 155,67 157,67 159,67 161,67",
    "53,17 53,19 53,21 53,23 53,25 53,27 53,29 53,31 53,33 53,35 53,37 53,39 53,41 53,43 53,45 53,47 53,49 53,51 53,53 53,55 53,57 53,59 53,61 53,63 53,65 53,67",
    "53,67 55,67 57,67 59,67 61,67 63,67 65,67 67,67 69,67 71,67 73,67 75,67 77,67 79,67 81,67 83,67",
    "83,67 85,67 87,67 89,67 91,67 93,67 95,67 97,67 99,67 101,67 103,67 105,67 107,67 109,67 111,67",
    "15,67 17,67 19,67 21,67 23,67 25,67",
    "25,67 27,67 29,67 31,67 33,67 35,67 37,67 39,67 41,67 43,67 45,67 47,67 49,67 51,67 53,67",
    "141,127 141,125 141,123 141,121 141,119 141,117 141,115 141,113 141,111 141,109 141,107 141,105 141,103 141,101 141,99 141,97 141,95 141,93 141,91 141,89 141,87 141,85 141,83 141,81 141,79 141,77 141,75 141,73 141,71 141,69 141,67",
    "83,127 83,125 83,123 83,121 83,119 83,117 83,115 83,113 83,111 83,109 83,107 83,105 83,103 83,101 83,99 83,97 83,95 83,93 83,91 83,89 83,87 83,85 83,83 83,81 83,79 83,77 83,75 83,73 83,71 83,69 83,67",
    "25,133 25,131 25,129 25,127 25,125 25,123 25,121 25,119 25,117 25,115 25,113 25,111 25,109 25,107 25,105 25,103 25,101 25,99 25,97 25,95 25,93 25,91 25,89 25,87 25,85 25,83 25,81 25,79 25,77 25,75 25,73 25,71 25,69 25,67",
)


def test_generated_with_rivers_is_the_oracle_mesh():
    folder = ORACLE / "projects/val_calibration/plain_"
    if not folder.is_dir():
        pytest.skip("oracle not on disk")
    from shapely.geometry import LineString, box

    rivers = tuple(
        LineString(
            [
                (300000.0 + 10.0 * int(x), 6800000.0 + 10.0 * int(y))
                for x, y in (pair.split(",") for pair in row.split())
            ]
        )
        for row in RIVERS
    )
    bounds = (300000.0, 6800000.0, 301620.0, 6801420.0)
    grid = P.RasterGrid(bounds[0], bounds[2], bounds[1], bounds[3], 20.0, 20.0, 71, 81, CRS)
    options = MeshOptions(engine="voronoi", cell_size=20.0)
    plan = P.plan(options, P.MeshInputs(domain=box(*bounds), grid=grid, rivers=rivers))
    assert_oracle_mesh(voronoi(options, plan), folder)


# -- scenes the oracle does not hold: rivers, lakes, barriers and contacts -------------

OX, OY = 300000.0, 6800000.0


def ring(cx, cy, r, n):
    angle = np.linspace(0, 2 * np.pi, n, endpoint=False)
    points = [(OX + cx + r * np.cos(t), OY + cy + r * np.sin(t)) for t in angle]
    return [*points, points[0]]


def line(*points):
    return [(OX + x, OY + y) for x, y in points]


def scene(name):
    """The families of a scene, as (name, intent, closed, lines, zone_left, zone_right)."""
    if name == "cross":
        return 30.0, [
            (
                "geology",
                "face",
                False,
                [line((300, 0), (300, 120), (310, 200), (300, 300), (300, 400))],
                ["east"],
                ["west"],
            ),
            (
                "rivers",
                "cell",
                False,
                [
                    line(
                        (0, 150),
                        (100, 170),
                        (200, 190),
                        (310, 200),
                        (420, 210),
                        (520, 190),
                        (600, 200),
                    )
                ],
                [],
                [],
            ),
            ("barriers", "face", False, [line((450, 50), (450, 120), (500, 160))], [], []),
        ]
    if name == "lake":
        shore = ring(300, 200, 90, 28)
        return 30.0, [
            ("lakes", "face", True, [shore], [], []),
            ("barriers", "face", False, [shore[3:9]], [], []),
            (
                "rivers",
                "cell",
                False,
                [line((0, 60), (80, 70), (200, 100), (350, 120), (500, 90), (600, 60))],
                [],
                [],
            ),
        ]
    return 25.0, [
        ("lakes", "face", True, [ring(200, 200, 70, 24)], [], []),
        (
            "geology",
            "face",
            False,
            [line((0, 300), (150, 320), (300, 330), (450, 300), (600, 320))],
            ["north"],
            ["south"],
        ),
        (
            "rivers",
            "cell",
            False,
            [line((330, 0), (340, 100), (350, 200), (345, 320), (340, 400))],
            [],
            [],
        ),
        ("barriers", "face", False, [line((400, 100), (480, 100), (540, 140))], [], []),
    ]


def scene_grid(name):
    """Plan and options of a scene: a 600 m by 400 m box on a constant size field."""
    from shapely.geometry import LineString, box

    size, families = scene(name)
    grid = P.RasterGrid(OX, OX + 600.0, OY, OY + 400.0, 10.0, 10.0, 40, 60, CRS)
    lines = tuple(
        P.LineFamily(n, intent, tuple(LineString(x) for x in xs), tuple(zl), tuple(zr), closed)
        for n, intent, closed, xs, zl, zr in sorted(families)
    )
    plan = P.MeshPlan(
        domain=box(OX, OY, OX + 600.0, OY + 400.0),
        grid=grid,
        nominal_size=size,
        lines=lines,
        size_field=P.SizeField(np.full((40, 60), size), grid),
    )
    return MeshOptions(engine="voronoi", cell_size=size), plan


# cells, vertices, face rows and digest of the v2 engine on the same lines
SCENES = {
    "cross": (267, 515, 88, "bc5823d443cba2a7"),
    "lake": (267, 515, 96, "006e89421f53a9e6"),
    "mixed": (384, 719, 132, "e30780f7f0a325e8"),
}


@pytest.mark.parametrize("name", sorted(SCENES))
def test_scene_with_lines_equals_the_v2_mesh(name):
    options, plan = scene_grid(name)
    grid = voronoi(options, plan)
    cells, vertices, rows, expected = SCENES[name]
    assert (grid.n_cells, len(grid.vertices), len(grid.faces.family)) == (cells, vertices, rows)
    assert len(grid.chains) == 1
    assert digest(grid) == expected


def test_a_river_crossing_a_contact_leaves_its_cells_off_the_river():
    _, plan = scene_grid("cross")
    grid = voronoi(MeshOptions(engine="voronoi", cell_size=30.0), plan)
    assert (grid.chains[0].offset_m > 0.0).sum() == 2
    assert grid.chains[0].cells.dtype == np.int64


def test_an_open_lake_shore_adds_its_note():
    _, plan = scene_grid("lake")
    grid = voronoi(MeshOptions(engine="voronoi", cell_size=30.0), plan)
    assert any(note.startswith("lakes: the faces follow 79.4 %") for note in grid.notes)


# -- dual with physical line groups ---------------------------------------------------


def edge_path(tri, a, b):
    """The vertices of the shortest path between two vertices along the triangle edges."""
    neighbours: dict[int, set[int]] = {}
    for t in tri.triangles:
        for i in range(3):
            u, v = int(t[i]), int(t[(i + 1) % 3])
            neighbours.setdefault(u, set()).add(v)
            neighbours.setdefault(v, set()).add(u)
    best, previous, queue = {a: 0.0}, {}, [(0.0, a)]
    while queue:
        d, u = heapq.heappop(queue)
        if u == b:
            break
        if d > best[u]:
            continue
        for v in sorted(neighbours[u]):
            nd = d + float(np.hypot(*(tri.vertices[u] - tri.vertices[v])))
            if nd < best.get(v, 1e99):
                best[v], previous[v] = nd, u
                heapq.heappush(queue, (nd, v))
    path = [b]
    while path[-1] != a:
        path.append(previous[path[-1]])
    return path[::-1]


def as_edges(path):
    return np.array([[path[i], path[i + 1]] for i in range(len(path) - 1)], dtype=np.int64)


@pytest.mark.parametrize(
    ("bundle", "with_lines", "expected"),
    [
        ("patch_test_skewed_triangles_100x40", False, (55, 127, 70, "aa2b99c5899f7d5a")),
        ("patch_test_skewed_triangles_100x40", True, (55, 127, 82, "351b847fa88a4e0d")),
        (
            "linearized_unconfined_drainage_irregular_tri_100x10",
            False,
            (190, 404, 62, "a0332291e6e0d1ce"),
        ),
    ],
)
def test_dual_with_river_and_contact_groups_equals_the_v2_mesh(bundle, with_lines, expected):
    path = BUNDLES / bundle / "mesh_2d.msh"
    if not path.is_file():
        pytest.skip("bundle not on disk")
    from shapely.geometry import LineString

    raw = read_msh(path)
    v = raw.vertices
    ids = np.arange(len(v))
    south = ids[np.argmin(v[:, 1] + 1e-3 * v[:, 0])]
    north = ids[np.argmax(v[:, 1] - 1e-3 * v[:, 0])]
    west = ids[np.argmin(v[:, 0] + 1e-3 * v[:, 1])]
    east = ids[np.argmax(v[:, 0] - 1e-3 * v[:, 1])]
    near = ids[np.argmin(np.hypot(v[:, 0] - v[:, 0].mean() * 0.5, v[:, 1] - v[:, 1].min()))]
    far = ids[np.argmin(np.hypot(v[:, 0] - v[:, 0].mean() * 1.5, v[:, 1] - v[:, 1].max()))]
    labels = {
        "river::r1": as_edges(edge_path(raw, south, north)),
        "interface::east::west": as_edges(edge_path(raw, west, east)),
    }
    triangulation = P.Triangulation(raw.vertices, raw.triangles, labels)
    domain = triangulation_domain(triangulation)
    xmin, ymin, xmax, ymax = domain.bounds
    grid = P.RasterGrid(
        xmin, xmax, ymin, ymax, 1.0, 1.0, round(ymax - ymin), round(xmax - xmin), CRS
    )
    lines = (
        (P.LineFamily("barriers", "face", (LineString(v[edge_path(raw, near, far)]),)),)
        if with_lines
        else ()
    )
    plan = P.MeshPlan(
        domain=domain, grid=grid, nominal_size=10.0, lines=lines, triangulation=triangulation
    )
    result = voronoi(MeshOptions(engine="voronoi"), plan)
    cells, vertices, rows, expected_digest = expected
    assert (result.n_cells, len(result.vertices), len(result.faces.family)) == (
        cells,
        vertices,
        rows,
    )
    assert digest(result) == expected_digest
    assert [c.family for c in result.chains] == ["rivers"]


# -- determinism ----------------------------------------------------------------------


def test_the_same_plan_gives_the_same_mesh_and_another_seed_another_one():
    bounds = (0.0, 0.0, 100.0, 40.0)
    zones = W.band_zones("x", [0.5], ["west_half", "east_half"], bounds, relative=True)
    options, plan = synthetic_plan(bounds, 10.0, 4, 10, zones, 10.0)
    first, second = voronoi(options, plan), voronoi(options, plan)
    assert np.array_equal(first.vertices, second.vertices)
    other = voronoi(options, P.MeshPlan(**{**plan.__dict__, "seed": 1}))
    assert first.seed == 0
    assert other.seed == 1
    assert not np.array_equal(first.centres, other.centres)


def test_the_cells_are_polygons_padded_with_minus_one():
    bounds = (0.0, 0.0, 100.0, 40.0)
    zones = W.band_zones("x", [0.5], ["west_half", "east_half"], bounds, relative=True)
    grid = voronoi(*synthetic_plan(bounds, 10.0, 4, 10, zones, 10.0))
    assert grid.cells.dtype == np.int32
    assert grid.center_kind == "generator"
    assert grid.engine == "voronoi"
    assert (grid.cells[:, :3] >= 0).all()


# -- refusals -------------------------------------------------------------------------


def test_two_coincident_seeds_are_refused():
    from shapely.geometry import box

    domain = box(0.0, 0.0, 10.0, 10.0)
    seeds = np.array([[2.0, 2.0], [2.0, 2.0], [7.0, 7.0]])
    with pytest.raises(MeshError, match=r"HMPY\.E301: .*coincide") as caught:
        tessellate(seeds, 3, domain, voronoi_envelope(domain, 1.0))
    assert caught.value.code == "E301"


def test_seeds_farther_apart_than_the_key_allows_are_refused():
    seeds = np.array([[0.0, 0.0], [1.0e10, 1.0]])
    with pytest.raises(MeshError, match=r"HMPY\.E301: .*span more than 2\^32 cells"):
        morton_order(seeds)


def square_strip(n):
    """A strip of n unit squares as a local grid, with the clipped cells and the seeds."""
    from shapely.geometry import box

    vertices = np.array([[x, y] for y in (0.0, 1.0) for x in range(n + 1)])
    rows = np.array([[i, i + 1, n + 1 + i + 1, n + 1 + i] for i in range(n)], dtype=np.int32)
    seeds = np.array([[i + 0.5, 0.5] for i in range(n)])
    cells = np.array([box(i, 0.0, i + 1, 1.0) for i in range(n)], dtype=object)
    return Grid(vertices, rows, seeds, engine="voronoi"), seeds, cells


def test_a_chain_across_cells_that_do_not_touch_is_gate_g3():
    from hydromodpy.grid import Chain

    local, seeds, cells = square_strip(3)
    chain = Chain("rivers", 0, np.array([0, 2], dtype=np.int64))
    with pytest.raises(
        MeshError, match=r"HMPY\.E301: Voronoi gates failed \(G3: 1\).*not neighbours"
    ):
        check_gates(
            seeds=seeds,
            cells=cells,
            local=local,
            domain_area=3.0,
            frame=local_frame(cells[0]),
            chains=(chain,),
        )


def test_cell_areas_off_the_domain_area_are_gate_g4():
    local, seeds, cells = square_strip(3)
    with pytest.raises(
        MeshError, match=r"HMPY\.E301: Voronoi gates failed \(G4: 1\).*3\.000000 m2 for 4"
    ):
        check_gates(
            seeds=seeds, cells=cells, local=local, domain_area=4.0, frame=local_frame(cells[0])
        )


def test_a_seed_outside_its_cell_is_gate_g0():
    local, seeds, cells = square_strip(3)
    seeds = seeds.copy()
    seeds[1] = [5.0, 5.0]
    with pytest.raises(MeshError, match=r"G0: 1\).*seed 1 .*outside its cell"):
        check_gates(
            seeds=seeds, cells=cells, local=local, domain_area=3.0, frame=local_frame(cells[0])
        )


def test_a_cell_under_the_merge_distance_is_gate_g5():
    from shapely.geometry import Polygon

    sliver = np.array([Polygon([(0, 0), (1e-4, 0), (0, 1e-4)])], dtype=object)
    with pytest.raises(MeshError, match=r"HMPY\.E301: gate G5: 1 cells keep fewer than 3 corners"):
        cell_topology(sliver, local_frame(sliver[0]))


# -- imports --------------------------------------------------------------------------


def test_importing_the_engine_loads_no_heavy_library():
    code = (
        "import sys, hydromodpy.mesh.voronoi;"
        "bad = [m for m in ('scipy', 'shapely', 'rasterio', 'pandas', 'geopandas', 'xarray')"
        " if m in sys.modules];"
        "assert not bad, bad"
    )
    subprocess.run([sys.executable, "-c", code], check=True, timeout=120)
