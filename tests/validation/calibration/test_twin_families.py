"""The twin families of the v2 calibration cases that the twin table does not already prove.

One row of `twins.FAMILIES` per v2 case with no proof in the target: the hillslope-aquifer
recession (K, then Sy, through the closed-form law; a recession alone identifies sqrt(K)/Sy
and not K and Sy apart, so one of the two stays at its truth in each twin), the same 8 %
noisy chronicle as the noisy twin and as a posterior (the chain must hold the truth inside
its interval), two reservoirs in series, and the 1D unconfined aquifer with a material
interface (the two-well chronicle identifies Kam, Syam and xi, so the twin searches those
three; a second test closes it at the truth on the noise-free chronicle).

The exact solutions of those folders: the general Brutsaert-Nieber closed form is played
against its own ODE, and the 4.8038 of the hillslope law is read against the two-bank
constant that `validation_cases/cases/brutsaert_recession_1d.py` pins with a fine Dupuit
strip in `tests/unit/test_brutsaert_solution.py`.

Every test runs with a fixed seed, in seconds.
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

import numpy as np
import pytest
from scipy.integrate import solve_ivp

from hydromodpy.calibration import Parameter, search
from tests.validation.calibration.twins import (
    FAMILIES,
    HILLSLOPE_C,
    HILLSLOPE_K_M_S,
    INTERFACE_TRUTH,
    brutsaert_flow,
    build_interface_1d,
    calibrate,
    check,
    errors_of,
)

RECOVERY = ("hillslope_k", "hillslope_sy", "two_reservoirs", "interface_1d")
"""The families whose observations carry no noise, or whose noise the case absorbs."""

B_EXPONENTS = (0.8, 1.2, 2.0)
"""The exponents the closed form is checked at, around the 1 and 3/2 of the Brutsaert case."""

ODE_RTOL = 1.0e-8
"""The band the closed form must match its ODE in, relative."""

CONSTANT_RTOL = 1.0e-3
"""The band the 4.8038 must match twice the shape-integral constant in, relative."""


@pytest.mark.validation
@pytest.mark.fast
@pytest.mark.parametrize("name", RECOVERY)
def test_a_family_twin_finds_the_truth(name: str, scratch) -> None:
    """The values found are within the tolerance of the case on every parameter."""
    twin = FAMILIES[name]
    built = twin.build(scratch / name)
    result = calibrate(twin, scratch / name)
    errors = check(result, built, twin)
    print(f"{name}: " + ", ".join(f"{k}={v:.3g}" for k, v in errors.items()))


@pytest.mark.validation
@pytest.mark.fast
def test_the_noisy_hillslope_twin_finds_the_truth_within_its_width(scratch) -> None:
    """With 8 % noise on the chronicle, the answer stays within the width the case allows."""
    twin = FAMILIES["hillslope_noisy"]
    built = twin.build(scratch / "noisy")
    result = calibrate(twin, scratch / "noisy")
    errors = check(result, built, twin)
    print("hillslope_noisy: " + ", ".join(f"{k}={v:.3g}" for k, v in errors.items()))


@pytest.mark.validation
@pytest.mark.fast
def test_the_posterior_hillslope_twin_holds_the_truth_in_its_interval(scratch) -> None:
    """The chain of the posterior case gives a sample, and the sample's interval holds the truth."""
    twin = FAMILIES["hillslope_posterior"]
    built = twin.build(scratch / "posterior")
    result = calibrate(twin, scratch / "posterior")
    errors = check(result, built, twin)
    sample = result.sample()["K"]
    low, high = float(np.quantile(sample, 0.025)), float(np.quantile(sample, 0.975))
    print(
        f"hillslope_posterior: best error {errors['K']:.3g}, interval [{low:.6g}, {high:.6g}], "
        f"truth {HILLSLOPE_K_M_S:g}, {sample.size} states"
    )
    assert low <= HILLSLOPE_K_M_S <= high, (
        f"the truth {HILLSLOPE_K_M_S:g} is outside the interval [{low:.6g}, {high:.6g}]"
    )


@pytest.mark.validation
@pytest.mark.fast
def test_the_interface_twin_closes_at_the_truth(scratch) -> None:
    """Closure: on the noise-free chronicle a search started at the truth stays there.

    The cost at the truth is the round-off of the finite-difference solve, so after three
    evaluations of the simplex the best cost and the error on every parameter are at machine
    precision. This is the well-posedness the v2 case proved for its forged chronicle.
    """
    built = build_interface_1d(scratch / "closure", noise=0.0)
    parameters = {
        name: Parameter(low, high, start=value)
        for (name, value), (low, high) in zip(
            INTERFACE_TRUTH.items(),
            ((4.0, 6.0), (1.0, 1.4), (0.15, 0.21), (0.08, 0.12), (210.0, 230.0)),
            strict=True,
        )
    }
    result = search(
        built.cost,
        parameters,
        method="scipy_nelder_mead",
        max_trials=3,
        seed=0,
        xatol=1e-12,
        fatol=1e-12,
    )
    errors = {
        name: abs(result.values[name] / value - 1.0) for name, value in INTERFACE_TRUTH.items()
    }
    print(
        f"interface closure: cost {result.best.cost:g}, errors "
        + ", ".join(f"{k}={v:.3g}" for k, v in errors.items())
    )
    assert result.best.cost <= 1e-12, f"cost at the truth is {result.best.cost:g}"
    assert max(errors.values()) <= 1e-12, f"errors at the truth: {errors}"


@pytest.mark.validation
@pytest.mark.fast
@pytest.mark.parametrize("b", B_EXPONENTS)
def test_the_recession_closed_form_matches_its_ode(b: float) -> None:
    """Q(t) of dQ/dt = -a Q^b, closed form against a tight integration of the same ODE."""
    a, q0 = 0.08, 5.0
    times = np.linspace(0.0, 50.0, 200)
    closed = brutsaert_flow(a, b, q0, times)
    solved = solve_ivp(
        lambda _t, y: [-a * y[0] ** b],
        [0.0, 50.0],
        [q0],
        t_eval=times,
        rtol=1e-11,
        atol=1e-13,
    ).y[0]
    error = float(np.max(np.abs(closed - solved) / solved))
    print(f"b = {b}: max relative error of the closed form against the ODE {error:.3g}")
    assert error <= ODE_RTOL, f"b = {b}: closed form is {error:.3g} off its ODE"


@pytest.mark.validation
@pytest.mark.fast
def test_the_hillslope_constant_is_the_two_bank_brutsaert_constant() -> None:
    """The 4.8038 of the hillslope law is twice the one-bank constant of the Brutsaert case."""
    from validation_cases.cases.brutsaert_recession_1d import separable_constant

    two_banks = 2.0 * separable_constant()
    error = abs(HILLSLOPE_C - two_banks) / HILLSLOPE_C
    print(f"4.8038 against 2 C = {two_banks:.6f}: relative difference {error:.3g}")
    assert error <= CONSTANT_RTOL, f"4.8038 is {error:.3g} off twice the shape-integral constant"
