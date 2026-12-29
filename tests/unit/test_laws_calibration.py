"""Property laws for `hydromodpy/calibration/`: parameter transforms, samplers, and uncertainty.

Each law verifies an invariant across random parameter spaces and linearised misfits: exact
invertibility, monotonicity and bound clamping of `Parameter` and `Space` transforms, bound
containment and Latin-hypercube stratification of `grid`, `random_search` and `lhs`, bound safety
and quadratic accuracy scaling of `uncertainty.steps` and `uncertainty.linearised`, and agreement
between the O(n) AR(1) recursion in `linearised` and the dense Toeplitz sandwich covariance.
"""

from __future__ import annotations

import math

import numpy as np
import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from hydromodpy.calibration.methods.plans import GridOptions, LhsOptions, grid, lhs, random_search
from hydromodpy.calibration.parameters import Parameter, Space
from hydromodpy.calibration.uncertainty import Misfit, linearised, steps
from hydromodpy.options import Options


@st.composite
def parameter_strategy(draw) -> Parameter:
    scale = draw(st.sampled_from(["linear", "log"]))
    prior = draw(st.sampled_from(["uniform", "normal"]))
    if scale == "log":
        exp_low = draw(st.floats(min_value=-8.0, max_value=2.0))
        exp_span = draw(st.floats(min_value=0.2, max_value=4.0))
        return Parameter(10.0**exp_low, 10.0 ** (exp_low + exp_span), scale="log", prior=prior)
    low = draw(st.floats(min_value=-500.0, max_value=500.0))
    span = draw(st.floats(min_value=0.1, max_value=500.0))
    return Parameter(low, low + span, scale="linear", prior=prior)


@st.composite
def space_strategy(draw, min_size: int = 1, max_size: int = 3) -> Space:
    size = draw(st.integers(min_size, max_size))
    params = {f"p{k}": draw(parameter_strategy()) for k in range(size)}
    return Space(params)


@settings(max_examples=40, deadline=None)
@given(
    space=space_strategy(1, 3),
    u_a=st.floats(min_value=1e-5, max_value=0.45),
    u_b=st.floats(min_value=0.55, max_value=1.0 - 1e-5),
    overshoot=st.floats(min_value=0.5, max_value=5.0),
)
def test_parameter_and_space_transforms_are_inverses_monotone_and_bounded(
    space, u_a, u_b, overshoot
):
    unit_a = np.full(space.size, u_a)
    unit_b = np.full(space.size, u_b)
    pts = space.from_unit(np.vstack([unit_a, unit_b]))
    pa, pb = pts[0], pts[1]

    # Bounds and strict monotonicity from unit cube to search space.
    assert space.holds(pa) and space.holds(pb)
    assert np.all(pa < pb)

    # Round-trips: to_unit(from_unit(u)) == u and from_unit(to_unit(p)) == p.
    np.testing.assert_allclose(space.to_unit(pa), unit_a, rtol=1e-9, atol=1e-9)
    np.testing.assert_allclose(space.to_unit(pb), unit_b, rtol=1e-9, atol=1e-9)
    np.testing.assert_allclose(space.from_unit(space.to_unit(pa))[0], pa, rtol=1e-9, atol=1e-9)

    # Search space <-> SI round-trip and clamping outside bounds.
    vals = space.values(pa)
    np.testing.assert_allclose(space.point(vals), pa, rtol=1e-11, atol=1e-11)
    for k, (name, param) in enumerate(space.parameters.items()):
        assert param.low <= vals[name] <= param.high
        assert param.back(param.forward(vals[name])) == pytest.approx(vals[name], rel=1e-12)
        assert param.back(space.low[k] - overshoot) == pytest.approx(param.low, rel=1e-12)
        assert param.back(space.high[k] + overshoot) == pytest.approx(param.high, rel=1e-12)


@settings(max_examples=40, deadline=None)
@given(
    space=space_strategy(1, 3),
    n_samples=st.integers(4, 20),
    seed=st.integers(0, 10_000),
    delta_share=st.floats(min_value=0.05, max_value=0.45),
)
def test_samplers_stay_inside_bounds_and_lhs_stratifies_each_axis(
    space, n_samples, seed, delta_share
):
    rng = np.random.default_rng(seed)

    # Space.draw and random_search stay strictly inside bounds.
    drawn = space.draw(n_samples, rng)
    assert drawn.shape == (n_samples, space.size)
    assert all(space.holds(p) for p in drawn)

    rs_points = next(random_search(space, Options(), np.random.default_rng(seed), n_samples))
    assert rs_points.shape == (n_samples, space.size)
    assert all(space.holds(p) for p in rs_points)

    # Grid stays in bounds and touches both ends along every axis.
    g_points = next(grid(space, GridOptions(points=2), np.random.default_rng(seed), 2**space.size))
    assert g_points.shape == (2**space.size, space.size)
    assert all(space.holds(p) for p in g_points)
    np.testing.assert_allclose(g_points.min(axis=0), space.low, rtol=1e-12, atol=1e-12)
    np.testing.assert_allclose(g_points.max(axis=0), space.high, rtol=1e-12, atol=1e-12)

    # LHS stays in bounds and places exactly one point in each 1/n stratum on every axis.
    lhs_points = next(lhs(space, LhsOptions(), np.random.default_rng(seed), n_samples))
    assert lhs_points.shape == (n_samples, space.size)
    assert all(space.holds(p) for p in lhs_points)
    unit_back = np.array([space.to_unit(p) for p in lhs_points])
    for k in range(space.size):
        bins = np.floor(np.clip(unit_back[:, k], 0.0, 1.0 - 1e-12) * n_samples).astype(int)
        assert sorted(bins.tolist()) == list(range(n_samples))

    # Prior density is -inf outside bounds and symmetric around the midpoint on search scale.
    mid = 0.5 * (space.low + space.high)
    offset = delta_share * space.width
    assert space.log_prior(mid + offset) == pytest.approx(space.log_prior(mid - offset), rel=1e-12)
    outside = space.high + 0.1 * space.width
    assert space.log_prior(outside) == -math.inf


@settings(max_examples=30, deadline=None)
@given(
    space=space_strategy(1, 2),
    pos_share=st.floats(min_value=0.0, max_value=1.0),
    network=st.booleans(),
    accuracy=st.floats(min_value=0.05, max_value=5.0),
    scale=st.floats(min_value=0.2, max_value=10.0),
    metric=st.sampled_from(["rmse", "nse"]),
    seed=st.integers(0, 10_000),
)
def test_uncertainty_steps_stay_in_bounds_and_covariance_scales_with_accuracy(
    space, pos_share, network, accuracy, scale, metric, seed
):
    # Steps always move inside the bounds and never vanish.
    point = space.low + pos_share * space.width
    step = steps(space, point, network=network)
    assert np.all(step != 0.0)
    assert space.holds(point + step)

    # Evaluate linearised uncertainty at an interior point on an exact linear forward model.
    rng = np.random.default_rng(seed)
    n_obs = 24
    p = space.size
    center = 0.5 * (space.low + space.high)
    step_c = steps(space, center, network=False)
    # Well-conditioned Jacobian with correlated columns so off-diagonals are non-zero.
    raw = rng.standard_normal((n_obs, p))
    jac, _ = np.linalg.qr(raw)
    if p == 2:
        jac[:, 1] = 0.8 * jac[:, 1] + 0.3 * jac[:, 0]
    jac = jac * (10.0 / space.width[None, :])
    simulated = np.linspace(1.0, 5.0, n_obs)
    noise = rng.normal(0.0, 0.2, size=n_obs)
    observed = simulated + noise
    moved = simulated[None, :] + (jac * step_c[None, :]).T

    # Fixed parameter perturbation aligned with J @ delta_true should shift fitted params by -delta_true.
    delta_true = rng.uniform(-0.1, 0.1, size=p) * space.width
    ds = jac @ delta_true
    fixed_arr = np.stack([simulated - ds, simulated + ds], axis=0)[None, :, :]
    station = np.zeros(n_obs, dtype=int)

    misfit_1 = Misfit(
        name="q",
        metric=metric,
        weight=1.0,
        simulated=simulated,
        observed=observed,
        station=station,
        moved=moved,
        fixed=fixed_arr,
        accuracy=accuracy,
    )
    misfit_k = Misfit(
        name="q",
        metric=metric,
        weight=1.0,
        simulated=simulated,
        observed=observed,
        station=station,
        moved=moved,
        fixed=fixed_arr,
        accuracy=scale * accuracy,
    )
    unc_1 = linearised(space, center, step_c, [misfit_1], fixed={"f0": (1.0, 2.0)})
    unc_k = linearised(space, center, step_c, [misfit_k], fixed={"f0": (1.0, 2.0)})

    # Covariance is symmetric positive semi-definite and scales quadratically with accuracy.
    cov_scale = max(1.0, float(np.max(np.abs(unc_1.covariance))))
    np.testing.assert_allclose(unc_1.covariance, unc_1.covariance.T, atol=1e-12 * cov_scale)
    assert np.min(np.linalg.eigvalsh(unc_1.covariance)) >= -1e-12 * cov_scale
    np.testing.assert_allclose(
        unc_k.covariance,
        (scale**2) * unc_1.covariance,
        rtol=1e-10,
        atol=1e-11 * (scale**2) * cov_scale,
    )
    # A width is the root of the covariance, inside the bounds, or it is not given.
    for found in (unc_1, unc_k):
        for k, name in enumerate(space.names):
            width, param = found.widths[name], space.parameters[name]
            assert param.low <= width.low <= width.high <= param.high
            if width.kind != "none":
                assert width.sigma == pytest.approx(math.sqrt(found.covariance[k, k]), rel=1e-10)

    # Shift law: with fixed at its high end (s0 + J @ delta_true), fitted values move by -delta_true.
    high_shift = next(s for s in unc_1.shifts if s.end == "high")
    for k, (name, param) in enumerate(space.parameters.items()):
        expected = 10.0 ** (-delta_true[k]) if param.scale == "log" else -delta_true[k]
        assert high_shift.change[name] == pytest.approx(expected, rel=1e-9, abs=1e-9)


@settings(max_examples=30, deadline=None)
@given(
    n_obs=st.integers(12, 35),
    rho_target=st.floats(min_value=0.1, max_value=0.9),
    accuracy=st.floats(min_value=0.1, max_value=2.0),
    seed=st.integers(0, 10_000),
)
def test_uncertainty_ar1_recursion_matches_dense_toeplitz_covariance(
    n_obs, rho_target, accuracy, seed
):
    rng = np.random.default_rng(seed)
    space = Space({"a": Parameter(0.0, 10.0), "b": Parameter(1e-5, 1e-1, scale="log")})
    center = 0.5 * (space.low + space.high)
    step = steps(space, center, network=False)

    # Build an AR(1) residual sequence so lag-1 autocorrelation is strictly positive.
    eps = rng.normal(0.0, 1.0, size=n_obs)
    residual = np.empty(n_obs)
    residual[0] = eps[0]
    for i in range(1, n_obs):
        residual[i] = rho_target * residual[i - 1] + eps[i]
    assume(float(residual @ residual) > 1e-6)
    r1 = min(max(float((residual[:-1] @ residual[1:]) / (residual @ residual)), 0.0), 0.99)
    assume(r1 > 0.05)

    # Well-conditioned sensitivity matrix J (n_obs, 2).
    t = np.linspace(-1.0, 1.0, n_obs)
    jac = np.column_stack([np.ones(n_obs), t])
    simulated = np.linspace(2.0, 6.0, n_obs)
    observed = simulated + residual
    moved = simulated[None, :] + (jac * step[None, :]).T

    misfit = Misfit(
        name="q",
        metric="nse",
        weight=1.0,
        simulated=simulated,
        observed=observed,
        station=np.zeros(n_obs, dtype=int),
        moved=moved,
        fixed=np.zeros((0, 2, n_obs)),
        accuracy=accuracy,
    )
    unc = linearised(space, center, step, [misfit])

    # Independent dense reference: A^-1 (J^T W S W J) A^-1 with S_ij = accuracy^2 * r1^|i-j|.
    sst = float(np.sum((observed - observed.mean()) ** 2))
    w = 1.0 / sst
    idx = np.arange(n_obs)
    toeplitz = (accuracy**2) * (r1 ** np.abs(idx[:, None] - idx[None, :]))
    normal = w * (jac.T @ jac)
    middle = (w**2) * (jac.T @ toeplitz @ jac)
    inv_a = np.linalg.inv(normal)
    expected_cov = inv_a @ middle @ inv_a

    np.testing.assert_allclose(unc.covariance, expected_cov, rtol=1e-10, atol=1e-12)
