"""Validation of the linearised widths: does the interval hold the truth 95 % of the time.

A linear model with a known sensitivity matrix J and AR(1) errors of a known r1 is played 400
times with different seeds. The "search" is the exact minimiser of the cost on the linear
model, the moved solves are J at theta + h, and `linearised` has to give an interval that holds
the true value 95 % of the time. The same runs show the inverse of the normal matrix alone
failing that test in the correlated case: read raw it holds the truth 100 % of the time (wrong
scale, blind to the correlation), read scaled by the residual variance it holds
it only 23 % at r1 = 0.95. The shift formula is checked against a real refit of the nonlinear
recession Q0 / (1 + b t)^2 with one parameter fixed wrong, for a small and a large error.
"""

from __future__ import annotations

import math

import numpy as np
import pytest
from scipy.optimize import minimize_scalar
from scipy.signal import lfilter

from hydromodpy import scoring
from hydromodpy.calibration.parameters import Parameter, Space
from hydromodpy.calibration.uncertainty import Misfit, linearised, steps

SEEDS = 400
"""Seeds of the coverage runs."""

N = 365
"""Values per station, one year of daily values."""

STATIONS = 2


def _ar1_errors(rng: np.random.Generator, n: int, rho: float, sigma: float) -> np.ndarray:
    """A stationary AR(1) series of the given lag-1 correlation and standard deviation."""
    return sigma * math.sqrt(1.0 - rho * rho) * lfilter([1.0], [1.0, -rho], rng.standard_normal(n))


def _column(shape: str, n: int, base: float) -> np.ndarray:
    """One sensitivity column: constant, weekly, or yearly over the series."""
    t = np.arange(n, dtype=float)
    if shape == "constant":
        return np.full(n, base)
    if shape == "weekly":
        return base * (1.0 + 0.5 * np.sin(2.0 * np.pi * t / 7.0))
    return base * (1.0 + 0.5 * np.sin(2.0 * np.pi * t / 365.0))


def _space(size: int) -> Space:
    return Space({f"p{j}": Parameter(0.1, 10.0) for j in range(size)})


def _single_target_run(metric: str, shapes: list[tuple[str, float]], r1: float, seeds: int = SEEDS):
    """One target over two stations, 400 seeds.

    Returns the coverage of the linearised interval, of the raw inverse of J' W J, and of the
    inverse scaled by the residual variance, one value per parameter.
    """
    size = len(shapes)
    space = _space(size)
    theta_star = np.array([2.0, 0.5, 0.3, 0.2][:size])
    sensitivity = np.tile(np.column_stack([_column(s, N, b) for s, b in shapes]), (STATIONS, 1))
    station = np.repeat(np.arange(STATIONS), N)
    rng = np.random.default_rng(20260221)
    covered = np.zeros(size, dtype=int)
    covered_raw = np.zeros(size, dtype=int)
    covered_scaled = np.zeros(size, dtype=int)
    for _ in range(seeds):
        errors = np.concatenate([_ar1_errors(rng, N, r1, 1.0) for _ in range(STATIONS)])
        observed = sensitivity @ theta_star + errors
        answer = np.linalg.lstsq(sensitivity, observed, rcond=None)[0]
        step = steps(space, answer)
        moved = np.stack([sensitivity @ (answer + step[j] * np.eye(size)[j]) for j in range(size)])
        misfit = Misfit(
            "t",
            metric,
            1.0,
            sensitivity @ answer,
            observed,
            station,
            moved,
            np.zeros((0, 2, observed.size)),
        )
        out = linearised(space, answer, step, [misfit])
        for j, name in enumerate(space.names):
            width = out.widths[name]
            covered[j] += width.low <= theta_star[j] <= width.high
        if metric == "nse":
            share = 1.0 / float(np.sum((observed - observed.mean()) ** 2))
        else:
            rmse = math.sqrt(float(np.mean((observed - sensitivity @ answer) ** 2)))
            share = 1.0 / (observed.size * rmse)
        normal = share * (sensitivity.T @ sensitivity)
        sigma_raw = np.sqrt(np.diag(np.linalg.inv(normal)))
        residual = observed - sensitivity @ answer
        variance = float(residual @ residual) / (observed.size - size)
        sigma_scaled = np.sqrt(np.diag(variance * np.linalg.inv(sensitivity.T @ sensitivity)))
        for j in range(size):
            covered_raw[j] += abs(answer[j] - theta_star[j]) <= 1.96 * sigma_raw[j]
            covered_scaled[j] += abs(answer[j] - theta_star[j]) <= 1.96 * sigma_scaled[j]
    return covered / seeds, covered_raw / seeds, covered_scaled / seeds


@pytest.mark.validation
@pytest.mark.fast
@pytest.mark.parametrize("shape", ["constant", "weekly", "yearly"])
@pytest.mark.parametrize("r1", [0.0, 0.5, 0.95])
def test_the_interval_holds_the_truth_for_one_parameter(shape, r1):
    covered, covered_raw, covered_scaled = _single_target_run("nse", [(shape, 1.0)], r1)
    assert 0.85 <= covered[0] <= 1.0
    if r1 == 0.0:
        assert 0.90 <= covered_scaled[0] <= 1.0  # uncorrelated: the scaled inverse is right
    if r1 == 0.95:
        assert covered_raw[0] >= 0.99  # J'WJ inverse alone: 100 %, never 95 %
        assert covered_scaled[0] <= 0.5  # and scaled by the residual variance it under-covers


@pytest.mark.validation
@pytest.mark.fast
@pytest.mark.parametrize("metric", ["nse", "rmse"])
@pytest.mark.parametrize("r1", [0.5, 0.95])
def test_the_interval_holds_the_truth_for_two_parameters_two_stations(metric, r1):
    shapes = [("weekly", 1.0), ("yearly", 0.7)]
    covered, covered_raw, covered_scaled = _single_target_run(metric, shapes, r1)
    assert np.all(covered >= 0.85)
    assert np.all(covered <= 1.0)
    if r1 == 0.95:
        assert np.all(covered_raw >= 0.99)
        assert np.all(covered_scaled <= 0.5)


@pytest.mark.validation
@pytest.mark.fast
@pytest.mark.parametrize("r1", [0.5, 0.95])
def test_two_targets_whose_weights_are_far_from_the_inverse_variances(r1):
    """Two nse targets of variances 1 and 4, weighted 0.5 / 0.5 (the inverse variances ask 0.8 / 0.2)."""
    size = 2
    space = _space(size)
    theta_star = np.array([2.0, 0.5])
    sensitivity = np.column_stack([_column("weekly", N, 1.0), _column("yearly", N, 0.7)])
    rng = np.random.default_rng(777)
    covered = np.zeros(size, dtype=int)
    covered_scaled = np.zeros(size, dtype=int)
    for _ in range(SEEDS):
        parts = []
        for sigma, weight in ((1.0, 0.5), (2.0, 0.5)):
            errors = _ar1_errors(rng, N, r1, sigma)
            observed = sensitivity @ theta_star + errors
            spread = float(np.sum((observed - observed.mean()) ** 2))
            parts.append((observed, weight / spread, weight))
        normal = sum(share * (sensitivity.T @ sensitivity) for _, share, _ in parts)
        rhs = sum(share * (sensitivity.T @ observed) for observed, share, _ in parts)
        answer = np.linalg.solve(normal, rhs)
        step = steps(space, answer)
        misfits = []
        for index, (observed, _, weight) in enumerate(parts):
            moved = np.stack(
                [sensitivity @ (answer + step[j] * np.eye(size)[j]) for j in range(size)]
            )
            misfits.append(
                Misfit(
                    f"t{index}",
                    "nse",
                    weight,
                    sensitivity @ answer,
                    observed,
                    np.zeros(N, dtype=int),
                    moved,
                    np.zeros((0, 2, N)),
                )
            )
        out = linearised(space, answer, step, misfits)
        for j, name in enumerate(space.names):
            width = out.widths[name]
            covered[j] += width.low <= theta_star[j] <= width.high
        residual = np.concatenate([observed - sensitivity @ answer for observed, _, _ in parts])
        variance = float(residual @ residual) / (2 * N - size)
        sigma_scaled = np.sqrt(np.diag(variance * np.linalg.inv(sensitivity.T @ sensitivity)))
        for j in range(size):
            covered_scaled[j] += abs(answer[j] - theta_star[j]) <= 1.96 * sigma_scaled[j]
    assert np.all(covered / SEEDS >= 0.85)
    assert np.all(covered / SEEDS <= 1.0)
    if r1 == 0.95:
        assert np.all(covered_scaled / SEEDS <= 0.7)


@pytest.mark.validation
@pytest.mark.slow
@pytest.mark.parametrize("r1", [0.0, 0.5])
def test_kge_by_block_resampling_holds_the_truth(r1):
    """kge is no weighted least squares: the width comes from 200 block-resampled refits, 16 seeds."""
    per_station = 25
    space = _space(1)
    theta_star = 2.0
    column = np.tile(_column("weekly", per_station, 8.0), STATIONS)
    station = np.repeat(np.arange(STATIONS), per_station)
    rng = np.random.default_rng(99)
    covered = 0
    for _ in range(16):
        errors = np.concatenate([_ar1_errors(rng, per_station, r1, 1.0) for _ in range(STATIONS)])
        observed = column * theta_star + errors
        found = minimize_scalar(
            lambda x, obs=observed: -scoring.kge_score(column * x, obs),
            bounds=(0.1, 10.0),
            method="bounded",
        )
        answer = np.array([found.x])
        step = steps(space, answer)
        moved = (column * (answer[0] + step[0]))[None, :]
        misfit = Misfit(
            "t",
            "kge",
            1.0,
            column * answer[0],
            observed,
            station,
            moved,
            np.zeros((0, 2, observed.size)),
        )
        out = linearised(space, answer, step, [misfit], seed=5)
        width = out.widths["p0"]
        assert width.kind == "interval"
        covered += width.low <= theta_star <= width.high
    assert 0.6 <= covered / 16 <= 1.0


def _recession(times, q0, b):
    return q0 / (1.0 + b * times) ** 2


@pytest.mark.validation
@pytest.mark.fast
@pytest.mark.parametrize(
    ("b_calibrated", "b_range", "tolerance"),
    [(0.06, (0.045, 0.055), 0.25), (0.10, (0.02, 0.12), 0.75)],
    ids=["small error in b", "large error in b"],
)
def test_the_shift_matches_a_real_refit_of_a_nonlinear_recession(b_calibrated, b_range, tolerance):
    """Q(t) = Q0 / (1 + b t)^2, Q0 fitted, b fixed wrong: the shift against a real refit."""
    times = np.arange(1.0, 101.0)
    rng = np.random.default_rng(7)
    observed = _recession(times, 5.0, 0.05) + rng.normal(0.0, 0.005, times.size)
    space = Space({"Q0": Parameter(1.0, 20.0)})

    def rmse_of(q0, b):
        return math.sqrt(float(np.mean((_recession(times, q0, b) - observed) ** 2)))

    answer = minimize_scalar(
        lambda q0: rmse_of(q0, b_calibrated), bounds=(1.0, 20.0), method="bounded"
    ).x
    step = steps(space, np.array([answer]))
    moved = _recession(times, answer + step[0], b_calibrated)[None, :]
    fixed = np.stack(
        [np.stack([_recession(times, answer, b_range[0]), _recession(times, answer, b_range[1])])]
    )
    misfit = Misfit(
        "q",
        "rmse",
        1.0,
        _recession(times, answer, b_calibrated),
        observed,
        np.zeros(times.size, dtype=int),
        moved,
        fixed,
    )
    out = linearised(space, np.array([answer]), step, [misfit], fixed={"b": b_range})
    assert len(out.shifts) == 2
    for shift, b_end in zip(out.shifts, b_range, strict=True):
        refit = minimize_scalar(
            lambda q0, end=b_end: rmse_of(q0, end), bounds=(1.0, 20.0), method="bounded"
        ).x
        predicted = answer + shift.change["Q0"]
        relative = abs(predicted - refit) / max(abs(refit - answer), 1e-12)
        assert relative <= tolerance
