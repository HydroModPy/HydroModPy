"""The stored mesh layout: UGRID arrays, family bit fields, the two family tables, the QA."""

from __future__ import annotations

import dataclasses

import numpy as np
import pytest

from hydromodpy.errors import MeshError
from hydromodpy.grid import Chain, Grid, edge_ids, geometry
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


def triangle_pair() -> Grid:
    return Grid(
        vertices=np.array([[0.0, 0.0], [10.0, 0.0], [10.0, 10.0], [0.0, 10.0]]),
        cells=np.array([[0, 1, 2], [0, 2, 3]], dtype=np.int64),
        centres=np.array([[20 / 3, 10 / 3], [10 / 3, 20 / 3]]),
        engine="triangle",
    )


def quads() -> Grid:
    nrow, ncol, dx, dy = 2, 3, 10.0, 20.0
    nodes = [(i * dx, (nrow - j) * dy) for j in range(nrow + 1) for i in range(ncol + 1)]
    cells = []
    for r in range(nrow):
        for c in range(ncol):
            nw = r * (ncol + 1) + c
            cells.append([nw, nw + 1, nw + ncol + 2, nw + ncol + 1])
    vertices = np.array(nodes, dtype=float)
    return Grid(
        vertices=vertices,
        cells=np.array(cells, dtype=np.int64),
        centres=vertices[cells].mean(axis=1),
        engine="regular",
        shape=(nrow, ncol),
    )


def with_families(grid: Grid) -> Grid:
    rows = stack_faces(
        [
            ("lakes", {"cell_a": [0], "cell_b": [1], "node_a": [0], "node_b": [2]}),
            ("rivers", {"cell_a": [0], "cell_b": [-1], "node_a": [0], "node_b": [1]}),
        ]
    )
    return dataclasses.replace(
        grid,
        chains=(Chain("rivers", 4, np.array([1, 0]), np.array([0.0, 2.5])),),
        faces=rows,
    )


# -- the UGRID arrays -----------------------------------------------------------------------------


def test_ugrid_holds_the_mesh_arrays_with_their_dtypes():
    grid = with_families(triangle_pair())
    arrays = layout.ugrid(grid)
    assert set(arrays) == set(layout.DIMENSIONS) - {"crs", "face_zone"}
    assert arrays["vertices"].shape == (4, 3) and not arrays["vertices"][:, 2].any()
    assert arrays["node_x"].tolist() == [0.0, 10.0, 10.0, 0.0]
    assert arrays["face_node_connectivity"].dtype == np.int32
    assert arrays["face_node_connectivity"].tolist() == [[0, 1, 2], [0, 2, 3]]
    np.testing.assert_array_equal(arrays["face_x"], grid.centres[:, 0])
    assert arrays["edge_node_connectivity"].dtype == np.int32
    assert arrays["edge_face_connectivity"].dtype == np.int32
    assert arrays["topology"].shape == ()
    geo = geometry(grid)
    np.testing.assert_array_equal(arrays["edge_node_connectivity"], geo.edge_nodes)
    np.testing.assert_array_equal(arrays["edge_face_connectivity"], geo.edge_cells)
    # the cell bit field is the family of each cell
    bits = arrays["face_family"]
    assert bits.dtype == np.int32
    assert layout.cell_family_names(grid) == ("rivers", "lakes")
    assert (bits[0] & 1) and (bits[1] & 1) and (bits[0] & 2) and (bits[1] & 2)
    # the edge bit field is set on the edges of the face rows
    edge_bits = arrays["edge_family"]
    rows = layout.face_row_edges(grid)
    assert rows.tolist() == [edge_ids(grid, [0], [2])[0], edge_ids(grid, [0], [1])[0]]
    # edge_family_names are the face table names: lakes is bit 0, rivers bit 1
    assert edge_bits[rows[0]] & 1 and edge_bits[rows[1]] & 2 and edge_bits.sum() == 3


def test_ugrid_zone_and_crs_appear_only_when_the_grid_has_them():
    grid = dataclasses.replace(
        triangle_pair(), cell_zone=np.array([0, -1], dtype=np.int32), zone_names=("granite",)
    )
    arrays = layout.ugrid(grid)
    assert arrays["face_zone"].tolist() == [0, -1]
    assert "crs" not in layout.ugrid(grid)
    assert layout.ugrid(grid, crs_variable=True)["crs"].dtype == np.int32
    attrs = layout.ugrid_attrs(grid, crs_variable=True)
    assert attrs["face_zone"]["zone_names"] == ["granite"]
    assert attrs["topology"]["grid_mapping"] == "crs"
    assert "grid_mapping" not in layout.ugrid_attrs(grid)["topology"]
    group = attrs["mesh"]
    assert group["engine"] == "triangle" and group["n_cells"] == 2 and group["n_nodes"] == 4
    assert group["start_index"] == 0
    seeded = dataclasses.replace(quads(), seed=7, crs="EPSG:2154")
    group = layout.ugrid_attrs(seeded, crs_variable=True)["mesh"]
    assert group["engine_seed"] == 7 and group["crs"] == "EPSG:2154"
    assert group["structured_shape"] == [2, 3]
    assert layout.ugrid_attrs(seeded)["face_x"]["center_kind"] == "cell_center"


def test_family_names_and_flag_meanings_are_cf_safe():
    grid = with_families(triangle_pair())
    attrs = layout.ugrid_attrs(grid)
    assert attrs["face_family"]["flag_masks"] == [1, 2]
    assert attrs["face_family"]["flag_meanings"] == "rivers lakes"
    assert attrs["face_family"]["family_names"] == ["rivers", "lakes"]
    assert layout.edge_family_names(grid) == ("lakes", "rivers")
    with pytest.raises(MeshError, match="collide once made CF-safe"):
        layout.cf_flag_meanings(("boundary:west", "boundary_west"))


def test_box_side_edges_rebuild_the_boundary_rows():
    grid = with_families(triangle_pair())
    bare = dataclasses.replace(grid, faces=None)
    rebuilt = face_table(box_side_edges(bare, edge_lookup(bare.vertices, bare.cells)))
    assert rebuilt.names == ("boundary:west", "boundary:east", "boundary:south", "boundary:north")
    geo = geometry(bare)
    outer = np.flatnonzero(geo.edge_cells[:, 1] < 0)
    assert rebuilt.family.size == outer.size  # every boundary edge is in one side family
    for name in rebuilt.names:
        rows = rebuilt.family == rebuilt.names.index(name)
        assert (rebuilt.cell_b[rows] == -1).all()
        assert (rebuilt.cell_a[rows] >= 0).all()


# -- the two family tables ------------------------------------------------------------------------


def test_face_family_rows_mirror_the_face_table():
    grid = with_families(triangle_pair())
    rows = layout.face_family_rows(grid)
    assert list(rows.columns) == [
        "face_row",
        "family",
        "edge_id",
        "node_a",
        "node_b",
        "cell_a",
        "cell_b",
        "zone_left",
        "zone_right",
    ]
    assert rows.family.tolist() == ["lakes", "rivers"]
    assert rows.edge_id.tolist() == layout.face_row_edges(grid).tolist()
    assert rows.cell_a.tolist() == [0, 0] and rows.cell_b.tolist() == [1, -1]
    assert rows.zone_left.tolist() == [None, None]
    empty = layout.face_family_rows(triangle_pair())
    assert len(empty) == 0
    assert [str(t) for t in empty.dtypes[["face_row", "edge_id", "cell_b"]]] == ["int32"] * 3


def test_cell_family_rows_list_the_chains_in_order():
    grid = with_families(triangle_pair())
    rows = layout.cell_family_rows(grid)
    assert rows.family.tolist() == ["rivers", "rivers"]
    assert rows.chain_id.tolist() == [4, 4]
    assert rows.position.tolist() == [0, 1]
    assert rows.cell_id.tolist() == [1, 0]
    assert rows.offset_m.tolist() == [0.0, 2.5]
    empty = layout.cell_family_rows(triangle_pair())
    assert len(empty) == 0
    assert [str(t) for t in empty.dtypes] == ["object", "int32", "int32", "int32", "float64"]


# -- refusals -------------------------------------------------------------------------------------


REFUSALS = [
    (
        "a face row off the mesh edges",
        lambda: layout.face_row_edges(
            dataclasses.replace(
                triangle_pair(),
                faces=stack_faces(
                    [("lakes", {"cell_a": [0], "cell_b": [-1], "node_a": [1], "node_b": [3]})]
                ),
            )
        ),
        r"joins nodes \(1, 3\), which are not an edge",
    ),
    (
        "more than 31 families",
        lambda: layout.cell_family_names(
            dataclasses.replace(
                triangle_pair(),
                chains=tuple(Chain(f"f{i}", i, np.array([0], dtype=np.int64)) for i in range(32)),
            )
        ),
        "at most 31 families",
    ),
    (
        "repeated family names",
        lambda: stack_faces(
            [("a", {"cell_a": [0], "cell_b": [-1], "node_a": [0], "node_b": [1]})] * 2
        ),
        "face family names repeat",
    ),
    (
        "a negative cell_a",
        lambda: stack_faces(
            [("a", {"cell_a": [-1], "cell_b": [-1], "node_a": [0], "node_b": [1]})]
        ),
        "cell_a must be a cell id",
    ),
]


@pytest.mark.parametrize(("name", "call", "message"), REFUSALS)
def test_refusals(name, call, message):
    with pytest.raises(MeshError, match=message) as info:
        call()
    assert "\n" not in str(info.value)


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
    assert face_table([]) is None


def test_zone_names_are_sorted_over_both_sides():
    from hydromodpy.mesh.inputs import LineFamily

    lines = (
        LineFamily("geology", "face", (), zone_left=("granite", "schist"), zone_right=("schist",)),
        LineFamily("lakes", "face", (), zone_left=("lake",), zone_right=("land",)),
    )
    assert zone_names(lines) == ("granite", "lake", "land", "schist")


# -- the QA ---------------------------------------------------------------------------------------


def test_quality_of_a_square_grid_is_orthogonal_and_closes_its_area():
    grid = quads()
    qa = quality(grid)
    assert qa.n_cells == 6
    assert qa.area_sum_m2 == pytest.approx(6 * 200.0)
    assert qa.nonorthogonality_deg["max"] == pytest.approx(0.0, abs=1e-9)
    assert qa.n_concave_cells == 0 and qa.n_degenerate_faces == 0
    assert qa.declarations == DECLARATIONS["regular"]
    assert quality_warnings(qa) == ()
    assert nonorthogonality_summary(grid)["max"] == pytest.approx(0.0, abs=1e-9)


def test_quality_measures_the_domain_area_error():
    from shapely.geometry import box

    grid = quads()
    qa = quality(grid, box(0, 0, 30, 40))
    assert qa.domain_area_m2 == pytest.approx(1200.0)
    assert qa.area_sum_rel_error == pytest.approx(0.0)
    qa = quality(grid, box(0, 0, 30, 80))
    assert qa.area_sum_rel_error == pytest.approx(0.5)


def test_quality_warns_on_sharp_triangles():
    sliver = Grid(
        vertices=np.array([[0.0, 0.0], [10.0, 0.0], [5.0, 1.0]]),
        cells=np.array([[0, 1, 2]]),
        centres=np.array([[5.0, 1 / 3]]),
        engine="triangle",
    )
    (message,) = quality_warnings(quality(sliver))
    assert message.startswith("1 of 1 cells are triangles with a corner under 20 degrees")


def test_quality_uses_neutral_defaults_for_an_unknown_engine():
    grid = dataclasses.replace(triangle_pair(), engine="custom")
    qa = quality(grid)
    assert qa.n_cells == 2
    assert qa.declarations == {"graded": False, "exact_faces": False, "deterministic": False}
    states = {"graded": False, "exact_faces": False, "deterministic": True}
    assert quality(grid, declarations=states).declarations == states
    assert set(DECLARATIONS) == {"regular", "triangle", "voronoi", "catchment"}


def test_cell_quality_returns_the_eight_per_cell_measures():
    from hydromodpy.mesh.quality import cell_quality

    grid = quads()
    fields = cell_quality(grid)
    assert set(fields) == {
        "cell_area",
        "neighbour_ratio",
        "center_offset",
        "nonorthogonality",
        "bisection_offset",
        "min_angle",
        "max_angle",
        "concavity",
    }
    for values in fields.values():
        assert values.shape == (grid.n_cells,)
    assert np.allclose(fields["cell_area"], 200.0)
    assert np.allclose(fields["neighbour_ratio"], 1.0)
    assert np.allclose(fields["center_offset"], 0.0)
    assert np.allclose(fields["nonorthogonality"], 0.0)
    assert np.allclose(fields["bisection_offset"], 0.0)
    assert np.allclose(fields["min_angle"], 90.0)
    assert np.allclose(fields["max_angle"], 90.0)
    assert np.allclose(fields["concavity"], 0.0)

    # One concave arrow polygon: reflex corner of 270 deg gives concavity of 90 deg.
    concave = Grid(
        vertices=np.array([[0.0, 0.0], [10.0, 0.0], [5.0, 5.0], [10.0, 10.0], [0.0, 10.0]]),
        cells=np.array([[0, 1, 2, 3, 4]]),
        centres=np.array([[2.0, 5.0]]),
        engine="voronoi",
    )
    concave_fields = cell_quality(concave)
    assert concave_fields["max_angle"][0] == pytest.approx(270.0)
    assert concave_fields["concavity"][0] == pytest.approx(90.0)


def test_the_per_edge_and_per_cell_quality_measures_are_public():
    """The results step reads the five measures by their public names on each cell."""
    from hydromodpy.mesh.quality import (
        cell_angle_range,
        cell_edge_max,
        edge_bisection_offset,
        edge_nonorthogonality,
        edge_size_ratio,
    )

    grid = quads()
    geo = geometry(grid)
    vertices = np.asarray(grid.vertices, dtype=float)
    centres = np.asarray(grid.centres, dtype=float)
    interior = geo.edge_cells[:, 1] >= 0
    # A quad grid: equal cell sizes, faces crossed in their middle, no angle spread.
    assert np.allclose(edge_size_ratio(geo)[interior], 1.0)
    angles = edge_nonorthogonality(centres, vertices, geo, interior & (geo.edge_length > 0.0))
    assert np.allclose(angles[~np.isnan(angles)], 0.0)
    offsets = edge_bisection_offset(centres, vertices, geo, interior)
    offsets = offsets[~np.isnan(offsets)]
    assert np.allclose(offsets, 0.0)
    per_cell = cell_edge_max(geo, edge_bisection_offset(centres, vertices, geo, interior))
    assert np.allclose(per_cell[~np.isnan(per_cell)], 0.0)
    smallest, largest = cell_angle_range(geo.padded, vertices)
    assert np.allclose(smallest, 90.0) and np.allclose(largest, 90.0)
