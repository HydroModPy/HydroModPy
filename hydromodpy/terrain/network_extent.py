"""The yearly extent masks of a simulated stream network.

A mapped network classifies reaches by flow duration, so the object it is compared to is a
mask of the same definition drawn from the stack of simulated states of a transient run,
never one instantaneous state. Four steps, each a pure function on arrays.

1. "Flowing" at one timestep (`flowing_cells`). A cell seeps when its release exceeds its
   threshold. It flows when it lies in the downstream closure of the seeping cells and,
   when a visible flow is set, when its routed discharge reaches it.
2. Calendar years (`calendar_years`). A timestep belongs to the year its middle falls in.
   A year the run does not cover from 1 January to 31 December is left out, and so is a
   complete year a scoring window does not hold.
3. Counts (`yearly_flow_counts`). Per year and per cell, the timesteps the cell flows.
4. Masks (`extent_masks`). In a year the maximal mask holds the cells flowing at least
   `maximal_flowing_steps` timesteps, the minimal mask the cells flowing at every timestep
   but at most `minimal_dry_steps`. Across years a cell belongs to a climatological mask
   when it meets the rule in at least `year_quorum` of the scored years.

The counting is in timesteps. A user writes durations ("30 d", "1 month") and the caller
converts them with the nominal step: `flowing_steps` rounds up, `dry_steps` rounds down.
"""

from __future__ import annotations

import math
import re
import warnings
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

CHUNK_ELEMENTS = 8_000_000
"""Cells times timesteps accumulated in one pass, 64 MB of float64."""

FEW_YEARS_WARNING = 3
"""Below this many scored years the quorum is warned about."""

Bound = Literal["minimal", "maximal"]


def _bad_input(message: str) -> TerrainError:
    return TerrainError(message, code="E1003")


def _cannot_score(message: str) -> TerrainError:
    return TerrainError(message, code="E1002")


@dataclass(frozen=True, slots=True)
class FlowingCells:
    """Who seeps and who flows, at one timestep or over a stack. `seepage` is inside `flowing`."""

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
    """The one definition of "flowing", at every timestep of a stack.

    A cell seeps when its release exceeds its threshold, strictly. It flows when it lies in
    the downstream closure of the seeping cells and, when a visible flow is set, when its
    routed discharge reaches it. The visible flow is an absolute `visible_discharge_m3_s` or
    a share `outlet_share` of the routed discharge at `outlet` at the same timestep. Both
    zero is the geometric definition. At most one may be positive.
    """
    discharge_floor = float(visible_discharge_m3_s)
    share = float(outlet_share)
    for name, value in (("visible discharge", discharge_floor), ("outlet share", share)):
        if not math.isfinite(value) or value < 0.0:
            raise _bad_input(f"the {name} is {value}, it must be finite and not negative")
    if discharge_floor > 0.0 and share > 0.0:
        raise _bad_input("a visible flow is either a discharge or an outlet share, not both")
    if share > 1.0:
        raise _bad_input(f"the visible flow share is {100.0 * share:g}%, it is at most 100%")
    flux = np.asarray(release_flux, dtype=float)
    single = flux.ndim == 1
    stack = flux.reshape(1, -1) if single else flux
    active = metric.graph.active
    threshold = np.asarray(threshold_m3_s, dtype=float).reshape(-1)
    if stack.ndim != 2 or stack.shape[1] != active.size:
        raise _bad_input(f"release_flux has shape {flux.shape}, expected {active.size} cells")
    if threshold.size != active.size:
        raise _bad_input(f"the threshold holds {threshold.size} cells, the mesh {active.size}")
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
            if outlet is None:
                raise _bad_input("a visible flow given as an outlet share needs the outlet cell")
            required = share * discharge[:, int(outlet)][:, None]
        else:
            required = np.full((stack.shape[0], 1), discharge_floor)
        flowing = (discharge > 0.0) & (discharge >= required)
    flowing &= active[None, :]
    seepage &= flowing
    if single:
        return FlowingCells(seepage=seepage[0], flowing=flowing[0])
    return FlowingCells(seepage=seepage, flowing=flowing)


@dataclass(frozen=True, slots=True)
class CalendarYears:
    """The complete calendar years a run scores and the timesteps of each.

    `steps[i]` holds the indices of the timesteps whose middle falls in `years[i]`.
    `incomplete` names the years the run touches without covering them whole, and
    `outside_window` the complete years a scoring window left out.
    """

    years: tuple[int, ...]
    steps: tuple[np.ndarray, ...]
    incomplete: tuple[int, ...]
    outside_window: tuple[int, ...] = ()

    @property
    def n_steps(self) -> np.ndarray:
        """`(n_years,)` the number of timesteps in each scored year."""
        return np.asarray([block.size for block in self.steps], dtype=np.int64)


def _window_bound(value: Any, label: str) -> np.datetime64 | None:
    if value is None:
        return None
    try:
        bound = np.asarray([value], dtype="datetime64[ns]")[0]
    except (TypeError, ValueError) as exc:
        raise _bad_input(f"the scoring window {label} {value!r} is not a date") from exc
    return None if np.isnat(bound) else bound


def calendar_years(
    edges: Sequence[Any] | np.ndarray, *, window: tuple[Any, Any] | None = None
) -> CalendarYears:
    """Split the timesteps of a run into the complete calendar years it scores.

    `edges` are the `n_steps + 1` bounds of the timesteps. A step belongs to the year of its
    middle. A year is complete when the run starts on or before its 1 January and ends on or
    after the next one. `window` is a `(start, end)` pair, naive, either bound None when
    open. The end is a date, inclusive. A complete year is scored only when the window holds
    it from 1 January to 31 December, so a spin-up year leaves the score.
    """
    start_bound, end_bound = (None, None) if window is None else window
    first = _window_bound(start_bound, "start")
    last = _window_bound(end_bound, "end")
    if first is not None and last is not None and first > last:
        raise _bad_input(f"the scoring window start {start_bound} is after its end {end_bound}")
    bounds = np.asarray(edges, dtype="datetime64[ns]").reshape(-1)
    if bounds.size < 2:
        return CalendarYears(years=(), steps=(), incomplete=())
    if np.any(bounds[1:] <= bounds[:-1]):
        raise _bad_input("the timestep bounds must increase strictly")
    middles = bounds[:-1] + (bounds[1:] - bounds[:-1]) / 2
    step_year = middles.astype("datetime64[Y]").astype(np.int64) + 1970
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


@dataclass(frozen=True, slots=True)
class YearlyFlowCounts:
    """How many timesteps each cell flowed, per complete year, as `(n_years, n_cells)` counts."""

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
    chunk_elements: int = CHUNK_ELEMENTS,
) -> YearlyFlowCounts:
    """Count, per complete year and per cell, the timesteps the cell flows.

    `release_flux` is the `(n_times, n_cells)` stack in m3/s. It is read one year at a time
    and at most `chunk_elements` values per pass, through views when a block is contiguous.
    """
    flux = np.asarray(release_flux)
    if flux.ndim != 2:
        raise _bad_input(f"release_flux has shape {flux.shape}, expected (n_times, n_cells)")
    n_times, n_cells = flux.shape
    last = max((int(block.max()) for block in years.steps if block.size), default=-1)
    if last >= n_times:
        raise _bad_input(f"the calendar names timestep {last} and the stack holds {n_times}")
    per_pass = max(1, int(chunk_elements) // max(1, n_cells))
    flowing = np.zeros((len(years.years), n_cells), dtype=np.int32)
    seepage = np.zeros((len(years.years), n_cells), dtype=np.int32)
    for row, block in enumerate(years.steps):
        for first in range(0, block.size, per_pass):
            chunk = block[first : first + per_pass]
            rows = (
                flux[int(chunk[0]) : int(chunk[-1]) + 1]
                if chunk.size and np.all(np.diff(chunk) == 1)
                else flux[chunk]
            )
            state = flowing_cells(
                rows,
                threshold_m3_s=threshold_m3_s,
                metric=metric,
                visible_discharge_m3_s=visible_discharge_m3_s,
                outlet_share=outlet_share,
                outlet=outlet,
            )
            flowing[row] += state.flowing.sum(axis=0, dtype=np.int32)
            seepage[row] += state.seepage.sum(axis=0, dtype=np.int32)
    return YearlyFlowCounts(
        years=years.years, n_steps=years.n_steps, flowing=flowing, seepage=seepage
    )


_DURATION_DIGITS = 9
_BARE_NUMBER = re.compile(r"^\s*[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?\s*$")


def parse_extent_duration(value: object, *, location: str = "duration") -> float | None:
    """Read a duration such as `"30 d"` or `"1 month"` into days. None is a rule left unwritten.

    A duration needs its unit. A month is a twelfth of a 365.25 day year.
    """
    from hydromodpy.units import read_si

    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, str):
        raise _bad_input(f"{location} = {value!r} is not a duration, write it like '30 d'")
    if not value.strip() or _BARE_NUMBER.match(value):
        raise _bad_input(f"{location} = {value!r} has no unit, write it like '30 d' or '1 month'")
    days = read_si(value, "time") / 86400.0
    if not math.isfinite(days) or days < 0.0:
        raise _bad_input(f"{location} = {value!r} must not be negative")
    return days


def _steps_in(duration_days: float, step_days: float) -> float:
    if not step_days > 0.0:
        raise _bad_input(f"the timestep is {step_days} days, it must be positive")
    return round(float(duration_days) / float(step_days), _DURATION_DIGITS)


def flowing_steps(duration_days: float | None, step_days: float) -> int:
    """Timesteps a cell has to flow to flow for `duration_days`: rounded up, at least one.

    No duration is one timestep, whatever the step.
    """
    if duration_days is None:
        return 1
    return max(1, math.ceil(_steps_in(duration_days, step_days)))


def dry_steps(duration_days: float | None, step_days: float) -> int:
    """Timesteps a cell may be dry within `duration_days`: rounded down, at least zero.

    No duration is one timestep, whatever the step.
    """
    if duration_days is None:
        return 1
    return max(0, math.floor(_steps_in(duration_days, step_days)))


def extent_step_problems(
    n_steps: Sequence[int] | np.ndarray, *, maximal_flowing_steps: int, minimal_dry_steps: int
) -> list[str]:
    """Why the two step rules cannot be read on these years, or an empty list.

    The maximal rule needs `1 <= maximal_flowing_steps <= n`. The minimal rule keeps the
    cells flowing at least `n - minimal_dry_steps` steps, which has to stay at least the
    maximal rule so the minimal mask lies inside the maximal one.
    """
    counts = [int(value) for value in np.asarray(n_steps).reshape(-1)]
    problems: list[str] = []
    if not counts:
        return ["the run holds no complete calendar year"]
    fewest = min(counts)
    n_max = int(maximal_flowing_steps)
    n_min = int(minimal_dry_steps)
    if n_max < 1:
        problems.append(f"the maximal rule of {n_max} timestep(s) is below one timestep")
    elif n_max > fewest:
        problems.append(
            f"the maximal rule of {n_max} timestep(s) exceeds the {fewest} timestep(s) of the "
            "shortest complete year"
        )
    if n_min < 0:
        problems.append(f"the minimal rule of {n_min} dry timestep(s) is negative")
    elif fewest - n_min < max(n_max, 1):
        problems.append(
            f"the minimal rule of {n_min} dry timestep(s) leaves {fewest - n_min} flowing "
            f"timestep(s) of {fewest} for the minimal mask, fewer than the {max(n_max, 1)} "
            "the maximal one asks, so the permanent network would be looser than the "
            "complete one"
        )
    return problems


def quorum_count(n_years: int, year_quorum: float) -> int:
    """How many scored years a cell must meet a rule in: ceil(q * n), at least one."""
    if not 0.0 < float(year_quorum) <= 1.0:
        raise _bad_input(f"year_quorum is {year_quorum}, it must lie in (0, 1]")
    if int(n_years) < 1:
        raise _bad_input("a quorum needs at least one scored year")
    return max(1, math.ceil(float(year_quorum) * int(n_years) - 1e-9))


@dataclass(frozen=True, slots=True)
class ExtentMasks:
    """The maximal and minimal simulated masks, per year and climatological.

    Every mask is closed downstream and `minimal` lies inside `maximal`. The `*_seepage`
    masks hold the cells of each mask that were sources under the same rule.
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
    """One mask as the network the cost scores. `year` picks a year, None the climatology."""
    if bound not in ("minimal", "maximal"):
        raise _bad_input(f"bound is {bound!r}, it must be 'minimal' or 'maximal'")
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
    """Turn yearly flow counts into the two extent masks.

    In a year of `n` steps the maximal mask holds the cells flowing at least
    `maximal_flowing_steps` of them and the minimal mask the cells flowing at least
    `n - minimal_dry_steps`. A cell enters a climatological mask when it meets the rule in
    at least `ceil(year_quorum * n_years)` years. Every reason a rule cannot be read is
    refused at once. Fewer than three scored years is warned about.
    """
    problems = extent_step_problems(
        counts.n_steps,
        maximal_flowing_steps=maximal_flowing_steps,
        minimal_dry_steps=minimal_dry_steps,
    )
    if problems:
        raise _cannot_score("; ".join(problems))
    n_years = len(counts.years)
    required = quorum_count(n_years, year_quorum)
    if n_years < FEW_YEARS_WARNING:
        warnings.warn(
            f"network extent scores {n_years} complete year(s) "
            f"({', '.join(str(year) for year in counts.years)}) and a cell enters a mask in "
            f"{required} of them, so the quorum {float(year_quorum):.2f} is close to a union "
            "or an intersection",
            UserWarning,
            stacklevel=2,
        )
    steps = counts.n_steps.astype(np.int64)[:, None]
    yearly_maximal = counts.flowing >= int(maximal_flowing_steps)
    yearly_minimal = counts.flowing >= steps - int(minimal_dry_steps)
    yearly_maximal_seepage = yearly_maximal & (counts.seepage >= int(maximal_flowing_steps))
    yearly_minimal_seepage = yearly_minimal & (counts.seepage >= steps - int(minimal_dry_steps))

    def climatological(yearly: np.ndarray) -> np.ndarray:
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
