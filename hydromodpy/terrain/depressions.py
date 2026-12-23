"""Remove the closed depressions of a DEM, so that water reaches the edge of the grid.

Two ways to treat a depression, a cell (or a flat) with no lower neighbour:

- `breach` digs a channel from the bottom of the depression to a lower cell, along the path
  that removes the least ground (Lindsay 2016, least-cost breaching);
- `fill` raises the depression to its spill level, then gives the flat it leaves a very small
  slope towards its outlet.

Each function reads the DEM as a float64 grid in metres, NaN where there is no data, and
returns a new grid. The loops visit the cells one by one, so numba compiles them. This module
imports numba at its top: import it inside the function that needs it.

Sources
-------
Adapted from WhiteboxTools, by John Lindsay, MIT License (see NOTICE), at commit 3d7c73cf:

- `breach` from breach_depressions_least_cost.rs
  https://github.com/jblindsay/whitebox-tools/blob/3d7c73cf562b6c58d2649c37f570e3e9a90322f2/whitebox-tools-app/src/tools/hydro_analysis/breach_depressions_least_cost.rs
- `fill` from fill_depressions.rs
  https://github.com/jblindsay/whitebox-tools/blob/3d7c73cf562b6c58d2649c37f570e3e9a90322f2/whitebox-tools-app/src/tools/hydro_analysis/fill_depressions.rs

Translated from Rust to Python and reorganised. Changed: NaN stands for no-data, the files and
threads are gone, and the step on a flat is 1e6 times smaller (see `flat_step`).

`_push` and `_pop` follow the binary heap of the Rust standard library (MIT or Apache-2.0),
rewritten from its behaviour: https://doc.rust-lang.org/std/collections/struct.BinaryHeap.html

Lindsay, J. B. (2016). Efficient hybrid breaching-filling sink removal methods for flow path
enforcement in digital elevation models. Hydrological Processes, 30, 846-857.
"""

from __future__ import annotations

import math

import numpy as np

from hydromodpy.terrain.compiled import compiled

DROW = np.array([-1, 0, 1, 1, 1, 0, -1, -1])
"""Row offset of the eight neighbours, clockwise from the north-east."""

DCOL = np.array([1, 1, 1, 0, -1, -1, -1, 0])
"""Column offset of the eight neighbours, in the same order."""

ELEVATION_DIGITS = 15
"""Digits a float64 elevation keeps, the size of the step on a flat."""

UNSEEN, SEEN, OUTSIDE = 0, 1, -1
"""State of a cell during the search of an outlet."""

DRY, FLAT, SLOPED = 0, 1, 2
"""State of a cell of a filled depression: not in one, still flat, given its slope."""


def flat_step(highest: float, dx: float, dy: float) -> float:
    """The drop in m from one cell to the next on a flat: the smallest a float64 holds beside
    the highest elevation, times the cell diagonal. At 100 m on cells of 75 m, 1.07e-10 m."""
    digits = len(str(int(highest)))
    return 1.0 / 10.0 ** (ELEVATION_DIGITS - digits) * math.ceil(math.hypot(dx, dy))


# -- a queue that gives back its lowest cell first --------------------------------------------
#
# `heapq` would do the same work. This one also fixes which of two equal cells comes first, and
# that choice decides the path of a channel across a flat: it keeps the numbers of HydroModPy 2.


@compiled
def _rise(keys, cells, at):
    """Move the entry `at` towards the top while it is lower than its parent."""
    key, cell = keys[at], cells[at]
    while at > 0:
        parent = (at - 1) // 2
        if key >= keys[parent]:
            break
        keys[at], cells[at] = keys[parent], cells[parent]
        at = parent
    keys[at], cells[at] = key, cell


@compiled
def _push(keys, cells, size, key, cell):
    """Add a cell to a queue of `size` entries. Returns the new size."""
    keys[size], cells[size] = key, cell
    _rise(keys, cells, size)
    return size + 1


@compiled
def _pop(keys, cells, size):
    """Take the lowest cell of a queue of `size` entries. Returns its key, the cell and the
    new size."""
    top_key, top_cell = keys[0], cells[0]
    size -= 1
    if size > 0:
        key, cell = keys[size], cells[size]
        at, child = 0, 1
        while child < size:
            if child + 1 < size and keys[child] >= keys[child + 1]:
                child += 1
            keys[at], cells[at] = keys[child], cells[child]
            at, child = child, 2 * child + 1
        keys[at], cells[at] = key, cell
        _rise(keys, cells, at)
    return top_key, top_cell, size


# -- the cells with no lower neighbour --------------------------------------------------------


def _lowest_beside(dem: np.ndarray) -> np.ndarray:
    """The lowest of the eight neighbours of each cell, for a DEM with a ring of NaN around it.
    NaN on the ring and beside a cell with no data, where the water leaves the DEM."""
    rows, cols = dem.shape
    lowest = np.full(dem.shape, np.nan)
    inner = np.full((rows - 2, cols - 2), np.inf)
    for drow, dcol in zip(DROW, DCOL, strict=True):
        beside = dem[1 + drow : rows - 1 + drow, 1 + dcol : cols - 1 + dcol]
        inner = np.minimum(inner, beside)  # NaN wins over any number
    lowest[1:-1, 1:-1] = inner
    return lowest


# -- breach -----------------------------------------------------------------------------------


@compiled
def _dig(out, came_from, steps, row, col, z, step):
    """Lower the cells between the end (row, col) of a path and its pit, of elevation `z`."""
    while came_from[row, col] >= 0:
        back = came_from[row, col]
        row, col = row + DROW[back], col + DCOL[back]
        out[row, col] = min(out[row, col], z - steps[row, col] * step)


@compiled
def _can_drain(out, row, col, z, reach):
    """Whether lower ground, a cell with no data or the edge of the grid lies within `reach`
    cells. Without one of them the search of a channel would visit every cell for nothing."""
    rows, cols = out.shape
    left, right = max(col - reach, 0), min(col + reach + 1, cols)
    for away in range(reach + 1):  # the near rows first, where the answer often is
        for to_row in (row - away, row + away):
            if 0 <= to_row < rows:
                for to_col in range(left, right):
                    if not out[to_row, to_col] >= z:  # NaN too
                        return True
    return False


@compiled
def _breach(out, pits, step, max_steps, max_cost):
    """Dig a channel from each of the `pits`, in this order, in the grid `out`, which has one
    ring of NaN around it."""
    rows, cols = out.shape
    came_from = np.full((rows, cols), -1, dtype=np.int8)  # direction back to the pit
    steps = np.zeros((rows, cols), dtype=np.int32)  # cells between the pit and here
    queued = np.zeros((rows, cols), dtype=np.bool_)
    side = 2 * min(max_steps, max(rows, cols)) + 1
    room = min(rows * cols, side * side) + 1
    costs, cells = np.empty(room), np.empty(room, dtype=np.int64)
    room = min(rows * cols, (side + 2) * (side + 2)) + 1
    touched = np.empty(room, dtype=np.int64)  # the cells to clear before the next pit

    for pit in pits:
        row, col = pit // cols, pit % cols
        z = out[row, col]
        drained = False
        for n in range(8):  # the channel of a lower pit may have drained this one
            if out[row + DROW[n], col + DCOL[n]] < z:
                drained = True
        if drained or not _can_drain(out, row, col, z, max_steps + 1):
            continue

        # Spread from the pit, always from the cell that costs the least digging so far.
        queued[row, col] = True
        size = _push(costs, cells, 0, 0.0, pit)
        touched[0], count = pit, 1
        while size > 0 and not drained:
            cost, cell, size = _pop(costs, cells, size)
            if cost > max_cost:
                break
            row, col = cell // cols, cell % cols
            length = steps[row, col] + 1
            for n in range(8):
                to_row, to_col = row + DROW[n], col + DCOL[n]
                if to_row in (0, rows - 1) or to_col in (0, cols - 1):
                    # The cheapest way out leaves the grid. The ground outside is unknown, so
                    # nothing is dug and the pit stays, a place where water leaves the DEM.
                    drained = True
                    break
                if queued[to_row, to_col]:
                    continue
                if came_from[to_row, to_col] < 0:
                    touched[count] = to_row * cols + to_col
                    count += 1
                steps[to_row, to_col] = length
                came_from[to_row, to_col] = (n + 4) % 8
                channel = z - length * step  # the bed of a channel that reaches this cell
                ground = out[to_row, to_col]
                if ground > channel:
                    queued[to_row, to_col] = True
                    if length <= max_steps:
                        size = _push(
                            costs, cells, size, cost + (ground - channel), to_row * cols + to_col
                        )
                else:  # lower ground, or no data: the channel ends here
                    _dig(out, came_from, steps, to_row, to_col, z, step)
                    drained = True
                    break
        for cell in touched[:count]:
            row, col = cell // cols, cell % cols
            queued[row, col], came_from[row, col], steps[row, col] = False, -1, 0


def breach(dem: np.ndarray, step: float, max_steps: int, max_cost: float = math.inf) -> np.ndarray:
    """The DEM with a channel dug from each depression to lower ground.

    `max_steps` is the longest channel in cells. `max_cost` is the most ground one channel may
    remove, the sum in m of what each of its cells loses. A depression beyond these limits stays.
    """
    out = np.pad(dem, 1, constant_values=np.nan)
    lowest = _lowest_beside(out)
    pits = np.flatnonzero(out <= lowest)
    # From the lowest pit to the highest: the channel of a low pit often drains higher ones.
    pits = pits[np.argsort(-out.ravel()[pits], kind="stable")[::-1]]
    # A pit is first raised to just under its lowest neighbour, which shortens its channel.
    out.ravel()[pits] = lowest.ravel()[pits] - step
    _breach(out, pits, step, max_steps, max_cost)
    return out[1:-1, 1:-1]


# -- fill -------------------------------------------------------------------------------------


@compiled
def _flood(out, start, state, levels, cells):
    """Let the water rise from the cell `start` until it spills. Returns the outlets, the cells
    it spills from, and their level. Every cell the water reached is left `SEEN`."""
    cols = out.shape[1]
    outlets = [start]
    outlets.pop()
    spill = np.inf
    size = _push(levels, cells, 0, out[start // cols, start % cols], start)
    state[start // cols, start % cols] = SEEN
    while size > 0:
        z, cell, size = _pop(levels, cells, size)
        if z > spill:
            break
        row, col = cell // cols, cell % cols
        spills = False
        for n in range(8):
            to_row, to_col = row + DROW[n], col + DCOL[n]
            if state[to_row, to_col] != UNSEEN:
                continue
            beside = out[to_row, to_col]
            if spill == np.inf and beside < z:
                spill = z  # the first outlet
                spills = True
            elif spill < np.inf and not spills and (beside < z or np.isnan(beside)):
                spills = True  # another outlet at the same level
            elif beside == z if spill < np.inf else beside >= z:
                state[to_row, to_col] = SEEN
                size = _push(levels, cells, size, beside, to_row * cols + to_col)
        if spills:
            outlets.append(cell)
    return outlets, spill


@compiled
def _raise_to_spill(out, sources, spill, state, flats):
    """Raise the flooded cells to the level `spill`, from the cells `sources` inwards, and
    clear their state."""
    cols = out.shape[1]
    queue = list(sources)
    at = 0
    while at < len(queue):
        row, col = queue[at] // cols, queue[at] % cols
        at += 1
        for n in range(8):
            to_row, to_col = row + DROW[n], col + DCOL[n]
            if state[to_row, to_col] == SEEN:
                state[to_row, to_col] = UNSEEN
                queue.append(to_row * cols + to_col)
                if out[to_row, to_col] <= spill:
                    out[to_row, to_col] = spill
                    flats[to_row, to_col] = FLAT


@compiled
def _slope_flats(out, dem, outlets, step, flats, levels, cells):
    """Give each filled flat a slope to its outlets: one `step` up per cell away from them,
    along the lowest ground of the original DEM first."""
    rows, cols = out.shape
    # Raising the depressions closed some outlets: keep the ones with lower ground beside them.
    waiting = 0
    out_levels = np.empty(len(outlets) + 1)
    out_cells = np.empty(len(outlets) + 1, dtype=np.int64)
    for cell in outlets[::-1]:
        row, col = cell // cols, cell % cols
        for n in range(8):
            if out[row + DROW[n], col + DCOL[n]] < out[row, col]:
                waiting = _push(out_levels, out_cells, waiting, out[row, col], cell)
                break

    while waiting > 0:
        _, cell, waiting = _pop(out_levels, out_cells, waiting)
        row, col = cell // cols, cell % cols
        if flats[row, col] == SLOPED:
            continue
        level = out[row, col]
        flats[row, col] = SLOPED
        same_level = [cell]
        while waiting > 0 and out_levels[0] == level:
            _, cell, waiting = _pop(out_levels, out_cells, waiting)
            flats[cell // cols, cell % cols] = SLOPED
            same_level.append(cell)

        size = 0
        for cell in same_level:
            row, col = cell // cols, cell % cols
            z = out[row, col]
            for n in range(8):
                to_row, to_col = row + DROW[n], col + DCOL[n]
                if flats[to_row, to_col] != SLOPED and out[to_row, to_col] == z:
                    out[to_row, to_col] = z + step
                    flats[to_row, to_col] = SLOPED
                    size = _push(levels, cells, size, dem[to_row, to_col], to_row * cols + to_col)
        while size > 0:
            _, cell, size = _pop(levels, cells, size)
            row, col = cell // cols, cell % cols
            higher = out[row, col] + step
            for n in range(8):
                to_row, to_col = row + DROW[n], col + DCOL[n]
                if flats[to_row, to_col] != SLOPED and level <= out[to_row, to_col] < higher:
                    out[to_row, to_col] = higher
                    flats[to_row, to_col] = SLOPED
                    size = _push(levels, cells, size, dem[to_row, to_col], to_row * cols + to_col)


@compiled
def _fill(out, closed, dem, step):
    """Fill the depressions of the cells `closed`, in this order, in the grid `out`, which has
    a ring of NaN around it."""
    rows, cols = out.shape
    state = np.full((rows, cols), UNSEEN, dtype=np.int8)
    state[0, :] = state[-1, :] = OUTSIDE
    state[:, 0] = state[:, -1] = OUTSIDE
    flats = np.full((rows, cols), DRY, dtype=np.int8)
    levels, cells = np.empty(rows * cols), np.empty(rows * cols, dtype=np.int64)
    outlets = [0]
    outlets.pop()
    for start in closed:
        if flats[start // cols, start % cols] == FLAT:
            continue  # inside a depression that is filled already
        found, spill = _flood(out, start, state, levels, cells)
        if len(found) > 0:
            _raise_to_spill(out, found, spill, state, flats)
            outlets.extend(found)
        else:  # no way out: leave the ground as it is
            _raise_to_spill(out, [start], -np.inf, state, flats)
    _slope_flats(out, dem, outlets, step, flats, levels, cells)


def fill(ground: np.ndarray, step: float, dem: np.ndarray | None = None) -> np.ndarray:
    """The ground with each depression raised to its spill level, plus a slope of `step` m per
    cell towards the outlet. Across a flat, the water follows the low places of `dem`, the DEM
    before any correction, `ground` itself when None."""
    before = np.pad(ground if dem is None else dem, 1, constant_values=np.nan)
    out = np.pad(ground, 1, constant_values=np.nan)
    closed = np.flatnonzero(out <= _lowest_beside(out))
    closed = closed[np.argsort(out.ravel()[closed], kind="stable")[::-1]]  # the highest first
    _fill(out, closed, before, step)
    return out[1:-1, 1:-1]
