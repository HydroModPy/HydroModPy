"""Zonal averages of a property raster onto the cells of a mesh.

Each cell aggregates the raster values at an even midpoint lattice over its area:
- arithmetic mean: sum(v) / N, for storage and directional parameters;
- geometric mean: exp(sum(ln v) / N), effective conductivity in 2D isotropic log-normal
  media (Matheron 1967);
- harmonic mean: N / sum(1 / v), effective conductivity across layers in series.

Sample points are projected into the raster CRS so pixels are never resampled. Points outside
the raster or on nodata are ignored; cells with no valid sample return NaN. Units match the
input raster.
"""

from __future__ import annotations

import numpy as np

from hydromodpy.errors import ConfigError
from hydromodpy.grid import Grid, geometry
from hydromodpy.model.supports import CellSampling, grid_points
from hydromodpy.terrain.dem import Raster

CELLS_PER_BATCH = 4096  # caps memory at ~1e6 sample points per batch
MEANS = {
    "arithmetic": (np.asarray, np.asarray),
    "geometric": (np.log, np.exp),
    "harmonic": (np.reciprocal, np.reciprocal),
}


def points_per_side(grid: Grid, pixel_size: float, sampling: CellSampling) -> int:
    """Sample count per cell side: `points_per_pixel` in each pixel across the median cell."""
    side = float(np.sqrt(np.median(geometry(grid).areas)))
    if not np.isfinite(pixel_size) or pixel_size <= 0.0 or not np.isfinite(side):
        return sampling.fewest_points
    wanted = np.ceil(sampling.points_per_pixel * side / pixel_size)
    return int(np.clip(wanted, sampling.fewest_points, sampling.most_points))


def _transformer(grid_crs: str | None, map_crs: str | None):
    if not grid_crs or not map_crs:
        return None
    from pyproj import CRS, Transformer

    if CRS.from_user_input(grid_crs) == CRS.from_user_input(map_crs):
        return None
    return Transformer.from_crs(grid_crs, map_crs, always_xy=True)


def _pixel_size(raster: Raster, to_map) -> float:
    if to_map is None:
        return float(min(abs(raster.transform[0]), abs(raster.transform[4])))
    xmin, ymin, xmax, ymax = raster.bounds
    x, y = to_map.transform((xmin, xmin, xmax, xmax), (ymin, ymax, ymin, ymax), direction="INVERSE")
    rows, cols = raster.shape
    return float(np.sqrt((max(x) - min(x)) * (max(y) - min(y)) / (rows * cols)))


def raster_cells(
    grid: Grid,
    raster: Raster,
    *,
    mean: str,
    name: str,
    sampling: CellSampling = CellSampling(),
) -> np.ndarray:
    """Aggregate `raster` onto each cell of `grid` using `mean`, in raster units.

    Cells with no valid sample return NaN. Geometric and harmonic means require strictly
    positive values and raise ConfigError (E101) otherwise.
    """
    values = np.asarray(raster.values, dtype=float).copy()
    if raster.nodata is not None:
        values[values == float(raster.nodata)] = np.nan
    a, _, c, _, e, f = raster.transform
    to_map = _transformer(grid.crs, raster.crs)
    n_pts = points_per_side(grid, _pixel_size(raster, to_map), sampling)
    forward, inverse = MEANS[mean]
    n_cells = len(grid.cells)
    sums, counts = np.zeros(n_cells), np.zeros(n_cells)
    for start in range(0, n_cells, CELLS_PER_BATCH):
        cells = np.arange(start, min(start + CELLS_PER_BATCH, n_cells))
        index, x, y = grid_points(grid, cells, n_pts)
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
                f"Map {name!r} has non-positive values under {below} cell(s) for a {mean} mean; "
                "use mean='arithmetic' or mask those pixels as nodata.",
                code="E101",
            )
        sums += np.bincount(index[read], weights=forward(sampled[read]), minlength=n_cells)
        counts += np.bincount(index[read], minlength=n_cells)
    out = np.full(n_cells, np.nan)
    held = counts > 0
    out[held] = inverse(sums[held] / counts[held])
    return out
