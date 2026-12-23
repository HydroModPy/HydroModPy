"""The height of the ground above the nearest stream (HAND), on the DEM.

HAND, the height above the nearest drainage of Nobre et al. (2011), is the elevation of a pixel
less the elevation of the first stream pixel its water reaches. A low value marks the valley
bottoms, where the water table is close to the ground, so `[[mesh.zones]] above_stream` refines
the mesh there.
"""

from __future__ import annotations

import heapq
import math

import numpy as np

from hydromodpy.errors import MeshError
from hydromodpy.terrain.engine import D8_WBT
from hydromodpy.terrain.routing import DescentNumbers

# The eight D8 offsets in row-major order, the order in which a tie goes to the first.
_EIGHT = tuple(sorted(D8_WBT.values()))


def height_above_stream(
    elevation: np.ndarray,
    streams: np.ndarray,
    dx: float,
    dy: float,
    fill_rise: float = DescentNumbers().fill_rise,
) -> np.ndarray:
    """The height in m of each pixel above the first stream pixel it drains to.

    This is the height above the nearest drainage of Nobre et al. (2011). A pixel drains
    along the steepest descent of a copy of the DEM whose depressions are filled by a
    priority flood (Barnes, Lehman and Mulla 2014) seeded on the stream pixels and on the
    edge of the valid pixels. The heights are read on the DEM itself, and a pixel below
    the stream it drains to gets 0. `elevation` is row 0 north, NaN or below -9000 where it
    has none. A flooded pixel is raised `fill_rise` m above the level it is reached from, so it
    has a neighbour to drain to, also on a flat. A pixel that reaches no stream, or has no elevation, is NaN.

    Parameters
    ----------
    elevation : np.ndarray
        Elevations of the DEM in m, (rows, columns), row 0 at the north, NaN or below -9000 where
        there is none. From `Site.dem`.
    streams : np.ndarray
        Boolean mask of the stream pixels on the grid of the DEM, from `mesh.sizing.stream_pixels`.
    dx : float
        Width of a pixel, in m. From `RasterGrid.dx`.
    dy : float
        Height of a pixel, in m. From `RasterGrid.dy`.
    fill_rise : float, optional
        Rise in m above the level a flooded pixel is reached from, so it has a neighbour to drain
        to, from `[[mesh.zones]]`.

    Returns
    -------
    np.ndarray
        Height in m of each pixel, NaN where it reaches no stream or has no elevation.

    Raises
    ------
    MeshError
        When the two grids differ in shape or no stream pixel lies on the DEM.
    """
    from scipy.ndimage import binary_dilation

    z = np.asarray(elevation, dtype=float)
    stream = np.asarray(streams, dtype=bool)
    if z.ndim != 2 or stream.shape != z.shape:
        raise MeshError(
            f"the elevation {z.shape} and the stream pixels {stream.shape} differ in shape: "
            "give both on the grid of the DEM",
            code="E303",
        )
    valid = np.isfinite(z) & (z > -9000.0)
    stream = stream & valid
    if not stream.any():
        raise MeshError(
            "no stream pixel lies on the DEM, so the height above it is undefined: "
            "check the traced river network",
            code="E303",
        )
    edge = (
        valid
        & binary_dilation(
            np.pad(~valid, 1, constant_values=True), structure=np.ones((3, 3), dtype=bool)
        )[1:-1, 1:-1]
    )
    filled = _filled(z, valid, stream | edge, float(fill_rise))
    receiver = _steepest_receiver(filled, valid, float(dx), float(dy))
    root = _first_stream(receiver, stream.ravel())
    reached = np.flatnonzero(valid.ravel() & stream.ravel()[root])
    height = np.full(z.size, np.nan)
    flat = z.ravel()
    height[reached] = np.maximum(flat[reached] - flat[root[reached]], 0.0)
    return height.reshape(z.shape)


def _filled(z: np.ndarray, valid: np.ndarray, seeds: np.ndarray, fill_rise: float) -> np.ndarray:
    """The elevation with its depressions filled, by a priority flood that starts at `seeds`.

    The flood always goes on from the lowest pixel it has reached. A neighbour as low or lower
    is on a flat or in a depression, and is raised just above it.

    Parameters
    ----------
    z : np.ndarray
        Elevations in m, (rows, columns). From `Site.dem`.
    valid : np.ndarray
        Mask of the pixels with an elevation. Set in `terrain.hand.height_above_stream`.
    seeds : np.ndarray
        Mask of the pixels the flood starts from, the stream pixels and the edge of the valid ones.
        Set in `terrain.hand.height_above_stream`.
    fill_rise : float
        Rise in m added to a pixel as low as or lower than the level it is reached from. Set in
        `mesh.sizing.refinement_regions`.

    Returns
    -------
    np.ndarray
        Filled elevations in m.
    """
    nrow, ncol = z.shape
    width = ncol + 2
    padded = np.zeros((nrow + 2, width))
    padded[1:-1, 1:-1] = np.where(valid, z, 0.0)
    level = padded.ravel().tolist()
    closed_mask = np.ones((nrow + 2, width), dtype=bool)
    closed_mask[1:-1, 1:-1] = ~valid
    closed = bytearray(closed_mask.ravel().astype(np.uint8).tobytes())
    seed_mask = np.zeros((nrow + 2, width), dtype=bool)
    seed_mask[1:-1, 1:-1] = seeds
    heap = []
    for index in np.flatnonzero(seed_mask).tolist():
        heap.append((level[index], index))
        closed[index] = 1
    heapq.heapify(heap)
    offsets = [dr * width + dc for dr, dc in _EIGHT]
    pop, push = heapq.heappop, heapq.heappush
    while heap:
        height, index = pop(heap)
        for offset in offsets:
            neighbour = index + offset
            if closed[neighbour]:
                continue
            closed[neighbour] = 1
            if level[neighbour] <= height:
                level[neighbour] = height + fill_rise
            push(heap, (level[neighbour], neighbour))
    return np.asarray(level).reshape(nrow + 2, width)[1:-1, 1:-1]


def _steepest_receiver(filled: np.ndarray, valid: np.ndarray, dx: float, dy: float) -> np.ndarray:
    """The flat index of the neighbour each pixel drains to, the steepest way down, -1 without one.

    Parameters
    ----------
    filled : np.ndarray
        Filled elevations in m, (rows, columns). From `terrain.hand._filled`.
    valid : np.ndarray
        Mask of the pixels with an elevation. Set in `terrain.hand.height_above_stream`.
    dx : float
        Width of a pixel, in m. From `RasterGrid.dx`.
    dy : float
        Height of a pixel, in m. From `RasterGrid.dy`.

    Returns
    -------
    np.ndarray
        Flat index of the pixel each pixel drains to, -1 without one.
    """
    nrow, ncol = filled.shape
    surface = np.where(valid, filled, np.inf)
    padded = np.pad(surface, 1, constant_values=np.inf)
    index = np.arange(nrow * ncol).reshape(nrow, ncol)
    receiver = np.full((nrow, ncol), -1, dtype=np.int64)
    best = np.zeros((nrow, ncol))
    for dr, dc in _EIGHT:
        neighbour = padded[1 + dr : 1 + dr + nrow, 1 + dc : 1 + dc + ncol]
        with np.errstate(invalid="ignore"):
            slope = (surface - neighbour) / math.hypot(dr * dy, dc * dx)
        steeper = valid & (slope > best)
        receiver[steeper] = index[steeper] + dr * ncol + dc
        best[steeper] = slope[steeper]
    return receiver.ravel()


def _first_stream(receiver: np.ndarray, stream: np.ndarray) -> np.ndarray:
    """The first stream pixel each pixel reaches, or the pixel where its path ends.

    Each pass doubles the length of the paths, so a path of n pixels takes log2(n) passes.

    Parameters
    ----------
    receiver : np.ndarray
        Flat index of the pixel each pixel drains to, -1 without one. From
        `terrain.hand._steepest_receiver`.
    stream : np.ndarray
        Flattened mask of the stream pixels. Set in `terrain.hand.height_above_stream`.

    Returns
    -------
    np.ndarray
        Flat index of the pixel each path stops at.
    """
    step = np.where(stream | (receiver < 0), np.arange(receiver.size), receiver)
    while True:
        jumped = step[step]
        if np.array_equal(jumped, step):
            return step
        step = jumped
