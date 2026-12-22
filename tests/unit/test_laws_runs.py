"""Property laws for `hydromodpy/runs/` and `hydromodpy/figures/`.

Covers `runs/score.py` (perfect scores, metric symmetries/scaling, period containment, gauge
drainage monotonicity), `runs/network.py` (zero-distance self-match, empty network cap,
release monotonicity, recharge-threshold scaling), `figures/quantities.py` (colour norm bounds,
signed symmetry, extend flags), and `figures/recessions.py` (exact linear-reservoir recovery,
Boussinesq late-time slope, time-shift invariance, recharge filtering, coefficient scaling).
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from hydromodpy.figures.quantities import norm_of, shown
from hydromodpy.figures.recessions import (
    brutsaert_nieber_coefficient,
    fit_recession,
    recession_cloud,
)
from hydromodpy.grid import Grid
from hydromodpy.mesh.regular import quad_grid
from hydromodpy.runs.network import NetworkGround, prepare_network, score_release
from hydromodpy.runs.network_options import NetworkOptions
from hydromodpy.runs.score import (
    Ground,
    Outputs,
    gauge_place,
    observed_on,
    score_pairs,
    simulated,
    steps_in,
)
from hydromodpy.terrain.network import downstream_closure
from hydromodpy.terrain.network_extent import flowing_cells
from hydromodpy.terrain.routing import build_downhill_graph, build_downslope_metric

PERFECT_MAX = (
    "nse",
    "kge",
    "nse_log",
    "nse_delta",
    "correlation",
    "kge_r",
    "kge_alpha",
    "kge_beta",
)
PERFECT_ZERO = ("rmse", "mae", "bias", "pbias", "bfi_error", "bfi_gap")


def _flt(lo: float, hi: float):
    return st.floats(lo, hi, allow_nan=False, allow_infinity=False)


def _regular_grid(nrow: int, ncol: int, dx: float = 20.0, dy: float = 20.0) -> Grid:
    v, c = quad_grid(nrow, ncol, dx, dy, 0.0, 0.0)
    return Grid(v, c, v[c].mean(axis=1), engine="regular", shape=(nrow, ncol))


def _ground(grid: Grid, surface: np.ndarray, recharge: float) -> NetworkGround:
    n = grid.n_cells
    return NetworkGround(
        grid, surface, grid.area, np.ones(n, dtype=bool), None, 0, None, recharge, np.empty(0, int)
    )


@settings(max_examples=35, deadline=None)
@given(
    scale=_flt(0.2, 10.0),
    shift=_flt(-5.0, 5.0),
    win_start=st.integers(0, 10),
    win_len=st.integers(15, 25),
    seed=st.integers(0, 10_000),
)
def test_score_perfect_simulation_metric_laws_and_gauge_drainage(
    scale, shift, win_start, win_len, seed
):
    rng = np.random.default_rng(seed)
    n_days = 45
    t0 = np.datetime64("2020-01-01")
    starts = np.arange(t0, t0 + np.timedelta64(n_days, "D")).astype("datetime64[s]")
    ends = starts + np.timedelta64(86400, "s")
    obs_vals = 2.0 + rng.uniform(0.1, 4.0, size=n_days)
    obs_vals[2::10] = 0.2  # clear troughs so Wallingford turning points exist for BFI
    idx = pd.DatetimeIndex(starts)
    observed = observed_on(starts, ends, "discharge", pd.Series(obs_vals, index=idx))

    perfect = observed.against(obs_vals)
    for name in PERFECT_MAX:
        assert score_pairs(name, perfect) == pytest.approx(1.0, rel=1e-10, abs=1e-10)
    for name in PERFECT_ZERO:
        assert score_pairs(name, perfect) == pytest.approx(0.0, abs=1e-10)

    sim_vals = obs_vals + rng.normal(0.0, 0.5, size=n_days)
    pairs = observed.against(sim_vals)
    swapped = observed_on(starts, ends, "discharge", pd.Series(sim_vals, index=idx)).against(
        obs_vals
    )
    assert score_pairs("rmse", pairs) == pytest.approx(score_pairs("rmse", swapped), rel=1e-12)
    assert score_pairs("mae", pairs) == pytest.approx(score_pairs("mae", swapped), rel=1e-12)
    assert score_pairs("bias", pairs) == pytest.approx(-score_pairs("bias", swapped), rel=1e-12)

    sc_obs = observed_on(starts, ends, "discharge", pd.Series(scale * obs_vals, index=idx))
    assert score_pairs("rmse", sc_obs.against(scale * sim_vals)) == pytest.approx(
        scale * score_pairs("rmse", pairs), rel=1e-11
    )
    sh_obs = observed_on(starts, ends, "discharge", pd.Series(obs_vals + shift, index=idx))
    assert score_pairs("rmse", sh_obs.against(sim_vals + shift)) == pytest.approx(
        score_pairs("rmse", pairs), rel=1e-11, abs=1e-11
    )

    p0 = str(starts[win_start].astype("datetime64[D]"))
    p1 = str(starts[win_start + win_len].astype("datetime64[D]"))
    mask = steps_in(starts, ends, "mean", (p0, p1))
    assert int(mask.sum()) == win_len + 1
    assert not mask[:win_start].any() and not mask[win_start + win_len + 1 :].any()

    grid = _regular_grid(4, 4, 20.0, 20.0)
    rows, cols = np.divmod(np.arange(grid.n_cells), 4)
    surface = 10.0 * rows + 3.0 * cols
    graph = build_downhill_graph(surface, grid.cells, centroids=grid.centres)
    ground = Ground(grid, np.ones((1, grid.n_cells), dtype=bool), graph.downstream, surface, None)

    p_out = gauge_place(ground, "out", tuple(grid.centres[0]), snap=1.0)
    p_up = gauge_place(ground, "up", tuple(grid.centres[grid.n_cells - 1]), snap=1.0)
    assert p_out.area_share == pytest.approx(1.0, rel=1e-12)
    assert 0.0 < p_up.area_share < p_out.area_share

    release = rng.uniform(0.0, 2.0, size=(3, grid.n_cells))
    land = rng.uniform(0.0, 1.0, size=3)
    ts = pd.DataFrame(
        {
            "station_id": ["catchment"] * 3,
            "variable": ["discharge"] * 3,
            "timestep": [0, 1, 2],
            "value": release.sum(axis=1) + land,
        }
    )
    budgets = pd.DataFrame(
        {
            "timestep": [0, 1, 2],
            "zone_id": ["domain"] * 3,
            "term": ["budget_drain"] * 3,
            "flux_out": release.sum(axis=1),
        }
    )
    out = Outputs(
        "r", None, None, lambda k: release, lambda k: ts if k == "timeseries" else budgets
    )
    np.testing.assert_allclose(
        simulated(out, "discharge", p_out), release.sum(axis=1) + land, rtol=1e-12
    )


@settings(max_examples=30, deadline=None)
@given(
    nrow=st.integers(3, 5),
    ncol=st.integers(3, 5),
    recharge=_flt(1e-9, 1e-6),
    scale=_flt(0.2, 10.0),
    seed=st.integers(0, 10_000),
)
def test_runs_network_score_vanishes_on_exact_match_and_is_scale_invariant(
    nrow, ncol, recharge, scale, seed
):
    rng = np.random.default_rng(seed)
    grid = _regular_grid(nrow, ncol, 25.0, 25.0)
    n = grid.n_cells
    rows, cols = np.divmod(np.arange(n), ncol)
    surface = 10.0 * rows + 3.0 * cols + rng.uniform(0.0, 0.2, size=n)
    metric = build_downslope_metric(surface, grid.cells, centroids=grid.centres)

    seed_mask = np.zeros(n, dtype=bool)
    seed_mask[int(rng.integers(1, n))] = True
    obs_mask = downstream_closure(metric, seed_mask)

    opts = NetworkOptions(seepage_threshold=0.5, max_catchment_mismatch=False, state="last")
    prepared = prepare_network(_ground(grid, surface, recharge), obs_mask, opts)

    exact = score_release(prepared, np.where(obs_mask, 5.0 * recharge * grid.area, 0.0), None)
    assert exact.signed == pytest.approx(0.0, abs=1e-12)
    assert exact.gap == pytest.approx(0.0, abs=1e-12)
    assert exact.mean == pytest.approx(0.0, abs=1e-12)

    empty = score_release(prepared, np.zeros(n), None)
    assert empty.signed == pytest.approx(-prepared.geometry.saturation_cap_m, rel=1e-12)
    # Positive seepage strictly below threshold also produces an empty simulated network.
    sub = score_release(prepared, 0.25 * recharge * grid.area, None)
    assert sub.signed == pytest.approx(-prepared.geometry.saturation_cap_m, rel=1e-12)

    prepared_s = prepare_network(_ground(grid, surface, scale * recharge), obs_mask, opts)
    rel = rng.uniform(0.0, 2.0 * recharge, size=n) * grid.area
    assert score_release(prepared_s, scale * rel, None).signed == pytest.approx(
        score_release(prepared, rel, None).signed, rel=1e-12, abs=1e-12
    )

    stack = rng.uniform(0.0, 4.0 * recharge, size=(4, n)) * grid.area[None, :]
    kw = dict(threshold_m3_s=prepared.geometry.threshold_m3_s, metric=prepared.geometry.metric)
    f1 = flowing_cells(stack, **kw).flowing.mean(axis=0)
    f2 = flowing_cells(2.0 * stack, **kw).flowing.mean(axis=0)
    assert np.all((f1 >= 0.0) & (f1 <= f2 + 1e-12) & (f2 <= 1.0))


@settings(max_examples=10, deadline=None)
@given(nrow=st.integers(3, 5), ncol=st.integers(3, 5))
def test_empty_simulated_network_has_nan_distance_mean(nrow, ncol):
    grid = _regular_grid(nrow, ncol, 25.0, 25.0)
    rows, cols = np.divmod(np.arange(grid.n_cells), ncol)
    obs_mask = np.zeros(grid.n_cells, dtype=bool)
    obs_mask[0] = True
    opts = NetworkOptions(seepage_threshold=0.5, max_catchment_mismatch=False, state="last")
    prepared = prepare_network(_ground(grid, 10.0 * rows + 3.0 * cols, 1e-8), obs_mask, opts)
    assert math.isnan(score_release(prepared, np.zeros(grid.n_cells), None).mean)


@settings(max_examples=40, deadline=None)
@given(
    vals=st.lists(_flt(-50.0, 50.0), min_size=3, max_size=25),
    var=st.sampled_from(["head", "budget_drain", "hydraulic_conductivity", "specific_discharge_x"]),
    low_share=_flt(-0.2, 0.4),
    high_share=_flt(0.6, 1.2),
)
def test_figures_norm_bounds_signed_symmetry_and_extend_flags(vals, var, low_share, high_share):
    how = shown(var)
    arr = np.round(np.asarray(vals, dtype=float), 6)  # no subnormal range, which divides badly
    arr = np.abs(arr) + 1e-3 if how.log else arr

    norm, extend = norm_of(arr, how, limits=None, log=how.log)
    assert extend == "neither" and norm.vmin < norm.vmax
    mapped = np.asarray(norm(arr), dtype=float)
    assert np.all((mapped >= -1e-12) & (mapped <= 1.0 + 1e-12))

    if how.signed and not how.log:
        assert norm.vmin == pytest.approx(-norm.vmax, rel=1e-12)
        assert float(norm(0.0)) == pytest.approx(0.5, abs=1e-12)

    lo_val, hi_val = float(arr.min()), float(arr.max())
    assume(hi_val > lo_val + 1e-6)
    lim_lo = lo_val + low_share * (hi_val - lo_val)
    lim_hi = lo_val + high_share * (hi_val - lo_val)
    if how.log:
        assume(lim_lo > 0.0)
    _, ext_lim = norm_of(arr, how, limits=(lim_lo, lim_hi), log=how.log)
    expected = {(True, True): "both", (True, False): "min", (False, True): "max"}.get(
        (lo_val < lim_lo, hi_val > lim_hi), "neither"
    )
    assert ext_lim == expected

    c = float(arr[0])
    c_norm, c_ext = norm_of(np.full(5, c), how, limits=None, log=how.log)
    assert c_ext == "neither" and c_norm.vmin < c < c_norm.vmax


@settings(max_examples=40, deadline=None)
@given(
    q0=_flt(0.05, 50.0),
    tau_days=_flt(5.0, 200.0),
    dt_days=_flt(0.5, 3.0),
    t_shift=_flt(-1e6, 1e6),
    k=_flt(1e-6, 1e-2),
    sy=_flt(0.01, 0.35),
    length=_flt(100.0, 5e4),
    area=_flt(1e5, 1e9),
    scale=_flt(0.2, 8.0),
)
def test_recessions_recover_linear_and_boussinesq_laws_and_scale_homogeneously(
    q0, tau_days, dt_days, t_shift, k, sy, length, area, scale
):
    dt, tau = dt_days * 86400.0, tau_days * 86400.0
    times = np.arange(20, dtype=float) * dt
    q_lin = q0 * np.exp(-times / tau)
    flow, rate, _, idx = recession_cloud(q_lin, times)
    a_fit, b_fit, a_env = fit_recession(flow, rate)
    expected_a = (2.0 / dt) * math.tanh(dt / (2.0 * tau))
    assert idx.size == times.size - 1 and b_fit == pytest.approx(1.0, abs=1e-10)
    assert a_fit == pytest.approx(expected_a, rel=1e-10)
    assert a_env == pytest.approx(a_fit, rel=1e-10)

    flow_s, rate_s, _, idx_s = recession_cloud(q_lin, times + t_shift)
    np.testing.assert_allclose(flow_s, flow, rtol=1e-12)
    np.testing.assert_allclose(rate_s, rate, rtol=1e-12)
    np.testing.assert_array_equal(idx_s, idx)

    rech = np.linspace(0.0, 2e-7, times.size)
    _, _, r_lo, idx_lo = recession_cloud(q_lin, times, rech, max_recharge_m_s=0.5e-7)
    _, _, r_hi, idx_hi = recession_cloud(q_lin, times, rech, max_recharge_m_s=1.5e-7)
    assert set(idx_lo.tolist()).issubset(set(idx_hi.tolist()))
    assert np.all(r_lo <= 0.5e-7 + 1e-15) and np.all(r_hi <= 1.5e-7 + 1e-15)

    # Late-time Boussinesq exact solution Q(t) = (Q0^(-1/2) + 0.5 * a_true * t)^(-2) gives b = 1.5.
    a_true = 1.0 / (q0**0.5 * 50.0 * 86400.0)
    t_fine = np.arange(30, dtype=float) * (0.25 * 86400.0)
    fb, rb, _, _ = recession_cloud((q0 ** (-0.5) + 0.5 * a_true * t_fine) ** (-2.0), t_fine)
    a_bn, b_bn, _ = fit_recession(fb, rb)
    assert b_bn == pytest.approx(1.5, abs=1e-3) and a_bn == pytest.approx(a_true, rel=1e-3)

    a2 = brutsaert_nieber_coefficient(k=k, sy=sy, stream_length=length, area=area, sides=2)
    a1 = brutsaert_nieber_coefficient(k=k, sy=sy, stream_length=length, area=area, sides=1)
    assert a2 == pytest.approx(2.0 * a1, rel=1e-12)
    assert brutsaert_nieber_coefficient(
        k=scale * k, sy=sy, stream_length=length, area=area, sides=2
    ) == pytest.approx(a2 * scale**0.5, rel=1e-12)
    assert brutsaert_nieber_coefficient(
        k=k, sy=scale * sy, stream_length=scale * length, area=scale * area, sides=2
    ) == pytest.approx(a2 * scale ** (-1.5), rel=1e-12)


def test_the_share_of_a_gauge_is_over_the_active_cells():
    grid = _regular_grid(4, 4, 20.0, 20.0)
    rows, cols = np.divmod(np.arange(grid.n_cells), 4)
    surface = 10.0 * rows + 3.0 * cols
    graph = build_downhill_graph(surface, grid.cells, centroids=grid.centres)
    active = (rows < 2)[None, :]  # half of the grid is outside the model
    ground = Ground(grid, active, graph.downstream, surface, None)

    at_outlet = gauge_place(ground, "out", tuple(grid.centres[0]), snap=1.0)

    assert at_outlet.area_share == pytest.approx(1.0, rel=1e-12)
    assert not at_outlet.upstream[rows >= 2].any()
