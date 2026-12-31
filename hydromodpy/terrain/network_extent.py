"""Yearly intermittent extent masks of a simulated stream network (Abherve et al., 2023).

A mapped network separates permanent and intermittent reaches by flow duration, so a
transient simulation is scored through extent masks built over complete calendar years rather
than a single snapshot. Four pure steps on arrays:

1. Instantaneous flow (`flowing_cells`): a cell seeps when ``release_flux > threshold_m3_s``
   (m3/s, strictly). It flows when it lies in the downslope closure of seeping cells and, if
   a visible discharge floor ``Q_min`` (m3/s) or outlet share ``f * Q_outlet`` is set, when
   routed discharge reaches that floor.
2. Complete calendar years (`calendar_years`): each timestep belongs to the year of its
   midpoint; only years covered from 1 January to 31 December and inside the scoring window
   are kept.
3. Annual counts (`yearly_flow_counts`): timesteps flowed and seeped per complete year and
   per cell.
4. Extent masks (`extent_masks`): in a year of `n` steps, the maximal mask holds cells
   flowing at least `maximal_flowing_steps` steps and the minimal mask holds cells flowing at
   least `n - minimal_dry_steps` steps. Across `N` years, a climatological mask keeps cells
   meeting the rule in at least ``ceil(year_quorum * N)`` years.

Assumptions and units: naive datetime64 timestep bounds, fluxes in m3/s, durations in days,
static receiver graph (`DownslopeMetric`).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np

from hydromodpy.errors import TerrainError
from hydromodpy.terrain.network import SimulatedNetwork
from hydromodpy.terrain.routing import (
    DownslopeMetric,
    accumulate_on_downhill_graph,
    route_release_to_discharge,
)

# %% constants
Bound = Literal["minimal", "maximal"]

SECONDS_PER_DAY = 86_400.0
# NumPy represents datetime64[Y] integers relative to 1970.
UNIX_EPOCH_YEAR = 1970
# Guard ceil(q * n) against binary float overshoot such as 0.6 * 5 = 3.0000000000000004.
QUORUM_ROUNDING_TOL = 1.0e-9


# 1. Instantaneous flowing and seeping masks.


# %% flowing cells
@dataclass(frozen=True, slots=True)
class FlowingCells:
    """Seeping and flowing masks for one timestep or a stack (`seepage <= flowing`).

    Parameters
    ----------
    seepage : np.ndarray
        Mask of the cells that seep and flow, (n_cells,) or (time, n_cells).
    flowing : np.ndarray
        Mask of the flowing cells, same shape as `seepage`.
    """

    seepage: np.ndarray
    flowing: np.ndarray


def flowing_cells(
    release_flux: np.ndarray,
    *,
    threshold_m3_s: np.ndarray,
    metric: DownslopeMetric,
    visible_discharge_m3_s: float = 0.0,
    outlet_share: float = 0.0,
    outlet: int | None = None,
) -> FlowingCells:
    """Identify seeping and flowing cells at every timestep from release flux (m3/s).

    When both `visible_discharge_m3_s` and `outlet_share` are zero, flowing cells are the
    purely geometric downslope closure of seeping cells. Otherwise routed discharge must reach
    the absolute floor (m3/s) or `outlet_share * Q_outlet` (dimensionless in [0, 1]). At most
    one visible-flow rule may be positive.

    Parameters
    ----------
    release_flux : np.ndarray
        Water released by each cell, in m3/s, (n_cells,) or (time, n_cells). From
        `runs.network._release_and_bounds` or set in `runs.network.score_release`.
    threshold_m3_s : np.ndarray
        Seepage threshold of each cell, in m3/s. A cell seeps when its release is strictly above it.
    metric : DownslopeMetric
        Receiver graph of the mesh.
    visible_discharge_m3_s : float, optional
        Smallest routed discharge of a flowing cell, in m3/s, 0 for no floor. From
        `runs.network_options.parse_visible_flow`.
    outlet_share : float, optional
        Smallest routed discharge of a flowing cell as a share of the outlet discharge, in [0, 1], 0
        for no floor. From `runs.network_options.parse_visible_flow`.
    outlet : int | None, optional
        Index of the outlet cell, required when `outlet_share` is positive.

    Returns
    -------
    FlowingCells
        Seeping and flowing masks, 1-D when `release_flux` is 1-D.

    Raises
    ------
    TerrainError
        When a floor is negative or not finite, both floors are set, the share exceeds 1 or has no
        outlet, or an array does not match the cells of the graph.
    """
    discharge_floor = float(visible_discharge_m3_s)
    share = float(outlet_share)
    for name, value in (("visible discharge", discharge_floor), ("outlet share", share)):
        if not math.isfinite(value) or value < 0.0:
            raise TerrainError(
                f"{name} is {value}, must be finite and non-negative; check settings", code="E1003"
            )
    if discharge_floor > 0.0 and share > 0.0:
        raise TerrainError(
            "set either visible_discharge_m3_s or outlet_share, not both", code="E1003"
        )
    if share > 1.0:
        raise TerrainError(
            f"outlet_share is {share:g}, must not exceed 1; give a value in [0, 1]", code="E1003"
        )
    if share > 0.0 and outlet is None:
        raise TerrainError(
            "outlet_share > 0 requires an outlet cell index; pass outlet", code="E1003"
        )

    flux = np.asarray(release_flux, dtype=float)
    single = flux.ndim == 1
    stack = flux.reshape(1, -1) if single else flux
    active = metric.graph.active
    threshold = np.asarray(threshold_m3_s, dtype=float).reshape(-1)
    if stack.ndim != 2 or stack.shape[1] != active.size:
        raise TerrainError(
            f"release_flux has shape {flux.shape}, expected {active.size} cells", code="E1003"
        )
    if threshold.size != active.size:
        raise TerrainError(
            f"threshold has {threshold.size} cells, expected {active.size}", code="E1003"
        )

    seepage = np.isfinite(stack) & (stack > threshold[None, :]) & active[None, :]
    if discharge_floor == 0.0 and share == 0.0:
        reached = accumulate_on_downhill_graph(metric.graph, seepage.astype(float))
        flowing = np.nan_to_num(reached, nan=0.0) > 0.0
    else:
        routed = route_release_to_discharge(
            np.where(seepage, stack, 0.0), metric.graph, catchment_mask=active
        )
        discharge = np.nan_to_num(routed, nan=0.0)
        if share > 0.0:
            required = share * discharge[:, int(outlet)][:, None]
        else:
            required = np.full((stack.shape[0], 1), discharge_floor)
        flowing = (discharge > 0.0) & (discharge >= required)

    flowing &= active[None, :]
    seepage &= flowing
    if single:
        return FlowingCells(seepage=seepage[0], flowing=flowing[0])
    return FlowingCells(seepage=seepage, flowing=flowing)


# 2. Complete calendar years and annual flow counts.


# %% calendar years
@dataclass(frozen=True, slots=True)
class CalendarYears:
    """Complete calendar years scored and the timestep indices belonging to each year.

    Parameters
    ----------
    years : tuple[int, ...]
        Complete calendar years that are scored.
    steps : tuple[np.ndarray, ...]
        Indices of the timesteps of each year of `years`.
    incomplete : tuple[int, ...]
        Years that the timesteps do not cover from 1 January to 31 December.
    outside_window : tuple[int, ...], optional
        Complete years left out by the scoring window.
    """

    years: tuple[int, ...]
    steps: tuple[np.ndarray, ...]
    incomplete: tuple[int, ...]
    outside_window: tuple[int, ...] = ()

    @property
    def n_steps(self) -> np.ndarray:
        """Number of timesteps in each scored complete year."""
        return np.asarray([block.size for block in self.steps], dtype=np.int64)


def _window_bound(value: Any, label: str) -> np.datetime64 | None:
    """Parse one optional scoring-window bound into a naive `datetime64[ns]`.

    Parameters
    ----------
    value : Any
        Date of the bound, anything numpy reads as a datetime64, or None. Set in
        `terrain.network_extent.calendar_years`.
    label : str
        Name of the bound in the refusal, `start` or `end`.

    Returns
    -------
    np.datetime64 | None
        The bound as datetime64[ns], None when `value` is None or not a time.

    Raises
    ------
    TerrainError
        When `value` is not a date.
    """
    if value is None:
        return None
    try:
        bound = np.asarray([value], dtype="datetime64[ns]")[0]
    except (TypeError, ValueError) as exc:
        raise TerrainError(
            f"scoring window {label} {value!r} is not a date; use YYYY-MM-DD", code="E1003"
        ) from exc
    return None if np.isnat(bound) else bound


def calendar_years(
    edges: Sequence[Any] | np.ndarray, *, window: tuple[Any, Any] | None = None
) -> CalendarYears:
    """Partition strictly increasing timestep `edges` (`n_steps + 1`) into complete calendar years.

    A timestep belongs to the calendar year of its midpoint. A year is complete when `edges`
    spans from 1 January to the following 1 January, and is scored when any optional naive
    `window = (start, end)` covers it from 1 January through 31 December (inclusive).

    Parameters
    ----------
    edges : Sequence[Any] | np.ndarray
        Bounds of the timesteps, strictly increasing naive datetime64, `n_steps + 1` values. From
        `runs.network._edges_of` or set in `calibration.targets.prepare_network_target`.
    window : tuple[Any, Any] | None, optional
        Scoring window (start, end), both inclusive, None for no limit. Each bound may be None. Set
        in `runs.network.scored_window`.

    Returns
    -------
    CalendarYears
        Scored years with their timesteps, and the years left out.

    Raises
    ------
    TerrainError
        When a bound is not a date, the start is after the end or the edges do not increase.
    """
    start_bound, end_bound = (None, None) if window is None else window
    first = _window_bound(start_bound, "start")
    last = _window_bound(end_bound, "end")
    if first is not None and last is not None and first > last:
        raise TerrainError(
            f"scoring window start {start_bound} is after end {end_bound}; swap or widen the window",
            code="E1003",
        )
    bounds = np.asarray(edges, dtype="datetime64[ns]").reshape(-1)
    if bounds.size < 2:
        return CalendarYears(years=(), steps=(), incomplete=())
    if np.any(bounds[1:] <= bounds[:-1]):
        raise TerrainError(
            "timestep edges must increase strictly; check the time axis", code="E1003"
        )

    middles = bounds[:-1] + (bounds[1:] - bounds[:-1]) / 2
    step_year = middles.astype("datetime64[Y]").astype(np.int64) + UNIX_EPOCH_YEAR
    indices = np.arange(step_year.size)
    years: list[int] = []
    steps: list[np.ndarray] = []
    incomplete: list[int] = []
    outside: list[int] = []
    for year in np.unique(step_year).tolist():
        start = np.datetime64(f"{int(year):04d}-01-01", "ns")
        end = np.datetime64(f"{int(year) + 1:04d}-01-01", "ns")
        if not (bounds[0] <= start and bounds[-1] >= end):
            incomplete.append(int(year))
        elif (first is not None and first > start) or (
            last is not None and last < np.datetime64(f"{int(year):04d}-12-31", "ns")
        ):
            outside.append(int(year))
        else:
            years.append(int(year))
            steps.append(indices[step_year == year])
    return CalendarYears(
        years=tuple(years),
        steps=tuple(steps),
        incomplete=tuple(incomplete),
        outside_window=tuple(outside),
    )


# %% counts and quorums
@dataclass(frozen=True, slots=True)
class YearlyFlowCounts:
    """Annual counts of flowing and seeping timesteps per cell, shape `(n_years, n_cells)`.

    Parameters
    ----------
    years : tuple[int, ...]
        Scored calendar years.
    n_steps : np.ndarray
        Number of timesteps in each year, (n_years,).
    flowing : np.ndarray
        Number of timesteps each cell flows in each year, (n_years, n_cells).
    seepage : np.ndarray
        Number of timesteps each cell seeps and flows in each year, (n_years, n_cells).
    """

    years: tuple[int, ...]
    n_steps: np.ndarray
    flowing: np.ndarray
    seepage: np.ndarray


def yearly_flow_counts(
    release_flux: np.ndarray,
    *,
    years: CalendarYears,
    threshold_m3_s: np.ndarray,
    metric: DownslopeMetric,
    visible_discharge_m3_s: float = 0.0,
    outlet_share: float = 0.0,
    outlet: int | None = None,
) -> YearlyFlowCounts:
    """Count flowing and seeping timesteps per complete year and per cell.

    Parameters
    ----------
    release_flux : np.ndarray
        Water released by each cell, in m3/s, (time, n_cells). Set in `runs.network.score_release`.
    years : CalendarYears
        Scored years and their timesteps, from `terrain.network_extent.calendar_years`.
    threshold_m3_s : np.ndarray
        Seepage threshold of each cell, in m3/s. From `PreparedNetwork.geometry`.
    metric : DownslopeMetric
        Receiver graph of the mesh. From `PreparedNetwork.geometry`.
    visible_discharge_m3_s : float, optional
        Smallest routed discharge of a flowing cell, in m3/s, 0 for no floor. From
        `runs.network_options.parse_visible_flow`.
    outlet_share : float, optional
        Smallest routed discharge of a flowing cell as a share of the outlet discharge, in [0, 1], 0
        for no floor. From `runs.network_options.parse_visible_flow`.
    outlet : int | None, optional
        Index of the outlet cell, required when `outlet_share` is positive. From
        `PreparedNetwork.geometry`.

    Returns
    -------
    YearlyFlowCounts
        Counts per year and per cell.

    Raises
    ------
    TerrainError
        When the stack is not 2-D, the years point past its last timestep or
        `terrain.network_extent.flowing_cells` refuses an input.
    """
    flux = np.asarray(release_flux)
    if flux.ndim != 2:
        raise TerrainError(
            f"release_flux has shape {flux.shape}, expected (n_times, n_cells)", code="E1003"
        )
    n_times, _ = flux.shape
    last = max((int(block.max()) for block in years.steps if block.size), default=-1)
    if last >= n_times:
        raise TerrainError(
            f"calendar references step {last} but release_flux holds {n_times}; align edges and stack",
            code="E1003",
        )
    flowing = np.zeros((len(years.years), flux.shape[1]), dtype=np.int32)
    seepage = np.zeros_like(flowing)
    for row, block in enumerate(years.steps):
        state = flowing_cells(
            flux[block],
            threshold_m3_s=threshold_m3_s,
            metric=metric,
            visible_discharge_m3_s=visible_discharge_m3_s,
            outlet_share=outlet_share,
            outlet=outlet,
        )
        flowing[row] = state.flowing.sum(axis=0, dtype=np.int32)
        seepage[row] = state.seepage.sum(axis=0, dtype=np.int32)
    return YearlyFlowCounts(
        years=years.years, n_steps=years.n_steps, flowing=flowing, seepage=seepage
    )


# 3. Duration rules, quorum and climatological extent masks.


def _steps_in(duration_days: float, step_days: float) -> float:
    """Ratio `duration_days / step_days`, refusing non-positive timestep lengths.

    Parameters
    ----------
    duration_days : float
        Duration, in days. From `PreparedNetwork.options`.
    step_days : float
        Length of a timestep, in days. From `runs.network._step_days`.

    Returns
    -------
    float
        Duration as a number of timesteps, not rounded.

    Raises
    ------
    TerrainError
        When the timestep is not positive.
    """
    if not step_days > 0.0:
        raise TerrainError(
            f"timestep is {step_days} days, must be positive; check time discretization",
            code="E1003",
        )
    return float(duration_days) / float(step_days)


def flowing_steps(duration_days: float | None, step_days: float) -> int:
    """Minimum flowing timesteps for `duration_days`: ``max(1, ceil(duration_days / step_days))``.

    Parameters
    ----------
    duration_days : float | None
        Shortest flow duration asked, in days, None for one timestep. From
        `PreparedNetwork.options`.
    step_days : float
        Length of a timestep, in days. From `runs.network._step_days`.

    Returns
    -------
    int
        Number of timesteps.
    """
    if duration_days is None:
        return 1
    return max(1, math.ceil(_steps_in(duration_days, step_days)))


def dry_steps(duration_days: float | None, step_days: float) -> int:
    """Allowed dry timesteps within `duration_days`: ``max(0, floor(duration_days / step_days))``.

    Parameters
    ----------
    duration_days : float | None
        Longest dry duration allowed, in days, None for one timestep. From
        `PreparedNetwork.options`.
    step_days : float
        Length of a timestep, in days. From `runs.network._step_days`.

    Returns
    -------
    int
        Number of timesteps.
    """
    if duration_days is None:
        return 1
    return max(0, math.floor(_steps_in(duration_days, step_days)))


def extent_step_problems(
    n_steps: Sequence[int] | np.ndarray, *, maximal_flowing_steps: int, minimal_dry_steps: int
) -> list[str]:
    """Return every inconsistency of the maximal and minimal step rules on `n_steps`.

    Parameters
    ----------
    n_steps : Sequence[int] | np.ndarray
        Number of timesteps in each scored year. From `YearlyFlowCounts.n_steps`.
    maximal_flowing_steps : int
        Flowing timesteps a cell needs to enter the maximal mask. From
        `terrain.network_extent.flowing_steps`.
    minimal_dry_steps : int
        Dry timesteps a cell of the minimal mask may have. From `terrain.network_extent.dry_steps`.

    Returns
    -------
    list[str]
        One sentence per inconsistency, empty when the rules hold.
    """
    step_counts = [int(value) for value in np.asarray(n_steps).reshape(-1)]
    if not step_counts:
        return ["run holds no complete calendar year"]
    fewest = min(step_counts)
    n_max = int(maximal_flowing_steps)
    n_min = int(minimal_dry_steps)
    problems: list[str] = []
    if n_max < 1:
        problems.append(f"maximal_flowing_steps ({n_max}) must be at least 1")
    elif n_max > fewest:
        problems.append(f"maximal_flowing_steps ({n_max}) exceeds shortest year ({fewest} steps)")
    if n_min < 0:
        problems.append(f"minimal_dry_steps ({n_min}) must not be negative")
    elif fewest - n_min < max(n_max, 1):
        problems.append(
            f"minimal rule leaves {fewest - n_min} flowing steps of {fewest}, below maximal rule "
            f"({max(n_max, 1)})"
        )
    return problems


def quorum_count(n_years: int, year_quorum: float) -> int:
    """Required number of scored years: ``max(1, ceil(year_quorum * n_years))``.

    Parameters
    ----------
    n_years : int
        Number of scored years. Set in `terrain.network_extent.extent_masks`.
    year_quorum : float
        Share of the scored years in which a cell must meet the rule, in (0, 1]. From
        `PreparedNetwork.options`.

    Returns
    -------
    int
        Number of years.

    Raises
    ------
    TerrainError
        When the quorum is outside (0, 1] or there is no scored year.
    """
    if not 0.0 < float(year_quorum) <= 1.0:
        raise TerrainError(f"year_quorum is {year_quorum}, must lie in (0, 1]", code="E1003")
    if int(n_years) < 1:
        raise TerrainError("year quorum requires at least one complete scored year", code="E1003")
    return max(1, math.ceil(float(year_quorum) * int(n_years) - QUORUM_ROUNDING_TOL))


# %% maximal and minimal networks
@dataclass(frozen=True, slots=True)
class ExtentMasks:
    """Maximal and minimal simulated network masks (per year and climatological).

    Every mask is closed downstream and satisfies ``minimal <= maximal``.

    Parameters
    ----------
    years : tuple[int, ...]
        Scored calendar years.
    n_years_required : int
        Number of years a cell must meet the rule to enter a climatological mask.
    maximal : np.ndarray
        Climatological maximal network, boolean (n_cells,).
    minimal : np.ndarray
        Climatological minimal network, boolean (n_cells,).
    maximal_seepage : np.ndarray
        Seeping cells of the maximal network, boolean (n_cells,).
    minimal_seepage : np.ndarray
        Seeping cells of the minimal network, boolean (n_cells,).
    yearly_maximal : np.ndarray
        Maximal network of each year, boolean (n_years, n_cells).
    yearly_minimal : np.ndarray
        Minimal network of each year, boolean (n_years, n_cells).
    yearly_maximal_seepage : np.ndarray
        Seeping cells of the maximal network of each year, boolean (n_years, n_cells).
    yearly_minimal_seepage : np.ndarray
        Seeping cells of the minimal network of each year, boolean (n_years, n_cells).
    """

    years: tuple[int, ...]
    n_years_required: int
    maximal: np.ndarray
    minimal: np.ndarray
    maximal_seepage: np.ndarray
    minimal_seepage: np.ndarray
    yearly_maximal: np.ndarray
    yearly_minimal: np.ndarray
    yearly_maximal_seepage: np.ndarray
    yearly_minimal_seepage: np.ndarray


def extent_network(
    masks: ExtentMasks, bound: Bound, *, threshold_m3_s: np.ndarray, year: int | None = None
) -> SimulatedNetwork:
    """Select one bound (`'minimal'` or `'maximal'`) for `year` (or climatology when None).

    Parameters
    ----------
    masks : ExtentMasks
        Yearly and climatological masks, from `terrain.network_extent.extent_masks`.
    bound : Bound
        Which extent to select, `minimal` or `maximal`. Set in `runs.network.score_release`.
    threshold_m3_s : np.ndarray
        Seepage threshold of each cell, in m3/s. From `PreparedNetwork.geometry`.
    year : int | None, optional
        One of the scored years, None for the climatological mask.

    Returns
    -------
    SimulatedNetwork
        Network with its seeping cells and threshold.

    Raises
    ------
    TerrainError
        When `bound` is neither `minimal` nor `maximal`.
    """
    if bound not in ("minimal", "maximal"):
        raise TerrainError(f"bound is {bound!r}, expected 'minimal' or 'maximal'", code="E1003")
    if year is None:
        network = masks.maximal if bound == "maximal" else masks.minimal
        sources = masks.maximal_seepage if bound == "maximal" else masks.minimal_seepage
    else:
        row = masks.years.index(int(year))
        network = (masks.yearly_maximal if bound == "maximal" else masks.yearly_minimal)[row]
        sources = (
            masks.yearly_maximal_seepage if bound == "maximal" else masks.yearly_minimal_seepage
        )[row]
    return SimulatedNetwork(
        seepage=sources,
        network=network,
        threshold_m3_s=np.asarray(threshold_m3_s, dtype=float).reshape(-1),
    )


def extent_masks(
    counts: YearlyFlowCounts,
    *,
    maximal_flowing_steps: int = 1,
    minimal_dry_steps: int = 1,
    year_quorum: float = 0.5,
) -> ExtentMasks:
    """Build yearly and climatological maximal/minimal masks from annual flow counts.

    Refuses inconsistent step rules at once (`E1002`) so `minimal <= maximal` holds by
    construction.

    Parameters
    ----------
    counts : YearlyFlowCounts
        Flow counts per year and per cell, from `terrain.network_extent.yearly_flow_counts`.
    maximal_flowing_steps : int, optional
        Flowing timesteps a cell needs to enter the maximal mask. From
        `terrain.network_extent.flowing_steps`.
    minimal_dry_steps : int, optional
        Dry timesteps a cell of the minimal mask may have. From `terrain.network_extent.dry_steps`.
    year_quorum : float, optional
        Share of the scored years in which a cell must meet the rule, in (0, 1]. From
        `PreparedNetwork.options`.

    Returns
    -------
    ExtentMasks
        Yearly and climatological masks.

    Raises
    ------
    TerrainError
        When the step rules do not fit the years, or `terrain.network_extent.quorum_count` refuses
        the quorum.
    """
    problems = extent_step_problems(
        counts.n_steps,
        maximal_flowing_steps=maximal_flowing_steps,
        minimal_dry_steps=minimal_dry_steps,
    )
    if problems:
        raise TerrainError(
            "; ".join(problems) + "; adjust extent step rules or scoring window", code="E1002"
        )
    required = quorum_count(len(counts.years), year_quorum)
    steps = counts.n_steps.astype(np.int64)[:, None]
    yearly_maximal = counts.flowing >= int(maximal_flowing_steps)
    yearly_minimal = counts.flowing >= steps - int(minimal_dry_steps)
    yearly_maximal_seepage = yearly_maximal & (counts.seepage >= int(maximal_flowing_steps))
    yearly_minimal_seepage = yearly_minimal & (counts.seepage >= steps - int(minimal_dry_steps))

    def climatological(yearly: np.ndarray) -> np.ndarray:
        """Keep the cells that meet the rule in enough years.

        Parameters
        ----------
        yearly : np.ndarray
            Yearly masks, boolean (n_years, n_cells). Set in `terrain.network_extent.extent_masks`.

        Returns
        -------
        np.ndarray
            Climatological mask, boolean (n_cells,).
        """
        return yearly.sum(axis=0) >= required

    return ExtentMasks(
        years=counts.years,
        n_years_required=required,
        maximal=climatological(yearly_maximal),
        minimal=climatological(yearly_minimal),
        maximal_seepage=climatological(yearly_maximal_seepage),
        minimal_seepage=climatological(yearly_minimal_seepage),
        yearly_maximal=yearly_maximal,
        yearly_minimal=yearly_minimal,
        yearly_maximal_seepage=yearly_maximal_seepage,
        yearly_minimal_seepage=yearly_minimal_seepage,
    )
