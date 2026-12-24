"""Series of a run along time, beside what was measured.

A value of the run covers a whole period, so it is drawn as a step from the start to the end of the
period. A measure is averaged over the same periods before it is compared (`runs/score.py`), so the
dots are the numbers the scores read. A run without dates is drawn in days since its start.

`series` reads any variable of the table `timeseries` at one station or several, or a field of the
run reduced over the catchment: summed when it is a flow per cell, averaged over its area otherwise,
and shown as a rate over the area of the zone (mm/day), the way a map shows a flow per cell over the
area of its cell. With a `station`, a field is read at the cell of that station, the one `Run.score`
reads there, with its record; without one, no record is drawn beside a field.
`network_expansion` reads the share of the catchment whose cells flow, the definition the network score
of `runs/network.py` uses.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Any, Literal

import numpy as np
import pandas as pd
from matplotlib.axes import Axes
from matplotlib.figure import Figure

from hydromodpy.budget import catchment_rows
from hydromodpy.errors import ConfigError, DisplayError, NotFoundError, ResultsError
from hydromodpy.fields import FIELDS, SERIES
from hydromodpy.runs.network import flowing_of_run
from hydromodpy.runs.run import Run
from hydromodpy.runs.score import (
    CATCHMENT,
    STATES,
    ground_of_run,
    how_of,
    observed_on,
    outputs_of_run,
    place_of,
    record_of,
    simulated,
    steps_in,
)

from . import theme
from .quantities import KNOWN, Shown, shown
from .zones import zone_area, zone_cells

DAY_S = 86400.0

Stations = Annotated[
    str | Sequence[str] | None, "gauge the run is compared with, several give one panel each"
]
LineScale = Annotated[Literal["linear", "log"], "scale of the values"]
Variable = Annotated[str, "a variable of the table `timeseries`, or a field of the run", KNOWN]
Period = Annotated[tuple[str, str] | None, "two days, both included, that cut the steps"]

SCORES = ("nse", "kge", "pbias")
"""The scores written on a hydrograph, as in most papers: the squared error, the balance of
correlation, spread and mean (Gupta et al. 2009), and the error on the total volume."""


# -- the time axis ----------------------------------------------------------------------------


def saved_bounds_of(run: Run) -> np.ndarray:
    """The start and end of every saved step, as the run stores them.

    Parameters
    ----------
    run : Run
        Run whose `time_bounds` are read.

    Returns
    -------
    np.ndarray
        Start and end of each saved step, dates or seconds, of shape (steps, 2).

    Raises
    ------
    DisplayError
        When the run saved no period.
    """
    data = run.dataset()
    if "time_bounds" not in data:
        raise DisplayError(f"{run.name} saved no period, it has no time bounds", code="E700")
    return np.asarray(data["time_bounds"].values)


def time_bounds_of(run: Run) -> tuple[np.ndarray, np.ndarray, bool]:
    """The start and end of every saved step in seconds since 1970, and whether the run is dated.

    Parameters
    ----------
    run : Run
        Run whose `time_bounds` are read.

    Returns
    -------
    starts : np.ndarray
        Start of each saved step, in s since 1970.
    ends : np.ndarray
        End of each saved step, in s since 1970.
    dated : bool
        True when the run has dates.
    """
    bounds = saved_bounds_of(run)
    if bounds.dtype.kind == "M":
        bounds = bounds.astype("datetime64[s]").astype(np.int64)
    seconds = bounds.astype(np.int64)
    return seconds[:, 0], seconds[:, 1], bool(run.dataset().attrs.get("dated", 1))


def on_axis(starts: np.ndarray, ends: np.ndarray, dated: bool) -> tuple[np.ndarray, np.ndarray]:
    """The time axis of a figure: dates for a dated run, days since its start otherwise.

    Parameters
    ----------
    starts : np.ndarray
        Start of each step, in s since 1970, from `figures.timeseries.time_bounds_of`.
    ends : np.ndarray
        End of each step, in s since 1970, from `figures.timeseries.time_bounds_of`.
    dated : bool
        True when the run has dates, from `figures.timeseries.time_bounds_of`.

    Returns
    -------
    start : np.ndarray
        Start of each step, as dates, or as days since the start of a run without dates.
    end : np.ndarray
        End of each step, as dates, or as days since the start of a run without dates.
    """
    if dated:
        return starts.astype("datetime64[s]"), ends.astype("datetime64[s]")
    return (starts - starts[0]) / DAY_S, (ends - starts[0]) / DAY_S


def middle_of(table: pd.DataFrame) -> np.ndarray:
    """The middle of each period of a table, where a point value is drawn.

    Parameters
    ----------
    table : pd.DataFrame
        Table with the columns `start` and `end` of each period.

    Returns
    -------
    np.ndarray
        Middle of each period.
    """
    return table["start"] + (table["end"] - table["start"]) / 2


def value_columns(table: pd.DataFrame) -> list[str]:
    """The columns of a table that hold a simulated series, one per station.

    Parameters
    ----------
    table : pd.DataFrame
        Table of series, from `figures.timeseries.series_table`.

    Returns
    -------
    list[str]
        Names of the simulated columns, one per station.
    """
    return [
        name
        for name in table.columns
        if name not in ("start", "end") and not name.startswith("observed:")
    ]


def checked_period(run: Run, period: Any) -> Any:
    """The `period` option of a figure, checked: two days, the first not after the second.

    A day that is not a date is refused the way `Run.period` refuses one.

    Parameters
    ----------
    run : Run
        Run named in the refusal.
    period : Any
        Two days (start, end) of the `period` option, or None. Set in `figures.comparison.pairs_of`
        or `figures.timeseries.series_table`.

    Returns
    -------
    Any
        The pair of days as given, or None.

    Raises
    ------
    ConfigError
        When a day is not a date or the end is before the start.
    DisplayError
        When `period` does not hold two days.
    """
    if period is None:
        return None
    try:
        first, last = period
    except (TypeError, ValueError):
        raise DisplayError(
            f"period takes two days, (start, end), got {period!r}", code="E700"
        ) from None
    days = []
    for day in (first, last):
        try:
            stamp = pd.Timestamp(day)
        except (ValueError, TypeError):
            stamp = None
        if stamp is None or pd.isna(stamp):
            raise ConfigError(
                f"{run.name}: {day!r} is not a date (YYYY-MM-DD)", code="E101"
            ) from None
        days.append(stamp)
    if days[0] > days[1]:
        raise ConfigError(
            f"{run.name}: the end {last!r} is before the start {first!r}, exchange them",
            code="E101",
        )
    return first, last


def refuse_one_steady_period(run: Run) -> None:
    """Refuse a run of one steady period: each of its series is one number, read in `budgets`.

    Parameters
    ----------
    run : Run
        Run to check.

    Raises
    ------
    DisplayError
        When the run has one steady period.
    """
    data = run.dataset()
    if "period_steady" in data:
        steady = np.asarray(data["period_steady"].values)
        if steady.size and bool(steady.all()):
            raise DisplayError(
                f"{run.name} has one steady period, so its series are one number each: read them "
                "in the table budgets of the run",
                code="E700",
            )


# -- the numbers: the tables ------------------------------------------------------------------


def series_table(
    run: Run, variable: str, station: Stations = None, period: tuple | None = None
) -> pd.DataFrame:
    """The series of a variable of a run, one row per saved step, in SI.

    Columns: `start` and `end` of the step on the axis of the figure (dates, or days since the start
    of a run without dates), one column per station with the simulated values, and
    `observed:<station>` when the run keeps a record of the variable at that station. A variable of
    the table `timeseries` is read at its stations. A field of `FIELDS` is reduced over the catchment
    by `catchment_series` and stays in SI: a flow per cell summed over the zone is in m3/s. With a
    `station`, a field is read at the cell of that station (the one `Run.score` reads) under a
    column of its name. `period` keeps the steps between two days, both included. The attribute
    `area` is the one a field was read over, in m2: of the zone, or of the cell of the station.
    The attribute `at_outlet` names the columns of a gauge the solver gives no series at: their
    values are the ones of the outlet.

    Parameters
    ----------
    run : Run
        Run whose series is read.
    variable : str
        Variable of the table `timeseries`, or field of the run.
    station : Stations, optional
        Station or stations the series is read at. A field takes one at most.
    period : tuple | None, optional
        Two days, both included, that cut the steps, None for all.

    Returns
    -------
    pd.DataFrame
        Columns `start`, `end`, one per station and `observed:<station>`, in SI, with `dated`,
        `area` (m2) and `at_outlet` in `attrs`.

    Raises
    ------
    DisplayError
        When the run cannot give the series asked for.
    """
    shown(variable)  # refuses an unknown variable
    refuse_one_steady_period(run)
    period = checked_period(run, period)
    starts, ends, dated = time_bounds_of(run)
    starts_at, ends_at = starts.astype("datetime64[s]"), ends.astype("datetime64[s]")
    kept = steps_in(starts_at, ends_at, how_of(variable), period)
    if period is not None and not kept.any():
        raise DisplayError(
            f"no step of {run.name} falls between {period[0]} and {period[1]}", code="E700"
        )
    axis_start, axis_end = on_axis(starts, ends, dated)
    table = pd.DataFrame({"start": axis_start[kept], "end": axis_end[kept]})
    table.attrs["dated"] = dated
    if variable in SERIES:
        frame, gauges = run.table("timeseries"), _gauges_of(run, variable)
        table.attrs["at_outlet"] = []
        for name in _stations_of(run, variable, station):
            rows = frame[frame["variable"] == variable].sort_values("timestep")
            kept_at = rows["station_id"].astype(str)
            # a gauge that is no station of the solver measures the discharge of the catchment
            if not (kept_at == name).any() and name != CATCHMENT:
                table.attrs["at_outlet"].append(name)
                name_read = CATCHMENT
            else:
                name_read = name
            rows = rows[kept_at == name_read]
            table[name] = rows["value"].to_numpy(dtype=float)[kept]
            # a catchment with several gauges is drawn alone, unless one of them is named
            alone = len(gauges) == 1 and (name == CATCHMENT or name.startswith("lake:"))
            if dated and (name in gauges or alone):
                measured = record_on(run, variable, name, starts_at, ends_at, period)
                if measured is not None:
                    table[f"observed:{name}"] = measured[kept]
    elif station is None:
        table[variable] = catchment_series(run, variable)[kept]
        table.attrs["area"] = zone_area(run)
    else:
        if not isinstance(station, str):
            raise DisplayError(
                f"a field is drawn at one station, got {len(station)} names", code="E700"
            )
        measured, values, cell = _at_station(run, variable, station, period, starts_at, ends_at)
        table[str(station)] = values[kept]
        table.attrs["area"] = float(run.grid().area[cell])
        if measured is not None:
            table[f"observed:{str(station)}"] = measured[kept]
    return table


def simulated_label(table: pd.DataFrame, name: str) -> str:
    """The legend of a simulated column: a gauge may stand above the outlet it is compared with.

    Parameters
    ----------
    table : pd.DataFrame
        Table of series, from `figures.timeseries.series_table`.
    name : str
        Name of the simulated column.

    Returns
    -------
    str
        Legend of the column, which says when its values are the ones of the outlet.
    """
    return "simulated at the outlet" if name in table.attrs.get("at_outlet", ()) else "simulated"


def shown_factor(table: pd.DataFrame, how: Shown) -> float:
    """Compute the factor from SI to the unit of the figure.

    A flow per cell is a rate over the area it was summed over, as `maps.in_shown_unit` divides the
    flow of a cell by the area of its cell.

    Parameters
    ----------
    table : pd.DataFrame
        Table of series with its `area`, from `figures.timeseries.series_table`.
    how : Shown
        How the variable is drawn, from `figures.quantities.shown`.

    Returns
    -------
    float
        Multiplier of the SI values.
    """
    return how.factor / table.attrs["area"] if how.per_area else how.factor


def catchment_series(run: Run, variable: str) -> np.ndarray:
    """A field of a run reduced over the catchment, one value per saved step, in SI.

    A flow per cell (m3/s, `reduction="sum"`) is summed over the layers and the cells that drain to
    the outlet, as the table `budgets` does. Any other field is the mean over the same cells,
    weighted by their area, so a mask gives the share of the catchment it covers.

    Parameters
    ----------
    run : Run
        Run whose field is read.
    variable : str
        Name of a field that varies in time and has a value per cell.

    Returns
    -------
    np.ndarray
        One value per saved step, in SI.

    Raises
    ------
    DisplayError
        When the field does not vary in time or has no value per cell.
    """
    field = run.field(variable)
    if "time" not in field.dims:
        raise DisplayError(
            f"{variable} does not vary in time, a series cannot show it: draw a map of it",
            code="E700",
        )
    if "face" not in field.dims:
        raise DisplayError(
            f"{variable} has no value per cell, a series cannot show it: draw a map of it",
            code="E700",
        )
    values = np.asarray(field.values, dtype=float)
    cells = zone_cells(run)
    space = tuple(range(1, values.ndim))  # the layers and the cells of the field
    if FIELDS[variable].reduction == "sum":
        return np.nansum(values * cells, axis=space)
    area = np.asarray(run.field("cell_area").values, dtype=float).reshape(-1)
    weights = np.broadcast_to(area * cells, values.shape[1:])
    held = np.isfinite(values)
    total = np.nansum(np.where(held, values, 0.0) * weights, axis=space)
    return total / np.nansum(np.where(held, weights, 0.0), axis=space)


def hydrograph_table(run: Run, station: str | None = None) -> pd.DataFrame:
    """The discharge at the outlet and its measure, m3/s, and the recharge of the catchment, m/s.

    One row per period, with its `start` and its `end` on the axis of the figure (dates, or days
    since the start of a run without dates). `observed` is absent when the run keeps no discharge
    record, has no dates to put a record on, or the record does not overlap the run.

    Parameters
    ----------
    run : Run
        Run whose discharge and recharge are read.
    station : str | None, optional
        Gauge whose record is read, None for the single one of the run.

    Returns
    -------
    pd.DataFrame
        Columns `start`, `end`, `discharge` (m3/s), `recharge` (m/s) and `observed` when a record
        overlaps the run.

    Raises
    ------
    NotFoundError
        When a station is named and the run keeps no record.
    """
    if station is not None and "records" not in run.tables():
        raise NotFoundError(f"{run.name} keeps no record, so none of {station}", code="E002")
    starts, ends, dated = time_bounds_of(run)
    axis_start, axis_end = on_axis(starts, ends, dated)
    table = pd.DataFrame({"start": axis_start, "end": axis_end})
    table.attrs["dated"] = dated
    table["discharge"] = run.series("discharge", CATCHMENT).to_numpy()
    table["recharge"] = catchment_recharge(run)
    if dated:
        measured = record_on(
            run,
            "discharge",
            station,
            starts.astype("datetime64[s]"),
            ends.astype("datetime64[s]"),
            None,
        )
        if measured is not None:
            table["observed"] = measured
    return table


def network_expansion_table(run: Run) -> pd.DataFrame:
    """The share of the area of the catchment whose cells flow, one row per saved step.

    A cell flows when the release routed down to it reaches the visible flow of
    `runs/network_options.py` (1 L/s), the rule the network score reads. Columns: `start` and `end`
    on the axis of the figure, and `share` in [0, 1].

    Parameters
    ----------
    run : Run
        Run whose flowing cells are read.

    Returns
    -------
    pd.DataFrame
        Columns `start`, `end` and `share` in [0, 1].
    """
    starts, ends, dated = time_bounds_of(run)
    axis_start, axis_end = on_axis(starts, ends, dated)
    flowing, _ = flowing_of_run(run)
    area = np.asarray(run.field("cell_area").values, dtype=float).reshape(-1) * zone_cells(run)
    table = pd.DataFrame(
        {"start": axis_start, "end": axis_end, "share": flowing @ area / area.sum()}
    )
    table.attrs["dated"] = dated
    return table


def _gauges_of(run: Run, variable: str) -> list[str]:
    """The stations whose record of a variable the run keeps.

    Parameters
    ----------
    run : Run
        Run whose table `records` is read.
    variable : str
        Name of the variable.

    Returns
    -------
    list[str]
        Sorted stations whose record of the variable the run keeps.
    """
    if "records" not in run.tables():
        return []
    frame = run.table("records")
    kept = frame["variable"] == STATES.get(variable, variable)
    return sorted(frame.loc[kept, "station_id"].astype(str).unique())


def _stations_of(run: Run, variable: str, station: Stations) -> list[str]:
    """The stations a series is read at, checked against the table `timeseries`.

    Parameters
    ----------
    run : Run
        Run whose table `timeseries` is read.
    variable : str
        Name of the variable.
    station : Stations
        Station or stations asked for, None for the only one.

    Returns
    -------
    list[str]
        Names of the stations to read.

    Raises
    ------
    DisplayError
        When `station` is an empty list.
    NotFoundError
        When a station is unknown, or none is named and the run has not exactly one.
    """
    frame = run.table("timeseries") if "timeseries" in run.tables() else None
    known = (
        []
        if frame is None
        else sorted(frame.loc[frame["variable"] == variable, "station_id"].astype(str).unique())
    )
    if station is None:
        if len(known) != 1:
            raise NotFoundError(
                f"{variable} at which station? {run.name} has {', '.join(known) or 'no station'}",
                code="E002",
            )
        return known
    names = [station] if isinstance(station, str) else [str(one) for one in station]
    if not names:
        raise DisplayError("station takes one name or several, got none", code="E700")
    # the discharge of the catchment is compared with any gauge
    named = _gauges_of(run, variable) if variable == "discharge" and known else []
    missing = [name for name in names if name not in (*known, *named)]
    if missing:
        raise NotFoundError(
            f"{run.name} has no {variable} at {', '.join(missing)}, it has it at "
            f"{', '.join([*known, *named])}",
            code="E002",
        )
    return names


def record_on(
    run: Run, variable: str, station: str | None, starts: np.ndarray, ends: np.ndarray, period
) -> np.ndarray | None:
    """Read the record of a variable on the steps of a run.

    The record of the catchment is the one of its single gauge and the one of a lake the one of its
    single lake, whatever the names they carry, as `Run.score` reads them.

    Parameters
    ----------
    run : Run
        Run that holds the record.
    variable : str
        Name of the variable.
    station : str | None
        Station of the record, None for the single one.
    starts : np.ndarray
        Start of each step as datetime64, from `figures.timeseries.time_bounds_of`.
    ends : np.ndarray
        End of each step as datetime64, from `figures.timeseries.time_bounds_of`.
    period : tuple | None
        Two days that cut the steps, None for all. Set in `figures.timeseries.series_table`.

    Returns
    -------
    np.ndarray | None
        Record on each step, None when the run keeps none of the variable or it does not overlap the
        steps.
    """
    name = None if station is None else str(station)
    if name is not None and (name == CATCHMENT or name.startswith("lake:")):
        name = None
    frame = run.table("records") if "records" in run.tables() else None
    kind = STATES.get(variable, variable)
    if frame is None or not bool((frame["variable"] == kind).any()):
        return None  # the run keeps no record of the variable
    record = record_of(run, variable, name)  # refuses a station the run has not
    try:
        return observed_on(starts, ends, variable, record, period).values
    except ResultsError:
        return None  # the record does not overlap the steps of the run


def _at_station(
    run: Run, variable: str, station: str, period, starts: np.ndarray, ends: np.ndarray
) -> tuple[np.ndarray | None, np.ndarray, int]:
    """Read a field at the cell of a station, with its record.

    The cell is the one `Run.score` reads there.

    Parameters
    ----------
    run : Run
        Run whose field is read.
    variable : str
        Name of the field.
    station : str
        Name of a gauge or of a followed point.
    period : tuple | None
        Two days that cut the record, None for all. Set in `figures.timeseries.series_table`.
    starts : np.ndarray
        Start of each step as datetime64, from `figures.timeseries.time_bounds_of`.
    ends : np.ndarray
        End of each step as datetime64, from `figures.timeseries.time_bounds_of`.

    Returns
    -------
    measured : np.ndarray | None
        Record on the steps, None when the run keeps none that overlaps them.
    values : np.ndarray
        Simulated value of each step.
    cell : int
        Cell of the station.
    """
    place = place_of(ground_of_run(run), variable, station, _position_of(run, station))
    values = simulated(outputs_of_run(run), variable, place)
    held = station in _gauges_of(run, variable)
    measured = record_on(run, variable, station, starts, ends, period) if held else None
    return measured, values, place.cell[1]


def _position_of(run: Run, station: str) -> tuple[float, float]:
    """Where a gauge or a followed point of the run stands, m.

    Parameters
    ----------
    run : Run
        Run whose tables `records` and `stations` are read.
    station : str
        Name of a gauge or of a followed point.

    Returns
    -------
    x : float
        x of the station, in m.
    y : float
        y of the station, in m.

    Raises
    ------
    NotFoundError
        When no table holds the station.
    """
    known: list[str] = []
    for name in ("records", "stations"):
        if name not in run.tables():
            continue
        rows = run.table(name)
        found = rows[rows["station_id"].astype(str) == station]
        if len(found):
            return float(found["x"].iloc[0]), float(found["y"].iloc[0])
        known += [one for one in rows["station_id"].astype(str).unique() if one not in known]
    raise NotFoundError(
        f"{run.name} has no station {station}, it has {', '.join(known) or 'none'}", code="E002"
    )


# -- the figures ------------------------------------------------------------------------------


def series(
    run: Run,
    variable: Variable,
    *,
    station: Stations = None,
    scale: LineScale = "linear",
    observed: Annotated[bool, "draw the record of the run beside the simulated series"] = True,
    period: Period = None,
    width: theme.Width = "double",
    style: theme.Look = theme.Style(),
) -> Figure:
    """One panel per station: a variable of the table `timeseries`, or a field of the run.

    A field is reduced over the catchment, and a flow per cell is shown as a rate over the area of
    the zone, in mm/day, the way a map shows it per cell; with a `station` it is read at the cell of
    that station, with its record. Several stations give one panel each, one above the other, on the
    same time axis. The axis is in days when the run has no dates.

    Parameters
    ----------
    run : Run
        Run whose series is drawn.
    variable : Variable
        Variable of the table `timeseries`, or field of the run.
    station : Stations, optional
        Station or stations of the series, several give one panel each.
    scale : LineScale, optional
        Scale of the values.
    observed : bool, optional
        True draws the record of the run beside the simulated series.
    period : Period, optional
        Two days, both included, that cut the steps.
    width : theme.Width, optional
        Width on the page, 85, 120 or 180 mm.
    style : theme.Look, optional
        Look shared by every figure, from `[figures.style]`.

    Returns
    -------
    Figure
        One panel per station.
    """
    table = series_table(run, variable, station, period)
    how = shown(variable)
    names = value_columns(table)
    factor = shown_factor(table, how)
    colours = [style.colours.simulated] if len(names) == 1 else theme.colours(len(names), style)
    fig, axes = theme.new_figure(width, 0.4, len(names), sharex=True, style=style)
    for ax, name, colour in zip(axes[:, 0], names, colours, strict=True):
        steps(ax, table, table[name] * factor, colour, label=simulated_label(table, name))
        key = f"observed:{name}"
        if observed and key in table:
            ax.plot(
                middle_of(table),
                table[key] * factor,
                ".",
                color=style.colours.observed,
                markersize=4,
                label="observed",
            )
        ax.set_yscale(scale)
        theme.dress(ax, ylabel=how.title)
        theme.title(ax, right=str(name))
        theme.legend(ax)
    if not table.attrs.get("dated", True):
        days_axis(axes[-1, 0])
    return theme.signed(fig, run)


def hydrograph(
    run: Run,
    *,
    station: Annotated[
        str | None, "the gauge whose record is drawn, the single one of the run when unset"
    ] = None,
    scale: LineScale = "linear",
    width: theme.Width = "double",
    style: theme.Look = theme.Style(),
) -> Figure:
    """The recharge of the catchment above its discharge, with the measured discharge and its scores.

    Parameters
    ----------
    run : Run
        Run whose discharge is drawn.
    station : str | None, optional
        Gauge whose record is drawn, None for the single one of the run.
    scale : LineScale, optional
        Scale of the discharge.
    width : theme.Width, optional
        Width on the page, 85, 120 or 180 mm.
    style : theme.Look, optional
        Look shared by every figure, from `[figures.style]`.

    Returns
    -------
    Figure
        Recharge above the discharge.
    """
    refuse_one_steady_period(run)
    table = hydrograph_table(run, station)
    fig, axes = theme.new_figure(
        width, 0.36, 2, sharex=True, style=style, gridspec_kw={"height_ratios": [1, 2.2]}
    )
    above, below = axes[:, 0]
    recharge, flow = shown("recharge_rate"), shown("discharge")
    steps(above, table, table["recharge"] * recharge.factor, style.colours.recharge, fill=True)
    theme.dress(above, ylabel=f"Recharge\n({recharge.unit})")
    # the gauge may stand above the outlet, whose discharge is the simulated one
    outlet, gauge = (
        ("simulated", "observed")
        if station is None
        else ("simulated at the outlet", f"observed at {station}")
    )
    steps(below, table, table["discharge"], style.colours.simulated, label=outlet)
    if "observed" in table:
        below.plot(
            middle_of(table), table["observed"], ".", color=style.colours.observed, markersize=4,
            label=gauge,
        )  # fmt: skip
        found = {name: run.score("discharge", name, station) for name in SCORES}
        theme.title(below, right=score_text(found))
    below.set_yscale(scale)
    theme.dress(below, ylabel=flow.title)
    if not table.attrs.get("dated", True):
        days_axis(below)
    theme.legend(below, ncols=2)
    return theme.signed(fig, run)


def network_expansion(
    run: Run,
    *,
    station: Annotated[
        str | None, "the station whose discharge feeds the network, the outlet when unset"
    ] = None,
    scale: LineScale = "linear",
    width: theme.Width = "double",
    style: theme.Look = theme.Style(),
) -> Figure:
    """The share of the catchment whose cells flow, above the discharge at `station`.

    The top panel shows how the simulated stream network grows and shrinks; the one below the
    discharge that feeds it, with its record when the run keeps one.

    Parameters
    ----------
    run : Run
        Run whose network is drawn.
    station : str | None, optional
        Station whose discharge feeds the network, None for the outlet.
    scale : LineScale, optional
        Scale of the discharge.
    width : theme.Width, optional
        Width on the page, 85, 120 or 180 mm.
    style : theme.Look, optional
        Look shared by every figure, from `[figures.style]`.

    Returns
    -------
    Figure
        Share of flowing cells above the discharge.

    Raises
    ------
    DisplayError
        When `station` holds several names.
    """
    if station is not None and not isinstance(station, str):
        raise DisplayError(
            f"network_expansion takes one station, got {len(station)} names", code="E700"
        )
    share = network_expansion_table(run)
    flow = series_table(run, "discharge", station if station is not None else CATCHMENT)
    name = value_columns(flow)[0]
    fig, axes = theme.new_figure(
        width, 0.36, 2, sharex=True, style=style, gridspec_kw={"height_ratios": [1, 2.2]}
    )
    above, below = axes[:, 0]
    steps(above, share, share["share"] * 100.0, style.colours.streams, fill=True)
    theme.dress(above, ylabel="Flowing cells\n(% of the catchment)")
    steps(below, flow, flow[name], style.colours.simulated, label=simulated_label(flow, name))
    key = f"observed:{name}"
    if key in flow:
        below.plot(
            middle_of(flow), flow[key], ".", color=style.colours.observed, markersize=4,
            label="observed",
        )  # fmt: skip
    below.set_yscale(scale)
    theme.dress(below, ylabel=shown("discharge").title)
    theme.title(below, right=str(name))
    theme.legend(below)
    if not share.attrs.get("dated", True):
        days_axis(below)
    return theme.signed(fig, run)


# -- the drawing ------------------------------------------------------------------------------


def days_axis(ax: Axes) -> None:
    """The x axis of a run without dates: plain days since its start, no offset text.

    Parameters
    ----------
    ax : Axes
        Axes of a run without dates, from `figures.theme.new_figure`.
    """
    style = theme.style_of(ax)
    ax.set_xlabel("day of the run", fontsize=style.text_size)
    ax.ticklabel_format(axis="x", style="plain", useOffset=False, scilimits=(-99, 99))


def steps(
    ax: Axes, table: pd.DataFrame, values: pd.Series, colour: str, *, fill: bool = False, **line
) -> None:
    """A value per period, held from the start to the end of the period.

    Parameters
    ----------
    ax : Axes
        Axes that receive the steps, from `figures.theme.new_figure`.
    table : pd.DataFrame
        Table with the columns `start` and `end` of each period.
    values : pd.Series
        One value per period, in the unit drawn.
    colour : str
        Colour of the steps.
    fill : bool, optional
        True fills the steps down to zero.
    **line : Any
        Options passed to `Axes.stairs`, such as `label`.
    """
    style = theme.style_of(ax)
    edges = np.append(table["start"].to_numpy(), table["end"].to_numpy()[-1])
    ax.stairs(values, edges, color=colour, fill=fill, linewidth=style.data_line_width, baseline=0 if fill else None, **line)  # fmt: skip


def score_text(found: dict[str, float]) -> str:
    """The scores of one line of a figure, PBIAS in percent.

    Parameters
    ----------
    found : dict[str, float]
        Value of each score by name, `pbias` in percent. From `figures.comparison.scores_of` or set
        in `figures.timeseries.hydrograph`.

    Returns
    -------
    str
        One line of text with the scores.
    """
    return "   ".join(
        f"{name.upper()} {value:.2f} %" if name == "pbias" else f"{name.upper()} {value:.2f}"
        for name, value in found.items()
    )


def catchment_recharge(run: Run) -> np.ndarray:
    """The recharge the solver reads over the catchment, m/s, one value per period.

    Parameters
    ----------
    run : Run
        Run whose table `budgets` is read.

    Returns
    -------
    np.ndarray
        Net recharge of the catchment on each period, in m/s.

    Raises
    ------
    DisplayError
        When the run has no `budget_recharge` row.
    """
    rows = catchment_rows(run.table("budgets"))
    rows = rows[rows["term"] == "budget_recharge"].sort_values("timestep")
    if rows.empty:
        raise DisplayError(
            f"{run.name} kept no budget_recharge row in its table budgets, so the recharge cannot "
            "be drawn: look at the budget of the run",
            code="E700",
        )
    return (rows["flux_in"] - rows["flux_out"]).to_numpy(dtype=float) / zone_area(run)


FIGURES = {"hydrograph": hydrograph, "network_expansion": network_expansion, "series": series}
"""The figures of this family."""
