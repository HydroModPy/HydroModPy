"""The crossing notch cuts a road embankment on the channel down to the bed line.

The bench is a valley of 21 x 21 cells of 10 m. The channel runs south down column 10, the bed
drops one metre per row, the sides rise half a metre per column away from the axis, and a road
is a band of rows raised across the whole width. The cases and their numbers are those of the
v2 tests of `crossing_notch`, whose expected values are closed forms of this valley.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import geopandas as gpd
import numpy as np
import pytest
from pydantic import ValidationError
from rasterio.transform import from_origin
from shapely.geometry import LineString, MultiLineString, Point, box

from hydromodpy.errors import ConfigError, DataError, NotFoundError
from hydromodpy.terrain import corrections
from hydromodpy.terrain.corrections import (
    Channel,
    Crossings,
    EnforceLakes,
    NotchReport,
    close_notch,
    first_pass_channel,
    notch_array,
    read_crossings,
    read_lakes,
    report_document,
)
from hydromodpy.terrain.dem import Raster

N, RES, AXIS, CRS = 21, 10.0, 10, "EPSG:2154"
TRANSFORM = from_origin(0.0, N * RES, RES, RES)
SOUTH, WEST = 8, 32


def x_of(col: int) -> float:
    return (col + 0.5) * RES


def y_of(row: int) -> float:
    return N * RES - (row + 0.5) * RES


def bed(row: int) -> float:
    return 100.0 - row


@dataclass
class Bench:
    dem: np.ndarray
    streams: np.ndarray
    d8: np.ndarray
    acc: np.ndarray
    network: gpd.GeoDataFrame


def build(*, embankment_rows: tuple[int, ...] = (), height: float = 0.0) -> Bench:
    rows, cols = np.arange(N)[:, None], np.arange(N)[None, :]
    dem = (100.0 - rows + 0.5 * np.abs(cols - AXIS)).astype("float32")
    for row in embankment_rows:
        dem[row, :] += height
    streams = np.zeros((N, N), dtype=bool)
    streams[:, AXIS] = True
    d8 = np.full((N, N), SOUTH, dtype=int)
    d8[N - 1, :] = 0
    acc = np.ones((N, N))
    acc[:, AXIS] = np.arange(1, N + 1)
    line = LineString([(x_of(AXIS), N * RES - 1.0), (x_of(AXIS), 1.0)])
    return Bench(dem, streams, d8, acc, gpd.GeoDataFrame(geometry=[line], crs=CRS))


def structures(*rows: tuple[str, object]) -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame(
        {
            "kind": [kind for kind, _ in rows],
            "source": ["custom"] * len(rows),
            "name": [""] * len(rows),
            "drop_m": [float("nan")] * len(rows),
        },
        geometry=[geometry for _, geometry in rows],
        crs=CRS,
    )


def road_along(row: int) -> LineString:
    return LineString([(0.0, y_of(row)), (N * RES, y_of(row))])


def bridge_at(col: int, row: int) -> Point:
    return Point(x_of(col), y_of(row))


def notch(
    valley: Bench,
    crossings: gpd.GeoDataFrame,
    *,
    kinds: tuple[str, ...] = ("road", "railway", "bridge"),
    notch_width_m: float = 10.0,
    bed_reach_m: float = 30.0,
    max_depth_m: float = 3.0,
    snap_radius_m: float = 30.0,
    lakes: Sequence = (),
    max_passes: int = 5,
) -> tuple[np.ndarray, NotchReport]:
    options = Crossings(
        kinds=list(kinds),
        notch_width=notch_width_m,
        bed_reach=bed_reach_m,
        max_depth=max_depth_m,
        snap_radius=snap_radius_m,
    )
    channel = Channel(valley.streams, valley.d8, valley.acc, valley.network, 0.0)
    report = NotchReport(parameters={})
    out, _ = notch_array(
        valley.dem, -9999.0, TRANSFORM, channel, crossings, options, report, lakes, max_passes
    )
    return out, report


ROW, HEIGHT = 10, 2.5
POND_LEVEL, CREST = 95.0, 100.0
X, Y = x_of(AXIS), y_of(ROW)
ELSEWHERE = LineString([(0.0, y_of(3)), (60.0, y_of(3))])
SHORT_ROAD = LineString([(0.0, Y), (60.0, Y)])


def _road(row: int = ROW, *extra: tuple[str, object], height: float = HEIGHT, rows=None):
    valley = build(embankment_rows=rows or (row,), height=height)
    return valley, structures(("road", road_along(row)), *extra)


def _embanked(*rows):
    return build(embankment_rows=(ROW,), height=HEIGHT), structures(*rows)


def _along(kind: str, line=None, *extra: tuple[str, object]):
    return _embanked((kind, line or road_along(ROW)), *extra)


def _at(kind: str, col: int):
    return _embanked((kind, bridge_at(col, ROW)))


def _pond_behind_a_dam():
    """A flat pond on rows 3 to 9, a dam crest on row 10, the channel below it."""
    valley = build()
    valley.dem[3:ROW, :] = np.minimum(valley.dem[3:ROW, :], POND_LEVEL)
    valley.dem[3:ROW, AXIS] = POND_LEVEL
    valley.dem[ROW, :] = CREST
    return valley


def _cut_network():
    """The extracted vector is cut at its junctions: both pieces touch the road."""
    valley, crossings = _road()
    lines = [LineString([(X, N * RES - 1.0), (X, Y)]), LineString([(X, Y), (X, 1.0)])]
    valley.network = gpd.GeoDataFrame(geometry=lines, crs=CRS)
    return valley, crossings


def _split_road():
    halves = LineString([(0.0, Y), (X, Y)]), LineString([(X, Y), (N * RES, Y)])
    return _embanked(*(("road", half) for half in halves))


def _channel_vector_at(x_m: float, road: LineString):
    """A road over a channel vector drawn at *x_m*, which may not be where the channel pixels are."""
    valley, crossings = _embanked(("road", road))
    valley.network = gpd.GeoDataFrame(
        geometry=[LineString([(x_m, N * RES + 500.0), (x_m, -500.0)])], crs=CRS
    )
    return valley, crossings


def _outlet_beyond_the_grid():
    valley, crossings = _road(N - 2, height=2.0)
    valley.d8[N - 1, :] = SOUTH
    return valley, crossings


def _no_network():
    valley, crossings = _road()
    valley.network = gpd.GeoDataFrame(geometry=[], crs=CRS)
    return valley, crossings


def _cut(**options):
    valley, crossings = _road()
    return valley, *notch(valley, crossings, **options)


def test_embankment_cut_to_the_bed() -> None:
    valley, out, report = _cut()
    assert valley.dem[ROW, AXIS] == pytest.approx(bed(ROW) + HEIGHT)
    assert out[ROW, AXIS] == pytest.approx(bed(ROW))
    assert np.argwhere(out != valley.dem).tolist() == [[ROW, AXIS]]
    assert (out <= valley.dem).all()
    assert (report.crossing_points, report.notched, report.skipped) == ({"road": 1},) * 2 + ({},)
    assert (report.pixels_lowered, report.capped_pixels) == (1, 0)
    assert report.max_lowering_m == pytest.approx(HEIGHT)
    assert report.median_lowering_m == pytest.approx(HEIGHT)


def test_bed_on_both_sides() -> None:
    """The line joins the two bed levels, so a steeper reach is followed, not levelled."""
    valley, crossings = _road()
    valley.dem[ROW + 3, AXIS] -= 1.0
    out, _ = notch(valley, crossings)
    assert out[ROW, AXIS] == pytest.approx(
        (valley.dem[ROW - 3, AXIS] + valley.dem[ROW + 3, AXIS]) / 2
    )


# fmt: off
NOTCHED = {
    "bed reach shorter than asked": (lambda: _road(2, height=2.0), {"bed_reach_m": 50.0}, 2, {}),
    "bridge snapped within the radius": (lambda: _at("bridge", AXIS + 2), {"snap_radius_m": 30.0}, ROW, {"notched": {"bridge": 1}}),
    "bridge reached by a wider radius": (lambda: _at("bridge", AXIS + 6), {"snap_radius_m": 70.0}, ROW, {"notched": {"bridge": 1}}),
    "dam farther than the snap radius": (lambda: _road(ROW, ("dam", bridge_at(AXIS + 5, ROW))), {"snap_radius_m": 30.0}, ROW, {"notched": {"road": 1}}),
    "lake away from the chain": (_road, {"lakes": [box(0.0, 0.0, 30.0, 30.0)]}, ROW, {}),
    "kind read stripped and in lower case": (lambda: _along(" Road "), {}, ROW, {"features": {"road": 1}}),
    "railway cut like a road": (lambda: _along("railway"), {}, ROW, {"notched": {"railway": 1}}),
    "bridge drawn as a line cut like a road": (lambda: _along("bridge"), {}, ROW, {"notched": {"bridge": 1}}),
    "channel cut at the crossing": (_cut_network, {}, ROW, {"crossing_points": {"road": 1}}),
    "bridge of one source and road of another": (lambda: _road(ROW, ("bridge", bridge_at(AXIS + 1, ROW))), {}, ROW, {}),
    "road split in two at the stream": (_split_road, {}, ROW, {"crossing_points": {"road": 1}}),
    "road laid along the channel": (lambda: _along("road", LineString([(X, y_of(8)), (X, y_of(12))])), {}, ROW, {"features": {"road": 1}}),
    "channel left to the edge of the grid": (_outlet_beyond_the_grid, {}, N - 2, {}),
    "road drawn as a multiline": (lambda: _along("road", MultiLineString([road_along(ROW), ELSEWHERE])), {}, ROW, {"features": {"road": 1}}),
}
# fmt: on


@pytest.mark.parametrize(
    ("case", "options", "row", "expected"), NOTCHED.values(), ids=list(NOTCHED)
)
def test_one_crossing_cut(case, options, row, expected) -> None:
    valley, crossings = case()
    out, report = notch(valley, crossings, **options)
    assert out[row, AXIS] == pytest.approx(bed(row))
    assert sum(report.crossing_points.values()) == sum(report.notched.values()) == 1
    assert report.skipped == {}
    for name, value in expected.items():
        assert getattr(report, name) == value


# fmt: off
UNTOUCHED = {
    "weir drawn across the channel": (lambda: _along("weir"), {}, {"notched": {}}),
    "dam drawn across the channel": (lambda: _along("dam"), {}, {"notched": {}}),
    "kind left out by the kinds option": (_road, {"kinds": ("railway",)}, {"features": {}}),
    "road stopping before the channel": (lambda: _along("road", SHORT_ROAD), {}, {"crossing_points": {}, "features": {"road": 1}}),
    "no channel vector": (_no_network, {}, {"crossing_points": {}, "features": {"road": 1}}),
}
# fmt: on


@pytest.mark.parametrize(("case", "options", "expected"), UNTOUCHED.values(), ids=list(UNTOUCHED))
def test_no_crossing_no_cut(case, options, expected):
    valley, crossings = case()
    out, report = notch(valley, crossings, **options)
    assert (out == valley.dem).all()
    for name, value in expected.items():
        assert getattr(report, name) == value


def _nodata_bed():
    valley, crossings = _road(height=2.0)
    valley.dem[7, AXIS] = -9999.0
    return valley, crossings


def _short_channel():
    valley, crossings = _road()
    valley.streams[:, AXIS] = False
    valley.streams[:4, AXIS] = True
    return valley, crossings


def _lake_on_the_chain():
    pond = box(x_of(AXIS - 4), y_of(ROW - 1), x_of(AXIS + 4), y_of(5))
    return _pond_behind_a_dam(), structures(("road", road_along(ROW))), [pond]


# fmt: off
SKIPPED = {
    "channel head": (lambda: _road(0, height=2.0), {}, "no_upstream_reach"),
    "outlet": (lambda: _road(N - 1, height=2.0), {}, "no_downstream_reach"),
    "nodata bed level": (_nodata_bed, {}, "nodata"),
    "bridge beyond the snap radius": (lambda: _at("bridge", AXIS + 6), {"snap_radius_m": 30.0}, "off_channel"),
    "no channel pixel near the crossing": (_short_channel, {}, "no_channel_pixel"),
    "crossing outside the grid": (lambda: _channel_vector_at(X, LineString([(0.0, -300.0), (200.0, -300.0)])), {}, "no_channel_pixel"),
    "channel vector 35 m from the pixels": (lambda: _channel_vector_at(X + 35.0, LineString([(0.0, Y), (200.0, Y)])), {}, "no_channel_pixel"),
    "ground already at the bed line": (lambda: (build(), _along("road")[1]), {}, "nothing_to_lower"),
    "dam declared in the same file": (lambda: (_pond_behind_a_dam(), _along("road", None, ("dam", bridge_at(AXIS, ROW)))[1]), {}, "dam_or_weir"),
    "weir within the snap radius": (lambda: _road(ROW, ("weir", bridge_at(AXIS + 2, ROW))), {"snap_radius_m": 30.0}, "dam_or_weir"),
    "declared lake on the chain": (lambda: _lake_on_the_chain()[:2], {"lakes": _lake_on_the_chain()[2]}, "dam_or_weir"),
    "polygon structure": (lambda: _embanked(("road", bridge_at(AXIS, ROW).buffer(5.0))), {}, "unsupported_geometry"),
}
# fmt: on


@pytest.mark.parametrize(("case", "options", "reason"), SKIPPED.values(), ids=list(SKIPPED))
def test_skipped_crossings(case, options, reason) -> None:
    valley, crossings = case()
    out, report = notch(valley, crossings, **options)
    assert np.array_equal(out, valley.dem)
    assert (report.skipped, report.pixels_lowered) == ({reason: 1}, 0)
    assert report.skipped_detail[0]["reason"] == reason


def test_road_crossing_twice():
    # One road that loops back over the channel crosses it at rows 5 and 15.
    loop = LineString(
        [
            (X - 20.0, y_of(5)),
            (X + 20.0, y_of(5)),
            (X + 20.0, y_of(15)),
            (X - 20.0, y_of(15)),
        ]
    )
    valley = build(embankment_rows=(5, 15), height=HEIGHT)
    out, report = notch(valley, structures(("road", loop)))
    for row in (5, 15):
        assert out[row, AXIS] == pytest.approx(bed(row))
    assert (report.features, report.crossing_points, report.notched) == (
        {"road": 1},
        {"road": 2},
        {"road": 2},
    )


def test_notch_pixel_without_data_stays() -> None:
    valley, crossings = _road(height=2.0)
    valley.dem[ROW, AXIS + 1] = -9999.0
    out, _ = notch(valley, crossings, notch_width_m=30.0, max_depth_m=5.0)
    assert out[ROW, AXIS + 1] == -9999.0
    np.testing.assert_allclose(out[ROW, [AXIS - 1, AXIS]], [bed(ROW)] * 2)


def test_dam_skip_message() -> None:
    valley = _pond_behind_a_dam()
    road_and_dam = ("road", road_along(ROW)), ("dam", bridge_at(AXIS, ROW))
    out, report = notch(valley, structures(*road_and_dam), kinds=("road",))
    off = notch(valley, _at("bridge", AXIS + 6)[1], snap_radius_m=30.0)[1]
    assert np.array_equal(out, valley.dem)
    assert (report.crossing_points, report.notched, report.capped_pixels) == ({"road": 1}, {}, 0)
    assert report.skipped_detail[0]["kind"] == "road"
    assert "dam" in report.skipped_detail[0]["meaning"]
    assert (off.skipped_detail[0]["kind"], off.crossing_points) == ("bridge", {})


def test_unsettled_spans_skipped() -> None:
    valley, crossings = _road(8, ("railway", road_along(11)), rows=(8, 11))
    out, report = notch(valley, crossings, max_passes=1)
    assert (out == valley.dem).all()
    assert report.skipped == {"no_bed_end": 2}


@pytest.mark.parametrize(
    ("frame", "reason"),
    [
        (
            lambda: structures(("route", road_along(ROW))),
            r"\['route'\] are not allowed",
        ),
        (lambda: gpd.GeoDataFrame(geometry=[road_along(ROW)], crs=CRS), "no 'kind'"),
    ],
    ids=["unknown kind", "no kind column"],
)
def test_refusals(frame, reason) -> None:
    with pytest.raises(DataError, match=reason) as raised:
        notch(build(embankment_rows=(ROW,), height=HEIGHT), frame())
    assert raised.value.code == "E201"


@pytest.mark.parametrize(
    ("height", "cap", "extra", "lowering", "capped"),
    [
        (6.0, 3.0, (), 3.0, 1),
        (3.0, 3.0, (), 3.0, 0),
        (6.0, 10.0, (), 6.0, 0),
        (6.0, 3.0, (("bridge", bridge_at(AXIS, ROW)),), 3.0, 1),
    ],
    ids=["cap bites", "line lands on the cap", "cap above the embankment", "two over one pixel"],
)
def test_max_depth(height, cap, extra, lowering, capped) -> None:
    """A road and a bridge at the same crossing lower the pixel once, to the cap at most."""
    valley, crossings = _road(ROW, *extra, height=height)
    out, report = notch(valley, crossings, max_depth_m=cap)
    assert valley.dem[ROW, AXIS] - out[ROW, AXIS] == pytest.approx(lowering)
    assert report.max_lowering_m == pytest.approx(lowering)
    assert report.capped_pixels == capped


JUNCTION_ROW, TRIBUTARY_BED = 12, 60.0


def _forked(*, tributary_acc: float, main_acc: float = 2.0):
    """The main channel with a tributary from the east joining at the junction row."""
    valley, crossings = _road(14, height=2.0)
    tributary = (JUNCTION_ROW, slice(AXIS + 1, AXIS + 6))
    valley.streams[tributary], valley.d8[tributary] = True, WEST
    valley.acc[tributary], valley.dem[tributary] = tributary_acc, TRIBUTARY_BED
    valley.acc[JUNCTION_ROW - 1, AXIS] = main_acc
    return valley, notch(valley, crossings, bed_reach_m=40.0, max_depth_m=30.0)[0]


def test_walk_climbs_the_larger_branch() -> None:
    valley, out = _forked(tributary_acc=50.0)
    # 13 (10 m), the junction row (20 m), then east along the tributary: 30 m and 40 m.
    z_down = bed(14 + 4)
    assert out[14, AXIS] == pytest.approx(TRIBUTARY_BED + (z_down - TRIBUTARY_BED) * 0.5)
    assert (out[JUNCTION_ROW, AXIS + 1 :] == valley.dem[JUNCTION_ROW, AXIS + 1 :]).all()
    assert _forked(tributary_acc=1.0, main_acc=11.0)[1][14, AXIS] == pytest.approx(bed(14))


@pytest.mark.parametrize(
    ("rows", "second", "options", "notched"),
    [
        ((5, 15), "road", {}, {"road": 2}),
        ((8, 11), "railway", {}, {"road": 1, "railway": 1}),
        ((9, 10), "railway", {}, None),
        ((8, 12), "railway", {"bed_reach_m": 60.0}, None),
    ],
    ids=["two roads far apart", "thirty metres apart", "one cell apart", "reach over both"],
)
def test_two_notches_are_independent(rows, second, options, notched) -> None:
    valley, crossings = _road(rows[0], (second, road_along(rows[1])), rows=rows)
    out, report = notch(valley, crossings, **options)
    for row in rows:
        assert out[row, AXIS] == pytest.approx(bed(row))
    assert (out[rows[0] + 1 : rows[1], :] == valley.dem[rows[0] + 1 : rows[1], :]).all()
    if notched is not None:
        assert (report.skipped, report.notched, report.pixels_lowered) == ({}, notched, 2)


@pytest.mark.parametrize("width", [4.0, 30.0, 60.0], ids=["below the cell size", "30 m", "60 m"])
def test_notch_width(width) -> None:
    valley, out, _ = _cut(notch_width_m=width, max_depth_m=5.0)
    rows, cols = np.nonzero(out != valley.dem)
    assert set(rows.tolist()) == {ROW}
    half = int(width // RES) // 2
    assert set(cols.tolist()) == set(range(AXIS - half, AXIS + half + 1))
    for col in set(cols.tolist()):
        assert out[ROW, col] == pytest.approx(bed(ROW))
    assert (out <= valley.dem).all()
    # The reach is 30 m: the up end (7, 10) and the pixel beside it stay.
    assert (out[7, AXIS - 1 : AXIS + 1] == valley.dem[7, AXIS - 1 : AXIS + 1]).all()


RES5, N5, AXIS5, ROAD5 = 5.0, 61, 30, 30


@pytest.mark.parametrize("width", [10.0, 20.0, 40.0])
def test_five_metre_dem(width) -> None:
    """A 5 m DEM: banks 1 m above a concave bed, a 15 m embankment on three rows."""
    rows, cols = np.arange(N5)[:, None], np.arange(N5)[None, :]
    bed = 100.0 - 0.05 * rows + 0.0004 * rows**2
    dem = (bed + np.where(cols == AXIS5, 0.0, 1.0 + 0.2 * np.abs(cols - AXIS5))).astype("float32")
    dem[ROAD5 - 1 : ROAD5 + 2, :] += 2.0
    streams, d8, acc = np.zeros((N5, N5), bool), np.full((N5, N5), 8, int), np.ones((N5, N5))
    streams[:, AXIS5], d8[N5 - 1, :], acc[:, AXIS5] = True, 0, np.arange(1, N5 + 1)
    x, y = (AXIS5 + 0.5) * RES5, N5 * RES5 - (ROAD5 + 0.5) * RES5
    network = gpd.GeoDataFrame(geometry=[LineString([(x, N5 * RES5 - 1), (x, 1)])], crs=CRS)
    road = structures(("road", LineString([(0, y), (N5 * RES5, y)])))
    options = Crossings(
        kinds=["road"], notch_width=width, bed_reach=50.0, max_depth=5.0, snap_radius=30.0
    )
    channel = Channel(streams, d8, acc, network, 0.0)
    report = NotchReport(parameters={})
    out, _ = notch_array(
        dem, -9999.0, from_origin(0.0, N5 * RES5, RES5, RES5), channel, road, options, report
    )
    # The reach is 50 m: the ends are ten pixels on each side of the crossing.
    for row in (ROAD5 - 10, ROAD5 + 10):
        assert (out[row, :] == dem[row, :]).all()
    if width == 10.0:
        moved = np.argwhere(out < dem - 1e-4)
        assert set(moved[:, 0].tolist()) == {ROAD5 - 1, ROAD5, ROAD5 + 1}
        assert set(moved[:, 1].tolist()) == {AXIS5 - 1, AXIS5, AXIS5 + 1}
        assert report.pixels_lowered == 9
        # The bed is not a straight line, so a bank pixel takes the level of its own row.
        levels = [out[row, AXIS5 - 1] for row in (ROAD5 - 1, ROAD5, ROAD5 + 1)]
        assert out[ROAD5, AXIS5] == pytest.approx(out[ROAD5, AXIS5 + 1])
        assert len({round(float(level), 4) for level in levels}) == 3
        assert (out <= dem).all()


# The public entry point on a Raster, the footprint, and the report document.


def test_notch_on_a_raster_gives_footprint_and_report() -> None:
    valley, crossings = _road()
    dem = Raster(valley.dem.astype("float64"), tuple(TRANSFORM)[:6], CRS, -9999.0)
    channel = first_pass_channel(
        Raster(valley.streams.astype("int16"), dem.transform, CRS, None),
        Raster(valley.d8.astype("int16"), dem.transform, CRS, -32768),
        Raster(valley.acc.astype("float32"), dem.transform, CRS, None),
        valley.network,
        catchment_area_km2=1.5,
    )
    options = Crossings(bed_reach=30.0)
    lowered, footprint, report = corrections.notch(dem, crossings, channel, options)
    assert lowered.values[ROW, AXIS] == pytest.approx(bed(ROW))
    assert np.argwhere(footprint).tolist() == [[ROW, AXIS]]
    assert footprint.dtype == bool
    assert report.catchment_area_km2_before == 1.5
    document = report_document(close_notch(report, 1.4))
    assert document["pixels_lowered"] == 1
    assert document["catchment_area_km2_after"] == 1.4
    assert document["parameters"]["kinds"] == ["road", "railway", "bridge"]
    assert lowered.transform == dem.transform


# The refusals of the options and of the layers.

LAKE_MESSAGES = {
    "slope": "the lake ramp of the routing DEM is removed, D already crosses the lake",
    "buffer_m": "the lake ramp of the routing DEM is removed, D already crosses the lake",
    "capture_radius_m": "the stream capture is removed, D already crosses the lake; raise",
    "capture_max_streams": "the stream capture is removed, D already crosses the lake",
    "capture_min_acc_fraction": "the stream capture is removed, D already crosses the lake",
}


@pytest.mark.parametrize(("key", "message"), LAKE_MESSAGES.items())
def test_removed_lake_keys_are_refused(key, message) -> None:
    with pytest.raises(ValidationError) as raised:
        EnforceLakes(**{"enabled": True, key: 1.0})
    assert f"'{key}' is not accepted any more: {message}" in str(raised.value)


@pytest.mark.parametrize(
    "options",
    [{"kinds": []}, {"kinds": ["weir"]}, {"notch_width": 0}, {"bogus": 1}],
    ids=["no kind", "weir is not notched", "zero width", "unknown key"],
)
def test_bad_crossings_options(options) -> None:
    with pytest.raises(ValidationError):
        Crossings(**options)


def test_layers_refused(scratch) -> None:
    with pytest.raises(ConfigError, match="HMPY.E102: .*without a path"):
        read_crossings(None, None)
    with pytest.raises(NotFoundError, match="points to nothing"):
        read_crossings(scratch / "none.gpkg", None)
    with pytest.raises(ConfigError, match="HMPY.E102: .*lake_geometry_path"):
        read_lakes(None, None)
    with pytest.raises(NotFoundError, match="not found"):
        read_lakes(scratch / "none.gpkg", None)


def test_layers_read_and_reproject(scratch) -> None:
    path = scratch / "crossings.gpkg"
    structures(("road", road_along(ROW))).to_file(path, driver="GPKG")
    frame = read_crossings(path, "EPSG:4326")
    assert frame.crs.to_epsg() == 4326
    lakes = scratch / "lakes.gpkg"
    gpd.GeoDataFrame(geometry=[box(0, 0, 10, 10), None], crs=CRS).to_file(lakes, driver="GPKG")
    assert len(read_lakes(lakes, None)) == 1
