"""The discharge and the solute mass that the seepage of a mesh carries downstream on the DEM.

A run gives one value per mesh cell, a discharge in m3/s or a solute mass in mass/s. The
DEM raster is usually not at the mesh resolution, so the value of a cell is spread on the
DEM pixels the cell covers, each pixel taking an equal share: the sum of the load on the
DEM is then the sum over the mesh cells, a cell larger than a pixel is split between its
pixels and a cell smaller than a pixel is not lost, it gives its whole value to the pixel
of its centre. The load of every pixel is then routed down the D8 paths of the conditioned
DEM with `Engine.mass_flux` at full efficiency and no absorption, so the routing is
conservative: the load that passes through the outlet cell of a catchment is the sum of
the loads of its cells. No decay and no loss happen on the way; a solute that reacts,
settles or is taken up in the stream needs another model than this one.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np

from hydromodpy.errors import TerrainError
from hydromodpy.grid import Grid, locate
from hydromodpy.terrain.dem import DEM_NODATA, Raster
from hydromodpy.terrain.engine import Engine


def _pixel_centres(dem: Raster) -> np.ndarray:
    """(rows * cols, 2) of the x, y of the centre of each pixel, row 0 at the north."""
    a, _, c, _, e, f = dem.transform
    rows, cols = dem.shape
    xs = c + (np.arange(cols) + 0.5) * a
    ys = f + (np.arange(rows) + 0.5) * e
    xx, yy = np.meshgrid(xs, ys)
    return np.column_stack([xx.ravel(), yy.ravel()])


def _pixel_of_points(dem: Raster, points: np.ndarray) -> np.ndarray:
    """Flat pixel index of each (x, y) point, -1 outside the raster."""
    a, _, c, _, e, f = dem.transform
    rows, cols = dem.shape
    pts = np.atleast_2d(np.asarray(points, dtype="float64"))[:, :2]
    col = np.floor((pts[:, 0] - c) / a)
    row = np.floor((pts[:, 1] - f) / e)
    inside = (col >= 0) & (col < cols) & (row >= 0) & (row < rows)
    return np.where(inside, row * cols + col, -1).astype(np.int64)


def _valid_pixels(dem: Raster) -> np.ndarray:
    """The pixels of the DEM that hold an elevation."""
    valid = np.isfinite(dem.values)
    if dem.nodata is not None:
        valid &= dem.values != dem.nodata
    return valid


def dem_cell_of_pixels(grid: Grid, dem: Raster) -> np.ndarray:
    """The mesh cell under the centre of each DEM pixel, (rows, cols) int64, -1 outside the mesh."""
    return locate(grid, _pixel_centres(dem)).reshape(dem.shape)


def spread_on_dem(grid: Grid, dem: Raster, values: np.ndarray) -> Raster:
    """One value per mesh cell spread on the DEM pixels, conservative.

    The value of a cell is shared equally between the pixels whose centre lies in the cell. A
    cell smaller than a pixel may hold no pixel centre: the pixel of its own centre takes the
    whole value. Only the pixels that hold an elevation take a share, for the others route
    nothing, so the sum of the raster is the sum of `values`. A cell with a load and no such
    pixel is refused, its load would be lost.
    """
    values = np.asarray(values, dtype="float64")
    if values.shape != (grid.n_cells,):
        raise TerrainError(
            f"the values hold {values.size} cells and the mesh {grid.n_cells}, "
            "give one value per mesh cell",
            code="E1003",
        )
    if not np.all(np.isfinite(values)):
        raise TerrainError(
            f"{np.count_nonzero(~np.isfinite(values))} mesh cells hold a load that is not finite, "
            "which would spoil every pixel downstream; give 0 to a cell that releases nothing",
            code="E1003",
        )
    valid = _valid_pixels(dem).ravel()
    cell_of_pixel = np.where(valid, dem_cell_of_pixels(grid, dem).ravel(), -1)
    covered = np.bincount(cell_of_pixel[cell_of_pixel >= 0], minlength=grid.n_cells)
    centre_pixel = _pixel_of_points(dem, grid.centres)
    centre_pixel = np.where((centre_pixel >= 0) & valid[centre_pixel], centre_pixel, -1)
    small = (covered == 0) & (centre_pixel >= 0)
    lost = np.flatnonzero((covered == 0) & ~small & (values != 0.0))
    if lost.size:
        raise TerrainError(
            f"the DEM has no elevation under {lost.size} mesh cells that hold a load (the first "
            f"is {lost[0]}), widen the DEM or shrink the mesh",
            code="E1002",
        )
    loading = np.zeros(valid.size)
    has_cell = cell_of_pixel >= 0
    cells = cell_of_pixel[has_cell]
    loading[has_cell] = values[cells] / covered[cells]
    np.add.at(loading, centre_pixel[small], values[small])  # several small cells in one pixel
    nodata = dem.nodata if dem.nodata is not None else DEM_NODATA
    pixels = np.where(valid, loading, nodata)
    return Raster(pixels.reshape(dem.shape), dem.transform, dem.crs, nodata)


def downstream_loads(
    grid: Grid,
    dem: Raster,
    engine: Engine,
    discharge: np.ndarray,
    mass: np.ndarray,
    work: Path,
) -> tuple[Raster, Raster]:
    """The discharge and the mass that pass through each DEM cell, routed down the D8 paths.

    `discharge` and `mass` hold one value per mesh cell, in m3/s and mass/s. Each is
    spread on the pixels of the conditioned DEM (`spread_on_dem`) and routed with
    `engine.mass_flux` at full efficiency and no absorption, so the routing is
    conservative, with no decay and no loss on the way. The returned rasters hold, in
    each DEM cell, the load of the cell itself plus everything that drains through it,
    so the outlet cell of a catchment carries the sum of the loads of its cells.
    """
    filled = engine.condition(dem, "fill", work)
    ones = Raster(np.ones(dem.shape), dem.transform, dem.crs, dem.nodata)
    zeros = Raster(np.zeros(dem.shape), dem.transform, dem.crs, dem.nodata)
    routed = [
        engine.mass_flux(filled, spread_on_dem(grid, filled, values), ones, zeros, work)
        for values in (discharge, mass)
    ]
    return routed[0], routed[1]


def stream_concentration(discharge: Raster, mass: Raster) -> Raster:
    """Mean concentration of the water that passes through each DEM cell: mass over discharge.

    NaN where the discharge is zero, there is no water and no mean concentration. Same
    transform, CRS and no-data as the discharge raster.
    """
    q = np.asarray(discharge.values, dtype="float64")
    m = np.asarray(mass.values, dtype="float64")
    if q.shape != m.shape:
        raise TerrainError(
            f"the discharge raster is {q.shape} and the mass raster {m.shape}. "
            "Route them on the same DEM",
            code="E1003",
        )
    conc = np.full(q.shape, np.nan)
    np.divide(m, q, out=conc, where=q > 0.0)
    return Raster(conc, discharge.transform, discharge.crs, discharge.nodata)
