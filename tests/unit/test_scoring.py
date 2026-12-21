"""Scoring kernels and the table of metrics.

Expected values are the outputs of the v2 functions (``hydromodpy.core.scoring.metrics``,
``baseflow``, ``cost_margin``, ``results.score.score_metric`` and the network kernels of
``calibration.criteria``) on the same inputs, pasted as literals.
"""

from __future__ import annotations

import math
import warnings

import numpy as np
import pytest

from hydromodpy import scoring

nan = float("nan")


def same(actual: float, expected: float) -> None:
    if math.isnan(expected):
        assert math.isnan(actual)
    else:
        assert actual == pytest.approx(expected, rel=1e-9, abs=1e-12)


PAIRS = {
    "plain": ([1.0, 2.0, 3.0, 4.0, 5.0, 6.0], [1.1, 1.9, 3.3, 3.8, 5.4, 5.7]),
    "nan_aligned": ([1.0, 2.0, nan, 4.0, 5.0, 6.0], [1.1, nan, 3.3, 3.8, 5.4, 5.7]),
    "constant_obs": ([1.0, 2.0, 3.0, 4.0], [2.0, 2.0, 2.0, 2.0]),
    "all_nan": ([nan, nan, nan], [1.0, 2.0, 3.0]),
    "negatives": ([-1.0, 0.5, 2.0, 4.0, 8.0], [0.2, -0.3, 2.5, 3.5, 9.0]),
    "zero_sum_obs": ([1.0, -1.0, 2.0], [1.0, -1.0, 0.0]),
    "constant_sim": ([3.0, 3.0, 3.0, 3.0], [1.0, 2.0, 3.0, 5.0]),
    "single": ([1.0], [2.0]),
}

# v2: metrics.{rmse,nse,kge,mae,log_nse,bias,pbias,correlation} and the kge parts.
PLAIN_ROWS = [
    ("rmse", "plain", 0.25819888974716115),
    ("nse", "plain", 0.9763220205209155),
    ("kge", "plain", 0.9769122793429577),
    ("mae", "plain", 0.2333333333333334),
    ("nse_log", "plain", 0.9843326242912096),
    ("bias", "plain", -0.03333333333333336),
    ("pbias", "plain", -0.9433962264150952),
    ("correlation", "plain", 0.9887175004198554),
    ("kge_r", "plain", 0.9887175004198554),
    ("kge_alpha", "plain", 1.0177974269027923),
    ("kge_beta", "plain", 0.9905660377358491),
    ("rmse", "nan_aligned", 0.2738612787525832),
    ("nse", "nan_aligned", 0.9774436090225563),
    ("kge", "nan_aligned", 0.9719181561239867),
    ("mae", "nan_aligned", 0.2500000000000001),
    ("nse_log", "nan_aligned", 0.9886032718164228),
    ("bias", "nan_aligned", -1.1102230246251565e-16),
    ("pbias", "nan_aligned", -2.7755575615628914e-15),
    ("correlation", "nan_aligned", 0.9893362680821131),
    ("kge_r", "nan_aligned", 0.9893362680821131),
    ("kge_alpha", "nan_aligned", 1.025978352085154),
    ("kge_beta", "nan_aligned", 1.0),
    ("rmse", "constant_obs", 1.224744871391589),
    ("nse", "constant_obs", nan),
    ("kge", "constant_obs", nan),
    ("mae", "constant_obs", 1.0),
    ("nse_log", "constant_obs", nan),
    ("bias", "constant_obs", 0.5),
    ("pbias", "constant_obs", 25.0),
    ("correlation", "constant_obs", nan),
    ("kge_r", "constant_obs", nan),
    ("kge_alpha", "constant_obs", nan),
    ("kge_beta", "constant_obs", nan),
    ("rmse", "all_nan", nan),
    ("nse", "all_nan", nan),
    ("kge", "all_nan", nan),
    ("mae", "all_nan", nan),
    ("nse_log", "all_nan", nan),
    ("bias", "all_nan", nan),
    ("pbias", "all_nan", nan),
    ("correlation", "all_nan", nan),
    ("kge_r", "all_nan", nan),
    ("kge_alpha", "all_nan", nan),
    ("kge_beta", "all_nan", nan),
    ("rmse", "negatives", 0.8461678320522472),
    ("nse", "negatives", 0.9351778083580792),
    ("kge", "negatives", 0.8848624484759195),
    ("mae", "negatives", 0.8),
    ("nse_log", "negatives", 0.4246289898882427),
    ("bias", "negatives", -0.27999999999999997),
    ("pbias", "negatives", -9.395973154362416),
    ("correlation", "negatives", 0.971210283586388),
    ("kge_r", "negatives", 0.971210283586388),
    ("kge_alpha", "negatives", 0.9400051931577893),
    ("kge_beta", "negatives", 0.9060402684563759),
    ("rmse", "zero_sum_obs", 1.1547005383792515),
    ("nse", "zero_sum_obs", -1.0),
    ("kge", "zero_sum_obs", nan),
    ("mae", "zero_sum_obs", 0.6666666666666666),
    ("nse_log", "zero_sum_obs", -0.9806984442406566),
    ("bias", "zero_sum_obs", 0.6666666666666666),
    ("pbias", "zero_sum_obs", nan),
    ("correlation", "zero_sum_obs", 0.6546536707079771),
    ("kge_r", "zero_sum_obs", nan),
    ("kge_alpha", "zero_sum_obs", nan),
    ("kge_beta", "zero_sum_obs", nan),
    ("rmse", "constant_sim", 1.5),
    ("nse", "constant_sim", -0.02857142857142847),
    ("kge", "constant_sim", nan),
    ("mae", "constant_sim", 1.25),
    ("nse_log", "constant_sim", -0.1762006155639153),
    ("bias", "constant_sim", 0.25),
    ("pbias", "constant_sim", 9.090909090909092),
    ("correlation", "constant_sim", nan),
    ("kge_r", "constant_sim", nan),
    ("kge_alpha", "constant_sim", nan),
    ("kge_beta", "constant_sim", nan),
    ("rmse", "single", 1.0),
    ("nse", "single", nan),
    ("kge", "single", nan),
    ("mae", "single", 1.0),
    ("nse_log", "single", nan),
    ("bias", "single", -1.0),
    ("pbias", "single", -50.0),
    ("correlation", "single", nan),
    ("kge_r", "single", nan),
    ("kge_alpha", "single", nan),
    ("kge_beta", "single", nan),
]


@pytest.mark.parametrize(("metric", "pair", "expected"), PLAIN_ROWS)
def test_a_plain_metric_scores_the_nan_aligned_pair(metric, pair, expected):
    sim, obs = PAIRS[pair]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        value = scoring.METRICS[metric].fn(sim, obs)
    assert isinstance(value, float)
    same(value, expected)


def test_a_shape_mismatch_is_refused():
    with pytest.raises(ValueError, match="shape mismatch"):
        scoring.align([1.0, 2.0], [1.0])


def test_nse_is_nan_when_the_observed_spread_is_rounding_noise():
    # The mean of seven 0.1 is not exactly 0.1 in floating point (v2 SPREAD_FLOOR rule).
    # The v2 compares only the standard deviation of the KGE to an exact zero, so the
    # KGE parts of such a series are not NaN there, and they are kept as they are.
    assert math.isnan(scoring.nse([0.1, 0.2, 0.3, 0.1, 0.2, 0.3, 0.1], [0.1] * 7))


def test_the_kge_warns_when_a_division_is_undefined():
    with pytest.warns(UserWarning, match="constant"):
        scoring.kge([1, 2, 3], [2, 2, 2])


def test_the_kge_returns_its_parts_in_the_2009_form():
    sim, obs = PAIRS["plain"]
    parts = scoring.kge(sim, obs)
    assert set(parts) == {"kge", "r", "alpha", "beta"}
    r, alpha, beta = parts["r"], parts["alpha"], parts["beta"]
    assert parts["kge"] == pytest.approx(
        1 - math.sqrt((r - 1) ** 2 + (alpha - 1) ** 2 + (beta - 1) ** 2), rel=1e-12
    )


# v2: metrics.log_floor
@pytest.mark.parametrize(
    ("observed", "expected"),
    [
        ([1, 2, 3], 0.02),
        ([0.0, -1], 0.01),
        ([1e-12, 2e-12], 1e-09),
        ([nan, 100.0, 300.0], 2.0),
    ],
)
def test_the_log_floor_is_the_larger_of_1e9_and_one_percent_of_the_median_positive(
    observed, expected
):
    assert scoring.log_floor(observed) == pytest.approx(expected, rel=1e-12)


def test_negatives_are_clipped_and_counted_and_nan_is_not():
    # v2: metrics.clip_negatives
    sim, obs, count = scoring.clip_negatives([-1, 2, nan, -3], [1, -2, 3, nan])
    assert sim.tolist()[:2] == [0.0, 2.0] and math.isnan(sim[2]) and sim[3] == 0.0
    assert obs.tolist()[:3] == [1.0, 0.0, 3.0] and math.isnan(obs[3])
    assert count == 3


def test_pbias_has_the_sign_of_bias():
    sim, obs = PAIRS["negatives"]
    assert scoring.bias(sim, obs) < 0 > scoring.pbias(sim, obs)


def _series():
    rng = np.random.default_rng(0)
    n = 800
    t = np.arange(n, dtype=float)
    obs = 10 + 3 * np.sin(2 * np.pi * t / 365.25) + rng.normal(0, 0.5, n)
    sim = obs + rng.normal(0, 0.7, n) + 0.4
    return t, sim, obs


def _dated_inputs(case):
    t, sim, obs = _series()
    if case == "nodates":
        return sim, obs, {}
    if case == "daily":
        return sim, obs, {"sample_days": 1.0, "times_days": t}
    if case == "gap":
        shifted = t.copy()
        shifted[300:] += 40
        return sim, obs, {"sample_days": 1.0, "times_days": shifted}
    rng = np.random.default_rng(5)
    tm = np.arange(0, 48) * 30.4375
    om = 10 + 3 * np.sin(2 * np.pi * tm / 365.25) + rng.normal(0, 0.5, 48)
    sm = om + rng.normal(0, 0.7, 48) + 0.4
    return sm, om, {"sample_days": 30.4375, "times_days": tm}


# v2: metrics.DATED_KERNELS
DATED_ROWS = [
    ("nse_delta", "nodates", -0.8191441329393907),
    ("nse_delta", "daily", -0.8191441329393907),
    ("nse_delta", "gap", -0.8193228597609816),
    ("nse_seasonal", "nodates", -1.5170227755559065),
    ("nse_seasonal", "daily", -1.5185508293615184),
    ("nse_seasonal", "gap", 0.15260152931519044),
    ("reservoir", "nodates", -0.9840592806854904),
    ("reservoir", "daily", -0.9848233075882964),
    ("reservoir", "gap", -0.15536900759700484),
    ("nse_delta", "monthly", 0.4948381892123773),
    ("nse_seasonal", "monthly", -1.79943069851935),
    ("reservoir", "monthly", -0.6522962546534863),
]


@pytest.mark.parametrize(("metric", "case", "expected"), DATED_ROWS)
def test_a_dated_metric_counts_its_cycle_and_window_in_samples_of_the_dates(metric, case, expected):
    sim, obs, dates = _dated_inputs(case)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        same(scoring.compute(metric, sim, obs, **dates), expected)


def test_nse_seasonal_needs_two_cycles():
    _, sim, obs = _series()
    with pytest.warns(UserWarning, match="two cycles"):
        assert math.isnan(scoring.nse_seasonal(sim[:500], obs[:500]))


def test_an_increment_never_spans_a_gap_of_the_dates():
    # Two runs of four days, 100 days apart: only the increments inside a run count.
    sim = np.array([1.0, 2, 4, 7, 5, 6, 8, 11])
    obs = np.array([1.0, 2, 3, 7, 5, 7, 8, 12])
    days = np.array([0.0, 1, 2, 3, 103, 104, 105, 106])
    d_sim = np.array([1.0, 2, 3, 1, 2, 3])
    d_obs = np.array([1.0, 1, 4, 2, 1, 4])
    expected = 1 - np.sum((d_sim - d_obs) ** 2) / np.sum((d_obs - d_obs.mean()) ** 2)
    assert scoring.nse_delta(sim, obs, times_days=days) == pytest.approx(expected, rel=1e-12)


def _discharge():
    rng = np.random.default_rng(3)
    tq = np.arange(200, dtype=float)
    spikes = np.maximum(0, rng.normal(0, 1.5, 200)) * (rng.random(200) > 0.8)
    q = 2 + np.abs(np.sin(tq / 20)) + spikes
    qs = q * 0.9 + 0.3 + np.maximum(0, rng.normal(0, 0.8, 200)) * (rng.random(200) > 0.7)
    return tq, qs, q


# v2: metrics.bfi_gap and bfi_error on a daily discharge
BFI_ROWS = [
    ("regular_days", -0.02406681933665933, 0.02406681933665933),
    ("no_dates", -0.02406681933665933, 0.02406681933665933),
    ("monthly_step", nan, nan),
    ("gap_of_5_days", -0.02403761892340328, 0.02403761892340328),
]


@pytest.mark.parametrize(("case", "gap", "error"), BFI_ROWS)
def test_the_baseflow_index_gap_and_error(case, gap, error):
    tq, qs, q = _discharge()
    days = {
        "regular_days": tq,
        "no_dates": None,
        "monthly_step": tq * 30.0,
        "gap_of_5_days": np.where(tq >= 100, tq + 5, tq),
    }[case]
    same(scoring.bfi_gap(qs, q, times_days=days), gap)
    same(scoring.bfi_error(qs, q, times_days=days), error)


def test_the_baseflow_indices_and_the_sample_days_path():
    tq, qs, q = _discharge()
    # v2: baseflow.baseflow_indices, DATED_KERNELS["bfi_error"] with sample_days
    indices = (0.9321243770315267, 0.9561911963681861)
    got = scoring.baseflow_indices(qs, q, times_days=tq)
    same(got[0], indices[0])
    same(got[1], indices[1])
    same(scoring.bfi_error(qs, q, sample_days=1.0), 0.02406681933665933)
    same(scoring.bfi_error(qs, q, sample_days=30.0), nan)


def test_the_wallingford_baseflow_never_exceeds_the_discharge():
    _, _, q = _discharge()
    base = scoring.wallingford(q)
    kept = np.isfinite(base)
    assert kept.any() and np.all(base[kept] <= q[kept])


# v2: calibration.criteria.hydrographic_network_distance.distance_gap, distance_mean
@pytest.mark.parametrize(
    ("values", "gap", "mean"),
    [
        ([120.0, 80.0], 40.0, 100.0),
        ([10.0, 30.0, 50.0, 20.0], 50.0, 55.0),
        ([-5.0, 40.0], 45.0, nan),
    ],
)
def test_the_network_distances(values, gap, mean):
    same(scoring.distance_gap(values), gap)
    same(scoring.distance_mean(values), mean)


@pytest.mark.parametrize("values", [[], [1.0], [1.0, 2.0, 3.0]])
def test_a_network_output_must_hold_pairs(values):
    with pytest.raises(ValueError, match="pairs"):
        scoring.distance_gap(values)


# v2: cost_margin.parse_cost_margin
@pytest.mark.parametrize(
    ("text", "kind", "value"),
    [
        ("5%", "relative", 0.05),
        ("75 m", "absolute", 75.0),
        ("0.5 km", "absolute", 500.0),
        ("250 cm", "absolute", 2.5),
        ("1e-1 %", "relative", 0.001),
    ],
)
def test_a_cost_margin_is_a_share_or_a_length(text, kind, value):
    margin = scoring.parse_cost_margin(text)
    assert margin.kind == kind
    assert margin.value == pytest.approx(value, rel=1e-12)


@pytest.mark.parametrize(
    ("value", "words"),
    [
        ("5", "has no unit"),
        (0.05, "has no unit"),
        ("abc", "is not a share or a length"),
        ("0%", "strictly positive"),
        ("-3 m", "strictly positive"),
        ("5 parsecs", "5 parsecs"),
    ],
)
def test_a_cost_margin_without_a_unit_or_value_is_refused(value, words):
    with pytest.raises(ValueError, match=words):
        scoring.parse_cost_margin(value)


# v2: results.score.score_metric on 800 daily pairs, one NaN a side and two negatives.
RUN_ROWS = [
    ("nse", 0.8211886837139455, 798, None),
    ("nse_log", 0.5350241511572161, 798, 1),
    ("reservoir", -0.6821664873885519, 798, None),
    ("nse_seasonal", -0.9052324411961179, 798, None),
    ("nse_delta", -0.4654663244987143, 798, None),
    ("kge", 0.91624777126162, 798, None),
    ("bfi_gap", -0.0541027718303031, 798, None),
]


@pytest.mark.parametrize(("metric", "value", "n_samples", "n_clipped"), RUN_ROWS)
def test_a_run_is_scored_on_the_finite_pairs_with_the_clip_count(
    metric, value, n_samples, n_clipped
):
    t, sim, obs = _series()
    sim[10] = nan
    obs[20] = -2.0
    sim[30], obs[30] = -1.0, nan
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        got = scoring.score_pair(metric, sim, obs, sample_days=1.0, times_days=t)
    assert got.n_samples == n_samples
    assert got.n_clipped == n_clipped
    same(got.value, value)


def test_a_run_without_a_finite_pair_scores_none_never_nan():
    got = scoring.score_pair("nse_log", [nan, 1.0], [2.0, nan])
    assert (got.value, got.n_samples, got.n_clipped) == (None, 0, 0)
    got = scoring.score_pair("nse", [1.0, 2.0, 3.0], [2.0, 2.0, 2.0])
    assert (got.value, got.n_samples, got.n_clipped) == (None, 3, None)


def test_a_network_metric_is_not_a_run_score():
    with pytest.raises(ValueError, match="network"):
        scoring.score_pair("distance_gap", [1.0, 2.0], [1.0, 2.0])


# v2: results.catalog.constants.cost_of
@pytest.mark.parametrize(
    ("metric", "score", "cost"),
    [
        ("nse", 0.7, 0.30000000000000004),
        ("rmse", 0.7, 0.7),
        ("bfi_error", 0.7, 0.7),
        ("kge", 0.7, 0.30000000000000004),
        ("nse_log", 0.7, 0.30000000000000004),
        ("distance_gap", 0.7, 0.7),
    ],
)
def test_the_cost_is_one_minus_a_max_score_and_the_score_of_a_min_one(metric, score, cost):
    assert scoring.cost_of(metric, score) == pytest.approx(cost, abs=1e-12)


@pytest.mark.parametrize("metric", ["bias", "pbias", "kge_alpha", "bfi_gap"])
def test_a_metric_best_at_a_target_has_no_cost(metric):
    with pytest.raises(ValueError, match="no cost to minimise"):
        scoring.cost_of(metric, 0.1)


def test_an_unknown_metric_is_refused_with_the_list():
    with pytest.raises(ValueError, match="rmse"):
        scoring.metric_best("nope")


# v2: metric_table.{TRIAL,RUN,SERIES,NETWORK,CONSECUTIVE}_METRIC_NAMES
@pytest.mark.parametrize(
    ("subset", "expected"),
    [
        (
            "trial",
            (
                "rmse",
                "nse",
                "kge",
                "mae",
                "nse_log",
                "nse_delta",
                "nse_seasonal",
                "reservoir",
                "distance_gap",
                "distance_mean",
                "bfi_error",
            ),
        ),
        (
            "run",
            (
                "nse",
                "kge",
                "rmse",
                "nse_log",
                "mae",
                "bias",
                "pbias",
                "correlation",
                "kge_r",
                "kge_alpha",
                "kge_beta",
                "bfi_gap",
            ),
        ),
        (
            "series",
            (
                "rmse",
                "nse",
                "kge",
                "mae",
                "nse_log",
                "nse_delta",
                "nse_seasonal",
                "reservoir",
                "bias",
                "pbias",
                "correlation",
                "kge_r",
                "kge_alpha",
                "kge_beta",
                "bfi_error",
                "bfi_gap",
            ),
        ),
        ("network", ("distance_gap", "distance_mean")),
        ("consecutive", ("bfi_error", "bfi_gap")),
    ],
)
def test_the_subsets_read_off_the_table_equal_the_v2_sets(subset, expected):
    assert scoring.metric_names(subset) == expected


def test_the_table_has_the_eighteen_metrics_of_the_v2():
    assert len(scoring.METRICS) == 18
    assert (len(scoring.metric_names("trial")), len(scoring.metric_names("run"))) == (11, 12)
    both = set(scoring.metric_names("trial")) & set(scoring.metric_names("run"))
    assert both == {"rmse", "nse", "kge", "mae", "nse_log"}


# v2: metric_table.METRIC_SENSE
SENSES = {
    "rmse": "min",
    "nse": "max",
    "kge": "max",
    "mae": "min",
    "nse_log": "max",
    "nse_delta": "max",
    "nse_seasonal": "max",
    "reservoir": "max",
    "distance_gap": "min",
    "distance_mean": "min",
    "bias": "zero",
    "pbias": "zero",
    "correlation": "max",
    "kge_r": "max",
    "kge_alpha": "one",
    "kge_beta": "one",
    "bfi_error": "min",
    "bfi_gap": "zero",
}
# v2: metric_table.METRIC_SPECS: (clips_negatives, dimensionless, network, consecutive)
FLAGS = {
    "rmse": (False, False, False, False),
    "nse": (False, True, False, False),
    "kge": (False, True, False, False),
    "mae": (False, False, False, False),
    "nse_log": (True, True, False, False),
    "nse_delta": (False, True, False, False),
    "nse_seasonal": (False, True, False, False),
    "reservoir": (False, True, False, False),
    "distance_gap": (False, False, True, False),
    "distance_mean": (False, False, True, False),
    "bias": (False, False, False, False),
    "pbias": (False, False, False, False),
    "correlation": (False, False, False, False),
    "kge_r": (False, False, False, False),
    "kge_alpha": (False, False, False, False),
    "kge_beta": (False, False, False, False),
    "bfi_error": (False, True, False, True),
    "bfi_gap": (False, False, False, True),
}


@pytest.mark.parametrize("name", list(SENSES))
def test_a_row_carries_the_direction_and_flags_of_the_v2_spec(name):
    row = scoring.METRICS[name]
    assert row.best == SENSES[name]
    assert (row.clips_negatives, row.dimensionless, row.network, row.consecutive) == FLAGS[name]
    assert row.doc and callable(row.fn)
    assert scoring.metric_best(name) == SENSES[name]


def test_a_metric_declares_the_series_it_reads():
    assert scoring.METRICS["bfi_error"].series == ("discharge",)
    assert scoring.METRICS["bfi_gap"].series == ("discharge",)
    assert scoring.METRICS["distance_gap"].series == ("network",)
    assert {"discharge", "head"} <= set(scoring.METRICS["nse"].series)


def test_the_rule_version_is_the_one_the_v2_writes():
    assert scoring.METRIC_RULE_VERSION == "2"
