"""A measured series against the simulated one, for any variable `Run.score` reads.

The pairs come from `pairs_of`, which reads a run the way `runs/score.py` reads it for a score, so
the numbers on these figures are the ones `run.score` gives. A value of the run covers a whole
period: the residuals are drawn at the end of their period, and the scores read the pairs, not the
raw record.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from typing import Annotated

import numpy as np
import pandas as pd
from matplotlib.axes import Axes
from matplotlib.figure import Figure

from hydromodpy.errors import DisplayError
from hydromodpy.fields import SERIES
from hydromodpy.options import expert
from hydromodpy.runs.run import Run
from hydromodpy.runs.score import CATCHMENT, Pairs, compared, record_of, score_pairs

from . import theme
from .quantities import KNOWN, shown
from .timeseries import (
    DAY_S,
    SCORES,
    checked_period,
    days_axis,
    on_axis,
    score_text,
    series_table,
    simulated_label,
    time_bounds_of,
)

Variable = Annotated[str, "a variable `run.score` reads: discharge, head, stage, ...", KNOWN]
Period = Annotated[tuple[str, str] | None, "two days, both included, that cut the steps"]
Station = Annotated[str | None, "the station of the record, the single one of the run when unset"]
At = Annotated[tuple[float, float] | None, "coordinates of a gauge inside the catchment"]
Snap = Annotated[float | None, "metres searched around the gauge to snap it to a cell"]

MaxBins = Annotated[int, "largest number of classes of a histogram", expert(ge=1)]

MAX_STEP_DAYS = 31
"""The longest month, in days: a longer step has no month of its own."""


@dataclass(frozen=True)
class Comparison:
    """A measured series against the simulated one, on the steps that hold both.

    `pairs` is what `Run.score` reads. `kept` marks the saved steps that hold a pair, `starts` and
    `ends` give them on the axis of the figure (dates, or days since the start of a run without
    dates).

    Parameters
    ----------
    pairs : Pairs
        Simulated and measured values that `Run.score` reads.
    kept : np.ndarray
        Boolean array over the saved steps, True where a step holds a pair.
    starts : np.ndarray
        Start of each saved step on the axis of the figure, a date or days since the start of the
        run.
    ends : np.ndarray
        End of each saved step on the same axis.
    dated : bool
        True when the run has dates.
    variable : str
        Name of the compared variable.
    station : str | None
        Station of the record, None when none was named.
    at_outlet : bool
        True when a named gauge is compared with the discharge of the outlet.
    """

    pairs: Pairs
    kept: np.ndarray
    starts: np.ndarray
    ends: np.ndarray
    dated: bool
    variable: str
    station: str | None
    at_outlet: bool  # a named gauge compared with the discharge of the outlet

    @property
    def simulated_label(self) -> str:
        """The legend of the simulated values."""
        return "simulated at the outlet" if self.at_outlet else "simulated"


def pairs_of(
    run: Run,
    variable: Variable = "discharge",
    *,
    station: Station = None,
    observed: pd.Series | None = None,
    period: Period = None,
    at: At = None,
    snap: Snap = None,
) -> Comparison:
    """The pairs of a variable of a run, read the way `Run.score` reads them (`runs/score.py`).

    `observed` is a series in SI with its dates, the record the run keeps when unset. `at` gives
    the coordinates of a gauge inside the catchment, `snap` the metres searched around it.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    variable : Variable, optional
        Variable `run.score` reads, such as discharge, head or stage.
    station : Station, optional
        Station of the record, None for the single one of the run.
    observed : pd.Series | None, optional
        Measured series in SI with its dates, None for the record the run keeps.
    period : Period, optional
        Two days, both included, that cut the steps.
    at : At, optional
        (x, y) coordinates of a gauge inside the catchment.
    snap : Snap, optional
        Distance searched around the gauge to snap it to a cell, in m.

    Returns
    -------
    Comparison
        The pairs and the steps that hold them.
    """
    period = checked_period(run, period)
    if observed is None and station is not None:
        name = str(station)
        if name == CATCHMENT or name.startswith("lake:"):
            # the record of the catchment is the one of its single gauge, the one of a lake the
            # one of the single lake, whatever the names they carry, as `Run.score` reads them
            observed = record_of(run, variable, None)
            if name.startswith("lake:"):
                station = name[5:]
    measured, values = compared(run, variable, station, observed, period, at, snap)
    pairs = measured.against(values)
    kept = np.isfinite(measured.values) & np.isfinite(values)
    starts, ends, dated = time_bounds_of(run)
    axis_start, axis_end = on_axis(starts, ends, dated)
    at_outlet = (
        variable == "discharge" and at is None and snap is None and station not in (None, CATCHMENT)
    )
    return Comparison(pairs, kept, axis_start, axis_end, dated, variable, station, at_outlet)


def scores_of(comparison: Comparison) -> dict[str, float]:
    """The scores of the pairs, the ones `run.score` gives on the same reading.

    Parameters
    ----------
    comparison : Comparison
        Pairs of one variable, from `figures.comparison.pairs_of`.

    Returns
    -------
    dict[str, float]
        Score of the pairs by metric name.
    """
    return {name: score_pairs(name, comparison.pairs) for name in SCORES}


# -- the figures ------------------------------------------------------------------------------


def residuals(
    run: Run,
    variable: Variable = "discharge",
    *,
    station: Station = None,
    period: Period = None,
    at: At = None,
    snap: Snap = None,
    max_bins: MaxBins = 12,
    width: theme.Width = "double",
    style: theme.Look = theme.Style(),
) -> Figure:
    """Simulated minus observed along time, and their distribution beside it.

    The line breaks at the periods without a pair. The scores of the pairs are written on the
    time panel; they are the ones of `run.score`.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    variable : Variable, optional
        Variable `run.score` reads, such as discharge, head or stage.
    station : Station, optional
        Station of the record, None for the single one of the run.
    period : Period, optional
        Two days, both included, that cut the steps.
    at : At, optional
        (x, y) coordinates of a gauge inside the catchment.
    snap : Snap, optional
        Distance searched around the gauge to snap it to a cell, in m.
    max_bins : MaxBins, optional
        Largest number of classes of the histogram.
    width : theme.Width, optional
        Width on the page, "single", "medium" or "double".
    style : theme.Look, optional
        Look shared by every figure, the keys of `[figures.style]`.

    Returns
    -------
    Figure
        The matplotlib figure.
    """
    comparison = pairs_of(run, variable, station=station, period=period, at=at, snap=snap)
    how = shown(variable)
    error = np.full(comparison.ends.size, np.nan)
    error[comparison.kept] = (comparison.pairs.simulated - comparison.pairs.observed) * how.factor
    fig, axes = theme.new_figure(
        width, 0.42, 1, 2, style=style, gridspec_kw={"width_ratios": [2, 1]}
    )
    along, beside = axes[0]
    along.plot(
        comparison.ends,
        error,
        "o-",
        color=style.colours.simulated,
        markersize=3,
        linewidth=style.data_line_width,
        label=f"{comparison.simulated_label} - observed",
    )
    along.axhline(0.0, color=style.colours.reference, linewidth=style.line_width)
    theme.dress(along, ylabel=f"Residual ({how.unit})" if how.unit else "Residual")
    theme.title(along, right=score_text(scores_of(comparison)))
    theme.legend(along)
    if not comparison.dated:
        days_axis(along)
    held = error[np.isfinite(error)]
    beside.hist(
        held,
        bins=min(max_bins, max(3, held.size // 2)),
        weights=np.full(held.size, 100.0 / held.size),
        color=style.colours.simulated,
    )
    theme.dress(
        beside,
        xlabel=f"Residual ({how.unit})" if how.unit else "Residual",
        ylabel="Share (%)",
    )
    return theme.signed(fig, run)


def observed_against_simulated(
    run: Run,
    variable: Variable = "discharge",
    *,
    station: Station = None,
    period: Period = None,
    at: At = None,
    snap: Snap = None,
    width: theme.Width = "single",
    style: theme.Look = theme.Style(),
) -> Figure:
    """One point per period, the observed on x and the simulated on y, the 1:1 line and the scores.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    variable : Variable, optional
        Variable `run.score` reads, such as discharge, head or stage.
    station : Station, optional
        Station of the record, None for the single one of the run.
    period : Period, optional
        Two days, both included, that cut the steps.
    at : At, optional
        (x, y) coordinates of a gauge inside the catchment.
    snap : Snap, optional
        Distance searched around the gauge to snap it to a cell, in m.
    width : theme.Width, optional
        Width on the page, "single", "medium" or "double".
    style : theme.Look, optional
        Look shared by every figure, the keys of `[figures.style]`.

    Returns
    -------
    Figure
        The matplotlib figure.
    """
    comparison = pairs_of(run, variable, station=station, period=period, at=at, snap=snap)
    how = shown(variable)
    measured = comparison.pairs.observed * how.factor
    simulated_values = comparison.pairs.simulated * how.factor
    fig, axes = theme.new_figure(width, 0.8, style=style)
    ax = axes[0, 0]
    ax.plot(measured, simulated_values, ".", color=style.colours.simulated, markersize=4)
    low = float(min(measured.min(), simulated_values.min()))
    high = float(max(measured.max(), simulated_values.max()))
    ax.plot(
        [low, high],
        [low, high],
        color=style.colours.reference,
        linewidth=style.line_width,
        label="1:1",
    )
    theme.dress(
        ax,
        xlabel=f"Observed {how.title[0].lower()}{how.title[1:]}",
        ylabel=f"{comparison.simulated_label.capitalize()} {how.title[0].lower()}{how.title[1:]}",
    )
    theme.title(ax, right=score_text(scores_of(comparison)))
    theme.legend(ax)
    return theme.signed(fig, run)


def duration_curve(
    run: Run,
    variable: Variable = "discharge",
    *,
    station: Station = None,
    period: Period = None,
    at: At = None,
    snap: Snap = None,
    width: theme.Width = "single",
    style: theme.Look = theme.Style(),
) -> Figure:
    """The flow duration curve, simulated and observed.

    Each value is drawn against the share of the steps that reach it, on a log axis when every
    value is positive.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    variable : Variable, optional
        Variable `run.score` reads, such as discharge, head or stage.
    station : Station, optional
        Station of the record, None for the single one of the run.
    period : Period, optional
        Two days, both included, that cut the steps.
    at : At, optional
        (x, y) coordinates of a gauge inside the catchment.
    snap : Snap, optional
        Distance searched around the gauge to snap it to a cell, in m.
    width : theme.Width, optional
        Width on the page, "single", "medium" or "double".
    style : theme.Look, optional
        Look shared by every figure, the keys of `[figures.style]`.

    Returns
    -------
    Figure
        The matplotlib figure.
    """
    comparison = pairs_of(run, variable, station=station, period=period, at=at, snap=snap)
    how = shown(variable)
    fig, axes = theme.new_figure(width, 0.6, style=style)
    ax = axes[0, 0]
    sources = (
        (comparison.pairs.simulated, style.colours.simulated, comparison.simulated_label),
        (comparison.pairs.observed, style.colours.observed, "observed"),
    )
    for values, colour, label in sources:
        share_of(ax, values * how.factor, None, colour, label)
    positive = bool(
        (comparison.pairs.simulated > 0).all() and (comparison.pairs.observed > 0).all()
    )
    ax.set_yscale("log" if positive else "linear")
    theme.dress(ax, xlabel="Exceedance (% of the steps)", ylabel=how.title)
    theme.legend(ax)
    return theme.signed(fig, run)


def months(
    run: Run,
    variable: Variable = "discharge",
    *,
    station: Station = None,
    period: Period = None,
    at: At = None,
    snap: Snap = None,
    width: theme.Width = "single",
    style: theme.Look = theme.Style(),
) -> Figure:
    """The mean of each month of the year, simulated and observed.

    The band goes from the lowest to the highest year. A run of one year has no band.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    variable : Variable, optional
        Variable `run.score` reads, such as discharge, head or stage.
    station : Station, optional
        Station of the record, None for the single one of the run.
    period : Period, optional
        Two days, both included, that cut the steps.
    at : At, optional
        (x, y) coordinates of a gauge inside the catchment.
    snap : Snap, optional
        Distance searched around the gauge to snap it to a cell, in m.
    width : theme.Width, optional
        Width on the page, "single", "medium" or "double".
    style : theme.Look, optional
        Look shared by every figure, the keys of `[figures.style]`.

    Returns
    -------
    Figure
        The matplotlib figure.

    Raises
    ------
    DisplayError
        When the run has no dates or a step is longer than 31 days.
    """
    starts, ends, dated = time_bounds_of(run)
    if not dated:
        raise DisplayError(
            f"{run.name} has no dates, so it has no months: give [run] start and end",
            code="E700",
        )
    lengths = (ends - starts) / DAY_S
    if lengths.max() > MAX_STEP_DAYS:
        raise DisplayError(
            f"{run.name} has a step of {lengths.max():g} days, longer than the {MAX_STEP_DAYS} days "
            "of a month: the regime of the year cannot be drawn",
            code="E700",
        )
    comparison = pairs_of(run, variable, station=station, period=period, at=at, snap=snap)
    how = shown(variable)
    # a period belongs to the month it starts in
    years = comparison.starts.astype("datetime64[Y]").astype(int) + 1970
    month_of = comparison.starts.astype("datetime64[M]").astype(int) % 12 + 1
    kept = comparison.kept
    many_years = np.unique(years[kept]).size > 1
    axis = np.arange(1, 13)
    fig, axes = theme.new_figure(width, 0.6, style=style)
    ax = axes[0, 0]
    sources = (
        (comparison.pairs.simulated, style.colours.simulated, comparison.simulated_label),
        (comparison.pairs.observed, style.colours.observed, "observed"),
    )
    for values, colour, label in sources:
        mean, low, high = regime_of(values * how.factor, years[kept], month_of[kept])
        if many_years:
            ax.fill_between(axis, low, high, color=colour, alpha=0.2, linewidth=0)
        ax.plot(
            axis,
            mean,
            "o-",
            color=colour,
            markersize=3,
            linewidth=style.data_line_width,
            label=label,
        )
    ax.set_xticks(axis, labels=[calendar.month_abbr[month] for month in axis])
    theme.dress(ax, ylabel=how.title)
    theme.legend(ax)
    return theme.signed(fig, run)


def regime_of(values: np.ndarray, years: np.ndarray, months: np.ndarray) -> tuple[np.ndarray, ...]:
    """The mean of each month over the years, and the lowest and the highest year, per month.

    Each year gives one mean per month first, so a year with several steps of one month counts
    once, and the band is the spread between the years, not between the steps.

    Parameters
    ----------
    values : np.ndarray
        One value per step. Set in `figures.comparison.months`.
    years : np.ndarray
        Year of each step. Set in `figures.comparison.months`.
    months : np.ndarray
        Month of each step, 1 to 12. Set in `figures.comparison.months`.

    Returns
    -------
    tuple[np.ndarray, ...]
        Three arrays of 12 months, the mean of the yearly means, the lowest and the highest year,
        NaN without a value.
    """
    mean = np.full(12, np.nan)
    low = np.full(12, np.nan)
    high = np.full(12, np.nan)
    for month in range(1, 13):
        yearly = []
        for year in np.unique(years):
            held = values[(years == year) & (months == month)]
            if held.size:
                yearly.append(float(held.mean()))
        if yearly:
            mean[month - 1] = float(np.mean(yearly))
            low[month - 1] = min(yearly)
            high[month - 1] = max(yearly)
    return mean, low, high


def distribution(
    run: Run,
    variable: Variable,
    *,
    station: Annotated[
        str | None, "the station of a series, the single one of the run when unset"
    ] = None,
    observed: Annotated[
        bool, "add the measures as outlined bars, and keep the steps that hold one"
    ] = False,
    cumulative: Annotated[bool, "draw the exceedance curve instead of the histogram"] = False,
    time: Annotated[str, 'the period a field is read at: a date, "first" or "last"'] = "last",
    max_bins: MaxBins = 12,
    width: theme.Width = "single",
    style: theme.Look = theme.Style(),
) -> Figure:
    """The histogram of a series over its steps, or of a field over the cells.

    `cumulative` draws the share of the values at or above each one instead of the histogram.
    A field is read at `time` (the last period by default), one value per cell, weighted by the
    area of the cell. `observed` adds the measures of a series, and both keep the steps that hold one.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    variable : Variable
        Name of a series of `fields.SERIES` or of a field of `fields.FIELDS`.
    station : str | None, optional
        Station of a series, None for the single one of the run.
    observed : bool, optional
        True to add the measures of a series as outlined bars, and keep the steps that hold one.
    cumulative : bool, optional
        True to draw the exceedance curve instead of the histogram.
    time : str, optional
        Period a field is read at, a date, "first" or "last".
    max_bins : MaxBins, optional
        Largest number of classes of the histogram.
    width : theme.Width, optional
        Width on the page, "single", "medium" or "double".
    style : theme.Look, optional
        Look shared by every figure, the keys of `[figures.style]`.

    Returns
    -------
    Figure
        The matplotlib figure.

    Raises
    ------
    DisplayError
        When `station` holds several names, or a field comes with `station` or `observed`.
    """
    from .maps import cell_values

    if station is not None and not isinstance(station, str):
        raise DisplayError(f"distribution takes one station, got {len(station)} names", code="E700")
    how = shown(variable)
    if variable not in SERIES and (station is not None or observed):
        raise DisplayError(
            f"{variable} is a field, drawn over the cells: station and observed go with a series",
            code="E700",
        )
    sources: list[
        tuple[np.ndarray, np.ndarray | None, str, str, bool]
    ] = []  # values, weights, colour, label, outlined
    if variable in SERIES:
        table = series_table(run, variable, station)
        name = next(
            column
            for column in table.columns
            if column not in ("start", "end") and not column.startswith("observed:")
        )
        values = table[name].to_numpy(dtype=float)
        label = simulated_label(table, name)
        comparison = pairs_of(run, variable, station=station) if observed else None
        pairs = None if comparison is None else comparison.pairs
        if comparison is not None:
            values = pairs.simulated  # both on the steps that hold a measure
            label = comparison.simulated_label
        sources.append(
            (
                values[np.isfinite(values)] * how.factor,
                None,
                style.colours.simulated,
                label,
                False,
            )
        )
        if pairs is not None:
            kept = pairs.observed[np.isfinite(pairs.observed)]
            sources.append((kept * how.factor, None, style.colours.observed, "observed", True))
    else:
        active = np.asarray(run.field("cell_activity").values) > 0
        active = active.any(axis=0) if active.ndim == 2 else active
        values = cell_values(run, variable, run.period(time))
        held = np.isfinite(values)
        area = np.asarray(run.field("cell_area").values, dtype=float).reshape(-1)
        sources.append((values[held], area[held], style.colours.simulated, variable, False))
    fig, axes = theme.new_figure(width, 0.6, style=style)
    ax = axes[0, 0]
    if cumulative:
        for values, weights, colour, label, _ in sources:
            share_of(ax, values, weights, colour, label)
        theme.dress(ax, xlabel="Exceedance (% of the weight)", ylabel=how.title)
    else:
        every = np.concatenate([values for values, _, _, _, _ in sources])
        edges = np.histogram_bin_edges(every, bins=min(max_bins, max(3, every.size // 2)))
        for values, weights, colour, label, outlined in sources:
            total = float(np.sum(weights)) if weights is not None else float(values.size)
            weight = (
                np.full(values.size, 100.0 / total) if weights is None else 100.0 * weights / total
            )
            ax.hist(
                values,
                bins=edges,
                weights=weight,
                color=colour,
                label=label,
                histtype="step" if outlined else "bar",
                linewidth=style.data_line_width if outlined else 1.0,
            )
        theme.dress(ax, xlabel=how.title, ylabel="Share (%)")
    theme.legend(ax)
    return theme.signed(fig, run)


def share_of(
    ax: Axes, values: np.ndarray, weights: np.ndarray | None, colour: str, label: str
) -> None:
    """Draw the exceedance curve of one source.

    The values run from the largest to the smallest, against the share of the weight they carry.

    Parameters
    ----------
    ax : Axes
        Axes to draw on. From `figures.theme.new_figure`.
    values : np.ndarray
        Values of the source. Set in `figures.comparison.distribution` or
        `figures.comparison.duration_curve`.
    weights : np.ndarray | None
        Weight of each value, such as the cell areas, None for equal weights. Set in
        `figures.comparison.distribution`.
    colour : str
        Line colour. Set in `figures.comparison.distribution` or
        `figures.comparison.duration_curve`.
    label : str
        Legend label. Set in `figures.comparison.distribution` or
        `figures.comparison.duration_curve`.
    """
    style = theme.style_of(ax)
    order = np.argsort(values)[::-1]
    weight = (
        np.full(values.size, 1.0) if weights is None else np.asarray(weights, dtype=float)[order]
    )
    exceedance = 100.0 * np.cumsum(weight) / float(np.sum(weight))
    ax.plot(exceedance, values[order], color=colour, linewidth=style.data_line_width, label=label)


FIGURES = {
    "distribution": distribution,
    "duration_curve": duration_curve,
    "months": months,
    "observed_against_simulated": observed_against_simulated,
    "residuals": residuals,
}
"""The figures of this family."""
