"""Corrections of the ground before routing: notches at road and rail crossings.

A road or railway embankment laid across a channel hides the culvert under it: the DEM shows
a dam on the stream. The notch is the rule of this project against it: along the embankment
span, over `notch_width` across the channel, the ground is lowered to the straight bed line
joining the channel pixels read up- and downstream of the crossing, never deeper than
`max_depth`. This restores the bed between these two ends. The channel is the D8 stream raster of a first delineation, whose receivers
follow the steepest descent (O'Callaghan and Mark 1984). The notch needs that channel, so
it runs after a first delineation: delineate on the raw DEM, call `first_pass_channel` and
`notch`, and delineate again when `report.pixels_lowered > 0`; `close_notch` then adds the
catchment area of the second delineation.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import numpy as np

from hydromodpy.errors import ConfigError, DataError, NotFoundError
from hydromodpy.options import Options, dev, expert, user
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.engine import D8_WBT
from hydromodpy.units import Length

if TYPE_CHECKING:
    import geopandas as gpd


# %% options
class Crossings(Options):
    """[site.crossings] notch the DEM where a road, a railway or a bridge crosses a stream."""

    path: Path | None = user(
        None,
        unset="from [data.crossings]",
        description="File of the road, railway, bridge, weir and dam crossings.",
        examples=["data/crossings.gpkg"],
    )
    kinds: list[Literal["road", "railway", "bridge"]] = expert(
        default_factory=lambda: ["road", "railway", "bridge"],
        min_length=1,
        description="Kinds of crossings where the ground is notched.",
    )
    notch_width: Length = expert(10.0, gt=0, description="Width of a notch across the channel.")
    bed_reach: Length = expert(
        50.0,
        gt=0,
        description="Length of channel read up- and downstream of a notch to find the two bed "
        "levels it joins.",
    )
    max_depth: Length = expert(
        3.0, gt=0, description="Deepest notch. A crossing that needs more is cut to this depth."
    )
    snap_radius: Length = expert(
        30.0,
        gt=0,
        description="Search radius from a crossing to the stream. A crossing farther away is "
        "left alone.",
    )
    lowering_tolerance: Length = dev(
        1.0e-4,
        ge=0,
        description="A lowering under this leaves the pixel unmoved. The stored DEM keeps about "
        "0.1 mm at 1 to 2 km of elevation.",
    )
    distance_tie: Length = dev(
        1.0e-6,
        gt=0,
        description="Pixel distances closer than this count as equal, so the nearest channel "
        "pixel does not change from one machine to another.",
    )
    plan_passes: int = dev(
        5,
        ge=1,
        unit="passes",
        description="Times the bed ends are read again past the neighbouring crossings. A "
        "crossing whose span still moves after them is left alone.",
    )


FILE_KINDS = ("road", "railway", "bridge", "weir", "dam", "other")
"""Values of the `kind` column of a crossings layer."""

_BARRIER_KINDS = ("dam", "weir")

SKIP_REASONS: Mapping[str, str] = {
    "off_channel": "the point is farther than snap_radius from the channel tree",
    "no_channel_pixel": "no channel pixel within snap_radius",
    "no_upstream_reach": "the channel starts at the crossing",
    "no_downstream_reach": "the channel ends at the crossing",
    "nodata": "a bed level is nodata",
    "nothing_to_lower": "the ground is already at or below the bed line",
    "unsupported_geometry": "a polygon structure has no line to cross",
    "dam_or_weir": "a declared dam, weir or lake lies at the crossing",
    "no_bed_end": "a bed end could not be read beyond the neighbouring structures",
}
"""What each skip reason means, in one line, for the report."""


# %% what a notch reads and leaves
@dataclass(frozen=True)
class Channel:
    """What the first delineation says about the channel.

    The channel mask, the D8 pointer (Whitebox codes, 0 where none), the accumulation (any monotone
    scale), all on the DEM grid, and the channel vector `network` (`None` when none was drawn).

    Parameters
    ----------
    streams : np.ndarray
        Boolean mask of the channel pixels, (rows, columns).
    pointer : np.ndarray
        D8 pointer as integer Whitebox codes, 0 where none.
    accumulation : np.ndarray
        Flow accumulation on any monotone scale, 0 where unknown.
    network : gpd.GeoDataFrame | None
        Lines of the channel network, None when none was drawn.
    catchment_area_km2 : float
        Area of the catchment of the first delineation, in km2.
    """

    streams: np.ndarray
    pointer: np.ndarray
    accumulation: np.ndarray
    network: gpd.GeoDataFrame | None
    catchment_area_km2: float


def _as_int(values: np.ndarray) -> np.ndarray:
    """Convert raster values to integers, NaN to 0.

    Parameters
    ----------
    values : np.ndarray
        Pixels of a raster. From `Raster.values`.

    Returns
    -------
    np.ndarray
        Integer array of the same shape.
    """
    return np.nan_to_num(values, nan=0.0).astype(int)


def first_pass_channel(
    streams: Raster,
    pointer: Raster,
    accumulation: Raster,
    network: gpd.GeoDataFrame | None = None,
    catchment_area_km2: float = 0.0,
) -> Channel:
    """Gather what the notch reads from the first delineation.

    Parameters
    ----------
    streams : Raster
        Stream raster of the first delineation, channel where positive, from
        `terrain.streams.active_channel`.
    pointer : Raster
        D8 pointer of the first delineation, from `Site.pointer`.
    accumulation : Raster
        Flow accumulation of the first delineation, from `Site.rasters`.
    network : gpd.GeoDataFrame | None, optional
        Stream lines of the first delineation, from `Site.network`.
    catchment_area_km2 : float, optional
        Area of the catchment in km2, from `Site.metadata`.

    Returns
    -------
    Channel
        Channel read by the notch.
    """
    return Channel(
        streams=_as_int(streams.values) > 0,
        pointer=_as_int(pointer.values),
        accumulation=np.nan_to_num(accumulation.values, nan=0.0),
        network=network,
        catchment_area_km2=float(catchment_area_km2),
    )


@dataclass(frozen=True)
class SkippedCrossing:
    """One crossing left alone, with where it stands and why it was not notched.

    `x_m`, `y_m` are in the CRS of the DEM. `reason` comes with its `meaning`.

    Parameters
    ----------
    kind : str
        Kind of the structure.
    name : str
        Name of the structure, empty when the layer has none.
    x_m : float
        x of the crossing, in m.
    y_m : float
        y of the crossing, in m.
    reason : str
        Key of `SKIP_REASONS`.
    meaning : str
        One-line meaning of the reason.
    """

    kind: str
    name: str
    x_m: float
    y_m: float
    reason: str
    meaning: str


@dataclass
class NotchReport:
    """What the notch found and did.

    The counts are per crossing kind, the areas in km2, the lowerings in m. `skipped_detail` holds
    one `SkippedCrossing` per crossing left alone, so a user reads which crossing was skipped, where
    and why.

    Parameters
    ----------
    parameters : dict[str, Any]
        Settings of the notch that the run records.
    features : dict[str, int], optional
        Number of structures of the layer, per kind.
    crossing_points : dict[str, int], optional
        Number of distinct crossings with the channel, per kind.
    notched : dict[str, int], optional
        Number of crossings notched, per kind.
    skipped : dict[str, int], optional
        Number of crossings left alone, per reason.
    skipped_detail : list[SkippedCrossing], optional
        One entry per crossing left alone.
    pixels_lowered : int, optional
        Number of pixels lowered.
    max_lowering_m : float, optional
        Largest lowering, in m.
    median_lowering_m : float, optional
        Median lowering of the lowered pixels, in m.
    capped_pixels : int, optional
        Number of pixels the depth cap held up.
    catchment_area_km2_before : float | None, optional
        Catchment area before the notch, in km2.
    catchment_area_km2_after : float | None, optional
        Catchment area on the notched ground, in km2, None before the second delineation.
    """

    parameters: dict[str, Any]
    features: dict[str, int] = field(default_factory=dict)
    crossing_points: dict[str, int] = field(default_factory=dict)
    notched: dict[str, int] = field(default_factory=dict)
    skipped: dict[str, int] = field(default_factory=dict)
    skipped_detail: list[SkippedCrossing] = field(default_factory=list)
    pixels_lowered: int = 0
    max_lowering_m: float = 0.0
    median_lowering_m: float = 0.0
    capped_pixels: int = 0
    catchment_area_km2_before: float | None = None
    catchment_area_km2_after: float | None = None


def report_document(report: NotchReport) -> dict[str, Any]:
    """The JSON document a run writes for the notch: the report as plain data.

    Parameters
    ----------
    report : NotchReport
        Report of the notch, from `terrain.corrections.notch`.

    Returns
    -------
    dict[str, Any]
        Dictionary of plain values.
    """
    return {
        "parameters": report.parameters,
        "features": report.features,
        "crossing_points": report.crossing_points,
        "notched": report.notched,
        "skipped": report.skipped,
        "skipped_detail": [asdict(skip) for skip in report.skipped_detail],
        "pixels_lowered": report.pixels_lowered,
        "max_lowering_m": report.max_lowering_m,
        "median_lowering_m": report.median_lowering_m,
        "capped_pixels": report.capped_pixels,
        "catchment_area_km2_before": report.catchment_area_km2_before,
        "catchment_area_km2_after": report.catchment_area_km2_after,
    }


def close_notch(report: NotchReport, catchment_area_km2_after: float) -> NotchReport:
    """The report with the catchment area of the delineation on the notched ground.

    Parameters
    ----------
    report : NotchReport
        Report of the notch, from `terrain.corrections.notch`.
    catchment_area_km2_after : float
        Area of the delineation on the notched ground, in km2, from `Site.metadata`.

    Returns
    -------
    NotchReport
        Copy of the report with this area.
    """
    return replace(report, catchment_area_km2_after=float(catchment_area_km2_after))


# %% reading crossings and lakes
def read_crossings(path: Path | None, crs: str | None) -> gpd.GeoDataFrame:
    """Read a crossings layer, in `crs` when given.

    Parameters
    ----------
    path : Path | None
        File of the crossings, from `[site.crossings]`.
    crs : str | None
        CRS to reproject to, from `Site.crs`, None to keep the CRS of the file.

    Returns
    -------
    gpd.GeoDataFrame
        Crossings layer.

    Raises
    ------
    ConfigError
        When no path is given.
    DataError
        When the file carries no CRS.
    NotFoundError
        When the path does not exist.
    """
    import geopandas as gpd

    if path is None:
        raise ConfigError(
            "site.crossings has no path: set site.crossings.path or declare a [data.crossings]",
            code="E102",
        )
    if not Path(path).exists():
        raise NotFoundError(
            f"site.crossings.path points to nothing: {path}, give an existing file",
            code="E211",
        )
    frame = gpd.read_file(path)
    if frame.crs is None:
        raise DataError(
            f"site.crossings.path {path} carries no CRS, save it with a CRS", code="E201"
        )
    return frame if crs is None else frame.to_crs(crs)


def read_lake_file(path: Path, crs: str | None) -> gpd.GeoDataFrame:
    """Read a lake polygons layer, in `crs` when given.

    Parameters
    ----------
    path : Path
        File of the lake polygons, from `[site.lakes]`.
    crs : str | None
        CRS to reproject to, from `Site.crs`, None to keep the CRS of the file.

    Returns
    -------
    gpd.GeoDataFrame
        Lake polygons layer.

    Raises
    ------
    DataError
        When the file carries no CRS.
    NotFoundError
        When the path does not exist.
    """
    import geopandas as gpd

    if not Path(path).exists():
        raise NotFoundError(
            f"site.lakes.path points to nothing: {path}, give an existing file",
            code="E211",
        )
    frame = gpd.read_file(path)
    if frame.crs is None:
        raise DataError(f"site.lakes.path {path} carries no CRS, save it with a CRS", code="E201")
    return frame if crs is None else frame.to_crs(crs)


def lake_polygons(frame, crs: str | None) -> list:
    """The lake polygons of a loaded [data.lake_geometry] frame, in `crs` when given.

    Parameters
    ----------
    frame : gpd.GeoDataFrame
        Layer of the lakes, from `terrain.corrections.read_lake_file` or `[data.lake_geometry]`.
    crs : str | None
        CRS to reproject to, None to keep the CRS of the frame. From `Site.crs`.

    Returns
    -------
    list
        Non-empty geometries of the layer.
    """
    if frame.crs is not None and crs is not None and str(frame.crs) != str(crs):
        frame = frame.to_crs(crs)
    return [g for g in frame.geometry if g is not None and not g.is_empty]


# %% the notch
def notch(
    dem: Raster,
    crossings: gpd.GeoDataFrame,
    channel: Channel,
    options: Crossings,
    lakes: Sequence = (),
) -> tuple[Raster, np.ndarray, NotchReport]:
    """Lower the DEM along the channel at each crossing.

    `crossings` is in the CRS of the DEM. The footprint is the boolean mask of the lowered pixels,
    which the bed fit reads as gaps.

    Parameters
    ----------
    dem : Raster
        Routed DEM of the first delineation, from `Site.routed`.
    crossings : gpd.GeoDataFrame
        Crossings layer in the CRS of the DEM, from `pipeline.ground.crossings_of`.
    channel : Channel
        Channel of the first delineation, from `terrain.corrections.first_pass_channel`.
    options : Crossings
        Settings of the notch, from `[site.crossings]`.
    lakes : Sequence, optional
        Lake polygons that guard a crossing, from `pipeline.ground.lakes_of`.

    Returns
    -------
    dem : Raster
        Notched DEM.
    footprint : np.ndarray
        Boolean mask of the lowered pixels.
    report : NotchReport
        Report of the notch.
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
        features={},
        crossing_points={},
        notched={},
        skipped={},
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
    )
    return replace(dem, values=values), footprint, report


@dataclass(frozen=True)
class _NotchWork:
    """Everything one notch run works on.

    The ground and its valid mask, the channel, the grid, the options, the lakes and barriers that
    guard a crossing, and the report being filled.

    Parameters
    ----------
    original : np.ndarray
        Ground before the notch, float64 in m.
    valid : np.ndarray
        Mask of the pixels that hold a value.
    channel : Channel
        Channel of the first delineation.
    transform : Any
        Affine transform object of the grid.
    res_x : float
        Width of a pixel, in m.
    res_y : float
        Height of a pixel, in m.
    options : Crossings
        Settings of the notch, from `[site.crossings]`.
    report : NotchReport
        Report being filled.
    lakes : Sequence
        Lake polygons that guard a crossing.
    barriers : tuple
        Geometries of the dams and weirs of the layer.
    """

    original: np.ndarray
    valid: np.ndarray
    channel: Channel
    transform: Any
    res_x: float
    res_y: float
    options: Crossings
    report: NotchReport
    lakes: Sequence
    barriers: tuple


def notch_array(
    values: np.ndarray,
    nodata: float | None,
    transform: Any,
    channel: Channel,
    crossings: gpd.GeoDataFrame,
    options: Crossings,
    report: NotchReport,
    lakes: Sequence = (),
) -> tuple[np.ndarray, np.ndarray]:
    """Run the raster half of `notch`.

    `transform` is an affine object. A crossing is left alone when a dam, a weir or a lake polygon
    lies at it. Only the embankment span, the run of channel pixels around the crossing that stand
    above the bed line, is lowered. The report is filled.

    Parameters
    ----------
    values : np.ndarray
        Elevations of the DEM in m, (rows, columns). From `Raster.values`.
    nodata : float | None
        No-data value of the DEM, None when it has none. From `Raster.nodata`.
    transform : Any
        Affine transform object of the DEM. Set in `terrain.corrections.notch`.
    channel : Channel
        Channel of the first delineation, from `terrain.corrections.first_pass_channel`.
    crossings : gpd.GeoDataFrame
        Crossings layer in the CRS of the DEM. From `pipeline.ground.crossings_of`.
    options : Crossings
        Settings of the notch, from `[site.crossings]`.
    report : NotchReport
        Report filled in place. Set in `terrain.corrections.notch`.
    lakes : Sequence, optional
        Lake polygons that guard a crossing. From `pipeline.ground.lakes_of`.

    Returns
    -------
    values : np.ndarray
        Notched elevations, float64.
    footprint : np.ndarray
        Boolean mask of the lowered pixels.
    """
    out = values.astype("float64").copy()
    original = out.copy()
    valid = np.isfinite(out)
    if nodata is not None:
        valid &= out != nodata

    crossings = _normalised_kinds(crossings)
    work = _NotchWork(
        original=original,
        valid=valid,
        channel=channel,
        transform=transform,
        res_x=abs(float(transform.a)),
        res_y=abs(float(transform.e)),
        options=options,
        report=report,
        lakes=lakes,
        barriers=tuple(
            geometry
            for kind, geometry in zip(crossings["kind"], crossings.geometry, strict=True)
            if kind in _BARRIER_KINDS and geometry is not None and not geometry.is_empty
        ),
    )
    points = _crossing_points(crossings, channel.network, work)
    sites = _sites(points, work)
    plans = _plan_all(sites, work)
    capped = _lower_along_plans(out, plans, work)
    lowering = original - out
    moved = valid & (lowering > options.lowering_tolerance)
    report.pixels_lowered = int(moved.sum())
    if report.pixels_lowered:
        report.max_lowering_m = float(lowering[moved].max())
        report.median_lowering_m = float(np.median(lowering[moved]))
    report.capped_pixels = len(capped)
    return out, moved


def _normalised_kinds(crossings: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """The frame with `kind` stripped and lower case; an unknown kind is refused.

    Parameters
    ----------
    crossings : gpd.GeoDataFrame
        Crossings layer with a `kind` column. Set in `terrain.corrections.notch_array`.

    Returns
    -------
    gpd.GeoDataFrame
        Copy of the layer with normalised kinds.

    Raises
    ------
    DataError
        When the `kind` column is missing or holds an unknown value.
    """
    if "kind" not in crossings.columns:
        raise DataError(
            f"the crossings layer holds no 'kind' column: give one of {list(FILE_KINDS)} "
            "to each feature",
            code="E201",
        )
    kind = crossings["kind"].astype(str).str.strip().str.lower()
    unknown = sorted(set(kind) - set(FILE_KINDS))
    if unknown:
        raise DataError(
            f"the crossings layer: 'kind' value(s) {unknown} are not allowed, "
            f"use {list(FILE_KINDS)}",
            code="E201",
        )
    crossings = crossings.copy()
    crossings["kind"] = kind.to_numpy()
    return crossings


# %% planning a crossing
@dataclass(frozen=True)
class _Point:
    """A point where a structure meets the channel.

    Parameters
    ----------
    kind : str
        Kind of the structure.
    name : str
        Name of the structure, empty when the layer has none.
    x : float
        x of the point, in the CRS of the DEM.
    y : float
        y of the point, in the CRS of the DEM.
    """

    kind: str
    name: str
    x: float
    y: float


@dataclass(frozen=True)
class _Site:
    """One crossing: where it meets the channel, as the nearest channel pixel.

    Parameters
    ----------
    point : _Point
        Crossing point.
    pixel : tuple[int, int]
        Nearest channel pixel (row, column).
    """

    point: _Point
    pixel: tuple[int, int]


@dataclass(frozen=True)
class _Plan:
    """The chain around a crossing, its bed line and the embankment span on it.

    Parameters
    ----------
    chain : list[tuple[int, int, float]]
        Pixels around the crossing from upstream to downstream, as (row, column, distance from the
        crossing in m, negative upstream).
    levels : list[float]
        Level of the bed line at each pixel of the chain, in m.
    span : frozenset[int]
        Indices in the chain of the pixels on the embankment.
    """

    chain: list[tuple[int, int, float]]
    levels: list[float]
    span: frozenset[int]

    @property
    def pixels(self) -> frozenset[tuple[int, int]]:
        """Pixels (row, column) of the embankment span."""
        return frozenset((self.chain[i][0], self.chain[i][1]) for i in self.span)


def _skip(report: NotchReport, point: _Point, reason: str) -> None:
    """Count one crossing left alone, with where and why.

    Parameters
    ----------
    report : NotchReport
        Report that receives the skipped crossing. From `_NotchWork.report`.
    point : _Point
        Crossing point left alone.
    reason : str
        Key of `SKIP_REASONS`.
    """
    report.skipped[reason] = report.skipped.get(reason, 0) + 1
    report.skipped_detail.append(
        SkippedCrossing(
            kind=point.kind,
            name=point.name,
            x_m=point.x,
            y_m=point.y,
            reason=reason,
            meaning=SKIP_REASONS[reason],
        )
    )


def _sites(points: list[_Point], work: _NotchWork) -> list[_Site]:
    """Keep one crossing site per channel pixel, whatever feature or source the point comes from.

    The channel vector is cut at its junctions and a bridge of one source and a road of another
    describe one structure, so one pixel means one crossing.

    Parameters
    ----------
    points : list[_Point]
        Crossing points, from `terrain.corrections._crossing_points`.
    work : _NotchWork
        Data of the notch run, its report is filled. Set in `terrain.corrections.notch_array`.

    Returns
    -------
    list[_Site]
        Sites with a channel pixel.
    """
    from rasterio.transform import rowcol

    sites: list[_Site] = []
    seen: set[tuple[int, int]] = set()
    for point in points:
        pixel = _channel_pixel(work, point)
        key = pixel if pixel is not None else tuple(rowcol(work.transform, point.x, point.y))
        if key in seen:
            continue
        seen.add(key)
        work.report.crossing_points[point.kind] = work.report.crossing_points.get(point.kind, 0) + 1
        if pixel is None:
            _skip(work.report, point, "no_channel_pixel")
            continue
        sites.append(_Site(point, pixel))
    return sites


def _plan_all(sites: list[_Site], work: _NotchWork) -> list[tuple[_Site, _Plan]]:
    """Plan every crossing, moving each bed end past the embankments of its neighbours.

    A pass reads the ends at `bed_reach_m`, the next reads them again past the spans the first
    found, until they hold still (at most `plan_passes`). A crossing whose span does not settle is
    skipped: it would be cut against a wall taken for the bed.

    Parameters
    ----------
    sites : list[_Site]
        Crossing sites, from `terrain.corrections._sites`.
    work : _NotchWork
        Data of the notch run, its report is filled. Set in `terrain.corrections.notch_array`.

    Returns
    -------
    list[tuple[_Site, _Plan]]
        One (site, plan) pair per crossing to notch.
    """
    from shapely.geometry import Point

    open_sites: list[_Site] = []
    for site in sites:
        near_barrier = any(
            geometry.distance(Point(site.point.x, site.point.y)) <= work.options.snap_radius
            for geometry in work.barriers
        )
        if near_barrier:
            _skip(work.report, site.point, "dam_or_weir")
        else:
            open_sites.append(site)

    spans: dict[tuple[int, int], frozenset[tuple[int, int]]] = {}
    previous = spans
    outcomes: dict[tuple[int, int], _Plan | str] = {}
    settled = False
    for _ in range(work.options.plan_passes):
        outcomes = {}
        for site in open_sites:
            blocked = {
                pixel for other, span in spans.items() if other != site.pixel for pixel in span
            }
            outcomes[site.pixel] = _plan(site, work, blocked)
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
            _skip(work.report, site.point, outcome)
        elif not settled and outcome.pixels != previous.get(site.pixel):
            _skip(work.report, site.point, "no_bed_end")
        else:
            plans.append((site, outcome))
    return plans


def _plan(site: _Site, work: _NotchWork, blocked: set[tuple[int, int]]) -> _Plan | str:
    """The plan of one crossing, or the reason it is left alone.

    Parameters
    ----------
    site : _Site
        Crossing to plan. Set in `terrain.corrections._plan_all`.
    work : _NotchWork
        Data of the notch run. Set in `terrain.corrections.notch_array`.
    blocked : set[tuple[int, int]]
        Pixels of the embankments of the other crossings, where no bed end is read. Set in
        `terrain.corrections._plan_all`.

    Returns
    -------
    _Plan | str
        Plan of the crossing, or the key of `SKIP_REASONS` that says why it is left alone.
    """
    from rasterio.transform import xy
    from shapely.geometry import LineString

    reach = float(work.options.bed_reach)
    up = _walk_up(work, site.pixel, reach, blocked)
    down = _walk_down(work, site.pixel, reach, blocked)
    if not up:
        return "no_upstream_reach"
    if not down:
        return "no_downstream_reach"
    chain = [*reversed([(r, c, -s) for r, c, s in up]), (*site.pixel, 0.0), *down]
    (r_up, c_up, s_up), (r_down, c_down, s_down) = chain[0], chain[-1]
    if (r_up, c_up) in blocked or (r_down, c_down) in blocked:
        return "no_bed_end"
    if not (work.valid[r_up, c_up] and work.valid[r_down, c_down]):
        return "nodata"
    centres = [xy(work.transform, r, c) for r, c, _ in chain]
    if any(lake.intersects(LineString(centres)) for lake in work.lakes):
        return "dam_or_weir"
    z_up, z_down = float(work.original[r_up, c_up]), float(work.original[r_down, c_down])
    span_m = s_down - s_up
    levels = [z_up + (z_down - z_up) * (s - s_up) / span_m for _, _, s in chain]
    here = len(up)
    span: set[int] = set()
    for direction in (-1, 1):
        index = here
        while 0 < index < len(chain) - 1:
            row, col, _ = chain[index]
            if (
                not work.valid[row, col]
                or work.original[row, col] - levels[index] <= work.options.lowering_tolerance
            ):
                break
            span.add(index)
            index += direction
    if not span:
        return "nothing_to_lower"
    return _Plan(chain, levels, frozenset(span))


def _line_parts(geometry: Any) -> list:
    """The points of an intersection; a collinear overlap gives its midpoint.

    Parameters
    ----------
    geometry : Any
        Intersection of a structure with a channel line (shapely). Set in
        `terrain.corrections._crossing_points`.

    Returns
    -------
    list
        List of points.
    """
    from shapely.geometry import LineString, Point

    if geometry.is_empty:
        return []
    if isinstance(geometry, Point):
        return [geometry]
    if isinstance(geometry, LineString):
        return [geometry.interpolate(0.5, normalized=True)]
    return [part for child in getattr(geometry, "geoms", ()) for part in _line_parts(child)]


def _crossing_points(
    crossings: gpd.GeoDataFrame, network: gpd.GeoDataFrame | None, work: _NotchWork
) -> list[_Point]:
    """Find where the structures of `kinds` meet the channel tree.

    A line gives its intersection points with the channel lines, a point snaps to the nearest
    channel line within `snap_radius`. A structure that meets no channel is not a crossing.

    Parameters
    ----------
    crossings : gpd.GeoDataFrame
        Crossings layer with normalised kinds. Set in `terrain.corrections.notch_array`.
    network : gpd.GeoDataFrame | None
        Lines of the channel network, from `Channel.network`.
    work : _NotchWork
        Data of the notch run, its report is filled. Set in `terrain.corrections.notch_array`.

    Returns
    -------
    list[_Point]
        Crossing points.
    """
    from shapely.geometry import LineString, MultiLineString, Point
    from shapely.ops import nearest_points

    snap = float(work.options.snap_radius)
    kinds = list(work.options.kinds)
    points: list[_Point] = []
    names = crossings["name"] if "name" in crossings.columns else None
    for position, (kind, geometry) in enumerate(
        zip(crossings["kind"], crossings.geometry, strict=True)
    ):
        if kind not in kinds or geometry is None or geometry.is_empty:
            continue
        work.report.features[kind] = work.report.features.get(kind, 0) + 1
        name = "" if names is None else str(names.iloc[position])
        if network is None or network.empty:
            continue
        if isinstance(geometry, Point):
            best = None
            for line in network.geometry:
                distance = line.distance(geometry)
                if distance <= snap and (best is None or distance < best[0]):
                    best = (distance, nearest_points(line, geometry)[0])
            if best is None:
                _skip(work.report, _Point(kind, name, geometry.x, geometry.y), "off_channel")
                continue
            points.append(_Point(kind, name, best[1].x, best[1].y))
        elif isinstance(geometry, LineString | MultiLineString):
            for index in network.sindex.query(geometry, predicate="intersects"):
                for part in _line_parts(geometry.intersection(network.geometry.iloc[index])):
                    points.append(_Point(kind, name, part.x, part.y))
        else:
            centre = geometry.representative_point()
            _skip(work.report, _Point(kind, name, centre.x, centre.y), "unsupported_geometry")
    return points


def _channel_pixel(work: _NotchWork, point: _Point) -> tuple[int, int] | None:
    """The channel pixel nearest to `point` within the snap radius, else None.

    Parameters
    ----------
    work : _NotchWork
        Data of the notch run. Set in `terrain.corrections.notch_array`.
    point : _Point
        Crossing point. Set in `terrain.corrections._sites`.

    Returns
    -------
    tuple[int, int] | None
        Channel pixel (row, column), or None.
    """
    from rasterio.transform import rowcol, xy

    streams = work.channel.streams
    snap = float(work.options.snap_radius)
    row, col = rowcol(work.transform, point.x, point.y)
    reach_r = int(math.ceil(snap / work.res_y)) + 1
    reach_c = int(math.ceil(snap / work.res_x)) + 1
    r0, r1 = max(row - reach_r, 0), min(row + reach_r + 1, streams.shape[0])
    c0, c1 = max(col - reach_c, 0), min(col + reach_c + 1, streams.shape[1])
    if r0 >= r1 or c0 >= c1:
        return None
    rows, cols = np.nonzero(streams[r0:r1, c0:c1])
    if rows.size == 0:
        return None
    rows, cols = rows + r0, cols + c0
    xs, ys = xy(work.transform, rows, cols)
    distance = np.hypot(np.asarray(xs) - point.x, np.asarray(ys) - point.y)
    best = int(np.argmin(distance))
    if float(distance[best]) > snap:
        return None
    return int(rows[best]), int(cols[best])


# %% walking along the channel
def _step_m(d_row: int, d_col: int, work: _NotchWork) -> float:
    """Compute the length of a pixel step in m.

    Parameters
    ----------
    d_row : int
        Offset in rows.
    d_col : int
        Offset in columns.
    work : _NotchWork
        Data of the notch run, which holds the pixel size. Set in `terrain.corrections.notch_array`.

    Returns
    -------
    float
        Distance between the two pixel centres, in m.
    """
    return math.hypot(d_row * work.res_y, d_col * work.res_x)


def _walk_down(
    work: _NotchWork, start: tuple[int, int], reach_m: float, blocked: set
) -> list[tuple[int, int, float]]:
    """Follow the D8 pointer from `start` until `reach_m` is covered or the pointer ends.

    The walk goes on while it stands on a `blocked` pixel: the end of the chain is read beyond the
    embankments of the neighbouring crossings.

    Parameters
    ----------
    work : _NotchWork
        Data of the notch run. Set in `terrain.corrections.notch_array`.
    start : tuple[int, int]
        Pixel (row, column) of the crossing. From `_Site.pixel`.
    reach_m : float
        Length of channel to read, in m, from `[site.crossings]`.
    blocked : set
        Pixels of the embankments of the other crossings. Set in `terrain.corrections._plan_all`.

    Returns
    -------
    list[tuple[int, int, float]]
        Pixels as (row, column, distance from `start` in m), `start` excluded.
    """
    pointer = work.channel.pointer
    shape = work.original.shape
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
        walked += _step_m(step[0], step[1], work)
        chain.append((row, col, walked))
    return chain


def _walk_up(
    work: _NotchWork, start: tuple[int, int], reach_m: float, blocked: set
) -> list[tuple[int, int, float]]:
    """Climb the channel from `start`, taking the largest accumulation at each fork.

    Parameters
    ----------
    work : _NotchWork
        Data of the notch run. Set in `terrain.corrections.notch_array`.
    start : tuple[int, int]
        Pixel (row, column) of the crossing. From `_Site.pixel`.
    reach_m : float
        Length of channel to read, in m, from `[site.crossings]`.
    blocked : set
        Pixels of the embankments of the other crossings. Set in `terrain.corrections._plan_all`.

    Returns
    -------
    list[tuple[int, int, float]]
        Pixels as (row, column, distance from `start` in m), `start` excluded.
    """
    channel = work.channel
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
        walked += _step_m(step[0], step[1], work)
        chain.append((row, col, walked))
    return chain


# %% lowering the DEM
def _notch_targets(plan: _Plan, work: _NotchWork) -> dict[tuple[int, int], float]:
    """Compute the bed line over the embankment span and the pixels beside it.

    A pixel within half the notch width of the span takes the level of its nearest chain pixel, and
    only when that pixel is on the span, so the width is applied across the embankment, never along
    the channel past it. The two end pixels of the chain are the bed and are never touched.

    Parameters
    ----------
    plan : _Plan
        Plan of one crossing, from `terrain.corrections._plan`.
    work : _NotchWork
        Data of the notch run. Set in `terrain.corrections.notch_array`.

    Returns
    -------
    dict[tuple[int, int], float]
        Target level in m of each pixel (row, column) to lower.
    """
    chain, levels, span = plan.chain, plan.levels, plan.span
    half = float(work.options.notch_width) / 2.0
    rows = np.array([row for row, _, _ in chain])
    cols = np.array([col for _, col, _ in chain])
    off_span = np.array([index not in span for index in range(len(chain))])
    ends = {(chain[0][0], chain[0][1]), (chain[-1][0], chain[-1][1])}
    reach_r = int(math.floor(half / work.res_y))
    reach_c = int(math.floor(half / work.res_x))
    targets: dict[tuple[int, int], float] = {}
    for index in span:
        row, col, _ = chain[index]
        for d_row in range(-reach_r, reach_r + 1):
            for d_col in range(-reach_c, reach_c + 1):
                if _step_m(d_row, d_col, work) > half + work.options.distance_tie:
                    continue
                r, c = row + d_row, col + d_col
                if not (0 <= r < work.original.shape[0] and 0 <= c < work.original.shape[1]):
                    continue
                if (r, c) in targets or (r, c) in ends:
                    continue
                distance = np.round(
                    np.hypot((rows - r) * work.res_y, (cols - c) * work.res_x)
                    / work.options.distance_tie
                )
                nearest = int(np.lexsort((off_span, distance))[0])
                if nearest in span:
                    targets[(r, c)] = levels[nearest]
    return targets


def _lower_along_plans(
    out: np.ndarray, plans: list[tuple[_Site, _Plan]], work: _NotchWork
) -> set[tuple[int, int]]:
    """Lower `out` in place to the bed line of each plan, never deeper than `max_depth`.

    Counts each crossing notched or left with nothing to lower.

    Parameters
    ----------
    out : np.ndarray
        Elevations in m, modified in place. Set in `terrain.corrections.notch_array`.
    plans : list[tuple[_Site, _Plan]]
        (site, plan) pairs, from `terrain.corrections._plan_all`.
    work : _NotchWork
        Data of the notch run, its report is filled. Set in `terrain.corrections.notch_array`.

    Returns
    -------
    set[tuple[int, int]]
        Pixels (row, column) the depth cap held up.
    """
    capped: set[tuple[int, int]] = set()
    for site, plan in plans:
        targets = _notch_targets(plan, work)
        changed = False
        for (row, col), target in targets.items():
            if not work.valid[row, col]:
                continue
            floor = work.original[row, col] - float(work.options.max_depth)
            if target < floor - work.options.lowering_tolerance and out[row, col] > floor:
                capped.add((row, col))
            new = max(min(out[row, col], target), floor)
            changed |= out[row, col] - new > work.options.lowering_tolerance
            out[row, col] = new
        if changed:
            work.report.notched[site.point.kind] = work.report.notched.get(site.point.kind, 0) + 1
        else:
            _skip(work.report, site.point, "nothing_to_lower")
    return capped
