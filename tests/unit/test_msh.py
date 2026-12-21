"""Mesh files: a `.msh` written is read back as the same triangles, and the refusals."""

from __future__ import annotations

import json
import re
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.errors import MeshError, NotFoundError
from hydromodpy.grid import Grid
from hydromodpy.mesh.inputs import Triangulation
from hydromodpy.mesh.msh import (
    domain_polygon,
    read_bundle,
    read_msh,
    to_vtu,
    triangulation_domain,
    write_msh,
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


def test_write_then_read_gives_the_same_triangulation(tmp_path):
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


# Refusals: one input per row, error class and code.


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
]


@pytest.mark.parametrize(("label", "text", "reason"), REFUSALS)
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


# The domain outline: boundary edges only, holes included, one piece.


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


def test_domain_of_a_triangulation_covers_its_triangles(tmp_path):
    t = read_msh(msh(tmp_path, HEAD + NAMES + BODY))
    domain = triangulation_domain(t)
    assert domain.area == pytest.approx(10000.0)
    corners = t.vertices[t.triangles]
    a, b, c = corners[:, 0], corners[:, 1], corners[:, 2]
    covered = (
        0.5
        * np.abs(
            (b[:, 0] - a[:, 0]) * (c[:, 1] - a[:, 1]) - (b[:, 1] - a[:, 1]) * (c[:, 0] - a[:, 0])
        ).sum()
    )
    assert domain.area == pytest.approx(covered)


def test_two_pieces_have_no_single_domain():
    xy = np.array([[0, 0], [1, 0], [0, 1], [5, 5], [6, 5], [5, 6.0]])
    with pytest.raises(MeshError, match="HMPY.E303: .*more than one polygon"):
        triangulation_domain(Triangulation(xy, np.array([[0, 1, 2], [3, 4, 5]], dtype=np.int64)))


def test_no_boundary_has_no_polygon():
    with pytest.raises(MeshError, match="HMPY.E303: no domain polygon"):
        domain_polygon(np.zeros((3, 2)), np.empty((0, 3), dtype=np.int64))


# The VTU export and the exchange bundle: written, read back, same content.


def two_triangle_grid() -> Grid:
    return Grid(
        vertices=np.array([[0.0, 0.0], [10.0, 0.0], [10.0, 10.0], [0.0, 10.0]]),
        cells=np.array([[0, 1, 2], [0, 2, 3]], dtype=np.int64),
        centres=np.array([[20 / 3, 10 / 3], [10 / 3, 20 / 3]]),
        engine="triangle",
    )


def test_to_vtu_writes_a_grid_read_back_identical(tmp_path):
    import meshio

    grid = two_triangle_grid()
    head = np.array([5.0, 6.0])
    path = to_vtu(grid, tmp_path / "mesh.vtu", cell_data={"head": head})
    back = meshio.read(path)
    np.testing.assert_allclose(back.points[:, :2], grid.vertices)
    assert [block.type for block in back.cells] == ["triangle"]
    np.testing.assert_array_equal(back.cells[0].data, grid.cells)
    np.testing.assert_allclose(back.cell_data["head"][0], head)


def test_to_vtu_refuses_a_cell_array_of_the_wrong_length(tmp_path):
    with pytest.raises(MeshError, match="HMPY.E303: .*one value per cell"):
        to_vtu(two_triangle_grid(), tmp_path / "m.vtu", cell_data={"head": np.zeros(3)})


BUNDLE_METADATA = {
    "schema_version": "mesh_catchment_bundle_v1",
    "files": {"mesh": "mesh_2d.msh"},
}
NODES_CSV = "node_id,x,y\n1,0.0,0.0\n2,10.0,0.0\n3,10.0,10.0\n4,0.0,10.0\n"
CELLS_CSV = (
    "cell_id,geom_type,centroid_x,centroid_y,area_m2,ncvert,n0,n1,n2\n"
    "0,triangle,6.666,3.333,50.0,3,1,2,3\n"
    "1,triangle,3.333,6.666,50.0,3,1,3,4\n"
)
EDGES_CSV = (
    "edge_id,node_a,node_b,cell_a,cell_b,length_m,edge_kind,is_river\n"
    "0,1,2,0,1,10.0,interior,false\n"
    "1,2,3,0,-1,14.142135623730951,boundary,false\n"
)
FRACTIONS_CSV = "cell_id,geology_key,fraction\n0,granite,1.0\n"


def bundle(tmp_path: Path, with_summary: bool = True) -> Path:
    folder = tmp_path / "bundle"
    folder.mkdir()
    (folder / "metadata.json").write_text(json.dumps(BUNDLE_METADATA))
    if with_summary:
        (folder / "mesh_summary.json").write_text(json.dumps({"n_cells": 2}))
    (folder / "mesh_2d.msh").write_text(HEAD + NAMES + BODY)
    (folder / "nodes.csv").write_text(NODES_CSV)
    (folder / "cells.csv").write_text(CELLS_CSV)
    (folder / "edges.csv").write_text(EDGES_CSV)
    (folder / "cell_geology_fractions.csv").write_text(FRACTIONS_CSV)
    return folder


def test_read_bundle_reads_the_tables_back(tmp_path):
    out = read_bundle(bundle(tmp_path))
    assert out["metadata"]["schema_version"] == "mesh_catchment_bundle_v1"
    assert out["mesh_summary"] == {"n_cells": 2}
    assert out["mesh_path"].name == "mesh_2d.msh" and out["mesh_path"].is_file()
    assert out["nodes"]["x"].tolist() == [0.0, 10.0, 10.0, 0.0]
    assert out["cells"]["nodes"].tolist() == [[1, 2, 3], [1, 3, 4]]
    assert out["cells"]["area_m2"].tolist() == [50.0, 50.0]
    # the empty cell_b column reads -1, the boundary edge
    assert out["edges"]["cell_b"].tolist() == [1, -1]
    assert out["edges"]["is_river"].tolist() == [False, False]
    assert out["geology_fractions"]["fraction"].tolist() == [1.0]


def test_read_bundle_without_optional_files(tmp_path):
    folder = bundle(tmp_path, with_summary=False)
    (folder / "mesh_summary.json").unlink(missing_ok=True)
    (folder / "cell_geology_fractions.csv").unlink()
    (folder / "edges.csv").unlink()
    out = read_bundle(folder)
    assert out["mesh_summary"] is None
    assert out["edges"]["edge_id"].size == 0
    assert out["geology_fractions"]["cell_id"].size == 0


def test_read_bundle_refuses_a_folder_without_metadata(tmp_path):
    with pytest.raises(NotFoundError, match="metadata.json"):
        read_bundle(tmp_path / "empty")


def test_read_bundle_refuses_a_table_without_its_required_column(tmp_path):
    folder = bundle(tmp_path)
    (folder / "nodes.csv").write_text("node_id,x\n1,0.0\n")
    with pytest.raises(MeshError, match="HMPY.E303: nodes.csv has no column 'y'"):
        read_bundle(folder)
