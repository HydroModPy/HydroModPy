"""The errors of a head field against an exact solution, along a strip and around a centre."""

from __future__ import annotations

import numpy as np

from validation_cases.grid import Comparison, Played
from validation_cases.meshes import boundary_sides


def rms(values: np.ndarray) -> float:
    """The root mean square of an array."""
    return float(np.sqrt(np.mean(np.square(values))))


def largest(values: np.ndarray) -> float:
    """The largest absolute value of an array."""
    return float(np.max(np.abs(values)))


def along_a_strip(played: Played, exact, length: float, width: float) -> Comparison:
    """Compare the heads of a 1D strip of `length` x `width` [m] with `exact(x, t, west, east)`.

    `exact` gives the head [m] for abscissae x and times t, `(nt, nx)`. A fixed head is held at
    the centre of its cell and not on the edge of the mesh, so `west` and `east` are the mean
    abscissae of the cells of the two sides: this leaves the error of the scheme alone.

    The errors are read on columns of width h, the mean of the cells of a column on every row.
    `row_spread` is the largest standard deviation of the head across the rows, zero in 1D.
    """
    n_col, n_row = max(1, round(length / played.h)), max(1, round(width / played.h))
    x, y = np.asarray(played.model.grid.centres, dtype=float).T
    column = np.clip((x / (length / n_col)).astype(int), 0, n_col - 1)
    row = np.clip((y / (width / n_row)).astype(int), 0, n_row - 1)
    sides = boundary_sides(played.model.grid)
    west = float(x[sides["west"]].mean())
    east = float(x[sides["east"]].mean())
    # a triangle of a side has its centre outside [west, east]: it holds the head of the side
    held = np.clip(x, west, east)

    heads = played.heads
    expected = np.asarray(exact(held, played.times, west, east), dtype=float)
    bins = row * n_col + column
    count = np.bincount(bins, minlength=n_row * n_col)

    def on_bins(values: np.ndarray) -> np.ndarray:
        """The mean of the cells of each bin, `(nt, n_row, n_col)`, NaN in an empty one."""
        total = np.stack([np.bincount(bins, v, minlength=count.size) for v in values])
        with np.errstate(invalid="ignore"):
            return (total / count).reshape(-1, n_row, n_col)

    residual = np.nanmean(on_bins(heads - expected), axis=1)
    spread = float(np.nanmax(np.nanstd(on_bins(heads), axis=1)))
    if len(heads) == 1:
        errors = {"rms_error": rms(residual), "max_error": largest(residual)}
    else:
        errors = {
            "space_time_rmse": rms(residual),
            "space_time_max_error": largest(residual),
            "final_profile_rmse": rms(residual[-1]),
            "final_profile_max_error": largest(residual[-1]),
        }
    abscissa = (np.arange(n_col) + 0.5) * length / n_col
    profile = np.asarray(exact(np.clip(abscissa, west, east), played.times, west, east))[-1]
    return Comparison(errors | {"row_spread": spread}, abscissa, profile, profile + residual[-1])


def around_a_centre(
    played: Played, exact, centre: tuple[float, float], reach: float, ring_width: float
) -> Comparison:
    """Compare the last heads with `exact(r)` on rings of `ring_width` [m], up to `reach` [m].

    The errors are the ones of the mean of each ring. `azimuthal_spread` is the largest standard
    deviation of the error around a ring: what the mesh adds to a radial flow.
    """
    x, y = np.asarray(played.model.grid.centres, dtype=float).T
    radius = np.hypot(x - centre[0], y - centre[1])
    residual = played.heads[-1] - np.asarray(exact(radius), dtype=float)
    ring = np.floor(radius / ring_width).astype(int)
    rings = [np.flatnonzero((ring == k) & (radius <= reach)) for k in range(ring.max() + 1)]
    rings = [cells for cells in rings if cells.size]
    mean = np.array([residual[cells].mean() for cells in rings])
    middle = np.array([radius[cells].mean() for cells in rings])
    profile = np.asarray(exact(middle), dtype=float)
    errors = {
        "rms_error": rms(mean),
        "max_error": largest(mean),
        "azimuthal_spread": max(float(residual[cells].std()) for cells in rings),
    }
    return Comparison(errors, middle, profile, profile + mean, ("r (m)", "head (m)"))
