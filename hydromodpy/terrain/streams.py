"""Stream network extracted from a DEM and canonical hydrographic network helpers.

`network` extracts the drainage network from a conditioned DEM and its D8 pointer in the
order of the geomorphological method: D8 flow accumulation in upstream cells (O'Callaghan and
Mark, 1984), channel initiation above a threshold ``N = A * 1e6 / dx^2`` (area `A` in km2,
pixel side `dx` in m) or a direct cell count, optional pruning of short headwater reaches,
Strahler stream ordering (Strahler, 1957), stream link identification, and vectorization cut
to the watershed. Drainage density is ``D_d = L / A_basin`` in km/km2.

Assumptions and units: square DEM pixels in a projected CRS, lengths in m, areas in km2,
Whitebox D8 bitmask pointer codes (`D8_WBT`). Science comes first; vector storage helpers and
the `[site.streams]` options section follow at the end.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
from pydantic import field_validator

from hydromodpy.errors import ConfigError, TerrainError
from hydromodpy.options import Options, expert, user
from hydromodpy.terrain.dem import Raster, Site
from hydromodpy.terrain.engine import D8_WBT
from hydromodpy.units import Length, kind_of, parse, to_si

# %% constants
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

NETWORK_TABLES = {
    "generated": "stream_network",
    "reference": "stream_network_observed",
    "reference_permanent": "stream_network_observed_permanent",
    "simulated_active": "stream_network_simulated",
}
"""Role of a river network -> its table in a run."""


# 1. Extraction from the DEM and D8 receivers.


# %% the drawn network
def threshold_cells(options: Streams, cell: float) -> float:
    """Convert the stream initiation threshold to an upstream cell count.

    An area threshold `A` is `A / cell^2` cells for a DEM pixel of side `cell` m (the area
    in m2 over the pixel area in m2); a cell-count threshold is itself.

    Parameters
    ----------
    options : Streams
        Threshold of the river network, from `[site.streams]`.
    cell : float
        Side of a DEM pixel, in m. From `Site.dx` or `terrain.delineate._routing_dem`.

    Returns
    -------
    float
        Threshold as a number of upstream cells.

    Raises
    ------
    ConfigError
        When the threshold gives neither an area nor a cell count.
    TerrainError
        When the cell size is not positive.
    """
    if not cell > 0.0:
        raise TerrainError(
            f"DEM cell size must be positive, got {cell}; check the DEM", code="E1003"
        )
    area_m2 = options.threshold_area_m2
    if area_m2 is not None:
        return area_m2 / (float(cell) ** 2)
    count = options.threshold_count
    if count is None:
        raise ConfigError("site.streams.threshold needs an area or a cell count", code="E102")
    return float(count)


def active_channel(site: Site) -> Raster | None:
    """The full-extent raster of the river network of a site, positive on the channel.

    The link ids are drawn on the active network, so they come first, then the pruned
    streams, then the raw ones. None when no network was traced from the DEM.

    Parameters
    ----------
    site : Site
        Site with its terrain rasters.

    Returns
    -------
    Raster | None
        Raster of the active network, or None.
    """
    names = (LINKS_FULL, STREAMS_PRUNED_FULL, STREAMS_FULL)
    return next((site.rasters[name] for name in names if name in site.rasters), None)


def of_order(by_order: Mapping[int, float], order: int) -> float:
    """The value of a Strahler order: its own, else the one of the order below, else the first.

    Parameters
    ----------
    by_order : Mapping[int, float]
        Values by order, one at least, such as `mesh.rivers.by_order`.
    order : int
        Strahler order asked.

    Returns
    -------
    float
        Value of the order.
    """
    return float(by_order[max((n for n in by_order if n <= order), default=min(by_order))])


def _positive(raster: Raster) -> np.ndarray:
    """Valid, strictly positive values of `raster`.

    Parameters
    ----------
    raster : Raster
        Raster to read. Set in `terrain.streams.network`.

    Returns
    -------
    np.ndarray
        1-D array of the valid values above 0.
    """
    values = np.asarray(raster.values)
    valid = np.isfinite(values)
    if raster.nodata is not None:
        valid &= values != raster.nodata
    return values[(values > 0) & valid]


def network(site: Site, options: Streams, work: Path) -> tuple[dict[str, Raster], object, dict]:
    """Extract the stream rasters, watershed-clipped lines and summary metrics of `site`.

    Requires `site.conditioned`, `site.pointer` and `site.polygons['watershed']`. Returns
    `(rasters, lines, summary)` with lengths in m, areas in km2 and drainage density in
    km/km2.

    Parameters
    ----------
    site : Site
        Delineated site with its conditioned DEM, D8 pointer and watershed, from
        `terrain.delineate.build_site`.
    options : Streams
        River network settings, from `[site.streams]`.
    work : Path
        Scratch folder passed to the terrain engine. From `pipeline.site.work_of`.

    Returns
    -------
    rasters : dict[str, Raster]
        Stream, order and link rasters by key, on the full DEM and clipped to the watershed.
    lines : object
        Stream lines clipped to the watershed (GeoDataFrame).
    summary : dict
        Counts, lengths in m, areas in km2 and drainage density in km/km2.

    Raises
    ------
    TerrainError
        When the site lacks the conditioned DEM, the pointer or the watershed.
    """
    from hydromodpy.terrain import numpy_d8, stream_tree, vectors

    watershed = site.polygons.get("watershed")
    if site.conditioned is None or site.pointer is None or watershed is None:
        raise TerrainError(
            "river network needs conditioned DEM, D8 pointer and watershed; delineate the site first",
            code="E1002",
        )
    pointer = replace(site.pointer, crs=site.pointer.crs or site.crs)
    threshold = threshold_cells(options, site.dx)

    def clipped(raster: Raster) -> Raster:
        """Clip a raster to the watershed.

        Parameters
        ----------
        raster : Raster
            Raster on the full DEM.

        Returns
        -------
        Raster
            Raster cut to the box of the watershed, no-data outside the polygon.
        """
        return vectors.clip_raster(raster, watershed, False)

    rasters: dict[str, Raster] = {}
    accumulation = numpy_d8.accumulation(pointer, work, log=False)
    rasters[ACCUMULATION] = accumulation
    streams = numpy_d8.streams(accumulation, threshold, work)
    rasters[STREAMS_FULL] = streams
    rasters[STREAMS] = clipped(streams)
    active = streams
    if options.prune is not None:
        active = stream_tree.remove_short_streams(pointer, streams, float(options.prune))
        rasters[STREAMS_PRUNED_FULL] = active
        rasters[STREAMS_PRUNED] = clipped(active)
    if options.order:
        order = stream_tree.strahler_order(pointer, active)
        rasters[ORDER_FULL] = order
        rasters[ORDER] = clipped(order)
    if options.links:
        links = stream_tree.stream_links(pointer, active)
        rasters[LINKS_FULL] = links
        rasters[LINKS] = clipped(links)
    lines = stream_tree.streams_to_lines(active, pointer, options.all_vertices, clip=watershed)
    lines = _with_attributes(lines)
    summary = _summary(options, threshold, active, rasters.get(ORDER), lines, watershed)
    return rasters, lines, summary


def _with_attributes(lines):
    """Attach 1-based `FID` and `STRM_VAL` stream-flag columns dropped by polygon clipping.

    the table `stream_network` and default hydrography rasterization read
    these two columns.

    Parameters
    ----------
    lines : geopandas.GeoDataFrame
        Stream lines. Set in `terrain.streams.network`.

    Returns
    -------
    geopandas.GeoDataFrame
        The lines with the `FID` and `STRM_VAL` columns.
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
    options: Streams, threshold: float, active: Raster, order: Raster | None, lines, watershed
) -> dict:
    """Compute scalar geomorphological diagnostics for the extracted stream network.

    Parameters
    ----------
    options : Streams
        River network settings, from `[site.streams]`.
    threshold : float
        Initiation threshold, in cells. From `terrain.streams.threshold_cells`.
    active : Raster
        Stream raster of the active network. Set in `terrain.streams.network`.
    order : Raster | None
        Strahler order raster clipped to the watershed, None when not computed. Set in
        `terrain.streams.network`.
    lines : geopandas.GeoDataFrame
        Stream lines clipped to the watershed. Set in `terrain.streams.network`.
    watershed : shapely geometry
        Catchment polygon, in m. Set in `terrain.streams.network`.

    Returns
    -------
    dict
        Scalar diagnostics of the network.
    """
    count = len(lines)
    length_m = 0.0 if count == 0 else float(np.sum(np.asarray(lines.length, dtype=float)))
    area_km2 = abs(float(watershed.area)) / SQUARE_METRES_PER_KM2
    density = 0.0 if area_km2 <= 0.0 else float((length_m / METRES_PER_KM) / area_km2)
    max_order = None
    if order is not None:
        orders = _positive(order)
        max_order = float(np.max(orders)) if orders.size else None
    return {
        "threshold": options.threshold,
        "threshold_cells": float(threshold),
        "stream_pixel_count": int(_positive(active).size),
        "segment_count": int(count),
        "network_total_length_m": length_m,
        "max_strahler_order": max_order,
        "catchment_area_km2": area_km2,
        "drainage_density_km_per_km2": density,
    }


# %% the network of a run
def d8_receivers(pointer: np.ndarray) -> np.ndarray:
    """Flat receiver index of each cell in a 2-D D8 pointer grid, -1 at pits or domain edges.

    Parameters
    ----------
    pointer : np.ndarray
        2-D D8 pointer grid in the Whitebox codes. From `ChannelTree.pointer` or set in
        `terrain.lakes.lake_catchments`.

    Returns
    -------
    np.ndarray
        Flat receiver index of each cell, -1 where there is none.
    """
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
    """The table of a run that holds the river network of a role of `NETWORK_TABLES`.

    Parameters
    ----------
    role : str
        Role of the network, a key of `NETWORK_TABLES`.

    Returns
    -------
    str
        Table name.

    Raises
    ------
    ConfigError
        When the role is unknown.
    """
    if role not in NETWORK_TABLES:
        raise ConfigError(
            f"no river network {role!r}; use one of {', '.join(NETWORK_TABLES)}", code="E101"
        )
    return NETWORK_TABLES[role]


def network_table(site: Site):
    """Return the generated network table (`FID`, `STRM_VAL`, `geometry`) of `site`, or None.

    Parameters
    ----------
    site : Site
        Site whose network was traced. From `Prepared.site`.

    Returns
    -------
    geopandas.GeoDataFrame
        The network table, or None without lines.
    """
    lines = site.network
    if lines is None or len(lines) == 0:
        return None
    if lines.crs is None:
        lines = lines.set_crs(site.crs, allow_override=True)
    return lines[["FID", "STRM_VAL", "geometry"]].reset_index(drop=True)


def network_in_crs(frame, crs):
    """Return `frame` in `crs`, assuming WGS84 (EPSG:4326) if `frame.crs` is unset.

    Parameters
    ----------
    frame : geopandas.GeoDataFrame
        Geometries to reproject.
    crs : str or pyproj.CRS
        Target CRS.

    Returns
    -------
    geopandas.GeoDataFrame
        The frame in the target CRS.
    """
    if frame.crs is None:
        frame = frame.set_crs("EPSG:4326")
    if str(frame.crs) != str(crs):
        frame = frame.to_crs(crs)
    return frame


def cut_network(network_frame, shape, crs):
    """Clip a line network to `shape` in `crs`, dropping point-only touches on the boundary.

    Parameters
    ----------
    network_frame : geopandas.GeoDataFrame
        Lines of the network. Set in `data.hydrography.merge_networks` or
        `runs.network.prepare_network`.
    shape : shapely geometry
        Polygon to clip to, in `crs`. From `NetworkGround.catchment` or `data.hydrography.shape_of`.
    crs : str or pyproj.CRS
        CRS of the polygon and of the result. From `NetworkGround.grid` or
        `data.hydrography.shape_of`.

    Returns
    -------
    geopandas.GeoDataFrame
        Clipped lines.
    """
    import geopandas as gpd

    return gpd.clip(network_in_crs(network_frame, crs), shape, keep_geom_type=True)


def line_parts(geometries: Iterable, refusal: str | None = None) -> list:
    """Flatten iterables of geometries into non-empty `LineString` parts.

    Skips `None` and non-line geometries unless `refusal` is given, in which case non-lines
    raise `TerrainError` (E1003).

    Parameters
    ----------
    geometries : Iterable
        Geometries to flatten.
    refusal : str | None, optional
        Start of the message raised on a non-line geometry, None to skip it.

    Returns
    -------
    list
        Non-empty `LineString` parts.

    Raises
    ------
    TerrainError
        When a geometry is not a line and `refusal` is given.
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
    """Extract ordered `LineString` geometries from `network_frame` for river-following meshes.

    Parameters
    ----------
    network_frame : geopandas.GeoDataFrame
        Lines of the network, or None. From `Site.network`.

    Returns
    -------
    tuple
        `LineString` parts, empty without lines or CRS.
    """
    if network_frame is None or len(network_frame) == 0 or network_frame.crs is None:
        return ()
    return tuple(line_parts(network_frame.geometry.tolist()))


# 3. Options section.


# %% options
class Streams(Options):
    """[site.streams] the river network drawn from the DEM by flow accumulation."""

    threshold: float | str = user(
        description="Where a river starts: the area that drains to the cell, or a number of "
        "cells that drain to it. A smaller value draws a denser network.",
        examples=["0.5 km2", "500 cells"],
    )
    prune: Length | None = expert(
        None,
        ge=0,
        unset="every reach kept",
        description="Reaches shorter than this are removed.",
        examples=["200 m"],
    )
    order: bool = expert(True, description="Compute the Strahler order raster.")
    links: bool = expert(True, description="Compute the raster that numbers the river links.")
    all_vertices: bool = expert(
        False,
        description="Keep a vertex at every raster cell of the river lines, instead of the "
        "bends only.",
    )

    @field_validator("threshold", mode="before")
    @classmethod
    def _threshold_with_a_unit(cls, value: Any) -> Any:
        """Keep the threshold as a text with its unit; a bare number has none."""
        if not isinstance(value, str):
            raise ValueError(
                'site.streams.threshold needs its unit, for example "0.5 km2" or "500 cells"'
            )
        number, unit = parse(value)
        text = unit.strip().lower()
        if text in ("cell", "cells"):
            if number <= 0.0:
                raise ValueError("site.streams.threshold must be > 0")
            return f"{number!r} cells"
        if text and kind_of(text) == "area":
            if float(to_si(number, text, "area")) <= 0.0:
                raise ValueError("site.streams.threshold must be > 0")
            return value.strip()
        raise ValueError(f'site.streams.threshold {value!r}: write "0.5 km2" or "500 cells"')

    @property
    def threshold_area_m2(self) -> float | None:
        """The threshold as a contributing area in m2, None for a cell count."""
        number, unit = parse(str(self.threshold))
        if unit.strip().lower() in ("cell", "cells"):
            return None
        return float(to_si(number, unit, "area"))

    @property
    def threshold_count(self) -> float | None:
        """The threshold as an upstream cell count, None for an area."""
        number, unit = parse(str(self.threshold))
        return float(number) if unit.strip().lower() in ("cell", "cells") else None
