"""The cells of a grid read on a property map: one value per cell from the pixels it covers.

A cell takes the mean of the map at points spread evenly over its area, whatever its shape.
The points are read in the CRS of the map, so a map in another CRS than the grid is read
where it lies and its pixels are never resampled. A point outside the map or on a no-data
pixel holds no value, and a cell with no point left holds NaN.
"""

from __future__ import annotations

import numpy as np

from hydromodpy.errors import ConfigError
from hydromodpy.grid import Grid, geometry
from hydromodpy.model.supports import grid_points
from hydromodpy.terrain.dem import Raster

POINTS_PER_SIDE = (4, 16)
"""Fewest and most sample points along a side of a cell, so 16 to 256 points per cell."""

CELLS_PER_BATCH = 4096
"""Cells sampled at once: a batch holds at most a million points."""

MEANS = {
    "arithmetic": (np.asarray, np.asarray),
    "geometric": (np.log, np.exp),
    "harmonic": (np.reciprocal, np.reciprocal),
}
"""Each mean as the transform its values are averaged under, then the inverse of it."""


def points_per_side(grid: Grid, pixel_size: float) -> int:
    """Sample points along a side of a cell: about two per pixel the median cell spans."""
    side = float(np.sqrt(np.median(geometry(grid).areas)))
    if not np.isfinite(pixel_size) or pixel_size <= 0.0 or not np.isfinite(side):
        return POINTS_PER_SIDE[0]
    return int(np.clip(np.ceil(2.0 * side / pixel_size), *POINTS_PER_SIDE))


def _transformer(grid_crs: str | None, map_crs: str | None):
    """The transform from the grid CRS to the map CRS, None when they are one or unknown."""
    if not grid_crs or not map_crs:
        return None
    from pyproj import CRS, Transformer

    if CRS.from_user_input(grid_crs) == CRS.from_user_input(map_crs):
        return None
    return Transformer.from_crs(grid_crs, map_crs, always_xy=True)


def _pixel_size(raster: Raster, to_map) -> float:
    """The side of a pixel in the units of the grid."""
    if to_map is None:
        return float(min(abs(raster.transform[0]), abs(raster.transform[4])))
    xmin, ymin, xmax, ymax = raster.bounds
    x, y = to_map.transform((xmin, xmin, xmax, xmax), (ymin, ymax, ymin, ymax), direction="INVERSE")
    rows, cols = raster.shape
    return float(np.sqrt((max(x) - min(x)) * (max(y) - min(y)) / (rows * cols)))


def raster_cells(grid: Grid, raster: Raster, *, mean: str, name: str) -> np.ndarray:
    """The map `raster` on each cell of `grid`, as the `mean` of the pixels it covers.

    The result is in the unit of the map, NaN on a cell the map gives no value. A geometric or
    harmonic mean refuses a value at or below zero.
    """
    values = np.asarray(raster.values, dtype=float).copy()
    if raster.nodata is not None:
        values[values == float(raster.nodata)] = np.nan
    a, _, c, _, e, f = raster.transform
    to_map = _transformer(grid.crs, raster.crs)
    n = points_per_side(grid, _pixel_size(raster, to_map))
    forward, inverse = MEANS[mean]
    n_cells = len(grid.cells)
    sums, counts = np.zeros(n_cells), np.zeros(n_cells)
    for start in range(0, n_cells, CELLS_PER_BATCH):
        cells = np.arange(start, min(start + CELLS_PER_BATCH, n_cells))
        index, x, y = grid_points(grid, cells, n)
        if to_map is not None:
            x, y = to_map.transform(x, y)
        col = np.floor((np.asarray(x) - c) / abs(a)).astype(np.int64)
        row = np.floor((f - np.asarray(y)) / abs(e)).astype(np.int64)
        inside = (col >= 0) & (col < values.shape[1]) & (row >= 0) & (row < values.shape[0])
        sampled = np.full(col.shape, np.nan)
        sampled[inside] = values[row[inside], col[inside]]
        read = np.isfinite(sampled)
        if mean != "arithmetic" and np.any(sampled[read] <= 0.0):
            below = np.unique(index[read][sampled[read] <= 0.0]).size
            raise ConfigError(
                f"The map {name!r} holds a value at or below zero under {below} cell(s), and a "
                f"{mean} mean takes positive values only. Write mean = 'arithmetic', or set "
                "those pixels to nodata",
                code="E101",
            )
        sums += np.bincount(index[read], weights=forward(sampled[read]), minlength=n_cells)
        counts += np.bincount(index[read], minlength=n_cells)
    out = np.full(n_cells, np.nan)
    held = counts > 0
    out[held] = inverse(sums[held] / counts[held])
    return out
