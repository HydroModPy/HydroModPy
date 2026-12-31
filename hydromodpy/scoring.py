"""Scores of a simulated series against its observations, and the table of metrics.

Every score drops the NaN-aligned pairs and returns a plain ``float``, so it
round-trips through JSON and DuckDB. A metric is one row of ``METRICS`` at the end
of the file: its function, its direction, the series it reads and the sets it
belongs to. The names a TOML may write, the sets a trial or a run is scored on, and
the cost a search minimizes are all read from that row.

References: ``nse`` is Nash and Sutcliffe (1970), ``kge`` is the 2009 form of
Gupta et al. (2009), the baseflow index is the Wallingford filter of Gustard et al.
(1992). ``pbias`` has the sign of ``bias`` (positive is an overestimation), the
opposite of Moriasi et al. (2007).
"""

from __future__ import annotations

import importlib
import inspect
import math
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np

from hydromodpy.events import warn
from hydromodpy.io import sha256_file
from hydromodpy.options import Numbers, dev, expert, rises
from hydromodpy.units import Days

# %% constants
METRIC_RULE_VERSION = "2"  # bump it when a score stops being comparable
SPREAD_FLOOR = 1e-12  # relative spread below which a series is constant up to rounding
CYCLE_DAYS = 365.25
BFI_BLOCK_DAYS = 5  # days of one block of the Wallingford filter
BFI_TURNING_FACTOR = 0.9  # a block minimum is a turning point under its neighbours by this


# %% options
class MetricNumbers(Numbers):
    """[calibration.targets.<name>.scoring] the numbers a metric reads beside the two series.

    Each is a keyword argument of the metrics that read it, `Metric.reads` names them."""

    ties = (rises("shortest_daily_step", "longest_daily_step"),)

    log_floor_share: float = expert(
        0.01,
        ge=0.0,
        unit="-",
        description="nse_log: offset added before the logarithm, as a share of the median "
        "positive observation. A larger value gives low flows less weight.",
    )
    increment_days: Days = expert(
        10.0,
        gt=0.0,
        description="reservoir: days over which the change of the level is taken. A change from "
        "one day to the next is ruined by a shift of a few days.",
    )
    gap_samples: float = dev(
        1.5,
        ge=1.0,
        unit="time steps",
        description="nse_delta and reservoir: two values farther apart than this lie across a "
        "gap, and no change is taken between them.",
    )
    seasonal_share: float = expert(
        0.5,
        ge=0,
        le=1,
        unit="-",
        description="reservoir: weight of the seasonal score, the score of the changes of the "
        "level takes the rest.",
    )
    shortest_piece: int = expert(
        15,
        ge=3 * BFI_BLOCK_DAYS,
        unit="days",
        description="Baseflow index: a stretch of days shorter than this between two holes is "
        "left out. The filter needs three blocks of 5 days.",
    )
    shortest_daily_step: Days = dev(
        0.5,
        gt=0.0,
        description="Baseflow index: a series whose median spacing is below this is not read as "
        "daily.",
    )
    longest_daily_step: Days = dev(
        1.5,
        gt=0.0,
        description="Baseflow index: two values farther apart than this are not consecutive "
        "days. A series whose median spacing is above it is not read as daily.",
    )


# %% pairs of values
def align(sim, obs) -> tuple[np.ndarray, np.ndarray]:
    """Drop the entries where ``sim`` or ``obs`` is NaN, and return flat float arrays.

    Parameters
    ----------
    sim : array_like
        Simulated values.
    obs : array_like
        Observed values, of the same size.

    Returns
    -------
    s : np.ndarray
        Simulated values of the pairs without NaN, flat.
    o : np.ndarray
        Observed values of these pairs, flat.

    Raises
    ------
    ValueError
        When the sizes differ.
    """
    s = np.asarray(sim, dtype=float).ravel()
    o = np.asarray(obs, dtype=float).ravel()
    if s.shape != o.shape:
        raise ValueError(f"shape mismatch: sim={s.shape} obs={o.shape}")
    mask = np.isfinite(s) & np.isfinite(o)
    return s[mask], o[mask]


def _no_spread(sum_of_squares: float, n: int, observed) -> bool:
    """Whether ``n`` deviations of ``observed`` summing to ``sum_of_squares`` are rounding.

    Parameters
    ----------
    sum_of_squares : float
        Sum of squared deviations.
    n : int
        Number of deviations.
    observed : array_like
        Series whose largest magnitude sets the rounding level.

    Returns
    -------
    bool
        True when the spread is only rounding.
    """
    values = np.asarray(observed, dtype=float).ravel()
    values = values[np.isfinite(values)]
    magnitude = float(np.max(np.abs(values))) if values.size else 0.0
    return sum_of_squares <= n * (SPREAD_FLOOR * magnitude) ** 2


# %% efficiencies
def nse(sim, obs) -> float:
    """Nash-Sutcliffe efficiency (Nash and Sutcliffe, 1970).

    ``NSE = 1 - sum((sim - obs)^2) / sum((obs - mean(obs))^2)``, so 1 is a perfect
    simulation and 0 the observed mean. NaN when the observations have no spread beyond
    rounding (``SPREAD_FLOOR``).

    Parameters
    ----------
    sim : array_like
        Simulated values.
    obs : array_like
        Observed values.

    Returns
    -------
    float
        Efficiency, NaN without pairs or spread of the observations.
    """
    s, o = align(sim, obs)
    if s.size == 0:
        return float("nan")
    denom = float(np.sum((o - o.mean()) ** 2))
    if _no_spread(denom, o.size, o):
        return float("nan")
    return float(1.0 - float(np.sum((s - o) ** 2)) / denom)


def log_floor(observed, share: float = MetricNumbers().log_floor_share) -> float:
    """Offset added before the logarithm: ``max(1e-9, share * median(obs > 0))``.

    With no positive observation the median counts as 1.

    Parameters
    ----------
    observed : array_like
        Observed values.
    share : float, optional
        Share of the median positive observation.

    Returns
    -------
    float
        Offset, at least 1e-9.
    """
    values = np.asarray(observed, dtype=float).ravel()
    positives = values[np.isfinite(values) & (values > 0.0)]
    median = float(np.median(positives)) if positives.size else 1.0
    return max(1e-9, share * median)


def clip_negatives(sim, obs) -> tuple[np.ndarray, np.ndarray, int]:
    """Clip the negative values of both series to zero and count them.

    A discharge rebuilt below a dam can hold a few negative values that a logarithm
    cannot take. The count lets a caller report them, because a clipping that passes
    unnoticed hides a sign error. NaN entries are not counted.

    Parameters
    ----------
    sim : array_like
        Simulated values. Set in `scoring.nse_log`.
    obs : array_like
        Observed values. Set in `scoring.nse_log`.

    Returns
    -------
    sim : np.ndarray
        Simulated values with negatives set to zero.
    obs : np.ndarray
        Observed values with negatives set to zero.
    n_clipped : int
        Number of values clipped.
    """
    s = np.asarray(sim, dtype=float)
    o = np.asarray(obs, dtype=float)
    n_clipped = int(np.count_nonzero(s < 0.0) + np.count_nonzero(o < 0.0))
    if n_clipped == 0:
        return s, o, 0
    return np.clip(s, 0.0, None), np.clip(o, 0.0, None), n_clipped


def nse_log(
    sim,
    obs,
    *,
    eps: float | None = None,
    log_floor_share: float = MetricNumbers().log_floor_share,
) -> float:
    """``nse`` on the logarithms, ``nse(log(sim + eps), log(obs + eps))``.

    Negatives are clipped to zero first, so low flows weigh like peaks. Without
    ``eps`` the offset is ``log_floor`` of the clipped observations, with ``log_floor_share``.

    Parameters
    ----------
    sim : array_like
        Simulated values.
    obs : array_like
        Observed values.
    eps : float | None, optional
        Offset added before the logarithm, None for `log_floor` of the observations.
    log_floor_share : float, optional
        Share of the median positive observation used by that offset.

    Returns
    -------
    float
        Efficiency on the logarithms, NaN without pairs.
    """
    s, o = align(sim, obs)
    if s.size == 0:
        return float("nan")
    s, o, _ = clip_negatives(s, o)
    if eps is None:
        eps = log_floor(o, log_floor_share)
    return nse(np.log(s + eps), np.log(o + eps))


# %% KGE and its terms
def kge(sim, obs) -> dict[str, float]:
    """Kling-Gupta efficiency, 2009 form (Gupta et al. 2009), and its parts.

    ``KGE = 1 - sqrt((r - 1)^2 + (alpha - 1)^2 + (beta - 1)^2)`` with ``r`` the Pearson
    correlation of the pair, ``alpha = std(sim) / std(obs)`` the variability ratio and
    ``beta = sum(sim) / sum(obs)`` the bias ratio. NaN with a warning when a division
    is undefined.

    Parameters
    ----------
    sim : array_like
        Simulated values.
    obs : array_like
        Observed values.

    Returns
    -------
    dict[str, float]
        Score `kge` and its parts `r`, `alpha` and `beta`, all NaN when undefined.
    """
    s, o = align(sim, obs)
    nan = float("nan")
    reason = None
    if s.size < 2:
        reason = "fewer than 2 paired samples"
    else:
        ss_o = float(np.sum((o - o.mean()) ** 2))
        ss_s = float(np.sum((s - s.mean()) ** 2))
        sum_o = float(np.sum(o))
        if _no_spread(ss_o, o.size, o):
            reason = "the observations are constant, so alpha divides by zero"
        elif sum_o == 0:
            reason = "the observations sum to zero, so beta divides by zero"
        elif _no_spread(ss_s, s.size, s):
            reason = "the simulation is constant, so r is undefined"
    if reason is not None:
        warn(f"kge is NaN: {reason}.")
        return {"kge": nan, "r": nan, "alpha": nan, "beta": nan}
    std_o = float(np.std(o, ddof=0))
    r = float(np.corrcoef(s, o)[0, 1])
    alpha = float(np.std(s, ddof=0) / std_o)
    beta = float(np.sum(s) / sum_o)
    score = float(1.0 - np.sqrt((r - 1) ** 2 + (alpha - 1) ** 2 + (beta - 1) ** 2))
    return {"kge": score, "r": r, "alpha": alpha, "beta": beta}


def kge_score(sim, obs) -> float:
    """The KGE alone.

    Parameters
    ----------
    sim : array_like
        Simulated values.
    obs : array_like
        Observed values.

    Returns
    -------
    float
        KGE.
    """
    return float(kge(sim, obs)["kge"])


def kge_r(sim, obs) -> float:
    """Correlation term of the KGE: tells timing.

    Parameters
    ----------
    sim : array_like
        Simulated values.
    obs : array_like
        Observed values.

    Returns
    -------
    float
        Correlation term.
    """
    return float(kge(sim, obs)["r"])


def kge_alpha(sim, obs) -> float:
    """Variability term of the KGE, the ratio of standard deviations: tells amplitude.

    Parameters
    ----------
    sim : array_like
        Simulated values.
    obs : array_like
        Observed values.

    Returns
    -------
    float
        Variability ratio.
    """
    return float(kge(sim, obs)["alpha"])


def kge_beta(sim, obs) -> float:
    """Bias term of the KGE, the ratio of sums: tells volume.

    Parameters
    ----------
    sim : array_like
        Simulated values.
    obs : array_like
        Observed values.

    Returns
    -------
    float
        Bias ratio.
    """
    return float(kge(sim, obs)["beta"])


# %% errors
def rmse(sim, obs) -> float:
    """Root-mean-square error, ``RMSE = sqrt(mean((sim - obs)^2))``.

    Parameters
    ----------
    sim : array_like
        Simulated values.
    obs : array_like
        Observed values.

    Returns
    -------
    float
        Error in the unit of the series, NaN without pairs.
    """
    s, o = align(sim, obs)
    if s.size == 0:
        return float("nan")
    return float(np.sqrt(np.mean((s - o) ** 2)))


def mae(sim, obs) -> float:
    """Mean absolute error, ``MAE = mean(|sim - obs|)``.

    Parameters
    ----------
    sim : array_like
        Simulated values.
    obs : array_like
        Observed values.

    Returns
    -------
    float
        Error in the unit of the series, NaN without pairs.
    """
    s, o = align(sim, obs)
    if s.size == 0:
        return float("nan")
    return float(np.mean(np.abs(s - o)))


def bias(sim, obs) -> float:
    """Mean signed error, ``bias = mean(sim - obs)``, positive when sim overestimates.

    Parameters
    ----------
    sim : array_like
        Simulated values.
    obs : array_like
        Observed values.

    Returns
    -------
    float
        Mean of sim minus obs, in the unit of the series, NaN without pairs.
    """
    s, o = align(sim, obs)
    if s.size == 0:
        return float("nan")
    return float(np.mean(s - o))


def pbias(sim, obs) -> float:
    """Percent bias, ``PBIAS = 100 * sum(sim - obs) / sum(obs)``, signed like ``bias``.

    Parameters
    ----------
    sim : array_like
        Simulated values.
    obs : array_like
        Observed values.

    Returns
    -------
    float
        Bias in percent, NaN without pairs or when the observations sum to zero.
    """
    s, o = align(sim, obs)
    if s.size == 0:
        return float("nan")
    denom = float(np.sum(o))
    if denom == 0:
        return float("nan")
    return float(100.0 * float(np.sum(s - o)) / denom)


def correlation(sim, obs) -> float:
    """Pearson correlation ``r`` of the pair, NaN for fewer than two pairs or a constant series.

    Parameters
    ----------
    sim : array_like
        Simulated values.
    obs : array_like
        Observed values.

    Returns
    -------
    float
        Coefficient r.
    """
    s, o = align(sim, obs)
    if s.size < 2:
        return float("nan")
    if _no_spread(float(np.sum((s - s.mean()) ** 2)), s.size, s) or _no_spread(
        float(np.sum((o - o.mean()) ** 2)), o.size, o
    ):
        return float("nan")
    return float(np.corrcoef(s, o)[0, 1])


# %% increments and seasons
def _align_on_time(sim, obs, times) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Drop the NaN pairs and their positions in time (in samples of the series).

    ``times`` None reads the vector as a regular series, so a NaN left in place
    stays a gap.

    Parameters
    ----------
    sim : array_like
        Simulated values. Set in `scoring._increments` or `scoring.nse_seasonal_samples`.
    obs : array_like
        Observed values. Set in `scoring._increments` or `scoring.nse_seasonal_samples`.
    times : array_like | None
        Position of each sample in samples, None for a regular series. From
        `scoring.sample_positions`.

    Returns
    -------
    s : np.ndarray
        Simulated values of the finite pairs.
    o : np.ndarray
        Observed values of the finite pairs.
    t : np.ndarray
        Their positions.

    Raises
    ------
    ValueError
        When the sizes differ.
    """
    s = np.asarray(sim, dtype=float).ravel()
    o = np.asarray(obs, dtype=float).ravel()
    if s.shape != o.shape:
        raise ValueError(f"shape mismatch: sim={s.shape} obs={o.shape}")
    t = np.arange(s.size, dtype=float) if times is None else np.asarray(times, dtype=float).ravel()
    if t.shape != s.shape:
        raise ValueError(f"shape mismatch: times={t.shape} sim={s.shape}")
    mask = np.isfinite(s) & np.isfinite(o) & np.isfinite(t)
    return s[mask], o[mask], t[mask]


def _increments(sim, obs, step: int, times, gap_samples: float) -> tuple[np.ndarray, np.ndarray]:
    """Increments over ``step`` samples, ``x[i + step] - x[i]``, never across a gap.

    ``step`` is a tolerance, not a smoothing: a day-to-day increment is destroyed by a
    phase shift of two or three days even when the model fills and empties correctly.
    Each run of contiguous samples is differenced on its own, a run being cut where two
    samples lie more than ``gap_samples`` apart.

    Parameters
    ----------
    sim : array_like
        Simulated values.
    obs : array_like
        Observed values.
    step : int
        Number of samples between the two values of an increment, at least 1. From
        `scoring._increment_samples`.
    times : array_like | None
        Position of each sample in samples, None for a regular series. From
        `scoring.sample_positions`.
    gap_samples : float
        Spacing in samples above which a run of samples is cut.

    Returns
    -------
    d_sim : np.ndarray
        Simulated increments, empty with fewer than two.
    d_obs : np.ndarray
        Observed increments.
    """
    sim, obs, t = _align_on_time(sim, obs, times)
    step = max(1, int(step))
    spacing = np.diff(t)
    breaks = np.flatnonzero((spacing <= 0.0) | (spacing > gap_samples)) + 1
    d_sim: list[np.ndarray] = []
    d_obs: list[np.ndarray] = []
    for s_run, o_run in zip(np.split(sim, breaks), np.split(obs, breaks), strict=True):
        if s_run.size > step:
            d_sim.append(s_run[step:] - s_run[:-step])
            d_obs.append(o_run[step:] - o_run[:-step])
    if sum(part.size for part in d_sim) < 2:
        return np.empty(0), np.empty(0)
    return np.concatenate(d_sim), np.concatenate(d_obs)


def nse_delta_samples(
    sim,
    obs,
    *,
    step: int = 1,
    times=None,
    gap_samples: float = MetricNumbers().gap_samples,
) -> float:
    """``nse`` on the increments ``d = x[i + step] - x[i]`` instead of on the level.

    A level is an integral and hides compensating flux errors, which its increments
    show. Use it beside a level metric: it is blind to the absolute stage.

    Parameters
    ----------
    sim : array_like
        Simulated values.
    obs : array_like
        Observed values.
    step : int, optional
        Number of samples spanned by an increment. From `scoring._increment_samples`.
    times : array_like | None, optional
        Position of each sample in samples, None for a regular series. From
        `scoring.sample_positions`.
    gap_samples : float, optional
        Spacing in samples above which no increment is taken.

    Returns
    -------
    float
        Efficiency on the increments, NaN when undefined.
    """
    d_sim, d_obs = _increments(sim, obs, step, times, gap_samples)
    if d_sim.size == 0:
        return float("nan")
    denominator = float(np.sum((d_obs - d_obs.mean()) ** 2))
    if _no_spread(denominator, d_obs.size, obs):
        return float("nan")
    return float(1.0 - np.sum((d_sim - d_obs) ** 2) / denominator)


def nse_seasonal_samples(sim, obs, *, period: float = 365, times=None) -> float:
    """Efficiency against the seasonal cycle of the observations instead of their mean.

    The cycle is a least-squares fit of the annual and semi-annual harmonics, so cutting
    a warm-up that is not a whole number of years leaves the benchmark in phase.
    ``period`` is the cycle length in samples. Two cycles are needed, else NaN.

    Parameters
    ----------
    sim : array_like
        Simulated values.
    obs : array_like
        Observed values.
    period : float, optional
        Length of the cycle, in samples. From `scoring._cycle_samples`.
    times : array_like | None, optional
        Position of each sample in samples, None for a regular series. From
        `scoring.sample_positions`.

    Returns
    -------
    float
        Efficiency against the cycle, NaN when undefined or with less than two cycles.
    """
    sim, obs, t = _align_on_time(sim, obs, times)
    if sim.size == 0:
        return float("nan")
    if sim.size < 2 * int(period):
        warn(
            f"nse_seasonal is NaN: it fits two harmonics and needs two cycles, "
            f"{2 * int(period)} samples, and the series holds {sim.size}.",
        )
        return float("nan")
    angle = 2.0 * np.pi * (t - t[0]) / float(period)
    design = np.column_stack(
        [
            np.ones_like(angle),
            np.cos(angle),
            np.sin(angle),
            np.cos(2.0 * angle),
            np.sin(2.0 * angle),
        ]
    )
    coefficients, *_ = np.linalg.lstsq(design, obs, rcond=None)
    benchmark = design @ coefficients
    denominator = float(np.sum((obs - benchmark) ** 2))
    if _no_spread(denominator, obs.size, obs):
        return float("nan")
    return float(1.0 - np.sum((sim - obs) ** 2) / denominator)


def sample_positions(times_days, sample_days: float | None) -> np.ndarray | None:
    """The date of each sample counted in steps of the series, or None.

    ``sample_days`` unset is the median positive spacing of the dates.

    Parameters
    ----------
    times_days : array_like | None
        Date of each sample, in days.
    sample_days : float | None
        Sample spacing in days, None for the median positive spacing of the dates.

    Returns
    -------
    np.ndarray | None
        Position of each sample in samples from the first date, None without dates or spacing.
    """
    if times_days is None:
        return None
    days = np.asarray(times_days, dtype=float).ravel()
    if sample_days is None:
        spacing = np.diff(days)
        spacing = spacing[spacing > 0.0]
        if spacing.size == 0:
            return None
        sample_days = float(np.median(spacing))
    return (days - np.nanmin(days)) / float(sample_days) if days.size else days


def _cycle_samples(sample_days: float | None) -> float:
    """Samples in one seasonal cycle. Without dates, the series is taken as daily.

    Parameters
    ----------
    sample_days : float | None
        Sample spacing in days, None for a daily series.

    Returns
    -------
    float
        Number of samples in one year.
    """
    return 365.0 if sample_days is None else CYCLE_DAYS / float(sample_days)


def _increment_samples(sample_days: float | None, increment_days: float) -> int:
    """Samples in the increment window of the reservoir score.

    Parameters
    ----------
    sample_days : float | None
        Sample spacing in days, None for a daily series.
    increment_days : float
        Length of the increment window, in days.

    Returns
    -------
    int
        Number of samples in the window, at least 1 when the spacing is known.
    """
    if sample_days is None:
        return int(increment_days)
    return max(1, round(increment_days / float(sample_days)))


def nse_seasonal(sim, obs, *, sample_days: float | None = None, times_days: Any = None) -> float:
    """``nse_seasonal_samples`` with a cycle of one year of the series' own samples.

    Parameters
    ----------
    sim : array_like
        Simulated values.
    obs : array_like
        Observed values.
    sample_days : float | None, optional
        Sample spacing in days, None for a daily series.
    times_days : Any, optional
        Date of each sample in days, None for a regular series.

    Returns
    -------
    float
        Efficiency against the seasonal cycle.
    """
    return nse_seasonal_samples(
        sim,
        obs,
        period=_cycle_samples(sample_days),
        times=sample_positions(times_days, sample_days),
    )


def nse_delta(
    sim,
    obs,
    *,
    sample_days: float | None = None,
    times_days: Any = None,
    gap_samples: float = MetricNumbers().gap_samples,
) -> float:
    """``nse_delta_samples`` from one sample to the next, never across a gap of the dates.

    Parameters
    ----------
    sim : array_like
        Simulated values.
    obs : array_like
        Observed values.
    sample_days : float | None, optional
        Sample spacing in days, None for the median spacing of the dates.
    times_days : Any, optional
        Date of each sample in days, None for a regular series.
    gap_samples : float, optional
        Spacing in samples above which no increment is taken.

    Returns
    -------
    float
        Efficiency on the increments.
    """
    positions = sample_positions(times_days, sample_days)
    return nse_delta_samples(sim, obs, times=positions, gap_samples=gap_samples)


# %% water levels
def reservoir(
    sim,
    obs,
    *,
    sample_days: float | None = None,
    times_days: Any = None,
    increment_days: float = MetricNumbers().increment_days,
    gap_samples: float = MetricNumbers().gap_samples,
    seasonal_share: float = MetricNumbers().seasonal_share,
) -> float:
    """Half seasonal efficiency on the level, half efficiency on its increments.

    Built for an impounded level, where the plain NSE is beaten by the seasonal cycle
    and compensating flux errors cancel in the level. ``seasonal_share`` weighs the first.
    The increments span ``increment_days``, or one sample on a coarser series.

    Parameters
    ----------
    sim : array_like
        Simulated values.
    obs : array_like
        Observed values.
    sample_days : float | None, optional
        Sample spacing in days, None for a daily series.
    times_days : Any, optional
        Date of each sample in days, None for a regular series.
    increment_days : float, optional
        Days spanned by an increment.
    gap_samples : float, optional
        Spacing in samples above which no increment is taken.
    seasonal_share : float, optional
        Weight of the seasonal score in [0, 1], the rest going to the increments.

    Returns
    -------
    float
        Score, NaN when one of its two parts is.
    """
    positions = sample_positions(times_days, sample_days)
    seasonal = nse_seasonal_samples(sim, obs, period=_cycle_samples(sample_days), times=positions)
    increments = nse_delta_samples(
        sim,
        obs,
        step=_increment_samples(sample_days, increment_days),
        times=positions,
        gap_samples=gap_samples,
    )
    if not np.isfinite(seasonal) or not np.isfinite(increments):
        return float("nan")
    return seasonal_share * float(seasonal) + (1.0 - seasonal_share) * float(increments)


# %% baseflow
def wallingford(discharge) -> np.ndarray:
    """Baseflow by the smoothed minima of blocks of 5 days, the Wallingford filter.

    The minimum of a block is a turning point when 0.9 times it stays below the minima
    of the blocks on each side (Gustard et al. 1992). The baseflow is the straight line
    between turning points, never above the discharge, and NaN outside the first and
    the last one.

    Parameters
    ----------
    discharge : array_like
        Daily discharge series.

    Returns
    -------
    np.ndarray
        Baseflow of each value, NaN outside the first and last turning points.
    """
    q = np.asarray(discharge, dtype=np.float64)
    n_blocks = q.size // BFI_BLOCK_DAYS
    if n_blocks < 3:
        return np.full(q.size, np.nan)
    blocks = q[: n_blocks * BFI_BLOCK_DAYS].reshape(n_blocks, BFI_BLOCK_DAYS)
    minima = blocks.min(axis=1)
    where = np.arange(n_blocks) * BFI_BLOCK_DAYS + blocks.argmin(axis=1)
    turning = [
        b
        for b in range(1, n_blocks - 1)
        if BFI_TURNING_FACTOR * minima[b] <= minima[b - 1]
        and BFI_TURNING_FACTOR * minima[b] <= minima[b + 1]
    ]
    baseflow = np.full(q.size, np.nan)
    if len(turning) < 2:
        return baseflow
    days = where[turning]
    span = np.arange(days[0], days[-1] + 1)
    baseflow[span] = np.minimum(q[span], np.interp(span, days, minima[turning]))
    return baseflow


def _pieces(times_days: np.ndarray, shortest: int, longest_step: float) -> list[slice]:
    """Stretches of consecutive days, cut where a day is missing.

    Parameters
    ----------
    times_days : np.ndarray
        Date of each sample, in days. Set in `scoring.baseflow_indices`.
    shortest : int
        Smallest number of samples a stretch must hold.
    longest_step : float
        Spacing in days above which a stretch is cut.

    Returns
    -------
    list[slice]
        One slice per kept stretch.
    """
    cuts = np.flatnonzero(np.diff(times_days) > longest_step) + 1
    bounds = np.concatenate([[0], cuts, [times_days.size]])
    return [slice(a, b) for a, b in zip(bounds[:-1], bounds[1:], strict=True) if b - a >= shortest]


def baseflow_indices(
    sim,
    obs,
    *,
    times_days=None,
    shortest_piece: int = MetricNumbers().shortest_piece,
    shortest_daily_step: float = MetricNumbers().shortest_daily_step,
    longest_daily_step: float = MetricNumbers().longest_daily_step,
) -> tuple[float, float]:
    """The baseflow index of ``sim`` and of ``obs`` on the same days, NaN unless daily.

    The index is ``sum(baseflow) / sum(discharge)`` over the days where both baselines
    exist. Both series are filtered on the same days, cut at the gaps, and each index
    sums only those days. ``times_days`` unset means consecutive days.

    Parameters
    ----------
    sim : array_like
        Simulated discharge.
    obs : array_like
        Observed discharge.
    times_days : array_like | None, optional
        Date of each sample in days, None for consecutive days. From `scoring._days_of`.
    shortest_piece : int, optional
        Shortest stretch kept, in days.
    shortest_daily_step : float, optional
        Smallest median spacing read as daily, in days.
    longest_daily_step : float, optional
        Largest spacing read as consecutive days, in days.

    Returns
    -------
    sim : float
        Baseflow index of the simulation, NaN unless daily.
    obs : float
        Baseflow index of the observations, NaN unless daily.
    """
    s = np.asarray(sim, dtype=np.float64).ravel()
    o = np.asarray(obs, dtype=np.float64).ravel()
    days = (
        np.arange(s.size, dtype=np.float64)
        if times_days is None
        else np.asarray(times_days, dtype=np.float64).ravel()
    )
    keep = np.isfinite(s) & np.isfinite(o) & np.isfinite(days)
    s, o, days = s[keep], o[keep], days[keep]
    if s.size < shortest_piece:
        return float("nan"), float("nan")
    step = float(np.median(np.diff(days)))
    if not shortest_daily_step <= step <= longest_daily_step:
        return float("nan"), float("nan")
    sums = np.zeros(4)
    for piece in _pieces(days, shortest_piece, longest_daily_step):
        base_sim, base_obs = wallingford(s[piece]), wallingford(o[piece])
        both = np.isfinite(base_sim) & np.isfinite(base_obs)
        sums += (
            base_sim[both].sum(),
            s[piece][both].sum(),
            base_obs[both].sum(),
            o[piece][both].sum(),
        )
    if sums[1] <= 0.0 or sums[3] <= 0.0:
        return float("nan"), float("nan")
    return float(sums[0] / sums[1]), float(sums[2] / sums[3])


def _days_of(sim, sample_days: float | None, times_days: Any) -> Any:
    """The dates of the samples, evenly spaced by ``sample_days`` when only that is known.

    Parameters
    ----------
    sim : array_like
        Series whose size is taken.
    sample_days : float | None
        Sample spacing in days, None when unknown.
    times_days : Any
        Date of each sample in days, None when unknown.

    Returns
    -------
    Any
        `times_days`, or dates spaced by `sample_days` when only that is known.
    """
    if times_days is None and sample_days is not None:
        return np.arange(np.asarray(sim).size, dtype=float) * float(sample_days)
    return times_days


def bfi_gap(
    sim,
    obs,
    *,
    sample_days: float | None = None,
    times_days: Any = None,
    shortest_piece: int = MetricNumbers().shortest_piece,
    shortest_daily_step: float = MetricNumbers().shortest_daily_step,
    longest_daily_step: float = MetricNumbers().longest_daily_step,
) -> float:
    """Simulated minus observed baseflow index; positive when the stream leans on its aquifer.

    Blind to volume and timing, so it qualifies a fit and never replaces one. NaN unless
    the series is daily.

    Parameters
    ----------
    sim : array_like
        Simulated discharge.
    obs : array_like
        Observed discharge.
    sample_days : float | None, optional
        Sample spacing in days, used when `times_days` is None.
    times_days : Any, optional
        Date of each sample in days.
    shortest_piece : int, optional
        Shortest stretch kept, in days.
    shortest_daily_step : float, optional
        Smallest median spacing read as daily, in days.
    longest_daily_step : float, optional
        Largest spacing read as consecutive days, in days.

    Returns
    -------
    float
        Simulated minus observed index.
    """
    simulated, observed = baseflow_indices(
        sim,
        obs,
        times_days=_days_of(sim, sample_days, times_days),
        shortest_piece=shortest_piece,
        shortest_daily_step=shortest_daily_step,
        longest_daily_step=longest_daily_step,
    )
    return float(simulated - observed)


def bfi_error(sim, obs, **keywords: Any) -> float:
    """The absolute value of ``bfi_gap``, a cost a calibration can minimize, same keywords.

    Parameters
    ----------
    sim : array_like
        Simulated discharge.
    obs : array_like
        Observed discharge.
    **keywords : Any
        Keyword arguments of `scoring.bfi_gap`.

    Returns
    -------
    float
        Absolute value of the gap.
    """
    return float(abs(bfi_gap(sim, obs, **keywords)))


# %% distances between networks
def distance_pairs(values) -> list[tuple[float, float]]:
    """The ``(D_so, D_os)`` pairs of a network output, one per bound, in order.

    Parameters
    ----------
    values : array_like
        Distances D_so and D_os, two per bound.

    Returns
    -------
    list[tuple[float, float]]
        One (D_so, D_os) pair per bound.

    Raises
    ------
    ValueError
        When the number of values is zero or odd.
    """
    flat = np.asarray(values, dtype=float).ravel()
    if flat.size == 0 or flat.size % 2:
        raise ValueError(
            "a distance metric scores (D_so, D_os) pairs, one per bound a network output "
            f"scores; got {flat.size} value(s)."
        )
    return [(float(flat[i]), float(flat[i + 1])) for i in range(0, flat.size, 2)]


def distance_gap(values, obs=None) -> float:
    """``sum |D_so - D_os|`` over the bounds, the cost a root search drives to zero.

    It takes no observations: both distances are simulated. With two bounds the pairs
    are already weighted, so the sum is the weighted cost.

    Parameters
    ----------
    values : array_like
        Distances D_so and D_os, two per bound.
    obs : object, optional
        Ignored.

    Returns
    -------
    float
        Sum of the absolute differences.
    """
    del obs
    return float(sum(abs(d_so - d_os) for d_so, d_os in distance_pairs(values)))


def distance_mean(values, obs=None) -> float:
    """``sum (D_so + D_os) / 2`` over the bounds. NaN when a bound has no network.

    A bound with no simulated network has a negative ``D_so``, which no measured
    distance is. Summed, it would rank the empty network below every real one.

    Parameters
    ----------
    values : array_like
        Distances D_so and D_os, two per bound.
    obs : object, optional
        Ignored.

    Returns
    -------
    float
        Sum of the pair means, NaN when a D_so is negative.
    """
    del obs
    pairs = distance_pairs(values)
    if any(d_so < 0.0 for d_so, _ in pairs):
        return float("nan")
    return float(sum(0.5 * (d_so + d_os) for d_so, d_os in pairs))


# %% margins
_NUMBER = r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?"
_SHARE = re.compile(rf"^({_NUMBER})\s*%$")
_LENGTH = re.compile(rf"^({_NUMBER})\s*([A-Za-z]+)$")
NEEDS_A_UNIT = "write '5%' or '25 m', a share of the best cost or a length"


@dataclass(frozen=True)
class CostMargin:
    """A margin a cost may sit from the best: a fraction of it, or a length in meters.

    Parameters
    ----------
    kind : Literal['relative', 'absolute']
        "relative" for a fraction of the best cost, "absolute" for a length.
    value : float
        Fraction, or length in m.
    """

    kind: Literal["relative", "absolute"]
    value: float


def parse_cost_margin(value: object, *, label: str = "cost_margin") -> CostMargin:
    """Read ``"5%"`` as a fraction 0.05 of the best cost, and ``"75 m"`` as meters.

    A bare number is refused: it does not say which of the two it is.

    Parameters
    ----------
    value : object
        Text such as "5%" or "75 m". From `ZoomOptions.margin`.
    label : str, optional
        Name of the key, quoted in errors.

    Returns
    -------
    CostMargin
        Margin read.

    Raises
    ------
    ValueError
        When the value has no unit, is not a share or a length, or is not positive.
    """
    if not isinstance(value, str):
        raise ValueError(f"{label} = {value!r} has no unit: {NEEDS_A_UNIT}.")
    text = value.strip()
    share = _SHARE.match(text)
    if share is not None:
        return CostMargin("relative", _positive(float(share.group(1)) / 100.0, text, label))
    length = _LENGTH.match(text)
    if length is not None:
        from hydromodpy.units import to_si  # a kernel of the same layer, read when needed

        try:
            metres = float(to_si(float(length.group(1)), length.group(2), "length"))
        except ValueError as exc:
            raise ValueError(f"{label} = {value!r}: {exc}") from None
        return CostMargin("absolute", _positive(metres, text, label))
    if re.fullmatch(_NUMBER, text):
        raise ValueError(f"{label} = {value!r} has no unit: {NEEDS_A_UNIT}.")
    raise ValueError(f"{label} = {value!r} is not a share or a length: {NEEDS_A_UNIT}.")


def _positive(number: float, text: str, label: str) -> float:
    """Refuse a margin that is not strictly positive.

    Parameters
    ----------
    number : float
        Margin read from the text. From `units.to_si` or set in `scoring.parse_cost_margin`.
    text : str
        Text as written. Set in `scoring.parse_cost_margin`.
    label : str
        Name of the key, quoted in errors.

    Returns
    -------
    float
        The number itself.

    Raises
    ------
    ValueError
        When the number is not finite and positive.
    """
    if not math.isfinite(number) or number <= 0.0:
        raise ValueError(f"{label} = {text!r} must be strictly positive: {NEEDS_A_UNIT}.")
    return number


# %% reading a metric by name
Best = Literal["max", "min", "zero", "one"]  # zero: signed biases, one: KGE ratios
ANY_SERIES = ("discharge", "head", "stage")  # the series kinds a metric on a plain pair reads


@dataclass(frozen=True)
class Metric:
    """One metric row. ``fn(sim, obs)`` scores a pair.

    Parameters
    ----------
    fn : Callable[..., float]
        Function that scores a pair.
    best : Best
        Direction of the metric: "max", "min", "zero" or "one".
    series : tuple[str, ...]
        Kinds of series it reads.
    doc : str
        Description in words.
    trial : bool, optional
        Whether a calibration trial is scored with it.
    run : bool, optional
        Whether a sealed run is scored with it.
    run_rank : int, optional
        Order among the run metrics, headline first.
    network : bool, optional
        Whether it takes the distances (D_so, D_os, ...) and no observations.
    dated : bool, optional
        Whether it also takes `sample_days` and `times_days`.
    clips_negatives : bool, optional
        Whether it clips negative values.
    dimensionless : bool, optional
        Whether the score has no unit.
    consecutive : bool, optional
        Whether it needs consecutive days.
    reads : tuple[str, ...], optional
        Keys of `MetricNumbers` that `fn` takes as keyword arguments.
    """

    fn: Callable[..., float]
    best: Best
    series: tuple[str, ...]
    doc: str
    trial: bool = False
    run: bool = False
    run_rank: int = 0
    network: bool = False
    dated: bool = False
    clips_negatives: bool = False
    dimensionless: bool = False
    consecutive: bool = False
    reads: tuple[str, ...] = ()


def _metric(fn, best, doc, **options) -> Metric:
    """Build one row of `METRICS`.

    Parameters
    ----------
    fn : Callable
        Function that scores a pair.
    best : Best
        Direction of the metric.
    doc : str
        Description in words.
    **options : object
        Other fields of `Metric`. `series` defaults to `ANY_SERIES`.

    Returns
    -------
    Metric
        Metric row.
    """
    return Metric(fn, best, options.pop("series", ANY_SERIES), doc, **options)


def metric_best(name: str) -> Best:
    """The direction of a metric, refusing a name that has none with the list.

    Parameters
    ----------
    name : str
        Name of a metric.

    Returns
    -------
    Best
        Its direction.

    Raises
    ------
    ValueError
        When the name is unknown.
    """
    key = str(name).strip().lower()
    metric = METRICS.get(key)
    if metric is None:
        raise ValueError(
            f"Metric '{name}' has no declared direction, so best and worst are undefined "
            f"for it. Metrics with a direction: {', '.join(sorted(METRICS))}."
        )
    return metric.best


def cost_of(name: str, score: float) -> float:
    """The cost a search minimizes: one minus the score of a ``max`` metric, else the score.

    A metric best at a target (``zero`` or ``one``) has no cost as it stands.

    Parameters
    ----------
    name : str
        Name of a metric best at "max" or "min".
    score : float
        Score of the metric.

    Returns
    -------
    float
        Cost a search minimizes.
    """
    return 1.0 - score if _flips(name) else score


def outside_metric(name: str) -> Callable[[np.ndarray, np.ndarray], float]:
    """The function of a metric written ``module:function``: it gives the cost of (sim, obs).

    Parameters
    ----------
    name : str
        Metric written as `module:function`.

    Returns
    -------
    Callable[[np.ndarray, np.ndarray], float]
        That function, which gives the cost of (sim, obs).

    Raises
    ------
    ValueError
        When it cannot be imported or is no function.
    """
    module, _, function = name.partition(":")
    try:
        found = getattr(importlib.import_module(module), function)
    except (ImportError, AttributeError) as error:
        raise ValueError(
            f"no metric {name!r} ({error}): write module:function, with the folder of the module "
            "in PYTHONPATH"
        ) from None
    if not callable(found):
        raise ValueError(f"the metric {name!r} is no function")
    return found


def source_of_metric(name: str) -> str | None:
    """The SHA-256 of the file of a metric written ``module:function``, None for one of METRICS.

    Its name stays when its body changes, and a score depends on the body.

    Parameters
    ----------
    name : str
        Name of a metric. Set in `pipeline.calibrate._asked` or `pipeline.trial.prepare_case`.

    Returns
    -------
    str | None
        SHA-256 of the file of an outside metric, None for a metric of `METRICS`.
    """
    if ":" not in name:
        return None
    file = inspect.getsourcefile(sys.modules[outside_metric(name).__module__])
    return None if file is None else sha256_file(file)


def _flips(name: str) -> bool:
    """Tell whether the cost of a metric is one minus its score.

    Parameters
    ----------
    name : str
        Name of a metric.

    Returns
    -------
    bool
        True for a "max" metric.

    Raises
    ------
    ValueError
        When the metric is best at 0 or 1.
    """
    best = metric_best(name)
    if best in ("zero", "one"):
        raise ValueError(
            f"Metric '{name}' is best at {0 if best == 'zero' else 1}, not at one end "
            "of its range: it has no cost to minimise."
        )
    return best == "max"


def compute(
    name: str,
    sim,
    obs=None,
    *,
    sample_days: float | None = None,
    times_days: Any = None,
    numbers: MetricNumbers = MetricNumbers(),
) -> float:
    """Compute the raw score of a metric.

    The dates and the numbers reach only the metrics that read them.

    Parameters
    ----------
    name : str
        Name in `METRICS`.
    sim : array_like
        Simulated values, or distances for a network metric. From `Pairs.simulated` or set in
        `calibration.uncertainty._total_cost`.
    obs : array_like | None, optional
        Observed values, None for a network metric. From `Pairs.observed` or set in
        `calibration.uncertainty._total_cost`.
    sample_days : float | None, optional
        Sample spacing in days, None when unknown.
    times_days : Any, optional
        Date of each sample in days, None when unknown.
    numbers : MetricNumbers, optional
        Numbers the metrics read beside the two series.

    Returns
    -------
    float
        Score.
    """
    metric = METRICS[name]
    keywords = {key: getattr(numbers, key) for key in metric.reads}
    if metric.dated:
        keywords |= {"sample_days": sample_days, "times_days": times_days}
    return float(metric.fn(sim, obs, **keywords))


# %% registry
_DELTA = ("gap_samples",)
_BFI = ("shortest_piece", "shortest_daily_step", "longest_daily_step")
# Row order is the table order of the registry, headline metrics first.
# fmt: off
METRICS: dict[str, Metric] = {
    "rmse": _metric(rmse, "min", "Root-mean-square error; penalizes large misfits most.",
                    trial=True, run=True, run_rank=2),
    "nse": _metric(nse, "max", "Nash-Sutcliffe efficiency against the observed mean.",
                   trial=True, run=True, run_rank=0, dimensionless=True),
    "kge": _metric(kge_score, "max", "Kling-Gupta efficiency, 2009 form.",
                   trial=True, run=True, run_rank=1, dimensionless=True),
    "mae": _metric(mae, "min", "Mean absolute error; less sensitive to outliers than RMSE.",
                   trial=True, run=True, run_rank=4),
    "nse_log": _metric(nse_log, "max", "NSE on logarithms; weights low flows like peaks.",
                       trial=True, run=True, run_rank=3, clips_negatives=True, dimensionless=True,
                       reads=("log_floor_share",)),
    "nse_delta": _metric(nse_delta, "max", "NSE on the increments, where a level hides flux errors.",
                         trial=True, dated=True, dimensionless=True, reads=_DELTA),
    "nse_seasonal": _metric(nse_seasonal, "max", "NSE against the seasonal cycle, not the mean.",
                            trial=True, dated=True, dimensionless=True),
    "reservoir": _metric(reservoir, "max", "Half nse_seasonal plus half nse_delta, for a lake level.",
                         trial=True, dated=True, dimensionless=True,
                         reads=("increment_days", "gap_samples", "seasonal_share")),
    "distance_gap": _metric(distance_gap, "min", "Simulated against mapped streams, zero at the crossing.",
                            series=("network",), trial=True, network=True),
    "distance_mean": _metric(distance_mean, "min", "Mean offset of simulated and mapped streams.",
                             series=("network",), trial=True, network=True),
    "bias": _metric(bias, "zero", "Mean of simulated minus observed.", run=True, run_rank=5),
    "pbias": _metric(pbias, "zero", "Sum of simulated minus observed, in percent of the observed sum.",
                     run=True, run_rank=6),
    "correlation": _metric(correlation, "max", "Pearson correlation of simulated and observed.",
                           run=True, run_rank=7),
    "kge_r": _metric(kge_r, "max", "Correlation term of the KGE: timing.", run=True, run_rank=8),
    "kge_alpha": _metric(kge_alpha, "one", "Variability term of the KGE: amplitude.",
                         run=True, run_rank=9),
    "kge_beta": _metric(kge_beta, "one", "Bias term of the KGE, ratio of sums: volume.",
                        run=True, run_rank=10),
    "bfi_error": _metric(bfi_error, "min", "Gap between baseflow indices (daily discharge).",
                         series=("discharge",), trial=True, dated=True, dimensionless=True,
                         consecutive=True, reads=_BFI),
    "bfi_gap": _metric(bfi_gap, "zero", "Simulated minus observed baseflow index (daily discharge).",
                       series=("discharge",), run=True, run_rank=11, dated=True, consecutive=True,
                       reads=_BFI),
}
# fmt: on
