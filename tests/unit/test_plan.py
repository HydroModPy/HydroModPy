"""Laws of the mesh planner: resampling, cleanup, smoothing, families and whole plans.

Each test states the law it checks, on a small table of cases: a resampled line keeps
its ends and its length within one local size, spacing stays within the gradation
bound, a plan keeps the holes of its domain, a lumped engine gets the catchment.
"""

from __future__ import annotations

import numpy as np
import pytest
from hypothesis import given
from hypothesis import strategies as st
from shapely.geometry import LineString, Point, Polygon, box

from hydromodpy.mesh import linework as W
from hydromodpy.mesh import plan as P
from hydromodpy.mesh.inputs import (
    GeologyLines,
    LineFamily,
    MeshInputs,
    RasterGrid,
    SizeField,
    Triangulation,
    sample,
)
from hydromodpy.mesh.options import MeshOptions

CRS = 'PROJCS["test",GEOGCS["test"]]'


def grid(n: int, pixel: float) -> RasterGrid:
    return RasterGrid(0.0, n * pixel, 0.0, n * pixel, pixel, pixel, n, n, CRS)


def inputs(g: RasterGrid, **members) -> MeshInputs:
    return MeshInputs(**{"domain": box(0, 0, g.xmax, g.ymax), "grid": g, **members})


def size_const(xy: np.ndarray) -> np.ndarray:
    return np.full(len(xy), 10.0)


def size_ramp(xy: np.ndarray) -> np.ndarray:
    return 10.0 + xy[:, 0] / 10.0


def segment_lengths(line: LineString) -> np.ndarray:
    coords = np.asarray(line.coords)
    return np.hypot(*np.diff(coords, axis=0).T)


# -- resampling at the local size ------------------------------------------------------


RESAMPLE_CASES = [
    pytest.param([(0, 0), (100, 0)], size_const, False, id="constant_size"),
    pytest.param([(0, 0), (100, 0)], size_ramp, False, id="ramp"),
    pytest.param([(0, 0), (20, 0)], size_const, True, id="short_ring"),
    pytest.param([(0, 0), (7, 0)], size_const, False, id="shorter_than_a_cell"),
    pytest.param([(0, 0), (60, 80), (160, 80)], size_ramp, False, id="bent_ramp"),
]


@pytest.mark.parametrize(("line", "size_at", "ring"), RESAMPLE_CASES)
def test_a_resampled_line_keeps_its_ends_and_its_length(line, size_at, ring):
    piece = LineString(line)
    inner, positions, _ = W.positions_at_local_size(piece, 2.5, size_at, ring=ring)
    if inner:
        # the new vertices lie strictly inside the piece, in order along it
        assert np.all(np.diff(positions) > 0.0)
        assert positions[0] > 0.0 and positions[-1] < piece.length
        rebuilt = LineString([line[0], *inner, line[-1]])
        # the chords shorten the line by less than one local size
        assert abs(rebuilt.length - piece.length) <= float(size_at(np.asarray(line)).max())


@given(
    length=st.floats(20.0, 400.0),
    start=st.floats(-50.0, 50.0),
    slope=st.floats(0.0, 0.5),
)
def test_spacing_stays_within_the_gradation_bound(length, start, slope):
    """Between two fixed nodes, no segment is shorter than 0.8 local cell."""
    line = LineString([(start, 0.0), (start + length, 0.0)])

    def size_at(xy: np.ndarray) -> np.ndarray:
        return 10.0 + slope * xy[:, 0] / 10.0

    inner, _, _ = W.positions_at_local_size(line, 2.5, size_at, ring=False)
    if not inner:
        return
    points = np.vstack([line.coords[0], np.asarray(inner), line.coords[-1]])
    lengths = np.hypot(*np.diff(points, axis=0).T)
    sizes = size_at(points[:-1])
    assert np.all(lengths >= 0.8 * sizes - 1.0e-9)


def test_a_whole_short_edge_between_fixed_nodes_is_kept():
    inner, positions, short = W.positions_at_local_size(
        LineString([(0, 0), (7, 0)]), 2.5, size_const, ring=False
    )
    assert inner == [] and short == 1


# -- the size field is sampled bilinearly ------------------------------------------------


def test_the_size_field_is_sampled_bilinearly():
    g = RasterGrid(0.0, 620.0, 0.0, 620.0, 20.0, 20.0, 31, 31, CRS)
    xs = (np.arange(31) + 0.5) * 20.0
    sf = SizeField(values=np.tile(20.0 + 0.04 * xs, (31, 1)), grid=g)
    sampled = sample(sf, np.array([[100.0, 100.0], [300.5, 20.0]]))
    # at a pixel centre the value is the pixel's; between centres it is the mean
    assert sampled[0] == pytest.approx(24.0)
    assert sampled[1] == pytest.approx(0.5 * (32.02 + 32.06), rel=1e-3)


# -- cleanup ---------------------------------------------------------------------------


def dirty_inputs() -> MeshInputs:
    domain = Polygon(
        [(0, 0), (0.3, 0), (1000, 0), (1000, 1000), (0, 1000)],
        [
            [(20, 20), (22, 20), (22, 22), (20, 22)],
            [(600, 600), (700, 600), (700, 700), (600, 700)],
        ],
    )
    lake = Polygon([(100, 700), (100.3, 700), (300, 700), (300, 900), (100, 900)])
    rivers = (
        LineString([(500, 0), (500, 300), (500, 500)]),
        LineString([(100, 100), (100.3, 100), (400, 100)]),
        LineString([(200, 300), (200, 699.5)]),
    )
    contact = GeologyLines((LineString([(900, 0.7), (900, 1000)]),), ("a",), ("b",))
    return inputs(
        grid(100, 10.0),
        domain=domain,
        lakes=(("lake", lake),),
        rivers=rivers,
        barriers=(("wall", LineString([(700, 0.5), (700, 400)])),),
        geology=contact,
    )


def test_close_vertices_merge_and_a_shared_vertex_stays():
    cleaned = W.clean_lines(dirty_inputs(), MeshOptions(), 1.0)
    # the 0.3 m stubs of the domain, the lake and the river are merged away
    assert all(
        np.hypot(*np.diff(np.asarray(g.exterior.coords), axis=0).T).min() >= 1.0
        for g in (cleaned.domain, cleaned.lakes[0][1])
    )
    # the wall end at (700, 0.5) lies on the domain edge (y=0) within the tolerance: it stays on it
    wall = cleaned.barriers[0][1]
    assert wall.coords[0][1] == pytest.approx(0.0)


def test_a_river_end_running_along_another_river_is_cut_then_snapped():
    rivers = (
        LineString([(0, 400), (100, 400.5), (400, 400.5), (400, 800)]),
        LineString([(0, 400.2), (900, 400.2)]),
    )
    g = grid(100, 10.0)
    domain = box(-10, -10, g.xmax + 10, g.ymax + 10)
    cleaned = W.clean_lines(inputs(g, domain=domain, rivers=rivers), MeshOptions(), 1.0)
    first, second = cleaned.rivers
    # the head of the first river, which ran along the second, is cut back and snapped onto it
    assert second.distance(Point(first.coords[0])) == pytest.approx(0.0, abs=1.0e-9)
    assert first.coords[0][0] > 0.0  # the stub along the second river was cut


def test_a_clean_input_passes_unchanged():
    clean = inputs(grid(100, 10.0), rivers=(LineString([(0, 500), (1000, 500)]),))
    assert W.clean_lines(clean, MeshOptions(), 1.0) is clean
    assert W.drop_small_holes(clean, size_const) is clean


def test_a_hole_smaller_than_one_local_cell_squared_goes():
    g = grid(100, 10.0)
    small = Polygon([(50, 50), (52, 50), (52, 52), (50, 52)])
    big = Polygon([(500, 500), (700, 500), (700, 700), (500, 700)])
    domain = Polygon([(0, 0), (1000, 0), (1000, 1000), (0, 1000)], [small.exterior, big.exterior])
    out = W.drop_small_holes(inputs(g, domain=domain), size_const)
    assert len(out.domain.interiors) == 1
    assert Polygon(out.domain.interiors[0]).area == pytest.approx(big.area)


# -- smoothing of the catchment outline ---------------------------------------------------

STAIR = Polygon(
    [(0, 0), (50, 0), (50, 10), (40, 10), (40, 20), (30, 20), (30, 30)]
    + [(20, 30), (20, 40), (10, 40), (10, 50), (0, 50)]
)


def test_a_staircase_is_smoothed_and_a_rectangle_stays():
    smooth = W.smooth_polygon(STAIR, 10.0)
    assert smooth is not None and smooth is not STAIR
    # the staircase corners are gone, the shape keeps most of its area
    assert len(smooth.exterior.coords) < len(STAIR.exterior.coords)
    assert smooth.area > 0.5 * STAIR.area
    rect = box(0, 0, 100, 100)
    assert W.smooth_polygon(rect, 10.0) is rect


def test_a_vertex_that_a_line_touches_stays_on_the_outline():
    pinned = W.smooth_polygon(STAIR, 10.0, (Point(40, 20),))
    assert pinned is not None
    assert pinned.exterior.coords[0] is not None
    # the pinned vertex (40, 20) survives somewhere on the ring
    assert any(np.allclose(c, (40.0, 20.0)) for c in pinned.exterior.coords)


def test_the_plan_smooths_the_catchment_for_a_graded_engine():
    ip = inputs(grid(100, 10.0), domain=STAIR, catchment=STAIR)
    assert P.plan(MeshOptions(engine="triangle", cell_size=60.0), ip).domain.equals(
        W.smooth_polygon(STAIR, 10.0)
    )
    assert P.plan(MeshOptions(engine="regular"), ip).domain.equals(STAIR)


# -- geology contacts ---------------------------------------------------------------------


def test_the_contacts_of_three_zones_run_between_them():
    zones = [
        ("a", box(0, 0, 500, 1000)),
        ("b", box(500, 0, 1000, 500)),
        ("c", box(500, 500, 1000, 1000)),
    ]
    got = W.contact_lines(zones)
    assert len(got.lines) == 3
    assert sorted(got.zone_left) == ["a", "a", "b"]
    assert sorted(got.zone_right) == ["b", "c", "c"]
    for line, left, _right in zip(got.lines, got.zone_left, got.zone_right, strict=True):
        # the left zone lies left of the line: a point just left of its middle is inside it
        mid = line.interpolate(0.5, normalized=True)
        direction = np.asarray(line.coords[-1]) - np.asarray(line.coords[0])
        normal = np.array([-direction[1], direction[0]])
        normal /= np.hypot(*normal)
        probe = mid.coords[0] + 1.0e-3 * normal
        zone = dict(zip(("a", "b", "c"), zones))[left]
        assert zone[1].contains(Point(probe))


# -- line families and whole plans ---------------------------------------------------------


def family_inputs() -> MeshInputs:
    lake = box(300, 300, 500, 500)
    river = LineString([(0, 400), (300, 400), (500, 400), (1000, 400)])
    wall = LineString([(300, 500), (400, 500), (600, 700)])
    contact = GeologyLines((LineString([(700, 0), (700, 1000)]),), ("a",), ("b",))
    catchment = Polygon([(100, 100), (900, 100), (900, 900), (100, 900)])
    return P.prepare_inputs(
        inputs(
            grid(100, 10.0),
            lakes=(("lake", lake),),
            rivers=(river,),
            barriers=(("wall", wall),),
            geology=contact,
            catchment=catchment,
        )
    )


def test_the_requested_families_are_clipped_to_the_domain_and_sorted_in_the_plan():
    ip = family_inputs()
    families, _ = W.requested_families(MeshOptions(engine="triangle"), ip, ip.domain, pixel=10.0)
    assert [f.name for f in families] == ["rivers", "geology", "lakes", "barriers"]
    assert all(line.within(ip.domain) for f in families for line in f.lines)
    mesh_plan = P.plan(MeshOptions(engine="triangle", cell_size=60.0), ip)
    assert [f.name for f in mesh_plan.lines] == sorted(f.name for f in mesh_plan.lines)


def test_a_lumped_engine_skips_all_families_and_gets_the_catchment():
    ip = family_inputs()
    families, notes = W.requested_families(
        MeshOptions(engine="catchment"), ip, ip.domain, pixel=10.0
    )
    assert families == () and len(notes) == 4
    mesh_plan = P.plan(MeshOptions(engine="catchment"), ip)
    assert mesh_plan.catchment is ip.catchment and mesh_plan.lines == ()


def test_a_plan_of_a_domain_with_a_hole_keeps_the_hole():
    g = grid(100, 10.0)
    hole = box(400, 400, 600, 600)
    domain = Polygon([(0, 0), (1000, 0), (1000, 1000), (0, 1000)], [hole.exterior])
    mesh_plan = P.plan(MeshOptions(engine="triangle", cell_size=100.0), inputs(g, domain=domain))
    assert len(mesh_plan.domain.interiors) == 1
    assert Polygon(mesh_plan.domain.interiors[0]).area == pytest.approx(hole.area)


def test_a_triangulation_read_is_meshed_as_it_is():
    vertices = np.array([[0.0, 0.0], [100.0, 0.0], [100.0, 100.0], [0.0, 100.0]])
    triangles = np.array([[0, 1, 2], [0, 2, 3]], dtype=np.int64)
    ip = inputs(
        grid(10, 10.0), domain=box(-5, -5, 5, 5), triangulation=Triangulation(vertices, triangles)
    )
    mesh_plan = P.plan(MeshOptions(engine="triangle", path="x.msh"), ip)
    assert mesh_plan.size_field is None and mesh_plan.triangulation is ip.triangulation
    assert mesh_plan.domain.equals(box(0, 0, 100, 100))


def test_a_graded_plan_carries_a_size_field_and_a_regular_one_does_not():
    ip = inputs(grid(100, 10.0))
    assert P.plan(MeshOptions(engine="triangle", cell_size=60.0), ip).size_field is not None
    regular = P.plan(MeshOptions(engine="regular"), ip)
    assert regular.size_field is None and regular.nominal_size == 10.0


def test_a_lake_refinement_present_meshes_finer_on_the_shore():
    g = grid(100, 10.0)
    ip = inputs(g, lakes=(("l", box(200, 200, 300, 300)),))
    bare = MeshOptions(engine="triangle", cell_size=60.0)
    with_lakes = MeshOptions(engine="triangle", cell_size=60.0, lakes={"cell_size": 20.0})
    coarse = P.plan(bare, ip).size_field.values
    fine = P.plan(with_lakes, ip).size_field.values
    assert fine.min() == pytest.approx(20.0) and coarse.min() == pytest.approx(60.0)
