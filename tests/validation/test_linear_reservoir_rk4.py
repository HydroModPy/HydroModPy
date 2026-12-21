"""The linear reservoir against a fixed-step RK4 of ds/dt = r - s/tau (v2 test, same recipe).

One storm of 5 days at 5e-8 m/s, then 20 dry days, tau 30 days, from an empty tank. The
tolerance is 1e-4 of the tank peak (v2 tests/TOLERANCES.md row 188).
"""

from __future__ import annotations

import numpy as np

from hydromodpy.solvers.reservoir import integrate

DAY = 86400.0
TAU = 30.0 * DAY
TOLERANCE = 1e-4


def rk4(
    rates: np.ndarray, durations: np.ndarray, tau: float, steps_per_day: float = 1000.0
) -> np.ndarray:
    """The state at the end of each piece, by RK4 steps of a thousandth of a day."""

    def slope(s, r):
        return r - s / tau

    out, s = np.empty(rates.size), 0.0
    for i, (r, d) in enumerate(zip(rates, durations, strict=True)):
        n = max(int(round(d / (DAY / steps_per_day))), 1)
        h = d / n
        for _ in range(n):
            k1 = slope(s, r)
            k2 = slope(s + 0.5 * h * k1, r)
            k3 = slope(s + 0.5 * h * k2, r)
            k4 = slope(s + h * k3, r)
            s += h * (k1 + 2 * k2 + 2 * k3 + k4) / 6.0
        out[i] = s
    return out


def test_the_reservoir_of_one_cell_matches_the_rk4_reference():
    rates = np.concatenate([np.full(5, 5.0e-8), np.zeros(20)])
    durations = np.full(rates.size, DAY)
    native = {
        "rate": rates,
        "dur": durations,
        "tau": TAU,
        "s0": 0.0,
        "steady": np.zeros(rates.size, bool),
    }
    stored, released = integrate(native)
    expected = rk4(rates, durations, TAU)
    released_expected = rates * durations - np.diff(np.concatenate([[0.0], expected]))
    assert np.max(np.abs(stored - expected)) / np.max(np.abs(expected)) < TOLERANCE
    assert np.max(np.abs(released - released_expected)) / np.max(np.abs(released)) < TOLERANCE
