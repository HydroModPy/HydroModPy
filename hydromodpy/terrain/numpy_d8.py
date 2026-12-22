"""A reference terrain engine in numpy, with no flow-routing dependency.

The D8 pointer is the steepest descent of O'Callaghan and Mark 1984: each cell
points to the neighbour with the largest drop per metre of distance, diagonals
counted at their true length. The fill is the priority-flood of Wang and Liu
2006: the border cells seed a heap and every flooded cell is raised to just above
the cell it flooded from, so no cell is left below its outlet. Accumulations are
in cells or m2, elevations in m.
"""

from __future__ import annotations

from collections import deque
from heapq import heapify, heappop, heappush
from math import hypot
from pathlib import Path

import numpy as np

from hydromodpy.errors import TerrainError
from hydromodpy.terrain.dem import DEM_NODATA, Raster
from hydromodpy.terrain.engine import D8_WBT, NODATA, Engine

CODES = tuple(sorted(D8_WBT))
"""The D8 codes in ascending order, the order of the steepest descent search."""

PERCENT = 100.0
"""An efficiency raster whose largest value is above 1 is read as percentages."""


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
    """Fill the depressions of a DEM with the priority flood of Wang and Liu 2006,
    float64 with NaN on no-data: every closed depression raised to its spill level,
    the border cells left as they are."""
    if method != "fill":
        raise TerrainError(
            f"numpy_d8 conditions with fill, not {method!r}. Use conditioning = 'fill' "
            "or terrain_engine = 'whitebox_workflows'",
            code="E1001",
        )
    valid = np.isfinite(dem.values)
    rows, cols = valid.shape
    filled = np.where(valid, dem.values, 0.0)
    padded = np.pad(valid, 1, constant_values=False)
    beside_hole = np.zeros(valid.shape, dtype=bool)
    for drow in (-1, 0, 1):
        for dcol in (-1, 0, 1):
            if drow or dcol:
                beside_hole |= ~padded[1 + drow : 1 + drow + rows, 1 + dcol : 1 + dcol + cols]
    flat = filled.ravel().tolist()
    visited = bytearray((~valid).ravel().tobytes())
    heap = [(flat[i], i) for i in np.flatnonzero((valid & beside_hole).ravel()).tolist()]
    for _, i in heap:
        visited[i] = 1
    heapify(heap)
    steps = [D8_WBT[code] for code in CODES]
    while heap:
        elevation, index = heappop(heap)
        # strictly above the cell it flooded from, so the pointer of a flooded cell
        # never rests on an equal or higher neighbour
        floor = float(np.nextafter(elevation, np.inf))
        row, col = divmod(index, cols)
        for drow, dcol in steps:
            nrow, ncol = row + drow, col + dcol
            if not (0 <= nrow < rows and 0 <= ncol < cols):
                continue
            neighbour = nrow * cols + ncol
            if visited[neighbour]:
                continue
            visited[neighbour] = 1
            flat[neighbour] = raised = max(flat[neighbour], floor)
            heappush(heap, (raised, neighbour))
    result = np.asarray(flat).reshape(valid.shape)
    result[~valid] = np.nan
    return Raster(result, dem.transform, dem.crs, dem.nodata)


def _steepest(dem: np.ndarray, dx: float, dy: float) -> np.ndarray:
    """The D8 code of each valid cell (O'Callaghan and Mark 1984), 0 when no neighbour
    is lower, NODATA elsewhere. The drop is divided by the true distance to the
    neighbour, so a diagonal wins only when it is steeper per metre."""
    # float64, so equal slopes compare exactly and a tie breaks on the code order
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
    """The D8 pointer of a conditioned DEM (O'Callaghan and Mark 1984), int16 in the
    d8_wbt codes, `NODATA` on no-data cells, 0 on a cell with no lower neighbour."""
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
    """Weight of each cell plus the weight of every cell that drains through it, in
    topological order from the cells that drain to nothing upstream."""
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
        raise TerrainError(
            f"the flow pointer holds a cycle, {cells - settled} cells never drain. "
            "Condition the DEM before the pointer",
            code="E1002",
        )
    return total


def accumulation(pointer: Raster, work: Path, units: str = "cells", log: bool = True) -> Raster:
    """The upstream count of each cell, itself included: in cells, or in m2 when `units`
    is "m2" (the count times the cell area), float32, logarithm when `log`, `NODATA` on
    no-data cells."""
    if units not in ("cells", "m2"):
        raise TerrainError(
            f"numpy_d8 accumulates in 'cells' or 'm2', not {units!r}. Pick one", code="E1001"
        )
    receiver, valid = _receivers(pointer)
    flat_valid = valid.ravel()
    counts = _sweep(receiver, np.where(flat_valid, 1, -1))
    values = np.where(flat_valid, counts, 0).astype(np.float64).reshape(valid.shape)
    if units == "m2":
        values = values * (abs(pointer.transform[0]) * abs(pointer.transform[4]))
    if log:
        values = np.log(np.where(values > 0.0, values, 1.0))
    values = np.where(valid, values, float(NODATA)).astype(np.float32)
    return Raster(values, pointer.transform, pointer.crs, float(NODATA))


def streams(accumulation: Raster, threshold: float, work: Path) -> Raster:
    """The stream raster: 1 on the cells whose accumulation is above `threshold`
    cells, int16, `NODATA` off the valid cells."""
    if not threshold > 0.0:
        raise TerrainError(f"a stream threshold is {threshold}. Use a value above 0", code="E1003")
    values = accumulation.values
    valid = np.isfinite(values) & (values != accumulation.nodata)
    marks = np.where(valid, (values > float(threshold)).astype(np.int16), np.int16(NODATA))
    return Raster(marks.astype(np.int16), accumulation.transform, accumulation.crs, float(NODATA))


def _snap_window(
    ranked: Raster, outlet: tuple[float, float], distance: float, stream: bool
) -> tuple[int, int]:
    """The cell the outlet snaps to inside a square window of `distance` m around it:
    the cell of the largest accumulation, ties to the nearest; on a stream raster, the
    nearest stream cell."""
    from rasterio.transform import Affine, rowcol

    x, y = outlet
    a, _, c, _, e, f = ranked.transform
    dx, dy = abs(float(a)), abs(float(e))
    row0, col0 = (int(v) for v in rowcol(Affine(*ranked.transform), x, y))
    rows, cols = ranked.values.shape
    rw = np.arange(row0 - int(distance // (2.0 * dy)), row0 + int(distance // (2.0 * dy)) + 1)
    cw = np.arange(col0 - int(distance // (2.0 * dx)), col0 + int(distance // (2.0 * dx)) + 1)
    rw = rw[(rw >= 0) & (rw < rows)]
    cw = cw[(cw >= 0) & (cw < cols)]
    values = ranked.values[np.ix_(rw, cw)]
    ok = np.isfinite(values) & (values != ranked.nodata)
    if stream:
        ok &= values > 0.0
    if not ok.any():
        what = "cell of the stream network" if stream else "data cell"
        raise TerrainError(
            f"snapping the outlet at ({x}, {y}) found no {what} in a window of {distance} m. "
            "Move the outlet or raise site.snap_window",
            code="E1002",
        )
    rr, cc = np.nonzero(ok)
    gap = np.hypot(c + (cw[cc] + 0.5) * a - x, f + (rw[rr] + 0.5) * e - y)
    rank = gap if stream else -values[rr, cc].astype(np.float64)
    first = np.lexsort((rw[rr], cw[cc], gap, rank))[0]
    return int(rw[rr[first]]), int(cw[cc[first]])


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
    """Snap an outlet inside a square window of `distance` m, then the mask of the cells
    that drain to the snapped cell. Returns the snapped (x, y) and the basin mask."""
    if not distance > 0.0:
        raise TerrainError(f"a snap distance is {distance} m. Use a value above 0", code="E1003")
    from rasterio.transform import Affine, xy

    ranked = streams if streams is not None else accumulation
    row, col = _snap_window(ranked, outlet, distance, streams is not None)
    receiver, _ = _receivers(pointer)
    mask = _upstream(receiver, row * pointer.shape[1] + col, pointer.shape)
    return xy(Affine(*ranked.transform), row, col), mask


def mass_flux(
    dem: Raster, loading: Raster, efficiency: Raster, absorption: Raster, work: Path
) -> Raster:
    """The D8 mass flux of a loading: each cell passes (loading - absorption) times the
    efficiency on to its receiver along the D8 pointer, float32, the DEM no-data
    outside. An efficiency raster whose largest value is above 1 is read as percentages."""
    pointer = d8_pointer(dem, work)
    receiver, valid = _receivers(pointer)
    flat_valid = valid.ravel()
    share = np.where(valid, efficiency.values, 0.0).astype(np.float64)
    if share.max() > 1.0:
        share = share / PERCENT
    send = share.ravel()
    lose = np.where(valid, absorption.values, 0.0).astype(np.float64).ravel()
    held = np.where(valid, loading.values, 0.0).astype(np.float64).ravel()
    pending = np.bincount(receiver[receiver >= 0], minlength=held.size)
    wave = np.flatnonzero((pending == 0) & flat_valid)
    while wave.size:
        target = receiver[wave]
        moves = target >= 0
        target = target[moves]
        np.add.at(held, target, (held[wave] - lose[wave])[moves] * send[wave][moves])
        np.add.at(pending, target, -1)
        touched = np.unique(target)
        wave = touched[pending[touched] == 0]
    nodata = dem.nodata if dem.nodata is not None else DEM_NODATA
    values = np.where(valid, held.reshape(valid.shape), nodata).astype(np.float32)
    return Raster(values, dem.transform, dem.crs, float(nodata))


def trace_downstream(pointer: Raster, seeds: Raster, work: Path) -> Raster:
    """The number of seed paths that pass through each cell, downstream along the D8
    pointer, int32, `NODATA` off every path."""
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
