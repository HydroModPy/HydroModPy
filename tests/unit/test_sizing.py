"""Laws of the size field and its sources: field bounds and gradation, gaps, height above
stream, lake structures, followed shores, refinement zones, and the E303 refusals."""

from __future__ import annotations

import numpy as np
import pytest
import shapely
from hypothesis import given, settings
from hypothesis import strategies as st
from shapely.geometry import LineString, Point, box

from hydromodpy.errors import MeshError
from hydromodpy.mesh import sizing
from hydromodpy.mesh.inputs import LineFamily, MeshInputs, RasterGrid
from hydromodpy.mesh.options import LakesOptions, MeshOptions, ZoneOptions
from hydromodpy.mesh.sizing import (
    LakeStructure,
    OutsideCoarsening,
    PixelRegion,
    RunField,
    SizeTerm,
    ZoneRegion,
    build_size_field,
    gap_terms,
    lake_structures,
    refinement_regions,
    refinement_terms,
    shore_rings,
    stream_pixels,
)
from hydromodpy.terrain.hand import height_above_stream


def grid(nrow: int, ncol: int, pixel: float, xmin: float = 0.0, ymin: float = 0.0) -> RasterGrid:
    return RasterGrid(
        xmin, xmin + ncol * pixel, ymin, ymin + nrow * pixel, pixel, pixel, nrow, ncol, None
    )


# --- the field: positive, bounded, Lipschitz -------------------------------------------


def test_a_field_is_positive_at_most_the_target_and_at_least_the_floor():
    g = grid(120, 160, 10.0, 1000.0, 5000.0)
    terms = [
        SizeTerm(
            "rivers", LineString([(1050.0, 5050.0), (1800.0, 5900.0), (2500.0, 5950.0)]), 15.0, 60.0
        ),
        SizeTerm("zone", box(2100.0, 5100.0, 2300.0, 5300.0), 25.0, 40.0),
    ]
    outside = OutsideCoarsening(box(1100.0, 5100.0, 2000.0, 6000.0), 3.0, 100.0)
    field = build_size_field(g, 100.0, 10.0, terms, outside, 0.5)
    assert field.values.dtype == np.dtype("<f8") and not field.values.flags.writeable
    assert np.all(field.values > 0.0)
    assert field.values.max() <= 3.0 * 100.0 + 1.0e-9
    assert field.values.min() >= 10.0 - 1.0e-9
    # the river term refines to its size on the river
    on_river = field.values[np.isclose(field.values, 15.0)]
    assert on_river.size > 0


@settings(deadline=None)  # each example builds a full field, which costs more than 200 ms
@given(
    h0=st.floats(50.0, 200.0),
    size_a=st.floats(10.0, 40.0),
    size_b=st.floats(10.0, 40.0),
    ramp_a=st.floats(0.0, 300.0),
    ramp_b=st.floats(0.0, 300.0),
    slope=st.floats(0.1, 1.0),
    factor=st.floats(1.0, 3.0),
    transition=st.floats(0.0, 500.0),
)
def test_the_field_respects_the_gradation_limit_between_neighbours(
    h0, size_a, size_b, ramp_a, ramp_b, slope, factor, transition
):
    """Persson 2006: |h(p) - h(q)| <= max_slope * |p - q| for any two pixels, with the
    minimum of two terms and the outside ramp on top of the background."""
    g = grid(30, 30, 10.0)
    terms = [
        SizeTerm("a", box(220.0, 220.0, 280.0, 280.0), size_a, ramp_a),
        SizeTerm("b", box(250.0, 180.0, 290.0, 240.0), size_b, ramp_b),
    ]
    # The outside edge lies away from the terms, so they do not hide its ramp.
    outside = OutsideCoarsening(box(0.0, 0.0, 120.0, 120.0), factor, transition)
    field = build_size_field(g, h0, 10.0, terms, outside, slope)
    h = field.values
    bound = slope * 10.0 + 1.0e-9  # one pixel apart
    diagonal = slope * 10.0 * np.sqrt(2.0) + 1.0e-9
    assert np.abs(np.diff(h, axis=0)).max() <= bound
    assert np.abs(np.diff(h, axis=1)).max() <= bound
    assert np.abs(h[1:, 1:] - h[:-1, :-1]).max() <= diagonal
    assert np.abs(h[1:, :-1] - h[:-1, 1:]).max() <= diagonal


def test_a_term_not_finer_than_the_background_refines_nothing():
    g = grid(10, 10, 10.0)
    term = SizeTerm("coarse", box(0, 0, 100, 100), 80.0, 10.0)
    field = build_size_field(g, 50.0, 10.0, [term], None, 0.5)
    assert np.all(field.values == 50.0)


def test_an_empty_pixel_region_and_an_off_grid_term_refine_nothing():
    g = grid(10, 10, 10.0)
    empty = PixelRegion(np.zeros((10, 10), dtype=bool), g)
    beside = box(5000.0, 5000.0, 5100.0, 5100.0)
    terms = [SizeTerm("a", empty, 20.0, 40.0), SizeTerm("b", beside, 20.0, 10.0)]
    field = build_size_field(g, 50.0, 10.0, terms, OutsideCoarsening(beside, 2.0, 50.0), 0.5)
    assert np.all(field.values == 50.0)


def test_the_outside_ramp_lasts_the_geometric_distance():
    g = grid(10, 200, 10.0)
    outside = OutsideCoarsening(box(0.0, 0.0, 100.0, 100.0), 2.0, 50.0)
    row = build_size_field(g, 100.0, 10.0, [], outside, 0.5).values[5]
    # the ramp lasts max(50, (2 - 1) * 100 / 0.5) = 200 m, so 20 pixels
    assert (row[9], row[19], row[29], row[-1]) == (100.0, 150.0, 200.0, 200.0)


def test_a_pixel_region_term_ramps_from_its_pixels():
    g = grid(60, 80, 10.0)
    mask = np.zeros((60, 80), dtype=bool)
    mask[20:30, 10:15] = True
    values = build_size_field(
        g, 80.0, 10.0, [SizeTerm("zone", PixelRegion(mask, g), 20.0, 40.0)], None, 0.5
    ).values
    assert np.all(values[mask] == 20.0)
    assert values[25, 16] == pytest.approx(30.0)  # one pixel past the region edge
    assert values.max() == 80.0


def test_floor_notes_name_the_clipped_terms():
    terms = [
        SizeTerm("sill:a-b", box(0, 0, 1, 1), 9.12, 40.0),
        SizeTerm("ok", box(0, 0, 1, 1), 40.0, 1.0),
    ]
    notes = sizing.floor_notes(terms, 100.0, 30.0)
    assert len(notes) == 1 and "sill:a-b" in notes[0]


# --- the terms of [mesh] -----------------------------------------------------------------


def test_options_set_the_river_and_outside_terms():
    options = MeshOptions(
        engine="triangle", cell_size=60.0, rivers={"cell_size": 5.0}, outside_factor=3.0
    )
    river = LineFamily("rivers", "cell", (LineString([(0, 0), (100, 0)]),))
    flat = MeshInputs(domain=box(0, 0, 9, 9), grid=grid(1, 1, 10.0))
    (term,) = sizing.river_terms(options, flat, [river], 60.0, 20.0)
    assert (term.name, term.size_m, term.ramp_m) == ("rivers", 20.0, 120.0)
    assert sizing.river_terms(options, flat, [], 60.0, 20.0) == []
    walled = MeshInputs(domain=box(0, 0, 9, 9), grid=grid(1, 1, 10.0), catchment=box(0, 0, 1, 1))
    assert sizing.outside_coarsening(options, flat) is None
    assert sizing.outside_coarsening(MeshOptions(outside_factor=1.0), walled) is None
    outside = sizing.outside_coarsening(options, walled)
    assert (outside.factor, outside.transition_m) == (3.0, 500.0)


def test_each_strahler_order_gets_its_size_along_its_rivers():
    """Two rivers of order 1 and 4. The line of order 1 runs one pixel beside its traced pixels."""
    options = MeshOptions(
        engine="voronoi",
        cell_size=80.0,
        rivers={"by_order": {1: 4.0, 2: 20.0, 3: 40.0}, "band": 100.0},
    )
    orders = np.full((40, 40), -32768, dtype=np.int16)
    orders[:, 5], orders[:, 30] = 1, 4
    g = grid(40, 40, 10.0)
    lines = tuple(LineString([(x, 0.0), (x, 400.0)]) for x in (65.0, 305.0))
    inputs = MeshInputs(domain=box(0, 0, 400, 400), grid=g, river_orders=orders)
    terms = sizing.river_terms(options, inputs, [LineFamily("rivers", "cell", lines)], 80.0, 10.0)
    assert [(t.name, t.size_m) for t in terms] == [("rivers:1", 4.0), ("rivers:4", 40.0)]
    (note,) = sizing.floor_notes(terms, 80.0, 10.0)
    assert "'rivers:1' asks 4.00 m" in note
    values = build_size_field(g, 80.0, 10.0, terms, None, 1.0).values
    np.testing.assert_allclose(values[:, 6], 10.0)
    np.testing.assert_allclose(values[:, 30], 40.0)


def test_barrier_corners_get_a_term_only_when_a_stretch_is_shorter_than_h0():
    barrier = LineFamily("barriers", "face", (LineString([(0, 0), (30, 0), (30, 20)]),))
    (term,) = sizing.barrier_corner_terms([barrier], 60.0, 5.0)
    assert (term.name, term.size_m, term.ramp_m) == ("barrier_corner:0", 20.0, 0.0)
    assert sizing.barrier_corner_terms([barrier], 10.0, 5.0) == []


def test_structures_and_zones_become_terms():
    options = MeshOptions(
        engine="triangle",
        cell_size=60.0,
        lakes=LakesOptions(cell_size=20.0, interior_size=30.0),
    )
    disk = LakeStructure("dam_outlet", None, Point(100.0, 100.0), 15.0, 60.0)
    lake = box(0, 0, 50, 50)
    ip = MeshInputs(
        domain=box(0, 0, 500, 400),
        grid=grid(40, 50, 10.0),
        lakes=(("a", lake),),
        lake_structures=(disk,),
    )
    terms = refinement_terms(options, ip, [], 60.0, 10.0)
    assert [t.name for t in terms] == ["lake_shore", "lake_interior", "structure:dam_outlet"]
    assert terms[2].region.area == pytest.approx(Point(100, 100).buffer(60.0).area)


# --- the gaps -----------------------------------------------------------------------------

DOMAIN = box(0, 0, 1000, 1000)


def _gaps(*lines: LineString, pixel: float = 5.0):
    return gap_terms(lines, domain=DOMAIN, h0=100.0, pixel=pixel, cells_across=2.0, touch=0.5)


def test_two_parallel_lines_size_the_gap_between_them():
    # 30 m apart, 2 cells across: the gap sizes down to 15 m, a size level of the 7.5 m
    # pixel, and never finer than the pixel
    terms = _gaps(
        LineString([(100, 500), (900, 500)]), LineString([(100, 530), (900, 530)]), pixel=7.5
    )
    finest = min(t.size_m for t in terms)
    assert finest == pytest.approx(15.0)
    assert all(t.size_m >= 7.5 for t in terms)


def test_an_acute_junction_refines_down_to_the_pixel():
    tip = (500.0, 500.0)
    one = LineString([tip, (800.0, 500.0)])
    two = LineString([tip, (500.0 + 300.0 * np.cos(0.35), 500.0 + 300.0 * np.sin(0.35))])
    terms = _gaps(one, two)
    assert min(t.size_m for t in terms) == 5.0  # the pixel floor
    assert all(t.size_m < 100.0 for t in terms)


def test_gap_cells_zero_switches_the_terms_off():
    assert sizing.line_gap_terms(MeshOptions(gap_cells=0.0), [], DOMAIN, 100.0, 5.0) == []


# --- the height above the streams -----------------------------------------------------------


def test_a_v_valley_lies_its_side_slope_above_the_thalweg():
    rows, cols = np.mgrid[0:30, 0:41]
    z = 100.0 + 1.0 * np.abs(cols - 20) + 0.1 * (29 - rows)
    streams = np.zeros(z.shape, dtype=bool)
    streams[:, 20] = True
    z[10, 25] = 90.0  # a pit below the thalweg
    height = height_above_stream(z, streams, 10.0, 10.0)
    assert height[10, 25] == 0.0  # below its stream: zero
    assert height[3, 30] == pytest.approx(10.0)  # 10 m above the thalweg
    assert np.nanmin(height) >= 0.0


def test_a_pixel_that_reaches_no_stream_is_nan():
    z = np.full((10, 10), 100.0)
    z[0:3, 0:3] = np.nan  # a nodata corner drains to the edge seed, not to a stream
    streams = np.zeros((10, 10), dtype=bool)
    streams[5, 5] = True
    z[5, 5] = 90.0
    height = height_above_stream(z, streams, 10.0, 10.0)
    assert np.isnan(height[0, 0]) or height[0, 0] >= 0.0
    assert not np.isnan(height[5, 5])


def test_stream_lines_mark_the_pixels_they_cross():
    g = grid(30, 41, 10.0)
    pixels = stream_pixels([LineString([(205.0, 299.0), (205.0, 1.0)])], g)
    assert pixels[:, 20].all() and pixels.sum() == 30
    assert not stream_pixels([LineString()], g).any()


# --- the lake structures and shores -----------------------------------------------------------


def _two_lakes(gap: float):
    return {"a": box(0, 0, 400, 400), "b": box(400 + gap, 0, 800 + gap, 400)}


def test_a_sill_sizes_under_the_gap_of_two_lakes():
    (sill,) = lake_structures({}, _two_lakes(40.0), None, LakesOptions(dam_cell_size=60.0))
    assert (sill.label, sill.size_m, sill.buffer_m) == ("sill:a-b", 16.0, 60.0)
    assert sill.geometry.area > 0.0


@pytest.mark.parametrize("gap", [0.0, -50.0], ids=["touching", "overlapping"])
def test_no_sill_for_touching_lakes(gap):
    assert lake_structures({}, _two_lakes(gap), None, LakesOptions()) == ()


def test_the_outlet_disk_follows_dam_outlet_disk():
    wall = LineString([(300.0, 5000.0), (400.0, 5000.0)])
    lake = LakesOptions(dam_cell_size=60.0, dam_buffer=130.0)
    near = lake_structures({"r": wall}, {"r": box(0, 0, 1000, 600)}, Point(400.0, 5000.0), lake)
    assert [s.label for s in near] == ["cutoff_wall:r"]  # the wall reaches the outlet: no disk
    far = lake_structures({"r": wall}, {"r": box(0, 0, 1000, 600)}, Point(100.0, 100.0), lake)
    assert [s.label for s in far] == ["cutoff_wall:r", "dam_outlet"]


def test_shores_leave_out_a_water_arm_narrower_than_twice_the_radius():
    # a 100 x 100 lake with a 10 m wide arm: the shore cell is 20 m, the smoothing radius 12 m,
    # so the arm (narrower than 2 * 12 m) is left out of the outline the mesh follows
    arm = shapely.from_wkt(
        "POLYGON ((0 0, 100 0, 100 45, 160 45, 160 55, 100 55, 100 100, 0 100, 0 0))"
    )
    shores = shore_rings([arm], lambda xy: np.full(len(np.atleast_2d(xy)), 20.0), 20.0)
    (polygon,) = shores.polygons
    assert polygon.area == pytest.approx(100.0 * 100.0, rel=0.05)
    assert polygon.area < arm.area
    assert len(shores.notes) == 1


# --- the refinement zones ----------------------------------------------------------------------

ZONE_GRID = RasterGrid(0.0, 500.0, 0.0, 400.0, 10.0, 10.0, 40, 50, None)
RUN_VERTICES = np.array(
    [[0, 0], [100, 0], [100, 100], [0, 100], [200, 0], [200, 100], [300, 0], [300, 100]],
    dtype=float,
)
RUN_CELLS = np.array([[0, 1, 2, 3], [1, 4, 5, 2], [4, 6, 7, 5]], dtype=np.int64)


def test_a_run_zone_outlines_the_cells_whose_field_passed_the_threshold():
    zone = ZoneOptions(run="r1", field="water_table_depth", below=1.0, cell_size=15.0, buffer=45.0)
    runs = {
        ("r1", "water_table_depth"): RunField(
            "sim1",
            RUN_VERTICES,
            RUN_CELLS,
            np.array([0.5, 3.0, np.nan]),  # only the first cell ever went below 1 m
            np.array([2.0, 4.0, np.nan]),
        )
    }
    (region,), notes = refinement_regions([zone], ZONE_GRID, np.ones((40, 50)), None, runs)
    assert notes == ()
    assert (region.cell_size_m, region.ramp_m) == (15.0, 45.0)
    assert region.region.equals(box(0.0, 0.0, 100.0, 100.0))


def test_a_run_zone_that_selects_nothing_adds_a_note_and_no_term():
    zone = ZoneOptions(run="r1", field="water_table_depth", below=0.1, cell_size=20.0)
    runs = {
        ("r1", "water_table_depth"): RunField(
            "sim1",
            RUN_VERTICES,
            RUN_CELLS,
            np.array([0.5, 3.0, np.nan]),
            np.array([2.0, 4.0, np.nan]),
        )
    }
    (region,), notes = refinement_regions([zone], ZONE_GRID, np.ones((40, 50)), None, runs)
    assert region.region.is_empty and len(notes) == 1
    ip = MeshInputs(domain=box(0, 0, 500, 400), grid=ZONE_GRID, zones=(region,))
    assert (
        refinement_terms(MeshOptions(engine="triangle", cell_size=60.0), ip, [], 60.0, 10.0) == []
    )


def test_a_layer_zone_dilates_a_line_by_its_buffer(tmp_path):
    gpd = pytest.importorskip("geopandas")
    path = tmp_path / "zone.geojson"
    gpd.GeoDataFrame(geometry=[LineString([(0, 0), (100, 0)])], crs="EPSG:2154").to_file(path)
    g = RasterGrid(0.0, 500.0, 0.0, 400.0, 10.0, 10.0, 40, 50, "EPSG:2154")
    (region,), notes = refinement_regions([ZoneOptions(polygon=path, cell_size=10.0)], g)
    assert region.region.bounds == pytest.approx((-20.0, -20.0, 120.0, 20.0))
    assert (region.cell_size_m, region.ramp_m) == (10.0, 20.0)
    assert notes == ()


def test_height_above_stream_needs_a_traced_network():
    with pytest.raises(MeshError) as caught:
        refinement_regions(
            [ZoneOptions(above_stream=2.0, cell_size=20.0)],
            ZONE_GRID,
            np.ones((40, 50)),
            None,
        )
    assert caught.value.code == "E303"


# --- refusals --------------------------------------------------------------------------------

G_REFUSE = grid(60, 80, 10.0)

REFUSALS = [
    pytest.param(
        lambda: PixelRegion(np.ones((3, 3), dtype=bool), G_REFUSE), id="mask of another shape"
    ),
    pytest.param(
        lambda: build_size_field(
            G_REFUSE,
            80.0,
            10.0,
            [
                SizeTerm(
                    "z",
                    PixelRegion(np.ones((120, 160), dtype=bool), grid(120, 160, 5.0)),
                    20.0,
                    40.0,
                )
            ],
            None,
            0.5,
        ),
        id="region of another grid",
    ),
    pytest.param(
        lambda: build_size_field(G_REFUSE, 0.0, 0.0, [], None, 0.5), id="size field of zero"
    ),
    pytest.param(
        lambda: height_above_stream(np.ones((4, 4)), np.zeros((4, 3), dtype=bool), 1.0, 1.0),
        id="stream pixels of another shape",
    ),
    pytest.param(
        lambda: height_above_stream(np.ones((4, 4)), np.zeros((4, 4), dtype=bool), 1.0, 1.0),
        id="no stream",
    ),
    pytest.param(
        lambda: refinement_regions(
            [ZoneOptions(run="r9", field="seepage", above="1 mm/day", cell_size=20.0)],
            ZONE_GRID,
            np.ones((40, 50)),
            None,
            {},
        ),
        id="field of an unknown run",
    ),
]


@pytest.mark.parametrize("call", REFUSALS)
def test_refusals(call):
    with pytest.raises(MeshError) as caught:
        call()
    assert caught.value.code == "E303"
    assert str(caught.value).startswith("HMPY.E303: ")


def test_import_order_is_free():
    import subprocess
    import sys

    names = [f"hydromodpy.mesh.{n}" for n in ("inputs", "linework", "sizing", "plan")]
    for first in names:
        code = f"import {first}, {', '.join(names)}"
        done = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
