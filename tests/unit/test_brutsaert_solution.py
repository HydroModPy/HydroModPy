"""Check the exact solutions of brutsaert_recession_1d.py against independent references.

The two laws of `validation_cases/cases/brutsaert_recession_1d.py` are closed forms. This file
proves them without running a solver: the constant of the nonlinear law against its integral,
the period means against a numerical quadrature and against their inversion, the modal series
against its first-mode asymptote and its truncation, and both laws against a fine finite-volume
Dupuit solution of the same strip.
"""

from __future__ import annotations

import numpy as np
import pytest
from scipy.integrate import quad, solve_ivp
from scipy.sparse import diags
from scipy.special import beta as beta_function

from validation_cases.cases.brutsaert_recession_1d import (
    DAY_S,
    K_M_S,
    N_MODES,
    SY,
    linear_period_mean,
    linear_rate,
    nonlinear_coefficient,
    nonlinear_period_mean,
    nonlinear_virtual_origin,
    separable_constant,
)

RECHARGE_M_PER_S = 2.0e-3 / DAY_S  # the warm-up recharge of the thin case, m/s
WEAK_RECHARGE_M_PER_S = 2.0e-5 / DAY_S  # a hundred times less keeps the deep strip linear


def test_separable_constant_is_the_shape_integral() -> None:
    """C = 3 I^(3/2) with I = integral_0^1 p (1 - p^3)^(-1/2) dp, and C = 2.4025."""
    integral, _ = quad(lambda p: p / np.sqrt(1.0 - p**3), 0.0, 1.0, epsabs=1e-13)
    beta_form = float(beta_function(2.0 / 3.0, 0.5)) / 3.0
    assert abs(integral - beta_form) < 1e-11
    assert abs(separable_constant() - 3.0 * beta_form**1.5) < 1e-14
    assert abs(separable_constant() - 2.4025) < 1e-4  # twice C is the 4.804 of Brutsaert and Nieber


def test_nonlinear_period_mean_matches_quadrature_and_inverts() -> None:
    """The mean of Q = (y0 + a t / 2)^(-2) over a period is 1 / (y(start) y(end)), and the
    inversion `nonlinear_virtual_origin` recovers y0 from exact period means."""
    coefficient = nonlinear_coefficient(K_M_S, SY, 49.375, 30.0)
    y0 = 40.0  # Q*^(-1/2) at the start of the recession
    start = np.array([16.0, 17.0, 18.0]) * DAY_S
    length = np.full(3, DAY_S)
    end = start + length
    mean = nonlinear_period_mean(start, end, coefficient, y0)
    for k in range(3):
        numeric, _ = quad(
            lambda t: (y0 + 0.5 * coefficient * t) ** -2, start[k], end[k], epsabs=1e-18
        )
        assert abs(mean[k] - numeric / DAY_S) < 1e-12 * mean[k]
    recovered = nonlinear_virtual_origin(start, length, mean, coefficient)
    assert abs(recovered - y0) < 1e-9 * y0


def test_linear_series_starts_at_q0_and_ends_on_its_first_mode() -> None:
    """With d = 0 the series gives Q(0) = Q0; at late time the first mode alone carries it."""
    drainage_m, recharged_m, q0 = 395.0, 395.0, 2.7e-4
    rate = linear_rate(K_M_S, SY, 50.0, drainage_m)
    start = np.array([0.0])
    end = np.array([1.0e-9])  # the instantaneous value at t = 0
    instant = linear_period_mean(start, end, q0, rate, drainage_m, recharged_m)
    # the 2000-mode truncation of the sum at t = 0 is 1.0e-4 of Q0; the compared period means
    # damp it below 1e-7 (next test)
    assert abs(instant[0] - q0) < 2e-4 * q0
    late_start = np.array([80.0 * DAY_S])
    late_end = late_start + 10.0 * DAY_S
    mean = linear_period_mean(late_start, late_end, q0, rate, drainage_m, recharged_m)
    first_mode = (
        q0
        * 8.0
        / np.pi**2
        * np.exp(-rate * late_start[0])
        * (-np.expm1(-rate * 10.0 * DAY_S))
        / (rate * 10.0 * DAY_S)
    )
    assert abs(mean[0] / first_mode - 1.0) < 1e-6  # the second mode is below 1e-8 from day 30


def test_linear_series_truncation_at_2000_modes() -> None:
    """The modes beyond 2000 move the compared period means by less than 1e-7 of Q0."""
    drainage_m, recharged_m, q0 = 395.0, 390.0, 2.7e-4
    rate = linear_rate(K_M_S, SY, 50.0, drainage_m)
    start = np.arange(0.0, 90.0, 10.0) * DAY_S
    end = start + 10.0 * DAY_S
    kept = linear_period_mean(start, end, q0, rate, drainage_m, recharged_m, n_modes=N_MODES)
    doubled = linear_period_mean(start, end, q0, rate, drainage_m, recharged_m, n_modes=2 * N_MODES)
    assert np.max(np.abs(kept - doubled)) < 1e-7 * q0


def _fine_strip_discharge(
    *,
    length_m: float,
    width_m: float,
    outlet_head_m: float,
    recharged_length_m: float,
    days: np.ndarray,
    n_cells: int,
    recharge_m_per_s: float = RECHARGE_M_PER_S,
) -> np.ndarray:
    """Solve ``Sy dh/dt = K d/dx (h dh/dx)`` on a fine grid, divide at 0, h = outlet at length.

    The face fluxes use ``K (h_i^2 - h_j^2) / (2 dx)``, the exact Dupuit flux between two heads.
    The initial state is the steady water table under recharge on ``[0, recharged_length]``.
    """
    dx = length_m / n_cells
    face_x = np.arange(1, n_cells + 1) * dx
    face_flux = recharge_m_per_s * np.minimum(face_x, recharged_length_m)
    face_drop = 2.0 * face_flux * dx / K_M_S
    face_drop[-1] *= 0.5
    initial_head = np.sqrt(outlet_head_m**2 + np.cumsum(face_drop[::-1])[::-1])

    def rhs(_t: float, head: np.ndarray) -> np.ndarray:
        square = np.maximum(head, 0.0) ** 2
        face = np.zeros(n_cells + 1)
        face[1:n_cells] = K_M_S * (square[:-1] - square[1:]) / (2.0 * dx)
        face[n_cells] = K_M_S * (square[-1] - outlet_head_m**2) / dx
        return -(face[1:] - face[:-1]) / (SY * dx)

    def jacobian(_t: float, head: np.ndarray):
        positive = np.maximum(head, 0.0)
        scale = K_M_S / dx
        main = np.zeros(n_cells)
        main[:-1] -= scale * positive[:-1]
        main[1:] -= scale * positive[1:]
        main[-1] -= 2.0 * scale * positive[-1]
        lower = scale * positive[:-1]
        upper = scale * positive[1:]
        return diags([lower, main, upper], [-1, 0, 1]) / (SY * dx)

    solution = solve_ivp(
        rhs,
        (0.0, float(days[-1]) * DAY_S),
        initial_head,
        method="BDF",
        jac=jacobian,
        rtol=1.0e-10,
        atol=1.0e-12,
        t_eval=np.asarray(days, dtype=float) * DAY_S,
    )
    assert solution.success, solution.message
    last = np.maximum(solution.y[-1], 0.0)
    return width_m * K_M_S * (last**2 - outlet_head_m**2) / dx


def test_nonlinear_law_matches_a_fine_dupuit_strip_drained_on_one_side() -> None:
    """The late slope of Q^(-1/2) is a / 2 and the fitted exponent b is 3/2 on the fine strip."""
    length_m, width_m = 50.0, 30.0
    days = np.arange(16.0, 129.0)
    discharge = _fine_strip_discharge(
        length_m=length_m,
        width_m=width_m,
        outlet_head_m=0.0,
        recharged_length_m=length_m,
        days=days,
        n_cells=400,
    )
    coefficient = nonlinear_coefficient(K_M_S, SY, length_m, width_m)
    seconds = days * DAY_S
    slope = np.polyfit(seconds, discharge**-0.5, 1)[0]
    decline = -np.diff(discharge) / np.diff(seconds)
    exponent = np.polyfit(np.log(np.sqrt(discharge[1:] * discharge[:-1])), np.log(decline), 1)[0]
    assert abs(2.0 * slope / coefficient - 1.0) < 1.0e-3
    assert abs(exponent - 1.5) < 2.0e-3


def test_linear_series_matches_a_fine_deep_strip_with_an_unrecharged_outlet_strip() -> None:
    """The series follows the fine deep strip when the recharge stops short of the outlet."""
    length_m, width_m, thickness_m = 395.0, 30.0, 50.0
    recharged_length_m = 390.0
    days = np.arange(10.0, 91.0, 10.0)
    discharge = _fine_strip_discharge(
        length_m=length_m,
        width_m=width_m,
        outlet_head_m=thickness_m,
        recharged_length_m=recharged_length_m,
        days=days,
        n_cells=790,
        recharge_m_per_s=WEAK_RECHARGE_M_PER_S,
    )
    rate = linear_rate(K_M_S, SY, thickness_m, length_m)
    initial_discharge = WEAK_RECHARGE_M_PER_S * width_m * recharged_length_m
    # the fine strip above starts from the steady state at t = 0, the moment the recharge
    # stops, and gives the instantaneous Q at days; a 1 s period reads the series there
    start = days * DAY_S - 1.0
    series = linear_period_mean(
        start, days * DAY_S, initial_discharge, rate, length_m, recharged_length_m
    )
    # leaving out the unrecharged 5 m next to the outlet moves Q by 1 %
    assert np.max(np.abs(discharge / series - 1.0)) < 1.0e-3


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
