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
from dataclasses import replace
from pathlib import Path

import numpy as np

from hydromodpy.errors import ConfigError, DataError, NotFoundError, TerrainError
from hydromodpy.events import warn
from hydromodpy.terrain import products, vectors
from hydromodpy.terrain.dem import DEM_NODATA, Raster, Site, synthetic_site
from hydromodpy.terrain.engine import D8_WBT, NODATA, Engine
from hydromodpy.terrain.site import Breach, BufferNumbers, DemLimits, SiteOptions
from hydromodpy.terrain.streams import threshold_cells

CLIPS = (
    ("watershed_box_buff", "box"),
    ("watershed_buff", "buffered"),
    ("watershed", "watershed"),
)  # the clipped rasters and the polygon each one is cut with


# -- the DEM as given: contract, crop, aggregation -------------------------------------------


def valid_cells(raster: Raster) -> np.ndarray:
    """The cells that hold a value: finite and not the no-data value.

    Parameters
    ----------
    raster : Raster
        Raster to test.

    Returns
    -------
    np.ndarray
        Boolean array of the shape of the raster.
    """
    valid = np.isfinite(raster.values)
    if raster.nodata is not None:
        valid &= raster.values != raster.nodata
    return valid


def check_dem(
    dem: Raster,
    resolution: float,
    outlet: tuple[float, float] | None,
    limits: DemLimits = DemLimits(),
) -> None:
    """Refuse a DEM the routing cannot use (E201).

    It needs a projected CRS in metres, square pixels, a resolution and elevations in range, and an
    outlet on a data cell.

    Parameters
    ----------
    dem : Raster
        DEM to route. From `terrain.delineate._routing_dem`.
    resolution : float
        Cell size of the DEM, in m. From `terrain.delineate._routing_dem`.
    outlet : tuple[float, float] | None
        Outlet (x, y) in the CRS of the DEM, from `[site]`, None without one.
    limits : DemLimits, optional
        Accepted ranges of the DEM, from `[site.dem_limits]`.

    Raises
    ------
    DataError
        When the DEM breaks one of these conditions.
    """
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
        if max(dx, dy) > 0.0 and abs(dx - dy) > limits.square_tolerance * max(dx, dy):
            failures.append(f"the DEM pixels are not square, {dx:g} m by {dy:g} m")
    finest, coarsest = limits.finest_cell, limits.coarsest_cell
    if not finest <= resolution <= coarsest:
        failures.append(f"the resolution {resolution:g} m is outside [{finest}, {coarsest}] m")
    valid = valid_cells(dem)
    if valid.any():
        low, high = float(dem.values[valid].min()), float(dem.values[valid].max())
        lowest, highest = limits.lowest_elevation, limits.highest_elevation
        if low < lowest or high > highest:
            hint = " Declare sentinels such as -9999 as nodata." if dem.nodata is None else ""
            failures.append(
                f"the elevation range [{low:.1f}, {high:.1f}] m is outside [{lowest}, {highest}] m.{hint}"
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
    """Cut the DEM to a rectangle, edges moved out to whole pixels.

    `within` cuts a working box back to the DEM. Without it, a rectangle past the DEM is refused.

    Parameters
    ----------
    dem : Raster
        DEM to cut. Set in `terrain.delineate.build_site`.
    bbox : tuple[float, float, float, float]
        Rectangle (xmin, ymin, xmax, ymax). From `SiteOptions.bbox` or set in
        `terrain.delineate._routing_dem`.
    bbox_crs : str | None
        CRS of `bbox`, None when it is the CRS of the DEM. Set in `terrain.delineate.build_site`.
    within : bool
        Clip the rectangle to the DEM instead of refusing it.

    Returns
    -------
    Raster
        Cut DEM, or `dem` itself when the clipped box covers it.

    Raises
    ------
    TerrainError
        When the rectangle reaches past the DEM or is empty.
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
            f"site.bbox: the rectangle ({xmin:.0f}, {ymin:.0f}, {xmax:.0f}, {ymax:.0f}) "
            f"reaches past the DEM, which covers ({left:.0f}, {bottom:.0f}, {right:.0f}, {top:.0f}). "
            "Give a rectangle inside the DEM, or a larger DEM",
            code="E1003",
        )
    moved = tuple(Affine(*dem.transform) @ Affine.translation(col0, row0))[:6]
    return Raster(dem.values[row0:row1, col0:col1].copy(), moved, dem.crs, dem.nodata)


def aggregate(
    dem: Raster,
    resolution: float,
    same_cell_tolerance: float = DemLimits().same_cell_tolerance,
) -> Raster:
    """Aggregate the DEM to a coarser cell of `resolution` m.

    Each coarse cell is the mean of the fine pixels it covers, no-data pixels left out (average
    resampling), the grid aligned on the upper-left corner. The result is float64 with NaN on
    no-data.

    Parameters
    ----------
    dem : Raster
        DEM to aggregate. Set in `terrain.delineate._routing_dem`.
    resolution : float
        Cell size of the result, in m, from `[site]`.
    same_cell_tolerance : float, optional
        Relative tolerance under which `resolution` counts as the pixel of the DEM, from
        `[site.dem_limits]`.

    Returns
    -------
    Raster
        Aggregated DEM.

    Raises
    ------
    TerrainError
        When `resolution` is finer than the pixel of the DEM.
    """
    from rasterio.enums import Resampling
    from rasterio.transform import Affine, from_origin
    from rasterio.warp import reproject

    native = max(abs(dem.transform[0]), abs(dem.transform[4]))
    if resolution < native * (1.0 - same_cell_tolerance):
        raise TerrainError(
            f"site.resolution = {resolution:g} m is finer than the {native:g} m pixel of the DEM. "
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
    """Cells with no strictly lower neighbour, and the strict pits among them.

    Parameters
    ----------
    dem : Raster
        Conditioned DEM. From `terrain.delineate._flow`.

    Returns
    -------
    undrained : int
        Number of cells with no strictly lower neighbour.
    pits : int
        Number of strict pits among them.
    """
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


def _edges(pointer: Raster) -> tuple[int, int, int, int]:
    """First and last row, then first and last column, that hold ground.

    Parameters
    ----------
    pointer : Raster
        D8 pointer raster. From `terrain.delineate._flow`.

    Returns
    -------
    first_row : int
        First row that holds ground.
    last_row : int
        Last row that holds ground.
    first_col : int
        First column that holds ground.
    last_col : int
        Last column that holds ground.
    """
    known = pointer.values != NODATA
    rows, cols = np.flatnonzero(known.any(axis=1)), np.flatnonzero(known.any(axis=0))
    return int(rows[0]), int(rows[-1]), int(cols[0]), int(cols[-1])


def edge_inflow(mask: np.ndarray, pointer: Raster) -> dict[str, int]:
    """Cells of a basin that flow inward from each side of the DEM, for the sides that have some.

    The ground behind such a cell is not in the DEM and may drain into the basin. The outlet
    may sit on the edge, because it flows outward. A cell beside a hole of the DEM is not
    counted: the hole is the sea more often than missing ground.

    Parameters
    ----------
    mask : np.ndarray
        Boolean mask of the basin on the routed grid. From `terrain.delineate._snap_and_delineate`.
    pointer : Raster
        D8 pointer of the routed grid. From `terrain.delineate._flow`.

    Returns
    -------
    dict[str, int]
        Number of inflowing cells by side ("north", "south", "west", "east"), sides with none left
        out.
    """
    top, bottom, left, right = _edges(pointer)
    sides = dict.fromkeys(("north", "south", "west", "east"), 0)
    for code, (drow, dcol) in D8_WBT.items():
        rows, cols = np.nonzero(mask & (pointer.values == code))
        sides["north"] += int((rows - drow < top).sum())
        sides["south"] += int((rows - drow > bottom).sum())
        sides["west"] += int((cols - dcol < left).sum())
        sides["east"] += int((cols - dcol > right).sum())
    return {side: cells for side, cells in sides.items() if cells}


def _ends(cells: np.ndarray, pointer: Raster) -> np.ndarray:
    """The flat index where the flow of each cell ends: a pit, or the last cell with ground.

    Parameters
    ----------
    cells : np.ndarray
        Flat indices of the starting cells. Set in `terrain.delineate.edge_sill`.
    pointer : Raster
        D8 pointer of the routed grid. From `terrain.delineate._flow`.

    Returns
    -------
    np.ndarray
        Flat index of the last cell of each flow path.
    """
    rows, cols = pointer.shape
    codes, at = pointer.values.ravel(), cells.copy()
    steps = np.zeros((max(D8_WBT) + 1, 2), dtype=int)
    steps[list(D8_WBT)] = list(D8_WBT.values())
    moving = np.arange(at.size)
    while moving.size:
        row, col = np.divmod(at[moving], cols)
        step = steps[codes[at[moving]].astype(int)]
        row, col = row + step[:, 0], col + step[:, 1]
        goes = step.any(axis=1) & (row >= 0) & (row < rows) & (col >= 0) & (col < cols)
        goes[goes] = codes[row[goes] * cols + col[goes]] != NODATA
        moving = moving[goes]
        at[moving] = row[goes] * cols + col[goes]
    return at


def edge_sill(
    mask: np.ndarray,
    pointer: Raster,
    routed: Raster,
    conditioned: Raster,
    outlet: tuple[float, float],
) -> float:
    """Height (m) of the lowest divide between a basin and a stream that leaves the DEM.

    The edge of a DEM is an open door: a river that enters by a low pixel goes out by it, and
    the basin loses this river without touching the edge. The height is counted from the pixel
    of the edge to the pass of the divide. The stream of the outlet is left out, unless the
    outlet lies below the pixel this stream leaves by: the river then comes in there, filling
    the depressions turned it round, and the height is 0. It is infinite when no stream leaves
    the DEM beside the basin.

    Parameters
    ----------
    mask : np.ndarray
        Boolean mask of the basin on the routed grid. From `terrain.delineate._snap_and_delineate`.
    pointer : Raster
        D8 pointer of the routed grid. From `terrain.delineate._flow`.
    routed : Raster
        DEM before conditioning, on the same grid. From `terrain.delineate._routing_dem`.
    conditioned : Raster
        Conditioned DEM, on the same grid. From `terrain.delineate._flow`.
    outlet : tuple[float, float]
        Snapped outlet (x, y) in the CRS of the DEM. Set in `terrain.delineate.build_site`.

    Returns
    -------
    float
        Height in m of the lowest pass, infinite when no stream leaves the DEM beside the basin.
    """
    from rasterio.transform import Affine, rowcol

    rows, cols = mask.shape
    top, bottom, left, right = _edges(pointer)
    z = np.where(pointer.values != NODATA, conditioned.values, np.inf).ravel()
    inside = np.pad(mask, 1)
    beside, passes = [], []
    for drow, dcol in D8_WBT.values():
        near = inside[1 + drow : 1 + drow + rows, 1 + dcol : 1 + dcol + cols]
        cells = np.flatnonzero(~mask & near & (pointer.values != NODATA))
        beside.append(cells)
        passes.append(np.maximum(z[cells], z[cells + drow * cols + dcol]))
    row, col = rowcol(Affine(*pointer.transform), *outlet)
    cells, heights = np.concatenate(beside), np.concatenate(passes)
    known, back = np.unique(np.append(cells, row * cols + col), return_inverse=True)
    *ends, own = _ends(known, pointer)[back]
    ends = np.array([*ends, own], dtype=int)
    end_row, end_col = np.divmod(ends, cols)
    leaves = (end_row == top) | (end_row == bottom) | (end_col == left) | (end_col == right)
    if leaves[-1] and routed.values[row, col] < z[own]:
        return 0.0
    leaves = (leaves & (ends != own))[:-1]
    return float(np.min((heights - z[ends[:-1]])[leaves], initial=np.inf))


# -- the flow chain: condition, point downhill, accumulate ------------------------------------


def capped_breach_report(
    before: Raster,
    after: Raster,
    max_depth: float,
    max_distance: float,
    move_threshold: float = Breach().report_threshold,
) -> dict[str, float | int]:
    """What a capped breach did, measured from the DEM before and after.

    Parameters
    ----------
    before : Raster
        DEM before the breach.
    after : Raster
        DEM after the breach.
    max_depth : float
        Depth cap of the breach, in m, from `[site.breach]`.
    max_distance : float
        Length cap of the breach, in m, from `[site.breach]`.
    move_threshold : float, optional
        Elevation change under which a cell counts as unmoved, in m.

    Returns
    -------
    dict[str, float | int]
        Counts of lowered and raised cells, largest changes in m and the limits used.
    """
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
        "cells_lowered": int(np.count_nonzero(diff < -move_threshold)),
        "cells_raised": int(np.count_nonzero(diff > move_threshold)),
        "max_lowering_m": float(max(0.0, -diff.min())) if diff.size else 0.0,
        "max_raise_m": float(max(0.0, diff.max())) if diff.size else 0.0,
        "max_dist_cells": max(1, math.ceil(round(max_distance / cell, 9))),
        "max_cost_m": float(max_depth),
        "move_threshold_m": move_threshold,
    }


def _flow_of(
    dem: Raster, options: SiteOptions, engine: Engine, work: Path, dem_state: str
) -> tuple[Raster, Raster, Raster, dict[str, str]]:
    """Condition the DEM, then point it downhill and accumulate.

    The results are the conditioned DEM, the D8 pointer, the ln accumulation and the breach record.

    Parameters
    ----------
    dem : Raster
        Routed DEM, cropped and aggregated. From `terrain.delineate._routing_dem`.
    options : SiteOptions
        Settings of the site, from `[site]`.
    engine : Engine
        Terrain engine of `[site]` `terrain_engine`. From `registry.with_plugins`.
    work : Path
        Folder where the engine writes its products, from `pipeline.site.work_of`.
    dem_state : str
        "raw" to condition the DEM, "conditioned" to route it as it is.

    Returns
    -------
    conditioned : Raster
        Conditioned DEM.
    pointer : Raster
        D8 pointer.
    accumulation : Raster
        Natural log of the flow accumulation.
    record : dict[str, str]
        Realised figures of a capped breach as text, empty otherwise.
    """
    record: dict[str, str] = {}
    if dem_state == "conditioned":
        conditioned = dem
    else:
        capped = options.breach_limits
        limits = (
            {}
            if capped is None
            else {"max_depth": capped.max_depth, "max_distance": capped.max_distance}
        )
        conditioned = engine.condition(dem, options.conditioning, work, **limits)
        if capped is not None:
            report = capped_breach_report(
                dem, conditioned, **limits, move_threshold=capped.report_threshold
            )
            record = {f"capped_breach_realised_{k}": str(v) for k, v in report.items()}
    pointer = engine.d8_pointer(conditioned, work)
    return conditioned, pointer, engine.accumulation(pointer, work), record


def _flow(
    dem: Raster,
    options: SiteOptions,
    engine: Engine,
    work: Path,
    dem_state: str,
    store: Path | None = None,
) -> tuple[Raster, Raster, Raster, dict[str, str]]:
    """The flow chain, read from the product store when the same DEM was routed before.

    Parameters
    ----------
    dem : Raster
        Routed DEM, cropped and aggregated. From `terrain.delineate._routing_dem`.
    options : SiteOptions
        Settings of the site, from `[site]`.
    engine : Engine
        Terrain engine of `[site]` `terrain_engine`. From `registry.with_plugins`.
    work : Path
        Folder where the engine writes its products, from `pipeline.site.work_of`.
    dem_state : str
        "raw" to condition the DEM, "conditioned" to route it as it is.
    store : Path | None, optional
        Root of the product store, None to compute without it. From `Call.root`.

    Returns
    -------
    conditioned : Raster
        Conditioned DEM.
    pointer : Raster
        D8 pointer.
    accumulation : Raster
        Natural log of the flow accumulation.
    record : dict[str, str]
        Realised figures of a capped breach as text, empty otherwise.
    """
    if store is None:
        return _flow_of(dem, options, engine, work, dem_state)
    # a DEM given conditioned is routed as it is, so no conditioning setting reaches it
    method = None if dem_state == "conditioned" else options.conditioning
    capped = None if method is None else options.breach_limits
    # the key hashes the routed DEM and everything that conditions it: the DEM itself,
    # its grid, the state it comes in, the conditioning and its limits, the engine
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
            "method": method,
            "limits": capped.model_dump() if capped is not None else None,
            "engine": options.terrain_engine,
        },
    )
    found = products.get_terrain(store, key)
    if found is not None:
        return (*found, products.get_record(store, key))
    conditioned, pointer, accumulation, record = _flow_of(dem, options, engine, work, dem_state)
    products.put_terrain(
        store, key, method or "provided", conditioned, pointer, accumulation, record
    )
    return conditioned, pointer, accumulation, record


# -- the outlet and its basin -----------------------------------------------------------------


def _snap_and_delineate(
    options: SiteOptions,
    engine: Engine,
    pointer: Raster,
    resolution: float,
    work: Path,
) -> tuple[tuple[float, float], np.ndarray]:
    """Snap the outlet inside its window, then the mask of the cells that drain to it.

    Parameters
    ----------
    options : SiteOptions
        Settings of the site, from `[site]`, with its outlet.
    engine : Engine
        Terrain engine of `[site]` `terrain_engine`. From `registry.with_plugins`.
    pointer : Raster
        D8 pointer of the routed grid. From `terrain.delineate._flow`.
    resolution : float
        Cell size of the routed grid, in m. From `terrain.delineate._routing_dem`.
    work : Path
        Folder where the engine writes its products, from `pipeline.site.work_of`.

    Returns
    -------
    outlet : tuple[float, float]
        Snapped outlet (x, y) in the CRS of the DEM.
    mask : np.ndarray
        Boolean mask of the cells that drain to the outlet.

    Raises
    ------
    ConfigError
        When `snap_to` is "nearest_stream" and `site.streams` is not set.
    """
    xy = (float(options.outlet[0]), float(options.outlet[1]))
    window = float(options.snap_window)
    # The snap window ranks the raw counts: the log ranks the same, and the counts keep
    # neighbours apart that the float32 log rounds together.
    ranked = engine.accumulation(pointer, work, log=False)
    if options.snap_to == "nearest_stream":
        if options.streams is None:
            raise ConfigError("site.snap_to = 'nearest_stream' needs site.streams", code="E102")
        streams = engine.streams(ranked, threshold_cells(options.streams, resolution), work)
    else:
        streams = None
    try:
        return engine.delineate(pointer, ranked, xy, window, work, streams)
    except TerrainError as error:
        hint = (
            " or lower the threshold of site.streams, which draws the stream "
            "network the outlet snaps onto"
            if streams is not None
            else ""
        )
        raise type(error)(
            f"{error.message}. Check site.outlet, increase "
            f"site.snap_window{hint}, or verify the DEM covers the outlet",
            code=error.code,
        ) from error


# -- the domain polygons and the buffer -------------------------------------------------------


def clockwise(geometry: object) -> object:
    """A polygon with its exterior clockwise and its holes anticlockwise.

    Parameters
    ----------
    geometry : object
        Polygon or multipolygon (shapely).

    Returns
    -------
    object
        Same polygon, reoriented.
    """
    from shapely.geometry import MultiPolygon
    from shapely.geometry.polygon import orient

    if geometry.geom_type == "MultiPolygon":  # type: ignore[attr-defined]
        return MultiPolygon([orient(part, sign=-1.0) for part in geometry.geoms])  # type: ignore[attr-defined]
    return orient(geometry, sign=-1.0)  # type: ignore[arg-type]


def outline_of(mask: np.ndarray, transform: tuple[float, ...]) -> object:
    """The polygon of the True cells of a mask, pixel edges, holes kept.

    Parameters
    ----------
    mask : np.ndarray
        Boolean mask, (rows, columns). From `terrain.delineate._snap_and_delineate` or
        `terrain.delineate.valid_cells`.
    transform : tuple[float, ...]
        Affine transform in rasterio order (a, b, c, d, e, f). From `Raster.transform` or
        `terrain.delineate._flow`.

    Returns
    -------
    object
        Union of the pixel squares, clockwise.
    """
    from rasterio import features
    from rasterio.transform import Affine
    from shapely.geometry import shape
    from shapely.ops import unary_union

    parts = features.shapes(mask.astype(np.uint8), mask=mask, transform=Affine(*transform))
    return clockwise(unary_union([shape(geometry) for geometry, _ in parts]))


def raw_buffer_distance(
    outline: object, buffer: float | str, numbers: BufferNumbers = BufferNumbers()
) -> float:
    """Buffer distance in m before snapping to the grid.

    A float is a distance in m. "150 %" asks for d = 1.5 * sqrt(A [km2]) km, rounded to
    1 m. "20 % of area" asks for the distance whose buffer covers 20 % more area, solved
    on the real polygon.

    Parameters
    ----------
    outline : object
        Polygon the buffer grows from (shapely), in a CRS in m.
    buffer : float | str
        Distance in m, "N %" or "N % of area", from `[site]`.
    numbers : BufferNumbers, optional
        Numerical settings of the buffer, from `[site.buffer_outline]`.

    Returns
    -------
    float
        Distance in m, above 0.

    Raises
    ------
    TerrainError
        When the distance is not positive.
    """
    if isinstance(buffer, str):
        if buffer.endswith("% of area"):
            share = float(buffer[: -len("% of area")]) / 100.0
            raw = _distance_for_area_increase(outline, share, numbers)
        else:
            percent = float(buffer[:-1])  # "N %", a share of sqrt(area)
            area_km2 = float(outline.area) / 1e6  # type: ignore[attr-defined]
            raw = float(int(round(math.sqrt(area_km2) * percent / 100.0 * 1000.0)))
    else:
        raw = float(buffer)
    if not raw > 0.0:
        raise TerrainError(
            f"site.buffer {buffer!r} gives a distance of {raw} m. Use a positive one", code="E1003"
        )
    return raw


def buffer_distance(
    outline: object,
    buffer: float | str,
    resolution: float,
    numbers: BufferNumbers = BufferNumbers(),
) -> float:
    """Buffer distance in m, on a multiple of the DEM resolution (at least one cell).

    Parameters
    ----------
    outline : object
        Polygon the buffer grows from (shapely), in a CRS in m. Set in
        `terrain.delineate.build_site`.
    buffer : float | str
        Distance in m, "N %" or "N % of area", from `[site]`.
    resolution : float
        Cell size of the DEM, in m. From `terrain.delineate._routing_dem`.
    numbers : BufferNumbers, optional
        Numerical settings of the buffer, from `[site.buffer_outline]`.

    Returns
    -------
    float
        Distance in m.
    """
    raw = raw_buffer_distance(outline, buffer, numbers)
    lower = math.floor(raw / resolution) * resolution
    upper = math.ceil(raw / resolution) * resolution
    nearest = lower if abs(lower - raw) <= abs(upper - raw) else upper  # a tie goes down
    return max(nearest, resolution)


def _distance_for_area_increase(outline: object, fraction: float, numbers: BufferNumbers) -> float:
    """Distance whose buffer covers (1 + fraction) times the area of the outline.

    Parameters
    ----------
    outline : object
        Polygon to buffer (shapely).
    fraction : float
        Share of area to add, 0.2 for 20 %. Set in `terrain.delineate.raw_buffer_distance`.
    numbers : BufferNumbers
        Numerical settings of the root search, from `[site.buffer_outline]`.

    Returns
    -------
    float
        Buffer distance, in the unit of the outline.

    Raises
    ------
    TerrainError
        When the area or the share is not above 0, or no distance reaches the share.
    """
    from scipy.optimize import brentq

    area = float(outline.area)  # type: ignore[attr-defined]
    if not area > 0.0 or not fraction > 0.0:
        raise TerrainError("an area increase needs an area and a share above 0", code="E1003")

    def excess(distance: float) -> float:
        """Compute how far the buffered area is from the area asked.

        Parameters
        ----------
        distance : float
            Buffer distance.

        Returns
        -------
        float
            Buffered area over the outline area, minus 1 and minus the share asked.
        """
        buffered = outline.buffer(distance, quad_segs=numbers.circle_segments)  # type: ignore[attr-defined]
        return float(buffered.area) / area - 1.0 - fraction

    # The disk is the worst case of the Brunn-Minkowski bound, so this brackets the root.
    upper = math.sqrt((1.0 + fraction) * area / math.pi) - math.sqrt(area / math.pi)
    for _ in range(numbers.search_steps):
        if excess(upper) >= 0.0:
            return float(brentq(excess, 0.0, upper, xtol=numbers.distance_tolerance))
        upper *= numbers.search_growth
    raise TerrainError("no buffer distance gives the area increase asked for", code="E1002")


def _same_crs(left: str, right: str) -> bool:
    """True when two CRS definitions refer to the same CRS, ignoring axis order.

    Parameters
    ----------
    left : str
        First CRS definition. From `SiteOptions.crs` or set in
        `terrain.delineate.polygon_catchment`.
    right : str
        Second CRS definition.

    Returns
    -------
    bool
        True when both are the same CRS.

    Raises
    ------
    TerrainError
        When a definition is not a valid CRS.
    """
    from pyproj import CRS
    from pyproj.exceptions import CRSError

    try:
        a, b = CRS.from_user_input(left), CRS.from_user_input(right)
    except CRSError as exc:
        raise TerrainError(f"invalid CRS: {exc}. Give a valid projected CRS", code="E1003") from exc
    return a.equals(b, ignore_axis_order=True) or (
        a.to_epsg() is not None and a.to_epsg() == b.to_epsg()
    )


def polygon_catchment(options: SiteOptions, crs: str | None) -> tuple[object, float]:
    """The union and the area in m2 of the rows of the polygon file, in the CRS of the project.

    Parameters
    ----------
    options : SiteOptions
        Settings of the site, from `[site]`, with its `polygon` file.
    crs : str | None
        CRS of the project, None to keep the CRS of the file. Set in `pipeline.site.dem_extent` or
        `terrain.delineate.build_site`.

    Returns
    -------
    polygon : object
        Union of the polygons, clockwise.
    area : float
        Its area in m2.

    Raises
    ------
    NotFoundError
        When the polygon file does not exist.
    TerrainError
        When the file holds no polygon, no area or is in a geographic CRS.
    """
    import geopandas as gpd

    path = options.polygon
    if not path.exists():
        raise NotFoundError(f"site.polygon {path} is not a file", code="E211")
    frame = gpd.read_file(path)
    frame = frame.loc[:, ~frame.columns.duplicated()]
    if frame.empty:
        raise TerrainError("the watershed polygon file holds no polygon", code="E1003")
    if crs is not None:
        if frame.crs is None:
            warn(
                f"{path} declares no CRS; reading its coordinates in {crs}.",
            )
            frame = frame.set_crs(crs)
        else:
            x0, y0, x1, y1 = frame.total_bounds
            looks_geographic = -180 <= x0 and x1 <= 180 and -90 <= y0 and y1 <= 90
            if frame.crs.is_geographic and not looks_geographic:
                warn(
                    f"{path} declares {frame.crs.to_string()}, in degrees, but its coordinates "
                    f"are not degrees; reading them in {crs}.",
                )
                frame = frame.set_crs(crs, allow_override=True)
            elif not _same_crs(frame.crs.to_string(), crs):
                frame = frame.to_crs(crs)
    if frame.crs is not None and frame.crs.is_geographic:
        raise TerrainError("the watershed polygon is in a geographic CRS (degrees)", code="E1003")
    geometries = [clockwise(g) for g in frame.geometry]
    shed = geometries[0] if len(geometries) == 1 else clockwise(frame.geometry.union_all())
    area = float(abs(shed.area))
    if not area > 0.0:
        raise TerrainError("the watershed polygon has no area", code="E1003")
    return shed, area


def _footprint(dem: Raster) -> object:
    """The polygon of the valid cells of the DEM, pixel edges.

    Parameters
    ----------
    dem : Raster
        Routed DEM. From `terrain.delineate._routing_dem`.

    Returns
    -------
    object
        Polygon of the valid cells.

    Raises
    ------
    TerrainError
        When the DEM holds no valid cell.
    """
    if not valid_cells(dem).any():
        raise TerrainError("the DEM holds no valid cell. Give a DEM with elevations", code="E1002")
    return outline_of(valid_cells(dem), dem.transform)


# -- the clipped rasters -----------------------------------------------------------------------


def cut(source: Raster, window_of: object, inside: object, nodata: float | None) -> Raster:
    """Cut a raster to the box of a polygon and mask it.

    The window holds the cells of `source` whose centre lies in the box of `window_of`. Cells
    outside `inside` or without data are set to no-data. The cut keeps the grid and the dtype of the
    source.

    Parameters
    ----------
    source : Raster
        North-up raster to cut. From `terrain.delineate._routing_dem` or set in
        `terrain.delineate.clip_rasters`.
    window_of : object
        Polygon whose box gives the window (shapely). Set in `terrain.delineate.build_site` or
        `terrain.delineate.clip_rasters`.
    inside : object
        Polygon whose cells keep their value (shapely). Set in `terrain.delineate.clip_rasters`.
    nodata : float | None
        Value written on the other cells, None to take that of the source, else `DEM_NODATA`.

    Returns
    -------
    Raster
        Cut raster.

    Raises
    ------
    TerrainError
        When the raster is rotated or the box holds no cell centre.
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
    """Clip the DEM, the conditioned DEM and the pointer to the domain.

    They are clipped by the box, the buffer and the watershed polygon. The DEM clips keep the box of
    the domain as their window.

    Parameters
    ----------
    dem : Raster
        Routed DEM. From `terrain.delineate._routing_dem`.
    conditioned : Raster
        Conditioned DEM, on the same grid. From `terrain.delineate._flow`.
    pointer : Raster
        D8 pointer, on the same grid. From `terrain.delineate._flow`.
    polygons : dict[str, object]
        Outlines of the domain by name. Set in `terrain.delineate.build_site`.

    Returns
    -------
    dict[str, Raster]
        Clipped rasters by name.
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


def _routing_dem(
    options: SiteOptions, dem: Raster, crs: str | None, polygon: object | None = None
) -> tuple[Raster, float]:
    """Prepare the DEM the terrain chain routes.

    It is cropped to the rectangle or to the box of the polygon, then aggregated if [site]
    resolution asks for it. Its resolution comes with it.

    Parameters
    ----------
    options : SiteOptions
        Settings of the site, from `[site]`.
    dem : Raster
        DEM as given. Set in `terrain.delineate.build_site`.
    crs : str | None
        CRS of the project. Set in `terrain.delineate.build_site`.
    polygon : object | None, optional
        Catchment polygon already read, from `terrain.delineate.polygon_catchment`, None to read it
        here.

    Returns
    -------
    dem : Raster
        DEM to route.
    resolution : float
        Its cell size, in m.
    """
    resolution = abs(dem.transform[0])
    routed = dem
    if options.bbox is not None:
        routed = crop(dem, tuple(options.bbox), crs, within=False)
    elif options.polygon is not None:
        union = polygon if polygon is not None else polygon_catchment(options, crs)[0]
        margin = options.dem_window.margin + raw_buffer_distance(
            union, options.buffer, options.buffer_outline
        )
        x0, y0, x1, y1 = (float(v) for v in union.bounds)
        routed = crop(dem, (x0 - margin, y0 - margin, x1 + margin, y1 + margin), crs, within=True)
    target = options.resolution
    same = options.dem_limits.same_cell_tolerance
    if target is not None and abs(target - resolution) > same * resolution:
        return aggregate(routed, float(target), same), float(target)
    return routed, resolution


def _domain_kind(options: SiteOptions) -> str:
    """The word the step stores for the way the domain is given.

    Parameters
    ----------
    options : SiteOptions
        Settings of the site, from `[site]`.

    Returns
    -------
    str
        "synthetic", "outlet", "polygon", "bbox" or "dem".
    """
    if options.synthetic is not None:
        return "synthetic"
    if options.outlet is not None:
        return "outlet"
    if options.polygon is not None:
        return "polygon"
    if options.bbox is not None:
        return "bbox"
    return "dem"


def _metadata(
    options: SiteOptions,
    crs: str,
    epsg: int | None,
    area_km2: float,
    resolution: float,
    shapes: tuple[int, int],
    snapped: tuple[float, float] | None,
    undrained: tuple[int, int] | None,
    inflow: dict[str, int],
    sill: float,
    record: dict[str, str],
) -> dict[str, str]:
    """What the site step stores, every value as a text.

    Parameters
    ----------
    options : SiteOptions
        Settings of the site, from `[site]`.
    crs : str
        CRS of the site. Set in `terrain.delineate.build_site`.
    epsg : int | None
        EPSG code of the CRS, None when it has none. Set in `terrain.delineate.build_site`.
    area_km2 : float
        Area of the domain, in km2. Set in `terrain.delineate.build_site`.
    resolution : float
        Cell size of the routed grid, in m. From `terrain.delineate._routing_dem`.
    shapes : tuple[int, int]
        Number of rows and of columns of the DEM of the site. Set in `terrain.delineate.build_site`.
    snapped : tuple[float, float] | None
        Snapped outlet (x, y), None without an outlet. Set in `terrain.delineate.build_site`.
    undrained : tuple[int, int] | None
        Counts of `terrain.delineate.undrained_cells`, None when not computed. Set in
        `terrain.delineate.build_site`.
    inflow : dict[str, int]
        Inflowing edge cells by side, from `terrain.delineate.edge_inflow`.
    sill : float
        Height of the edge sill in m, from `terrain.delineate.edge_sill`, infinite when none.
    record : dict[str, str]
        Record of the capped breach. From `terrain.delineate._flow`.

    Returns
    -------
    dict[str, str]
        Metadata as text values.
    """
    meta: dict[str, object] = {
        "crs_proj": crs,
        "epsg": epsg,
        "catch_area": area_km2,
        "dem_res": resolution,
    }
    if options.outlet is not None:
        x, y = float(options.outlet[0]), float(options.outlet[1])
        meta |= {"x_outlet": x, "y_outlet": y}
        if snapped is not None:
            meta |= {
                "x_outlet_snapped": snapped[0],
                "y_outlet_snapped": snapped[1],
                "outlet_snap_distance_m": math.hypot(snapped[0] - x, snapped[1] - y),
            }
    meta |= {"catch_def": _domain_kind(options), "conditioning": options.conditioning}
    if undrained is not None:
        meta |= {"dem_cells_without_descent": undrained[0], "dem_strict_pits": undrained[1]}
    if inflow:
        meta["catch_edge_inflow"] = ", ".join(f"{n} {side}" for side, n in inflow.items())
    if math.isfinite(sill):
        meta["catch_edge_sill_m"] = sill
    capped = options.breach_limits
    if capped is not None:
        meta |= {
            "capped_breach_max_depth_m": capped.max_depth,
            "capped_breach_max_distance_m": capped.max_distance,
        }
    out = {key: str(value) for key, value in meta.items() if value is not None}
    return out | record | {"nrow": str(shapes[0]), "ncol": str(shapes[1])}


def synthetic_domain(options: SiteOptions) -> Site:
    """The synthetic site with its polygons, rasters and metadata.

    Parameters
    ----------
    options : SiteOptions
        Settings of the site, from `[site]`, with its `synthetic` table.

    Returns
    -------
    Site
        Synthetic site.
    """
    from shapely.geometry import box

    domain = options.synthetic
    site = synthetic_site(domain, options.crs)
    rows, cols = site.shape
    xmin, ymin = float(domain.corner[0]), float(domain.corner[1])
    square = clockwise(box(xmin, ymin, xmin + float(domain.size[0]), site.ymax))
    # The stored raster files are float32, half the disk of a float64 GeoTIFF; the site
    # of the run keeps its DEM in float64 (`site.dem`).
    rasters = {
        name: Raster(site.dem.astype(np.float32), site.transform, site.crs, DEM_NODATA)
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
        xmin, ymin, xmin + float(domain.size[0]), site.ymax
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


def bare_box(options: SiteOptions) -> Site:
    """The site of a rectangle with no DEM, to load the data that lie in it.

    It has one cell as large as the rectangle, with no altitude, so nothing can be routed nor meshed.

    Parameters
    ----------
    options : SiteOptions
        Settings of the site, from `[site]`, with its `bbox` and its `crs`.

    Returns
    -------
    Site
        Rectangle with its outlines and its area.
    """
    from shapely.geometry import box

    xmin, ymin, xmax, ymax = options.bbox
    square = clockwise(box(xmin, ymin, xmax, ymax))
    names = ("watershed", "watershed_buff", "watershed_box", "watershed_box_buff")
    return Site(
        dem=np.full((1, 1), np.nan),
        xmin=xmin,
        ymax=ymax,
        dx=xmax - xmin,
        dy=ymax - ymin,
        crs=options.crs,
        nodata=DEM_NODATA,
        outline=square,
        polygons={name: square for name in names} | {"watershed_contour": square.boundary},
        metadata={
            "crs_proj": str(options.crs),
            "catch_area": str(square.area / 1e6),
            "catch_def": "bbox",
        },
    )


def _refuse_keys_without_their_domain(options: SiteOptions) -> None:
    """Refuse an outlet or buffer setting that the declared domain would leave unread.

    Parameters
    ----------
    options : SiteOptions
        Settings of the site, from `[site]`.

    Raises
    ------
    ConfigError
        When a snap key is set without outlet, or a buffer without outlet or polygon.
    """
    if options.outlet is not None:
        return
    for key in ("snap_window", "snap_to"):
        if key in options.model_fields_set:
            raise ConfigError(
                f"site.{key} moves an outlet: write site.outlet or delete it", code="E102"
            )
    if options.buffer is not None and options.polygon is None:
        raise ConfigError(
            "site.buffer widens a catchment: write site.outlet or site.polygon, or delete it",
            code="E102",
        )


def build_site(
    options: SiteOptions,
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

    Parameters
    ----------
    options : SiteOptions
        Settings of the site, from `[site]`.
    dem : Raster | None
        DEM to build the site on, None for a synthetic site. From `terrain.corrections.notch` or set
        in `pipeline.site.site_of`.
    engine : Engine
        Terrain engine of `[site]` `terrain_engine`. From `registry.with_plugins`.
    work : Path
        Folder where the engine writes its products, from `pipeline.site.work_of`.
    dem_state : str, optional
        "raw" to condition the DEM, "conditioned" to route it as it is.
    store : Path | None, optional
        Root of the product store, None to compute without it. From `Call.root`.

    Returns
    -------
    Site
        Site of the model.

    Raises
    ------
    ConfigError
        When there is no DEM, or a key would be left unread.
    TerrainError
        When `dem_state` is unknown, `site.crs` differs from the DEM CRS or the terrain work fails.
    """
    # checked here, not on the table: the base file of many sites leaves the outlet to each site
    _refuse_keys_without_their_domain(options)
    if options.synthetic is not None:
        return synthetic_domain(options)
    if dem is None:
        raise ConfigError("[site] without a synthetic site needs a DEM in [data.dem]", code="E102")
    if dem_state not in ("raw", "conditioned"):
        raise TerrainError(f"dem_state {dem_state!r} is not raw or conditioned", code="E1003")
    from rasterio.crs import CRS
    from shapely.geometry import box

    if options.crs and dem.crs and not _same_crs(options.crs, dem.crs):
        raise TerrainError(
            f"site.crs {options.crs!r} differs from the DEM CRS {dem.crs!r}: "
            "reproject the DEM first, or unset site.crs",
            code="E1003",
        )
    crs = options.crs or dem.crs
    if dem.crs is None and crs is not None:
        dem = replace(dem, crs=crs)
    epsg = CRS.from_user_input(crs).to_epsg() if crs else None
    polygon_result = polygon_catchment(options, crs) if options.polygon is not None else None
    routed, resolution = _routing_dem(
        options, dem, crs, polygon=None if polygon_result is None else polygon_result[0]
    )
    outlet = tuple(options.outlet) if options.outlet is not None else None
    check_dem(routed, resolution, outlet, options.dem_limits)
    conditioned, pointer, accumulation, record = _flow(
        routed, options, engine, work, dem_state, store
    )
    undrained = undrained_cells(conditioned) if dem_state == "conditioned" else None
    if undrained is not None and undrained[0]:
        warn(
            f"the DEM is declared conditioned and {undrained[0]} of its cells have no lower "
            f"neighbour ({undrained[1]} pits): the water stops there, and the catchment may too. "
            "Declare it raw to have it conditioned"
        )
    lowered = float(record.get("capped_breach_realised_max_lowering_m", 0.0))
    if (
        record
        and lowered > options.breach_limits.max_depth + options.breach_limits.report_threshold
    ):
        warn(
            f"the breach lowers the DEM by up to {lowered:.2f} m in one cell, more than "
            f"[site.breach] max_depth = {options.breach_limits.max_depth:g} m. max_depth bounds one "
            "path, and several paths may cross a cell: lower it if the cut is too deep"
        )
    snapped, inflow, sill = None, {}, math.inf
    if options.outlet is None and options.polygon is None:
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
        if options.outlet is not None:
            snapped, mask = _snap_and_delineate(options, engine, pointer, resolution, work)
            shed = outline_of(mask, pointer.transform)
            area = float(abs(shed.area))
            inflow = edge_inflow(mask, pointer)
            sill = edge_sill(mask, pointer, routed, conditioned, snapped)
        else:
            shed, area = polygon_result
        numbers = options.buffer_outline
        distance = buffer_distance(shed, options.buffer, resolution, numbers)
        corners = box(*shed.bounds)
        polygons = {
            "watershed": shed,
            "watershed_buff": clockwise(shed.buffer(distance, quad_segs=numbers.circle_segments)),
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
        options,
        crs,
        epsg,
        area / 1e6,
        resolution,
        box_dem.shape,
        snapped,
        undrained,
        inflow,
        sill,
        record,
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
    """The stored rasters of the geographic step, with their pixel centres and CRS marker.

    Parameters
    ----------
    site : Site
        Site, from `terrain.delineate.build_site`.

    Returns
    -------
    dict[str, np.ndarray]
        Values, x and y of the pixel centres and CRS marker of each stored raster, by key.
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


CATCHMENT_TABLES = {
    "catchment": ("watershed", True),
    "catchment_box": ("watershed_box_buff", False),
    "catchment_outline": ("watershed_contour", True),
}
"""Table of a run -> the polygon of the site it holds, and whether it keeps the columns of the raster."""


def geographic_tables(site: Site) -> dict[str, object]:
    """Build the layers of the geographic step: watershed, box and contour.

    The watershed of an outlet and its contour carry FID and VALUE, the box carries `id`.

    Parameters
    ----------
    site : Site
        Site, from `terrain.delineate.build_site`.

    Returns
    -------
    dict[str, object]
        GeoDataFrame of each table, by name.
    """
    import geopandas as gpd

    columns = {"id": [1]}
    if site.metadata.get("catch_def") == "outlet":
        columns = {"FID": [1], "VALUE": [1.0]}
    out: dict[str, object] = {}
    for table, (key, own) in CATCHMENT_TABLES.items():
        geometry = site.polygons.get(key)
        if geometry is not None:
            out[table] = gpd.GeoDataFrame(
                columns if own else {"id": [1]}, geometry=[geometry], crs=site.crs
            )
    return out
