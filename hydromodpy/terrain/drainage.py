"""Follow the water from cell to cell on a D8 grid: what a cell receives, what drains to it.

A D8 grid is read here as its `receiver`: the flat index of the cell each cell drains to, -1
when it drains to none. The loops visit the cells one by one, so numba compiles them. This
module imports numba at its top: import it inside the function that needs it.
"""

from __future__ import annotations

import numpy as np

from hydromodpy.terrain.compiled import compiled


@compiled
def accumulate(receiver: np.ndarray, weight: np.ndarray) -> tuple[np.ndarray, int]:
    """Add to the weight of each cell the weights of all the cells upstream.

    Also returns the number of cells left out because they drain in a circle.

    A cell is passed on once all the cells that drain to it have been.

    Parameters
    ----------
    receiver : np.ndarray
        Flat index of the cell each cell drains to, -1 for none, one-dimensional. From
        `terrain.numpy_d8._receivers`.
    weight : np.ndarray
        Weight of each cell, one-dimensional. Set in `terrain.numpy_d8._sweep`.

    Returns
    -------
    total : np.ndarray
        Accumulated weight of each cell.
    circling : int
        Number of cells left out because they drain in a circle.
    """
    total = weight.copy()
    waiting = np.zeros(receiver.size, dtype=np.int64)  # donors not passed on yet
    for to in receiver:
        if to >= 0:
            waiting[to] += 1
    passed = 0
    for head in range(receiver.size):
        cell = head if waiting[head] == 0 else -1
        while cell >= 0:
            waiting[cell] = -1
            passed += 1
            to = receiver[cell]
            if to >= 0:
                total[to] += total[cell]
                waiting[to] -= 1
                if waiting[to] > 0:
                    to = -1
            cell = to
    return total, receiver.size - passed


@compiled
def upstream(receiver: np.ndarray, outlet: int) -> np.ndarray:
    """Mask of the cells that drain through the cell `outlet`, itself included.

    Parameters
    ----------
    receiver : np.ndarray
        Flat index of the cell each cell drains to, -1 for none, one-dimensional. From
        `terrain.numpy_d8._receivers`.
    outlet : int
        Flat index of the outlet cell. Set in `terrain.numpy_d8.delineate`.

    Returns
    -------
    np.ndarray
        Boolean mask over the cells.
    """
    unknown, outside, inside = 0, 1, 2
    side = np.full(receiver.size, unknown, dtype=np.int8)
    side[outlet] = inside
    for start in range(receiver.size):
        cell, met = start, unknown
        while met == unknown:
            met = side[cell]
            if met == unknown:
                side[cell] = outside  # until the end of the path is known, which ends a circle
                cell = receiver[cell]
                if cell < 0:
                    met = outside
        if met == inside:
            cell = start
            while side[cell] != inside:
                side[cell] = inside
                cell = receiver[cell]
    return side == inside
