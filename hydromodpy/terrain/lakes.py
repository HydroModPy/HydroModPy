"""The area each lake drains on the D8 grid of the regional flow products.

Without a stream network the catchment runoff has no route to a lake, so each lake is fed
directly with its own share of the basin runoff, rate times area. That area is the one the
lake drains. Giving every lake the whole basin would count the runoff once per lake.

A cell belongs to the first lake its D8 path meets. A lake sitting downstream of another
takes the ground between the two, not the ground the upper lake already drains. The upper
lake's own outflow is the water that travels on, and it reaches the lower lake through the
outlets the user declared. The shares are disjoint, so they sum to the part of the basin
that drains to a lake. The ground below the last lake feeds none.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

import numpy as np

from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.streams import d8_receivers

MAX_JUMPS = 64
"""Pointer jumps before the walk stops. 2**64 steps exceed any raster."""


def burn(polygons, shape: tuple[int, int], transform, *, all_touched: bool = False) -> np.ndarray:
    """Rasterize `(geometry, value)` pairs, 0 outside, as a uint8 grid."""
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
    """Return, per lake id, the area in m2 whose D8 path ends in that lake first.

    `lakes` maps an id to its polygon, in the CRS of the pointer. `watershed` is a list of
    polygons that restrict the count to the modelled catchment, none for the whole grid.
    A lake no D8 path reaches holds an area of zero. A footprint smaller than a cell takes
    the cells it touches.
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
        mine = burn([(lakes[lake_id], 1)], shape, transform).astype(bool)
        if not mine.any():
            mine = burn([(lakes[lake_id], 1)], shape, transform, all_touched=True).astype(bool)
        label[mine] = number
    sink = label > 0

    # A lake cell is where the walk ends: what falls in stays in.
    root = d8_receivers(d8)
    pits = root < 0
    root[pits] = np.flatnonzero(pits)
    root[sink.reshape(-1)] = np.flatnonzero(sink.ravel())
    for _ in range(MAX_JUMPS):
        jumped = root[root]
        if np.array_equal(jumped, root):
            break
        root = jumped
    owner = label.reshape(-1)[root]

    counted = np.ones(owner.size, dtype=bool)
    polygons = [polygon for polygon in watershed if polygon is not None]
    if polygons:
        counted = burn(((polygon, 1) for polygon in polygons), shape, transform)
        counted = counted.astype(bool).reshape(-1)

    cell_area = abs(float(transform.a) * float(transform.e))
    counts = np.bincount(owner[counted], minlength=len(ids) + 1)
    return {lake_id: float(counts[number]) * cell_area for number, lake_id in enumerate(ids, 1)}
