"""Compile a loop on DEM cells with numba, and keep the result on disk for the next run."""

from __future__ import annotations

from collections.abc import Callable

from numba import njit


def compiled(loop: Callable) -> Callable:
    """The loop, compiled at its first call.

    numba refuses to keep the result when it can write neither beside the code nor in the home
    folder, as in a read-only container. The loop is then compiled again in each process.

    Parameters
    ----------
    loop : Callable
        Python function with a loop on DEM cells that numba can compile.

    Returns
    -------
    Callable
        Compiled function.
    """
    try:
        return njit(cache=True)(loop)
    except RuntimeError:
        return njit(loop)
