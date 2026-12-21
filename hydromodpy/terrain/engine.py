"""The terrain port: seven functions on rasters that a terrain engine provides.

An engine is an `Engine` of seven functions. The two engines of the library are
`whitebox.ENGINE` (Whitebox Workflows, the default) and `numpy_d8.ENGINE` (a reference
engine in numpy that only fills). A package adds one through the entry-point group
`hydromodpy.terrain.engine`, whose object is an `Engine`.

Conventions every engine keeps, because the products and the tests read them:

- a D8 pointer is int16 in the `d8_wbt` convention of Whitebox (1 NE, 2 E, 4 SE, 8 S,
  16 SW, 32 W, 64 NW, 128 N), 0 on a cell with no lower neighbour, `NODATA` outside;
- an accumulation is float32, in cells (or m2), as is or as its natural log, `NODATA`
  outside;
- a mask is a boolean array on the grid of its pointer.

Every function takes a `work` folder for the scratch files an engine may need and
leaves nothing in it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

NODATA = -32768
"""No-data value of a pointer, an accumulation and a stream raster."""

D8_WBT = {
    1: (-1, 1),
    2: (0, 1),
    4: (1, 1),
    8: (1, 0),
    16: (1, -1),
    32: (0, -1),
    64: (-1, -1),
    128: (-1, 0),
}
"""(row, column) offset of the receiver of each D8 code, `d8_wbt` convention."""

METHODS = ("fill", "breach", "capped_breach")
"""DEM conditioning methods of [geographic] dem_correc_type."""


@dataclass(frozen=True)
class Engine:
    """The seven members of the terrain port.

    condition(dem, method, work, max_depth=None, max_distance=None) -> Raster
        The conditioned DEM, float64, NaN on no-data. `method` is one of METHODS; an
        engine refuses one it does not serve with a TerrainError.
    d8_pointer(dem, work) -> Raster
        The D8 pointer of a conditioned DEM.
    accumulation(pointer, work, units="cells", log=True) -> Raster
        The upstream count (or area) of each cell, itself included.
    streams(accumulation, threshold, work) -> Raster
        1 on the cells whose accumulation (not a log) is above `threshold`, 0 elsewhere.
    delineate(pointer, accumulation, outlet, distance, work, streams=None) -> ((x, y), mask)
        Move the outlet inside a square window of side `distance` metres, onto the largest
        accumulation, or onto the nearest stream cell when `streams` is given (Jenson
        snap), then the mask of the cells that drain to it.
    mass_flux(dem, loading, efficiency, absorption, work) -> Raster
        The D8 mass flux of a loading along the pointer of `dem`.
    trace_downstream(pointer, seeds, work) -> Raster
        The D8 flow paths that leave each seed cell (seeds > 0), down to the edge.
    """

    condition: Callable
    d8_pointer: Callable
    accumulation: Callable
    streams: Callable
    delineate: Callable
    mass_flux: Callable
    trace_downstream: Callable
