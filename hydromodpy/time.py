"""The time axis of a run: its stress periods, and the dates read against them.

A stress period is one slice of the simulation, half open, ``[start, end)``, cut from
``[run]``; its stamp is its end. A step is the length of one period: a
count of ``step_unit``, one of hour, day, month or year. The axis is the ordered list of
the periods of the run, each with its steady flag and its solver substeps (``nstp``,
``tsmult``).

The user writes the last day INCLUDED, so the exclusive end is the next day (the next
hour for an hourly step). A date reads the period ``(edge_i, edge_i+1]`` that holds it,
so a date equal to a stamp reads the period that stamp closes. Period lengths are in
seconds.

Months and years are calendar steps: edge ``k`` is ``start + k * step`` on the calendar,
so 31 January plus one month is 28 February and the next edge is 31 March.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Literal

import numpy as np
import pandas as pd
from pydantic import Field, model_validator

from hydromodpy.options import Options, user
from hydromodpy.units import parse


# %% the axis
@dataclass(frozen=True, eq=False)
class TimeAxis:
    """The stress periods of a run. ``ends`` are exclusive and strictly increasing after ``start``.

    Parameters
    ----------
    start : np.datetime64
        Inclusive start of the first period, datetime64.
    ends : np.ndarray
        Exclusive end of each period, datetime64, strictly increasing after `start`.
    steady : np.ndarray
        True for each steady period.
    nstp : np.ndarray
        Number of solver substeps of each period.
    tsmult : np.ndarray
        Ratio between successive substeps of each period.
    dated : bool, optional
        False when the TOML gives no date, the axis being one period of 1 s.
    """

    start: np.datetime64
    ends: np.ndarray
    steady: np.ndarray
    nstp: np.ndarray
    tsmult: np.ndarray
    dated: bool = True  # False when the TOML gives no date: one period of 1 s

    def __post_init__(self) -> None:
        """Check that the arrays match and that the ends increase.

        Raises
        ------
        ValueError
            When the arrays differ in size, are empty or the ends do not increase.
        """
        n = self.ends.size
        if n == 0 or any(a.size != n for a in (self.steady, self.nstp, self.tsmult)):
            raise ValueError("a time axis holds one end, one steady flag, nstp and tsmult each")
        if not np.all(np.diff(_edges(self)) > np.timedelta64(0, "s")):
            raise ValueError("the period ends must increase after the start")


def _edges(axis: TimeAxis) -> np.ndarray:
    """Return the start followed by the end of each period.

    Parameters
    ----------
    axis : TimeAxis
        Stress periods of the run.

    Returns
    -------
    np.ndarray
        datetime64[s] array of one value more than the periods.
    """
    return np.concatenate([np.asarray([axis.start], dtype="datetime64[s]"), axis.ends])


def starts(axis: TimeAxis) -> np.ndarray:
    """Return the inclusive start of each period, datetime64[s].

    Parameters
    ----------
    axis : TimeAxis
        Stress periods of the run.

    Returns
    -------
    np.ndarray
        Start of each period.
    """
    return _edges(axis)[:-1]


def lengths(axis: TimeAxis) -> np.ndarray:
    """Return the length of each period in seconds, float64.

    Parameters
    ----------
    axis : TimeAxis
        Stress periods of the run.

    Returns
    -------
    np.ndarray
        Length of each period, in s.
    """
    return np.diff(_edges(axis)).astype("timedelta64[s]").astype(np.float64)


def ends_epoch_s(axis: TimeAxis) -> np.ndarray:
    """Return the exclusive end of each period as int64 seconds since 1970.

    Parameters
    ----------
    axis : TimeAxis
        Stress periods of the run. From `Model.time` or `Sim.model`.

    Returns
    -------
    np.ndarray
        End of each period, in s since 1970.
    """
    return axis.ends.astype("datetime64[s]").astype(np.int64)


def _stamp(value: object, name: str) -> np.datetime64:
    """Return a date-like as naive UTC datetime64[s].

    Parameters
    ----------
    value : object
        Anything pandas reads as a timestamp. A zoned value is converted to UTC.
    name : str
        Name of the value in the refusal.

    Returns
    -------
    np.datetime64
        The instant.

    Raises
    ------
    ValueError
        When the value is not a date.
    """
    try:
        ts = pd.Timestamp(value)  # type: ignore[arg-type]
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{name} = {value!r} is not a date") from exc
    if pd.isna(ts):
        raise ValueError(f"{name} = {value!r} is not a date")
    if ts.tzinfo is not None:
        ts = ts.tz_convert("UTC").tz_localize(None)
    return np.datetime64(ts.to_datetime64(), "s")


# %% cutting a window
def parse_step(step_value: object, step_unit: str | None = None) -> tuple[int, str]:
    """Return ``(count, unit)`` of a step, unit one of hour, day, month, year.

    ``("7 days", None)`` and ``(7, "day")`` both read ``(7, "day")``. In a step, ``m`` is a month.

    Parameters
    ----------
    step_value : object
        Positive integer, or text with its unit such as "7 days".
    step_unit : str | None, optional
        Unit of a bare number, such as `day` or `month`, None when the value holds it.

    Returns
    -------
    count : int
        Number of units.
    unit : str
        `hour`, `day`, `month` or `year`.

    Raises
    ------
    ValueError
        When the value is not a positive integer, or the unit is missing, unknown or contradictory.
    """
    if isinstance(step_value, bool) or not isinstance(step_value, int | float | str):
        raise ValueError(f"step_value = {step_value!r} must be a positive integer")
    number, inline = parse(step_value) if isinstance(step_value, str) else (float(step_value), "")
    explicit = (step_unit or "").strip()
    if not inline and not explicit:
        raise ValueError(
            "step_value has no unit; write an inline unit ('1 month') or set step_unit"
        )
    found = set()
    for text in (inline, explicit):
        if text:
            unit = STEP_UNITS.get(text.strip().lower())
            if unit is None:
                raise ValueError(f"step unit {text!r} must be one of: hour, day, month, year")
            found.add(unit)
    if len(found) > 1:
        raise ValueError(f"step_value unit {inline!r} conflicts with step_unit {explicit!r}")
    if number <= 0 or not float(number).is_integer():
        raise ValueError(f"step_value = {step_value!r} must be a positive integer")
    return int(number), found.pop()


def _step_ends(
    start: np.datetime64, end_exclusive: np.datetime64, count: int, unit: str
) -> np.ndarray:
    """Return the edges after ``start`` up to ``end_exclusive``, refusing a remainder.

    Parameters
    ----------
    start : np.datetime64
        Start of the window. From `time._stamp`.
    end_exclusive : np.datetime64
        Exclusive end of the window. Set in `time.axis`.
    count : int
        Number of units in a step. From `time.parse_step`.
    unit : str
        `hour`, `day`, `month` or `year`. From `time.parse_step`.

    Returns
    -------
    np.ndarray
        End of each step, datetime64[s].
    """
    if unit in ("hour", "day"):
        step = count * (3600 if unit == "hour" else 86400)
        total = int((end_exclusive - start) / np.timedelta64(1, "s"))
        periods = -(-total // step)
        if periods * step != total:
            raise _remainder(unit)
        return start + np.arange(1, periods + 1, dtype=np.int64) * np.timedelta64(step, "s")
    months = count * (12 if unit == "year" else 1)
    first = pd.Timestamp(start)
    last = pd.Timestamp(end_exclusive)
    ends: list[np.datetime64] = []
    while not ends or ends[-1] < end_exclusive:
        edge = first + pd.DateOffset(months=months * (len(ends) + 1))
        ends.append(np.datetime64(edge.to_datetime64(), "s"))
    if ends[-1] != np.datetime64(last.to_datetime64(), "s"):
        raise _remainder(unit)
    return np.asarray(ends, dtype="datetime64[s]")


def _remainder(unit: str) -> ValueError:
    """Build the refusal of a window that is not a whole number of steps.

    Parameters
    ----------
    unit : str
        Unit of the step. From `time.parse_step`.

    Returns
    -------
    ValueError
        Error to raise.
    """
    return ValueError(
        f"the window is not a whole number of {unit} steps: end is the last day "
        "included, so the next day must fall on a step edge; change the end or the step"
    )


def axis(
    start: object,
    end_inclusive: object,
    step_value: object,
    step_unit: str | None = None,
    *,
    steady: bool = False,
    first_period_steady: bool = False,
) -> TimeAxis:
    """Cut ``start`` to ``end_inclusive`` into stress periods of one step.

    ``steady`` gives one steady period over the whole window: the step is then not
    read, since several steady periods are the same solve repeated.
    ``first_period_steady`` makes only period 0 steady. A window that is not a whole
    number of steps raises.

    Parameters
    ----------
    start : object
        First instant of the window.
    end_inclusive : object
        Last day of the window, or last hour for an hourly step, included.
    step_value : object
        Length of a period, a number or a text such as "1 month".
    step_unit : str | None, optional
        Unit of a bare `step_value`.
    steady : bool, optional
        True for one steady period over the whole window.
    first_period_steady : bool, optional
        True to make period 0 steady.

    Returns
    -------
    TimeAxis
        Stress periods with one substep each.

    Raises
    ------
    ValueError
        When a date or the step is not valid, the end precedes the start or the window is not a
        whole number of steps.
    """
    t0 = _stamp(start, "start")
    t1 = _stamp(end_inclusive, "end")
    if t1 < t0:
        raise ValueError("end is before start, exchange them")
    count, unit = parse_step(step_value, step_unit)
    end_exclusive = t1 + np.timedelta64(1, "h" if unit == "hour" else "D")
    if steady:
        ends = np.asarray([end_exclusive], dtype="datetime64[s]")
    else:
        ends = _step_ends(t0, end_exclusive, count, unit)
    flags = np.full(ends.size, steady, dtype=bool)
    flags[0] |= first_period_steady
    return TimeAxis(
        start=t0,
        ends=ends,
        steady=flags,
        nstp=np.ones(ends.size, dtype=np.int64),
        tsmult=np.ones(ends.size, dtype=np.float64),
    )


def undated() -> TimeAxis:
    """The axis of a run without dates: one steady period of 1 s from 1970-01-01.

    Returns
    -------
    TimeAxis
        Axis flagged as not dated.
    """
    t0 = np.datetime64("1970-01-01T00:00:00", "s")
    return TimeAxis(
        start=t0,
        ends=np.asarray([t0 + np.timedelta64(1, "s")]),
        steady=np.ones(1, dtype=bool),
        nstp=np.ones(1, dtype=np.int64),
        tsmult=np.ones(1, dtype=np.float64),
        dated=False,
    )


# %% options
class TimeOptions(Options):
    """The keys of [run] that cut the time: the window, its step and the regime.

    A run without `start` is one steady state with no date.
    """

    start: dt.datetime | None = user(
        None,
        unset="one steady state without a date",
        description="First instant of the run.",
        examples=[dt.date(2018, 1, 1)],
    )
    end: dt.datetime | None = user(
        None,
        unset="one steady state without a date",
        description="Last day of the run, or its last hour. It is played whole.",
        examples=[dt.date(2020, 12, 31)],
    )
    step: str = user(
        "1 day",
        words="time step stress period daily monthly yearly hourly perlen",
        description="Length of a period, in hours, days, months or years. The recharge and the "
        "other forcings are constant during a period, and the results are written at its end.",
        examples=["1 month"],
    )
    regime: Literal["steady", "transient"] | None = user(
        None,
        unset="transient with dates, steady without",
        description="Whether the aquifer stores water between two periods. With dates and "
        "`steady`, each period is a steady state of its own.",
    )
    first_period: Literal["steady", "transient"] = Field(
        "steady",
        description="Regime of the first period of a transient run. A steady one gives the run a "
        "water table in balance with its first recharge.",
    )
    substeps: int = user(
        1,
        gt=0,
        words="time step nstp",
        description="Steps the solver takes in one period. More steps follow a fast change better "
        "and cost as much more time.",
    )
    outside_record: Literal["refuse", "warn", "ignore"] = Field(
        "refuse",
        description="What to do when a record does not cover every period of the run.",
    )

    @model_validator(mode="after")
    def _the_window(self) -> TimeOptions:
        """A run with dates has both `start` and `end`."""
        if (self.start is None) != (self.end is None):
            raise ValueError("a run with dates needs both start and end")
        if self.regime is None:
            self.__dict__["regime"] = "steady" if self.start is None else "transient"
        return self


def axis_of(options: TimeOptions) -> TimeAxis:
    """The periods of a run, or its single undated one when it has no start.

    Parameters
    ----------
    options : TimeOptions
        Time keys, from `[run]`.

    Returns
    -------
    TimeAxis
        Stress periods with the substeps of the options.
    """
    if options.start is None:
        return undated()
    a = axis(
        options.start,
        options.end,
        options.step,
        steady=options.regime == "steady",
        first_period_steady=options.first_period == "steady",
    )
    if options.substeps == 1:
        return a
    nstp = np.full(a.ends.size, options.substeps, dtype=np.int64)
    return TimeAxis(a.start, a.ends, a.steady, nstp, a.tsmult)


# %% records on the periods
def select(axis: TimeAxis, when: object) -> int:
    """Return the index of the period a date, ``"first"``, ``"last"`` or an index names.

    A date reads the period ``(start, end]`` that holds it. The first edge reads period 0.

    Parameters
    ----------
    axis : TimeAxis
        Stress periods of the run. Set in `runs.run.Run.period`.
    when : object
        Date, `first`, `last` or period index, a negative one counting from the end.

    Returns
    -------
    int
        Index of the period.

    Raises
    ------
    ValueError
        When `when` is not valid, out of range or outside the record.
    """
    n = axis.ends.size
    if isinstance(when, int | np.integer) and not isinstance(when, bool):
        position = int(when) + n if when < 0 else int(when)
        if not 0 <= position < n:
            raise ValueError(f"period index {when} is out of range: the run holds {n} periods")
        return position
    if isinstance(when, str) and when.strip().lower() in ("first", "last"):
        return 0 if when.strip().lower() == "first" else n - 1
    refused = f"{when!r} is not a date (YYYY-MM-DD), 'first', 'last' or a period index"
    if isinstance(when, str) and not when.strip()[:1].isdigit():
        raise ValueError(refused)  # pandas would read "now" as the wall clock
    if not isinstance(when, str | dt.date | pd.Timestamp | np.datetime64):
        raise ValueError(refused)
    instant = _stamp(when, "date")
    edges = _edges(axis)
    if instant < edges[0] or instant > edges[-1]:
        raise ValueError(f"{when} is outside the record, which runs from {edges[0]} to {edges[-1]}")
    return max(int(np.searchsorted(edges, instant, side="left")) - 1, 0)


def _calendar_unit(index: pd.DatetimeIndex) -> str | None:
    """Return "M" or "Y" for a record of one sample per calendar month or year, else None.

    Parameters
    ----------
    index : pd.DatetimeIndex
        Stamps of a record. Set in `time._match` or `time.observed_on_periods`.

    Returns
    -------
    str | None
        `M`, `Y` or None.
    """
    if len(index) < 2 or not (index.is_month_end.all() or index.day.nunique() == 1):
        return None
    steps = np.diff(np.asarray(index.year * 12 + index.month, dtype=int))
    if np.any(steps < 1):
        return None
    if np.median(steps) == 1:
        return "M"
    return "Y" if np.all(steps % 12 == 0) else None


def _sample_spans(
    index: pd.DatetimeIndex,
) -> tuple[
    pd.DatetimeIndex,
    pd.DatetimeIndex | None,
    pd.DatetimeIndex | None,
    np.ndarray | None,
    bool,
]:
    """Return ``(starts, ends, gap_limits, weights, is_calendar)`` for ``index`` (ns, naive UTC).

    In a calendar monthly or yearly record, each sample spans its whole calendar month or year.
    Otherwise, with two or more samples, each sample spans the median spacing of the record.

    Parameters
    ----------
    index : pd.DatetimeIndex
        Sorted stamps of a record, nanoseconds, naive UTC. Set in `time._match` or
        `time.observed_on_periods`.

    Returns
    -------
    starts : pd.DatetimeIndex
        Start of the interval of each sample.
    ends : pd.DatetimeIndex | None
        End of that interval, None for a record of less than two samples without a calendar unit.
    gap_limits : pd.DatetimeIndex | None
        Latest next stamp that leaves no hole, None when `ends` is None.
    weights : np.ndarray | None
        Days of the month or year of each sample, None out of a calendar record.
    is_calendar : bool
        True for one sample per calendar month or year.
    """
    unit = _calendar_unit(index)
    if unit is not None:
        periods = index.to_period(unit)
        span_starts = periods.to_timestamp().as_unit("ns")
        span_ends = (periods + 1).to_timestamp().as_unit("ns")
        gap_limits = (periods + 2).to_timestamp().as_unit("ns")
        weights = (
            np.asarray(index.days_in_month, dtype=float)
            if unit == "M"
            else np.where(index.is_leap_year, 366.0, 365.0)
        )
        return span_starts, span_ends, gap_limits, weights, True
    if len(index) > 1:
        step = pd.Timedelta(int(np.median(np.diff(index.asi8))), unit="ns")
        span_ends = index + step
        return index, span_ends, span_ends + step, None, False
    return index, None, None, None, False


def _match(axis: TimeAxis, stamps: object):
    """Return (inside, fill, uncovered, weights) of a record against the periods.

    A period takes the samples stamped inside it, or else the latest earlier one. A sample
    stands for the interval to the next stamp, the last for the median spacing. In a record
    of one sample per calendar month or year a sample stands for its own month or year.
    A period is uncovered when it lies before the record, when the record stops before the
    period ends, or when a hole longer than one step of the record crosses it.

    Parameters
    ----------
    axis : TimeAxis
        Stress periods of the run.
    stamps : object
        Sorted stamps of the record.

    Returns
    -------
    tuple
        Sample indices stamped in each period, index of the sample held by a period without one (-1
        otherwise), uncovered periods and sample weights (None out of a calendar record).

    Raises
    ------
    ValueError
        When the record is empty or its stamps are not sorted.
    """
    index = pd.DatetimeIndex(stamps)
    if index.tz is not None:
        index = index.tz_convert("UTC").tz_localize(None)
    index = index.as_unit("ns")
    if len(index) == 0:
        raise ValueError("a forcing record needs at least one sample")
    if not index.is_monotonic_increasing:
        raise ValueError("the stamps of a forcing record must be sorted")
    edges = pd.DatetimeIndex(_edges(axis)).as_unit("ns")
    keys, sample_ends, gap_limits, weights, is_calendar = _sample_spans(index)
    inside: list[np.ndarray] = []
    fill = np.full(edges.size - 1, -1, dtype=int)
    uncovered: list[int] = []
    for i, (left, right) in enumerate(zip(edges.asi8[:-1], edges.asi8[1:], strict=True)):
        first = int(np.searchsorted(keys.asi8, left, side="left"))
        stop = int(np.searchsorted(keys.asi8, right, side="left"))
        inside.append(np.arange(first, stop))
        if stop == first:
            if first == 0:
                fill[i] = 0
                uncovered.append(i)
                continue
            held = first - 1
            fill[i] = held
            if sample_ends is not None:
                if first == len(index):
                    if sample_ends.asi8[-1] < right:
                        uncovered.append(i)
                elif sample_ends.asi8[held] < right and keys.asi8[first] > gap_limits.asi8[held]:
                    uncovered.append(i)
            continue
        if sample_ends is None:
            continue
        end_bound = sample_ends.asi8[-1] if is_calendar else gap_limits.asi8[-1]
        if stop == len(index) and end_bound < right:
            uncovered.append(i)
        elif (
            first > 0 and keys.asi8[first] > left and keys.asi8[first] > gap_limits.asi8[first - 1]
        ):
            uncovered.append(i)
        elif stop - first > 1 and np.any(
            keys.asi8[first + 1 : stop] > gap_limits.asi8[first : stop - 1]
        ):
            uncovered.append(i)
    return inside, fill, uncovered, weights


def covers(axis: TimeAxis, stamps: object) -> bool:
    """Return whether a forcing record has a sample in force over every period.

    A period before the first stamp, after the end of the last step, where the record stops
    early, or across a hole longer than one step of the record is not covered.

    Parameters
    ----------
    axis : TimeAxis
        Stress periods of the run.
    stamps : object
        Sorted stamps of the record.

    Returns
    -------
    bool
        True when no period is uncovered.
    """
    return not _match(axis, stamps)[2]


def mean_on_periods(axis: TimeAxis, stamps: object, values: object) -> np.ndarray:
    """Return a record averaged on the periods, first axis of ``values`` being time.

    A period takes the mean of the samples stamped in it, weighted by the days of their
    month or year in a calendar record. A period with none takes the latest earlier sample
    (the first sample if the period lies before the record), whether it is covered or not.

    Parameters
    ----------
    axis : TimeAxis
        Stress periods of the run.
    stamps : object
        Sorted stamps of the record.
    values : object
        Samples of the record, time on the first axis.

    Returns
    -------
    np.ndarray
        One mean per period, time on the first axis.

    Raises
    ------
    ValueError
        When the values and stamps differ in number, or the record is empty or unsorted.
    """
    data = np.asarray(values, dtype=float)
    inside, fill, _, weights = _match(axis, stamps)
    if data.shape[0] != len(pd.DatetimeIndex(stamps)):
        raise ValueError(f"{data.shape[0]} values for {len(pd.DatetimeIndex(stamps))} stamps")
    out = np.empty((len(inside), *data.shape[1:]), dtype=float)
    for i, taken in enumerate(inside):
        if taken.size == 0:
            out[i] = data[fill[i]]
        elif weights is None or taken.size == 1:
            out[i] = data[taken].mean(axis=0)
        else:
            out[i] = np.average(data[taken], axis=0, weights=weights[taken])
    return out


def observed_on_periods(
    starts: object, ends: object, stamps: object, values: object, how: Literal["mean", "point"]
) -> np.ndarray:
    """An observed record on the saved steps of a run, NaN where it says nothing about a step.

    A step goes from its start to its end; a monthly or yearly sample spans its whole calendar
    month or year (start- or end-stamped), and any other sample stands for the interval from its
    stamp to the next one. `"mean"` is for a flux: a step takes the mean of the samples stamped
    in it, else the sample whose own interval holds the whole step, a monthly mean on a daily
    run for instance. `"point"` is for a state at the end of the step, a head or a stage: a
    record finer than the steps is averaged from halfway to the step before to halfway to the
    next one, another one gives its nearest sample, one step away at most. The samples without
    a value are left out first.

    Parameters
    ----------
    starts : object
        Start of each saved step.
    ends : object
        End of each saved step.
    stamps : object
        Stamps of the observed record.
    values : object
        Observed value at each stamp. Set in `runs.score.observed_on`.
    how : Literal['mean', 'point']
        `mean` for a flux, `point` for a state at the end of the step. From `runs.score.how_of`.

    Returns
    -------
    np.ndarray
        One value per step, NaN where the record says nothing.
    """
    starts, ends = (np.asarray(edge, dtype="datetime64[s]") for edge in (starts, ends))
    data = np.asarray(values, dtype=float)
    index = pd.DatetimeIndex(stamps)
    if index.tz is not None:
        index = index.tz_convert("UTC").tz_localize(None)
    kept = np.isfinite(data)
    order = np.argsort(index[kept], kind="stable")
    index, data = index[kept][order].as_unit("s"), data[kept][order]
    out = np.full(ends.size, np.nan)
    if not data.size or not ends.size:
        return out
    if how == "mean":
        n = ends.size
        steps = TimeAxis(starts[0], ends, np.zeros(n, bool), np.ones(n, np.int64), np.ones(n))
        inside, fill, _, _ = _match(steps, index)
        sample_starts, sample_ends, _, _, _ = _sample_spans(index.as_unit("ns"))
        span_starts = sample_starts.to_numpy("datetime64[s]")
        span_ends = span_starts if sample_ends is None else sample_ends.to_numpy("datetime64[s]")
        out = mean_on_periods(steps, index, data)
        for i, taken in enumerate(inside):
            if taken.size == 0:
                k = fill[i]
                held = span_starts[k] <= starts[i] and span_ends[k] >= ends[i]
                out[i] = out[i] if held else np.nan
        return out
    at, instants = index.asi8, ends.astype(np.int64)
    step = float(np.median((ends - starts).astype(np.int64)))
    spacing = float(np.median(np.diff(at))) if at.size > 1 else np.inf
    if spacing < step:
        halves = np.diff(instants) / 2.0
        before = instants - np.concatenate([halves[:1] if halves.size else [step / 2], halves])
        after = instants + np.concatenate([halves, halves[-1:] if halves.size else [step / 2]])
        first, stop = np.searchsorted(at, before), np.searchsorted(at, after)
        for i in np.flatnonzero(stop > first):
            out[i] = data[first[i] : stop[i]].mean()
        return out
    right = np.clip(np.searchsorted(at, instants), 0, at.size - 1)
    left = np.maximum(right - 1, 0)
    nearest = np.where(np.abs(at[left] - instants) <= np.abs(at[right] - instants), left, right)
    close = np.abs(at[nearest] - instants) <= step
    out[close] = data[nearest[close]]
    return out


# %% registry
# Spellings of a step unit. "m" is a month here, as in the [run] step.
STEP_UNITS: dict[str, str] = {
    "h": "hour",
    "hr": "hour",
    "hrs": "hour",
    "hour": "hour",
    "hours": "hour",
    "d": "day",
    "day": "day",
    "days": "day",
    "m": "month",
    "mo": "month",
    "mon": "month",
    "month": "month",
    "months": "month",
    "y": "year",
    "yr": "year",
    "yrs": "year",
    "year": "year",
    "years": "year",
}
