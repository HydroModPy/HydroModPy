"""The size field, its terms and the refinement zones, against values computed with the v2.

Every expected number below was computed once with the frozen v2 on the same inputs
(`mesh/planning/size_field.py`, `gap_size.py`, `height_above_stream.py`, `lake_structures.py`,
`lake_shores.py`, `refinement_zones.py`). A field is compared by the sha256 of its bytes, so
the comparison is bit for bit.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import numpy as np
import pytest
import shapely
from shapely.geometry import LineString, Point, box

from hydromodpy.errors import MeshError
from hydromodpy.mesh import sizing
from hydromodpy.mesh.options import LakeRefinement, MeshOptions, RefinementZone
from hydromodpy.mesh.plan import LineFamily, MeshInputs, RasterGrid
from hydromodpy.mesh.sizing import (
    LakeStructure,
    OutsideCoarsening,
    PixelRegion,
    RunField,
    SizeTerm,
    ZoneRegion,
    build_size_field,
    cells_on_grid,
    gap_terms,
    height_above_stream,
    lake_structures,
    refinement_regions,
    refinement_terms,
    shore_rings,
    stream_pixels,
)


def sha(array: np.ndarray) -> str:
    return hashlib.sha256(np.ascontiguousarray(array).tobytes()).hexdigest()


def grid(nrow: int, ncol: int, pixel: float, xmin: float = 0.0, ymin: float = 0.0) -> RasterGrid:
    return RasterGrid(
        xmin, xmin + ncol * pixel, ymin, ymin + nrow * pixel, pixel, pixel, nrow, ncol, None
    )


# --- the field ---------------------------------------------------------------------------


def test_all_terms_field() -> None:
    g = grid(120, 160, 10.0, 1000.0, 5000.0)
    river = LineString([(1050.0, 5050.0), (1800.0, 5900.0), (2500.0, 5950.0)])
    terms = [
        SizeTerm("rivers", river, 15.0, 60.0),
        SizeTerm("zone", box(2100.0, 5100.0, 2300.0, 5300.0), 25.0, 40.0),
    ]
    outside = OutsideCoarsening(box(1100.0, 5100.0, 2000.0, 6000.0), 3.0, 100.0)
    field = build_size_field(g, 100.0, 10.0, terms, outside, 0.5)
    assert sha(field.values) == "da2a9e994b4c9921a4ff0ae741464111c462be6c2913784d22e0cb74b37e41f3"
    assert field.values.dtype == np.dtype("<f8")
    assert not field.values.flags.writeable
    assert (field.values.min(), field.values.max()) == (15.0, 220.25624189766637)


def test_pixel_region_ramp() -> None:
    g = grid(60, 80, 10.0)
    mask = np.zeros((60, 80), dtype=bool)
    mask[20:30, 10:15] = True
    term = SizeTerm("zone", PixelRegion(mask, g), 20.0, 40.0)
    values = build_size_field(g, 80.0, 10.0, [term], None, 0.5).values
    assert sha(values) == "6c526bca2ac0d9176b1fc973f41b406cc63e5f29226e0421f49787de5edcdc89"
    assert np.all(values[mask] == 20.0)
    assert (values[25, 16], values[25, 22], values.max()) == (30.0, 60.0, 80.0)


def test_empty_pixels_and_off_grid_terms_refine_nothing() -> None:
    g = grid(10, 10, 10.0)
    empty = PixelRegion(np.zeros((10, 10), dtype=bool), g)
    beside = box(5000.0, 5000.0, 5100.0, 5100.0)
    terms = [SizeTerm("a", empty, 20.0, 40.0), SizeTerm("b", beside, 20.0, 10.0)]
    field = build_size_field(g, 50.0, 10.0, terms, OutsideCoarsening(beside, 2.0, 50.0), 0.5)
    assert np.all(field.values == 50.0)


def test_outside_ramp_length() -> None:
    g = grid(10, 200, 10.0)
    outside = OutsideCoarsening(box(0.0, 0.0, 100.0, 100.0), 2.0, 50.0)
    row = build_size_field(g, 100.0, 10.0, [], outside, 0.5).values[5]
    # The ramp lasts max(50, (2 - 1) * 100 / 0.5) = 200 m, so 20 pixels.
    assert (row[9], row[19], row[29], row[-1]) == (100.0, 150.0, 200.0, 200.0)


def test_block_minimum_of_a_large_field(monkeypatch: pytest.MonkeyPatch) -> None:
    g = grid(50, 70, 10.0, 1000.0, 5000.0)
    term = SizeTerm("rivers", LineString([(1205.0, 5000.0), (1500.0, 5500.0)]), 12.0, 40.0)
    monkeypatch.setattr(sizing, "MAX_SIZE_FIELD_PIXELS", 500)
    field = build_size_field(g, 60.0, 10.0, [term], None, 0.5)
    assert sha(field.values) == "5d262f90860973f254047eeef0652c0f70c448beb6b21b8ff9c3cb4719fc653b"
    assert field.values.shape == (17, 24)
    assert (field.grid.dx, field.grid.ymin, field.grid.xmax) == (30.0, 4990.0, 1720.0)


def test_floor_notes_name_the_clipped_terms() -> None:
    terms = [
        SizeTerm("sill:a-b", box(0, 0, 1, 1), 9.12, 40.0),
        SizeTerm("ok", box(0, 0, 1, 1), 40.0, 1.0),
    ]
    notes = sizing.floor_notes(terms, 100.0, 30.0)
    assert len(notes) == 1 and "sill:a-b" in notes[0] and "9.12" in notes[0]


def test_options_set_the_river_and_outside_terms() -> None:
    options = MeshOptions(
        engine="triangle", cell_size=60.0, river_cell_size=5.0, outside_factor=3.0
    )
    river = LineFamily("rivers", "cell", (LineString([(0, 0), (100, 0)]),))
    (term,) = sizing.river_terms(options, [river], 60.0, 20.0)
    assert (term.name, term.size_m, term.ramp_m) == ("rivers", 20.0, 120.0)
    assert sizing.river_terms(options, [], 60.0, 20.0) == []
    flat = MeshInputs(domain=box(0, 0, 9, 9), grid=ZONE_GRID)
    walled = MeshInputs(domain=box(0, 0, 9, 9), grid=ZONE_GRID, catchment=box(0, 0, 1, 1))
    assert sizing.outside_coarsening(options, flat) is None
    assert sizing.outside_coarsening(MeshOptions(outside_factor=1.0), walled) is None
    outside = sizing.outside_coarsening(options, walled)
    assert (outside.factor, outside.transition_m) == (3.0, 500.0)


# --- the oracle case lake_island/a6_lake_and_wall ----------------------------------------

LAKE_SHORE = "LINESTRING (260 260, 260 300, 360 300, 360 260, 260 260)"
WALL = "LINESTRING (420 300, 360 300, 260 300, 250 300)"
DAM = "LINESTRING (480 200, 480 420)"
LAKE = "POLYGON ((360 300, 360 260, 260 260, 260 300, 360 300))"
LAKE_ISLAND_FIELD = "6a64c6b6ef396c882fccbf9635043f5d6793fdf248af0dea76d2fef0b41fc1c3"
SCRATCH_FIELD = Path.home() / ".cache/hmp-cible-scratch/L02/mS/v2/lake_island_size.npy"


def test_field_of_the_lake_island_case() -> None:
    """The v2 plan of a 31 x 31 island with a lake, a cutoff wall and a dam: terms and field."""
    pixel = 610.0 / 31
    g = RasterGrid(0.0, 610.0, 0.0, 610.0, pixel, pixel, 31, 31, None)
    options = MeshOptions(
        engine="triangle",
        cell_size=60.0,
        lake_refinement=LakeRefinement(
            enabled=True, cell_size=30.0, dam_cell_size=15.0, dam_buffer=60.0
        ),
    )
    domain = box(0.0, 0.0, 610.0, 610.0)
    walls = {"reservoir": shapely.from_wkt(WALL)}
    lakes = {"reservoir": shapely.from_wkt(LAKE)}
    structures = lake_structures(walls, lakes, None, options.lake_refinement)
    assert [(s.label, s.size_m, s.buffer_m) for s in structures] == [
        ("voile:reservoir", 15.0, 120.0)
    ]
    families = [
        LineFamily("barriers", "face", tuple(shapely.from_wkt(w) for w in (WALL, DAM))),
        LineFamily("lakes", "face", (shapely.from_wkt(LAKE_SHORE),)),
    ]
    inputs = MeshInputs(
        domain=domain,
        grid=g,
        lakes=(("reservoir", lakes["reservoir"]),),
        lake_structures=structures,
    )
    terms = refinement_terms(options, inputs, families, 60.0, pixel)
    assert [(t.name, t.size_m, t.ramp_m) for t in terms] == [
        ("lake_shore", 30.0, 60.0),
        ("structure:voile:reservoir", 15.0, 120.0),
    ]
    gaps = sizing.line_gap_terms(options, families, domain, 60.0, pixel)
    assert [(t.name, t.ramp_m) for t in gaps] == [(f"gap:{n}", 0.0) for n in (0, 2, 3, 4, 5, 6)]
    assert sizing.gap_notes(gaps, options.gap_cells) == (
        "gaps: the cell size follows 41 gaps between face lines or the domain outline, "
        "2 cells across, down to 19.7 m",
    )
    field = build_size_field(g, 60.0, pixel, [*terms, *gaps], None, options.max_slope)
    assert sha(field.values) == LAKE_ISLAND_FIELD
    if SCRATCH_FIELD.exists():
        assert np.array_equal(field.values, np.load(SCRATCH_FIELD))


def test_field_of_the_island_boussinesq_case_is_flat() -> None:
    """No lake, no catchment, no line: the field is the cell size everywhere."""
    pixel = 610.0 / 31
    g = RasterGrid(0.0, 610.0, 0.0, 610.0, pixel, pixel, 31, 31, None)
    options = MeshOptions(engine="triangle", cell_size=30.0)
    inputs = MeshInputs(domain=box(0.0, 0.0, 610.0, 610.0), grid=g)
    terms = refinement_terms(options, inputs, [], 30.0, pixel)
    gaps = sizing.line_gap_terms(options, [], inputs.domain, 30.0, pixel)
    field = build_size_field(g, 30.0, pixel, [*terms, *gaps], None, options.max_slope)
    assert terms == [] and gaps == []
    assert np.all(field.values == 30.0)


# --- the gaps ----------------------------------------------------------------------------

DOMAIN = box(0, 0, 1000, 1000)


def _gaps(*lines: LineString):
    return gap_terms(lines, domain=DOMAIN, h0=100.0, pixel=5.0, cells_across=2.0, touch=0.5)


def test_an_acute_junction_refines_down_to_the_pixel() -> None:
    tip = (500.0, 500.0)
    one = LineString([tip, (800.0, 500.0)])
    two = LineString([tip, (500.0 + 300.0 * np.cos(0.35), 500.0 + 300.0 * np.sin(0.35))])
    terms = _gaps(one, two)
    assert [t.name for t in terms] == [f"gap:{n}" for n in range(14)]
    assert terms[0].size_m == 5.0
    assert terms[8].size_m == pytest.approx(20.0)
    assert [len(shapely.get_parts(t.region)) for t in terms] == [
        26, 6, 6, 8, 8, 10, 14, 14, 18, 20, 26, 30, 34, 20,
    ]  # fmt: skip


def test_two_parallel_lines_30_m_apart() -> None:
    terms = _gaps(LineString([(100, 500), (900, 500)]), LineString([(100, 530), (900, 530)]))
    assert [t.name for t in terms] == ["gap:6", "gap:13", "gap:14", "gap:15", "gap:16", "gap:17"]
    assert terms[0].size_m == 14.142135623730947
    assert [len(shapely.get_parts(t.region)) for t in terms] == [642, 110, 60, 52, 60, 20]


def test_lines_far_apart_only_see_the_domain_outline() -> None:
    terms = _gaps(LineString([(100, 500), (900, 500)]), LineString([(100, 800), (900, 800)]))
    assert len(terms) == 5
    assert sizing.line_gap_terms(MeshOptions(gap_cells=0.0), [], DOMAIN, 100.0, 5.0) == []


# --- the height above the streams --------------------------------------------------------


def _random_dem(holes: bool = True) -> np.ndarray:
    rng = np.random.default_rng(7)
    z = np.cumsum(rng.normal(0, 0.3, (40, 50)), axis=0)
    z = z + np.cumsum(rng.normal(0, 0.3, (40, 50)), axis=1) + 200.0
    if holes:
        z[0:3, 0:5] = np.nan
    return z


def test_height_above_stream_of_a_random_dem() -> None:
    streams = np.zeros((40, 50), dtype=bool)
    streams[:, 25] = True
    streams[20, 25:45] = True
    height = height_above_stream(_random_dem(), streams, 10.0, 12.0)
    assert sha(np.nan_to_num(height, nan=-1.0)) == (
        "4b2e2aa28368175fe5224ff574ca49c6b463f12deca873c463fd23a264afc3bf"
    )
    assert int(np.isnan(height).sum()) == 1190
    assert np.nansum(height) == pytest.approx(1243.8339560410914, rel=1e-12)


def test_height_above_stream_breaks_ties_like_the_v2() -> None:
    rows, cols = np.mgrid[0:31, 0:31]
    cone = 100.0 + np.hypot(rows - 15, cols - 15)
    streams = np.zeros((31, 31), dtype=bool)
    streams[15, 15] = True
    height = height_above_stream(cone, streams, 10.0, 10.0)
    assert sha(np.nan_to_num(height, nan=-1.0)) == (
        "c2fe7ad39f568653d619a2bfb56d4708d865b93b4d58b1060da06f3f15ef7d01"
    )
    assert not np.isnan(height).any()


def test_a_v_valley_lies_its_side_slope_above_the_thalweg() -> None:
    rows, cols = np.mgrid[0:30, 0:41]
    z = 100.0 + 1.0 * np.abs(cols - 20) + 0.1 * (29 - rows)
    streams = np.zeros(z.shape, dtype=bool)
    streams[:, 20] = True
    z[10, 25] = 90.0
    height = height_above_stream(z, streams, 10.0, 10.0)
    assert height[10, 25] == 0.0
    assert height[3, 30] == pytest.approx(10.0)
    assert np.nanmin(height) >= 0.0


def test_stream_lines_mark_the_pixels_they_cross() -> None:
    g = grid(30, 41, 10.0)
    pixels = stream_pixels([LineString([(205.0, 299.0), (205.0, 1.0)])], g)
    assert pixels[:, 20].all() and pixels.sum() == 30
    assert not stream_pixels([LineString()], g).any()


# --- the lake structures and shores ------------------------------------------------------


def _two_lakes(gap: float):
    return {"a": box(0, 0, 400, 400), "b": box(400 + gap, 0, 800 + gap, 400)}


def test_sill_between_two_lakes() -> None:
    lake = LakeRefinement(enabled=True, dam_cell_size=60.0)
    (sill,) = lake_structures({}, _two_lakes(40.0), None, lake)
    assert (sill.label, sill.size_m, sill.buffer_m) == ("sill:a-b", 16.0, 60.0)
    assert sill.geometry.area == pytest.approx(38344.160886852325, rel=1e-12)
    assert sill.geometry.bounds == pytest.approx(
        (380.0, -56.492236817537254, 460.0, 456.4922368175373)
    )


@pytest.mark.parametrize("gap", [0.0, -50.0], ids=["touching", "overlapping"])
def test_no_sill_for_touching_lakes(gap: float) -> None:
    assert lake_structures({}, _two_lakes(gap), None, LakeRefinement(enabled=True)) == ()


def test_disabled_table_has_no_structure() -> None:
    assert lake_structures({}, _two_lakes(40.0), None, LakeRefinement(enabled=False)) == ()
    assert lake_structures({}, _two_lakes(40.0), None, None) == ()


def _structure_labels(wall_x: float, **overrides) -> list[tuple[str, float, float]]:
    lake = LakeRefinement(
        enabled=True,
        cell_size=80.0,
        buffer=160.0,
        dam_cell_size=60.0,
        dam_buffer=130.0,
        **overrides,
    )
    wall = LineString([(wall_x, 6781273.0), (wall_x + 100.0, 6781273.0)])
    structures = lake_structures(
        {"r": wall}, {"r": box(0, 0, 1000, 600)}, Point(331315.0, 6781273.0), lake
    )
    return [(s.label, s.size_m, s.buffer_m) for s in structures]


DISK_ROWS = [
    pytest.param(329300.0, {}, [("voile:r", 60.0, 260.0), ("dam_outlet", 60.0, 130.0)], id="far"),
    pytest.param(331215.0, {}, [("voile:r", 60.0, 260.0)], id="wall reaches the outlet"),
    pytest.param(
        331215.0,
        {"dam_outlet_disk": True},
        [("voile:r", 60.0, 260.0), ("dam_outlet", 60.0, 130.0)],
        id="disk forced",
    ),
    pytest.param(329300.0, {"dam_outlet_disk": False}, [("voile:r", 60.0, 260.0)], id="disk off"),
]


@pytest.mark.parametrize(("wall_x", "overrides", "expected"), DISK_ROWS)
def test_dam_outlet_disk(wall_x, overrides, expected) -> None:
    assert _structure_labels(wall_x, **overrides) == expected


def test_shores_of_a_lake_with_an_arm_and_a_neighbour() -> None:
    arm = shapely.from_wkt(
        "POLYGON ((0 0, 300 0, 300 100, 160 100, 160 110, 300 110, 300 200, 0 200, 0 0))"
    )
    neighbour = box(330, 40, 500, 180)
    shores = shore_rings([arm, neighbour], lambda xy: np.full(len(np.atleast_2d(xy)), 20.0), 20.0)
    assert [p.area for p in shores.polygons] == pytest.approx(
        [59931.91915970991, 23800.0], rel=1e-12
    )
    assert shores.radius_m == (12.0, 12.0)
    assert shores.left_out_m2 == (0.0, 0.0)
    assert shores.taken_in_m2 == pytest.approx((1331.9191597099177, 0.0), rel=1e-12)
    digest = hashlib.sha256(b"".join(shapely.to_wkb(p) for p in shores.polygons)).hexdigest()
    assert digest == "00be499eaae150cdbde61d7663af44aab076019572cd524fc784f770b799de46"
    assert len(shores.notes()) == 1


# --- the refinement zones ----------------------------------------------------------------

ZONE_GRID = RasterGrid(0.0, 500.0, 0.0, 400.0, 10.0, 10.0, 40, 50, None)
RUN_VERTICES = np.array(
    [[0, 0], [100, 0], [100, 100], [0, 100], [200, 0], [200, 100], [300, 0], [300, 100]],
    dtype=float,
)
RUN_CELLS = np.array([[0, 1, 2, 3], [1, 4, 5, 2], [4, 6, 7, 5]], dtype=np.int64)


def test_cells_on_grid() -> None:
    mask = cells_on_grid(RUN_VERTICES, RUN_CELLS, np.array([True, False, True]), grid(20, 40, 10.0))
    assert int(mask.sum()) == 200
    assert sha(mask) == "460d24cb425013d361f8af611cdaa7eec7c51bb60311db74cce7a8dc884325b7"


def test_threshold_zones() -> None:
    streams = (
        LineString([(255.0, 5.0), (255.0, 395.0)]),
        LineString([(255.0, 205.0), (445.0, 205.0)]),
    )
    runs = {
        ("r1", "watertable_depth"): RunField(
            "sim1",
            RUN_VERTICES,
            RUN_CELLS,
            np.array([0.5, 3.0, np.nan]),
            np.array([2.0, 4.0, np.nan]),
        )
    }
    zones = [
        RefinementZone(where="height_above_stream", below=2.0, cell_size=20.0),
        RefinementZone(where="watertable_depth", below=1.0, run="r1", cell_size=15.0, buffer=45.0),
    ]
    regions, notes = refinement_regions(zones, ZONE_GRID, _random_dem(holes=False), streams, runs)
    assert notes == ()
    first, second = regions
    assert (first.cell_size_m, first.ramp_m, first.label, first.source_run) == (
        20.0, 40.0, "height_above_stream below 2 m", None,
    )  # fmt: skip
    assert int(first.region.mask.sum()) == 512
    assert (
        sha(first.region.mask) == "1f68d03a856c7b75e05d076e9a80187fb3de284715b8e5975be52b996c8232cc"
    )
    assert (second.cell_size_m, second.ramp_m, second.label, second.source_run) == (
        15.0, 45.0, "watertable_depth below 1 m in run r1", "sim1",
    )  # fmt: skip
    assert int(second.region.mask.sum()) == 100
    assert (
        sha(second.region.mask)
        == "049b644d105571a22b3f46954c8fad72ed0bf827e3ac8204fe8af230afe79c84"
    )


def test_a_threshold_that_selects_nothing_adds_a_note_and_no_term() -> None:
    zone = RefinementZone(where="watertable_depth", below=0.1, run="r1", cell_size=20.0)
    runs = {
        ("r1", "watertable_depth"): RunField(
            "sim1",
            RUN_VERTICES,
            RUN_CELLS,
            np.array([0.5, 3.0, np.nan]),
            np.array([2.0, 4.0, np.nan]),
        )
    }
    (region,), notes = refinement_regions([zone], ZONE_GRID, np.ones((40, 50)), None, runs)
    assert region.region.is_empty
    assert notes == (
        "refinement zone watertable_depth below 0.1 m in run r1 selects no pixel: it refines nothing",
    )
    inputs = MeshInputs(domain=box(0, 0, 500, 400), grid=ZONE_GRID, zones=(region,))
    options = MeshOptions(engine="triangle", cell_size=60.0)
    assert refinement_terms(options, inputs, [], 60.0, 10.0) == []


def test_layer_zone_dilates_a_line_by_its_buffer(tmp_path: Path) -> None:
    gpd = pytest.importorskip("geopandas")
    path = tmp_path / "zone.geojson"
    gpd.GeoDataFrame(geometry=[LineString([(0, 0), (100, 0)])], crs="EPSG:2154").to_file(path)
    g = RasterGrid(0.0, 500.0, 0.0, 400.0, 10.0, 10.0, 40, 50, "EPSG:2154")
    (region,), notes = refinement_regions([RefinementZone(path=path, cell_size=10.0)], g)
    assert region.region.bounds == pytest.approx((-20.0, -20.0, 120.0, 20.0))
    assert (region.cell_size_m, region.ramp_m) == (10.0, 20.0)
    assert notes == ()


def test_structures_become_terms_dilated_by_their_buffer() -> None:
    options = MeshOptions(
        engine="triangle",
        cell_size=60.0,
        lake_refinement=LakeRefinement(enabled=True, cell_size=30.0, interior_size=20.0),
    )
    disk = LakeStructure("dam_outlet", None, Point(100.0, 100.0), 15.0, 60.0)
    lake = box(0, 0, 50, 50)
    inputs = MeshInputs(
        domain=box(0, 0, 500, 400), grid=ZONE_GRID, lakes=(("a", lake),), lake_structures=(disk,)
    )
    names = [t.name for t in refinement_terms(options, inputs, [], 60.0, 10.0)]
    assert names == ["lake_shore", "lake_interior", "structure:dam_outlet"]
    terms = refinement_terms(options, inputs, [], 60.0, 10.0)
    assert terms[2].region.area == pytest.approx(Point(100, 100).buffer(60.0).area)
    assert (terms[0].ramp_m, terms[1].ramp_m) == (60.0, 200.0)


def test_barrier_corners_get_a_term() -> None:
    barrier = LineFamily("barriers", "face", (LineString([(0, 0), (30, 0), (30, 20)]),))
    (term,) = sizing.barrier_corner_terms([barrier], 60.0, 5.0)
    assert (term.name, term.size_m, term.ramp_m) == ("barrier_corner:0", 20.0, 0.0)
    assert sizing.barrier_corner_terms([barrier], 10.0, 5.0) == []


# --- refusals ----------------------------------------------------------------------------

G_REFUSE = grid(60, 80, 10.0)

REFUSALS = [
    pytest.param(
        lambda: PixelRegion(np.ones((3, 3), dtype=bool), G_REFUSE),
        r"HMPY\.E303: a pixel region has shape \(3, 3\), the grid is \(60, 80\)",
        id="mask of another shape",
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
        r"HMPY\.E303: a pixel region lies on another grid than the size field",
        id="region of another grid",
    ),
    pytest.param(
        lambda: build_size_field(G_REFUSE, 0.0, 0.0, [], None, 0.5),
        r"HMPY\.E303: size field values must be finite and above 0 m",
        id="size field of zero",
    ),
    pytest.param(
        lambda: height_above_stream(np.ones((4, 4)), np.zeros((4, 3), dtype=bool), 1.0, 1.0),
        r"HMPY\.E303: the elevation \(4, 4\) and the stream pixels \(4, 3\) differ in shape",
        id="stream pixels of another shape",
    ),
    pytest.param(
        lambda: height_above_stream(np.ones((4, 4)), np.zeros((4, 4), dtype=bool), 1.0, 1.0),
        r"HMPY\.E303: no stream pixel lies on the DEM",
        id="no stream",
    ),
    pytest.param(
        lambda: refinement_regions(
            [RefinementZone(where="height_above_stream", below=2.0, cell_size=20.0)],
            ZONE_GRID,
            np.ones((40, 50)),
            None,
        ),
        r"HMPY\.E303: \[\[mesh\.refinement_zone\]\] where = 'height_above_stream' .* none was traced",
        id="no traced network",
    ),
    pytest.param(
        lambda: refinement_regions(
            [RefinementZone(where="seepage", above=1.0, run="r9", cell_size=20.0)],
            ZONE_GRID,
            np.ones((40, 50)),
            None,
            {},
        ),
        r"HMPY\.E303: .* where = 'seepage' names run 'r9', and the mesh step read no such field",
        id="field of an unknown run",
    ),
]


@pytest.mark.parametrize(("call", "message"), REFUSALS)
def test_refusals(call, message) -> None:
    with pytest.raises(MeshError, match=message) as caught:
        call()
    assert caught.value.code == "E303"


def test_import_order_is_free() -> None:
    import subprocess
    import sys

    for first in ("hydromodpy.mesh.plan", "hydromodpy.mesh.sizing"):
        code = f"import {first}, hydromodpy.mesh.sizing, hydromodpy.mesh.plan"
        done = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
