"""The terrain engine: from a DEM to the catchment of an outlet, on the D8 method.

The steps, in order. The depressions of the DEM are filled or breached (`depressions`). Each
cell then points to its neighbour of steepest descent (O'Callaghan and Mark 1984), a diagonal
counted at its true length. Following these pointers gives the number of cells upstream of
each cell (`drainage`), and the rivers are the cells with enough of them. The catchment of an
outlet is the set of cells whose water reaches it.

Accumulations are in cells or m2, elevations in m.
"""

from __future__ import annotations

from math import ceil, hypot
from pathlib import Path

import numpy as np

from hydromodpy.errors import TerrainError
from hydromodpy.terrain.dem import DEM_NODATA, Raster
from hydromodpy.terrain.engine import D8_WBT, NODATA, Engine

# %% constants
CODES = tuple(sorted(D8_WBT))
"""The D8 codes in ascending order, the order of the steepest descent search."""

PERCENT = 100.0
"""An efficiency raster whose largest value is above 1 is read as percentages."""

BREACH_REACH = 100
"""Longest channel of `breach`, in cells. A depression with no lower ground so near stays."""


# %% conditioning the DEM
def _shift(values: np.ndarray, drow: int, dcol: int, fill: float) -> np.ndarray:
    """Each cell seen from its (drow, dcol) neighbour, `fill` outside the grid.

    Parameters
    ----------
    values : np.ndarray
        Grid (rows, columns). Set in `terrain.numpy_d8._receivers` or `terrain.numpy_d8._steepest`.
    drow : int
        Row offset of the neighbour, positive to the south. Set in `terrain.numpy_d8._receivers` or
        `terrain.numpy_d8._steepest`.
    dcol : int
        Column offset of the neighbour. Set in `terrain.numpy_d8._receivers` or
        `terrain.numpy_d8._steepest`.
    fill : float
        Value where the neighbour is outside the grid.

    Returns
    -------
    np.ndarray
        Grid that holds in each cell the value of that neighbour.
    """
    rows, cols = values.shape
    out = np.full(values.shape, fill, dtype=values.dtype)
    src_rows = slice(max(drow, 0), rows + min(drow, 0))
    src_cols = slice(max(dcol, 0), cols + min(dcol, 0))
    dst_rows = slice(max(-drow, 0), rows + min(-drow, 0))
    dst_cols = slice(max(-dcol, 0), cols + min(-dcol, 0))
    out[dst_rows, dst_cols] = values[src_rows, src_cols]
    return out


def breach_length_cells(max_distance: float, cell: float) -> int:
    """Count the breach length in whole cells.

    `max_distance` m is never breached shorter, so the count of cells is rounded up and never below
    one.

    Parameters
    ----------
    max_distance : float
        Longest breach path, in m.
    cell : float
        Cell size, in m. Set in `terrain.numpy_d8.condition`.

    Returns
    -------
    int
        Number of cells.
    """
    return max(1, ceil(round(max_distance / cell, 9)))


def condition(
    dem: Raster,
    method: str,
    work: Path,
    max_depth: float | None = None,
    max_distance: float | None = None,
) -> Raster:
    """The DEM with its depressions removed, float64 with NaN on no-data.

    `fill` raises each depression to its spill level. `breach` digs a channel through its
    barrier (Lindsay 2016). `capped_breach` digs the channels that remove at most `max_depth` m
    of ground over at most `max_distance` m, then fills the depressions that are left.

    Parameters
    ----------
    dem : Raster
        DEM to route, elevations in m.
    method : str
        `fill`, `breach` or `capped_breach`, from `[site]` conditioning.
    work : Path
        Work folder of the terrain engine, not used here.
    max_depth : float | None, optional
        Largest total lowering of one breach path, summed over its cells, in m, for the
        `capped_breach` method only.
    max_distance : float | None, optional
        Longest breach path, in m, for the `capped_breach` method only.

    Returns
    -------
    Raster
        Conditioned DEM, float64 with NaN on no-data.

    Raises
    ------
    TerrainError
        When the method is unknown, the DEM holds no valid cell or `capped_breach` lacks a limit.
    """
    from hydromodpy.terrain import depressions

    if method not in ("fill", "breach", "capped_breach"):
        raise TerrainError(
            f"conditioning method {method!r} is not fill, breach or capped_breach. Pick one",
            code="E1001",
        )
    valid = np.isfinite(dem.values)
    if dem.nodata is not None:
        valid &= dem.values != dem.nodata
    if not valid.any():
        raise TerrainError("the DEM holds no valid cell. Check the DEM file", code="E1002")
    ground = np.where(valid, dem.values.astype(np.float64), np.nan)
    dx, dy = abs(float(dem.transform[0])), abs(float(dem.transform[4]))
    step = depressions.flat_step(float(ground[valid].max()), dx, dy)
    if method == "breach":
        done = depressions.breach(ground, step, BREACH_REACH)
        return Raster(done, dem.transform, dem.crs, dem.nodata)

    # A ring of cells one metre below the DEM lets the water out through its border, so only
    # the depressions inside are corrected.
    ring = dem.values.dtype.type(ground[valid].min() - 1.0)
    before = np.pad(ground, 1, constant_values=float(ring))
    after = before
    if method == "capped_breach":
        if max_depth is None or max_distance is None:
            raise TerrainError(
                "capped_breach needs max_depth and max_distance. Give both", code="E1003"
            )
        reach = breach_length_cells(max_distance, max(dx, dy))
        after = depressions.breach(before, step, reach, float(max_depth))
    done = depressions.fill(after, step, before)[1:-1, 1:-1]
    return Raster(done, dem.transform, dem.crs, dem.nodata)


# %% pointer and accumulation
def _steepest(dem: np.ndarray, dx: float, dy: float) -> np.ndarray:
    """Compute the D8 code of each valid cell (O'Callaghan and Mark 1984).

    The code is 0 when no neighbour is lower and NODATA on invalid cells. The drop is divided by the
    true distance to the neighbour, so a diagonal wins only when it is steeper per metre.

    Parameters
    ----------
    dem : np.ndarray
        Elevations in m, (rows, columns), NaN on no-data. From `Raster.values`.
    dx : float
        Width of a cell, in m. Set in `terrain.numpy_d8.d8_pointer`.
    dy : float
        Height of a cell, in m. Set in `terrain.numpy_d8.d8_pointer`.

    Returns
    -------
    np.ndarray
        D8 codes, int64.
    """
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
    """Compute the D8 pointer of a conditioned DEM (O'Callaghan and Mark 1984).

    The pointer is int16 in the d8_wbt codes, `NODATA` on no-data cells and 0 on a cell with no
    lower neighbour.

    Parameters
    ----------
    dem : Raster
        Conditioned DEM.
    work : Path
        Work folder of the terrain engine, not used here.

    Returns
    -------
    Raster
        D8 pointer on the grid of the DEM.
    """
    a, _, _, _, e, _ = dem.transform
    codes = _steepest(dem.values, abs(float(a)), abs(float(e)))
    return Raster(codes.astype(np.int16), dem.transform, dem.crs, float(NODATA))


def _receivers(pointer: Raster) -> tuple[np.ndarray, np.ndarray]:
    """Flat index of the cell each cell drains to (-1 for none), and the valid mask.

    Parameters
    ----------
    pointer : Raster
        D8 pointer in the d8_wbt codes, from `terrain.numpy_d8.d8_pointer`.

    Returns
    -------
    receiver : np.ndarray
        Flat index of the cell each cell drains to, -1 for none.
    valid : np.ndarray
        Mask of the cells with data, (rows, columns).
    """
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

    Parameters
    ----------
    receiver : np.ndarray
        Flat index of the receiver of each cell, -1 for none. From `terrain.numpy_d8._receivers`.
    weight : np.ndarray
        Own weight of each cell, flat, cast to int64. Set in `terrain.numpy_d8.accumulation` or
        `terrain.numpy_d8.trace_downstream`.

    Returns
    -------
    np.ndarray
        Accumulated weight of each cell, flat.

    Raises
    ------
    TerrainError
        When the pointer holds a cycle.
    """
    from hydromodpy.terrain import drainage

    total, circling = drainage.accumulate(receiver, weight.astype(np.int64))
    if circling:
        raise TerrainError(
            f"the flow pointer holds a cycle, {circling} cells never drain. "
            "Condition the DEM before the pointer",
            code="E1002",
        )
    return total


def accumulation(pointer: Raster, work: Path, units: str = "cells", log: bool = True) -> Raster:
    """Count the cells upstream of each cell, itself included.

    The values are float32, `NODATA` on no-data cells.

    Parameters
    ----------
    pointer : Raster
        D8 pointer in the d8_wbt codes, from `terrain.numpy_d8.d8_pointer`.
    work : Path
        Work folder of the terrain engine, not used here.
    units : str, optional
        `cells` for a count, `m2` for the count times the cell area.
    log : bool, optional
        True to return the natural logarithm.

    Returns
    -------
    Raster
        Flow accumulation on the grid of the pointer.

    Raises
    ------
    TerrainError
        When `units` is neither `cells` nor `m2`, or the pointer holds a cycle.
    """
    if units not in ("cells", "m2"):
        raise TerrainError(
            f"numpy_d8 accumulates in 'cells' or 'm2', not {units!r}. Pick one", code="E1001"
        )
    receiver, valid = _receivers(pointer)
    flat_valid = valid.ravel()
    counts = _sweep(receiver, flat_valid)
    values = np.where(flat_valid, counts, 0).astype(np.float64).reshape(valid.shape)
    if units == "m2":
        values = values * (abs(pointer.transform[0]) * abs(pointer.transform[4]))
    if log:
        values = np.log(np.where(values > 0.0, values, 1.0))
    values = np.where(valid, values, float(NODATA)).astype(np.float32)
    return Raster(values, pointer.transform, pointer.crs, float(NODATA))


def streams(accumulation: Raster, threshold: float, work: Path) -> Raster:
    """Mark the stream cells, those whose accumulation is above a threshold.

    Parameters
    ----------
    accumulation : Raster
        Flow accumulation in cells, not in logarithm, from `terrain.numpy_d8.accumulation`.
    threshold : float
        Accumulation above which a cell is a stream, in cells.
    work : Path
        Work folder of the terrain engine, not used here.

    Returns
    -------
    Raster
        int16 raster, 1 on stream cells, 0 on the other valid cells, `NODATA` elsewhere.

    Raises
    ------
    TerrainError
        When the threshold is not positive.
    """
    if not threshold > 0.0:
        raise TerrainError(f"a stream threshold is {threshold}. Use a value above 0", code="E1003")
    values = accumulation.values
    valid = np.isfinite(values) & (values != accumulation.nodata)
    marks = np.where(valid, (values > float(threshold)).astype(np.int16), np.int16(NODATA))
    return Raster(marks.astype(np.int16), accumulation.transform, accumulation.crs, float(NODATA))


# %% catchment
def _snap_window(
    ranked: Raster, outlet: tuple[float, float], distance: float, stream: bool
) -> tuple[int, int]:
    """Find the cell the outlet snaps to inside a square window.

    The cell is the one of largest accumulation, ties to the nearest. On a stream raster it is the
    nearest stream cell.

    Parameters
    ----------
    ranked : Raster
        Flow accumulation, or stream raster when `stream` is True. Set in
        `terrain.numpy_d8.delineate`.
    outlet : tuple[float, float]
        Outlet (x, y) before snapping, in m.
    distance : float
        Full side of the square window, in m.
    stream : bool
        True when `ranked` is a stream raster. Set in `terrain.numpy_d8.delineate`.

    Returns
    -------
    row : int
        Row of the snapped cell.
    col : int
        Column of the snapped cell.

    Raises
    ------
    TerrainError
        When the window holds no eligible cell.
    """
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


def delineate(
    pointer: Raster,
    accumulation: Raster,
    outlet: tuple[float, float],
    distance: float,
    work: Path,
    streams: Raster | None = None,
) -> tuple[tuple[float, float], np.ndarray]:
    """Snap an outlet, then mask the cells that drain to it.

    Parameters
    ----------
    pointer : Raster
        D8 pointer in the d8_wbt codes, from `terrain.numpy_d8.d8_pointer`.
    accumulation : Raster
        Flow accumulation, which ranks the cells of the window.
    outlet : tuple[float, float]
        Outlet (x, y) before snapping, in m, from `[site]`.
    distance : float
        Full side of the square snap window, in m, from `[site]` snap_window.
    work : Path
        Work folder of the terrain engine, not used here.
    streams : Raster | None, optional
        Stream raster the outlet snaps onto, None to snap onto the largest accumulation.

    Returns
    -------
    xy : tuple[float, float]
        Snapped outlet (x, y), in m.
    mask : np.ndarray
        Boolean mask of the catchment, (rows, columns).

    Raises
    ------
    TerrainError
        When the distance is not positive or the window holds no eligible cell.
    """
    from hydromodpy.terrain import drainage

    if not distance > 0.0:
        raise TerrainError(f"a snap distance is {distance} m. Use a value above 0", code="E1003")
    from rasterio.transform import Affine, xy

    ranked = streams if streams is not None else accumulation
    row, col = _snap_window(ranked, outlet, distance, streams is not None)
    receiver, _ = _receivers(pointer)
    mask = drainage.upstream(receiver, row * pointer.shape[1] + col).reshape(pointer.shape)
    x, y = xy(Affine(*ranked.transform), row, col)
    return (float(x), float(y)), mask


# %% routing on the pointer
def mass_flux(
    dem: Raster, loading: Raster, efficiency: Raster, absorption: Raster, work: Path
) -> Raster:
    """Route a loading down the D8 pointer with losses.

    Each cell passes its loading, minus its absorption, times its efficiency on to its receiver. The
    result is float32, with the DEM no-data outside.

    Parameters
    ----------
    dem : Raster
        Conditioned DEM that gives the flow directions.
    loading : Raster
        Quantity each cell produces.
    efficiency : Raster
        Share each cell passes on. A raster whose largest value is above 1 is read as percentages.
    absorption : Raster
        Quantity each cell removes, in the unit of `loading`.
    work : Path
        Work folder of the terrain engine, not used here.

    Returns
    -------
    Raster
        Quantity held by each cell, its own loading included.
    """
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
    """Count the seed paths that pass through each cell downstream.

    Parameters
    ----------
    pointer : Raster
        D8 pointer in the d8_wbt codes, from `terrain.numpy_d8.d8_pointer`.
    seeds : Raster
        Raster whose positive cells start a path.
    work : Path
        Work folder of the terrain engine, not used here.

    Returns
    -------
    Raster
        int32 raster of path counts, `NODATA` off every path.
    """
    receiver, valid = _receivers(pointer)
    flat_valid = valid.ravel()
    seed = (np.nan_to_num(seeds.values, nan=0.0) > 0.0).ravel() & flat_valid
    counts = _sweep(receiver, seed)
    # `counts` holds the seeds upstream of a cell, which is the number of paths through it.
    values = np.where(counts.reshape(valid.shape) > 0, counts.reshape(valid.shape), NODATA)
    return Raster(values.astype(np.int32), pointer.transform, pointer.crs, float(NODATA))


# %% registry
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
