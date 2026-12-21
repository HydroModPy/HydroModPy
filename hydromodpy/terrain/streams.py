"""The stream network drawn from the DEM, and the canonical hydrographic network.

`network` draws the streams of a site from its conditioned DEM and its D8 pointer, with the
Whitebox tools of `whitebox.py` in the order of HydroModPy 2: accumulation of the DEM in
cells, threshold, pruning, Strahler order, links, lines cut to the watershed.

A network is a GeoDataFrame of lines in a projected CRS, whatever its source (the DEM, a
hydrography source, a run). The functions below it are what every user of a network shares:
the table name, the CRS and clip rules, the metrics, the comparison of two networks, the
agreement between a mapped network and the D8 pointer, the free ends (heads) of a mapped
network and the river trace a river-following mesh reads.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator

from hydromodpy.errors import ConfigError, TerrainError
from hydromodpy.terrain.dem import Raster, Site
from hydromodpy.terrain.engine import D8_WBT
from hydromodpy.units import Length

# -- the options and the threshold ----------------------------------------------------------


class RiverNetwork(BaseModel):
    """[geographic.river_network] the streams drawn from the flow accumulation."""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = Field(False, description="Draw the stream network from the DEM.")
    threshold_mode: Literal["area_km2", "cells"] = Field(
        "area_km2", description="Unit of the accumulation threshold of a stream."
    )
    threshold_area_km2: float | None = Field(
        None, gt=0, description="Upstream area of a stream head, in km2."
    )
    threshold_cells: float | None = Field(
        None, gt=0, description="Upstream cell count of a stream head."
    )
    prune_short_streams: bool = Field(False, description="Remove the short head streams.")
    min_stream_length_m: Length = Field(0.0, ge=0, description="Shortest head stream kept, in m.")
    compute_strahler_order: bool = Field(True, description="Write the Strahler order raster.")
    compute_stream_links: bool = Field(True, description="Write the stream link raster.")
    all_vertices: bool = Field(False, description="Keep every vertex of the vectorised streams.")

    @model_validator(mode="after")
    def _one_threshold(self) -> RiverNetwork:
        if not self.enabled:
            return self
        key, other = (
            ("threshold_area_km2", "threshold_cells")
            if self.threshold_mode == "area_km2"
            else ("threshold_cells", "threshold_area_km2")
        )
        prefix = "geographic.river_network"
        if getattr(self, key) is None:
            raise ValueError(
                f"{prefix}.threshold_mode={self.threshold_mode!r} requires {prefix}.{key}."
            )
        if getattr(self, other) is not None:
            raise ValueError(
                f"{prefix}.{other} must be omitted when threshold_mode={self.threshold_mode!r}."
            )
        return self


def threshold_cells(options: RiverNetwork, cell: float) -> float:
    """The stream threshold as a count of upstream cells (v2 `resolve_stream_threshold_cells`).

    `cell` is the side of a DEM cell in metres.
    """
    if not cell > 0.0:
        raise TerrainError(f"the DEM cell must be > 0, got {cell}. Check the DEM", code="E1003")
    if options.threshold_mode == "area_km2":
        area = options.threshold_area_km2
        if area is None or not area > 0.0:
            raise ConfigError(
                "threshold_area_km2 must be > 0 when threshold_mode='area_km2'. "
                "Set it under [geographic.river_network]",
                code="E102",
            )
        return float(area) * 1_000_000.0 / (float(cell) * float(cell))
    cells = options.threshold_cells
    if cells is None or not cells > 0.0:
        raise ConfigError(
            "threshold_cells must be > 0 when threshold_mode='cells'. "
            "Set it under [geographic.river_network]",
            code="E102",
        )
    return float(cells)


def missing_threshold(options: RiverNetwork, needed_by: str) -> str | None:
    """Why a network that `needed_by` switches on has no threshold, or None when it has one."""
    key = "threshold_area_km2" if options.threshold_mode == "area_km2" else "threshold_cells"
    value = getattr(options, key)
    if value is not None and float(value) > 0.0:
        return None
    example = "threshold_area_km2 = 0.5" if key == "threshold_area_km2" else "threshold_cells = 500"
    return (
        f"{needed_by} needs the river network drawn from the DEM, and [geographic.river_network] "
        f"gives no {key} for threshold_mode = {options.threshold_mode!r}. "
        f"Set {key} under [geographic.river_network], for example {example}."
    )


# -- the stream chain -----------------------------------------------------------------------

ACCUMULATION = "dem_acc_cells"
STREAMS_FULL = "dem_streams_full"
STREAMS_PRUNED_FULL = "dem_streams_pruned_full"
ORDER_FULL = "dem_stream_order_strahler_full"
LINKS_FULL = "dem_stream_link_id_full"
STREAMS = "river_streams"
STREAMS_PRUNED = "river_streams_pruned"
ORDER = "river_stream_order_strahler"
LINKS = "river_stream_link_id"
"""Names of the rasters of `network`, the v2 file names without `.tif`. The first five are
on the grid of the whole DEM, the others are cut to the watershed."""


def _positive(raster: Raster) -> np.ndarray:
    """The values of a raster that are valid and above zero."""
    values = np.asarray(raster.values)
    valid = np.isfinite(values)
    if raster.nodata is not None:
        valid &= values != raster.nodata
    return values[(values > 0) & valid]


def network(
    site: Site, options: RiverNetwork, work: Path
) -> tuple[dict[str, Raster], object, dict]:
    """The streams of a site: `(rasters, lines, summary)` (v2 `build_river_network_products`).

    Needs `site.conditioned`, `site.pointer` and `site.polygons["watershed"]`. `rasters` holds
    the nine rasters named above (the order and the link ones only when asked, the pruned
    ones only when pruning is on). `lines` is a GeoDataFrame in the CRS of the site with the
    columns FID, STRM_VAL and geometry, cut to the watershed, empty when no cell is a stream.
    The caller puts them in `Site.rasters` and `Site.network`.
    """
    if not options.enabled:
        return {}, None, {"enabled": False}
    from hydromodpy.terrain import whitebox

    watershed = site.polygons.get("watershed")
    if site.conditioned is None or site.pointer is None or watershed is None:
        raise TerrainError(
            "the river network needs the conditioned DEM, the D8 pointer and the watershed "
            "of the site. Build the site from a DEM first",
            code="E1002",
        )
    pointer = replace(site.pointer, crs=site.pointer.crs or site.crs)
    threshold = threshold_cells(options, site.dx)

    def clipped(raster: Raster) -> Raster:
        return whitebox.clip_raster(raster, watershed, False, work)

    rasters: dict[str, Raster] = {}
    accumulation = whitebox.accumulation_of_dem(site.conditioned, work)
    rasters[ACCUMULATION] = accumulation
    streams = whitebox.extract_streams(accumulation, threshold, True, work)
    rasters[STREAMS_FULL] = streams
    rasters[STREAMS] = clipped(streams)
    active, active_name = streams, STREAMS
    if options.prune_short_streams:
        active = whitebox.remove_short_streams(
            pointer, streams, float(options.min_stream_length_m), work
        )
        rasters[STREAMS_PRUNED_FULL] = active
        rasters[STREAMS_PRUNED] = clipped(active)
        active_name = STREAMS_PRUNED
    if options.compute_strahler_order:
        order = whitebox.strahler_order(pointer, active, work)
        rasters[ORDER_FULL] = order
        rasters[ORDER] = clipped(order)
    if options.compute_stream_links:
        links = whitebox.stream_links(pointer, active, work)
        rasters[LINKS_FULL] = links
        rasters[LINKS] = clipped(links)
    lines = whitebox.streams_to_lines(active, pointer, options.all_vertices, work, clip=watershed)
    lines = _with_attributes(lines)
    summary = _summary(
        options, threshold, rasters[active_name], rasters.get(ORDER), lines, watershed
    )
    return rasters, lines, summary


def _with_attributes(lines):
    """The lines with the columns the v2 shapefile holds: FID from 1 and STRM_VAL 1.0."""
    import geopandas as gpd

    geometry = list(lines.geometry)
    return gpd.GeoDataFrame(
        {
            "FID": np.arange(1, len(geometry) + 1, dtype=np.int32),
            "STRM_VAL": np.ones(len(geometry), dtype=np.float64),
        },
        geometry=geometry,
        crs=lines.crs,
    )


def _summary(options, threshold, active, order, lines, watershed) -> dict:
    """The summary of the network (v2 `compute_river_network_summary`)."""
    if options.threshold_mode == "area_km2":
        value = options.threshold_area_km2
    else:
        value = options.threshold_cells
    count = len(lines)
    length = 0.0 if count == 0 else float(np.sum(np.asarray(lines.length, dtype=float)))
    area_km2 = abs(float(watershed.area)) / 1_000_000.0
    density = 0.0 if area_km2 <= 0.0 else float((length / 1000.0) / area_km2)
    top = None
    if order is not None:
        orders = _positive(order)
        top = float(np.max(orders)) if orders.size else None
    return {
        "enabled": True,
        "threshold_mode": options.threshold_mode,
        "threshold_value": None if value is None else float(value),
        "threshold_cells": float(threshold),
        "stream_pixel_count": int(_positive(active).size),
        "segment_count": int(count),
        "network_total_length_m": length,
        "max_strahler_order": top,
        "catchment_area_km2": area_km2,
        "drainage_density_km_per_km2": density,
    }


def network_table(site: Site):
    """The table `geographic_hydrographic_network_generated`: the lines of the site, or None.

    The columns are FID (int32), STRM_VAL (float64) and geometry, in the CRS of the site. A
    site with no network, or an empty one, has no table.
    """
    lines = site.network
    if lines is None or len(lines) == 0:
        return None
    if lines.crs is None:
        lines = lines.set_crs(site.crs, allow_override=True)
    return lines[["FID", "STRM_VAL", "geometry"]].reset_index(drop=True)


# -- the canonical network: names, CRS and clip ----------------------------------------------

FEATURES = {
    "reference": "hydrographic_network_reference",
    "reference_permanent": "hydrographic_network_reference_permanent",
    "generated": "hydrographic_network_generated",
    "simulated_active": "hydrographic_network_simulated_active",
}
"""The feature name of each role of a network. Its table is `geographic_<feature>`."""


def table_name(role: str) -> str:
    """The name of the table that stores the network of `role`."""
    if role not in FEATURES:
        raise ConfigError(
            f"unknown network role {role!r}. Use one of {', '.join(FEATURES)}", code="E101"
        )
    return f"geographic_{FEATURES[role]}"


def network_in_crs(frame, crs):
    """The frame in `crs`. A frame that declares no CRS is taken as WGS84."""
    if frame.crs is None:
        frame = frame.set_crs("EPSG:4326")
    if str(frame.crs) != str(crs):
        frame = frame.to_crs(crs)
    return frame


def cut_network(network_frame, shape, crs):
    """The network cut to a mask shape, in the CRS of the mask.

    A line that only touches the outline leaves no line: its point is dropped rather than
    kept in a network of lines.
    """
    import geopandas as gpd

    return gpd.clip(network_in_crs(network_frame, crs), shape, keep_geom_type=True)


def line_parts(geometries: Iterable, refusal: str | None = None) -> list:
    """The non-empty lines of geometries, multi-part ones and collections opened at any depth.

    A `None` is skipped. A part that is not a line is skipped too, unless `refusal` is given:
    it is then refused with that reason.
    """
    from shapely.geometry import LineString
    from shapely.geometry.base import BaseMultipartGeometry

    lines: list = []
    for geometry in geometries:
        if geometry is None:
            continue
        if isinstance(geometry, LineString):
            if not geometry.is_empty:
                lines.append(geometry)
        elif isinstance(geometry, BaseMultipartGeometry):
            lines.extend(line_parts(geometry.geoms, refusal))
        elif refusal is not None:
            raise TerrainError(
                f"{refusal}; got a {geometry.geom_type}. Give lines only", code="E1003"
            )
    return lines


def river_trace(network_frame) -> tuple:
    """The lines a river-following mesh reads, as the network draws them (v2 `RiverMeshTrace`).

    The lines keep the direction of the stream cells, upstream to downstream. An empty
    network, or one without CRS, gives no trace.
    """
    if network_frame is None or len(network_frame) == 0 or network_frame.crs is None:
        return ()
    return tuple(line_parts(network_frame.geometry.tolist()))


# -- metric CRS -----------------------------------------------------------------------------


def _crs_of(label):
    """A pyproj CRS from a label, or None for no label or an unreadable one."""
    from pyproj import CRS
    from pyproj.exceptions import CRSError

    if label is None or (isinstance(label, str) and not label.strip()):
        return None
    try:
        return CRS.from_user_input(label)
    except (CRSError, TypeError, ValueError):
        return None


def _looks_geographic(frame) -> bool:
    if frame is None or frame.empty:
        return True
    minx, miny, maxx, maxy = (float(v) for v in frame.total_bounds)
    return bool(
        np.isfinite([minx, miny, maxx, maxy]).all()
        and minx >= -180.0
        and maxx <= 180.0
        and miny >= -90.0
        and maxy <= 90.0
    )


def metric_frame(frame, fallback_crs=None):
    """The frame in a projected CRS, so that lengths and areas come out in metres.

    A frame with no CRS, or labelled geographic with coordinates that cannot be degrees,
    takes `fallback_crs`. A geographic one goes to its UTM zone, else to `fallback_crs`.
    """
    if frame is None or frame.empty:
        return frame
    out = frame.copy()
    source = _crs_of(out.crs)
    fallback = _crs_of(fallback_crs)
    if fallback is not None and (
        source is None or (source.is_geographic and not _looks_geographic(out))
    ):
        out = out.set_crs(fallback, allow_override=True)
        source = fallback
    if source is None or source.is_projected:
        return out
    from pyproj.exceptions import CRSError

    try:
        target = out.estimate_utm_crs()
    except (RuntimeError, ValueError, CRSError):
        target = None
    if target is None and fallback is not None and fallback.is_projected:
        target = fallback
    return out if target is None else out.to_crs(target)


def line_length_m(frame, fallback_crs=None) -> float:
    """The total length of the lines of a frame, in metres, in one metric CRS."""
    if frame is None or frame.empty:
        return 0.0
    return float(np.sum(np.asarray(metric_frame(frame, fallback_crs).length, dtype=float)))


def polygon_area_m2(frame, fallback_crs=None) -> float:
    """The total area of the polygons of a frame, in m2, in one metric CRS."""
    if frame is None or frame.empty:
        return 0.0
    return float(np.abs(metric_frame(frame, fallback_crs).geometry.area.sum()))


# -- metrics of one network -----------------------------------------------------------------

STRAHLER_COLUMNS = ("strahler", "strahler_order", "order")


def network_metrics(frame, watershed=None) -> dict:
    """Segment count, total length, top Strahler order and drainage density of a network.

    `watershed` is a GeoDataFrame of polygons (v2 `_compute_vector_metrics`). The area and
    the density are added when it is given and not empty.
    """
    if frame is None or frame.empty:
        metrics: dict = {"segment_count": 0, "network_total_length_m": 0.0}
    else:
        frame = frame[(~frame.geometry.is_empty) & (~frame.geometry.isna())].copy()
        metrics = {
            "segment_count": int(len(frame)),
            "network_total_length_m": line_length_m(frame),
        }
        lowered = {str(name).lower(): str(name) for name in frame.columns}
        for candidate in STRAHLER_COLUMNS:
            if candidate in lowered:
                values = np.asarray(frame[lowered[candidate]], dtype=float)
                finite = values[np.isfinite(values)]
                if finite.size:
                    metrics["max_strahler_order"] = float(np.max(finite))
                break
    if watershed is None or watershed.empty:
        return metrics
    area_km2 = polygon_area_m2(watershed, fallback_crs=getattr(frame, "crs", None)) / 1_000_000.0
    metrics["catchment_area_km2"] = area_km2
    if area_km2 > 0.0:
        metrics["drainage_density_km_per_km2"] = float(
            (float(metrics["network_total_length_m"]) / 1000.0) / area_km2
        )
    return metrics


# -- the comparison of two networks ---------------------------------------------------------


@dataclass(frozen=True)
class NetworkComparison:
    """A tolerance-based comparison of a reference network and a candidate network."""

    tolerance_m: float
    crs: str | None
    reference: object
    candidate: object
    reference_matched: object
    reference_missing: object
    candidate_matched: object
    candidate_extra: object
    reference_total_length_m: float
    candidate_total_length_m: float
    matched_reference_length_m: float
    matched_candidate_length_m: float
    missing_reference_length_m: float
    extra_candidate_length_m: float
    reference_coverage_ratio: float | None
    candidate_match_ratio: float | None
    missing_reference_ratio: float | None
    extra_candidate_ratio: float | None
    length_balance_ratio: float | None
    length_f1_ratio: float | None
    hausdorff_distance_m: float | None

    def record(self, **metadata: object) -> dict[str, object]:
        """One flat dict of the counts, lengths and ratios, for a table."""
        counts = {
            "reference_segment_count": self.reference,
            "candidate_segment_count": self.candidate,
            "reference_matched_segment_count": self.reference_matched,
            "reference_missing_segment_count": self.reference_missing,
            "candidate_matched_segment_count": self.candidate_matched,
            "candidate_extra_segment_count": self.candidate_extra,
        }
        row = {**metadata, "tolerance_m": self.tolerance_m, "crs": self.crs}
        row.update({name: int(len(frame.index)) for name, frame in counts.items()})
        for name in (
            "reference_total_length_m",
            "candidate_total_length_m",
            "matched_reference_length_m",
            "matched_candidate_length_m",
            "missing_reference_length_m",
            "extra_candidate_length_m",
            "reference_coverage_ratio",
            "candidate_match_ratio",
            "missing_reference_ratio",
            "extra_candidate_ratio",
            "length_balance_ratio",
            "length_f1_ratio",
            "hausdorff_distance_m",
        ):
            row[name] = getattr(self, name)
        return row


def _lines_only(frame):
    import geopandas as gpd

    if frame.empty:
        return gpd.GeoDataFrame(geometry=[], crs=frame.crs)
    return gpd.GeoDataFrame(geometry=line_parts(frame.geometry), crs=frame.crs)


def _boolean(frame, polygon, mode: str):
    """The parts of the lines inside (`intersection`) or outside (`difference`) a polygon."""
    import geopandas as gpd

    if frame.empty:
        return gpd.GeoDataFrame(geometry=[], crs=frame.crs)
    if polygon is None or polygon.is_empty:
        return (
            frame.copy() if mode == "difference" else gpd.GeoDataFrame(geometry=[], crs=frame.crs)
        )
    parts: list = []
    for geometry in frame.geometry:
        if geometry is None or geometry.is_empty:
            continue
        result = (
            geometry.intersection(polygon)
            if mode == "intersection"
            else geometry.difference(polygon)
        )
        parts.extend(line_parts([result]))
    return gpd.GeoDataFrame(geometry=parts, crs=frame.crs)


def _ratio(numerator: float, denominator: float) -> float | None:
    return None if denominator <= 0 else float(numerator / denominator)


def _f1(precision: float | None, recall: float | None) -> float | None:
    if precision is None or recall is None:
        return None
    if precision + recall <= 0:
        return 0.0
    return float((2.0 * precision * recall) / (precision + recall))


def compare_networks(reference, candidate, tolerance_m: float = 50.0) -> NetworkComparison:
    """Compare two line networks (GeoDataFrames) with one tolerance buffer in metres.

    The candidate goes to the metric CRS of the reference. A part of a line is matched when
    it lies within `tolerance_m` of the other network (v2 `compare_hydrographic_networks`).
    """
    from shapely.ops import unary_union

    if tolerance_m < 0:
        raise ConfigError(
            f"tolerance_m must be >= 0, got {tolerance_m}. Give a distance", code="E101"
        )
    reference = metric_frame(_lines_only(reference))
    reference_crs = None if reference.crs is None else str(reference.crs)
    candidate = metric_frame(_lines_only(candidate), fallback_crs=reference_crs)
    if reference.crs is not None and candidate.crs is not None:
        if str(reference.crs) != str(candidate.crs):
            candidate = candidate.to_crs(reference.crs)
    crs = (
        reference_crs
        if reference_crs is not None
        else (None if candidate.crs is None else str(candidate.crs))
    )
    total_ref, total_cand = line_length_m(reference), line_length_m(candidate)
    union_ref = unary_union(list(reference.geometry)) if not reference.empty else None
    union_cand = unary_union(list(candidate.geometry)) if not candidate.empty else None

    def buffered(union):
        if union is None or union.is_empty:
            return None
        return union if float(tolerance_m) == 0.0 else union.buffer(float(tolerance_m))

    near_ref, near_cand = buffered(union_ref), buffered(union_cand)
    ref_matched = _boolean(reference, near_cand, "intersection")
    ref_missing = _boolean(reference, near_cand, "difference")
    cand_matched = _boolean(candidate, near_ref, "intersection")
    cand_extra = _boolean(candidate, near_ref, "difference")
    matched_ref, matched_cand = line_length_m(ref_matched), line_length_m(cand_matched)
    missing_ref, extra_cand = line_length_m(ref_missing), line_length_m(cand_extra)
    coverage = _ratio(matched_ref, total_ref)
    match = _ratio(matched_cand, total_cand)
    hausdorff = None
    if union_ref is not None and union_cand is not None:
        if not union_ref.is_empty and not union_cand.is_empty:
            value = float(union_ref.hausdorff_distance(union_cand))
            hausdorff = value if math.isfinite(value) else None
    return NetworkComparison(
        tolerance_m=float(tolerance_m),
        crs=crs,
        reference=reference,
        candidate=candidate,
        reference_matched=ref_matched,
        reference_missing=ref_missing,
        candidate_matched=cand_matched,
        candidate_extra=cand_extra,
        reference_total_length_m=total_ref,
        candidate_total_length_m=total_cand,
        matched_reference_length_m=matched_ref,
        matched_candidate_length_m=matched_cand,
        missing_reference_length_m=missing_ref,
        extra_candidate_length_m=extra_cand,
        reference_coverage_ratio=coverage,
        candidate_match_ratio=match,
        missing_reference_ratio=_ratio(missing_ref, total_ref),
        extra_candidate_ratio=_ratio(extra_cand, total_cand),
        length_balance_ratio=_ratio(total_cand, total_ref),
        length_f1_ratio=_f1(match, coverage),
        hausdorff_distance_m=hausdorff,
    )


# -- the agreement of a mapped network with the D8 pointer -----------------------------------

ALPHA_WARNING = 0.90
"""Below this alpha the D8 paths leave the mapped network almost at once."""


@dataclass(frozen=True)
class NetworkAgreement:
    """How far the D8 flow paths stray from a mapped network."""

    n_network_cells: int
    n_closure_cells: int
    alpha: float


def d8_receivers(pointer: np.ndarray) -> np.ndarray:
    """The flat index of the cell each cell drains to, -1 at a pit, a no-data cell or an edge."""
    codes = np.asarray(pointer)
    n_rows, n_cols = codes.shape
    receivers = np.full(codes.size, -1, dtype=np.int64)
    flat = codes.reshape(-1)
    for code, (d_row, d_col) in D8_WBT.items():
        source = np.flatnonzero(flat == code)
        if source.size == 0:
            continue
        rows, cols = np.divmod(source, n_cols)
        to_row, to_col = rows + d_row, cols + d_col
        inside = (to_row >= 0) & (to_row < n_rows) & (to_col >= 0) & (to_col < n_cols)
        receivers[source[inside]] = to_row[inside] * n_cols + to_col[inside]
    return receivers


def _downstream_closure(receivers: np.ndarray, seeds: np.ndarray) -> np.ndarray:
    """The flat mask of the cells reached by following D8 from `seeds`."""
    reached = np.zeros(receivers.size, dtype=bool)
    reached[seeds] = True
    frontier = np.asarray(seeds, dtype=np.int64)
    while frontier.size:
        following = receivers[frontier]
        following = following[following >= 0]
        following = np.unique(following[~reached[following]])
        reached[following] = True
        frontier = following
    return reached


def network_dem_agreement(pointer: Raster, watershed, lines: Sequence) -> NetworkAgreement:
    """Seed the pointer on every mapped cell of the catchment and follow it down.

    `alpha` is the share of the downstream closure that the mapped network covers: 1.0 means
    the computed paths never leave the map, 0.5 a systematic shift of one pixel. It is a
    diagnostic of the DEM against the map and never stops a run (v2 `measure_network_dem_agreement`).
    """
    from rasterio.features import rasterize
    from rasterio.transform import Affine

    transform = Affine(*pointer.transform)
    shape = pointer.shape
    kept = [g for g in lines if g is not None and not g.is_empty]
    if not kept:
        raise TerrainError("no stream geometry to measure. Give a network with lines", code="E1002")
    mapped = rasterize(
        ((g, 1) for g in kept),
        out_shape=shape,
        transform=transform,
        fill=0,
        all_touched=True,
        dtype="uint8",
    ).astype(bool)
    core = rasterize(
        [(watershed, 1)],
        out_shape=shape,
        transform=transform,
        fill=0,
        all_touched=False,
        dtype="uint8",
    ).astype(bool)
    seeds = np.flatnonzero((mapped & core).ravel())
    if seeds.size == 0:
        raise TerrainError(
            "the mapped network and the catchment polygon do not share a single cell. "
            "Check their CRS and extents",
            code="E1002",
        )
    closure = _downstream_closure(d8_receivers(pointer.values), seeds)
    n_closure = int(np.count_nonzero(closure.reshape(shape) & core))
    return NetworkAgreement(
        n_network_cells=int(seeds.size),
        n_closure_cells=n_closure,
        alpha=float(seeds.size) / float(n_closure) if n_closure else float("nan"),
    )


def agreement_warning(agreement: NetworkAgreement) -> str | None:
    """The sentence to log when alpha is low, else None."""
    if not agreement.alpha < ALPHA_WARNING:
        return None
    return (
        f"Stream/DEM agreement is low (alpha {agreement.alpha:.3f}): following D8 from the "
        "mapped network leaves it almost at once, so a length measured along those paths "
        "reports a DEM-versus-map disagreement and not hydrogeology."
    )


# -- the free ends of a mapped network ------------------------------------------------------

END_DECIMALS = 2
"""Endpoints are matched on coordinates rounded to 0.01 m, above the noise of the noding."""
CUT_END_TOLERANCE_M = 0.01
"""A free end this close to the outline the map was cut along is an end of the cut."""
METRE_IN_DEGREES = 1.0 / 111_320.0
OUTLET_RADIUS_M = 100.0
"""A cut end this close to the outlet is where the catchment drains out, and is expected."""


def _points(values, name: str) -> np.ndarray:
    array = np.asarray(values, dtype=float)
    if array.size == 0:
        return np.empty((0, 2), dtype=float)
    if array.ndim != 2 or array.shape[1] != 2:
        raise TerrainError(
            f"{name} must have shape (n, 2), got {array.shape}. Check it", code="E1003"
        )
    return array


@dataclass(frozen=True)
class HeadCandidates:
    """The free ends of a mapped network, in the mesh CRS.

    `head_xy` holds each free end and `reach_end_xy` the other end of the merged reach it
    closes, row for row. `map_points_xy` samples the lines at a fixed step. `forced_cells`
    are mesh cells that are heads whatever the map says. `n_cut_ends` counts the free ends
    left out because the cut of the map to the catchment made them.
    """

    head_xy: np.ndarray
    reach_end_xy: np.ndarray
    map_points_xy: np.ndarray
    forced_cells: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int64))
    n_cut_ends: int = 0
    warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        heads = _points(self.head_xy, "head_xy")
        ends = _points(self.reach_end_xy, "reach_end_xy")
        if heads.shape != ends.shape:
            raise TerrainError(
                f"head_xy and reach_end_xy pair row for row, got {heads.shape} and {ends.shape}. "
                "Give the same count",
                code="E1003",
            )
        object.__setattr__(self, "head_xy", heads)
        object.__setattr__(self, "reach_end_xy", ends)
        object.__setattr__(self, "map_points_xy", _points(self.map_points_xy, "map_points_xy"))
        forced = np.asarray(self.forced_cells, dtype=np.int64)
        if forced.ndim != 1:
            raise TerrainError(
                f"forced_cells must be 1-D, got shape {forced.shape}. Give a flat list",
                code="E1003",
            )
        object.__setattr__(self, "forced_cells", np.unique(forced))

    @property
    def n_candidates(self) -> int:
        return int(self.head_xy.shape[0])


def _to_crs(geometries: Sequence, source, target) -> list:
    """The non-empty geometries moved from the CRS `source` to the CRS `target`."""
    from pyproj import CRS, Transformer
    from shapely.ops import transform

    def need(label, name):
        if label is None or (isinstance(label, str) and not label.strip()):
            raise TerrainError(f"{name} is missing. Give the CRS of the lines", code="E1003")
        return CRS.from_user_input(label)

    to, origin = need(target, "mesh_crs"), need(source, "geometry_crs")
    parts = [g for g in geometries if g is not None and not g.is_empty]
    if not parts or origin.equals(to):
        return parts
    project = Transformer.from_crs(origin, to, always_xy=True).transform
    return [transform(project, g) for g in parts]


def _gap_to_outline(points: np.ndarray, outline, mesh_crs, cut_crs) -> np.ndarray:
    """The distance of each mesh-CRS point to the outline, in the CRS of the cut."""
    import shapely
    from pyproj import CRS, Transformer

    mesh, cut = CRS.from_user_input(mesh_crs), CRS.from_user_input(cut_crs)
    if not mesh.equals(cut):
        x, y = Transformer.from_crs(mesh, cut, always_xy=True).transform(points[:, 0], points[:, 1])
        points = np.column_stack([x, y])
    return np.asarray(shapely.distance(shapely.points(points), outline.boundary), dtype=float)


def _cut_tolerance(cut_crs) -> float:
    """`CUT_END_TOLERANCE_M` in the units of the CRS of the cut."""
    from pyproj import CRS

    cut = CRS.from_user_input(cut_crs)
    if cut.is_geographic:
        return CUT_END_TOLERANCE_M * METRE_IN_DEGREES
    return CUT_END_TOLERANCE_M / float(cut.axis_info[0].unit_conversion_factor)


def _lost_reaches(cut, other_ends, kept, outlet_xy) -> str | None:
    """The warning for the cut ends, the outlet apart, whose reach has no free end left."""
    if not cut.shape[0]:
        return None
    kept_keys = {tuple(np.round(point, END_DECIMALS)) for point in kept}
    lost: set = set()
    for point, other in zip(cut, other_ends, strict=True):
        other_key = tuple(np.round(other, END_DECIMALS))
        if other_key in kept_keys:
            continue
        if outlet_xy is not None and np.hypot(*(point - np.asarray(outlet_xy))) <= OUTLET_RADIUS_M:
            continue
        lost.add(frozenset({tuple(np.round(point, END_DECIMALS)), other_key}))
    if not lost:
        return None
    return (
        f"{len(lost)} reach(es) of the mapped network have no free end inside the catchment "
        "(their only upstream end lies on the outline the map was cut along, away from the "
        "outlet). The heads rule draws nothing for them, so they are missing from the map "
        "the criterion scores against."
    )


def network_head_candidates(
    lines: Sequence,
    *,
    mesh_crs,
    geometry_crs,
    sample_step_m: float = 10.0,
    cut_outline=None,
    cut_crs=None,
    outlet_xy: tuple[float, float] | None = None,
) -> HeadCandidates:
    """The free ends of `lines` and the other end of each one's reach (v2 `network_head_candidates`).

    The lines go to the mesh CRS, are noded at every intersection and merged between junctions
    and free ends. A free end is an endpoint met once, and a closed ring has none. The map is
    sampled every `sample_step_m`. A free end on `cut_outline` (a polygon in `cut_crs`) was made
    by the cut: the stream goes on beyond it, so it is no head and is counted in `n_cut_ends`.
    """
    import shapely

    if not sample_step_m > 0.0:
        raise TerrainError(
            f"sample_step_m must be positive, got {sample_step_m!r}. Give a step in metres",
            code="E1003",
        )
    parts = [
        line
        for line in line_parts(
            _to_crs(list(lines), geometry_crs, mesh_crs),
            refusal="the crossing rule rasterizes lines",
        )
        if line.length > 0.0
    ]
    if not parts:
        empty = np.empty((0, 2), dtype=float)
        return HeadCandidates(head_xy=empty, reach_end_xy=empty, map_points_xy=empty)

    noded = shapely.union_all(np.asarray(parts, dtype=object))
    merged = [
        part
        for part in shapely.get_parts(shapely.line_merge(noded))
        if part.geom_type == "LineString" and part.length > 0.0
    ]
    # A closed ring has no free end, but its closing point counts twice: a reach meeting it
    # there ends at a junction and not at a source.
    ends: list[tuple[np.ndarray, np.ndarray]] = []
    ring_points: list[np.ndarray] = []
    for line in merged:
        coords = np.asarray(line.coords, dtype=float)[:, :2]
        if line.is_ring:
            ring_points.extend((coords[0], coords[-1]))
            continue
        ends.append((coords[0], coords[-1]))
    counts = Counter(
        tuple(np.round(point, END_DECIMALS))
        for point in [*(point for pair in ends for point in pair), *ring_points]
    )
    head_xy: list[np.ndarray] = []
    reach_end_xy: list[np.ndarray] = []
    for first, last in ends:
        for point, other in ((first, last), (last, first)):
            if counts[tuple(np.round(point, END_DECIMALS))] == 1:
                head_xy.append(point)
                reach_end_xy.append(other)
    heads = np.asarray(head_xy, dtype=float).reshape(-1, 2)
    reach_ends = np.asarray(reach_end_xy, dtype=float).reshape(-1, 2)
    n_cut_ends = 0
    warnings: list[str] = []
    if cut_outline is not None and heads.shape[0]:
        gap = _gap_to_outline(heads, cut_outline, mesh_crs, cut_crs)
        kept = gap > _cut_tolerance(cut_crs)
        n_cut_ends = int(np.count_nonzero(~kept))
        message = _lost_reaches(heads[~kept], reach_ends[~kept], heads[kept], outlet_xy)
        if message is not None:
            warnings.append(message)
        heads, reach_ends = heads[kept], reach_ends[kept]

    samples: list[np.ndarray] = []
    for line in merged:
        steps = np.append(np.arange(0.0, line.length, float(sample_step_m)), line.length)
        samples.append(shapely.get_coordinates(shapely.line_interpolate_point(line, steps)))
    return HeadCandidates(
        head_xy=heads,
        reach_end_xy=reach_ends,
        map_points_xy=np.concatenate(samples).reshape(-1, 2),
        n_cut_ends=n_cut_ends,
        warnings=tuple(warnings),
    )
