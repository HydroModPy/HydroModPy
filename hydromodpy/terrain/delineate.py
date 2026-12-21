"""Build the site of a model from a DEM, in the order the terrain is worked.

The chain runs: crop and aggregate the DEM to the resolution asked, condition it
(fill, breach or capped breach), point every cell downhill (D8, O'Callaghan and
Mark 1984), accumulate the cells upstream of each one, snap the outlet and take
its basin, buffer the domain and crop the rasters to it. Elevations and distances
in m, areas in m2, accumulations in cells or m2. The capped breach follows
Lindsay 2016 (least-cost breach within a depth and a length); the priority-flood
fill of the numpy engine follows Wang and Liu 2006.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, replace
from pathlib import Path

import numpy as np

from hydromodpy.errors import ConfigError, DataError, NotFoundError, TerrainError
from hydromodpy.terrain import products, vectors
from hydromodpy.terrain.dem import DEM_NODATA, Raster, Site, synthetic_site
from hydromodpy.terrain.engine import Engine
from hydromodpy.terrain.site import (
    SQRT_AREA_FORM,
    CappedBreach,
    GeographicOptions,
    OutletCatchment,
    PolygonCatchment,
)
from hydromodpy.units import read_si

RESOLUTION_TOLERANCE = 1.0e-6  # relative gap under which dem_resolution is the DEM pixel
MIN_RESOLUTION, MAX_RESOLUTION = 1.0, 250.0  # m, the routed DEM contract
MIN_ELEVATION, MAX_ELEVATION = -500.0, 9000.0  # m, the DEM contract
BUFFER_QUAD_SEGS = 16  # segments per quarter circle of a buffer
DOMAIN_EDGE_MARGIN = 500.0  # m kept around the box of a polygon cut from a DEM
MOVE_THRESHOLD_M = 0.01  # below this a move is rounding, not a breach
BRACKET_MAX_STEPS = 10  # attempts to grow the root bracket before giving up
BRACKET_GROWTH = 1.01  # 1 % per step, the root sits within a few % of the disk bound
DISTANCE_XTOL_M = 0.01  # brentq tolerance on the buffer distance, 1 cm: far under a DEM cell
CLIPS = (
    ("watershed_box_buff", "box"),
    ("watershed_buff", "buffered"),
    ("watershed", "watershed"),
)  # the clipped rasters and the polygon each one is cut with


# -- the DEM as given: contract, crop, aggregation -------------------------------------------


def valid_cells(raster: Raster) -> np.ndarray:
    """The cells that hold a value: finite and not the no-data value."""
    valid = np.isfinite(raster.values)
    if raster.nodata is not None:
        valid &= raster.values != raster.nodata
    return valid


def check_dem(dem: Raster, resolution: float, outlet: tuple[float, float] | None) -> None:
    """Refuse a DEM the routing cannot use (E201): a projected CRS in metres, square
    pixels, a resolution and elevations in range, an outlet on a data cell."""
    from rasterio.crs import CRS
    from rasterio.transform import Affine, rowcol

    failures: list[str] = []
    a, b, _, d, e, _ = dem.transform
    if not dem.crs:
        failures.append("the DEM declares no CRS")
    else:
        crs = CRS.from_user_input(dem.crs)
        if not (crs.is_projected and crs.linear_units_factor[1] == 1.0):
            failures.append(f"the DEM CRS {dem.crs!r} is not projected in metres")
        if b != 0.0 or d != 0.0:
            failures.append("the DEM grid is rotated")
        dx, dy = abs(a), abs(e)
        if max(dx, dy) > 0.0 and abs(dx - dy) > 0.01 * max(dx, dy):
            failures.append(f"the DEM pixels are not square, {dx:g} m by {dy:g} m")
    if not MIN_RESOLUTION <= resolution <= MAX_RESOLUTION:
        failures.append(
            f"the resolution {resolution:g} m is outside [{MIN_RESOLUTION}, {MAX_RESOLUTION}] m"
        )
    valid = valid_cells(dem)
    if valid.any():
        low, high = float(dem.values[valid].min()), float(dem.values[valid].max())
        if low < MIN_ELEVATION or high > MAX_ELEVATION:
            hint = " Declare sentinels such as -9999 as nodata." if dem.nodata is None else ""
            failures.append(
                f"the elevation range [{low:.1f}, {high:.1f}] m is outside [{MIN_ELEVATION}, {MAX_ELEVATION}] m.{hint}"
            )
    if outlet is not None:
        row, col = rowcol(Affine(*dem.transform), *outlet)
        rows, cols = dem.shape
        if not (0 <= row < rows and 0 <= col < cols):
            failures.append(f"the outlet {outlet} falls outside the raster ({cols} x {rows} cells)")
        elif not valid[row, col]:
            failures.append(f"the outlet {outlet} falls on a cell that holds no value")
    if failures:
        raise DataError(
            "DEM contract violated: "
            + "; ".join(failures)
            + ". Give a projected DEM in metres, square pixels, in-range elevations, an outlet on a data cell",
            code="E201",
        )


def crop(
    dem: Raster, bbox: tuple[float, float, float, float], bbox_crs: str | None, within: bool
) -> Raster:
    """The DEM cut to a rectangle, edges moved out to whole pixels. `within` cuts a
    working box back to the DEM; a rectangle past the DEM is refused.
    """
    from rasterio.crs import CRS
    from rasterio.transform import Affine
    from rasterio.warp import transform_bounds

    xmin, ymin, xmax, ymax = bbox
    if bbox_crs and dem.crs and CRS.from_user_input(dem.crs) != CRS.from_user_input(bbox_crs):
        xmin, ymin, xmax, ymax = transform_bounds(bbox_crs, dem.crs, xmin, ymin, xmax, ymax)
    a, _, c, _, e, f = dem.transform
    rows, cols = dem.shape
    col0 = math.floor((xmin - c) / a + 1e-9)
    col1 = math.ceil((xmax - c) / a - 1e-9)
    row0 = math.floor((f - ymax) / -e + 1e-9)
    row1 = math.ceil((f - ymin) / -e - 1e-9)
    if within:
        col0, row0, col1, row1 = max(col0, 0), max(row0, 0), min(col1, cols), min(row1, rows)
        if (col0, row0, col1, row1) == (0, 0, cols, rows):
            return dem
    if col0 < 0 or row0 < 0 or col1 > cols or row1 > rows or col1 <= col0 or row1 <= row0:
        left, bottom, right, top = dem.bounds
        raise TerrainError(
            f"geographic.catchment: the rectangle ({xmin:.0f}, {ymin:.0f}, {xmax:.0f}, {ymax:.0f}) "
            f"reaches past the DEM, which covers ({left:.0f}, {bottom:.0f}, {right:.0f}, {top:.0f}). "
            "Give a rectangle inside the DEM, or a larger DEM",
            code="E1003",
        )
    moved = tuple(Affine(*dem.transform) @ Affine.translation(col0, row0))[:6]
    return Raster(dem.values[row0:row1, col0:col1].copy(), moved, dem.crs, dem.nodata)


def aggregate(dem: Raster, resolution: float) -> Raster:
    """The DEM aggregated to a coarser cell of `resolution` m: each coarse cell the mean
    of the fine pixels it covers, no-data pixels left out (average resampling), the grid
    aligned on the upper-left corner. Float64 with NaN on no-data.
    """
    from rasterio.enums import Resampling
    from rasterio.transform import Affine, from_origin
    from rasterio.warp import reproject

    native = max(abs(dem.transform[0]), abs(dem.transform[4]))
    if resolution < native * (1.0 - RESOLUTION_TOLERANCE):
        raise TerrainError(
            f"dem_resolution = {resolution:g} m is finer than the {native:g} m pixel of the DEM. "
            "Give a cell size at least the DEM's own, or a finer DEM",
            code="E1003",
        )
    nodata = DEM_NODATA if dem.nodata is None else float(dem.nodata)
    rows, cols = dem.shape
    moved = from_origin(dem.transform[2], dem.transform[5], resolution, resolution)
    height = math.ceil(rows * abs(dem.transform[4]) / resolution)
    width = math.ceil(cols * abs(dem.transform[0]) / resolution)
    source = np.where(valid_cells(dem), dem.values.astype(np.float64), nodata)
    destination = np.full((height, width), nodata, dtype=np.float64)
    reproject(
        source=source,
        destination=destination,
        src_transform=Affine(*dem.transform),
        src_crs=dem.crs,
        dst_transform=moved,
        dst_crs=dem.crs,
        src_nodata=nodata,
        dst_nodata=nodata,
        resampling=Resampling.average,
    )
    destination[destination == nodata] = np.nan
    return Raster(destination, tuple(moved)[:6], dem.crs, nodata)


def undrained_cells(dem: Raster) -> tuple[int, int]:
    """Cells with no strictly lower neighbour, and the strict pits among them."""
    valid = valid_cells(dem)
    z = np.where(valid, dem.values.astype(np.float64), -np.inf)
    padded = np.pad(z, 1, constant_values=-np.inf)
    rows, cols = z.shape
    lowest = np.full(z.shape, np.inf)
    for dr in (-1, 0, 1):
        for dc in (-1, 0, 1):
            if dr or dc:
                lowest = np.minimum(lowest, padded[1 + dr : 1 + dr + rows, 1 + dc : 1 + dc + cols])
    values = dem.values.astype(np.float64)
    return int((valid & (lowest >= values)).sum()), int((valid & (lowest > values)).sum())


# -- the flow chain: condition, point downhill, accumulate ------------------------------------


def capped_breach_report(
    before: Raster, after: Raster, max_depth: float, max_distance: float
) -> dict[str, float | int]:
    """What a capped breach did, measured from the DEM before and after."""
    a = before.values.astype(np.float64)
    b = after.values.astype(np.float64)
    valid = np.isfinite(a) & np.isfinite(b)
    if before.nodata is not None:
        valid &= a != before.nodata
    if after.nodata is not None:
        valid &= b != after.nodata
    diff = np.where(valid, b - a, 0.0)
    cell = max(abs(before.transform[0]), abs(before.transform[4]))
    return {
        "cells_lowered": int(np.count_nonzero(diff < -MOVE_THRESHOLD_M)),
        "cells_raised": int(np.count_nonzero(diff > MOVE_THRESHOLD_M)),
        "max_lowering_m": float(max(0.0, -diff.min())) if diff.size else 0.0,
        "max_raise_m": float(max(0.0, diff.max())) if diff.size else 0.0,
        "max_dist_cells": max(1, math.ceil(round(max_distance / cell, 9))),
        "max_cost_m": float(max_depth),
        "move_threshold_m": MOVE_THRESHOLD_M,
    }


def _flow_of(
    dem: Raster, options: GeographicOptions, engine: Engine, work: Path, dem_state: str
) -> tuple[Raster, Raster, Raster, dict[str, str]]:
    """Condition the DEM, then point it downhill and accumulate: the conditioned DEM,
    the D8 pointer, the ln accumulation and the breach record."""
    record: dict[str, str] = {}
    if dem_state == "conditioned":
        conditioned = dem
    else:
        limits: dict[str, float] = {}
        if options.dem_correc_type == "capped_breach":
            capped = options.capped_breach or CappedBreach()
            limits = {"max_depth": capped.max_depth, "max_distance": capped.max_distance}
        conditioned = engine.condition(dem, options.dem_correc_type, work, **limits)
        if limits:
            report = capped_breach_report(dem, conditioned, **limits)
            record = {f"capped_breach_realised_{k}": str(v) for k, v in report.items()}
    pointer = engine.d8_pointer(conditioned, work)
    return conditioned, pointer, engine.accumulation(pointer, work), record


def _flow(
    dem: Raster,
    options: GeographicOptions,
    engine: Engine,
    work: Path,
    dem_state: str,
    store: Path | None = None,
) -> tuple[Raster, Raster, Raster, dict[str, str]]:
    """The flow chain, read from the product store when the same DEM was routed before."""
    if store is None:
        return _flow_of(dem, options, engine, work, dem_state)
    capped = (
        options.capped_breach or CappedBreach()
        if options.dem_correc_type == "capped_breach"
        else None
    )
    # the key hashes the routed DEM and everything that conditions it
    key = products.product_key(
        "terrain",
        {
            "dem": hashlib.sha256(np.ascontiguousarray(dem.values).tobytes()).hexdigest(),
            "schema": products.TERRAIN_SCHEMA,
            "dtype": str(dem.values.dtype),
            "shape": list(dem.values.shape),
            "transform": list(dem.transform),
            "crs": str(dem.crs),
            "nodata": dem.nodata,
            "state": dem_state,
            "method": options.dem_correc_type,
            "limits": capped.model_dump() if capped is not None else None,
            "engine": options.terrain_engine,
        },
    )
    found = products.get_terrain(store, key)
    if found is not None:
        return (*found, products.get_record(store, key))
    conditioned, pointer, accumulation, record = _flow_of(dem, options, engine, work, dem_state)
    products.put_terrain(
        store, key, options.dem_correc_type, conditioned, pointer, accumulation, record
    )
    return conditioned, pointer, accumulation, record


# -- the outlet and its basin -----------------------------------------------------------------


def stream_threshold_cells(options: GeographicOptions, resolution: float) -> float:
    """The stream threshold of the Jenson snap, in cells."""
    network = options.river_network
    if network.threshold_mode == "area_km2":
        return float(network.threshold_area_km2) * 1_000_000.0 / (resolution * resolution)
    return float(network.threshold_cells)


def _snap_and_delineate(
    catch: OutletCatchment,
    options: GeographicOptions,
    engine: Engine,
    pointer: Raster,
    resolution: float,
    work: Path,
) -> tuple[tuple[float, float], np.ndarray]:
    """Snap the outlet inside its window, then the mask of the cells that drain to it."""
    xy = (float(catch.x_outlet), float(catch.y_outlet))
    # The snap window ranks the raw counts: the log ranks the same, and the counts keep
    # neighbours apart that the float32 log rounds together.
    ranked = engine.accumulation(pointer, work, log=False)
    streams = (
        engine.streams(ranked, stream_threshold_cells(options, resolution), work)
        if catch.snap_method == "jenson"
        else None
    )
    try:
        return engine.delineate(pointer, ranked, xy, float(catch.snap_dist), work, streams)
    except TerrainError as error:
        hint = (
            " or lower the threshold of geographic.river_network, which draws the stream "
            "network the outlet snaps onto"
            if streams is not None
            else ""
        )
        raise type(error)(
            f"{error.message}. Check geographic.catchment.x_outlet and y_outlet, increase "
            f"geographic.catchment.snap_dist{hint}, or verify the DEM covers the outlet",
            code=error.code,
        ) from error


@dataclass(frozen=True)
class SubBasin:
    """The catchment of one named outlet inside the site."""

    name: str
    outlet: tuple[float, float]  # the snapped outlet
    polygon: object  # the basin, on the pixel edges
    contour: object  # the outline of the basin, as a line
    dem: Raster  # the buffered DEM of the site, clipped to the basin


def sub_basins(
    site: Site,
    outlets: dict[str, tuple[float, float]],
    snap_dist: float,
    engine: Engine,
    work: Path,
) -> list[SubBasin]:
    """The catchment of each named outlet, on the routing of the site.

    `snap_dist` is the side in m of the square snap window each outlet moves in.
    """
    ranked = engine.accumulation(site.pointer, work, log=False)
    found = []
    for name, xy in outlets.items():
        snapped, mask = engine.delineate(site.pointer, ranked, xy, float(snap_dist), work)
        polygon = outline_of(mask, site.pointer.transform)
        clipped = vectors.clip_raster(site.rasters["watershed_buff_dem"], polygon, True)
        found.append(SubBasin(name, snapped, polygon, polygon.boundary, clipped))
    return found


# -- the domain polygons and the buffer -------------------------------------------------------


def clockwise(geometry: object) -> object:
    """A polygon with its exterior clockwise and its holes anticlockwise."""
    from shapely.geometry import MultiPolygon
    from shapely.geometry.polygon import orient

    if geometry.geom_type == "MultiPolygon":  # type: ignore[attr-defined]
        return MultiPolygon([orient(part, sign=-1.0) for part in geometry.geoms])  # type: ignore[attr-defined]
    return orient(geometry, sign=-1.0)  # type: ignore[arg-type]


def outline_of(mask: np.ndarray, transform: tuple[float, ...]) -> object:
    """The polygon of the True cells of a mask, pixel edges, holes kept."""
    from rasterio import features
    from rasterio.transform import Affine
    from shapely.geometry import shape
    from shapely.ops import unary_union

    parts = features.shapes(mask.astype(np.uint8), mask=mask, transform=Affine(*transform))
    return clockwise(unary_union([shape(geometry) for geometry, _ in parts]))


def raw_buffer_distance(outline: object, buff_area: str | float) -> float:
    """Buffer distance in m before snapping to the grid.

    "10%" asks for an area increase of 10 %, "150.0 m" is a distance, and "10% of
    sqrt(area)" or a bare number p give d = p/100 * sqrt(A [km2]) km, rounded to 1 m.
    """
    if isinstance(buff_area, str) and not (form := SQRT_AREA_FORM.match(buff_area)):
        if buff_area.strip().endswith("%"):
            raw = _distance_for_area_increase(outline, float(buff_area.strip()[:-1]) / 100.0)
        else:
            raw = read_si(buff_area, "length")
    else:
        percent = float(form.group(1)) if isinstance(buff_area, str) else float(buff_area)
        area_km2 = float(outline.area) / 1e6  # type: ignore[attr-defined]
        raw = float(int(round(math.sqrt(area_km2) * percent / 100.0 * 1000.0)))
    if not raw > 0.0:
        raise TerrainError(
            f"buff_area {buff_area!r} gives a distance of {raw} m. Use a positive one", code="E1003"
        )
    return raw


def buffer_distance(outline: object, buff_area: str | float, resolution: float) -> float:
    """Buffer distance in m, on a multiple of the DEM resolution (at least one cell)."""
    raw = raw_buffer_distance(outline, buff_area)
    lower = math.floor(raw / resolution) * resolution
    upper = math.ceil(raw / resolution) * resolution
    nearest = lower if abs(lower - raw) <= abs(upper - raw) else upper  # a tie goes down
    return max(nearest, resolution)


def _distance_for_area_increase(outline: object, fraction: float) -> float:
    """Distance whose buffer covers (1 + fraction) times the area of the outline."""
    from scipy.optimize import brentq

    area = float(outline.area)  # type: ignore[attr-defined]
    if not area > 0.0 or not fraction > 0.0:
        raise TerrainError("an area increase needs an area and a share above 0", code="E1003")

    def excess(distance: float) -> float:
        buffered = outline.buffer(distance, quad_segs=BUFFER_QUAD_SEGS)  # type: ignore[attr-defined]
        return float(buffered.area) / area - 1.0 - fraction

    # The disk is the worst case of the Brunn-Minkowski bound, so this brackets the root.
    upper = math.sqrt((1.0 + fraction) * area / math.pi) - math.sqrt(area / math.pi)
    for _ in range(BRACKET_MAX_STEPS):
        if excess(upper) >= 0.0:
            return float(brentq(excess, 0.0, upper, xtol=DISTANCE_XTOL_M))
        upper *= BRACKET_GROWTH
    raise TerrainError("no buffer distance gives the area increase asked for", code="E1002")


def polygon_catchment(catch: PolygonCatchment, crs: str | None) -> tuple[object, float]:
    """The union and the area in m2 of the rows of a polygon file, in the CRS of the project."""
    import geopandas as gpd

    frame = gpd.read_file(catch.polyg_shp_path)
    frame = frame.loc[:, ~frame.columns.duplicated()]
    if frame.empty:
        raise TerrainError("the watershed polygon file holds no polygon", code="E1003")
    if crs is not None and frame.crs is not None:
        x0, y0, x1, y1 = frame.total_bounds
        looks_geographic = -180 <= x0 and x1 <= 180 and -90 <= y0 and y1 <= 90
        if frame.crs.is_geographic and not looks_geographic:
            frame = frame.set_crs(crs, allow_override=True)  # metres written without their CRS
        else:
            from pyproj import CRS

            a, b = CRS.from_user_input(frame.crs.to_string()), CRS.from_user_input(crs)
            if not (a.equals(b, ignore_axis_order=True) or a.to_epsg() == b.to_epsg()):
                frame = frame.to_crs(crs)  # the polygon is in another projected CRS
    if frame.crs is not None and frame.crs.is_geographic:
        raise TerrainError("the watershed polygon is in a geographic CRS (degrees)", code="E1003")
    geometries = [clockwise(g) for g in frame.geometry]
    shed = geometries[0] if len(geometries) == 1 else clockwise(frame.geometry.union_all())
    area = float(np.abs(frame.geometry.area.sum()))
    if not area > 0.0:
        raise TerrainError("the watershed polygon has no area", code="E1003")
    return shed, area


def _footprint(dem: Raster) -> object:
    """The polygon of the valid cells of the DEM, pixel edges."""
    if not valid_cells(dem).any():
        raise TerrainError("the DEM holds no valid cell. Give a DEM with elevations", code="E1002")
    return outline_of(valid_cells(dem), dem.transform)


# -- the clipped rasters -----------------------------------------------------------------------


def cut(source: Raster, window_of: object, inside: object, nodata: float | None) -> Raster:
    """The cells of `source` whose centre lies in the box of `window_of`, the others set
    to no-data. The cut keeps the grid and the dtype of the source.
    """
    from rasterio.features import geometry_mask
    from rasterio.transform import Affine

    a, b, c, d, e, f = source.transform
    if b != 0.0 or d != 0.0 or e >= 0.0:
        raise TerrainError("domain rasters must be north-up, without rotation", code="E1003")
    xmin, ymin, xmax, ymax = window_of.bounds  # type: ignore[attr-defined]
    rows, cols = source.shape
    col0 = max(int(np.ceil((xmin - c) / a - 0.5)), 0)
    col1 = min(int(np.floor((xmax - c) / a - 0.5)), cols - 1)
    row0 = max(int(np.ceil((f - ymax) / -e - 0.5)), 0)
    row1 = min(int(np.floor((f - ymin) / -e - 0.5)), rows - 1)
    if col1 < col0 or row1 < row0:
        raise TerrainError(
            f"the polygon box {window_of.bounds} holds no cell centre of the raster",  # type: ignore[attr-defined]
            code="E1003",
        )
    values = source.values[row0 : row1 + 1, col0 : col1 + 1]
    moved = tuple(Affine(*source.transform) @ Affine.translation(col0, row0))[:6]
    out_nodata = (
        nodata
        if nodata is not None
        else (source.nodata if source.nodata is not None else DEM_NODATA)
    )
    keep = geometry_mask([inside], out_shape=values.shape, transform=Affine(*moved), invert=True)
    keep &= valid_cells(Raster(values, moved, source.crs, source.nodata))
    return Raster(
        np.where(keep, values, out_nodata).astype(values.dtype), moved, source.crs, out_nodata
    )


def clip_rasters(
    dem: Raster,
    conditioned: Raster,
    pointer: Raster,
    polygons: dict[str, object],
) -> dict[str, Raster]:
    """The DEM, the conditioned DEM and the pointer, each clipped by the box, the buffer
    and the watershed polygon. The DEM clips keep the box of the domain as their window.
    """
    box = polygons["watershed_box_buff"]
    buffered, watershed = polygons["watershed_buff"], polygons["watershed"]
    out: dict[str, Raster] = {}
    for (name, _), polygon in zip(CLIPS, (box, buffered, watershed), strict=True):
        out[f"{name}_dem"] = cut(dem, box, polygon, DEM_NODATA)
        for source, kind in ((conditioned, "fill"), (pointer, "direc")):
            out[f"{name}_{kind}"] = cut(source, polygon, polygon, None)
    return out


# -- the site -----------------------------------------------------------------------------------


def _routing_dem(catch: object, dem: Raster, crs: str) -> tuple[Raster, float]:
    """The DEM the terrain chain routes: cropped to the rectangle or to the box of the polygon,
    then aggregated if the catchment asks for it. Its resolution comes with it."""
    resolution = abs(dem.transform[0])
    routed = dem
    if catch.kind == "bbox":  # type: ignore[attr-defined]
        box_xy = (catch.xmin, catch.ymin, catch.xmax, catch.ymax)  # type: ignore[attr-defined]
        routed = crop(dem, box_xy, crs, within=False)
    elif catch.kind == "from_polyg_shp":  # type: ignore[attr-defined]
        import geopandas as gpd

        path = catch.polyg_shp_path  # type: ignore[attr-defined]
        if not path.exists():
            raise NotFoundError(
                f"geographic.catchment.polyg_shp_path {path} is not a file", code="E211"
            )
        polygon = gpd.read_file(path)
        if polygon.crs is not None:
            polygon = polygon.to_crs(dem.crs)
        union = polygon.geometry.union_all()
        margin = DOMAIN_EDGE_MARGIN + raw_buffer_distance(union, catch.buff_area)  # type: ignore[attr-defined]
        x0, y0, x1, y1 = (float(v) for v in union.bounds)
        routed = crop(dem, (x0 - margin, y0 - margin, x1 + margin, y1 + margin), None, within=True)
    target = catch.dem_resolution  # type: ignore[attr-defined]
    if target is not None and abs(target - resolution) > RESOLUTION_TOLERANCE * resolution:
        return aggregate(routed, float(target)), float(target)
    return routed, resolution


def _metadata(
    options: GeographicOptions,
    crs: str,
    epsg: int | None,
    area_km2: float,
    resolution: float,
    shapes: tuple[int, int],
    snapped: tuple[float, float] | None,
    undrained: tuple[int, int] | None,
    record: dict[str, str],
) -> dict[str, str]:
    """What the geographic step stores, every value as a text."""
    catch = options.catchment
    meta: dict[str, object] = {
        "crs_proj": crs,
        "epsg": epsg,
        "catch_area": area_km2,
        "dem_res": resolution,
    }
    if isinstance(catch, OutletCatchment):
        x, y = float(catch.x_outlet), float(catch.y_outlet)
        meta |= {"x_outlet": x, "y_outlet": y}
        if snapped is not None:
            meta |= {
                "x_outlet_snapped": snapped[0],
                "y_outlet_snapped": snapped[1],
                "outlet_snap_distance_m": math.hypot(snapped[0] - x, snapped[1] - y),
            }
    meta |= {"catch_def": catch.kind, "dem_correc_type": options.dem_correc_type}
    if undrained is not None:
        meta |= {"dem_cells_without_descent": undrained[0], "dem_strict_pits": undrained[1]}
    if options.dem_correc_type == "capped_breach":
        capped = options.capped_breach or CappedBreach()
        meta |= {
            "capped_breach_max_depth_m": capped.max_depth,
            "capped_breach_max_distance_m": capped.max_distance,
        }
    out = {key: str(value) for key, value in meta.items() if value is not None}
    return out | record | {"nrow": str(shapes[0]), "ncol": str(shapes[1])}


def synthetic_domain(options: GeographicOptions) -> Site:
    """The synthetic site with its polygons, rasters and metadata."""
    from shapely.geometry import box

    site = synthetic_site(options.synthetic)
    grid = options.synthetic.grid
    rows, cols = site.shape
    square = clockwise(box(grid.xmin, grid.ymin, grid.xmin + grid.length_x, site.ymax))
    # The stored raster files are float32, half the disk of a float64 GeoTIFF; the site
    # of the run keeps its DEM in float64 (`site.dem`).
    rasters = {
        name: Raster(site.dem.astype(np.float32), site.transform, site.crs, float(grid.nodata))
        for name in ("watershed_dem", "watershed_buff_dem", "watershed_box_buff_dem")
    }
    # The outline of a grid-aligned rectangle runs along the cell edges, where a
    # rasterizer's answer is arbitrary, so the contour is drawn on the cells whose north
    # or west edge lies on it: the first row and the first column.
    burned = np.zeros((rows, cols), dtype=np.float32)
    burned[0, :] = 1.0
    burned[:, 0] = 1.0
    rasters["watershed_contour"] = Raster(burned, site.transform, site.crs, 0.0)
    polygons = {
        name: square
        for name in ("watershed", "watershed_buff", "watershed_box", "watershed_box_buff")
    }
    polygons["watershed_contour"] = box(
        grid.xmin, grid.ymin, grid.xmin + grid.length_x, site.ymax
    ).boundary
    meta = {
        "crs_proj": str(site.crs),
        "catch_area": str(float(rows * cols * site.dx * site.dy / 1_000_000.0)),
        "dem_res": str(float(site.dx)),
        "catch_def": "synthetic",
        "nrow": str(rows),
        "ncol": str(cols),
    }
    return replace(site, polygons=polygons, rasters=rasters, metadata=meta)


def build_site(
    options: GeographicOptions,
    dem: Raster | None,
    engine: Engine,
    work: Path,
    dem_state: str = "raw",
    store: Path | None = None,
) -> Site:
    """The site of the model: a synthetic rectangle, or the domain cut from the DEM.

    One chain, end to end: the DEM is cropped and aggregated to the resolution asked,
    conditioned, pointed downhill and accumulated, the outlet is snapped and its
    basin taken, the domain is buffered and the rasters are cropped to it.
    """
    if options.source_mode == "synthetic":
        return synthetic_domain(options)
    if dem is None:
        raise ConfigError("[geographic] source_mode = 'standard' needs a DEM", code="E102")
    if dem_state not in ("raw", "conditioned"):
        raise TerrainError(f"dem_state {dem_state!r} is not raw or conditioned", code="E1003")
    from rasterio.crs import CRS
    from shapely.geometry import box

    catch = options.catchment
    epsg = CRS.from_user_input(dem.crs).to_epsg() if dem.crs else None
    crs = options.crs_project or dem.crs
    routed, resolution = _routing_dem(catch, dem, crs)
    outlet = (catch.x_outlet, catch.y_outlet) if catch.kind == "from_outlet_coord" else None
    check_dem(routed, resolution, outlet)
    conditioned, pointer, accumulation, record = _flow(
        routed, options, engine, work, dem_state, store
    )
    undrained = undrained_cells(conditioned) if dem_state == "conditioned" else None
    snapped = None
    if catch.kind in ("dem", "bbox"):
        footprint = _footprint(routed)
        square = clockwise(box(*routed.bounds))
        polygons = {
            "watershed": footprint,
            "watershed_buff": footprint,
            "watershed_box": square,
            "watershed_box_buff": square,
        }
        outline, area = square, float(footprint.area)
    else:
        if catch.kind == "from_outlet_coord":
            snapped, mask = _snap_and_delineate(catch, options, engine, pointer, resolution, work)
            shed = outline_of(mask, pointer.transform)
            area = float(abs(shed.area))
        else:
            shed, area = polygon_catchment(catch, crs)
        distance = buffer_distance(shed, catch.buff_area, resolution)
        corners = box(*shed.bounds)
        polygons = {
            "watershed": shed,
            "watershed_buff": clockwise(shed.buffer(distance, quad_segs=BUFFER_QUAD_SEGS)),
            "watershed_box": clockwise(corners),
            "watershed_box_buff": clockwise(corners.buffer(distance).envelope),
        }
        outline = shed
    lines = vectors.polygon_to_lines(polygons["watershed"], crs)
    geometries = list(lines.geometry)
    from shapely.geometry import MultiLineString

    contour = (
        geometries[0]
        if len(geometries) == 1
        else MultiLineString([part for g in geometries for part in getattr(g, "geoms", [g])])
    )
    polygons["watershed_contour"] = contour
    import geopandas as gpd

    rasters = clip_rasters(routed, conditioned, pointer, polygons)
    rasters["watershed_contour"] = vectors.rasterize(
        gpd.GeoDataFrame(geometry=[contour], crs=crs), None, rasters["watershed_dem"]
    )
    rasters = {name: replace(r, crs=crs) for name, r in rasters.items()}
    box_dem = rasters["watershed_box_buff_dem"]
    values = box_dem.values.astype(np.float64)
    values[~valid_cells(box_dem)] = np.nan
    meta = _metadata(
        options, crs, epsg, area / 1e6, resolution, box_dem.shape, snapped, undrained, record
    )
    return Site(
        dem=values,
        xmin=box_dem.transform[2],
        ymax=box_dem.transform[5],
        dx=resolution,
        dy=resolution,
        crs=crs,
        nodata=float(routed.nodata) if routed.nodata is not None else DEM_NODATA,
        outline=outline,
        outlet=snapped,
        name="site",
        routed=replace(routed, crs=crs),
        conditioned=replace(conditioned, crs=crs),
        pointer=replace(pointer, crs=crs),
        accumulation=replace(accumulation, crs=crs),
        polygons=polygons,
        rasters=rasters,
        metadata=meta,
    )


# -- what the run stores ----------------------------------------------------------------------

STORED_RASTERS = ("watershed_dem", "watershed_fill")


def geographic_fields(site: Site) -> dict[str, np.ndarray]:
    """The stored rasters of the geographic step, with their pixel centres and CRS marker."""
    out: dict[str, np.ndarray] = {}
    for name in STORED_RASTERS:
        raster = site.rasters.get(name)
        if raster is None:
            continue
        a, _, c, _, e, f = raster.transform
        rows, cols = raster.shape
        out[f"geographic/{name}"] = raster.values
        out[f"geographic/{name}_x"] = c + (np.arange(cols) + 0.5) * a
        out[f"geographic/{name}_y"] = f + (np.arange(rows) + 0.5) * e
        if raster.crs:
            out[f"geographic/{name}_crs"] = np.zeros((), dtype="int32")
    return out


def geographic_tables(site: Site, terrain_engine: str | None = None) -> dict[str, object]:
    """The layers of the geographic step: watershed, box and contour. The watershed of an
    outlet and its contour carry FID and VALUE (Whitebox) or `value` (numpy_d8), the box
    carries `id`.
    """
    import geopandas as gpd

    columns = {"id": [1]}
    if site.metadata.get("catch_def") == "from_outlet_coord":
        columns = {"value": [1]} if terrain_engine == "numpy_d8" else {"FID": [1], "VALUE": [1.0]}
    out: dict[str, object] = {}
    for table, key, own in (
        ("geographic_watershed", "watershed", True),
        ("geographic_watershed_box_buff", "watershed_box_buff", False),
        ("geographic_watershed_contour", "watershed_contour", True),
    ):
        geometry = site.polygons.get(key)
        if geometry is not None:
            out[table] = gpd.GeoDataFrame(
                columns if own else {"id": [1]}, geometry=[geometry], crs=site.crs
            )
    return out
