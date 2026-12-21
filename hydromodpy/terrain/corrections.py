"""Corrections of the ground before routing: notches at road and rail crossings.

The notch needs a channel to follow, so it runs after a first delineation. The pipeline
delineates on the raw DEM, calls `first_pass_channel` and `notch`, and delineates again
when `report.pixels_lowered > 0`. Then `close_notch` adds the catchment area of the second
delineation. The v2 chain is `catchment/algorithms/crossing_notch.py` and
`ground_corrections.py`, ported here on rasters in memory.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator

from hydromodpy.errors import ConfigError, DataError, NotFoundError
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.engine import D8_WBT
from hydromodpy.units import Length

if TYPE_CHECKING:
    import geopandas as gpd


class Crossings(BaseModel):
    """[geographic.crossings] notch the DEM where a road, a railway or a bridge crosses a stream."""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = Field(False, description="Notch the DEM at the crossings.")
    path: Path | None = Field(
        None, description="Crossings layer, filled by [[data.crossings.sources]] when unset."
    )
    kinds: list[Literal["road", "railway", "bridge"]] = Field(
        default_factory=lambda: ["road", "railway", "bridge"],
        min_length=1,
        description="Kinds of crossings notched.",
    )
    notch_width: Length = Field(10.0, gt=0, description="Width of a notch, in m.")
    bed_reach: Length = Field(
        50.0, gt=0, description="Reach of stream bed read around a notch, in m."
    )
    max_depth: Length = Field(3.0, gt=0, description="Deepest notch, in m.")
    snap_radius: Length = Field(
        30.0, gt=0, description="Search radius from a crossing to the stream, in m."
    )


_LAKE_RAMP = "the lake ramp of the routing DEM is removed, D already crosses the lake"
_LAKE_CAPTURE = "the stream capture is removed, D already crosses the lake"
REFUSED_LAKE_KEYS: Mapping[str, str] = {
    "slope": _LAKE_RAMP,
    "buffer_m": _LAKE_RAMP,
    "capture_radius_m": (
        f"{_LAKE_CAPTURE}; raise flow.sinks_sources.sfr.<id>.lake_feeder_snap to feed a lake "
        "from a dead-end reach"
    ),
    "capture_max_streams": _LAKE_CAPTURE,
    "capture_min_acc_fraction": _LAKE_CAPTURE,
}
"""Keys of the v2 that no step read any more, with the v2 advice."""


class EnforceLakes(BaseModel):
    """[geographic.enforce_lakes] lake polygons read by the notch and the bed fit."""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = Field(False, description="Read the lake polygons.")
    lake_geometry_path: Path | None = Field(None, description="Lake polygons layer.")

    @model_validator(mode="before")
    @classmethod
    def _refuse_removed_keys(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            for key, advice in REFUSED_LAKE_KEYS.items():
                if key in data:
                    raise ValueError(f"{key!r} is not accepted any more: {advice}")
        return data


FILE_KINDS = ("road", "railway", "bridge", "weir", "dam", "other")
"""Values of the `kind` column of a crossings layer."""

_BARRIER_KINDS = ("dam", "weir")
_LOWERING_TOLERANCE_M = 1e-4

_REASONS = {
    "off_channel": "point farther than snap_radius from the channel tree",
    "no_channel_pixel": "no channel pixel within snap_radius",
    "no_upstream_reach": "the channel starts at the crossing",
    "no_downstream_reach": "the channel ends at the crossing",
    "nodata": "a bed level is nodata",
    "nothing_to_lower": "the ground is already at or below the bed line",
    "unsupported_geometry": "a polygon structure has no line to cross",
    "dam_or_weir": "a declared dam, weir or lake lies at the crossing",
    "no_bed_end": "a bed end could not be read beyond the neighbouring structures",
}


@dataclass(frozen=True)
class Channel:
    """What the first delineation says about the channel, read by the notch.

    `streams` is the channel mask, `pointer` the D8 pointer (Whitebox codes, 0 where there
    is none) and `accumulation` the accumulation (any monotone scale), all on the grid of the
    DEM. `network` is the channel vector, `None` when none was drawn.
    """

    streams: np.ndarray
    pointer: np.ndarray
    accumulation: np.ndarray
    network: gpd.GeoDataFrame | None
    catchment_area_km2: float


def first_pass_channel(
    streams: Raster,
    pointer: Raster,
    accumulation: Raster,
    network: gpd.GeoDataFrame | None = None,
    catchment_area_km2: float = 0.0,
) -> Channel:
    """Gather what the notch reads from the first delineation (v2 `_notched`, `_read_int`)."""
    return Channel(
        streams=_as_int(streams.values) > 0,
        pointer=_as_int(pointer.values),
        accumulation=np.nan_to_num(accumulation.values, nan=0.0),
        network=network,
        catchment_area_km2=float(catchment_area_km2),
    )


def _as_int(values: np.ndarray) -> np.ndarray:
    return np.nan_to_num(values, nan=0.0).astype(int)


@dataclass(frozen=True)
class _Point:
    kind: str
    name: str
    x: float
    y: float
    feature: int


@dataclass
class NotchReport:
    """What the notch found and did. `report_document` gives its JSON form."""

    parameters: dict[str, Any]
    features: dict[str, int] = field(default_factory=dict)
    crossing_points: dict[str, int] = field(default_factory=dict)
    notched: dict[str, int] = field(default_factory=dict)
    skipped: dict[str, int] = field(default_factory=dict)
    skipped_detail: list[dict[str, Any]] = field(default_factory=list)
    pixels_lowered: int = 0
    max_lowering_m: float = 0.0
    median_lowering_m: float = 0.0
    capped_pixels: int = 0
    catchment_area_km2_before: float | None = None
    catchment_area_km2_after: float | None = None


def _skip(report: NotchReport, point: _Point, reason: str) -> None:
    report.skipped[reason] = report.skipped.get(reason, 0) + 1
    report.skipped_detail.append(
        {
            "kind": point.kind,
            "name": point.name,
            "x": point.x,
            "y": point.y,
            "reason": reason,
            "meaning": _REASONS[reason],
        }
    )


def report_document(report: NotchReport) -> dict[str, Any]:
    """The JSON form of a report, the keys of the v2 `dem_ground_crossings.json`."""
    return {
        "parameters": report.parameters,
        "features": report.features,
        "crossing_points": report.crossing_points,
        "notched": report.notched,
        "skipped": report.skipped,
        "skipped_detail": report.skipped_detail,
        "pixels_lowered": report.pixels_lowered,
        "max_lowering_m": report.max_lowering_m,
        "median_lowering_m": report.median_lowering_m,
        "capped_pixels": report.capped_pixels,
        "catchment_area_km2_before": report.catchment_area_km2_before,
        "catchment_area_km2_after": report.catchment_area_km2_after,
    }


def close_notch(report: NotchReport, catchment_area_km2_after: float) -> NotchReport:
    """The report with the catchment area of the delineation on the notched ground."""
    return replace(report, catchment_area_km2_after=float(catchment_area_km2_after))


def read_crossings(path: Path | None, crs: str | None) -> gpd.GeoDataFrame:
    """Read a crossings layer, in `crs` when given (v2 `_read_crossings`)."""
    import geopandas as gpd

    if path is None:
        raise ConfigError(
            "HMPY.E102: geographic.crossings is enabled without a path: set "
            "geographic.crossings.path or declare a [[data.crossings.sources]]",
            code="E102",
        )
    if not Path(path).exists():
        raise NotFoundError(
            f"geographic.crossings.path points to nothing: {path}, give an existing file",
            code="E211",
        )
    frame = gpd.read_file(path)
    if frame.crs is None:
        raise DataError(
            f"geographic.crossings.path {path} carries no CRS, save it with a CRS", code="E201"
        )
    return frame if crs is None else frame.to_crs(crs)


def read_lakes(path: Path | None, crs: str | None) -> list:
    """The lake polygons of a layer, in `crs` when given (v2 `lakes_from_config`)."""
    import geopandas as gpd

    if path is None:
        raise ConfigError(
            "HMPY.E102: geographic.enforce_lakes is enabled without lake_geometry_path: "
            "set geographic.enforce_lakes.lake_geometry_path",
            code="E102",
        )
    if not Path(path).exists():
        raise NotFoundError(
            f"geographic.enforce_lakes.lake_geometry_path not found: {path}, give an existing file",
            code="E211",
        )
    frame = gpd.read_file(path)
    if crs is not None:
        frame = frame.to_crs(crs)
    return [g for g in frame.geometry if g is not None and not g.is_empty]


def notch(
    dem: Raster,
    crossings: gpd.GeoDataFrame,
    channel: Channel,
    options: Crossings,
    lakes: Sequence = (),
    max_passes: int = 5,
) -> tuple[Raster, np.ndarray, NotchReport]:
    """The DEM lowered along the channel at each crossing, the footprint and the report.

    `crossings` is in the CRS of the DEM. The footprint is the boolean mask of the pixels
    the notch lowered, which the bed fit reads as gaps.
    """
    from rasterio.transform import Affine

    report = NotchReport(
        parameters={
            "kinds": list(options.kinds),
            "notch_width_m": float(options.notch_width),
            "bed_reach_m": float(options.bed_reach),
            "max_depth_m": float(options.max_depth),
            "snap_radius_m": float(options.snap_radius),
            "path": None if options.path is None else str(options.path),
        },
        catchment_area_km2_before=channel.catchment_area_km2,
    )
    values, footprint = notch_array(
        dem.values,
        dem.nodata,
        Affine(*dem.transform),
        channel,
        crossings,
        options,
        report,
        lakes,
        max_passes,
    )
    return replace(dem, values=values), footprint, report


def notch_array(
    values: np.ndarray,
    nodata: float | None,
    transform: Any,
    channel: Channel,
    crossings: gpd.GeoDataFrame,
    options: Crossings,
    report: NotchReport,
    lakes: Sequence = (),
    max_passes: int = 5,
) -> tuple[np.ndarray, np.ndarray]:
    """The raster half of `notch` (v2 `notch_dem`). `transform` is an affine object.

    A crossing is left alone when a dam or a weir of `crossings` or a polygon of `lakes` lies
    at it. Only the embankment span, the run of channel pixels around the crossing that stand
    above the bed line, is lowered. The report is filled.
    """
    out = values.astype("float64").copy()
    original = out.copy()
    valid = np.isfinite(out)
    if nodata is not None:
        valid &= out != nodata

    crossings = _normalised_kinds(crossings)
    points = _crossing_points(
        crossings,
        channel.network,
        kinds=list(options.kinds),
        snap_radius_m=options.snap_radius,
        report=report,
    )
    res_x, res_y = abs(float(transform.a)), abs(float(transform.e))
    sites = _sites(points, channel.streams, transform, options.snap_radius, res_x, res_y, report)
    guard = _guard_of(crossings, lakes)
    plans = _plan_all(
        sites,
        guard=guard,
        original=original,
        valid=valid,
        channel=channel,
        transform=transform,
        bed_reach_m=options.bed_reach,
        snap_radius_m=options.snap_radius,
        res_x=res_x,
        res_y=res_y,
        report=report,
        max_passes=max_passes,
    )
    capped = _lower_along_plans(
        out,
        plans,
        original=original,
        valid=valid,
        notch_width_m=options.notch_width,
        max_depth_m=options.max_depth,
        res_x=res_x,
        res_y=res_y,
        report=report,
    )
    lowering = original - out
    moved = valid & (lowering > _LOWERING_TOLERANCE_M)
    report.pixels_lowered = int(moved.sum())
    if report.pixels_lowered:
        report.max_lowering_m = float(lowering[moved].max())
        report.median_lowering_m = float(np.median(lowering[moved]))
    report.capped_pixels = len(capped)
    return out, moved


@dataclass(frozen=True)
class _Guard:
    """The search trees of the declared dams, weirs and lakes a crossing must not cut."""

    barriers: Any
    lakes: Any


def _guard_of(crossings: gpd.GeoDataFrame, lakes: Sequence) -> _Guard:
    from shapely.strtree import STRtree

    barriers = [
        geometry
        for kind, geometry in zip(crossings["kind"], crossings.geometry, strict=True)
        if kind in _BARRIER_KINDS and geometry is not None and not geometry.is_empty
    ]
    return _Guard(STRtree(barriers) if barriers else None, STRtree(list(lakes)) if lakes else None)


def _barrier_near(guard: _Guard, point: _Point, radius_m: float) -> bool:
    from shapely.geometry import Point

    if guard.barriers is None:
        return False
    hits = guard.barriers.query(Point(point.x, point.y), predicate="dwithin", distance=radius_m)
    return len(hits) > 0


def _lake_touches(guard: _Guard, line: Any) -> bool:
    return guard.lakes is not None and len(guard.lakes.query(line, predicate="intersects")) > 0


@dataclass(frozen=True)
class _Site:
    """One crossing: where it meets the channel, as the nearest channel pixel."""

    point: _Point
    pixel: tuple[int, int]


@dataclass(frozen=True)
class _Plan:
    """The chain around a crossing, its bed line and the embankment span on it."""

    chain: list[tuple[int, int, float]]
    levels: list[float]
    span: frozenset[int]

    @property
    def pixels(self) -> frozenset[tuple[int, int]]:
        return frozenset((self.chain[i][0], self.chain[i][1]) for i in self.span)


def _normalised_kinds(crossings: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """The frame with `kind` stripped and lower case, refusing a kind that is not one of ours."""
    if "kind" not in crossings.columns:
        raise DataError(
            f"geographic.crossings.path holds no 'kind' column: give one of {list(FILE_KINDS)} "
            "to each feature",
            code="E201",
        )
    kind = crossings["kind"].astype(str).str.strip().str.lower()
    unknown = sorted(set(kind) - set(FILE_KINDS))
    if unknown:
        raise DataError(
            f"geographic.crossings.path: 'kind' value(s) {unknown} are not allowed, "
            f"use {list(FILE_KINDS)}",
            code="E201",
        )
    crossings = crossings.copy()
    crossings["kind"] = kind.to_numpy()
    return crossings


def _sites(
    points: list[_Point],
    streams: np.ndarray,
    transform: Any,
    snap_radius_m: float,
    res_x: float,
    res_y: float,
    report: NotchReport,
) -> list[_Site]:
    """One site per channel pixel, whatever feature or source the point comes from.

    The channel vector is cut at its junctions, a line through a cut meets both pieces, and a
    bridge of one source and a road of another describe one structure: one pixel, one crossing.
    """
    from rasterio.transform import rowcol

    sites: list[_Site] = []
    seen: set[tuple[int, int]] = set()
    for point in points:
        pixel = _channel_pixel(streams, transform, point, snap_radius_m, res_x, res_y)
        key = pixel if pixel is not None else tuple(rowcol(transform, point.x, point.y))
        if key in seen:
            continue
        seen.add(key)
        report.crossing_points[point.kind] = report.crossing_points.get(point.kind, 0) + 1
        if pixel is None:
            _skip(report, point, "no_channel_pixel")
            continue
        sites.append(_Site(point, pixel))
    return sites


def _plan_all(
    sites: list[_Site],
    *,
    guard: _Guard,
    original: np.ndarray,
    valid: np.ndarray,
    channel: Channel,
    transform: Any,
    bed_reach_m: float,
    snap_radius_m: float,
    res_x: float,
    res_y: float,
    report: NotchReport,
    max_passes: int,
) -> list[tuple[_Site, _Plan]]:
    """Plan every crossing, moving each bed end past the embankments of its neighbours.

    A first pass reads the ends at `bed_reach_m`. A second reads them again past the spans the
    first found on the other crossings, which moves the spans, and so on until they hold still.
    A crossing whose span does not settle, or whose ends cannot get out of its neighbours, is
    skipped: it would be cut against a wall taken for the bed.
    """
    open_sites: list[_Site] = []
    for site in sites:
        if _barrier_near(guard, site.point, snap_radius_m):
            _skip(report, site.point, "dam_or_weir")
        else:
            open_sites.append(site)

    spans: dict[tuple[int, int], frozenset[tuple[int, int]]] = {}
    previous = spans
    outcomes: dict[tuple[int, int], _Plan | str] = {}
    settled = False
    for _ in range(max_passes):
        outcomes = {}
        for site in open_sites:
            blocked = {
                pixel for other, span in spans.items() if other != site.pixel for pixel in span
            }
            outcomes[site.pixel] = _plan(
                site,
                blocked=blocked,
                guard=guard,
                original=original,
                valid=valid,
                channel=channel,
                bed_reach_m=bed_reach_m,
                res_x=res_x,
                res_y=res_y,
                transform=transform,
            )
        found = {
            pixel: outcome.pixels
            for pixel, outcome in outcomes.items()
            if not isinstance(outcome, str)
        }
        previous, spans = spans, found
        if found == previous:
            settled = True
            break

    plans: list[tuple[_Site, _Plan]] = []
    for site in open_sites:
        outcome = outcomes[site.pixel]
        if isinstance(outcome, str):
            _skip(report, site.point, outcome)
        elif not settled and outcome.pixels != previous.get(site.pixel):
            _skip(report, site.point, "no_bed_end")
        else:
            plans.append((site, outcome))
    return plans


def _plan(
    site: _Site,
    *,
    blocked: set[tuple[int, int]],
    guard: _Guard,
    original: np.ndarray,
    valid: np.ndarray,
    channel: Channel,
    bed_reach_m: float,
    res_x: float,
    res_y: float,
    transform: Any,
) -> _Plan | str:
    """The plan of one crossing, or the reason it is left alone."""
    from rasterio.transform import xy
    from shapely.geometry import LineString

    shape = original.shape
    up = _walk_up(channel, site.pixel, bed_reach_m, res_x, res_y, blocked)
    down = _walk_down(channel.pointer, site.pixel, bed_reach_m, res_x, res_y, shape, blocked)
    if not up:
        return "no_upstream_reach"
    if not down:
        return "no_downstream_reach"
    chain = [*reversed([(r, c, -s) for r, c, s in up]), (*site.pixel, 0.0), *down]
    (r_up, c_up, s_up), (r_down, c_down, s_down) = chain[0], chain[-1]
    if (r_up, c_up) in blocked or (r_down, c_down) in blocked:
        return "no_bed_end"
    if not (valid[r_up, c_up] and valid[r_down, c_down]):
        return "nodata"
    centres = [xy(transform, r, c) for r, c, _ in chain]
    if _lake_touches(guard, LineString(centres)):
        return "dam_or_weir"
    z_up, z_down = float(original[r_up, c_up]), float(original[r_down, c_down])
    span_m = s_down - s_up
    levels = [z_up + (z_down - z_up) * (s - s_up) / span_m for _, _, s in chain]
    here = len(up)
    span: set[int] = set()
    for direction in (-1, 1):
        index = here
        while 0 < index < len(chain) - 1:
            row, col, _ = chain[index]
            if not valid[row, col] or original[row, col] - levels[index] <= _LOWERING_TOLERANCE_M:
                break
            span.add(index)
            index += direction
    if not span:
        return "nothing_to_lower"
    return _Plan(chain, levels, frozenset(span))


def _line_parts(geometry: Any) -> list:
    """The points of an intersection, a collinear overlap giving its midpoint."""
    from shapely.geometry import LineString, Point

    if geometry.is_empty:
        return []
    if isinstance(geometry, Point):
        return [geometry]
    if isinstance(geometry, LineString):
        return [geometry.interpolate(0.5, normalized=True)]
    return [part for child in getattr(geometry, "geoms", ()) for part in _line_parts(child)]


def _crossing_points(
    crossings: gpd.GeoDataFrame,
    network: gpd.GeoDataFrame | None,
    *,
    kinds: list[str],
    snap_radius_m: float,
    report: NotchReport,
) -> list[_Point]:
    """Where the structures of `kinds` meet the channel tree.

    A line structure gives the points where it crosses a channel line (the caller merges those
    that fall in one pixel). A point structure snaps to the nearest channel line within
    `snap_radius_m`. A structure that meets no channel is not a crossing and is not reported.
    """
    from shapely.geometry import LineString, MultiLineString, Point

    points: list[_Point] = []
    names = crossings["name"] if "name" in crossings.columns else None
    for position, (kind, geometry) in enumerate(
        zip(crossings["kind"], crossings.geometry, strict=True)
    ):
        if kind not in kinds or geometry is None or geometry.is_empty:
            continue
        report.features[kind] = report.features.get(kind, 0) + 1
        name = "" if names is None else str(names.iloc[position])
        if network is None or network.empty:
            continue
        if isinstance(geometry, Point):
            found = _snap_to_network(geometry, network, snap_radius_m)
            if found is None:
                _skip(report, _Point(kind, name, geometry.x, geometry.y, position), "off_channel")
                continue
            points.append(_Point(kind, name, found.x, found.y, position))
        elif isinstance(geometry, LineString | MultiLineString):
            for index in network.sindex.query(geometry, predicate="intersects"):
                for part in _line_parts(geometry.intersection(network.geometry.iloc[index])):
                    points.append(_Point(kind, name, part.x, part.y, position))
        else:
            centre = geometry.representative_point()
            _skip(report, _Point(kind, name, centre.x, centre.y, position), "unsupported_geometry")
    return points


def _snap_to_network(geometry: Any, network: gpd.GeoDataFrame, snap_radius_m: float) -> Any:
    from shapely.ops import nearest_points

    candidates = network.sindex.query(geometry.buffer(snap_radius_m), predicate="intersects")
    best = None
    for index in candidates:
        line = network.geometry.iloc[index]
        distance = line.distance(geometry)
        if distance <= snap_radius_m and (best is None or distance < best[0]):
            best = (distance, nearest_points(line, geometry)[0])
    return None if best is None else best[1]


def _channel_pixel(
    streams: np.ndarray,
    transform: Any,
    point: _Point,
    snap_radius_m: float,
    res_x: float,
    res_y: float,
) -> tuple[int, int] | None:
    """The channel pixel nearest to `point` within the snap radius, else None."""
    from rasterio.transform import rowcol, xy

    row, col = rowcol(transform, point.x, point.y)
    reach_r = int(math.ceil(snap_radius_m / res_y)) + 1
    reach_c = int(math.ceil(snap_radius_m / res_x)) + 1
    r0, r1 = max(row - reach_r, 0), min(row + reach_r + 1, streams.shape[0])
    c0, c1 = max(col - reach_c, 0), min(col + reach_c + 1, streams.shape[1])
    if r0 >= r1 or c0 >= c1:
        return None
    rows, cols = np.nonzero(streams[r0:r1, c0:c1])
    if rows.size == 0:
        return None
    rows, cols = rows + r0, cols + c0
    xs, ys = xy(transform, rows, cols)
    distance = np.hypot(np.asarray(xs) - point.x, np.asarray(ys) - point.y)
    best = int(np.argmin(distance))
    if float(distance[best]) > snap_radius_m:
        return None
    return int(rows[best]), int(cols[best])


def _step_m(d_row: int, d_col: int, res_x: float, res_y: float) -> float:
    return math.hypot(d_row * res_y, d_col * res_x)


def _walk_down(
    pointer: np.ndarray,
    start: tuple[int, int],
    reach_m: float,
    res_x: float,
    res_y: float,
    shape: tuple[int, ...],
    blocked: set[tuple[int, int]],
) -> list[tuple[int, int, float]]:
    """Follow the D8 pointer from `start` until `reach_m` is covered or the pointer ends.

    The walk goes on while it stands on a pixel of `blocked`: the end of the chain is read
    beyond the embankments of the neighbouring crossings.
    """
    row, col = start
    walked = 0.0
    seen = {start}
    chain: list[tuple[int, int, float]] = []
    while walked < reach_m or (row, col) in blocked:
        step = D8_WBT.get(int(pointer[row, col]))
        if step is None:
            break
        row, col = row + step[0], col + step[1]
        if not (0 <= row < shape[0] and 0 <= col < shape[1]) or (row, col) in seen:
            break
        seen.add((row, col))
        walked += _step_m(step[0], step[1], res_x, res_y)
        chain.append((row, col, walked))
    return chain


def _walk_up(
    channel: Channel,
    start: tuple[int, int],
    reach_m: float,
    res_x: float,
    res_y: float,
    blocked: set[tuple[int, int]],
) -> list[tuple[int, int, float]]:
    """Climb the channel from `start`, taking the largest accumulation at each fork."""
    pointer, streams, acc = channel.pointer, channel.streams, channel.accumulation
    row, col = start
    walked = 0.0
    seen = {start}
    chain: list[tuple[int, int, float]] = []
    while walked < reach_m or (row, col) in blocked:
        best: tuple[float, int, int, tuple[int, int]] | None = None
        for code, (d_row, d_col) in D8_WBT.items():
            up_row, up_col = row - d_row, col - d_col
            if not (0 <= up_row < pointer.shape[0] and 0 <= up_col < pointer.shape[1]):
                continue
            if (up_row, up_col) in seen or not streams[up_row, up_col]:
                continue
            if int(pointer[up_row, up_col]) != code:
                continue
            if best is None or acc[up_row, up_col] > best[0]:
                best = (float(acc[up_row, up_col]), up_row, up_col, (d_row, d_col))
        if best is None:
            break
        _, row, col, step = best
        seen.add((row, col))
        walked += _step_m(step[0], step[1], res_x, res_y)
        chain.append((row, col, walked))
    return chain


def _notch_targets(
    plan: _Plan, *, half_width_m: float, res_x: float, res_y: float, shape: tuple[int, ...]
) -> dict[tuple[int, int], float]:
    """The bed line over the embankment span and the pixels beside it.

    A pixel within `half_width_m` of the span takes the level of the chain pixel nearest to it,
    and only when that pixel is on the span: the width is applied across the embankment, never
    along the channel past it. The two end pixels are the bed and are never touched.
    """
    chain, levels, span = plan.chain, plan.levels, plan.span
    rows = np.array([row for row, _, _ in chain])
    cols = np.array([col for _, col, _ in chain])
    off_span = np.array([index not in span for index in range(len(chain))])
    ends = {(chain[0][0], chain[0][1]), (chain[-1][0], chain[-1][1])}
    reach_r = int(math.floor(half_width_m / res_y))
    reach_c = int(math.floor(half_width_m / res_x))
    targets: dict[tuple[int, int], float] = {}
    for index in span:
        row, col, _ = chain[index]
        for d_row in range(-reach_r, reach_r + 1):
            for d_col in range(-reach_c, reach_c + 1):
                if _step_m(d_row, d_col, res_x, res_y) > half_width_m + 1e-9:
                    continue
                r, c = row + d_row, col + d_col
                if not (0 <= r < shape[0] and 0 <= c < shape[1]) or (r, c) in targets:
                    continue
                if (r, c) in ends:
                    continue
                distance = np.round(np.hypot((rows - r) * res_y, (cols - c) * res_x), 6)
                nearest = int(np.lexsort((off_span, distance))[0])
                if nearest in span:
                    targets[(r, c)] = levels[nearest]
    return targets


def _lower_along_plans(
    out: np.ndarray,
    plans: list[tuple[_Site, _Plan]],
    *,
    original: np.ndarray,
    valid: np.ndarray,
    notch_width_m: float,
    max_depth_m: float,
    res_x: float,
    res_y: float,
    report: NotchReport,
) -> set[tuple[int, int]]:
    """Lower `out` in place to the bed line of each plan, never deeper than `max_depth_m`.

    Counts each crossing notched or left with nothing to lower, and returns the pixels the depth
    cap held up.
    """
    capped: set[tuple[int, int]] = set()
    for site, plan in plans:
        targets = _notch_targets(
            plan,
            half_width_m=notch_width_m / 2.0,
            res_x=res_x,
            res_y=res_y,
            shape=out.shape,
        )
        changed = False
        for (row, col), target in targets.items():
            if not valid[row, col]:
                continue
            floor = original[row, col] - max_depth_m
            if target < floor - _LOWERING_TOLERANCE_M and out[row, col] > floor:
                capped.add((row, col))
            new = max(min(out[row, col], target), floor)
            changed |= out[row, col] - new > _LOWERING_TOLERANCE_M
            out[row, col] = new
        if changed:
            report.notched[site.point.kind] = report.notched.get(site.point.kind, 0) + 1
        else:
            _skip(report, site.point, "nothing_to_lower")
    return capped
