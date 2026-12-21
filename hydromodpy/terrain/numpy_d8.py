"""A reference terrain engine in numpy, with no flow-routing dependency.

It serves the seven members of the terrain port with the same codes as Whitebox, so a
test or a user without Whitebox can run a site. It only fills depressions. The fill is the
priority flood of Wang and Liu, with each cell raised one float32 above its flood
predecessor, so no plateau survives into the pointer. Whitebox keeps the plateaus and
resolves them later, so the two engines can differ on a flat area.

Every number comes from the v2 numpy engine, in the same order of operations:

- the pointer takes the steepest descent over the codes in ascending order and keeps a
  neighbour only on a strict improvement, so an exact tie goes to the lowest code;
- an accumulation is an integer count, then float64, then the area and the log if asked,
  then float32.
"""

from __future__ import annotations

from collections import deque
from heapq import heapify, heappop, heappush
from math import hypot
from pathlib import Path

import numpy as np

from hydromodpy.errors import TerrainError
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.engine import D8_WBT, NODATA, Engine

CODES = tuple(sorted(D8_WBT))
"""The D8 codes in ascending order, the order of the steepest descent search."""

PERCENT = 100.0
"""An efficiency raster whose largest value is above 1 is read as percentages."""


def _refuse(message: str, code: str) -> TerrainError:
    return TerrainError(message, code=code)


def _shift(values: np.ndarray, drow: int, dcol: int, fill: float) -> np.ndarray:
    """Each cell seen from its (drow, dcol) neighbour, `fill` outside the grid."""
    rows, cols = values.shape
    out = np.full(values.shape, fill, dtype=values.dtype)
    src_rows = slice(max(drow, 0), rows + min(drow, 0))
    src_cols = slice(max(dcol, 0), cols + min(dcol, 0))
    dst_rows = slice(max(-drow, 0), rows + min(-drow, 0))
    dst_cols = slice(max(-dcol, 0), cols + min(-dcol, 0))
    out[dst_rows, dst_cols] = values[src_rows, src_cols]
    return out


def condition(
    dem: Raster,
    method: str,
    work: Path,
    max_depth: float | None = None,
    max_distance: float | None = None,
) -> Raster:
    """Fill the depressions of a DEM, float64 with NaN on no-data, float32 values.

    Wang and Liu flood from the edges of the data, always from the lowest open cell. The
    heap is ordered by (elevation, row, column), so the pop order does not depend on the
    order of the pushes. Each cell is raised at least one float32 step above the cell it
    was reached from. On a surface with no plateau that step never binds.
    """
    if method != "fill":
        shown = "capped breach" if method == "capped_breach" else repr(method)
        raise _refuse(
            f"numpy_d8 conditions with fill; {shown} is not implemented. "
            "Use dem_correc_type = 'fill' or terrain_engine = 'whitebox_workflows'",
            "E1001",
        )
    valid = np.isfinite(dem.values)
    rows, cols = valid.shape
    filled = np.where(valid, dem.values, 0.0).astype(np.float32)
    # A cell starts the flood when it sits on the grid edge or beside a no-data cell.
    padded = np.pad(valid, 1, constant_values=False)
    beside_hole = np.zeros(valid.shape, dtype=bool)
    for drow in (-1, 0, 1):
        for dcol in (-1, 0, 1):
            if drow or dcol:
                beside_hole |= ~padded[1 + drow : 1 + drow + rows, 1 + dcol : 1 + dcol + cols]
    seeds = np.flatnonzero((valid & beside_hole).ravel())
    flat = filled.ravel().tolist()
    visited = bytearray((~valid).ravel().tobytes())
    heap = [(flat[i], i) for i in seeds.tolist()]
    for _, i in heap:
        visited[i] = 1
    heapify(heap)
    steps = [(drow, dcol) for code in CODES for drow, dcol in (D8_WBT[code],)]
    infinity = np.float32(np.inf)
    while heap:
        elevation, index = heappop(heap)
        floor = float(np.nextafter(np.float32(elevation), infinity))
        row, col = divmod(index, cols)
        for drow, dcol in steps:
            nrow, ncol = row + drow, col + dcol
            if not (0 <= nrow < rows and 0 <= ncol < cols):
                continue
            neighbour = nrow * cols + ncol
            if visited[neighbour]:
                continue
            visited[neighbour] = 1
            raised = max(flat[neighbour], floor)
            flat[neighbour] = raised
            heappush(heap, (raised, neighbour))
    result = np.asarray(flat, dtype=np.float32).reshape(valid.shape).astype(np.float64)
    result[~valid] = np.nan
    return Raster(result, dem.transform, dem.crs, dem.nodata)


def _steepest(dem: np.ndarray, dx: float, dy: float) -> np.ndarray:
    """The D8 code of each valid cell, 0 when no neighbour is lower, NODATA elsewhere."""
    valid = np.isfinite(dem)
    codes = np.full(dem.shape, NODATA, dtype=np.int64)
    codes[valid] = 0
    best = np.zeros(dem.shape, dtype=np.float64)
    ground = np.where(valid, dem, 0.0)
    with np.errstate(invalid="ignore"):
        for code in CODES:
            drow, dcol = D8_WBT[code]
            lower = _shift(ground, drow, dcol, np.inf)
            there = _shift(valid, drow, dcol, False)
            slope = (ground - lower) / hypot(dcol * dx, drow * dy)
            better = valid & there & (slope > best)
            best = np.where(better, slope, best)
            codes = np.where(better, code, codes)
    return codes


def d8_pointer(dem: Raster, work: Path) -> Raster:
    """The D8 pointer of a conditioned DEM, int16, `NODATA` on no-data cells."""
    a, _, _, _, e, _ = dem.transform
    codes = _steepest(dem.values, abs(float(a)), abs(float(e)))
    return Raster(codes.astype(np.int16), dem.transform, dem.crs, float(NODATA))


def _receivers(pointer: Raster) -> tuple[np.ndarray, np.ndarray]:
    """Flat index of the cell each cell drains to (-1 for none), and the valid mask."""
    codes = pointer.values
    valid = codes != NODATA
    if pointer.nodata is not None:
        valid &= codes != pointer.nodata
    rows, cols = codes.shape
    receiver = np.full(codes.shape, -1, dtype=np.int64)
    here = np.arange(rows * cols, dtype=np.int64).reshape(codes.shape)
    for code in CODES:
        drow, dcol = D8_WBT[code]
        target_valid = _shift(valid, drow, dcol, False)
        # `_shift` reads a neighbour, so the receiver of a cell is the cell it is shifted to.
        inside = np.zeros(codes.shape, dtype=bool)
        r0, r1 = max(-drow, 0), rows - max(drow, 0)
        c0, c1 = max(-dcol, 0), cols - max(dcol, 0)
        inside[r0:r1, c0:c1] = True
        hit = valid & (codes == code) & inside & target_valid
        receiver[hit] = (here + drow * cols + dcol)[hit]
    return receiver.ravel(), valid


def _sweep(receiver: np.ndarray, weight: np.ndarray) -> np.ndarray:
    """Weight of each cell plus the weight of every cell that drains through it.

    The topological sweep of Kahn, one wave of cells with nothing upstream at a time. The
    sums are integers, so the result does not depend on the order of the waves.
    """
    total = weight.astype(np.int64)
    pending = np.bincount(receiver[receiver >= 0], minlength=total.size)
    wave = np.flatnonzero((pending == 0) & (weight >= 0))
    settled = 0
    while wave.size:
        settled += wave.size
        target = receiver[wave]
        moves = target >= 0
        target = target[moves]
        np.add.at(total, target, total[wave[moves]])
        np.add.at(pending, target, -1)
        touched = np.unique(target)
        wave = touched[pending[touched] == 0]
    cells = int(np.count_nonzero(weight >= 0))
    if settled != cells:
        raise _refuse(
            f"the flow pointer holds a cycle, {cells - settled} cells never drain. "
            "Condition the DEM before the pointer",
            "E1002",
        )
    return total


def accumulation(pointer: Raster, work: Path, units: str = "cells", log: bool = True) -> Raster:
    """Upstream count of each cell, itself included, float32, `NODATA` on no-data cells."""
    if units not in ("cells", "catchment area"):
        raise _refuse(
            f"numpy_d8 accumulates in 'cells' or 'catchment area', not {units!r}. Pick one",
            "E1001",
        )
    receiver, valid = _receivers(pointer)
    flat_valid = valid.ravel()
    counts = _sweep(receiver, np.where(flat_valid, 1, -1))
    values = np.where(flat_valid, counts, 0).astype(np.float64).reshape(valid.shape)
    if units == "catchment area":
        values = values * (abs(pointer.transform[0]) * abs(pointer.transform[4]))
    if log:
        values = np.log(np.where(values > 0.0, values, 1.0))
    values = np.where(valid, values, float(NODATA)).astype(np.float32)
    return Raster(values, pointer.transform, pointer.crs, float(NODATA))


def streams(accumulation: Raster, threshold: float, work: Path) -> Raster:
    """1 on the cells whose accumulation is above `threshold`, 0 on other cells, int16.

    The accumulation must hold counts, not their log, or the threshold picks other cells.
    """
    if not threshold > 0.0:
        raise _refuse(f"a stream threshold is {threshold}. Use a value above 0", "E1003")
    values = accumulation.values
    valid = np.isfinite(values) & (values != accumulation.nodata)
    marks = np.where(valid, (values > float(threshold)).astype(np.int16), np.int16(NODATA))
    return Raster(marks.astype(np.int16), accumulation.transform, accumulation.crs, float(NODATA))


def _cell_of(transform: tuple[float, ...], x: float, y: float) -> tuple[int, int]:
    from rasterio.transform import Affine, rowcol

    row, col = rowcol(Affine(*transform), x, y)
    return int(row), int(col)


def _centre(transform: tuple[float, ...], row: int, col: int) -> tuple[float, float]:
    from rasterio.transform import Affine, xy

    x, y = xy(Affine(*transform), row, col)
    return float(x), float(y)


def _snap_window(
    ranked: Raster, outlet: tuple[float, float], distance: float, stream: bool
) -> tuple[int, int]:
    """The cell of the largest accumulation (or the nearest stream) of the snap window.

    The window is a square of half-width floor(distance / (2 * cell size)) cells per axis,
    the one Whitebox searches. Ties on the accumulation go to the nearest cell, then to the
    lowest (row, column), so two identical requests snap onto the same cell.
    """
    x, y = outlet
    dx, dy = abs(float(ranked.transform[0])), abs(float(ranked.transform[4]))
    row0, col0 = _cell_of(ranked.transform, x, y)
    reach_rows, reach_cols = int(distance // (2.0 * dy)), int(distance // (2.0 * dx))
    values = ranked.values
    rows, cols = values.shape
    best: tuple[float, ...] | None = None
    for row in range(row0 - reach_rows, row0 + reach_rows + 1):
        for col in range(col0 - reach_cols, col0 + reach_cols + 1):
            if not (0 <= row < rows and 0 <= col < cols):
                continue
            value = values[row, col]
            if not np.isfinite(value) or value == ranked.nodata:
                continue
            if stream and not value > 0.0:
                continue
            cx, cy = _centre(ranked.transform, row, col)
            gap = hypot(cx - x, cy - y)
            candidate = (gap, row, col) if stream else (-float(value), gap, row, col)
            if best is None or candidate < best:
                best = candidate
    if best is None:
        what = "cell of the stream network" if stream else "data cell"
        raise _refuse(
            f"snapping the outlet at ({x}, {y}) found no {what} in a window of {distance} m. "
            "Move the outlet or raise snap_dist",
            "E1002",
        )
    return int(best[-2]), int(best[-1])


def _upstream(receiver: np.ndarray, start: int, shape: tuple[int, int]) -> np.ndarray:
    """Mask of the cells that drain through the flat cell `start`, itself included."""
    drained = np.flatnonzero(receiver >= 0)
    order = drained[np.argsort(receiver[drained], kind="stable")]
    first = np.searchsorted(receiver[order], np.arange(receiver.size + 1))
    inside = np.zeros(receiver.size, dtype=bool)
    inside[start] = True
    queue = deque([start])
    while queue:
        cell = queue.popleft()
        for donor in order[first[cell] : first[cell + 1]].tolist():
            if not inside[donor]:
                inside[donor] = True
                queue.append(donor)
    return inside.reshape(shape)


def delineate(
    pointer: Raster,
    accumulation: Raster,
    outlet: tuple[float, float],
    distance: float,
    work: Path,
    streams: Raster | None = None,
) -> tuple[tuple[float, float], np.ndarray]:
    """Snap an outlet inside a square window, then the mask of the cells that drain to it.

    The window ranks the accumulation, or picks the nearest cell of `streams` (Jenson
    snap) when it is given. The accumulation must keep the order of the counts, as a log
    does. The snapped outlet is the centre of the chosen cell.
    """
    if not distance > 0.0:
        raise _refuse(f"a snap distance is {distance} m. Use a value above 0", "E1003")
    ranked = streams if streams is not None else accumulation
    row, col = _snap_window(ranked, outlet, distance, streams is not None)
    receiver, _ = _receivers(pointer)
    mask = _upstream(receiver, row * pointer.shape[1] + col, pointer.shape)
    return _centre(ranked.transform, row, col), mask


def mass_flux(
    dem: Raster, loading: Raster, efficiency: Raster, absorption: Raster, work: Path
) -> Raster:
    """The D8 mass flux of a loading, float32, the DEM no-data outside.

    A cell holds its loading plus what its donors send. It sends downhill the held mass
    minus its absorption, times its efficiency, with no floor at zero. An efficiency
    raster whose largest value is above 1 is read as percentages. The pointer is the one
    of `d8_pointer` on `dem`, which should be depression free.
    """
    pointer = d8_pointer(dem, work)
    receiver, valid = _receivers(pointer)
    flat_valid = valid.ravel()
    share = np.where(valid, efficiency.values, 0.0).astype(np.float64)
    if share.max() > 1.0:
        share = share / PERCENT
    send = share.ravel()
    lose = np.where(valid, absorption.values, 0.0).astype(np.float64).ravel()
    # Whitebox holds the mass of a cell in float32 and sends it on in float64, so does this.
    held = np.where(valid, loading.values, 0.0).astype(np.float32).ravel()
    pending = np.bincount(receiver[receiver >= 0], minlength=held.size)
    wave = np.flatnonzero((pending == 0) & flat_valid)
    while wave.size:
        target = receiver[wave]
        moves = target >= 0
        target = target[moves]
        np.add.at(held, target, ((held[wave] - lose[wave]) * send[wave])[moves].astype(np.float32))
        np.add.at(pending, target, -1)
        touched = np.unique(target)
        wave = touched[pending[touched] == 0]
    nodata = dem.nodata if dem.nodata is not None else -9999.0
    values = np.where(valid, held.reshape(valid.shape), nodata).astype(np.float32)
    return Raster(values, dem.transform, dem.crs, float(nodata))


def trace_downstream(pointer: Raster, seeds: Raster, work: Path) -> Raster:
    """Number of seed paths through each cell, int32, `NODATA` off every path.

    A seed is a cell of `seeds` above 0. Its path goes down the pointer and ends on a cell
    with no direction, on the grid edge, or before a no-data cell. Paths that meet add up.
    """
    receiver, valid = _receivers(pointer)
    flat_valid = valid.ravel()
    seed = (np.nan_to_num(seeds.values, nan=0.0) > 0.0).ravel() & flat_valid
    counts = _sweep(receiver, np.where(flat_valid, seed.astype(np.int64), -1))
    # `counts` holds the seeds upstream of a cell, which is the number of paths through it.
    values = np.where(counts.reshape(valid.shape) > 0, counts.reshape(valid.shape), NODATA)
    return Raster(values.astype(np.int32), pointer.transform, pointer.crs, float(NODATA))


ENGINE = Engine(
    condition=condition,
    d8_pointer=d8_pointer,
    accumulation=accumulation,
    streams=streams,
    delineate=delineate,
    mass_flux=mass_flux,
    trace_downstream=trace_downstream,
)

TERRAIN_ENGINES = {"numpy_d8": ENGINE}
