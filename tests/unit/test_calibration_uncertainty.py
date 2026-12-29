"""The linearised widths: the laws of the steps, and the cases known by hand.

The hand cases are one parameter and one or two observations, where the covariance
A^-1 J' W S W J A^-1 is a division: with the accuracy known, sigma is accuracy / |ds/dtheta|
exactly, and the AR(1) of two residuals [1, 1] is 1/2, so its S is a 2 x 2 matrix written out
in the test. The rows hold the refusals (wrong shapes, a zero step, no degree of freedom) and
the statements (a parameter on its bound, a direction the data do not see, two parameters the
data do not separate, a distance_mean, the caveat sentence and the words never used).
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from hydromodpy.calibration.parameters import Parameter, Space
from hydromodpy.calibration.uncertainty import (
    Misfit,
    Signed,
    Width,
    _cost_of_metric,
    linearised,
    steps,
    tolerance,
)
from hydromodpy.runs.score import Pairs, score_pairs
from hydromodpy.scoring import cost_of, log_floor

FORBIDDEN = ("posterior", "FOSM", "sandwich", "Jacobian")


def _space(*parameters: Parameter) -> Space:
    return Space({f"p{j}": p for j, p in enumerate(parameters)})


def _misfit(
    simulated,
    observed,
    moved,
    metric="rmse",
    weight=1.0,
    accuracy=0.1,
    fixed=None,
    station=None,
    signed=None,
):
    simulated = np.asarray(simulated, dtype=float)
    observed = np.asarray(observed, dtype=float)
    n = simulated.size
    return Misfit(
        "t",
        metric,
        weight,
        simulated,
        observed,
        np.zeros(n, dtype=int) if station is None else np.asarray(station, dtype=int),
        np.asarray(moved, dtype=float),
        np.zeros((0, 2, n)) if fixed is None else np.asarray(fixed, dtype=float),
        accuracy,
        signed,
    )


def test_steps_move_one_percent_of_the_bounds_for_series():
    space = _space(Parameter(0.0, 10.0), Parameter(1e-6, 1e-2, scale="log"))
    point = np.array([5.0, -4.0])
    step = steps(space, point)
    assert step[0] == pytest.approx(0.01 * 10.0)
    assert step[1] == pytest.approx(0.01 * 4.0)  # four decades, 1 % of them


def test_steps_move_a_tenth_of_a_decade_once_a_network_is_scored():
    space = _space(Parameter(0.0, 10.0), Parameter(1e-6, 1e-2, scale="log"))
    point = np.array([5.0, -4.0])
    step = steps(space, point, network=True)
    assert step[0] == pytest.approx(0.05 * 10.0)
    assert step[1] == pytest.approx(0.1)


def test_steps_go_backward_when_the_step_would_cross_a_bound():
    space = _space(Parameter(0.0, 10.0))
    step = steps(space, np.array([9.995]))
    assert step[0] == pytest.approx(-0.1)
    step = steps(space, np.array([0.0]))
    assert step[0] == pytest.approx(0.1)


def test_one_parameter_one_observation_with_a_known_accuracy():
    # s = 20 * theta, one observation, accuracy 0.1: sigma is accuracy / |ds/dtheta| exactly.
    space = _space(Parameter(0.0, 10.0))
    point = np.array([1.5])
    step = steps(space, point)
    misfit = _misfit([3.0], [3.0], [[5.0]], accuracy=0.1)
    out = linearised(space, point, step, [misfit])
    width = out.widths["p0"]
    assert width.sigma == pytest.approx(0.1 / 20.0)
    assert width.low == pytest.approx(1.5 - 1.96 * 0.005)
    assert width.high == pytest.approx(1.5 + 1.96 * 0.005)
    assert width.kind == "interval"
    assert out.covariance[0, 0] == pytest.approx(0.005**2)


def test_one_log_parameter_turns_the_interval_back_to_si():
    space = _space(Parameter(1e-6, 1e-2, scale="log"))
    point = np.array([-4.0])  # 1e-4
    step = steps(space, point)
    misfit = _misfit([3.0], [3.0], [[5.0]], accuracy=0.1)
    out = linearised(space, point, step, [misfit])
    width = out.widths["p0"]
    sigma = 0.1 / (2.0 / step[0])  # accuracy over |ds/dtheta|, the step being 1 % of the decades
    assert width.sigma == pytest.approx(sigma)
    assert width.low == pytest.approx(10.0 ** (-4.0 - 1.96 * sigma))
    assert width.high == pytest.approx(10.0 ** (-4.0 + 1.96 * sigma))


def test_two_residuals_of_one_station_give_the_explicit_ar1_matrix():
    # residuals [1, 1]: r1 = 1/2 by hand, s^2 = 2 / (2 - 1) = 2, S = 2 * [[1, 1/2], [1/2, 1]].
    space = _space(Parameter(0.0, 10.0))
    point = np.array([1.0])
    misfit = _misfit([0.0, 0.0], [1.0, 1.0], [[2.0, 2.0]], metric="nse", accuracy=None)
    out = linearised(space, point, np.array([1.0]), [misfit])
    s_matrix = 2.0 * np.array([[1.0, 0.5], [0.5, 1.0]])
    sensitivity = np.array([[2.0], [2.0]])
    weights = np.ones(2)  # the observations are constant, the cost weight falls back to w
    normal = sensitivity.T @ np.diag(weights) @ sensitivity
    middle = sensitivity.T @ np.diag(weights) @ s_matrix @ np.diag(weights) @ sensitivity
    expected = np.linalg.inv(normal) @ middle @ np.linalg.inv(normal)
    assert out.covariance == pytest.approx(expected)
    assert out.covariance[0, 0] == pytest.approx(0.375)


def test_a_network_gap_gives_the_tolerance_where_the_gap_leaves_it():
    # gap 2 m at the answer, tolerance 5 m, slope 10 m per unit: positions 1 + (-5 - 2)/10 and 1 + (5 - 2)/10.
    space = _space(Parameter(0.0, 10.0))
    point = np.array([1.0])
    step = steps(space, point)
    signed = Signed(gap=2.0, moved=np.array([3.0]), fixed=np.zeros((0, 2)))
    misfit = _misfit([0.0], [0.0], [[0.0]], metric="distance_gap", accuracy=5.0, signed=signed)
    out = linearised(space, point, step, [misfit])
    width = out.widths["p0"]
    assert width.kind == "tolerance"
    assert width.low == pytest.approx(0.3)
    assert width.high == pytest.approx(1.3)
    assert width.sigma == pytest.approx(0.5)


def test_the_shift_of_a_fixed_parameter_is_minus_ds_over_the_slope():
    # J = 20, ds = +1 at the low end: d = -1/20; ds = +3 at the high end: d = -3/20.
    space = _space(Parameter(0.0, 10.0))
    point = np.array([1.5])
    step = steps(space, point)
    misfit = _misfit([3.0], [3.0], [[5.0]], fixed=[[[4.0], [6.0]]], accuracy=0.1)
    out = linearised(space, point, step, [misfit], fixed={"f": (4.0, 6.0)})
    low, high = out.shifts
    assert (low.parameter, low.end, low.value) == ("f", "low", 4.0)
    assert low.change["p0"] == pytest.approx(-0.05)
    assert high.change["p0"] == pytest.approx(-0.15)
    assert any("f at its low end" in s for s in out.sentences)


def test_a_parameter_on_its_bound_gets_no_width_and_a_sentence():
    space = _space(Parameter(0.0, 10.0))
    point = np.array([10.0])
    step = steps(space, point)
    misfit = _misfit([3.0], [3.0], [[5.0]], accuracy=0.1)
    out = linearised(space, point, step, [misfit])
    width = out.widths["p0"]
    assert width.on_bound
    assert width.kind == "none"
    assert any("p0 sits on its bound" in s for s in out.sentences)


def test_a_direction_the_data_do_not_see_gives_no_width_and_names_the_parameters():
    # both moved solves are the same: the two columns of J are equal, A is singular.
    space = _space(Parameter(0.0, 10.0), Parameter(0.0, 10.0))
    point = np.array([1.0, 2.0])
    step = steps(space, point)
    misfit = _misfit([0.0, 0.0], [1.0, 1.0], [[1.0, 1.0], [1.0, 1.0]], metric="nse", accuracy=0.1)
    out = linearised(space, point, step, [misfit])
    assert out.widths["p0"].kind == "none"
    assert out.widths["p1"].kind == "none"
    # a move of one is undone by the same move of the other, 0.1 out of 2
    assert out.together == [("p0", "p1", -1.0)]
    assert any("p0 up 10 % is undone by p1 down 5 %" in s for s in out.sentences)


def test_two_parameters_the_data_do_not_separate_are_said_together():
    # almost the same moved solves: the correlation of the covariance is near -1.
    space = _space(Parameter(0.0, 10.0), Parameter(0.0, 10.0))
    point = np.array([1.0, 2.0])
    step = steps(space, point)
    moved = [[1.0, 1.0], [1.0, 0.99]]
    misfit = _misfit([0.0, 0.0], [1.0, 1.0], moved, metric="nse", accuracy=0.1)
    out = linearised(space, point, step, [misfit])
    assert len(out.together) == 1
    first, second, correlation = out.together[0]
    assert {first, second} == {"p0", "p1"}
    assert abs(correlation) >= 0.8
    sentence = next(s for s in out.sentences if "do not separate" in s)
    assert "p0" in sentence and "p1" in sentence and "up 10 %" in sentence


def test_a_distance_mean_gives_no_width_but_a_sentence():
    space = _space(Parameter(0.0, 10.0))
    point = np.array([1.0])
    step = steps(space, point)
    series = _misfit([3.0], [3.0], [[5.0]], accuracy=0.1)
    mean = _misfit([0.0], [0.0], [[0.0]], metric="distance_mean", accuracy=None)
    out = linearised(space, point, step, [series, mean])
    assert out.widths["p0"].kind == "interval"  # the series target still gives the width
    assert any("distance_mean" in s and "no width" in s for s in out.sentences)


def test_nse_log_reads_the_residuals_on_the_log_scale():
    # the residuals change sign, so the errors are independent and S is diagonal.
    space = _space(Parameter(0.0, 10.0))
    point = np.array([1.0])
    step = np.array([0.1])
    simulated = np.array([2.0, 6.0])
    observed = np.array([3.0, 5.0])
    moved = np.array([[2.2, 6.6]])
    misfit = _misfit(simulated, observed, moved, metric="nse_log", accuracy=0.2)
    out = linearised(space, point, step, [misfit])
    eps = log_floor(observed)
    s_log, o_log, m_log = np.log(simulated + eps), np.log(observed + eps), np.log(moved + eps)
    sensitivity = ((m_log - s_log) / step[:, None]).T
    weights = 1.0 / np.sum((o_log - o_log.mean()) ** 2) * np.ones(2)
    error = 0.2 / (observed + eps)
    normal = sensitivity.T @ np.diag(weights) @ sensitivity
    middle = sensitivity.T @ np.diag(weights * error) ** 2 @ sensitivity
    expected = np.linalg.inv(normal) @ middle @ np.linalg.inv(normal)
    assert out.covariance == pytest.approx(expected)


def test_the_resampling_route_is_seeded_and_gives_an_interval():
    space = _space(Parameter(0.0, 10.0))
    point = np.array([2.0])
    step = steps(space, point)
    rng = np.random.default_rng(3)
    simulated = 2.0 + 0.3 * np.sin(np.arange(30) / 3.0)
    observed = simulated + rng.normal(0.0, 0.05, 30)
    moved = simulated + step[0] * np.cos(np.arange(30) / 3.0)
    misfit = _misfit(simulated, observed, [moved], metric="kge", accuracy=None)
    first = linearised(space, point, step, [misfit], seed=11)
    second = linearised(space, point, step, [misfit], seed=11)
    assert first.widths["p0"].kind == "interval"
    assert first.widths == second.widths
    assert first.widths["p0"].low < point[0] < first.widths["p0"].high


def test_the_sentences_carry_the_caveat_and_never_the_math_words():
    space = _space(Parameter(0.0, 10.0), Parameter(1e-6, 1e-2, scale="log"))
    point = np.array([1.0, -4.0])
    step = steps(space, point, network=True)
    series = _misfit(
        [3.0, 3.5],
        [3.0, 3.2],
        [[5.0, 5.5], [5.0, 5.5]],
        metric="nse",
        accuracy=0.1,
        fixed=[[[4.0, 4.2], [4.4, 4.6]]],
        station=[0, 0],
    )
    signed = Signed(gap=1.0, moved=np.array([1.5, 1.4]), fixed=np.array([[2.0, 3.0]]))
    net = _misfit(
        [0.0],
        [0.0],
        [[0.0, 0.0]],
        metric="distance_gap",
        accuracy=2.0,
        signed=signed,
        fixed=np.zeros((1, 2, 1)),
    )
    out = linearised(space, point, step, [series, net], fixed={"f": (4.0, 4.4)}, seed=5)
    assert out.sentences[0].startswith("This width treats the whole misfit")
    for sentence in out.sentences:
        for word in FORBIDDEN:
            assert word.lower() not in sentence.lower()
    assert isinstance(out.widths["p0"], Width)


def test_the_refusals():
    space = _space(Parameter(0.0, 10.0))
    point = np.array([1.0])
    step = steps(space, point)
    misfit = _misfit([3.0], [3.0], [[5.0]], accuracy=0.1)
    with pytest.raises(ValueError, match="moved must be"):
        linearised(space, point, step, [_misfit([3.0], [3.0], [[5.0, 6.0]])])
    with pytest.raises(ValueError, match="fixed must"):
        linearised(space, point, step, [_misfit([3.0], [3.0], [[5.0]], fixed=[[[1.0]]])])
    with pytest.raises(ValueError, match="nonzero step"):
        linearised(space, point, np.array([0.0]), [misfit])
    with pytest.raises(ValueError, match="degree of freedom"):
        # one value, one parameter, no accuracy: no residual variance to read
        linearised(space, point, step, [_misfit([3.0], [3.0], [[5.0]], accuracy=None)])
    with pytest.raises(ValueError, match="tolerance of the map"):
        signed = Signed(gap=1.0, moved=np.array([2.0]), fixed=np.zeros((0, 2)))
        net = _misfit([0.0], [0.0], [[0.0]], metric="distance_gap", accuracy=None, signed=signed)
        linearised(space, point, step, [net])
    with pytest.raises(ValueError, match="not in METRICS"):
        linearised(
            space, point, step, [_misfit([3.0], [3.0], [[5.0]], metric="mine", accuracy=0.1)]
        )


def _weakly_seen(metric: str, slope: float, start: float = -5.0):
    """A series that misses its record by far and hardly moves with K: a search cut too early."""
    t = np.arange(40.0)
    space = Space({"K": Parameter(1e-6, 1e-2, scale="log", unit="m/s")})
    point = np.array([start])
    step = steps(space, point)
    simulated = 2.0 + 0.1 * np.sin(t / 5.0)
    observed = 5.0 + 2.0 * np.sin(t / 6.0)
    moved = [simulated + step[0] * slope * np.cos(t / 5.0)]
    fixed = [[0.9 * simulated, 1.1 * simulated]]
    misfit = _misfit(simulated, observed, moved, metric=metric, accuracy=None, fixed=fixed)
    return linearised(space, point, step, [misfit], fixed={"Sy": (0.01, 0.1)})


@pytest.mark.filterwarnings("error")
@pytest.mark.parametrize("metric", ["nse", "rmse", "kge", "mae"])
@pytest.mark.parametrize("slope", [20.0, 1.0, 0.1, 1e-2, 1e-4, 1e-6])
def test_no_end_of_a_width_and_no_shift_leaves_the_bounds(metric, slope):
    out = _weakly_seen(metric, slope)
    width = out.widths["K"]
    assert 1e-6 <= width.low <= 1e-5 * 1.0001  # a refit of `mae` ends on the answer, to its simplex
    assert 1e-5 <= width.high <= 1e-2
    for shift in out.shifts:
        assert 1e-6 * 0.999 <= 1e-5 * shift.change["K"] <= 1e-2 * 1.001
    assert not any("inf" in s or "nan" in s or "e+" in s for s in out.sentences)


def test_a_width_past_both_bounds_is_no_width():
    """The slope alone gives K from 5e-233 to 2e+222 m/s."""
    out = _weakly_seen("nse", 1e-2)
    assert out.widths["K"].kind == "none"
    assert any("the data do not place it between its bounds, 1e-06 and 0.01 m/s" in s for s in out.sentences)  # fmt: skip
    assert any("K past its high bound" in s for s in out.sentences)


def test_a_width_past_one_bound_stops_there_and_says_it():
    out = _weakly_seen("nse", 1.0)
    width = out.widths["K"]
    assert width.kind == "interval"
    assert width.low == pytest.approx(1e-6) and width.high == pytest.approx(1.87e-3, rel=0.01)
    assert "Nothing limits it below the answer" in width.says


@pytest.mark.parametrize(
    ("gap", "slope", "kind"),
    [(0.0, 1e-3, "none"), (2.0, 30.0, "tolerance"), (9.0, 1e-3, "none"), (9.0, 30.0, "none")],
)
def test_the_tolerance_of_a_gap_holds_the_answer_or_is_no_width(gap, slope, kind):
    """The last two gaps are beyond the 5 m of the map, so the answer is not in its tolerance."""
    space = Space({"K": Parameter(1e-6, 1e-2, scale="log")})
    signed = Signed(gap, np.array([gap + 0.1 * slope]), np.empty((0, 2)))
    misfit = _misfit([0.0], [0.0], [[0.0]], metric="distance_gap", accuracy=5.0, signed=signed)
    width = linearised(space, np.array([-5.0]), np.array([0.1]), [misfit]).widths["K"]
    assert width.kind == kind
    assert 1e-6 <= width.low <= 1e-5 <= width.high <= 1e-2


def test_a_map_that_limits_neither_side_gives_no_width():
    space = Space({"K": Parameter(1e-6, 1e-2, scale="log")})
    width = tolerance(space, -4.0, [(-6.0, 8.0), (-4.0, 0.0), (-2.0, -9.0)], 10.0)
    assert width.kind == "none" and "between its bounds" in width.says


def test_the_step_of_a_network_stays_inside_very_narrow_bounds():
    space = _space(Parameter(1.0, 1.05, scale="log"))
    point = np.array([math.log10(1.02)])
    step = steps(space, point, network=True)
    # 0.1 decade does not fit in these bounds: the step goes to the farther one
    assert step[0] == pytest.approx(space.high[0] - point[0])


def test_the_tolerance_of_a_network_is_read_between_the_trials():
    """The gap leaves +- 10 m half way between two trials on each side, whatever the slope there."""
    space = Space({"K": Parameter(1e-6, 1e-2, scale="log")})
    played = [(-6.0, 30.0), (-5.0, 15.0), (-4.5, 5.0), (-4.0, 0.0), (-3.0, -20.0), (-2.0, -900.0)]
    gap = Signed(0.0, np.array([-0.5]), np.empty((0, 2)))
    empty = np.empty(0)
    misfit = Misfit(
        "streams", "distance_gap", 1.0, empty, empty, empty, np.empty((1, 0)),
        np.empty((0, 2, 0)), 10.0, gap,
    )  # fmt: skip
    out = linearised(space, np.array([-4.0]), np.array([0.1]), [misfit], played=played)
    width = out.widths["K"]
    assert (width.low, width.high) == pytest.approx((10**-4.75, 10**-3.5))
    assert width.kind == "tolerance" and "accuracy of the map" in width.says


def test_a_side_the_map_does_not_limit_is_said():
    space = Space({"K": Parameter(1e-6, 1e-2, scale="log")})
    width = tolerance(space, -4.0, [(-6.0, 8.0), (-4.0, 0.0), (-3.0, -20.0)], 10.0)
    assert width.low == pytest.approx(1e-6)
    assert "below" in width.says and "above" not in width.says


def test_a_trade_off_is_told_in_the_right_direction():
    """s = a + b x with x near 1: only a + b is seen, so a up is undone by b down."""
    x = 1.0 + 0.05 * np.sin(np.arange(40.0))
    space = Space({"a": Parameter(1.0, 20.0), "b": Parameter(1.0, 20.0)})
    point = np.array([5.0, 5.0])
    step = steps(space, point)
    simulated = 5.0 + 5.0 * x
    observed = simulated + 0.1 * np.cos(3.0 * np.arange(40.0))
    moved = [simulated + step[0], simulated + step[1] * x]
    out = linearised(space, point, step, [_misfit(simulated, observed, moved, accuracy=None)])
    assert out.together[0][2] < -0.9
    assert any("a up 10 % is undone by b down 10 %" in s for s in out.sentences)


def test_one_number_does_not_place_two_parameters():
    """One mean discharge, or one gap of a map, sees one combination of K and the recharge."""
    space = _space(Parameter(0.0, 10.0), Parameter(0.0, 10.0))
    point, step = np.array([5.0, 5.0]), np.array([0.1, 0.1])
    number = _misfit([20.0], [20.0], [[20.1], [20.3]], accuracy=0.1)
    empty = np.empty(0)
    gap = Misfit(
        "streams", "distance_gap", 1.0, empty, empty, empty, np.empty((2, 0)),
        np.empty((0, 2, 0)), 10.0, Signed(0.0, np.array([0.1, 0.3]), np.empty((0, 2))),
    )  # fmt: skip
    for misfit in (number, gap):
        out = linearised(space, point, step, [misfit])
        assert {width.kind for width in out.widths.values()} == {"none"}
        assert any("p0 up 10 % is undone by p1 down 3 %" in s for s in out.sentences)


def test_what_is_seen_does_not_depend_on_the_units():
    """A storage of 1e-6 1/m and a K in decades, each with an effect of its own."""
    space = Space({"K": Parameter(1e-7, 1e-3, scale="log"), "Ss": Parameter(1e-7, 2e-6)})
    point = np.array([-5.0, 1e-6])
    step = steps(space, point)
    t = np.arange(20.0)
    simulated = np.sin(t)
    slopes = np.stack([np.cos(t), np.cos(2.0 * t)]) / space.width[:, None]
    misfit = _misfit(simulated, simulated, simulated + step[:, None] * slopes, accuracy=0.1)
    widths = linearised(space, point, step, [misfit]).widths
    assert {width.kind for width in widths.values()} == {"interval"}


def test_the_length_unit_of_a_gap_changes_no_width():
    """A gap in metres or in kilometres beside a series."""
    space = _space(Parameter(0.0, 10.0), Parameter(0.0, 10.0))
    point, step = np.array([5.0, 5.0]), np.array([0.1, 0.1])
    t = np.arange(20.0)
    simulated = np.sin(t)
    moved = simulated + 0.1 * np.stack([np.cos(t), np.cos(2.0 * t)])
    series = _misfit(simulated, simulated, moved, accuracy=0.1)
    found = []
    for unit in (1.0, 1e-3):
        signed = Signed(0.0, unit * np.array([1.0, 2.0]), np.empty((0, 2)))
        gap = _misfit(
            [0.0], [0.0], [[0.0], [0.0]], metric="distance_gap", weight=1.0 / (5.0 * unit),
            accuracy=5.0 * unit, signed=signed,
        )  # fmt: skip
        found.append(linearised(space, point, step, [series, gap]).covariance)
    assert found[0] == pytest.approx(found[1])


def test_each_gauge_of_an_efficiency_has_its_own_error():
    """Two gauges of one parameter, the second a hundred times noisier: read against 1 500 draws."""
    rng = np.random.default_rng(1)
    n = 60
    sensitivity = np.concatenate([np.cos(np.arange(n) / 3.0), np.cos(np.arange(n) / 5.0)])
    station = np.repeat([0, 1], n)
    noise = np.where(station == 0, 0.05, 5.0)
    space = _space(Parameter(0.0, 10.0))
    fits, sigmas = [], []
    for _ in range(1500):
        observed = 5.0 * sensitivity + noise * rng.standard_normal(2 * n)
        share = np.empty(2 * n)
        for key in (0, 1):
            one = observed[station == key]
            share[station == key] = 1.0 / np.sum((one - one.mean()) ** 2)
        fit = np.sum(share * sensitivity * observed) / np.sum(share * sensitivity**2)
        fits.append(fit)
        if len(sigmas) < 100:
            simulated, step = fit * sensitivity, np.array([0.1])
            misfit = _misfit(
                simulated, observed, [simulated + 0.1 * sensitivity], metric="nse",
                accuracy=None, station=station,
            )  # fmt: skip
            sigmas.append(
                math.sqrt(linearised(space, np.array([fit]), step, [misfit]).covariance[0, 0])
            )
    assert np.mean(sigmas) == pytest.approx(np.std(fits), rel=0.15)


def test_an_rmse_beside_an_efficiency_weighs_what_its_slope_says():
    """The weight of a square root is half the one of its square: the refit of both agrees."""
    from scipy.optimize import minimize_scalar

    from hydromodpy.scoring import compute

    rng = np.random.default_rng(2)
    t = np.arange(200.0)
    slopes = [np.cos(t / 3.0), 0.3 + np.cos(t / 7.0)]
    observed = [
        2.0 * j + s * rng.standard_normal(t.size) for j, s in zip(slopes, (0.3, 0.5), strict=True)
    ]

    def cost(x: float, shift: float) -> float:
        first = compute("rmse", x * slopes[0], observed[0] + shift * slopes[0])
        return first + 1.0 - compute("nse", x * slopes[1], observed[1])

    def fitted(shift: float) -> float:
        return minimize_scalar(cost, bracket=(1.9, 2.1), args=(shift,), tol=1e-12).x

    answer, shift = fitted(0.0), 1e-3
    simulated = [answer * j for j in slopes]
    space, step = _space(Parameter(0.0, 10.0)), np.array([0.1])
    fixed = [[[s - shift * j, s - shift * j]] for s, j in zip(simulated, slopes, strict=True)]
    fixed[1] = [[simulated[1], simulated[1]]]
    misfits = [
        _misfit(s, o, [s + 0.1 * j], metric=m, accuracy=0.1, fixed=f)
        for s, o, j, m, f in zip(simulated, observed, slopes, ("rmse", "nse"), fixed, strict=True)
    ]
    out = linearised(space, np.array([answer]), step, misfits, fixed={"f": (0.0, 1.0)})
    assert out.shifts[0].change["p0"] == pytest.approx(fitted(shift) - answer, rel=0.02)


def test_a_fixed_parameter_that_changes_nothing_moves_nothing():
    """A search that stopped short of the best point: the refit must not count what is left to go."""
    space = _space(Parameter(0.0, 10.0))
    point, step = np.array([5.0]), np.array([0.1])
    t = np.arange(40.0)
    shape = 2.0 + np.sin(t / 4.0)
    simulated, observed = 5.0 * shape, 5.4 * shape + 0.05 * np.cos(5.0 * t)
    misfit = _misfit(
        simulated, observed, [simulated + 0.1 * shape], metric="kge", accuracy=None,
        fixed=[[simulated, simulated]],
    )  # fmt: skip
    out = linearised(space, point, step, [misfit], fixed={"f": (0.0, 1.0)})
    assert [shift.change["p0"] for shift in out.shifts] == pytest.approx([0.0, 0.0], abs=1e-6)
    assert out.widths["p0"].low < 5.0 < out.widths["p0"].high


def test_an_answer_farther_than_the_accuracy_has_no_tolerance():
    space = Space({"K": Parameter(1e-9, 1e-2, scale="log")})
    plateau = [(-6.0, 400.0), (-5.0, 300.0), (-4.0, 300.0), (-3.0, 100.0)]
    width = tolerance(space, -5.0, plateau, 50.0)
    assert width.kind == "none" and "the answer itself is not among" in width.says


def test_a_balance_does_not_speak_of_streams():
    space = _space(Parameter(0.0, 1.0))
    played = [(0.0, -1.0), (0.5, 0.0), (1.0, 1.0)]
    gap = Signed(0.0, np.array([0.02]), np.empty((0, 2)))
    misfit = _misfit([1.0], [1.0], [[1.02]], metric="mean_gap", accuracy=0.02, signed=gap)
    out = linearised(space, np.array([0.5]), np.array([0.01]), [misfit], played=played)
    assert out.widths["p0"].kind == "tolerance"
    assert (out.widths["p0"].low, out.widths["p0"].high) == pytest.approx((0.49, 0.51))
    assert not any("stream" in s or "map" in s for s in out.sentences)


def test_a_negative_discharge_does_not_break_the_logarithms():
    space = _space(Parameter(0.0, 10.0))
    observed = np.array([-0.5, 1.0, 2.0, 3.0])
    simulated = np.array([0.1, 1.1, 1.9, 3.2])
    misfit = _misfit(simulated, observed, [simulated * 1.02], metric="nse_log", accuracy=None)
    out = linearised(space, np.array([5.0]), np.array([0.1]), [misfit])
    assert math.isfinite(out.covariance[0, 0]) and out.covariance[0, 0] > 0.0


@pytest.mark.parametrize("metric", ["nse_seasonal", "reservoir", "bfi_error"])
def test_the_width_computes_the_cost_of_the_search_on_dated_values(metric):
    days = pd.date_range("2001-01-31", periods=72, freq="ME")
    times = (days - days[0]).days.to_numpy(dtype=float)
    rng = np.random.default_rng(0)
    observed = 2.0 + np.sin(2 * np.pi * times / 365.25) + 0.2 * rng.random(72)
    simulated = observed + 0.3 * rng.random(72)
    misfit = Misfit(
        "t", metric, 1.0, simulated, observed, np.zeros(72, dtype=int), np.empty((1, 72)),
        np.empty((0, 2, 72)), days=times, step_days=30.4,
    )  # fmt: skip
    searched = cost_of(metric, score_pairs(metric, Pairs(simulated, observed, times, 30.4)))
    found = _cost_of_metric(misfit, simulated, observed)
    assert found == pytest.approx(searched, nan_ok=True)
