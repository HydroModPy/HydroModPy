"""The laws of the crossing notch, on a synthetic valley bench.

The bench is a valley of 21 x 21 pixels of 10 m: the channel runs south down column 10,
the bed drops one metre per row, the banks rise half a metre per column away from the
axis, and a road is a band of rows raised across the whole width. The closed forms of this
valley are the expected values: the notch cuts the embankment down to the bed line read
on the channel pixels up- and downstream of the crossing.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import geopandas as gpd
import numpy as np
import pytest
from pydantic import ValidationError
from rasterio.transform import from_origin
from shapely.geometry import LineString, Point, box

from hydromodpy.errors import ConfigError, DataError, NotFoundError
from hydromodpy.terrain import corrections
from hydromodpy.terrain.corrections import (
    SKIP_REASONS,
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
SOUTH = 8
ROW, HEIGHT = 10, 2.5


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


def build(embankment_rows: tuple[int, ...] = (), height: float = 0.0) -> Bench:
    rows, cols = np.arange(N)[:, None], np.arange(N)[None, :]
    dem = (100.0 - rows + 0.5 * np.abs(cols - AXIS)).astype("float32")
    for row in embankment_rows:
        dem[row, :] += height
    streams = np.zeros((N, N), bool)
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


def one_road(row: int = ROW, *extra: tuple[str, object], height: float = HEIGHT, rows=None):
    valley = build(embankment_rows=rows or (row,), height=height)
    return valley, structures(("road", road_along(row)), *extra)


# The laws of the cut.


def test_the_burned_channel_is_lower_than_its_banks() -> None:
    valley, crossings = one_road()

    out, report = notch(valley, crossings)

    # The bed line through the two ends read 30 m away passes through bed(ROW) at the
    # crossing, so the embankment pixel is cut exactly to the bed.
    assert out[ROW, AXIS] == pytest.approx(bed(ROW))
    assert valley.dem[ROW, AXIS] == pytest.approx(bed(ROW) + HEIGHT)
    # A 10 m notch reaches no further than the channel pixel: the banks keep their height.
    assert out[ROW, AXIS - 1] == valley.dem[ROW, AXIS - 1]
    assert out[ROW, AXIS + 1] == valley.dem[ROW, AXIS + 1]
    assert out[ROW, AXIS] < out[ROW, AXIS - 1]
    assert out[ROW, AXIS] < out[ROW, AXIS + 1]
    assert np.argwhere(out != valley.dem).tolist() == [[ROW, AXIS]]
    assert (report.notched, report.pixels_lowered) == ({"road": 1}, 1)
    assert report.max_lowering_m == pytest.approx(HEIGHT)
    assert report.skipped == {}


@pytest.mark.parametrize(
    ("height", "cap", "lowering", "capped"),
    [
        (6.0, 3.0, 3.0, 1),
        (3.0, 3.0, 3.0, 0),
        (6.0, 10.0, 6.0, 0),
    ],
    ids=["the cap bites", "the bed line lands on the cap", "the cap above the embankment"],
)
def test_the_notch_never_raises_and_never_deeper_than_max_depth(
    height: float, cap: float, lowering: float, capped: int
) -> None:
    valley, crossings = one_road(height=height)

    out, report = notch(valley, crossings, max_depth_m=cap)

    assert (out <= valley.dem).all()  # a notch only digs
    assert (valley.dem - out <= cap + 1e-4).all()  # never deeper than max_depth
    assert valley.dem[ROW, AXIS] - out[ROW, AXIS] == pytest.approx(lowering)
    assert report.max_lowering_m == pytest.approx(lowering)
    assert report.capped_pixels == capped


@pytest.mark.parametrize("width", [4.0, 30.0, 60.0], ids=["below the cell size", "30 m", "60 m"])
def test_the_notch_is_confined_to_its_width(width: float) -> None:
    valley, crossings = one_road()

    out, report = notch(valley, crossings, notch_width_m=width, max_depth_m=5.0)

    assert out[ROW, AXIS] == pytest.approx(bed(ROW))
    moved = out != valley.dem
    # Every lowered pixel lies within half the notch width of the channel line.
    for _, col in np.argwhere(moved):
        assert abs(col - AXIS) * RES <= width / 2.0 + 1e-9
    # And every pixel farther than half the width keeps its height.
    far = np.abs(np.arange(N)[None, :] - AXIS) * RES > width / 2.0 + 1e-9
    assert (out[:, far[0]] == valley.dem[:, far[0]]).all()
    assert (out <= valley.dem).all()
    assert report.pixels_lowered == int(moved.sum())


def test_the_bed_line_joins_the_two_ends_read_around_the_crossing() -> None:
    """The reach below the crossing is steeper, so the line follows it, not the level."""
    valley, crossings = one_road()
    valley.dem[ROW + 3, AXIS] -= 1.0

    out, _ = notch(valley, crossings)

    ends = (float(valley.dem[ROW - 3, AXIS]), float(valley.dem[ROW + 3, AXIS]))
    assert out[ROW, AXIS] == pytest.approx((ends[0] + ends[1]) / 2.0)


# The crossings left alone, one row per reason.


def _pond_behind_a_dam() -> Bench:
    valley = build()
    valley.dem[3:ROW, :] = np.minimum(valley.dem[3:ROW, :], 95.0)
    valley.dem[3:ROW, AXIS] = 95.0
    valley.dem[ROW, :] = 100.0
    return valley


def _short_channel() -> tuple[Bench, gpd.GeoDataFrame]:
    valley, crossings = one_road()
    valley.streams[:, AXIS] = False
    valley.streams[:4, AXIS] = True
    return valley, crossings


def _lake_on_the_chain() -> tuple[Bench, gpd.GeoDataFrame, list]:
    pond = box(x_of(AXIS - 4), y_of(ROW - 1), x_of(AXIS + 4), y_of(5))
    valley = _pond_behind_a_dam()
    return valley, structures(("road", road_along(ROW))), [pond]


def _nodata():
    valley, crossings = one_road(height=2.0)
    valley.dem[7, AXIS] = -9999.0
    return valley, crossings


SKIPPED = {
    "channel head": (lambda: one_road(0, height=2.0), {}, "no_upstream_reach"),
    "outlet": (lambda: one_road(N - 1, height=2.0), {}, "no_downstream_reach"),
    "nodata on the bed": (_nodata, {}, "nodata"),
    "bridge beyond the snap radius": (
        lambda: (
            build(embankment_rows=(ROW,), height=HEIGHT),
            structures(("bridge", bridge_at(AXIS + 6, ROW))),
        ),
        {"snap_radius_m": 30.0},
        "off_channel",
    ),
    "no channel pixel near the crossing": (_short_channel, {}, "no_channel_pixel"),
    "ground already at the bed line": (
        lambda: (build(), structures(("road", road_along(ROW)))),
        {},
        "nothing_to_lower",
    ),
    "dam declared at the crossing": (
        lambda: (
            _pond_behind_a_dam(),
            structures(("road", road_along(ROW)), ("dam", bridge_at(AXIS, ROW))),
        ),
        {},
        "dam_or_weir",
    ),
    "weir within the snap radius": (
        lambda: one_road(ROW, ("weir", bridge_at(AXIS + 2, ROW))),
        {"snap_radius_m": 30.0},
        "dam_or_weir",
    ),
    "declared lake on the chain": (
        lambda: _lake_on_the_chain()[:2],
        {"lakes": _lake_on_the_chain()[2]},
        "dam_or_weir",
    ),
    "span not confirmed by a second pass": (
        lambda: one_road(),
        {"max_passes": 1},
        "no_bed_end",
    ),
    "polygon structure": (
        lambda: (
            build(embankment_rows=(ROW,), height=HEIGHT),
            structures(("road", bridge_at(AXIS, ROW).buffer(5.0))),
        ),
        {},
        "unsupported_geometry",
    ),
}


@pytest.mark.parametrize(("case", "options", "reason"), SKIPPED.values(), ids=list(SKIPPED))
def test_a_skipped_crossing_leaves_the_ground_alone(case, options, reason) -> None:
    valley, crossings = case()

    out, report = notch(valley, crossings, **options)

    assert np.array_equal(out, valley.dem)
    assert (report.skipped, report.pixels_lowered) == ({reason: 1}, 0)
    # The report says which crossing was skipped, where and why.
    assert len(report.skipped_detail) == 1
    skip = report.skipped_detail[0]
    assert skip.reason == reason
    assert skip.meaning == SKIP_REASONS[reason]
    assert 0.0 <= skip.x_m <= N * RES and 0.0 <= skip.y_m <= N * RES


def test_the_report_document_is_the_json_a_run_writes() -> None:
    import json

    valley, crossings = one_road(ROW, ("bridge", bridge_at(AXIS + 6, ROW)))

    _, report = notch(valley, crossings)
    report = close_notch(report, 1.4)

    document = report_document(report)
    assert json.loads(json.dumps(document)) == document  # plain data only
    assert document["notched"] == {"road": 1}
    assert document["skipped"] == {"off_channel": 1}
    detail = document["skipped_detail"][0]
    assert detail["reason"] == "off_channel"
    assert detail["meaning"] == SKIP_REASONS["off_channel"]
    assert detail["kind"] == "bridge"
    assert (detail["x_m"], detail["y_m"]) == (
        pytest.approx(x_of(AXIS + 6)),
        pytest.approx(y_of(ROW)),
    )
    assert document["catchment_area_km2_after"] == 1.4
    assert set(document) == {
        "parameters",
        "features",
        "crossing_points",
        "notched",
        "skipped",
        "skipped_detail",
        "pixels_lowered",
        "max_lowering_m",
        "median_lowering_m",
        "capped_pixels",
        "catchment_area_km2_before",
        "catchment_area_km2_after",
    }


# The crossings that are not crossings at all.


def one_road_along(kind: str):
    valley = build(embankment_rows=(ROW,), height=HEIGHT)
    return valley, structures((kind, road_along(ROW)))


def _no_network():
    valley, _ = one_road()
    valley.network = gpd.GeoDataFrame(geometry=[], crs=CRS)
    return valley, None


UNTOUCHED = {
    "weir drawn across the channel": (lambda: one_road_along("weir"), {}),
    "dam drawn across the channel": (lambda: one_road_along("dam"), {}),
    "kind left out by the kinds option": (lambda: one_road(), {"kinds": ("railway",)}),
    "road stopping before the channel": (
        lambda: (
            build(embankment_rows=(ROW,), height=HEIGHT),
            structures(("road", LineString([(0.0, y_of(ROW)), (60.0, y_of(ROW))]))),
        ),
        {},
    ),
    "no channel vector": (
        lambda: (lambda v: (v[0], structures(("road", road_along(ROW)))))(_no_network()),
        {},
    ),
}


@pytest.mark.parametrize(("case", "options"), UNTOUCHED.values(), ids=list(UNTOUCHED))
def test_no_crossing_no_cut(case, options) -> None:
    valley, crossings = case()

    out, report = notch(valley, crossings, **options)

    assert np.array_equal(out, valley.dem)
    assert report.pixels_lowered == 0 and report.notched == {}


def test_a_road_crossing_twice_is_cut_twice() -> None:
    loop = LineString(
        [
            (x_of(AXIS) - 20.0, y_of(5)),
            (x_of(AXIS) + 20.0, y_of(5)),
            (x_of(AXIS) + 20.0, y_of(15)),
            (x_of(AXIS) - 20.0, y_of(15)),
        ]
    )
    valley = build(embankment_rows=(5, 15), height=HEIGHT)

    out, report = notch(valley, structures(("road", loop)))

    for row in (5, 15):
        assert out[row, AXIS] == pytest.approx(bed(row))
    assert report.crossing_points == {"road": 2}
    assert report.notched == {"road": 2}


def test_two_notches_do_not_eat_each_other() -> None:
    valley, crossings = one_road(5, ("railway", road_along(15)), rows=(5, 15))

    out, report = notch(valley, crossings)

    for row in (5, 15):
        assert out[row, AXIS] == pytest.approx(bed(row))
    assert (out[6:15, :] == valley.dem[6:15, :]).all()  # the reach between them is untouched
    assert report.notched == {"road": 1, "railway": 1}
    assert report.skipped == {}


def test_a_five_metre_dem_is_notched_within_its_width() -> None:
    """A 5 m DEM, a 15 m embankment on three rows: the width law holds at pixel scale."""
    res, n5, axis5, road5 = 5.0, 61, 30, 30
    rows, cols = np.arange(n5)[:, None], np.arange(n5)[None, :]
    bed5 = 100.0 - 0.05 * rows + 0.0004 * rows**2
    dem = (bed5 + np.where(cols == axis5, 0.0, 1.0 + 0.2 * np.abs(cols - axis5))).astype("float32")
    dem[road5 - 1 : road5 + 2, :] += 2.0
    streams = np.zeros((n5, n5), bool)
    streams[:, axis5] = True
    d8 = np.full((n5, n5), SOUTH, dtype=int)
    d8[n5 - 1, :] = 0
    acc = np.ones((n5, n5))
    acc[:, axis5] = np.arange(1, n5 + 1)
    network = gpd.GeoDataFrame(
        geometry=[LineString([((axis5 + 0.5) * res, n5 * res - 1.0), ((axis5 + 0.5) * res, 1.0)])],
        crs=CRS,
    )
    road = LineString(
        [(0.0, n5 * res - (road5 + 0.5) * res), (n5 * res, n5 * res - (road5 + 0.5) * res)]
    )
    valley = Bench(dem, streams, d8, acc, network)
    options = Crossings(notch_width=10.0, bed_reach=50.0, max_depth=5.0, snap_radius=30.0)
    channel = Channel(streams, d8, acc, network, 0.0)
    report = NotchReport(parameters={})
    out, _ = notch_array(
        dem,
        -9999.0,
        from_origin(0.0, n5 * res, res, res),
        channel,
        structures(("road", road)),
        options,
        report,
    )

    moved = out != dem
    assert moved.any()
    for _, col in np.argwhere(moved):
        assert abs(col - axis5) * res <= 10.0 / 2.0 + 1e-9
    assert out[road5, axis5] < dem[road5, axis5]  # the channel pixel is dug
    assert (out <= dem).all()
    assert report.pixels_lowered == int(moved.sum())


# The public entry point on a raster, and the first-pass channel.


def test_notch_on_a_raster_gives_the_footprint_and_the_report() -> None:
    valley, crossings = one_road()
    dem = Raster(valley.dem.astype("float64"), tuple(TRANSFORM)[:6], CRS, -9999.0)
    channel = first_pass_channel(
        Raster(valley.streams.astype("int16"), dem.transform, CRS, None),
        Raster(valley.d8.astype("int16"), dem.transform, CRS, -32768),
        Raster(valley.acc.astype("float32"), dem.transform, CRS, None),
        valley.network,
        catchment_area_km2=1.5,
    )

    lowered, footprint, report = corrections.notch(
        dem, crossings, channel, Crossings(bed_reach=30.0)
    )

    assert channel.streams.dtype == bool and channel.pointer.dtype == int
    assert lowered.values[ROW, AXIS] == pytest.approx(bed(ROW))
    assert np.argwhere(footprint).tolist() == [[ROW, AXIS]]
    assert footprint.dtype == bool
    assert report.catchment_area_km2_before == 1.5
    assert close_notch(report, 1.4).catchment_area_km2_after == 1.4
    assert lowered.transform == dem.transform and lowered.crs == dem.crs


# The refusals of the options and of the layers: one row per refusal.


@pytest.mark.parametrize(
    ("frame", "reason"),
    [
        (lambda: structures(("route", road_along(ROW))), r"\['route'\] are not allowed"),
        (lambda: gpd.GeoDataFrame(geometry=[road_along(ROW)], crs=CRS), "no 'kind'"),
    ],
    ids=["unknown kind", "no kind column"],
)
def test_a_bad_crossings_layer_is_refused(frame, reason) -> None:
    with pytest.raises(DataError, match=reason) as raised:
        notch(build(embankment_rows=(ROW,), height=HEIGHT), frame())
    assert raised.value.code == "E201"


@pytest.mark.parametrize(
    "options",
    [{"kinds": []}, {"kinds": ["weir"]}, {"notch_width": 0}, {"bogus": 1}],
    ids=["no kind", "weir is not notched", "zero width", "unknown key"],
)
def test_bad_crossings_options_are_refused(options) -> None:
    with pytest.raises(ValidationError):
        Crossings(**options)


LAKE_MESSAGES = {
    "slope": "the lake ramp of the routing DEM is removed, D already crosses the lake",
    "buffer_m": "the lake ramp of the routing DEM is removed, D already crosses the lake",
    "capture_radius_m": "the stream capture is removed, D already crosses the lake",
    "capture_max_streams": "the stream capture is removed, D already crosses the lake",
    "capture_min_acc_fraction": "the stream capture is removed, D already crosses the lake",
}


@pytest.mark.parametrize(("key", "message"), LAKE_MESSAGES.items())
def test_removed_lake_keys_are_refused(key, message) -> None:
    with pytest.raises(ValidationError) as raised:
        EnforceLakes(**{"enabled": True, key: 1.0})
    assert f"'{key}' is not accepted any more: {message}" in str(raised.value)


def test_the_layers_are_refused(scratch) -> None:
    with pytest.raises(ConfigError, match="HMPY.E102: .*without a path"):
        read_crossings(None, None)
    with pytest.raises(NotFoundError, match="points to nothing") as missing:
        read_crossings(scratch / "none.gpkg", None)
    assert missing.value.code == "E211"
    with pytest.raises(ConfigError, match="HMPY.E102: .*lake_geometry_path"):
        read_lakes(None, None)
    with pytest.raises(NotFoundError, match="not found"):
        read_lakes(scratch / "none.gpkg", None)
    path = scratch / "nocrs.gpkg"
    gpd.GeoDataFrame(geometry=[road_along(ROW)]).to_file(path, driver="GPKG")
    with pytest.raises(DataError, match="carries no CRS") as no_crs:
        read_crossings(path, None)
    assert no_crs.value.code == "E201"


def test_the_layers_are_read_and_reprojected(scratch) -> None:
    path = scratch / "crossings.gpkg"
    structures(("road", road_along(ROW))).to_file(path, driver="GPKG")
    frame = read_crossings(path, "EPSG:4326")
    assert frame.crs.to_epsg() == 4326
    lakes = scratch / "lakes.gpkg"
    gpd.GeoDataFrame(geometry=[box(0, 0, 10, 10), None], crs=CRS).to_file(lakes, driver="GPKG")
    assert len(read_lakes(lakes, None)) == 1
