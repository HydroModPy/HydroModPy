"""Mesh files: .msh read and write, domain outline, VTU, and mesh bundles."""

from __future__ import annotations

import re
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.errors import MeshError, NotFoundError
from hydromodpy.grid import Grid
from hydromodpy.mesh.msh import (
    domain_polygon,
    read_bundle,
    read_msh,
    to_vtu,
    triangulation_domain,
    write_msh,
)
from hydromodpy.mesh.plan import Triangulation

BUNDLES = Path("/home/bb/.cache/hmp-frozen/74654eb1d/validation_cases/shared/mesh_bundles")
ORACLE = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle/cases/validation"
)

HEAD = "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"
NAMES = '$PhysicalNames\n3\n1 7 "river::1"\n1 8 "west"\n2 9 "zone::domain"\n$EndPhysicalNames\n'
# A 100 m square with a centre node. Node tags are not contiguous on purpose.
BODY = """$Nodes
5
10 0 0 0
20 100 0 0
30 100 100 0
40 0 100 0
50 50 50 0
$EndNodes
$Elements
9
1 1 2 8 1 40 10
2 1 2 7 1 10 20
3 1 2 7 1 20 30
4 1 2 99 1 30 40
5 2 2 9 1 10 20 50
6 2 2 9 1 20 30 50
7 2 2 9 1 30 40 50
8 2 2 9 1 40 10 50
9 3 2 9 1 10 20 30 40
$EndElements
"""


def msh(tmp_path: Path, text: str, name: str = "m.msh") -> Path:
    path = tmp_path / name
    path.write_text(text)
    return path


# bundle, oracle case whose mesh is the same file once assembled by the triangle engine
IDENTITY = [
    (
        "dupuit_circular_island_ocean_irregular_tri_radial_48",
        "dupuit_circular_island_ocean_2d__modflow6_irregular_tri",
    ),
    (
        "boussinesq_circular_island_piecewise_k_irregular_tri_radial_48",
        "boussinesq_circular_island_piecewise_k_2d__modflow6_irregular_tri",
    ),
    (
        "sloping_substratum_irregular_tri_400x50",
        "dupuit_fixed_head_1d__modflow6_irregular_tri",
    ),
    (
        "brutsaert_recession_linearized_deep_irregular_tri_400x30",
        "brutsaert_recession_linearized_deep_1d__modflow6_irregular_tri",
    ),
    (
        "patch_test_skewed_triangles_100x40",
        "patch_test_skewed_triangles__modflow6_irregular_tri",
    ),
    (
        "hantush_recharge_mound_tri_conforming",
        "hantush_recharge_mound_2d__modflow6_irregular_tri",
    ),
    (
        "late_time_unconfined_pumping_irregular_tri_refined_center",
        "late_time_unconfined_pumping_2d__modflow6_irregular_tri",
    ),
    (
        "stream_depletion_glover_balmer_tri_refined_well",
        "stream_depletion_glover_balmer_2d__modflow6_irregular_tri",
    ),
]


@pytest.mark.parametrize(("bundle", "case"), IDENTITY)
def test_bundle_msh_is_the_oracle_mesh(bundle, case):
    msh_file, npz = BUNDLES / bundle / "mesh_2d.msh", ORACLE / case / "mesh.npz"
    if not (msh_file.is_file() and npz.is_file()):
        pytest.skip("oracle or bundle not on disk")
    ref, read = np.load(npz), read_msh(msh_file)
    assert np.array_equal(read.vertices, ref["vertices"])
    assert read.vertices.dtype == ref["vertices"].dtype
    assert np.array_equal(read.triangles, ref["connectivity"])
    assert read.triangles.dtype == ref["connectivity"].dtype


def test_labels_and_node_tags(tmp_path):
    t = read_msh(msh(tmp_path, HEAD + NAMES + BODY))
    assert t.vertices.tolist() == [[0, 0], [100, 0], [100, 100], [0, 100], [50, 50]]
    # the quad (element 9) is not a triangle, tags 10..50 became indices 0..4
    assert t.triangles.tolist() == [[0, 1, 4], [1, 2, 4], [2, 3, 4], [3, 0, 4]]
    assert t.triangles.dtype == np.int64
    # tag 99 is an unnamed group and the surface group has dimension 2
    assert sorted(t.edge_labels) == ["river::1", "west"]
    assert t.edge_labels["river::1"].tolist() == [[0, 1], [1, 2]]
    assert t.edge_labels["west"].tolist() == [[3, 0]]


def test_write_then_read_gives_the_same_arrays(tmp_path):
    original = read_msh(msh(tmp_path, HEAD + NAMES + BODY))
    back = read_msh(write_msh(tmp_path / "w.msh", original))
    assert np.array_equal(back.vertices, original.vertices)
    assert np.array_equal(back.triangles, original.triangles)
    assert back.edge_labels.keys() == original.edge_labels.keys()
    for name, rows in original.edge_labels.items():
        assert np.array_equal(back.edge_labels[name], rows)


def test_float_precision_survives_a_write(tmp_path):
    vertices = np.array([[0.1, 0.2], [1 / 3, 0.0], [0.5, np.sqrt(2)]])
    t = Triangulation(vertices, np.array([[0, 1, 2]], dtype=np.int64))
    assert np.array_equal(read_msh(write_msh(tmp_path / "p.msh", t)).vertices, vertices)


T_JUNCTION = BODY.replace("\n9\n", "\n3\n").split("$Elements")[0] + (
    "$Elements\n3\n1 2 2 9 1 10 20 50\n2 2 2 9 1 20 30 50\n3 2 2 9 1 30 10 50\n$EndElements\n"
)

REFUSALS = [
    ("no format", "$Nodes\n0\n$EndNodes\n", "no $MeshFormat section"),
    ("binary", "$MeshFormat\n2.2 1 8\n$EndMeshFormat\n", "only ASCII format 2.2 is read"),
    ("format 4", "$MeshFormat\n4.1 0 8\n$EndMeshFormat\n", "only ASCII format 2.2 is read"),
    (
        "no triangle",
        HEAD + BODY.split("$Elements")[0] + "$Elements\n0\n$EndElements\n",
        "it holds no triangle",
    ),
    ("no nodes", HEAD + "$Elements\n0\n$EndElements\n", "no $Nodes section"),
    (
        "short node",
        HEAD + "$Nodes\n1\n1 0 0\n$EndNodes\n$Elements\n0\n$EndElements\n",
        "invalid node line",
    ),
    ("unknown node", HEAD + BODY.replace("10 20 50", "10 20 77", 1), "77"),
    (
        "t-junction",
        HEAD
        + "$Nodes\n5\n1 0 0 0\n2 1 0 0\n3 2 0 0\n4 0 1 0\n5 2 1 0\n$EndNodes\n"
        "$Elements\n2\n1 2 2 9 1 1 3 4\n2 2 2 9 1 3 5 4\n$EndElements\n".replace("1 3 4", "1 3 4"),
        None,
    ),
]


@pytest.mark.parametrize(("label", "text", "reason"), [r for r in REFUSALS if r[2]])
def test_unreadable_file_is_refused(tmp_path, label, text, reason):
    with pytest.raises(MeshError, match=rf"HMPY\.E303: .*{re.escape(reason)}") as info:
        read_msh(msh(tmp_path, text))
    assert info.value.code == "E303"
    assert "\n" not in str(info.value)


def test_missing_file_is_refused(tmp_path):
    with pytest.raises(MeshError, match="HMPY.E303: .*cannot be read"):
        read_msh(tmp_path / "none.msh")


def test_t_junction_is_refused_with_its_place(tmp_path):
    # node 2 (1, 0) lies inside the edge 1-3 of the first triangle
    text = (
        HEAD
        + "$Nodes\n5\n1 0 0 0\n2 1 0 0\n3 2 0 0\n4 0 1 0\n5 2 1 0\n$EndNodes\n"
        + "$Elements\n3\n1 2 2 9 1 1 3 4\n2 2 2 9 1 3 5 4\n3 2 2 9 1 2 3 5\n$EndElements\n"
    )
    with pytest.raises(
        MeshError, match=r"HMPY\.E303: .*1 vertices lie inside an edge.*\(1\.000, 0\.000\)"
    ):
        read_msh(msh(tmp_path, text))


def test_duplicate_vertices_warn(tmp_path):
    t = Triangulation(
        np.array([[0, 0], [1, 0], [1, 1], [0, 1], [1, 1.0]]),
        np.array([[0, 1, 2], [0, 2, 3], [0, 2, 4]], dtype=np.int64),
    )
    path = write_msh(tmp_path / "d.msh", t)
    with pytest.warns(UserWarning, match="1 pairs of vertices lie within"):
        read_msh(path)


def test_domain_polygon_square_with_hole():
    # a 3x3 square of nodes, the centre cell removed
    xy = np.array([[i, j] for j in range(4) for i in range(4)], dtype=float)
    cells = [
        [j * 4 + i, j * 4 + i + 1, (j + 1) * 4 + i + 1, (j + 1) * 4 + i]
        for j in range(3)
        for i in range(3)
        if (i, j) != (1, 1)
    ]
    polygon = domain_polygon(xy, np.array(cells))
    assert polygon.area == pytest.approx(8.0)
    assert len(polygon.interiors) == 1


def test_domain_polygon_of_padded_polygons():
    xy = np.array([[0, 0], [2, 0], [2, 1], [0, 1], [1, 2.0]])
    cells = np.array([[0, 1, 2, 3, -1], [3, 2, 4, -1, -1]])
    assert domain_polygon(xy, cells).area == pytest.approx(3.0)


def test_domain_of_a_triangulation(tmp_path):
    t = read_msh(msh(tmp_path, HEAD + NAMES + BODY))
    assert triangulation_domain(t).area == pytest.approx(10000.0)


def test_two_pieces_have_no_single_domain():
    xy = np.array([[0, 0], [1, 0], [0, 1], [5, 5], [6, 5], [5, 6.0]])
    with pytest.raises(MeshError, match="HMPY.E303: .*more than one polygon"):
        triangulation_domain(Triangulation(xy, np.array([[0, 1, 2], [3, 4, 5]], dtype=np.int64)))


def test_no_boundary_has_no_polygon():
    with pytest.raises(MeshError, match="HMPY.E303: no domain polygon"):
        domain_polygon(np.zeros((3, 2)), np.empty((0, 3), dtype=np.int64))


def grid_of(cells: np.ndarray, n: int) -> Grid:
    xy = np.column_stack((np.arange(n, dtype=float), np.arange(n) ** 2 % 5))
    return Grid(vertices=xy, cells=cells, centres=np.zeros((len(cells), 2)), engine="test")


def test_vtu_triangles_round_trip(tmp_path):
    import meshio

    cells = np.array([[0, 1, 2], [1, 2, 3]], dtype=np.int64)
    out = to_vtu(grid_of(cells, 4), tmp_path / "t.vtu", {"head": np.array([1.5, 2.5])})
    back = meshio.read(out)
    assert [b.type for b in back.cells] == ["triangle"]
    assert np.array_equal(back.cells[0].data, cells)
    assert back.cell_data["head"][0].tolist() == [1.5, 2.5]
    assert back.points.shape == (4, 3) and not back.points[:, 2].any()


def test_vtu_polygons_and_components(tmp_path):
    import meshio

    cells = np.array([[0, 1, 2, -1], [1, 2, 3, 4], [2, 3, 4, 5]], dtype=np.int32)
    values = np.arange(6.0).reshape(3, 2)
    out = to_vtu(grid_of(cells, 6), tmp_path / "p.vtu", {"h": values})
    back = meshio.read(out)
    assert [b.type for b in back.cells] == ["polygon", "polygon"]
    assert [len(b.data) for b in back.cells] == [1, 2]
    assert np.array_equal(np.vstack(back.cell_data["h"]), values)


def test_vtu_refuses_a_short_array(tmp_path):
    cells = np.array([[0, 1, 2]], dtype=np.int64)
    with pytest.raises(MeshError, match="HMPY.E303: cell array 'h' has 2 rows for 1 cells"):
        to_vtu(grid_of(cells, 3), tmp_path / "x.vtu", {"h": np.zeros(2)})


DUPUIT = BUNDLES / "dupuit_circular_island_ocean_irregular_tri_radial_48"


@pytest.mark.skipif(not DUPUIT.is_dir(), reason="bundle not on disk")
def test_read_bundle_tables():
    bundle = read_bundle(DUPUIT)
    nodes, cells, edges = bundle["nodes"], bundle["cells"], bundle["edges"]
    assert bundle["metadata"]["bundle_schema_version"] == "mesh_catchment_bundle_v1"
    assert bundle["metadata"]["crs"] == "EPSG:2154"
    assert bundle["mesh_path"] == (DUPUIT / "mesh_2d.msh").resolve()
    assert bundle["mesh_summary"] is not None
    assert len(nodes["x"]) == 625 and len(cells["cell_id"]) == 1200
    assert cells["nodes"].shape == (1200, 3)
    assert cells["nodes"][:2].tolist() == [[0, 1, 2], [0, 2, 3]]
    assert nodes["x"][:2].tolist() == [265705.0, 265725.0]
    assert nodes["z_top"][0] == 12.0
    assert cells["area_m2"][0] == pytest.approx(26.105238)
    assert cells["hydraulic_conductivity_m_s"][0] == 5e-6
    assert cells["storage_coefficient"][0] == 0.1
    assert cells["geology_key"][0] == "ring_1"
    assert edges["cell_b"].dtype == np.int64 and edges["is_river"].dtype == bool
    assert edges["edge_kind"][0] == "internal" and edges["cell_b"][0] == 47
    boundary = edges["edge_kind"] == "boundary"
    assert boundary.any() and (edges["cell_b"][boundary] == -1).all()
    assert bundle["geology_fractions"]["fraction"].dtype == np.float64


@pytest.mark.skipif(not DUPUIT.is_dir(), reason="bundle not on disk")
def test_bundle_nodes_are_the_msh_vertices():
    bundle = read_bundle(DUPUIT)
    t = read_msh(bundle["mesh_path"])
    xy = np.column_stack((bundle["nodes"]["x"], bundle["nodes"]["y"]))
    assert np.allclose(xy, t.vertices, atol=1e-6)
    assert np.array_equal(bundle["cells"]["nodes"], t.triangles)


def write_small_bundle(folder: Path, *, ncvert: bool) -> Path:
    folder.mkdir()
    (folder / "metadata.json").write_text('{"crs": "EPSG:2154", "files": {"mesh": "x.msh"}}')
    (folder / "nodes.csv").write_text("node_id,x,y\n0,0,0\n1,1,0\n2,1,1\n3,0,1\n4,2,1\n")
    head = "cell_id,geom_type,ncvert," if ncvert else "cell_id,geom_type,"
    count = lambda n: f"{n}," if ncvert else ""  # noqa: E731
    (folder / "cells.csv").write_text(
        head
        + "n0,n1,n2,n3,centroid_x,centroid_y,area_m2,z_top_centroid,geology_code\n"
        + f"0,triangle,{count(3)}0,1,2,,0.7,0.3,0.5,4.5,\n"
        + f"1,quad,{count(4)}0,1,2,3,0.5,0.5,1.0,,7\n"
    )
    (folder / "edges.csv").write_text(
        "edge_id,node_a,node_b,cell_a,cell_b,length_m,edge_kind,is_river\n"
        "0,0,2,0,1,1.4,internal,TRUE\n1,0,1,0,,1.0,boundary,false\n"
    )
    return folder


@pytest.mark.parametrize("ncvert", [True, False])
def test_read_bundle_variable_nodes_and_optional_columns(tmp_path, ncvert):
    bundle = read_bundle(write_small_bundle(tmp_path / "b", ncvert=ncvert))
    cells, edges = bundle["cells"], bundle["edges"]
    assert cells["nodes"].tolist() == [[0, 1, 2, -1], [0, 1, 2, 3]]
    assert np.isnan(cells["z_top_centroid"][1]) and cells["z_top_centroid"][0] == 4.5
    assert np.isnan(cells["z_bottom_mean"]).all()
    assert cells["geology_code"].tolist() == [-1, 7]
    assert cells["geology_key"].tolist() == ["", ""]
    assert edges["cell_b"].tolist() == [1, -1]
    assert edges["is_river"].tolist() == [True, False]
    assert bundle["mesh_path"] == (tmp_path / "b" / "x.msh").resolve()
    assert bundle["mesh_summary"] is None
    assert bundle["geology_fractions"]["cell_id"].size == 0


def test_bundle_refusals(tmp_path):
    (tmp_path / "empty").mkdir()
    with pytest.raises(NotFoundError, match=r"HMPY\.E002: .*metadata\.json is missing"):
        read_bundle(tmp_path / "empty")
    bundle = write_small_bundle(tmp_path / "b", ncvert=True)
    (bundle / "nodes.csv").write_text("node_id,x\n0,0\n")
    with pytest.raises(MeshError, match=r"HMPY\.E303: nodes\.csv has no column 'y'"):
        read_bundle(bundle)
