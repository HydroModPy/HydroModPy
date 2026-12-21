"""Stream network extracted from a DEM and canonical hydrographic network helpers.

`network` extracts the drainage network from a conditioned DEM and its D8 pointer in the
order of the geomorphological method: D8 flow accumulation in upstream cells (O'Callaghan and
Mark, 1984), channel initiation above a threshold ``N = A * 1e6 / dx^2`` (area `A` in km2,
pixel side `dx` in m) or a direct cell count, optional pruning of short headwater reaches,
Strahler stream ordering (Strahler, 1957), stream link identification, and vectorization cut
to the watershed. Drainage density is ``D_d = L / A_basin`` in km/km2.

Assumptions and units: square DEM pixels in a projected CRS, lengths in m, areas in km2,
Whitebox D8 bitmask pointer codes (`D8_WBT`). Science comes first; vector storage helpers and
the `[geographic.river_network]` options section follow at the end.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from pathlib import Path
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator

from hydromodpy.errors import ConfigError, TerrainError
from hydromodpy.terrain.dem import Raster, Site
from hydromodpy.terrain.engine import D8_WBT
from hydromodpy.units import Length

SQUARE_METRES_PER_KM2 = 1_000_000.0
METRES_PER_KM = 1_000.0

# Canonical raster keys produced by `network`: five on the full DEM, four clipped to the basin.
ACCUMULATION = "dem_acc_cells"
STREAMS_FULL = "dem_streams_full"
STREAMS_PRUNED_FULL = "dem_streams_pruned_full"
ORDER_FULL = "dem_stream_order_strahler_full"
LINKS_FULL = "dem_stream_link_id_full"
STREAMS = "river_streams"
STREAMS_PRUNED = "river_streams_pruned"
ORDER = "river_stream_order_strahler"
LINKS = "river_stream_link_id"

# Feature stem of each hydrographic network role; stored under `geographic_<stem>`.
FEATURES = {
    "reference": "hydrographic_network_reference",
    "reference_permanent": "hydrographic_network_reference_permanent",
    "generated": "hydrographic_network_generated",
    "simulated_active": "hydrographic_network_simulated_active",
}


# 1. Extraction from the DEM and D8 receivers.


def threshold_cells(options: RiverNetwork, cell: float) -> float:
    """Convert the stream initiation threshold to an upstream cell count.

    Under ``threshold_mode == 'area_km2'``, returns ``threshold_area_km2 * 1e6 / cell^2``
    where `cell` is the DEM pixel side in m. Bounds on positive thresholds are enforced by
    `RiverNetwork`.
    """
    if not cell > 0.0:
        raise TerrainError(
            f"DEM cell size must be positive, got {cell}; check the DEM", code="E1003"
        )
    if options.threshold_mode == "area_km2":
        if options.threshold_area_km2 is None:
            raise ConfigError(
                "set threshold_area_km2 under [geographic.river_network]", code="E102"
            )
        return float(options.threshold_area_km2) * SQUARE_METRES_PER_KM2 / (float(cell) ** 2)
    if options.threshold_cells is None:
        raise ConfigError("set threshold_cells under [geographic.river_network]", code="E102")
    return float(options.threshold_cells)


def active_channel(site: Site) -> Raster | None:
    """The full-extent raster of the river network of a site, positive on the channel.

    The link ids are drawn on the active network, so they come first, then the pruned
    streams, then the raw ones. None when no network was traced from the DEM.
    """
    names = (LINKS_FULL, STREAMS_PRUNED_FULL, STREAMS_FULL)
    return next((site.rasters[name] for name in names if name in site.rasters), None)


def _positive(raster: Raster) -> np.ndarray:
    """Valid, strictly positive values of `raster`."""
    values = np.asarray(raster.values)
    valid = np.isfinite(values)
    if raster.nodata is not None:
        valid &= values != raster.nodata
    return values[(values > 0) & valid]


def network(
    site: Site, options: RiverNetwork, work: Path
) -> tuple[dict[str, Raster], object, dict]:
    """Extract the stream rasters, watershed-clipped lines and summary metrics of `site`.

    Requires `site.conditioned`, `site.pointer` and `site.polygons['watershed']`. Returns
    `(rasters, lines, summary)` with lengths in m, areas in km2 and drainage density in
    km/km2. Returns `({}, None, {'enabled': False})` when `options.enabled` is False.
    """
    if not options.enabled:
        return {}, None, {"enabled": False}
    from hydromodpy.terrain import vectors, whitebox

    watershed = site.polygons.get("watershed")
    if site.conditioned is None or site.pointer is None or watershed is None:
        raise TerrainError(
            "river network needs conditioned DEM, D8 pointer and watershed; delineate the site first",
            code="E1002",
        )
    pointer = replace(site.pointer, crs=site.pointer.crs or site.crs)
    threshold = threshold_cells(options, site.dx)

    def clipped(raster: Raster) -> Raster:
        return vectors.clip_raster(raster, watershed, False)

    rasters: dict[str, Raster] = {}
    accumulation = whitebox.accumulation_of_dem(site.conditioned, work)
    rasters[ACCUMULATION] = accumulation
    streams = whitebox.extract_streams(accumulation, threshold, True, work)
    rasters[STREAMS_FULL] = streams
    rasters[STREAMS] = clipped(streams)
    active = streams
    if options.prune_short_streams:
        active = whitebox.remove_short_streams(
            pointer, streams, float(options.min_stream_length_m), work
        )
        rasters[STREAMS_PRUNED_FULL] = active
        rasters[STREAMS_PRUNED] = clipped(active)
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
    summary = _summary(options, threshold, active, rasters.get(ORDER), lines, watershed)
    return rasters, lines, summary


def _with_attributes(lines):
    """Attach 1-based `FID` and `STRM_VAL` stream-flag columns dropped by polygon clipping.

    `geographic_hydrographic_network_generated` and default hydrography rasterization read
    these two columns.
    """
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


def _summary(
    options: RiverNetwork, threshold: float, active: Raster, order: Raster | None, lines, watershed
) -> dict:
    """Compute scalar geomorphological diagnostics for the extracted stream network."""
    value = (
        options.threshold_area_km2
        if options.threshold_mode == "area_km2"
        else options.threshold_cells
    )
    count = len(lines)
    length_m = 0.0 if count == 0 else float(np.sum(np.asarray(lines.length, dtype=float)))
    area_km2 = abs(float(watershed.area)) / SQUARE_METRES_PER_KM2
    density = 0.0 if area_km2 <= 0.0 else float((length_m / METRES_PER_KM) / area_km2)
    max_order = None
    if order is not None:
        orders = _positive(order)
        max_order = float(np.max(orders)) if orders.size else None
    return {
        "enabled": True,
        "threshold_mode": options.threshold_mode,
        "threshold_value": None if value is None else float(value),
        "threshold_cells": float(threshold),
        "stream_pixel_count": int(_positive(active).size),
        "segment_count": int(count),
        "network_total_length_m": length_m,
        "max_strahler_order": max_order,
        "catchment_area_km2": area_km2,
        "drainage_density_km_per_km2": density,
    }


def d8_receivers(pointer: np.ndarray) -> np.ndarray:
    """Flat receiver index of each cell in a 2-D D8 pointer grid, -1 at pits or domain edges."""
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


# 2. Canonical hydrographic network helpers and storage.


def table_name(role: str) -> str:
    """Storage table name ``geographic_<feature>`` for a hydrographic network role."""
    if role not in FEATURES:
        raise ConfigError(
            f"unknown network role {role!r}; use one of {', '.join(FEATURES)}", code="E101"
        )
    return f"geographic_{FEATURES[role]}"


def network_table(site: Site):
    """Return the generated network table (`FID`, `STRM_VAL`, `geometry`) of `site`, or None."""
    lines = site.network
    if lines is None or len(lines) == 0:
        return None
    if lines.crs is None:
        lines = lines.set_crs(site.crs, allow_override=True)
    return lines[["FID", "STRM_VAL", "geometry"]].reset_index(drop=True)


def network_in_crs(frame, crs):
    """Return `frame` in `crs`, assuming WGS84 (EPSG:4326) if `frame.crs` is unset."""
    if frame.crs is None:
        frame = frame.set_crs("EPSG:4326")
    if str(frame.crs) != str(crs):
        frame = frame.to_crs(crs)
    return frame


def cut_network(network_frame, shape, crs):
    """Clip a line network to `shape` in `crs`, dropping point-only touches on the boundary."""
    import geopandas as gpd

    return gpd.clip(network_in_crs(network_frame, crs), shape, keep_geom_type=True)


def line_parts(geometries: Iterable, refusal: str | None = None) -> list:
    """Flatten iterables of geometries into non-empty `LineString` parts.

    Skips `None` and non-line geometries unless `refusal` is given, in which case non-lines
    raise `TerrainError` (E1003).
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
                f"{refusal}; got {geometry.geom_type}, give line geometries only", code="E1003"
            )
    return lines


def river_trace(network_frame) -> tuple:
    """Extract ordered `LineString` geometries from `network_frame` for river-following meshes."""
    if network_frame is None or len(network_frame) == 0 or network_frame.crs is None:
        return ()
    return tuple(line_parts(network_frame.geometry.tolist()))


# 3. Options section.


class RiverNetwork(BaseModel):
    """[geographic.river_network] stream extraction settings from DEM flow accumulation."""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = Field(False, description="Extract the stream network from the DEM.")
    threshold_mode: Literal["area_km2", "cells"] = Field(
        "area_km2", description="Initiation threshold unit: 'area_km2' or 'cells'."
    )
    threshold_area_km2: float | None = Field(None, gt=0, description="Initiation area, km2.")
    threshold_cells: float | None = Field(None, gt=0, description="Initiation count, cells.")
    prune_short_streams: bool = Field(False, description="Prune short headwater streams.")
    min_stream_length_m: Length = Field(0.0, ge=0, description="Minimum headwater length, m.")
    compute_strahler_order: bool = Field(True, description="Compute Strahler order raster.")
    compute_stream_links: bool = Field(True, description="Compute stream link id raster.")
    all_vertices: bool = Field(False, description="Keep every raster vertex when vectorizing.")

    @model_validator(mode="after")
    def _one_threshold(self) -> RiverNetwork:
        if not self.enabled:
            return self
        if self.threshold_mode == "area_km2":
            if self.threshold_area_km2 is None:
                raise ValueError("HMPY.E102: threshold_mode='area_km2' needs threshold_area_km2")
            if self.threshold_cells is not None:
                raise ValueError("HMPY.E102: omit threshold_cells when threshold_mode='area_km2'")
        else:
            if self.threshold_cells is None:
                raise ValueError("HMPY.E102: threshold_mode='cells' needs threshold_cells")
            if self.threshold_area_km2 is not None:
                raise ValueError("HMPY.E102: omit threshold_area_km2 when threshold_mode='cells'")
        return self
