"""How wide a fitted value is, from the solves played around the answer.

After a search, the session plays the answer once more with each fitted parameter moved by one
step, then with each fixed parameter of a plausible range at both ends of its range. This module
turns those simulated vectors into widths, shifts and sentences. It reads no model and no disk:
numpy arrays in, frozen dataclasses out, and the caller plays the solves.

Near the answer, the cost a search minimises is a weighted sum of squares of the residuals
r = o - s, each value with the weight of its own cost: w_t / (S SST_s) for `nse`, one per station
s of S because the cost is the mean of the stations, w_t / (2 n rmse_t) for `rmse`, the slope of a
square root, and the one of `nse` on log(q + eps) for `nse_log` with eps of `scoring.log_floor`. With
J = ds/dtheta and A = J' W J, the covariance of the fitted values is A^-1 J' W S W J A^-1, with S
the covariance of the errors; it equals A^-1 only when W = S^-1 (Hill and Tiedeman 2007, Effective
Groundwater Model Calibration, Wiley; Moore and Doherty 2005, WRR 41, W05401, doi
10.1029/2004WR003501; White 1980, Econometrica 48, 817-838). The errors of one station are
correlated in time as an AR(1) with r1 estimated on its residuals and clamped to
[0, `largest_correlation`]: S_ij = s_i s_j r1^|i-j|, the stations independent, s_i the accuracy or
the residual standard deviation with n - p degrees of freedom, of the station for a metric scored
station by station. J' W S W J with an AR(1) is computed by a recursion along each series, never as an n x n matrix; the factor (1 + r1)/(1 - r1) often used instead is
exact only for a constant sensitivity. When a fixed parameter takes the end of its range, the
fitted values move by -A^-1 J' W ds with ds = s(f_end) - s(f), the finite difference. A metric
that is no weighted least squares (kge, mae, nse_delta, nse_seasonal, reservoir, bfi_error, any
metric of METRICS that is not one of the three above) is refitted on block-resampled residuals
and read at `bootstrap_percentiles`, so a new metric touches nothing here. A combination of
parameters no observation sees leaves without a width every parameter it moves. A network gap
is one signed number whose accuracy is the tolerance of the map: what comes out is that
tolerance, the values where the gap leaves +- accuracy, never a confidence interval.

Everything is computed on the scale of the search (log10 for a log parameter) and turned back to
SI only in the widths. A slope is measured at the answer and no model ran outside the bounds, so an
end that passes a bound stops there and the report says that nothing limits that side. A width that
passes both bounds is no width: the data do not place the parameter between them.

The numbers of all this are [calibration.widths], see `WidthNumbers`.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from itertools import combinations, pairwise
from typing import Literal

import numpy as np
from pydantic import field_validator

from hydromodpy.options import Numbers, dev, expert
from hydromodpy.scoring import METRICS, MetricNumbers, compute, cost_of, log_floor, outside_metric

from .parameters import Space
from .targets import POOLED

# %% constants
WLS_METRICS = ("rmse", "nse", "nse_log")
"""The metrics whose cost is a weighted sum of squares of the residuals."""

BOUND_TOLERANCE = 1e-9
"""Share of the width of the bounds within which a point counts as on its bound."""


# %% options
class WidthNumbers(Numbers):
    """[calibration.widths] how the width of each fitted value is computed."""

    interval_deviations: float = expert(
        1.96,
        gt=0,
        unit="-",
        description="Half-width of an interval, in standard deviations of the fitted value. "
        "1.96 holds 95 % of a normal law.",
    )
    series_step: float = expert(
        0.01,
        gt=0,
        le=1,
        unit="-",
        description="How far one solve moves a parameter to get its slope, as a share of its "
        "bounds, when only series are compared.",
    )
    network_log_step: float = expert(
        0.1,
        gt=0,
        unit="-",
        description="The same in decades for a log parameter once a stream network is compared: "
        "a network moves cell by cell, so a small step moves nothing.",
    )
    network_linear_step: float = expert(
        0.05,
        gt=0,
        le=1,
        unit="-",
        description="The same as a share of the bounds for a linear parameter once a stream "
        "network is compared.",
    )
    largest_correlation: float = dev(
        0.99,
        ge=0,
        lt=1,
        unit="-",
        description="Largest lag-1 correlation of the errors of one station. A larger value "
        "widens the intervals of long series.",
    )
    bootstrap_draws: int = expert(
        200,
        ge=2,
        description="Refits of resampled residuals, for a metric that is no weighted least "
        "squares such as kge or mae. More draws give steadier percentiles.",
    )
    bootstrap_percentiles: tuple[float, float] = expert(
        (2.5, 97.5),
        unit="%",
        description="Percentiles of the refitted values that make the interval.",
        examples=[[5.0, 95.0]],
    )
    together_correlation: float = expert(
        0.8,
        ge=0,
        le=1,
        unit="-",
        description="Correlation from which the report says that the data do not separate two "
        "parameters.",
    )
    hidden_share: float = dev(
        0.01,
        gt=0,
        le=1,
        unit="-",
        description="Share of its bounds a parameter may drift along a combination the data do "
        "not see, while the others cross theirs, and still get a width.",
    )
    blind_slope: float = dev(
        1e-12,
        gt=0,
        lt=1,
        unit="-",
        description="Square of the slope, over the steepest one, under which the data see "
        "nothing of a combination of parameters.",
    )
    unseen_tolerance: float = dev(
        1e-6,
        ge=0,
        lt=1,
        unit="-",
        description="A parameter is one the data do not see at all when its share in the unseen "
        "combinations is within this of one.",
    )
    refit_step: float = dev(
        1e-6,
        gt=0,
        description="Size of the simplex at which a refit of the linear model stops, on the "
        "scale of the search. Percentiles need a few digits only.",
    )
    refit_cost: float = dev(
        1e-9, gt=0, description="Spread of the cost at which a refit of the linear model stops."
    )
    refit_iterations: int = dev(
        100,
        ge=1,
        description="Most iterations of a refit, for each fitted parameter and one more.",
    )

    @field_validator("bootstrap_percentiles")
    @classmethod
    def _percentiles_rise(cls, value: tuple[float, float]) -> tuple[float, float]:
        """The two percentiles go from low to high, between 0 and 100."""
        if not 0 <= value[0] < value[1] <= 100:
            raise ValueError(f"{value} is no [low, high] between 0 and 100")
        return value


# %% what the moved solves say
CAVEAT_SENTENCE = (
    "This width treats the whole misfit, model error included, as random noise around the right "
    "model. It says nothing of an error in the structure of the model or in the parameters that "
    "were not fitted."
)
"""The sentence every report carries, first."""

TOLERANCE_SENTENCE = (
    "This width says how far the value may move before the streams leave the map by more than its "
    "accuracy. It says nothing of an error in the structure of the model or in the parameters that "
    "were not fitted."
)
"""The same for a search on one stream network, where there is no noise to speak of."""

GAPS_SENTENCE = (
    "This width says how far the value may move before the targets are missed by more than their "
    "accuracy. It says nothing of an error in the structure of the model or in the parameters that "
    "were not fitted."
)
"""The same for a water balance, or for several signed gaps together."""


@dataclass(frozen=True)
class Signed:
    """The signed gap of a network target: one number at the answer, and the moved solves.

    Parameters
    ----------
    gap : float
        Signed gap at the answer, in m for a mapped network, in m3/s for a water balance.
    moved : np.ndarray
        Signed gap with parameter j moved to theta_j + h_j, shape (p,).
    fixed : np.ndarray
        Signed gap with fixed parameter k at the low and the high end of its range, shape (f, 2).
    """

    gap: float  # the signed gap at the answer, metres
    moved: np.ndarray  # (p,) signed gap with parameter j at theta_j + h_j
    fixed: np.ndarray  # (f, 2) signed gap with fixed parameter k at the low and the high end


@dataclass(frozen=True)
class Misfit:
    """One target at the answer, and what the moved solves gave at the same observations.

    Parameters
    ----------
    name : str
        Name of the target.
    metric : str
        A key of `METRICS`, or `module:function`.
    weight : float
        Share of the target in the cost.
    simulated : np.ndarray
        Simulated values at the answer, at the pairs, shape (n,).
    observed : np.ndarray
        Observed values, shape (n,).
    station : np.ndarray
        Integer code of the station (and site) of each value, shape (n,). Time order holds inside a
        station.
    moved : np.ndarray
        Simulated values with parameter j moved to theta_j + h_j, shape (p, n).
    fixed : np.ndarray
        Simulated values with fixed parameter k at the low and the high end of its range, shape (f,
        2, n).
    accuracy : float | None, optional
        Standard error of one observation, in SI, None when unknown.
    signed : Signed | None, optional
        Signed gap of a network target, None for the other targets. The series arrays are unused
        when it is set.
    days : np.ndarray | None, optional
        Time of the end of the step of each value, in days, shape (n,), None without dates.
    step_days : float | None, optional
        Usual length of a step, in days.
    numbers : MetricNumbers
        Numbers of the metric, from `[calibration.targets.<name>.scoring]`.
    """

    name: str
    metric: str  # a key of METRICS, or module:function
    weight: float  # its share in the cost
    simulated: np.ndarray  # (n,) at the answer, at the pairs
    observed: np.ndarray  # (n,)
    station: np.ndarray  # (n,) int, which station (and site) a value belongs to; time order inside
    moved: np.ndarray  # (p, n) simulated with parameter j at theta_j + h_j
    fixed: np.ndarray  # (f, 2, n) simulated with fixed parameter k at the low and the high end
    accuracy: float | None = None  # standard error of one observation, SI, None when unknown
    signed: Signed | None = None  # network targets only; the series arrays are then unused
    days: np.ndarray | None = None  # (n,) end of the step of each value, None without dates
    step_days: float | None = None  # usual length of a step
    numbers: MetricNumbers = MetricNumbers()  # [calibration.targets.<name>.scoring]


@dataclass(frozen=True)
class Width:
    """How far one fitted value can be trusted.

    Parameters
    ----------
    low : float
        Low end of the width, in SI, the low bound when nothing limits it above that.
    high : float
        High end of the width, in SI, the high bound when nothing limits it below that.
    sigma : float
        Standard deviation or half-width on the scale of the search, nan when there is no width.
    on_bound : bool
        True when the answer sits on a bound of the parameter.
    kind : Literal['interval', 'tolerance', 'none']
        "interval", "tolerance", or "none" when there is no width.
    says : str
        One sentence for the report.
    """

    low: float  # SI, never under the low bound
    high: float  # SI, never over the high bound
    sigma: float  # scale of the search, nan when there is no width
    on_bound: bool  # the answer sits on a bound of the parameter
    kind: Literal["interval", "tolerance", "none"]
    says: str  # one sentence for the report


@dataclass(frozen=True)
class Shift:
    """How the fitted values move when a fixed parameter takes one end of its range.

    Parameters
    ----------
    parameter : str
        Name of the fixed parameter.
    end : Literal['low', 'high']
        End of its range that it takes, "low" or "high".
    value : float
        Value of the fixed parameter at that end, in SI.
    change : dict[str, float]
        Move of each fitted parameter, a ratio for a log scale and a difference otherwise. A value
        that would pass a bound stops there.
    """

    parameter: str  # the fixed parameter
    end: Literal["low", "high"]
    value: float  # its SI value at that end
    change: dict[
        str, float
    ]  # per fitted parameter: a ratio for a log scale, a difference otherwise


@dataclass(frozen=True)
class Uncertainty:
    """What the moved solves say about the answer.

    Parameters
    ----------
    widths : dict[str, Width]
        Width of each fitted parameter, by name.
    together : list[tuple[str, str, float]]
        Pairs of parameters the data do not separate, with their correlation.
    shifts : list[Shift]
        Moves of the fitted values when a fixed parameter takes an end of its range.
    sentences : list[str]
        What a hydrologist reads in the report, one fact each.
    covariance : np.ndarray
        Covariance of the fitted values on the scale of the search, shape (p, p).
    """

    widths: dict[str, Width]
    together: list[tuple[str, str, float]]  # pairs the data do not separate, with their correlation
    shifts: list[Shift]
    sentences: list[str]  # what a hydrologist reads in the report, one fact each
    covariance: np.ndarray  # (p, p), scale of the search


@dataclass(frozen=True)
class _Target:
    """One series target, on the scale its metric reads and on the raw scale.

    Parameters
    ----------
    misfit : Misfit
        Target as read from the solves.
    simulated : np.ndarray
        Simulated values on the scale the metric reads, shape (n,).
    residual : np.ndarray
        Observed minus simulated values on the metric scale, shape (n,).
    deriv : np.ndarray
        Slopes of the simulated values on the metric scale, shape (n, p).
    fixed_metric : np.ndarray
        Simulated values at the ends of the fixed parameters on the metric scale, shape (f, 2, n).
    raw_simulated : np.ndarray
        Simulated values on the raw scale, shape (n,).
    raw_residual : np.ndarray
        Observed minus simulated values on the raw scale, shape (n,).
    raw_deriv : np.ndarray
        Slopes of the simulated values on the raw scale, shape (n, p).
    station : np.ndarray
        Station code of each value, shape (n,).
    ar1 : dict[int, float]
        Lag-1 correlation of the errors of each station.
    weights : np.ndarray | None
        Cost weight of each value, shape (n,), None for a metric that is no weighted least squares.
    error : np.ndarray | None
        Error scale s_i of S for each value, shape (n,), None for a metric that is no weighted least
        squares.
    """

    misfit: Misfit
    simulated: np.ndarray  # (n,) metric scale
    residual: np.ndarray  # (n,) observed - simulated, metric scale
    deriv: np.ndarray  # (n, p), metric scale
    fixed_metric: np.ndarray  # (f, 2, n), metric scale
    raw_simulated: np.ndarray  # (n,) raw
    raw_residual: np.ndarray  # (n,) raw
    raw_deriv: np.ndarray  # (n, p) raw
    station: np.ndarray  # (n,)
    ar1: dict[int, float]  # lag-1 correlation of the errors, per station
    weights: np.ndarray | None  # (n,) cost weight of each value, WLS metrics only
    error: np.ndarray | None  # (n,) s_i of S, WLS metrics only


@dataclass(frozen=True)
class _Gap:
    """One network target: a signed gap with its slope and the tolerance of the map.

    Parameters
    ----------
    misfit : Misfit
        Network target as read from the solves.
    row : np.ndarray
        Slope of the signed gap on the scale of the search, shape (p,).
    gap : float
        Signed gap at the answer, in m for a mapped network, in m3/s for a water balance.
    weight : float
        Share of the target in the cost.
    accuracy : float
        Accuracy of the target, in m for a mapped network, in m3/s for a water balance.
    """

    misfit: Misfit
    row: np.ndarray  # (p,) slope of the signed gap on the scale of the search
    gap: float  # metres
    weight: float
    accuracy: float  # tolerance of the map, metres

    @property
    def square_weight(self) -> float:
        """The weight of its square, w |g| at one accuracy: the cost has no curvature of its own."""
        return self.weight / self.accuracy


# %% the steps and the widths of the parameters
def steps(
    space: Space, point: np.ndarray, network: bool = False, numbers: WidthNumbers = WidthNumbers()
) -> np.ndarray:
    """One step per parameter, on the scale of the search.

    `series_step` of the width of its bounds for series only; `network_log_step` decades for a log
    parameter and `network_linear_step` of the bounds for a linear one, as soon as a network is
    scored, because a network moves cell by cell. The step goes backward when it would cross a bound, and to the farther bound when both
    sides are too narrow for it.

    Parameters
    ----------
    space : Space
        Fitted parameters of the search, from `calibration.sharing.shared`.
    point : np.ndarray
        Answer on the scale of the search, from `calibration.parameters.Space.point`.
    network : bool, optional
        True when a stream network is scored. Set in `pipeline.search.widths_of`.
    numbers : WidthNumbers, optional
        Numbers of the widths, from `[calibration.widths]`.

    Returns
    -------
    np.ndarray
        Step of each parameter on the scale of the search, shape (p,).

    Raises
    ------
    ValueError
        When the point does not hold one number per parameter.
    """
    point = np.asarray(point, dtype=float).ravel()
    if point.size != space.size:
        raise ValueError(f"the point must hold {space.size} numbers, got {point.size}")
    low, high, width = space.low, space.high, space.width
    out = np.empty(space.size)
    for j, parameter in enumerate(space.parameters.values()):
        if network and parameter.scale == "log":
            step = numbers.network_log_step
        else:
            step = (numbers.network_linear_step if network else numbers.series_step) * width[j]
        if point[j] + step > high[j]:
            step = -step
            if point[j] + step < low[j]:
                step = max(high[j] - point[j], low[j] - point[j], key=abs)
        out[j] = step
    return out


def tolerance(
    space: Space,
    point: float,
    played: Sequence[tuple[float, float]],
    accuracy: float,
    what: str = "",
) -> Width:
    """The values of one parameter whose signed gap stays within the accuracy of the map.

    `played` holds the (point, signed gap) of the trials of the search, on its scale. A bisection
    has played both sides of the answer, so the ends are read between two of its trials. A stream
    network appears and disappears by cells and its gap is no straight line: the slope at the answer
    says nothing of the values that far from it. An answer whose own gap is beyond the accuracy has
    no such values around it. `what` says in words which values these are.

    Parameters
    ----------
    space : Space
        Search space of one parameter, from `calibration.sharing.shared`.
    point : float
        Answer on the scale of the search.
    played : Sequence[tuple[float, float]]
        The (point, signed gap) of the trials of the search, on its scale.
    accuracy : float
        Accuracy of the gap, in m for one stream network.
    what : str, optional
        Words that say which values these are, empty for the streams within the accuracy of one map.

    Returns
    -------
    Width
        Width of kind "tolerance" with its ends in SI, or of kind "none" when the gap at the answer
        is beyond the accuracy, or within it at both bounds.
    """
    (name,), parameter = space.names, next(iter(space.parameters.values()))
    what = what or f"the values whose streams stay within the accuracy of the map, {accuracy:.3g} m"
    trials = {float(x): float(gap) for x, gap in played}
    x = sorted(trials)
    here = float(np.interp(point, x, [trials[one] for one in x]))
    if abs(here) > accuracy:
        at = parameter.back(point)
        says = f"{name} gets no width: the answer itself is not among {what}"
        return Width(at, at, math.nan, False, "none", says)
    at = sorted((trials | {float(point): here}).items())
    ends, open_sides = [], []
    for side, trials, bound in (
        ("below", [t for t in reversed(at) if t[0] <= point], float(space.low[0])),
        ("above", [t for t in at if t[0] >= point], float(space.high[0])),
    ):
        end = bound
        for (near, gap), (far, beyond) in pairwise(trials):
            if abs(beyond) > accuracy:
                reached = math.copysign(accuracy, beyond)
                end = near + (far - near) * (reached - gap) / (beyond - gap)
                break
        else:
            open_sides.append(side)
        ends.append(end)
    if len(open_sides) == 2:
        at = parameter.back(point)
        return Width(at, at, math.nan, False, "none", _not_placed(space, 0))
    low, high = (parameter.back(end) for end in ends)
    unit = f" {parameter.unit}" if parameter.unit else ""
    says = f"{name} between {low:.3g} and {high:.3g}{unit}: {what}"
    if open_sides:
        says += f". {_nothing_limits(open_sides[0])}"
    half = max(abs(end - point) for end in ends)
    return Width(low, high, half, False, "tolerance", says)


def _nothing_limits(side: str) -> str:
    """Say that one end of a width is a bound of the search and no limit the data give.

    Parameters
    ----------
    side : str
        "below" or "above" the answer.

    Returns
    -------
    str
        One sentence, without its final stop.
    """
    return (
        f"Nothing limits it {side} the answer inside the bounds: the data are too coarse for that, "
        "or the bounds too narrow"
    )


def _not_placed(space: Space, j: int) -> str:
    """Say that a parameter gets no width because the data allow all the values of the search.

    Parameters
    ----------
    space : Space
        Fitted parameters of the search, from `calibration.sharing.shared`.
    j : int
        Index of the parameter.

    Returns
    -------
    str
        One sentence, without its final stop.
    """
    name = space.names[j]
    parameter = space.parameters[name]
    unit = f" {parameter.unit}" if parameter.unit else ""
    return (
        f"{name} gets no width: the data do not place it between its bounds, "
        f"{parameter.low:.3g} and {parameter.high:.3g}{unit}"
    )


# %% the widths around the answer
def linearised(
    space: Space,
    point: np.ndarray,
    step: np.ndarray,
    misfits: Sequence[Misfit],
    fixed: Mapping[str, tuple[float, float]] | None = None,
    seed: int = 0,
    played: Sequence[tuple[float, float]] = (),
    numbers: WidthNumbers = WidthNumbers(),
) -> Uncertainty:
    """Turn the moved solves around the answer into widths, shifts and sentences.

    `point` and `step` are on the scale of the search, `step` from `steps`. `fixed` maps each
    fixed parameter with a plausible range to its (low, high) SI values, in the order of the
    first axis of the `fixed` arrays of the misfits. `seed` drives the block-resampled refits.
    `played` holds the (point, signed gap) of the trials of a search of one parameter: when nothing
    but signed gaps is compared, its width is read between them (`tolerance`).

    Parameters
    ----------
    space : Space
        Fitted parameters of the search, from `calibration.sharing.shared`.
    point : np.ndarray
        Answer on the scale of the search, from `calibration.parameters.Space.point`.
    step : np.ndarray
        Step of each parameter on the scale of the search, from `calibration.uncertainty.steps`.
    misfits : Sequence[Misfit]
        Targets at the answer and at the moved solves. Set in `pipeline.search.widths_of`.
    fixed : Mapping[str, tuple[float, float]] | None, optional
        Each fixed parameter with a plausible range mapped to its (low, high) SI values, in the
        order of the first axis of the `fixed` arrays of the misfits. The ranges come from
        `[calibration] fixed_range`.
    seed : int, optional
        Seed of the block-resampled refits. From `Result.seed`.
    played : Sequence[tuple[float, float]], optional
        The (point, signed gap) of the trials of a search of one parameter. When only signed gaps
        are compared, its width is read between them (`tolerance`). Set in
        `pipeline.search.widths_of`.
    numbers : WidthNumbers, optional
        Numbers of the widths, from `[calibration.widths]`.

    Returns
    -------
    Uncertainty
        Widths, pairs not separated, shifts, sentences and covariance.

    Raises
    ------
    ValueError
        When the point, the step or an array of a target has a wrong size, a step is zero, or a
        target lacks its accuracy or degrees of freedom.
    """
    point = np.asarray(point, dtype=float).ravel()
    step = np.asarray(step, dtype=float).ravel()
    if point.size != space.size or step.size != space.size:
        raise ValueError(
            f"the point and the step must hold {space.size} numbers, got {point.size} and {step.size}"
        )
    if np.any(step == 0.0):
        raise ValueError("a step of zero gives no slope: move every parameter by a nonzero step")
    fixed = dict(fixed) if fixed else {}
    names = space.names
    size = space.size
    targets: list[_Target] = []
    gaps: list[_Gap] = []
    means: list[Misfit] = []
    for misfit in misfits:
        count = np.asarray(misfit.fixed).shape[0] if np.asarray(misfit.fixed).ndim == 3 else -1
        if misfit.signed is not None:
            signed_fixed = np.asarray(misfit.signed.fixed, dtype=float)
            if signed_fixed.shape != (len(fixed), 2):
                raise ValueError(
                    f"target {misfit.name!r}: signed.fixed must be ({len(fixed)}, 2), "
                    f"got {signed_fixed.shape}"
                )
            gaps.append(_prepare_gap(misfit, size, step))
        elif misfit.metric == "distance_mean":
            means.append(misfit)
        else:
            if count != len(fixed):
                raise ValueError(
                    f"target {misfit.name!r}: fixed must hold {len(fixed)} fixed parameter(s), "
                    f"got {count}"
                )
            targets.append(_prepare(misfit, size, step, numbers.largest_correlation))

    normal = np.zeros((size, size))
    middle = np.zeros((size, size))
    for target in targets:
        if target.weights is None:
            continue
        normal += (target.deriv * target.weights[:, None]).T @ target.deriv
        scaled = target.deriv * (target.weights * target.error)[:, None]
        for key, rho in target.ar1.items():
            block = scaled[target.station == key]
            middle += block.T @ _ar1_apply(block, rho)
    for gap in gaps:
        normal += gap.square_weight * np.outer(gap.row, gap.row)
        middle += (gap.square_weight * gap.accuracy) ** 2 * np.outer(gap.row, gap.row)
    if np.any(normal):
        covariance, inverse = _covariance(normal, middle, space.width, numbers.blind_slope)
    else:
        covariance, inverse = None, np.zeros((size, size))
    slopes = [t.raw_deriv for t in targets] + [g.row[None, :] for g in gaps]
    hidden = _hidden(slopes, space.width, numbers.blind_slope)
    lost = np.sqrt(np.sum(hidden**2, axis=1)) > numbers.hidden_share

    resampling = [t for t in targets if t.weights is None]
    series_wls = any(t.weights is not None for t in targets)
    # the best point of the linear model, which is not the answer when the search stopped short of it
    settled = _refit_on(targets, gaps, numbers) if resampling else np.zeros(size)
    draws = None
    if resampling:
        draws = _resampled_draws(targets, gaps, seed, settled, numbers) - settled
    if draws is not None and covariance is None:
        covariance = np.atleast_2d(np.cov(draws.T, ddof=1))

    values = space.values(point)
    widths: dict[str, Width] = {}
    by_trials = size == 1 and len(played) > 1 and bool(gaps) and not (targets or means)
    one_map = len(gaps) == 1 and gaps[0].misfit.metric == "distance_gap"
    if by_trials:
        sentences = [TOLERANCE_SENTENCE if one_map else GAPS_SENTENCE]
    else:
        sentences = [CAVEAT_SENTENCE]
    for j, name in enumerate(names):
        parameter = space.parameters[name]
        low_b, high_b, width_b = float(space.low[j]), float(space.high[j]), float(space.width[j])
        on_bound = min(abs(point[j] - low_b), abs(high_b - point[j])) <= BOUND_TOLERANCE * width_b
        if by_trials and not on_bound:
            accuracy = sum(gap.weight * gap.accuracy for gap in gaps)
            widths[name] = tolerance(
                space, float(point[0]), played, accuracy, "" if one_map else _what(gaps)
            )
            sentences.append(widths[name].says)
            continue
        candidates: list[tuple[float, float, float, str]] = []
        if covariance is not None and series_wls:
            sigma = math.sqrt(max(float(covariance[j, j]), 0.0))
            half = numbers.interval_deviations * sigma
            candidates.append((point[j] - half, point[j] + half, sigma, "interval"))
        for gap in gaps:
            slope = float(gap.row[j])
            if slope != 0.0:
                first = (-gap.accuracy - gap.gap) / slope
                second = (gap.accuracy - gap.gap) / slope
                candidates.append(
                    (
                        point[j] + min(first, second),
                        point[j] + max(first, second),
                        gap.accuracy / abs(slope),
                        "tolerance",
                    )
                )
        if draws is not None:
            spread = float(draws[:, j].std())
            if spread > 0.0:
                low_q, high_q = np.percentile(draws[:, j], numbers.bootstrap_percentiles)
                candidates.append(
                    (point[j] + float(low_q), point[j] + float(high_q), spread, "interval")
                )
        low_pos = min((c[0] for c in candidates), default=math.nan)
        high_pos = max((c[1] for c in candidates), default=math.nan)
        tolerated = all(c[3] == "tolerance" for c in candidates)
        why_none = None
        if on_bound:
            why_none = f"{name} sits on its bound, so the solves give it no width"
        elif lost[j] or not candidates:
            why_none = f"{name} gets no width"
        elif low_pos < low_b and high_pos > high_b:
            why_none = _not_placed(space, j)
        elif (
            low_pos >= high_b
            or high_pos <= low_b
            or (tolerated and not low_pos <= point[j] <= high_pos)
        ):
            why_none = f"{name} gets no width: the data put it away from the answer, which is not the best value"
        if why_none:
            at = parameter.back(float(point[j]))
            widths[name] = Width(at, at, math.nan, on_bound, "none", why_none)
            sentences.append(why_none)
            continue
        low, high = parameter.back(max(low_pos, low_b)), parameter.back(min(high_pos, high_b))
        unit = f" {parameter.unit}" if parameter.unit else ""
        says = f"{name} between {low:.3g} and {high:.3g}{unit}"
        if low_pos < low_b or high_pos > high_b:
            says += f". {_nothing_limits('below' if low_pos < low_b else 'above')}"
        sigma_out = max(candidates, key=lambda c: c[1] - c[0])[2]
        kind = "tolerance" if tolerated else "interval"
        widths[name] = Width(low, high, sigma_out, False, kind, says)
        sentences.append(says)

    together: list[tuple[str, str, float]] = []
    if covariance is not None:
        sigmas = np.sqrt(np.clip(np.diag(covariance), 0.0, None))
        for i, j in combinations(range(size), 2):
            if lost[i] or lost[j] or sigmas[i] * sigmas[j] <= 0.0:
                continue
            correlation = float(covariance[i, j] / (sigmas[i] * sigmas[j]))
            if abs(correlation) >= numbers.together_correlation:
                together.append((names[i], names[j], correlation))
                slope = correlation * float(sigmas[j] / sigmas[i])
                sentences.append(_together_sentence(space, values, i, j, slope))
    mixed, unseen = _what_is_hidden(hidden, lost, numbers.unseen_tolerance)
    if len(mixed) == 2 and hidden.shape[1] - len(unseen) == 1:
        i, j = mixed
        direction = hidden[:, int(np.argmax(np.abs(hidden[i])))] * space.width
        slope = float(direction[j] / direction[i])
        together.append((names[i], names[j], math.copysign(1.0, slope)))
        sentences.append(_together_sentence(space, values, i, j, slope))
    elif mixed:
        sentences.append(
            f"the data do not separate {', '.join(names[k] for k in mixed)}: moved together they "
            "leave the simulated values as they are, so they get no width"
        )
    if unseen:
        sentences.append(
            f"the data do not see {', '.join(names[k] for k in unseen)}: moving it changes no "
            "simulated value, so it gets no width"
        )
    for misfit in means:
        sentences.append(
            f"{misfit.name} is a distance_mean, whose slope is zero at the answer: it gives no width"
        )

    shifts: list[Shift] = []
    for k, (fixed_name, ends) in enumerate(fixed.items()):
        for end_index, end in enumerate(("low", "high")):
            moved = _shift_of(
                size,
                targets,
                gaps,
                k,
                end_index,
                resampling,
                inverse,
                np.any(normal),
                settled,
                numbers,
            )
            change: dict[str, float] = {}
            parts: list[str] = []
            for j, name in enumerate(names):
                if lost[j]:
                    continue
                to = float(point[j] + moved[j])
                stop = min(max(to, float(space.low[j])), float(space.high[j]))
                move = float(moved[j]) if stop == to else stop - float(point[j])
                logs = space.parameters[name].scale == "log"
                change[name] = 10.0**move if logs else move
                if stop != to:
                    parts.append(f"{name} past its {'high' if to > stop else 'low'} bound")
                elif logs:
                    parts.append(f"{name} by {100.0 * (change[name] - 1.0):+.0f} %")
                else:
                    parts.append(f"{name} by {move:+.3g}")
            if not parts:
                continue
            shifts.append(Shift(fixed_name, end, float(ends[end_index]), change))
            sentences.append(
                f"with {fixed_name} at its {end} end ({float(ends[end_index]):.3g}), "
                "the fitted values move: " + ", ".join(parts)
            )

    return Uncertainty(
        widths,
        together,
        shifts,
        sentences,
        covariance if covariance is not None else np.zeros((size, size)),
    )


def _shift_of(
    size: int,
    targets: Sequence[_Target],
    gaps: Sequence[_Gap],
    k: int,
    end_index: int,
    resampling: Sequence[_Target],
    inverse: np.ndarray,
    has_normal: bool,
    settled: np.ndarray,
    numbers: WidthNumbers,
) -> np.ndarray:
    """How the fitted values move when fixed parameter k takes one end of its range.

    The closed form -A^-1 J' W ds for the weighted least squares targets, one refit of the linear
    model with s0 + ds for the others, counted from `settled`, the refit without ds.

    Parameters
    ----------
    size : int
        Number of fitted parameters. From `Space.size`.
    targets : Sequence[_Target]
        Series targets, from `calibration.uncertainty._prepare`.
    gaps : Sequence[_Gap]
        Network targets, from `calibration.uncertainty._prepare_gap`.
    k : int
        Index of the fixed parameter. Set in `calibration.uncertainty.linearised`.
    end_index : int
        End of its range, 0 for low and 1 for high. Set in `calibration.uncertainty.linearised`.
    resampling : Sequence[_Target]
        Targets that are no weighted least squares and are refitted on resampled residuals. Set in
        `calibration.uncertainty.linearised`.
    inverse : np.ndarray
        Inverse A^-1 of the normal matrix on the directions the data see, shape (p, p), from
        `calibration.uncertainty._covariance`.
    has_normal : bool
        True when the normal matrix is not zero. Set in `calibration.uncertainty.linearised`.
    settled : np.ndarray
        Best point of the linear model as an offset from the answer, shape (p,), from
        `calibration.uncertainty._refit_on`.
    numbers : WidthNumbers
        Numbers of the widths, from `[calibration.widths]`.

    Returns
    -------
    np.ndarray
        Move of the fitted values on the scale of the search, shape (p,).
    """
    series_shift = [
        np.asarray(t.misfit.fixed, dtype=float)[k, end_index] - t.raw_simulated for t in targets
    ]
    series_shift_metric = [t.fixed_metric[k, end_index] - t.simulated for t in targets]
    gap_shift = [
        float(np.asarray(g.misfit.signed.fixed, dtype=float)[k, end_index]) - g.gap for g in gaps
    ]
    if resampling:
        return _refit_on(targets, gaps, numbers, series_shift, gap_shift) - settled
    if has_normal:
        rhs = np.zeros(size)
        for target, shift_metric in zip(targets, series_shift_metric, strict=True):
            if target.weights is not None:
                rhs += target.deriv.T @ (target.weights * shift_metric)
        for gap, shift_gap in zip(gaps, gap_shift, strict=True):
            rhs += gap.square_weight * gap.row * shift_gap
        return -inverse @ rhs
    return np.zeros(size)


# %% getting the targets ready
def _prepare(misfit: Misfit, size: int, step: np.ndarray, largest: float) -> _Target:
    """Read one series target on the scale its metric reads, with its cost weight and S.

    Parameters
    ----------
    misfit : Misfit
        Series target to read. Set in `calibration.uncertainty.linearised`.
    size : int
        Number of fitted parameters. From `Space.size`.
    step : np.ndarray
        Step of each parameter on the scale of the search, from `calibration.uncertainty.steps`.
    largest : float
        Largest lag-1 correlation of the errors of one station, from `[calibration.widths]`.

    Returns
    -------
    _Target
        Target with its residuals and slopes, and its cost weights and error scale for a weighted
        least squares metric.

    Raises
    ------
    ValueError
        When an array has a wrong shape, or no degree of freedom is left for the residual variance.
    """
    simulated = np.asarray(misfit.simulated, dtype=float).ravel()
    observed = np.asarray(misfit.observed, dtype=float).ravel()
    station = np.asarray(misfit.station).ravel().astype(int)
    moved = np.asarray(misfit.moved, dtype=float)
    fixed = np.asarray(misfit.fixed, dtype=float)
    n = simulated.size
    if observed.size != n or station.size != n:
        raise ValueError(
            f"target {misfit.name!r}: simulated, observed and station must hold the same values, "
            f"got {simulated.size}, {observed.size} and {station.size}"
        )
    if moved.shape != (size, n):
        raise ValueError(f"target {misfit.name!r}: moved must be ({size}, {n}), got {moved.shape}")
    if fixed.ndim != 3 or fixed.shape[1] != 2 or fixed.shape[2] != n:
        raise ValueError(f"target {misfit.name!r}: fixed must be (f, 2, {n}), got {fixed.shape}")
    raw_simulated, raw_observed, raw_moved = simulated, observed, moved
    if misfit.metric == "nse_log":
        eps = _floors(observed, station, misfit.numbers)
        simulated, observed, moved, fixed = (
            np.log(np.maximum(q, 0.0) + eps) for q in (simulated, observed, moved, fixed)
        )
    residual = observed - simulated
    deriv = ((moved - simulated) / step[:, None]).T
    raw_residual = raw_observed - raw_simulated
    raw_deriv = ((raw_moved - raw_simulated) / step[:, None]).T
    ar1 = _ar1_per_station(raw_residual, station, largest)
    if misfit.metric in WLS_METRICS:
        weights = _cost_weights(misfit, observed, residual, station)
        error = _error_scale(misfit, residual, size, station)
    else:
        weights, error = None, None
    return _Target(
        misfit,
        simulated,
        residual,
        deriv,
        fixed,
        raw_simulated,
        raw_residual,
        raw_deriv,
        station,
        ar1,
        weights,
        error,
    )


def _prepare_gap(misfit: Misfit, size: int, step: np.ndarray) -> _Gap:
    """Read one network target: the slope of its signed gap, and the tolerance of the map.

    Parameters
    ----------
    misfit : Misfit
        Network target to read. Set in `calibration.uncertainty.linearised`.
    size : int
        Number of fitted parameters. From `Space.size`.
    step : np.ndarray
        Step of each parameter on the scale of the search, from `calibration.uncertainty.steps`.

    Returns
    -------
    _Gap
        Signed gap with its slope, its weight and the tolerance of the map.

    Raises
    ------
    ValueError
        When the signed gap or the accuracy is missing, or the moved gaps have a wrong shape.
    """
    signed = misfit.signed
    if signed is None:
        raise ValueError(f"target {misfit.name!r} carries no signed gap")
    moved = np.asarray(signed.moved, dtype=float).ravel()
    if moved.shape != (size,):
        raise ValueError(
            f"target {misfit.name!r}: signed.moved must be ({size},), got {moved.shape}"
        )
    if misfit.accuracy is None:
        raise ValueError(
            f"target {misfit.name!r}: a network gap needs its accuracy, the tolerance of the map"
        )
    return _Gap(
        misfit,
        (moved - float(signed.gap)) / step,
        float(signed.gap),
        float(misfit.weight),
        float(misfit.accuracy),
    )


def _floors(observed: np.ndarray, station: np.ndarray, numbers: MetricNumbers) -> np.ndarray:
    """The floor of the logarithms at each value, one per station as in the score.

    Parameters
    ----------
    observed : np.ndarray
        Observed values, shape (n,). Set in `calibration.uncertainty._error_scale` or
        `calibration.uncertainty._prepare`.
    station : np.ndarray
        Station code of each value, shape (n,). Set in `calibration.uncertainty._prepare`.
    numbers : MetricNumbers
        Numbers of the metric, from `[calibration.targets.<name>.scoring]`.

    Returns
    -------
    np.ndarray
        Floor added before the logarithm, at each value, shape (n,).
    """
    out = np.empty(observed.size)
    for key in np.unique(station):
        out[station == key] = log_floor(observed[station == key], numbers.log_floor_share)
    return out


def _cost_weights(
    misfit: Misfit, observed: np.ndarray, residual: np.ndarray, station: np.ndarray
) -> np.ndarray:
    """The cost weight of each value: half the curvature of its cost along its residual.

    Parameters
    ----------
    misfit : Misfit
        Target whose metric and weight set the cost. Set in `calibration.uncertainty.linearised`.
    observed : np.ndarray
        Observed values on the metric scale, shape (n,). Set in `calibration.uncertainty._prepare`.
    residual : np.ndarray
        Residuals on the metric scale, shape (n,). Set in `calibration.uncertainty._prepare`.
    station : np.ndarray
        Station code of each value, shape (n,). Set in `calibration.uncertainty._prepare`.

    Returns
    -------
    np.ndarray
        Cost weight of each value, shape (n,).
    """
    n = residual.size
    if misfit.metric in POOLED:
        rmse = math.sqrt(float(np.mean(residual**2)))
        return np.full(n, misfit.weight / (2.0 * n * rmse) if rmse > 0.0 else misfit.weight)
    out = np.empty(n)
    keys = np.unique(station)
    for key in keys:
        inside = station == key
        spread = float(np.sum((observed[inside] - observed[inside].mean()) ** 2))
        out[inside] = misfit.weight / keys.size / (spread if spread > 0.0 else 1.0)
    return out


# %% the covariance of the errors
def _error_scale(
    misfit: Misfit, residual: np.ndarray, size: int, station: np.ndarray
) -> np.ndarray:
    """The s_i of S: the accuracy when it is known, else the residual standard deviation.

    It is the one of the station for a metric scored station by station, whose gauges may differ by
    orders of magnitude, and the one of all the values for a metric on one pool.

    Parameters
    ----------
    misfit : Misfit
        Target whose accuracy and metric are read. Set in `calibration.uncertainty.linearised`.
    residual : np.ndarray
        Residuals on the metric scale, shape (n,). Set in `calibration.uncertainty._prepare`.
    size : int
        Number of fitted parameters. From `Space.size`.
    station : np.ndarray
        Station code of each value, shape (n,). Set in `calibration.uncertainty._prepare`.

    Returns
    -------
    np.ndarray
        Error scale s_i of each value on the metric scale, shape (n,).

    Raises
    ------
    ValueError
        When no accuracy is given and the values leave no degree of freedom.
    """
    n = residual.size
    if misfit.accuracy is not None:
        if misfit.metric == "nse_log":
            raw = np.asarray(misfit.observed, dtype=float).ravel()
            return misfit.accuracy / (np.maximum(raw, 0.0) + _floors(raw, station, misfit.numbers))
        return np.full(n, float(misfit.accuracy))
    if n - size <= 0:
        raise ValueError(
            f"target {misfit.name!r}: {n} values and {size} fitted parameters leave no degree of "
            "freedom for the residual variance, give an accuracy"
        )
    pools = np.zeros(n, dtype=int) if misfit.metric in POOLED else station
    out = np.empty(n)
    for key in np.unique(pools):
        inside = pools == key
        out[inside] = math.sqrt(float(np.mean(residual[inside] ** 2)) * n / (n - size))
    return out


def _ar1_per_station(residual: np.ndarray, station: np.ndarray, largest: float) -> dict[int, float]:
    """The lag-1 correlation of the errors of each station, clamped to [0, largest].

    Parameters
    ----------
    residual : np.ndarray
        Residuals on the raw scale, shape (n,). Set in `calibration.uncertainty._prepare`.
    station : np.ndarray
        Station code of each value, shape (n,). Set in `calibration.uncertainty._prepare`.
    largest : float
        Upper clamp of the correlation, from `[calibration.widths]`.

    Returns
    -------
    dict[int, float]
        Lag-1 correlation of each station code.
    """
    out: dict[int, float] = {}
    for key in np.unique(station):
        values = residual[station == key]
        total = float(values @ values)
        if values.size > 1 and total > 0.0:
            r1 = float(values[:-1] @ values[1:] / total)
        else:
            r1 = 0.0
        out[int(key)] = min(max(r1, 0.0), largest)
    return out


def _ar1_apply(block: np.ndarray, rho: float) -> np.ndarray:
    """R @ block for R_ij = rho^|i-j|, by the two recursions along the series, no n x n matrix.

    Parameters
    ----------
    block : np.ndarray
        Weighted slopes of one station in time order, shape (n, p). Set in
        `calibration.uncertainty.linearised`.
    rho : float
        Lag-1 correlation of the errors of the station. Set in `calibration.uncertainty.linearised`.

    Returns
    -------
    np.ndarray
        Product R block, shape (n, p).
    """
    from scipy.signal import lfilter

    forward = lfilter([1.0], [1.0, -rho], block, axis=0)
    backward = lfilter([1.0], [1.0, -rho], block[::-1], axis=0)[::-1]
    return forward + backward - block


def _covariance(
    normal: np.ndarray, middle: np.ndarray, width: np.ndarray, blind: float
) -> tuple[np.ndarray, np.ndarray]:
    """A^-1 M A^-1 on the directions the data see, and A^-1.

    The parameters are counted in shares of their bounds meanwhile, else what counts as unseen
    would depend on their units.

    Parameters
    ----------
    normal : np.ndarray
        Normal matrix A = J' W J on the scale of the search, shape (p, p). Set in
        `calibration.uncertainty.linearised`.
    middle : np.ndarray
        Matrix M = J' W S W J, shape (p, p). Set in `calibration.uncertainty.linearised`.
    width : np.ndarray
        Distance between the bounds on the scale of the search, from
        `calibration.parameters.Space.width`.
    blind : float
        Share of the largest eigenvalue under which a direction is unseen, from
        `[calibration.widths]`.

    Returns
    -------
    covariance : np.ndarray
        Covariance A^-1 M A^-1, shape (p, p).
    inverse : np.ndarray
        Inverse A^-1 on the directions the data see, shape (p, p).
    """
    values, vectors = np.linalg.eigh(normal * np.outer(width, width))
    seen = values > float(values[-1]) * blind
    inverse = (vectors[:, seen] / values[seen]) @ vectors[:, seen].T * np.outer(width, width)
    return inverse @ middle @ inverse, inverse


# %% what the data do not see
def _hidden(slopes: Sequence[np.ndarray], width: np.ndarray, blind: float) -> np.ndarray:
    """The combinations of the parameters that move no simulated value, (p, k), in shares of bounds.

    `slopes` holds the (n, p) slopes of each target, whose units differ, so each counts for one.

    Parameters
    ----------
    slopes : Sequence[np.ndarray]
        Slopes of each target, each of shape (n, p). Set in `calibration.uncertainty.linearised`.
    width : np.ndarray
        Distance between the bounds on the scale of the search, from
        `calibration.parameters.Space.width`.
    blind : float
        Share of the largest eigenvalue under which a combination is unseen, from
        `[calibration.widths]`.

    Returns
    -------
    np.ndarray
        Unseen combinations in shares of the bounds, shape (p, k).
    """
    total = np.zeros((width.size, width.size))
    for slope in slopes:
        scaled = slope * width
        steepest = float(np.abs(scaled).max(initial=0.0))
        if steepest > 0.0:
            total += (scaled / steepest).T @ (scaled / steepest) / len(scaled)
    values, vectors = np.linalg.eigh(total)
    return vectors[:, values <= float(values[-1]) * blind]


def _what_is_hidden(
    hidden: np.ndarray, lost: np.ndarray, tolerance: float
) -> tuple[list[int], list[int]]:
    """The parameters only their combination is seen of, and the ones nothing is seen of.

    Parameters
    ----------
    hidden : np.ndarray
        Unseen combinations of the parameters, shape (p, k), from `calibration.uncertainty._hidden`.
    lost : np.ndarray
        True for each parameter that gets no width, shape (p,). Set in
        `calibration.uncertainty.linearised`.
    tolerance : float
        Distance to one within which the unseen share of a parameter means it is not seen at all,
        from `[calibration.widths]`.

    Returns
    -------
    mixed : list[int]
        Indices of the parameters only their combination is seen of.
    unseen : list[int]
        Indices of the parameters nothing is seen of.
    """
    share = np.sqrt(np.sum(hidden**2, axis=1))
    unseen = [int(k) for k in np.flatnonzero(share > 1.0 - tolerance)]
    mixed = [int(k) for k in np.flatnonzero(lost) if k not in unseen]
    return (mixed, unseen) if len(mixed) > 1 else ([], sorted(mixed + unseen))


# %% resampling the residuals
def _block_resample(
    residual: np.ndarray, station: np.ndarray, ar1: dict[int, float], rng: np.random.Generator
) -> np.ndarray:
    """Resample the residuals in blocks as long as the correlation of their station, at least one.

    Parameters
    ----------
    residual : np.ndarray
        Residuals to resample, shape (n,). Set in `calibration.uncertainty._resampled_draws`.
    station : np.ndarray
        Station code of each value, shape (n,). Set in `calibration.uncertainty._resampled_draws`.
    ar1 : dict[int, float]
        Lag-1 correlation of the errors of each station, which sets its block length. Set in
        `calibration.uncertainty._resampled_draws`.
    rng : np.random.Generator
        Seeded random generator. Set in `calibration.uncertainty._resampled_draws`.

    Returns
    -------
    np.ndarray
        Resampled residuals, shape (n,).
    """
    out = np.empty_like(residual)
    for key, rho in ar1.items():
        index = np.flatnonzero(station == key)
        values = residual[index]
        n = values.size
        length = 1 if rho <= 0.0 else min(n, max(1, int(math.ceil(-1.0 / math.log(rho)))))
        count = int(math.ceil(n / length))
        starts = rng.integers(0, n, size=count)
        out[index] = np.concatenate([values[(s + np.arange(length)) % n] for s in starts])[:n]
    return out


def _cost_of_metric(misfit: Misfit, simulated: np.ndarray, observed: np.ndarray) -> float:
    """The cost a search minimises for one metric, on one pool or as the mean of the stations.

    Parameters
    ----------
    misfit : Misfit
        Target whose metric, stations, dates and numbers are read. Set in
        `calibration.uncertainty._total_cost`.
    simulated : np.ndarray
        Simulated values, shape (n,). Set in `calibration.uncertainty._total_cost`.
    observed : np.ndarray
        Observed values, shape (n,). Set in `calibration.uncertainty._total_cost`.

    Returns
    -------
    float
        Cost of the metric, on one pool or as the mean of the stations.

    Raises
    ------
    ValueError
        When the metric is not in `METRICS` and is no `module:function`.
    """
    metric, station = misfit.metric, np.asarray(misfit.station).ravel().astype(int)
    if ":" in metric:

        def cost(s: np.ndarray, o: np.ndarray, one: np.ndarray) -> float:
            """Compute the cost of an outside metric on one set of values.

            Parameters
            ----------
            s : np.ndarray
                Simulated values. Set in `calibration.uncertainty._total_cost`.
            o : np.ndarray
                Observed values. Set in `calibration.uncertainty._total_cost`.
            one : np.ndarray
                Mask of the values of one station, None for a pool. Not used here. Set in
                `calibration.uncertainty._cost_of_metric`.

            Returns
            -------
            float
                Cost given by the function of the metric.
            """
            return float(outside_metric(metric)(s, o))

    elif metric in METRICS:

        def cost(s: np.ndarray, o: np.ndarray, one: np.ndarray) -> float:
            """Compute the cost of a metric of `METRICS` on one set of values.

            Parameters
            ----------
            s : np.ndarray
                Simulated values.
            o : np.ndarray
                Observed values.
            one : np.ndarray
                Mask of the values of one station, which picks their dates, None for a pool.

            Returns
            -------
            float
                Cost of the metric.
            """
            days = None if misfit.days is None or one is None else misfit.days[one]
            days = None if days is None else days - days[0]
            value = compute(
                metric,
                s,
                o,
                sample_days=misfit.step_days,
                times_days=days,
                numbers=misfit.numbers,
            )
            return cost_of(metric, value)

    else:
        raise ValueError(f"metric {metric!r} is not in METRICS, so its cost is undefined here")
    if metric in POOLED:  # the stations on one pool have no common dates
        return cost(simulated, observed, None)
    each = [station == key for key in np.unique(station)]
    return float(np.mean([cost(simulated[one], observed[one], one) for one in each]))


def _least_squares_start(
    targets: Sequence[_Target],
    observed: Sequence[np.ndarray],
    shifts: Sequence[np.ndarray] | None = None,
) -> np.ndarray:
    """The least-squares fit of the linear model, the start of every refit.

    Parameters
    ----------
    targets : Sequence[_Target]
        Series targets, from `calibration.uncertainty._prepare`.
    observed : Sequence[np.ndarray]
        Observed values of each target on the raw scale. Set in `calibration.uncertainty._refit_on`
        or `calibration.uncertainty._resampled_draws`.
    shifts : Sequence[np.ndarray] | None, optional
        Change of the simulated values of each target on the raw scale, None for none. Set in
        `calibration.uncertainty._shift_of`.

    Returns
    -------
    np.ndarray
        Offset from the answer on the scale of the search, shape (p,).
    """
    deriv = np.vstack([t.raw_deriv for t in targets])
    residual = np.concatenate(
        [
            o - t.raw_simulated - (s if shifts is not None else 0.0)
            for t, o, s in zip(targets, observed, shifts or [None] * len(targets), strict=True)
        ]
    )
    return np.linalg.lstsq(deriv, residual, rcond=None)[0]


def _refit_on(
    targets: Sequence[_Target],
    gaps: Sequence[_Gap],
    numbers: WidthNumbers,
    shifts: Sequence[np.ndarray] | None = None,
    gap_shifts: Sequence[float] | None = None,
) -> np.ndarray:
    """The best point of the linear model on the measurements, from the answer.

    Parameters
    ----------
    targets : Sequence[_Target]
        Series targets, from `calibration.uncertainty._prepare`.
    gaps : Sequence[_Gap]
        Network targets, from `calibration.uncertainty._prepare_gap`.
    numbers : WidthNumbers
        Numbers of the widths, from `[calibration.widths]`.
    shifts : Sequence[np.ndarray] | None, optional
        Change of the simulated values of each target on the raw scale, None for none. Set in
        `calibration.uncertainty._shift_of`.
    gap_shifts : Sequence[float] | None, optional
        Change of each signed gap, None for none. Set in `calibration.uncertainty._shift_of`.

    Returns
    -------
    np.ndarray
        Best offset from the answer on the scale of the search, shape (p,).
    """
    observed = [t.raw_simulated + t.raw_residual for t in targets]
    start = _least_squares_start(targets, observed, shifts)
    cost = partial(
        _total_cost,
        targets=targets,
        observed=observed,
        gaps=gaps,
        shifts=shifts,
        gap_shifts=gap_shifts,
    )
    return _refit(cost, start, numbers)


def _refit(cost, start: np.ndarray, numbers: WidthNumbers) -> np.ndarray:
    """Minimise a cost around the least-squares start, deterministically.

    The tolerance is loose on purpose: the draws are read at their percentiles, which need a
    few digits of the fitted values, not nine.

    Parameters
    ----------
    cost : Callable
        Cost of an offset from the answer. Set in `calibration.uncertainty._refit_on` or
        `calibration.uncertainty._resampled_draws`.
    start : np.ndarray
        Least-squares start, shape (p,), from `calibration.uncertainty._least_squares_start`.
    numbers : WidthNumbers
        Numbers of the widths, from `[calibration.widths]`.

    Returns
    -------
    np.ndarray
        Offset that minimises the cost, shape (p,).
    """
    from scipy.optimize import minimize

    result = minimize(
        cost,
        start,
        method="Nelder-Mead",
        options={
            "xatol": numbers.refit_step,
            "fatol": numbers.refit_cost,
            "maxiter": numbers.refit_iterations * (start.size + 1),
            "maxfev": numbers.refit_iterations * (start.size + 1),
        },
    )
    return np.asarray(result.x, dtype=float)


def _total_cost(
    d: np.ndarray,
    targets: Sequence[_Target],
    observed: Sequence[np.ndarray],
    gaps: Sequence[_Gap],
    shifts: Sequence[np.ndarray] | None = None,
    gap_shifts: Sequence[float] | None = None,
) -> float:
    """The weighted total cost of the linear model s0 + J d, network gaps included.

    Parameters
    ----------
    d : np.ndarray
        Offset from the answer on the scale of the search, shape (p,).
    targets : Sequence[_Target]
        Series targets, from `calibration.uncertainty._prepare`.
    observed : Sequence[np.ndarray]
        Observed values of each target on the raw scale.
    gaps : Sequence[_Gap]
        Network targets, from `calibration.uncertainty._prepare_gap`.
    shifts : Sequence[np.ndarray] | None, optional
        Change of the simulated values of each target on the raw scale, None for none.
    gap_shifts : Sequence[float] | None, optional
        Change of each signed gap, None for none.

    Returns
    -------
    float
        Weighted total cost.
    """
    total = 0.0
    for index, (target, obs) in enumerate(zip(targets, observed, strict=True)):
        simulated = target.raw_simulated + target.raw_deriv @ d
        if shifts is not None:
            simulated = simulated + shifts[index]
        total += target.misfit.weight * _cost_of_metric(target.misfit, simulated, obs)
    for index, gap in enumerate(gaps):
        value = gap.gap + float(gap.row @ d)
        if gap_shifts is not None:
            value += gap_shifts[index]
        total += gap.weight * abs(value)
    return total


def _resampled_draws(
    targets: Sequence[_Target],
    gaps: Sequence[_Gap],
    seed: int,
    settled: np.ndarray,
    numbers: WidthNumbers,
) -> np.ndarray:
    """Refit the linear model on block-resampled residuals, one fit per seeded draw, (draws, p).

    The residuals are the ones of `settled`, the best point of the linear model: at the answer they
    would still hold what the search left to gain, which is no noise.

    Parameters
    ----------
    targets : Sequence[_Target]
        Series targets, from `calibration.uncertainty._prepare`.
    gaps : Sequence[_Gap]
        Network targets, from `calibration.uncertainty._prepare_gap`.
    seed : int
        Seed of the random generator. From `Result.seed`.
    settled : np.ndarray
        Best point of the linear model as an offset from the answer, shape (p,), from
        `calibration.uncertainty._refit_on`.
    numbers : WidthNumbers
        Numbers of the widths, from `[calibration.widths]`.

    Returns
    -------
    np.ndarray
        One refitted offset per draw, shape (draws, p).
    """
    rng = np.random.default_rng(seed)
    best = [t.raw_simulated + t.raw_deriv @ settled for t in targets]
    left = [t.raw_simulated + t.raw_residual - s for t, s in zip(targets, best, strict=True)]
    draws = np.empty((numbers.bootstrap_draws, settled.size))
    for k in range(numbers.bootstrap_draws):
        observed = [
            s + _block_resample(r, t.station, t.ar1, rng)
            for t, s, r in zip(targets, best, left, strict=True)
        ]
        start = _least_squares_start(targets, observed)
        draws[k] = _refit(
            partial(_total_cost, targets=targets, observed=observed, gaps=gaps), start, numbers
        )
    return draws


# %% sentences
def _what(gaps: Sequence[_Gap]) -> str:
    """Which values a width read between the trials holds, when it is not the one of one map.

    Parameters
    ----------
    gaps : Sequence[_Gap]
        Network targets, from `calibration.uncertainty._prepare_gap`.

    Returns
    -------
    str
        Words that name the values the width holds.
    """
    if len(gaps) > 1:
        return "the values whose weighted gap stays within the accuracy of the targets"
    one = gaps[0]
    return f"the values that keep {one.misfit.name} within its accuracy, {one.accuracy:.3g}"


def _together_sentence(
    space: Space, values: Mapping[str, float], i: int, j: int, slope: float
) -> str:
    """One trade-off in plain numbers: the first up 10 %, what does the second do.

    `slope` is the move of the second for a unit move of the first, on the scale of the search.

    Parameters
    ----------
    space : Space
        Fitted parameters of the search, from `calibration.sharing.shared`.
    values : Mapping[str, float]
        SI value of each parameter at the answer, from `calibration.parameters.Space.values`.
    i : int
        Index of the first parameter. Set in `calibration.uncertainty.linearised`.
    j : int
        Index of the second parameter. Set in `calibration.uncertainty.linearised`.
    slope : float
        Move of the second parameter for a unit move of the first, on the scale of the search. Set
        in `calibration.uncertainty.linearised`.

    Returns
    -------
    str
        One sentence that says how a 10 % rise of the first is undone by the second.
    """
    first, second = space.names[i], space.names[j]
    logs = [space.parameters[name].scale == "log" for name in (first, second)]
    moved = slope * (math.log10(1.10) if logs[0] else 0.10 * values[first])
    said = f"the data do not separate {first} and {second}: {first} up 10 % is undone by {second} "
    if abs(moved) > space.width[j]:
        return f"{said}{'up' if moved > 0 else 'down'} by more than its bounds hold"
    if logs[1]:
        percent = (10.0**moved - 1.0) * 100.0
    elif values[second] != 0.0:
        percent = moved / values[second] * 100.0
    else:
        return f"{said}by {moved:+.3g}"
    return f"{said}{'up' if percent > 0 else 'down'} {abs(percent):.0f} %"
