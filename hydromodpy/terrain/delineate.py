"""Build the site of a model from a DEM, the way HydroModPy 2 did.

The DEM is cropped or aggregated if asked, conditioned by the terrain engine, drained with
D8 and accumulated on its whole extent. The outlet moves onto the accumulation, the
watershed is cut from the pointer, and the domain polygons and the clipped rasters are
drawn on the grid of the DEM. Stream network, crossings and bed fit belong to later steps.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, replace
from pathlib import Path

import numpy as np

from hydromodpy.errors import ConfigError, DataError, NotFoundError, TerrainError
from hydromodpy.terrain import products, whitebox
from hydromodpy.terrain.dem import Raster, Site, synthetic_site
from hydromodpy.terrain.engine import NODATA, Engine
from hydromodpy.terrain.site import (
    SQRT_AREA_FORM,
    CappedBreach,
    GeographicOptions,
    OutletCatchment,
    PolygonCatchment,
)
from hydromodpy.units import read_si

# First cell count whose float32 natural log equals its successor's. A snap window that
# reaches it is ranked on the raw counts, because the log cannot tell neighbours apart.
LN_FLOAT32_COLLISION_COUNT = 1_049_558
BUFFER_QUAD_SEGS = 16  # segments per quarter circle of a buffer
DOMAIN_EDGE_MARGIN = 500.0  # m around the box of a polygon cut from a DEM
DEM_NODATA = -9999.0  # no-data of the DEM clips
RESOLUTION_TOLERANCE = 1.0e-6  # relative gap under which dem_resolution is the DEM pixel
MIN_RESOLUTION, MAX_RESOLUTION = 1.0, 250.0  # m, the DEM contract
MIN_ELEVATION, MAX_ELEVATION = -500.0, 9000.0  # m, the DEM contract
FLOAT32_ENGINES = ("numpy_d8",)  # engines whose conditioned DEM file was float32 in the v2
CLIPS = (
    ("watershed_box_buff", "box"),
    ("watershed_buff", "buffered"),
    ("watershed", "watershed"),
)  # clipped rasters of the v2 and the polygon each one is cut with


# -- the buffer of the domain -----------------------------------------------------------------


def raw_buffer_distance(outline: object, buff_area: str | float) -> float:
    """Buffer distance in m before it is snapped to the DEM grid.

    "10%" is an area increase of 10 %. "150.0 m" is a distance. "10% of sqrt(area)" and a
    bare number are 10 per cent of the square root of the area in km2, in km.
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
        raise TerrainError(
            "an area increase needs a catchment area and a share above 0", code="E1003"
        )

    def excess(distance: float) -> float:
        buffered = outline.buffer(distance, quad_segs=BUFFER_QUAD_SEGS)  # type: ignore[attr-defined]
        return float(buffered.area) / area - 1.0 - fraction

    # The disk is the worst case of the Brunn-Minkowski bound, so this brackets the root.
    upper = math.sqrt((1.0 + fraction) * area / math.pi) - math.sqrt(area / math.pi)
    for _ in range(10):
        if excess(upper) >= 0.0:
            return float(brentq(excess, 0.0, upper, xtol=0.01))
        upper *= 1.01
    raise TerrainError("no buffer distance gives the area increase asked for", code="E1002")


# -- polygons ---------------------------------------------------------------------------------


def clockwise(geometry: object) -> object:
    """A polygon with its exterior clockwise and its holes anticlockwise, as a shapefile stores it."""
    from shapely.geometry import MultiPolygon
    from shapely.geometry.polygon import orient

    if geometry.geom_type == "MultiPolygon":  # type: ignore[attr-defined]
        return MultiPolygon([orient(part, sign=-1.0) for part in geometry.geoms])  # type: ignore[attr-defined]
    return orient(geometry, sign=-1.0)  # type: ignore[arg-type]


def outline_of(mask: np.ndarray, transform: tuple[float, ...]) -> object:
    """The polygon of the True cells of a mask, pixel edges, holes kept, exterior clockwise."""
    from rasterio import features
    from rasterio.transform import Affine
    from shapely.geometry import shape
    from shapely.ops import unary_union

    parts = features.shapes(mask.astype(np.uint8), mask=mask, transform=Affine(*transform))
    return clockwise(unary_union([shape(geometry) for geometry, _ in parts]))


def domain_polygons(shed: object, distance: float) -> dict[str, object]:
    """The buffered watershed, the box of the watershed and the box grown by the buffer."""
    from shapely.geometry import box

    corners = box(*shed.bounds)  # type: ignore[attr-defined]
    return {
        "watershed_buff": clockwise(shed.buffer(distance, quad_segs=BUFFER_QUAD_SEGS)),  # type: ignore[attr-defined]
        "watershed_box": clockwise(corners),
        "watershed_box_buff": clockwise(corners.buffer(distance).envelope),
    }


def snap_window_needs_counts(
    accum: np.ndarray, transform: tuple[float, ...], xy: tuple[float, float], distance: float
) -> bool:
    """True when the window of the snap holds an accumulation the float32 log cannot rank."""
    from rasterio.errors import WindowError
    from rasterio.transform import Affine
    from rasterio.windows import Window, from_bounds

    pad = max(abs(transform[0]), abs(transform[4]))
    x, y = xy
    window = from_bounds(
        x - distance - pad,
        y - distance - pad,
        x + distance + pad,
        y + distance + pad,
        transform=Affine(*transform),
    )
    window = window.round_offsets().round_lengths()
    rows, cols = accum.shape
    try:
        window = window.intersection(Window(0, 0, cols, rows))
    except WindowError:  # the outlet lies off the raster, the snap has nothing to rank
        return False
    rs, cs = window.toslices()
    values = accum[rs, cs]
    values = values[np.isfinite(values) & (values != NODATA)]
    return bool(values.size) and float(values.max()) >= math.log(LN_FLOAT32_COLLISION_COUNT)


# -- the DEM contract, the crop and the aggregation --------------------------------------------


def valid_cells(raster: Raster) -> np.ndarray:
    """The cells that hold a value: finite and not the no-data value."""
    valid = np.isfinite(raster.values)
    if raster.nodata is not None:
        valid &= raster.values != raster.nodata
    return valid


def check_header(dem: Raster) -> None:
    """Refuse a DEM whose CRS, grid or pixels the terrain chain cannot route."""
    from rasterio.crs import CRS

    failures: list[str] = []
    a, b, _, d, e, _ = dem.transform
    if not dem.crs:
        failures.append("The DEM declares no CRS.")
    else:
        crs = CRS.from_user_input(dem.crs)
        if not (crs.is_projected and crs.linear_units_factor[1] == 1.0):
            failures.append(f"The DEM CRS {dem.crs!r} is not a projected CRS in metres.")
        if b != 0.0 or d != 0.0:
            failures.append(
                "The DEM grid is rotated, its geotransform has non-zero rotation terms."
            )
        dx, dy = abs(a), abs(e)
        if max(dx, dy) > 0.0 and abs(dx - dy) > 0.01 * max(dx, dy):
            failures.append(
                f"The DEM pixels are not square, the header reads {dx:g} m by {dy:g} m."
            )
    if failures:
        raise DataError(
            "DEM header contract violated: " + " ".join(failures) + " Give a projected DEM in "
            "metres with square pixels",
            code="E201",
            details=[{"failure": text} for text in failures],
        )


def check_routed(dem: Raster, resolution: float, outlet: tuple[float, float] | None) -> None:
    """Refuse a resolution, an elevation range or an outlet the terrain chain cannot route."""
    from rasterio.transform import rowcol

    failures: list[str] = []
    if not MIN_RESOLUTION <= resolution <= MAX_RESOLUTION:
        failures.append(
            f"The routed resolution {resolution:g} m is outside "
            f"[{MIN_RESOLUTION}, {MAX_RESOLUTION}] m."
        )
    valid = valid_cells(dem)
    if valid.any():
        low, high = float(dem.values[valid].min()), float(dem.values[valid].max())
        if low < MIN_ELEVATION or high > MAX_ELEVATION:
            hint = (
                " A sentinel such as -9999 has to be declared as nodata."
                if dem.nodata is None
                else ""
            )
            failures.append(
                f"The DEM elevation range [{low:.1f}, {high:.1f}] m is outside "
                f"[{MIN_ELEVATION}, {MAX_ELEVATION}] m.{hint}"
            )
    if outlet is not None:
        from rasterio.transform import Affine

        row, col = rowcol(Affine(*dem.transform), *outlet)
        rows, cols = dem.shape
        if not (0 <= row < rows and 0 <= col < cols):
            failures.append(
                f"The outlet {outlet} falls outside the DEM raster, which holds {cols} columns "
                f"and {rows} rows."
            )
        elif not valid[row, col]:
            failures.append(f"The outlet {outlet} falls on a cell that holds no value.")
    if failures:
        raise DataError(
            "DEM contract violated: " + " ".join(failures),
            code="E201",
            details=[{"failure": text} for text in failures],
        )


def crop(
    dem: Raster, bbox: tuple[float, float, float, float], bbox_crs: str | None, within: bool
) -> Raster:
    """The DEM cut to a rectangle, its edges moved out to the nearest pixel edge.

    A rectangle past the DEM is refused. With `within` it is a working box, cut back to the
    DEM.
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
            f"geographic.catchment: the rectangle ({xmin:.0f}, {ymin:.0f}, {xmax:.0f}, "
            f"{ymax:.0f}) reaches past the DEM, which covers ({left:.0f}, {bottom:.0f}, "
            f"{right:.0f}, {top:.0f}). Give a rectangle inside the DEM, or a larger DEM",
            code="E1003",
        )
    moved = tuple(Affine(*dem.transform) @ Affine.translation(col0, row0))[:6]
    return Raster(dem.values[row0:row1, col0:col1].copy(), moved, dem.crs, dem.nodata)


def aggregate(dem: Raster, resolution: float) -> Raster:
    """The DEM aggregated to a coarser cell, each cell the mean of the fine pixels it covers.

    The grid is aligned on the upper-left corner and covers the DEM whole. No-data pixels are
    left out. The result is float32, as the v2 wrote it.
    """
    from rasterio.enums import Resampling
    from rasterio.transform import from_origin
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
    width = math.ceil(cols * abs(dem.transform[0]) / resolution)
    height = math.ceil(rows * abs(dem.transform[4]) / resolution)
    moved = from_origin(dem.transform[2], dem.transform[5], resolution, resolution)
    source = np.where(valid_cells(dem), dem.values.astype(np.float64), nodata)
    destination = np.full((height, width), nodata, dtype=np.float64)
    from rasterio.transform import Affine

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
    values = destination.astype(np.float32)
    values[values == np.float32(nodata)] = np.nan
    return Raster(values, tuple(moved)[:6], dem.crs, nodata)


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


# -- the clipped rasters ----------------------------------------------------------------------


def _window(bounds: tuple[float, float, float, float], raster: Raster) -> tuple[int, int, int, int]:
    """Rows and columns of the cells whose centre lies in `bounds`, inside the raster."""
    a, b, c, d, e, f = raster.transform
    if b != 0.0 or d != 0.0 or e >= 0.0:
        raise TerrainError("domain rasters must be north-up, without rotation", code="E1003")
    xmin, ymin, xmax, ymax = bounds
    rows, cols = raster.shape
    col0 = max(int(np.ceil((xmin - c) / a - 0.5)), 0)
    col1 = min(int(np.floor((xmax - c) / a - 0.5)), cols - 1)
    row0 = max(int(np.ceil((f - ymax) / -e - 0.5)), 0)
    row1 = min(int(np.floor((f - ymin) / -e - 0.5)), rows - 1)
    if col1 < col0 or row1 < row0:
        raise TerrainError(
            f"the polygon box {bounds} holds no cell centre of the raster", code="E1003"
        )
    return row0, row1 + 1, col0, col1 + 1


def cut(source: Raster, window_of: object, inside: object, nodata: float | None) -> Raster:
    """The cells of `source` in the box of `window_of`, those outside `inside` set to no-data.

    The cut stays on the grid of the source and keeps its dtype. The no-data value is
    `nodata`, else the one of the source.
    """
    from rasterio.features import geometry_mask
    from rasterio.transform import Affine

    r0, r1, c0, c1 = _window(window_of.bounds, source)  # type: ignore[attr-defined]
    values = source.values[r0:r1, c0:c1]
    moved = tuple(Affine(*source.transform) @ Affine.translation(c0, r0))[:6]
    out_nodata = nodata if nodata is not None else source.nodata
    if out_nodata is None:
        out_nodata = DEM_NODATA
    keep = geometry_mask([inside], out_shape=values.shape, transform=Affine(*moved), invert=True)
    keep &= valid_cells(Raster(values, moved, source.crs, source.nodata))
    return Raster(
        np.where(keep, values, out_nodata).astype(values.dtype), moved, source.crs, out_nodata
    )


def sentinel_form(raster: Raster) -> Raster:
    """The raster as a file holds it: NaN replaced by the no-data value."""
    values = raster.values
    if values.dtype.kind != "f" or not np.isnan(values).any():
        return raster
    nodata = DEM_NODATA if raster.nodata is None else raster.nodata
    return replace(
        raster,
        values=np.where(np.isnan(values), nodata, values).astype(values.dtype),
        nodata=nodata,
    )


def clip_rasters(
    dem: Raster,
    conditioned: Raster,
    pointer: Raster,
    polygons: dict[str, object],
    footprint: bool,
) -> dict[str, Raster]:
    """The seven clips of the v2: the DEM, the conditioned DEM and the pointer, by box, buffer, watershed.

    A domain that is the extent of the DEM (`footprint`) is cut by one mask of the footprint
    on the grid of the DEM.
    """
    box, buffered, watershed = (
        polygons["watershed_box_buff"],
        polygons["watershed_buff"],
        polygons["watershed"],
    )
    out: dict[str, Raster] = {}
    if footprint:
        from rasterio.features import geometry_mask
        from rasterio.transform import Affine

        inside = geometry_mask(
            [watershed], out_shape=dem.shape, transform=Affine(*dem.transform), invert=True
        )
        box_values = np.where(valid_cells(dem), dem.values, DEM_NODATA).astype(dem.values.dtype)
        box_dem = Raster(box_values, dem.transform, dem.crs, DEM_NODATA)
        masked = np.where(inside, box_values, DEM_NODATA).astype(box_values.dtype)
        out["watershed_box_buff_dem"] = box_dem
        out["watershed_buff_dem"] = out["watershed_dem"] = replace(box_dem, values=masked)
        for source, kind in ((conditioned, "fill"), (pointer, "direc")):
            source = sentinel_form(source)
            nodata = DEM_NODATA if source.nodata is None else float(source.nodata)
            masked = np.where(inside, source.values, nodata).astype(source.values.dtype)
            out[f"watershed_box_buff_{kind}"] = source
            out[f"watershed_buff_{kind}"] = out[f"watershed_{kind}"] = replace(
                source, values=masked, nodata=nodata
            )
        return out
    first = cut(dem, box, box, DEM_NODATA)
    out["watershed_box_buff_dem"] = first
    out["watershed_buff_dem"] = cut(first, box, buffered, DEM_NODATA)
    out["watershed_dem"] = cut(first, box, watershed, DEM_NODATA)
    for source, kind in ((conditioned, "fill"), (pointer, "direc")):
        for (name, _), polygon in zip(CLIPS, (box, buffered, watershed), strict=True):
            out[f"{name}_{kind}"] = cut(source, polygon, polygon, None)
    return out


def contour_raster(contour: object, base: Raster, crs: str, work: Path) -> Raster:
    """The outline of the watershed burned on the grid of `base`, by Whitebox as the v2 did."""
    import geopandas as gpd

    frame = gpd.GeoDataFrame(geometry=[contour], crs=crs)
    return whitebox.rasterize(frame, None, base, work)


# -- the site ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class SubBasin:
    """The catchment of one outlet inside the domain."""

    name: str
    outlet: tuple[float, float]  # the snapped outlet
    polygon: object
    contour: object
    dem: Raster  # the buffered DEM cut to the polygon, on the grid of the buffered DEM


def _flow(
    dem: Raster,
    options: GeographicOptions,
    engine: Engine,
    work: Path,
    dem_state: str,
    store: Path | None = None,
) -> tuple[Raster, Raster, Raster, dict[str, str]]:
    """The conditioned DEM, the pointer and the ln accumulation, and the capped breach record.

    With a product `store`, the three rasters are read back when the same routed DEM was
    conditioned before with the same method, limits and engine.
    """
    if store is None:
        return _flow_of(dem, options, engine, work, dem_state)
    capped = (
        options.capped_breach or CappedBreach()
        if options.dem_correc_type == "capped_breach"
        else None
    )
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


def _flow_of(
    dem: Raster, options: GeographicOptions, engine: Engine, work: Path, dem_state: str
) -> tuple[Raster, Raster, Raster, dict[str, str]]:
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
            report = whitebox.capped_breach_report(dem, conditioned, **limits)
            record = {f"capped_breach_realised_{k}": str(v) for k, v in vars(report).items()}
    # the pointer reads the engine output; only the stored DEM of a float32 engine is cast
    pointer = engine.d8_pointer(conditioned, work)
    if dem_state != "conditioned" and options.terrain_engine in FLOAT32_ENGINES:
        conditioned = replace(conditioned, values=conditioned.values.astype(np.float32))
    return conditioned, pointer, engine.accumulation(pointer, work), record


def _ranked(
    engine: Engine,
    pointer: Raster,
    ln_accumulation: Raster,
    xy: tuple[float, float],
    distance: int,
    work: Path,
) -> Raster:
    """The accumulation that orders the snap window: the counts when the ln cannot."""
    if snap_window_needs_counts(ln_accumulation.values, ln_accumulation.transform, xy, distance):
        return engine.accumulation(pointer, work, log=False)
    return ln_accumulation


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
    accumulation: Raster,
    resolution: float,
    work: Path,
) -> tuple[tuple[float, float], np.ndarray]:
    xy = (float(catch.x_outlet), float(catch.y_outlet))
    distance = int(catch.snap_dist)
    streams = None
    if catch.snap_method == "jenson":
        ranked = engine.accumulation(pointer, work, log=False)
        streams = engine.streams(ranked, stream_threshold_cells(options, resolution), work)
    else:
        ranked = _ranked(engine, pointer, accumulation, xy, distance, work)
    try:
        return engine.delineate(pointer, ranked, xy, float(distance), work, streams)
    except TerrainError as error:
        hint = (
            " or lower the threshold of geographic.river_network, which draws the stream "
            "network the outlet snaps onto"
            if streams is not None
            else ""
        )
        raise type(error)(
            f"{error.message}. Check geographic.catchment.x_outlet and y_outlet, increase "
            f"geographic.catchment.snap_dist{hint}, or verify that the DEM covers the outlet",
            code=error.code,
        ) from error


def polygon_catchment(catch: PolygonCatchment, crs: str | None) -> tuple[object, float]:
    """The union and the area in m2 of the rows of a polygon file, in the CRS of the project."""
    import geopandas as gpd

    frame = gpd.read_file(catch.polyg_shp_path)
    frame = frame.loc[:, ~frame.columns.duplicated()]
    if frame.empty:
        raise TerrainError(
            "the watershed polygon file holds no polygon. Give a file with the watershed",
            code="E1003",
        )
    if crs is not None and frame.crs is not None:
        x0, y0, x1, y1 = frame.total_bounds
        looks_geographic = -180 <= x0 and x1 <= 180 and -90 <= y0 and y1 <= 90
        if frame.crs.is_geographic and not looks_geographic:
            frame = frame.set_crs(crs, allow_override=True)  # metres written without their CRS
        elif not _same_crs(frame.crs.to_string(), crs):
            frame = frame.to_crs(crs)
    if frame.crs is not None and frame.crs.is_geographic:
        raise TerrainError(
            "the watershed polygon is in a geographic CRS (degrees). Use a projected CRS in metres",
            code="E1003",
        )
    geometries = [clockwise(g) for g in frame.geometry]
    shed = geometries[0] if len(geometries) == 1 else clockwise(frame.geometry.union_all())
    area = float(np.abs(frame.geometry.area.sum()))
    if not area > 0.0:
        raise TerrainError("the watershed polygon has no area. Give a real polygon", code="E1003")
    return shed, area


def _same_crs(left: str, right: str) -> bool:
    from pyproj import CRS

    a, b = CRS.from_user_input(left), CRS.from_user_input(right)
    return a.equals(b, ignore_axis_order=True) or (
        a.to_epsg() is not None and a.to_epsg() == b.to_epsg()
    )


def _footprint(dem: Raster) -> object:
    """The polygon of the valid cells of the DEM, pixel edges."""
    from rasterio.features import shapes
    from rasterio.transform import Affine
    from shapely.geometry import shape
    from shapely.ops import unary_union

    valid = valid_cells(dem)
    if not valid.any():
        raise TerrainError("the DEM holds no valid cell. Give a DEM with elevations", code="E1002")
    parts = shapes(valid.astype(np.uint8), mask=valid, transform=Affine(*dem.transform))
    return clockwise(unary_union([shape(g) for g, value in parts if int(value) == 1]))


def _contour(shed: object, crs: str, work: Path) -> object:
    from shapely.geometry import MultiLineString

    lines = whitebox.polygon_to_lines(shed, crs, work)
    geometries = list(lines.geometry)
    if len(geometries) == 1:
        return geometries[0]
    return MultiLineString([part for g in geometries for part in getattr(g, "geoms", [g])])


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
    """What the v2 stored of the geographic step: every value is a text."""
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
    out |= record
    return out | {"nrow": str(shapes[0]), "ncol": str(shapes[1])}


def synthetic_domain(options: GeographicOptions) -> Site:
    """The synthetic site with its polygons, rasters and metadata. Whitebox is never called."""
    from shapely.geometry import box

    site = synthetic_site(options.synthetic)
    grid = options.synthetic.grid
    rows, cols = site.shape
    square = clockwise(box(grid.xmin, grid.ymin, grid.xmin + grid.length_x, site.ymax))
    outline_ccw = box(grid.xmin, grid.ymin, grid.xmin + grid.length_x, site.ymax)
    contour = outline_ccw.boundary
    transform = site.transform
    dem32 = site.dem.astype(np.float32)
    rasters = {
        name: Raster(dem32, transform, site.crs, float(grid.nodata))
        for name in ("watershed_dem", "watershed_buff_dem", "watershed_box_buff_dem")
    }
    # The v2 burned the outline of the grid with rasterio, which marks the first row and the
    # first column only. Numpy draws the same cells and opens no warnings context (rule 15).
    burned = np.zeros((rows, cols), dtype=np.float32)
    burned[0, :] = 1.0
    burned[:, 0] = 1.0
    rasters["watershed_contour"] = Raster(burned, transform, site.crs, 0.0)
    polygons = {
        name: square
        for name in ("watershed", "watershed_buff", "watershed_box", "watershed_box_buff")
    }
    polygons["watershed_contour"] = contour
    meta = {
        "crs_proj": str(site.crs),
        "catch_area": str(float(dem32.size * site.dx * site.dy / 1_000_000.0)),
        "dem_res": str(float(site.dx)),
        "catch_def": "synthetic",
        "nrow": str(rows),
        "ncol": str(cols),
    }
    return replace(site, polygons=polygons, rasters=rasters, metadata=meta)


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
                f"geographic.catchment.polyg_shp_path {path} is not a file. "
                "Give the path of the watershed polygon",
                code="E211",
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


def _extent_domain(routed: Raster) -> tuple[dict[str, object], object, float]:
    """The domain polygons of a DEM extent, the outline (the box) and the footprint area in m2."""
    from shapely.geometry import box

    footprint = _footprint(routed)
    square = clockwise(box(*routed.bounds))
    polygons = {
        "watershed": footprint,
        "watershed_buff": footprint,
        "watershed_box": square,
        "watershed_box_buff": square,
    }
    return polygons, square, float(footprint.area)


def build_site(
    options: GeographicOptions,
    dem: Raster | None,
    engine: Engine,
    work: Path,
    dem_state: str = "raw",
    store: Path | None = None,
) -> Site:
    """The site of the model: a synthetic rectangle, or the domain cut from the DEM.

    `dem` is the raster of the data step (float, NaN on no-data cells) and `dem_state` says
    if it is "raw" or already "conditioned". The engine conditions, drains and delineates.
    `store` is the product store root, where the conditioned rasters are kept between runs.
    """
    if options.source_mode == "synthetic":
        return synthetic_domain(options)
    if dem is None:
        raise ConfigError(
            "[geographic] source_mode = 'standard' needs a DEM, add a [[data.dem.sources]] entry",
            code="E102",
        )
    if dem_state not in ("raw", "conditioned"):
        raise TerrainError(f"dem_state {dem_state!r} is not raw or conditioned", code="E1003")
    catch = options.catchment
    check_header(dem)
    from rasterio.crs import CRS

    epsg = CRS.from_user_input(dem.crs).to_epsg()
    crs = options.crs_project or dem.crs
    routed, resolution = _routing_dem(catch, dem, crs)
    outlet = (catch.x_outlet, catch.y_outlet) if catch.kind == "from_outlet_coord" else None
    check_routed(routed, resolution, outlet)

    conditioned, pointer, accumulation, record = _flow(
        routed, options, engine, work, dem_state, store
    )
    undrained = undrained_cells(conditioned) if dem_state == "conditioned" else None
    footprint = catch.kind in ("dem", "bbox")
    snapped = None
    if footprint:
        polygons, outline, area = _extent_domain(routed)
    else:
        if catch.kind == "from_outlet_coord":
            snapped, mask = _snap_and_delineate(
                catch, options, engine, pointer, accumulation, resolution, work
            )
            shed = outline_of(mask, pointer.transform)
            area = float(abs(shed.area))
        else:
            shed, area = polygon_catchment(catch, crs)
        distance = buffer_distance(shed, catch.buff_area, resolution)
        polygons, outline = {"watershed": shed, **domain_polygons(shed, distance)}, shed
    contour = _contour(polygons["watershed"], crs, work)
    polygons["watershed_contour"] = contour

    rasters = clip_rasters(routed, conditioned, pointer, polygons, footprint)
    rasters["watershed_contour"] = contour_raster(contour, rasters["watershed_dem"], crs, work)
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
        conditioned=replace(conditioned, crs=crs),
        pointer=replace(pointer, crs=crs),
        accumulation=replace(accumulation, crs=crs),
        polygons=polygons,
        rasters=rasters,
        metadata=meta,
    )


def sub_basins(
    site: Site,
    outlets: dict[str, tuple[float, float]],
    snap_dist: float,
    engine: Engine,
    work: Path,
) -> list[SubBasin]:
    """The catchment of each named outlet, on the routing of the site (a window snap)."""
    distance = int(snap_dist)
    found = []
    for name, xy in outlets.items():
        ranked = _ranked(engine, site.pointer, site.accumulation, xy, distance, work)
        snapped, mask = engine.delineate(site.pointer, ranked, xy, float(distance), work)
        polygon = outline_of(mask, site.pointer.transform)
        clipped = whitebox.clip_raster(site.rasters["watershed_buff_dem"], polygon, True, work)
        found.append(SubBasin(name, snapped, polygon, _contour(polygon, site.crs, work), clipped))
    return found


# -- what the run stores ----------------------------------------------------------------------

STORED_RASTERS = ("watershed_dem", "watershed_fill")


def geographic_fields(site: Site) -> dict[str, np.ndarray]:
    """The rasters of the geographic step as stored, with their pixel centres and CRS marker.

    The no-data cells keep the no-data value of their raster, as the v2 stored them.
    """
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
    """The layers of the geographic step as GeoDataFrames: watershed, box and contour.

    The watershed of an outlet and its contour carry the attribute columns of the layer the
    engine wrote: FID and VALUE for Whitebox, `value` for numpy_d8. The other kinds carry
    an `id`.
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
