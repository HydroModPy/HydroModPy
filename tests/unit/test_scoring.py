"""Scoring kernels: the laws of the scores, the special cases in rows.

The property tests draw random series of five samples and check the laws: a series scores
1 against itself, NSE ignores a constant added to both series, NSE drops when noise is
added to a perfect simulation, KGE never exceeds 1, the baseflow filter never exceeds the
discharge, and the distance gap is the sum of the pair gaps. The rows hold the special
cases (empty series, one sample, NaN pairs, constant observations) with the reason in the
row name.
"""

from __future__ import annotations

import math
import warnings

import numpy as np
import pytest
from hypothesis import assume, given
from hypothesis import strategies as st

from hydromodpy import scoring

nan = float("nan")

NUM = st.floats(min_value=-1e3, max_value=1e3, allow_nan=False, allow_infinity=False)
POSITIVE = st.floats(min_value=0.1, max_value=100.0, allow_nan=False, allow_infinity=False)
SERIES = st.lists(POSITIVE, min_size=5, max_size=5)
# Noise of at least 0.1 in magnitude: a smaller one could round 1 - residual/denominator to 1.0.
NOISE = st.floats(min_value=-1e3, max_value=1e3, allow_nan=False).filter(lambda n: abs(n) >= 0.1)


def spread(values) -> float:
    """The range of a series, 0 when it is constant up to rounding: its score is NaN there."""
    out = np.asarray(values, dtype=float)
    width = float(out.max() - out.min())
    return width if width > 1e-9 * float(np.abs(out).max()) else 0.0


@pytest.mark.parametrize("metric", ["nse", "kge_score", "nse_log"])
@given(obs=SERIES)
def test_a_series_scores_one_against_itself(metric, obs):
    assume(spread(obs) > 0.0)
    assert getattr(scoring, metric)(obs, obs) == pytest.approx(1.0, abs=1e-12)


@given(sim=SERIES, obs=SERIES, shift=NUM)
def test_nse_ignores_a_constant_added_to_both_series(sim, obs, shift):
    assume(spread(obs) > 0.0)
    moved = np.asarray(sim) + shift, np.asarray(obs) + shift
    assert scoring.nse(*moved) == pytest.approx(scoring.nse(sim, obs), rel=1e-9, abs=1e-9)


@given(obs=SERIES, noise=st.lists(NOISE, min_size=5, max_size=5))
def test_nse_drops_when_noise_is_added_to_a_perfect_simulation(obs, noise):
    assume(spread(obs) > 0.0)
    assert scoring.nse(np.asarray(obs) + np.asarray(noise), obs) < scoring.nse(obs, obs)


@given(sim=SERIES, obs=SERIES)
def test_kge_never_exceeds_one(sim, obs):
    assume(spread(sim) > 0.0 and spread(obs) > 0.0)
    assert scoring.kge_score(sim, obs) <= 1.0


@given(q=st.lists(st.floats(0.0, 100.0, allow_nan=False), min_size=15, max_size=150))
def test_the_wallingford_baseflow_never_exceeds_the_discharge(q):
    discharge = np.asarray(q)
    base = scoring.wallingford(discharge)
    kept = np.isfinite(base)
    assert (base[kept] <= discharge[kept]).all()


@given(
    pairs=st.lists(
        st.tuples(st.floats(0.0, 1e3, allow_nan=False), st.floats(0.0, 1e3, allow_nan=False)),
        min_size=1,
        max_size=6,
    )
)
def test_the_distance_gap_is_the_sum_of_the_pair_gaps(pairs):
    # The network output holds (D_so, D_os) per bound; the gap sums |D_so - D_os| over them.
    flat = [distance for pair in pairs for distance in pair]
    assert scoring.distance_gap(flat) == pytest.approx(
        sum(abs(d_so - d_os) for d_so, d_os in pairs)
    )


# Special cases, the reason in the row name.
def test_an_empty_series_scores_nan():
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        assert math.isnan(scoring.kge_score([], []))
    assert math.isnan(scoring.nse([], []))
    assert math.isnan(scoring.rmse([], []))


def test_one_sample_scores_nan_where_a_spread_is_needed():
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        assert math.isnan(scoring.nse([1.0], [2.0]))
        assert math.isnan(scoring.kge_score([1.0], [2.0]))
    assert scoring.rmse([1.0], [2.0]) == pytest.approx(1.0)


def test_nan_pairs_are_dropped_on_both_sides():
    sim = [1.0, nan, 3.0, 4.0]
    obs = [1.1, 2.0, nan, 4.2]
    assert scoring.nse(sim, obs) == pytest.approx(scoring.nse([1.0, 4.0], [1.1, 4.2]))


def test_constant_observations_score_nan_in_nse():
    assert math.isnan(scoring.nse([1.0, 2.0, 3.0], [2.0, 2.0, 2.0]))


def test_the_kge_warns_and_scores_nan_when_a_division_is_undefined():
    with pytest.warns(UserWarning, match="constant"):
        assert math.isnan(scoring.kge([1, 2, 3], [2, 2, 2])["kge"])
    with pytest.warns(UserWarning, match="constant"):
        assert math.isnan(scoring.kge([0.1, 0.2, 0.3, 0.2, 0.1, 0.2, 0.3], [0.1] * 7)["kge"])
    with pytest.warns(UserWarning, match="constant"):
        assert math.isnan(scoring.kge([0.1] * 7, [0.1, 0.2, 0.3, 0.2, 0.1, 0.2, 0.3])["kge"])
    assert math.isnan(scoring.correlation([0.1, 0.2, 0.3, 0.2, 0.1, 0.2, 0.3], [0.1] * 7))
    assert math.isnan(scoring.correlation([0.1] * 7, [0.1, 0.2, 0.3, 0.2, 0.1, 0.2, 0.3]))


def test_a_shape_mismatch_is_refused():
    with pytest.raises(ValueError, match="shape mismatch"):
        scoring.align([1.0, 2.0], [1.0])


def test_pbias_keeps_the_sign_of_the_bias():
    sim = [-1.0, 0.5, 2.0, 4.0, 8.0]
    obs = [0.2, -0.3, 2.5, 3.5, 9.0]
    assert (scoring.bias(sim, obs) < 0) == (scoring.pbias(sim, obs) < 0)


# The log offset is one percent of the median positive observation, never below 1e-9.
@pytest.mark.parametrize(
    ("observed", "expected"),
    [
        ([1, 2, 3], 0.02),
        ([0.0, -1], 0.01),  # no positive observation: the median counts as 1
        ([1e-12, 2e-12], 1e-09),  # below the floor
    ],
)
def test_the_log_floor(observed, expected):
    assert scoring.log_floor(observed) == pytest.approx(expected, rel=1e-12)


def test_negatives_are_clipped_and_counted_and_nan_is_not():
    sim, obs, count = scoring.clip_negatives([-1, 2, nan, -3], [1, -2, 3, nan])
    assert sim[0] == 0.0 and sim[1] == 2.0 and math.isnan(sim[2]) and sim[3] == 0.0
    assert obs[0] == 1.0 and obs[1] == 0.0 and obs[2] == 3.0 and math.isnan(obs[3])
    assert count == 3


def test_the_distance_mean_is_nan_when_a_bound_has_no_network():
    assert math.isnan(scoring.distance_mean([-5.0, 40.0]))


@pytest.mark.parametrize("values", [[], [1.0], [1.0, 2.0, 3.0]])
def test_a_network_output_must_hold_pairs(values):
    with pytest.raises(ValueError, match="pairs"):
        scoring.distance_gap(values)


@pytest.mark.parametrize(
    ("metric", "score", "cost"),
    [
        ("nse", 0.7, 0.3),  # a max metric costs one minus the score
        ("kge", 0.7, 0.3),
        ("rmse", 0.7, 0.7),  # a min metric costs the score
        ("bfi_error", 0.7, 0.7),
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


@pytest.mark.parametrize(
    ("text", "kind", "value"),
    [
        ("5%", "relative", 0.05),
        ("75 m", "absolute", 75.0),
        ("0.5 km", "absolute", 500.0),
    ],
)
def test_a_cost_margin_is_a_share_or_a_length(text, kind, value):
    margin = scoring.parse_cost_margin(text)
    assert margin.kind == kind
    assert margin.value == pytest.approx(value, rel=1e-12)


@pytest.mark.parametrize(
    ("value", "words"),
    [
        ("5", "has no unit"),  # a bare number does not say which of the two it is
        (0.05, "has no unit"),
        ("0%", "strictly positive"),
        ("5 parsecs", "5 parsecs"),
    ],
)
def test_a_bad_cost_margin_is_refused(value, words):
    with pytest.raises(ValueError, match=words):
        scoring.parse_cost_margin(value)


def test_the_table_holds_the_metrics_with_their_direction_and_flags():
    assert len(scoring.METRICS) == 18
    for row in scoring.METRICS.values():
        assert row.best in ("max", "min", "zero", "one")
        assert callable(row.fn) and row.doc
    assert tuple(n for n, m in scoring.METRICS.items() if m.network) == (
        "distance_gap",
        "distance_mean",
    )
    assert sum(1 for m in scoring.METRICS.values() if m.trial) == 11
    assert sum(1 for m in scoring.METRICS.values() if m.run) == 12
    assert scoring.METRICS["bfi_error"].series == ("discharge",)
    assert scoring.metric_best("nse") == "max"
