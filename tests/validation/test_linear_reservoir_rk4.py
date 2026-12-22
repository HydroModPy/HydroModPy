"""Validation of the linear reservoir against its exact closed form, RK4, and conservation laws.

Solves dV/dt = R A - V / tau (or ds/dt = R - s / tau in water depth s = V / A) for a 5-day
recharge pulse followed by 20 days of exponential recession, checking:
- machine-precision agreement with the piecewise closed-form solution;
- agreement within 1e-4 of peak with a fixed-step RK4 integrator;
- exact steady equilibrium s = tau * R, Q = A * R;
- mass conservation, non-negativity, and peak-attenuation monotonicity (Hypothesis).
"""

from __future__ import annotations

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from hydromodpy.call import Call
from hydromodpy.solvers import Sim, reservoir
from hydromodpy.solvers.reservoir import integrate

pytestmark = pytest.mark.fast

DAY_S = 86400.0
TAU_S = 30.0 * DAY_S
RK4_TOLERANCE = 1.0e-4


def _closed_form_pulse(
    rate: float, pulse_days: int, dry_days: int, tau: float, s0: float = 0.0
) -> tuple[np.ndarray, np.ndarray]:
    """Exact end-of-day storage depth (m) and daily released depth (m) for a boxcar pulse."""
    t_rise = np.arange(1, pulse_days + 1, dtype=float) * DAY_S
    s_rise = tau * rate + (s0 - tau * rate) * np.exp(-t_rise / tau)
    s_peak = float(s_rise[-1])
    t_rec = np.arange(1, dry_days + 1, dtype=float) * DAY_S
    s_rec = s_peak * np.exp(-t_rec / tau)
    stored = np.concatenate([s_rise, s_rec])
    inflow = np.concatenate([np.full(pulse_days, rate * DAY_S), np.zeros(dry_days)])
    released = inflow - np.diff(np.concatenate([[s0], stored]))
    return stored, released


def _rk4(
    rates: np.ndarray, durations: np.ndarray, tau: float, steps_per_day: float = 1000.0
) -> np.ndarray:
    """Fixed-step RK4 reference for ds/dt = r - s / tau."""

    def slope(s: float, r: float) -> float:
        return r - s / tau

    out, s = np.empty(rates.size, dtype=float), 0.0
    for i, (r, d) in enumerate(zip(rates, durations, strict=True)):
        n = max(int(round(d / (DAY_S / steps_per_day))), 1)
        h = d / n
        for _ in range(n):
            k1 = slope(s, r)
            k2 = slope(s + 0.5 * h * k1, r)
            k3 = slope(s + 0.5 * h * k2, r)
            k4 = slope(s + h * k3, r)
            s += h * (k1 + 2.0 * k2 + 2.0 * k3 + k4) / 6.0
        out[i] = s
    return out


def test_linear_reservoir_matches_closed_form_and_rk4() -> None:
    """5-day pulse then 20-day recession matches closed form (1e-12) and RK4 (1e-4)."""
    rate = 5.0e-8
    rates = np.concatenate([np.full(5, rate), np.zeros(20)])
    durations = np.full(rates.size, DAY_S)
    stored, released = integrate(rates, durations, TAU_S, 0.0)

    exact_stored, exact_released = _closed_form_pulse(rate, 5, 20, TAU_S)
    np.testing.assert_allclose(stored, exact_stored, rtol=1.0e-12, atol=1.0e-15)
    np.testing.assert_allclose(released, exact_released, rtol=1.0e-12, atol=1.0e-15)

    rk4_stored = _rk4(rates, durations, TAU_S)
    rk4_released = rates * durations - np.diff(np.concatenate([[0.0], rk4_stored]))
    assert np.max(np.abs(stored - rk4_stored)) / np.max(np.abs(rk4_stored)) < RK4_TOLERANCE
    assert np.max(np.abs(released - rk4_released)) / np.max(np.abs(rk4_released)) < RK4_TOLERANCE


def test_steady_reservoir_equals_equilibrium(scratch) -> None:
    """All-steady periods hold s = tau * R and release Q = A * R."""
    rates = np.array([1.0e-8, 3.0e-8, 2.0e-8])
    durations = np.full(3, DAY_S)
    native = {
        "tau": TAU_S,
        "area": 2.0e6,
        "s0": TAU_S * rates.mean(),
        "rate": rates,
        "dur": durations,
        "per": np.arange(3),
        "lengths": durations,
        "steady": np.ones(3, dtype=bool),
    }
    sim = Sim(None, None, Call.local(scratch), reservoir.__name__, native)
    frame = reservoir.run(sim).native["frame"]
    np.testing.assert_allclose(frame["reservoir_storage_m"], TAU_S * rates, rtol=1.0e-15)
    np.testing.assert_allclose(frame["discharge_m3_s"], 2.0e6 * rates, rtol=1.0e-15)
    assert sim.native["metrics"]["reservoir_mass_closed_m3"] == pytest.approx(0.0, abs=1.0e-9)


@settings(max_examples=30, deadline=None)
@given(
    tau_days=st.floats(min_value=0.5, max_value=200.0),
    s0=st.floats(min_value=0.0, max_value=2.0),
    rates=st.lists(st.floats(min_value=0.0, max_value=1.0e-6), min_size=1, max_size=20),
)
def test_reservoir_conserves_mass_and_stays_non_negative(
    tau_days: float, s0: float, rates: list[float]
) -> None:
    """Exact mass conservation s0 + sum(R dt) == sum(released) + s_end and non-negativity."""
    r = np.asarray(rates, dtype=float)
    d = np.full(r.size, DAY_S)
    stored, released = integrate(r, d, tau_days * DAY_S, s0)
    assert np.all(stored >= -1.0e-15)
    assert np.all(released >= -1.0e-15)
    gap = abs(s0 + float(np.sum(r * d)) - (float(np.sum(released)) + float(stored[-1])))
    scale = max(s0 + float(np.sum(r * d)), 1.0)
    assert gap <= 1.0e-12 * scale


@settings(max_examples=20, deadline=None)
@given(
    tau_short=st.floats(min_value=1.0, max_value=30.0),
    tau_extra=st.floats(min_value=1.0, max_value=100.0),
    rate=st.floats(min_value=1.0e-8, max_value=5.0e-7),
)
def test_longer_time_constant_attenuates_peak_discharge(
    tau_short: float, tau_extra: float, rate: float
) -> None:
    """Larger recession time constant tau strictly lowers peak release during a storm pulse."""
    r = np.concatenate([np.full(5, rate), np.zeros(10)])
    d = np.full(r.size, DAY_S)
    _, rel_fast = integrate(r, d, tau_short * DAY_S, 0.0)
    _, rel_slow = integrate(r, d, (tau_short + tau_extra) * DAY_S, 0.0)
    assert float(rel_slow.max()) < float(rel_fast.max())
