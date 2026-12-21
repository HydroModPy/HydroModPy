"""The stored mesh layout: UGRID arrays, family bit fields, the two family tables, the QA.

Three oracle snapshots of the v2 give the exact arrays (skipped when missing): example_00
(regular, 980 quads, 126 face rows), lake_island (477 triangles, 58 face rows) and the
voronoi dual of an island triangulation (625 polygons of 48 nodes, no face row).
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from hydromodpy.errors import MeshError
from hydromodpy.grid import Chain, FaceTable, Grid
from hydromodpy.mesh import layout
from hydromodpy.mesh.families import (
    box_side_edges,
    edge_lookup,
    face_table,
    stack_faces,
    zone_names,
)
from hydromodpy.mesh.quality import (
    DECLARATIONS,
    nonorthogonality_summary,
    quality,
    quality_warnings,
)

ORACLE = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle/cases/projects"
)
CASES = {
    "example_00": ("example_00/aber_example_00", "regular", "cell_center", (28, 35)),
    "lake_island": ("lake_island/a6_lake_and_wall", "triangle", "vertex_mean", None),
    "voronoi": (
        "regression_mesh_net/mesh_net_island_voronoi",
        "voronoi",
        "generator",
        None,
    ),
}
FACE_COLUMNS = ("family", "cell_a", "cell_b", "node_a", "node_b", "zone_left", "zone_right")


def oracle_grid(name: str) -> tuple[Grid, np.lib.npyio.NpzFile, str]:
    import pandas as pd

    case, engine, kind, shape = CASES[name]
    folder = ORACLE / case
    if not (folder / "mesh.npz").exists():
        pytest.skip(f"oracle snapshot {case} is missing")
    m = np.load(folder / "mesh.npz")
    table = None
    if "faces/family" in m.files:
        rows = pd.read_parquet(folder / "tables" / "mesh_face_families.parquet")
        table = FaceTable(
            tuple(dict.fromkeys(rows.family)), *(m[f"faces/{c}"] for c in FACE_COLUMNS)
        )
    grid = Grid(
        vertices=m["vertices"],
        cells=m["connectivity"],
        centres=m["centers"],
        engine=engine,
        shape=shape,
        center_kind=kind,
        faces=table,
    )
    return grid, np.load(folder / "fields.npz"), str(folder)


@pytest.mark.parametrize("name", list(CASES))
def test_ugrid_arrays_equal_the_v2_store(name):
    grid, fields, _ = oracle_grid(name)
    arrays = layout.ugrid(grid, crs_variable=name == "example_00")
    assert "face_zone" not in arrays
    for key, value in arrays.items():
        expected = fields[f"mesh|{key}"]
        assert value.dtype == expected.dtype, key
        assert value.shape == expected.shape, key
        assert np.array_equal(value, expected), key


def test_the_crs_variable_is_explicit():
    grid, fields, _ = oracle_grid("lake_island")
    assert "mesh|crs" not in fields.files
    assert "crs" not in layout.ugrid(grid)
    assert layout.ugrid(grid, crs_variable=True)["crs"].dtype == np.int32


@pytest.mark.parametrize("name", ["example_00", "lake_island"])
def test_face_family_rows_equal_the_v2_table(name):
    import pandas as pd

    grid, _, folder = oracle_grid(name)
    stored = pd.read_parquet(Path(folder) / "tables" / "mesh_face_families.parquet")
    rows = layout.face_family_rows(grid)
    assert list(rows.columns) == [c for c in stored.columns if c != "sim_id"]
    pd.testing.assert_frame_equal(rows, stored.drop(columns="sim_id"), check_dtype=True)


def test_lake_island_family_names_and_flags():
    grid, _, _ = oracle_grid("lake_island")
    names = (
        "barriers",
        "lakes",
        "boundary:west",
        "boundary:east",
        "boundary:south",
        "boundary:north",
    )
    assert layout.cell_family_names(grid) == names
    attrs = layout.ugrid_attrs(grid)["face_family"]
    assert attrs["flag_masks"] == [1, 2, 4, 8, 16, 32]
    assert (
        attrs["flag_meanings"]
        == "barriers lakes boundary_west boundary_east boundary_south boundary_north"
    )
    assert attrs["family_names"] == list(names)
    group = layout.ugrid_attrs(grid)["mesh"]
    assert group == {"engine": "triangle", "start_index": 0, "n_nodes": 254, "n_cells": 477}
    assert layout.ugrid_attrs(grid)["face_x"]["center_kind"] == "vertex_mean"


def test_group_attributes_carry_the_seed_the_crs_and_the_shape():
    import dataclasses

    grid, _, _ = oracle_grid("example_00")
    grid = dataclasses.replace(grid, seed=7, crs="EPSG:2154")
    group = layout.ugrid_attrs(grid, crs_variable=True)
    assert group["mesh"]["engine_seed"] == 7
    assert group["mesh"]["crs"] == "EPSG:2154"
    assert group["mesh"]["structured_shape"] == [28, 35]
    assert group["topology"]["grid_mapping"] == "crs"
    assert "grid_mapping" not in layout.ugrid_attrs(grid)["topology"]


def test_box_side_edges_rebuild_the_oracle_boundary_rows():
    import dataclasses

    grid, _, _ = oracle_grid("lake_island")
    bare = dataclasses.replace(grid, faces=None)
    rebuilt = face_table(box_side_edges(bare, edge_lookup(bare.vertices, bare.cells)))
    stored = grid.faces
    tail = stored.family.size - rebuilt.family.size
    assert rebuilt.names == ("boundary:west", "boundary:east", "boundary:south", "boundary:north")
    assert np.array_equal(rebuilt.family + 2, stored.family[tail:])
    for column in FACE_COLUMNS[1:]:
        assert np.array_equal(getattr(rebuilt, column), getattr(stored, column)[tail:]), column
        assert getattr(rebuilt, column).dtype == getattr(stored, column).dtype, column


def test_stack_faces_keeps_dtypes_and_a_family_without_rows():
    table = stack_faces(
        [
            ("rivers", {"cell_a": [], "cell_b": [], "node_a": [], "node_b": []}),
            ("lakes", {"cell_a": [3, 4], "cell_b": [4, -1], "node_a": [1, 2], "node_b": [2, 3]}),
        ]
    )
    assert table.names == ("rivers", "lakes")
    assert table.family.tolist() == [1, 1]
    assert (table.family.dtype, table.cell_a.dtype, table.zone_left.dtype) == (
        np.int16,
        np.int64,
        np.int32,
    )
    assert table.zone_left.tolist() == [-1, -1]


def test_stack_faces_refusals():
    row = {"cell_a": [0], "cell_b": [-1], "node_a": [0], "node_b": [1]}
    with pytest.raises(MeshError, match="face family names repeat"):
        stack_faces([("a", row), ("a", row)])
    with pytest.raises(MeshError, match="cell_a must be a cell id"):
        stack_faces([("a", {**row, "cell_a": [-1]})])
    assert face_table([]) is None


def test_zone_names_are_sorted_over_both_sides():
    from hydromodpy.mesh.plan import LineFamily

    lines = (
        LineFamily("geology", "face", (), zone_left=("granite", "schist"), zone_right=("schist",)),
        LineFamily("lakes", "face", (), zone_left=("lake",), zone_right=("land",)),
    )
    assert zone_names(lines) == ("granite", "lake", "land", "schist")


def triangle_pair() -> Grid:
    return Grid(
        vertices=np.array([[0.0, 0.0], [10.0, 0.0], [10.0, 10.0], [0.0, 10.0]]),
        cells=np.array([[0, 1, 2], [0, 2, 3]], dtype=np.int64),
        centres=np.array([[20 / 3, 10 / 3], [10 / 3, 20 / 3]]),
        engine="triangle",
    )


def test_family_bits_chains_come_first_and_a_name_owns_one_bit():
    import dataclasses

    grid = dataclasses.replace(
        triangle_pair(),
        chains=(Chain("rivers", 0, np.array([1])), Chain("rivers", 1, np.array([0, 1]))),
        faces=stack_faces(
            [
                ("lakes", {"cell_a": [0], "cell_b": [1], "node_a": [0], "node_b": [2]}),
                ("rivers", {"cell_a": [0], "cell_b": [-1], "node_a": [0], "node_b": [1]}),
            ]
        ),
    )
    assert layout.cell_family_names(grid) == ("rivers", "lakes")
    assert layout.edge_family_names(grid) == ("lakes", "rivers")
    assert layout.cell_family_bits(grid).tolist() == [3, 3]
    assert layout.edge_family_bits(grid).tolist() == [2, 1, 0, 0, 0]
    assert layout.ugrid(grid)["face_family"].dtype == np.int32


def test_a_face_row_off_the_mesh_edges_is_refused():
    import dataclasses

    grid = dataclasses.replace(
        triangle_pair(),
        faces=stack_faces(
            [("lakes", {"cell_a": [0], "cell_b": [-1], "node_a": [1], "node_b": [3]})]
        ),
    )
    with pytest.raises(MeshError, match=r"joins nodes \(1, 3\), which are not an edge"):
        layout.face_row_edges(grid)


def test_more_than_31_families_and_clashing_flag_names_are_refused():
    names = tuple(f"f{i}" for i in range(32))
    with pytest.raises(MeshError, match="at most 31 families"):
        layout._checked(names)
    with pytest.raises(MeshError, match="collide once made CF-safe"):
        layout.cf_flag_meanings(("boundary:west", "boundary_west"))


def test_zone_array_and_its_attributes_appear_with_zones():
    import dataclasses

    grid = dataclasses.replace(
        triangle_pair(), cell_zone=np.array([0, -1], dtype=np.int32), zone_names=("granite",)
    )
    assert layout.ugrid(grid)["face_zone"].tolist() == [0, -1]
    assert layout.ugrid_attrs(grid)["face_zone"]["zone_names"] == ["granite"]


def test_cell_family_rows_are_typed_with_and_without_chains():
    import dataclasses

    empty = layout.cell_family_rows(triangle_pair())
    assert len(empty) == 0
    assert [str(t) for t in empty.dtypes] == ["object", "int32", "int32", "int32", "float64"]
    grid = dataclasses.replace(
        triangle_pair(),
        chains=(
            Chain("rivers", 4, np.array([1, 0]), np.array([0.0, 2.5])),
            Chain("rivers", 5, np.array([0])),
        ),
    )
    rows = layout.cell_family_rows(grid)
    assert rows.family.tolist() == ["rivers"] * 3
    assert rows.chain_id.tolist() == [4, 4, 5]
    assert rows.position.tolist() == [0, 1, 0]
    assert rows.cell_id.tolist() == [1, 0, 0]
    assert rows.offset_m.tolist()[:2] == [0.0, 2.5] and np.isnan(rows.offset_m[2])
    assert [str(t) for t in rows.dtypes] == ["object", "int32", "int32", "int32", "float64"]


def test_face_family_rows_without_a_table_are_empty_and_typed():
    rows = layout.face_family_rows(triangle_pair())
    assert len(rows) == 0
    assert [str(t) for t in rows.dtypes[["face_row", "edge_id", "cell_b"]]] == ["int32"] * 3


# Numbers of the v2 QA stored with the lake_island run.
LAKE_QA = {
    "n_cells": 477,
    "area_sum_m2": 372100.0,
    "n_degenerate_faces": 0,
    "n_duplicate_vertices_in_cells": 0,
    "n_concave_cells": 0,
}


def test_quality_of_lake_island_equals_the_v2_report():
    from shapely.geometry import box

    grid, _, _ = oracle_grid("lake_island")
    qa = quality(grid, box(*grid.vertices.min(0), *grid.vertices.max(0))).as_dict()
    for key, value in LAKE_QA.items():
        assert qa[key] == value, key
    assert qa["area_quantiles_m2"]["p50"] == pytest.approx(462.2577383900801, rel=1e-13)
    assert qa["nonorthogonality_deg"]["p95"] == pytest.approx(17.36871572392044, rel=1e-13)
    assert qa["min_angle_deg"]["min"] == pytest.approx(26.565051177078033, rel=1e-13)
    assert qa["bisection_offset"]["n_cells_gt_0_25"] == 2.0
    assert qa["min_face_length_m"] == pytest.approx(0.03391868316694007, rel=1e-13)
    assert qa["extras"] == {
        "side_center_offset_m_p50": pytest.approx(20.170654930608748, rel=1e-13)
    }
    assert qa["families"]["boundary:west"] == {"faces": 7.0, "length_m": 610.0}
    assert qa["families"]["barriers"]["faces"] == 15.0
    assert qa["declarations"] == DECLARATIONS["triangle"]
    (warning,) = quality_warnings(quality(grid))
    assert warning.startswith("2 of 477 cells have a face crossed by the line of the two centres")


def test_nonorthogonality_of_the_voronoi_dual_is_nil():
    grid, _, _ = oracle_grid("voronoi")
    summary = nonorthogonality_summary(grid, centres=grid.centres)
    assert summary["n"] == 1248.0
    assert summary["max"] == pytest.approx(0.000194262, abs=1e-9)
    assert summary["frac_gt_30"] == 0.0


def test_quality_needs_declarations_for_an_unknown_engine():
    import dataclasses

    grid = dataclasses.replace(triangle_pair(), engine="custom")
    with pytest.raises(MeshError, match="HMPY.E303: no declarations for engine 'custom'"):
        quality(grid)
    states = {"graded": False, "exact_faces": False, "deterministic": True, "needs_cache": False}
    assert quality(grid, declarations=states).n_cells == 2


def test_quality_warns_on_sharp_triangles():
    sliver = Grid(
        vertices=np.array([[0.0, 0.0], [10.0, 0.0], [5.0, 1.0]]),
        cells=np.array([[0, 1, 2]]),
        centres=np.array([[5.0, 1 / 3]]),
        engine="triangle",
    )
    (message,) = quality_warnings(quality(sliver))
    assert message.startswith("1 of 1 cells are triangles with a corner under 20 degrees")
