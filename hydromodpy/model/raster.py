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
    """Sample count per cell side: `points_per_pixel` in each pixel across the median cell.

    Parameters
    ----------
    grid : Grid
        Mesh whose median cell area sets the side of a cell, from `pipeline.mesh.mesh_of`.
    pixel_size : float
        Width of a pixel, in the unit of the grid coordinates. From `model.raster._pixel_size`.
    sampling : CellSampling
        How a cell reads the pixels, `sampling` of the property. From `PropertyValue.sampling`.

    Returns
    -------
    int
        Number of points along a side of a cell, `fewest_points` when the pixel size or the cell
        side cannot be used.
    """
    side = float(np.sqrt(np.median(geometry(grid).areas)))
    if not np.isfinite(pixel_size) or pixel_size <= 0.0 or not np.isfinite(side):
        return sampling.fewest_points
    wanted = np.ceil(sampling.points_per_pixel * side / pixel_size)
    return int(np.clip(wanted, sampling.fewest_points, sampling.most_points))


def _transformer(grid_crs: str | None, map_crs: str | None):
    """Build the transformer from the CRS of the grid to the CRS of the raster.

    Parameters
    ----------
    grid_crs : str | None
        CRS of the grid, None when the grid declares none. From `Grid.crs`.
    map_crs : str | None
        CRS of the raster, None when the file declares none. From `Raster.crs`.

    Returns
    -------
    pyproj.Transformer | None
        Transformer with x before y, None when a CRS is missing or both are the same.
    """
    if not grid_crs or not map_crs:
        return None
    from pyproj import CRS, Transformer

    if CRS.from_user_input(grid_crs) == CRS.from_user_input(map_crs):
        return None
    return Transformer.from_crs(grid_crs, map_crs, always_xy=True)


def _pixel_size(raster: Raster, to_map) -> float:
    """Compute the pixel size of a raster in the coordinates of the grid.

    Parameters
    ----------
    raster : Raster
        Property raster to measure. Set in `model.properties.map_properties`.
    to_map : pyproj.Transformer | None
        Transformer from the grid CRS to the raster CRS, None when they need no conversion. From
        `model.raster._transformer`.

    Returns
    -------
    float
        Smaller side of a pixel without a transformer, else side of a square pixel of the same mean
        area in the grid CRS.
    """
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

    Parameters
    ----------
    grid : Grid
        Mesh that receives the values, from `pipeline.mesh.mesh_of`.
    raster : Raster
        Property raster from `[data.maps]`, read in its own CRS.
    mean : str
        Name of the mean, a key of `MEANS`: "arithmetic", "geometric" or "harmonic". Set in
        `model.properties._map_one`.
    name : str
        Name of the map, used in the refusal message. From `PropertyValue.map`.
    sampling : CellSampling, optional
        How a cell reads the pixels, `sampling` of the property. From `PropertyValue.sampling`.

    Returns
    -------
    np.ndarray
        One value per cell, in the unit of the raster, NaN where no sample is valid.

    Raises
    ------
    ConfigError
        When a geometric or harmonic mean meets a value of 0 or less (E101).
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
