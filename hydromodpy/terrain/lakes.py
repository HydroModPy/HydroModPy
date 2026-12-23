"""Ground that drains directly to each lake on a D8 pointer grid (O'Callaghan and Mark, 1984).

When surface runoff is not explicitly routed through a stream network, each lake receives
runoff from the cells whose D8 flow path reaches that lake first:

    A_k = dx * dy * |{n in catchment, n outside the lakes : first_lake(n) = k}|   [m2]

Lake catchments are therefore disjoint: an upstream lake intercepts everything above it, a
downstream lake receives only the ground between the two, and ground draining out of the grid
without meeting a lake feeds none. The footprint of a lake is not in its area, because the
rain on it is the rainfall of the lake.

Assumptions and units: regular projected DEM grid in metres, Whitebox D8 pointer codes
(`D8_WBT`), lake polygons in the CRS of the pointer, returned areas in m2. A lake smaller
than one DEM pixel falls back to `all_touched=True` so it still claims the pixel it covers.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

import numpy as np

from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.streams import d8_receivers


def burn(polygons, shape: tuple[int, int], transform, *, all_touched: bool = False) -> np.ndarray:
    """Rasterize `(geometry, value)` pairs onto `shape` with affine `transform`, 0 outside.

    Parameters
    ----------
    polygons : Iterable
        Pairs of (geometry, value) to rasterize. Set in `terrain.lakes.lake_catchments` or
        `terrain.reaches.reach_traces`.
    shape : tuple[int, int]
        Number of rows and of columns of the output. From `Raster.shape` or set in
        `terrain.lakes.lake_catchments`.
    transform : affine.Affine
        Affine transform of the output grid. Set in `terrain.lakes.lake_catchments` or
        `terrain.reaches.reach_traces`.
    all_touched : bool, optional
        Mark every pixel a geometry touches, not only those whose centre it covers.

    Returns
    -------
    np.ndarray
        Raster of the values, uint8, 0 outside the geometries.
    """
    from rasterio import features

    return features.rasterize(
        polygons,
        out_shape=shape,
        transform=transform,
        fill=0,
        dtype="uint8",
        all_touched=all_touched,
    )


def lake_catchments(
    pointer: Raster,
    lakes: Mapping[str, object],
    watershed: Sequence[object] = (),
) -> dict[str, float]:
    """Return the ground (m2) that drains to each lake in `lakes` along D8, the lake excluded.

    `watershed` restricts counted cells to the modelled catchment polygons (all grid cells
    when empty). A lake unreachable by any D8 path gets 0.0 m2.

    Parameters
    ----------
    pointer : Raster
        D8 pointer with Whitebox codes on a projected grid in metres. From `Site.pointer`.
    lakes : Mapping[str, object]
        Polygon of each lake by id, in the CRS of the pointer. Set in
        `model.lakes.lake_runoff_areas`.
    watershed : Sequence[object], optional
        Polygons of the modelled catchment that restrict the counted cells, empty for all the grid.
        Set in `model.lakes.lake_runoff_areas`.

    Returns
    -------
    dict[str, float]
        Area in m2 by lake id.
    """
    from affine import Affine

    ids = list(lakes)
    if not ids:
        return {}
    d8 = np.nan_to_num(np.asarray(pointer.values), nan=0.0).astype(np.int64)
    transform = Affine(*pointer.transform)
    shape = d8.shape

    label = np.zeros(shape, dtype=np.int32)
    for number, lake_id in enumerate(ids, start=1):
        lake_cells = burn([(lakes[lake_id], 1)], shape, transform).astype(bool)
        if not lake_cells.any():
            lake_cells = burn([(lakes[lake_id], 1)], shape, transform, all_touched=True).astype(
                bool
            )
        label[lake_cells] = number

    # Lakes and pits act as absorbing sinks; pointer doubling reaches every cell's terminal
    # sink in O(log N) vectorized passes.
    root = d8_receivers(d8)
    pits = root < 0
    root[pits] = np.flatnonzero(pits)
    lake_sink = (label > 0).reshape(-1)
    root[lake_sink] = np.flatnonzero(lake_sink)
    jumped = root[root]
    while not np.array_equal(jumped, root):
        root = jumped
        jumped = root[root]
    owner = label.reshape(-1)[root]

    in_catchment = ~lake_sink
    polygons = [polygon for polygon in watershed if polygon is not None]
    if polygons:
        in_catchment &= (
            burn(((polygon, 1) for polygon in polygons), shape, transform).astype(bool).reshape(-1)
        )

    cell_area_m2 = abs(float(transform.a) * float(transform.e))
    counts = np.bincount(owner[in_catchment], minlength=len(ids) + 1)
    return {lake_id: float(counts[number]) * cell_area_m2 for number, lake_id in enumerate(ids, 1)}
