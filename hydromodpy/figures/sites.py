"""The figures of a campaign: the result table of `hydromodpy.campaign.run`, one row per case.

The table holds the columns of the sites, then `run`, `status`, `label`, `error`, `seconds`,
`catchment_area`, the scores and the parameters of each case, and the polygon of its catchment
(`campaign/run.py`, `frame_of`). Values are in SI. A row without a value is drawn hollow or
counted, never dropped.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

import numpy as np
import pandas as pd
from matplotlib.colors import LogNorm, Normalize
from matplotlib.figure import Figure
from matplotlib.ticker import MaxNLocator

from hydromodpy.errors import DisplayError, NotFoundError, ResultsError, nearest
from hydromodpy.figure_style import Percent
from hydromodpy.options import dev, expert, user
from hydromodpy.runs.run import open as open_run
from hydromodpy.runs.score import CATCHMENT, observed_on, record_of

from . import theme
from .backdrop import lines_on
from .calibration import column_label
from .quantities import KNOWN, colour_map, shown
from .timeseries import time_bounds_of

Scale = Annotated[
    Literal["auto", "linear", "log"],
    "scale of the values: auto is log when they are positive and span more than log_span",
]
Variable = Annotated[str, "a column of the sites table: a score, a parameter, an area"]
Series = Annotated[str, "a series of the runs: discharge, head, stage, ...", KNOWN]
Runs = Annotated[str, "folder of the run folders of the table, the runs/ of the project"]
Case = Annotated[
    str | None, "case to draw when the table holds several per site", user(unset="the only one")
]
Station = Annotated[
    str | None, "gauge the series is read at, the only one when unset", user(unset="the only one")
]
MinRuns = Annotated[
    int, "fewest runs that must hold the series before a band is drawn", expert(ge=1)
]
Band = Annotated[
    tuple[Percent, Percent],
    "lower and upper percentiles of the runs that bound the band, the median is drawn between",
    expert(unit="%"),
]


# -- the table read as tables ------------------------------------------------------------------


def _values_of(sites: pd.DataFrame, column: str) -> np.ndarray:
    """One column of the table as floats, NaN where the cell holds no number."""
    if column not in sites.columns:
        raise DisplayError(
            f"the sites table has no column {column!r}{nearest(column, list(sites.columns))}, "
            "it has " + ", ".join(map(str, sites.columns)),
            code="E700",
        )
    return pd.to_numeric(sites[column], errors="coerce").to_numpy(dtype=float)


def _wants_log(values: np.ndarray, scale: str, log_span: float) -> bool:
    """Whether the values go on a log scale, refused when a log scale is asked for nonpositive ones."""
    finite = values[np.isfinite(values)]
    if scale == "log":
        if finite.size and np.any(finite <= 0):
            raise DisplayError("a log scale needs positive values, some are not", code="E700")
        return True
    if scale == "linear" or finite.size < 2 or np.any(finite <= 0):
        return False
    return float(finite.max() / finite.min()) > log_span


def _places_of(sites: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
    """The x and y of each row, at the centre of its geometry, NaN for a row without one."""
    geometry = getattr(sites, "geometry", None)
    if geometry is None or not len(sites) or all(g is None or g.is_empty for g in geometry):
        raise DisplayError(
            "the sites table has no geometry to place the sites on a map, it holds no catchment "
            "polygon and no point",
            code="E700",
        )
    centres = np.array(
        [
            (g.centroid.x, g.centroid.y) if g is not None and not g.is_empty else (np.nan, np.nan)
            for g in geometry
        ]
    )
    return centres[:, 0], centres[:, 1]


def _site_names(sites: pd.DataFrame) -> np.ndarray:
    """The name of each row, its index when the table has no `site` column."""
    if "site" in sites.columns:
        return sites["site"].astype(str).to_numpy()
    return np.array([str(i) for i in range(len(sites))])


def _keep_case(sites: pd.DataFrame, case: str | None) -> np.ndarray:
    """The rows of one case, refused with the list of the cases when several share a site."""
    if "case" not in sites.columns:
        if case is not None:
            raise DisplayError(
                f"the table has no case column, it has no case {case!r}", code="E700"
            )
        return np.ones(len(sites), dtype=bool)
    cases = sites["case"].astype(str)
    if case is None:
        per_site = pd.Series(cases.to_numpy()).groupby(_site_names(sites)).nunique()
        if (per_site > 1).any():
            raise DisplayError(
                "the table holds several cases per site ("
                + ", ".join(dict.fromkeys(cases))
                + "), name one with case=",
                code="E700",
            )
        return np.ones(len(sites), dtype=bool)
    keep = (cases == str(case)).to_numpy()
    if not keep.any():
        raise DisplayError(
            f"the table has no case {case!r}, its cases are " + ", ".join(dict.fromkeys(cases)),
            code="E700",
        )
    return keep


def sites_map_table(sites: pd.DataFrame, variable: Variable, case: Case = None) -> pd.DataFrame:
    """One row per site of one case: its name, its case, its x and y (m), the value of the column (SI), whether it has one."""
    keep = _keep_case(sites, case)
    x, y = _places_of(sites)
    value = _values_of(sites, variable)
    cases = (
        sites["case"].astype(str).to_numpy()
        if "case" in sites.columns
        else np.array(["all"] * len(sites))
    )
    return pd.DataFrame(
        {
            "site": _site_names(sites)[keep],
            "case": cases[keep],
            "x": x[keep],
            "y": y[keep],
            "value": value[keep],
            "valued": np.isfinite(value[keep]) & np.isfinite(x[keep]),
        }
    )


def sites_distribution_table(sites: pd.DataFrame, variable: Variable) -> pd.DataFrame:
    """One row per site with a value: its case, the value (SI), the share of the sites of its case at or above it, in %."""
    value = _values_of(sites, variable)
    cases = (
        sites["case"].astype(str).to_numpy()
        if "case" in sites.columns
        else np.array(["all"] * len(sites))
    )
    rows = []
    for name in dict.fromkeys(cases):
        held = np.sort(value[(cases == name) & np.isfinite(value)])
        share = 100.0 * (held.size - np.arange(held.size)) / held.size
        rows += [
            {"case": name, "value": v, "exceedance": s} for v, s in zip(held, share, strict=True)
        ]
    out = pd.DataFrame(rows)
    out.attrs["missing"] = int((~np.isfinite(value)).sum())
    return out


def parameter_space_table(sites: pd.DataFrame, x: str, y: str, score: str) -> pd.DataFrame:
    """One row per row of the table that holds both parameters: site, x, y and the score, SI, NaN kept.

    The rows that hold no value of one of the two parameters are left out and counted in the attrs.
    """
    xs, ys, marks = _values_of(sites, x), _values_of(sites, y), _values_of(sites, score)
    held = np.isfinite(xs) & np.isfinite(ys)
    out = pd.DataFrame(
        {
            "site": _site_names(sites)[held],
            "x": xs[held],
            "y": ys[held],
            "score": marks[held],
        }
    )
    out.attrs["missing"] = int((~held).sum())
    return out


def _stations_of_run(run, variable: str) -> list[str]:
    """The stations a run holds a series of the variable at."""
    frame = run.table("timeseries") if "timeseries" in run.tables() else None
    if frame is None:
        return []
    return sorted(frame.loc[frame["variable"] == variable, "station_id"].astype(str).unique())


def _measured_on_steps(run, variable: str, station: str | None) -> pd.Series | None:
    """The record of a run on its own steps, the numbers the scores read: the mean over each step.

    The steps are stamped at their end, like the series of the run.
    """
    try:
        record = record_of(run, variable, None if station in (None, CATCHMENT) else station)
    except NotFoundError:
        return None
    starts, ends, _ = time_bounds_of(run)
    starts_at, ends_at = starts.astype("datetime64[s]"), ends.astype("datetime64[s]")
    try:
        values = observed_on(starts_at, ends_at, variable, record).values
    except ResultsError:
        return None  # the record does not overlap the steps of the run
    return pd.Series(values, index=pd.DatetimeIndex(ends_at), name=record.name)


def _common_record(records: list[pd.Series | None], dates: pd.Index) -> pd.Series | None:
    """The measure every run reads, None when one has none or reads another station or value."""
    if any(one is None for one in records):
        return None
    first = records[0]
    on_first = first.set_axis(_naive(first.index)).reindex(_naive(dates))
    for one in records[1:]:
        on_one = one.set_axis(_naive(one.index)).reindex(_naive(dates))
        if one.name != first.name or not np.allclose(on_one, on_first, equal_nan=True):
            return None
    return first


def _naive(dates: pd.Index) -> pd.DatetimeIndex:
    index = pd.DatetimeIndex(dates)
    return index if index.tz is None else index.tz_localize(None)


def ensemble_band_table(
    sites: pd.DataFrame,
    variable: Series = "discharge",
    *,
    station: Station = None,
    runs: Runs = "runs",
    min_runs: MinRuns = 2,
    band: Band = (10.0, 90.0),
) -> pd.DataFrame:
    """One row per date the runs share: the lower percentile of `band`, the median and the upper one of
    the series of the runs of the table, and the measure, SI.

    Each row of the table names its run folder in its `run` column. A run without the series is
    left out. The measure is the mean of the record over each step, given only when every run of the
    band reads the same record at the same station: the gauge of one site says nothing of a band over
    other sites.
    """
    shown(variable)  # refuses an unknown variable
    low, high = band
    if low > high:
        raise DisplayError(f"band takes its lower percentile first, got {band}", code="E700")
    if "run" not in sites.columns:
        raise DisplayError(
            "the sites table has no 'run' column, it names no run folder", code="E700"
        )
    columns, records = {}, []
    for _, row in sites.iterrows():
        try:
            run = open_run(Path(runs) / str(row["run"]))
        except (NotFoundError, FileNotFoundError):
            continue
        stations = _stations_of_run(run, variable)
        if station is not None and str(station) not in stations:
            raise DisplayError(
                f"{run.name} has no {variable} at {station!r}, it has "
                + (", ".join(stations) or "no station"),
                code="E700",
            )
        if station is None and len(stations) > 1:
            raise DisplayError(
                f"{run.name} holds {variable} at several stations, name one with station=: "
                + ", ".join(stations),
                code="E700",
            )
        try:
            columns[str(row["run"])] = run.series(variable, station)
        except NotFoundError:
            continue
        records.append(_measured_on_steps(run, variable, station))
    if len(columns) < min_runs:
        raise DisplayError(
            f"only {len(columns)} of the {len(sites)} runs hold {variable!r} at "
            f"{station or 'their only station'}, a band needs {min_runs}",
            code="E700",
        )
    joined = pd.concat(columns, axis=1, join="inner")
    if joined.empty:
        raise DisplayError("the runs of the table share no date, their band is empty", code="E700")
    out = pd.DataFrame(
        {
            "time": joined.index,
            "low": joined.quantile(low / 100.0, axis=1).to_numpy(),
            "median": joined.quantile(0.5, axis=1).to_numpy(),
            "high": joined.quantile(high / 100.0, axis=1).to_numpy(),
        }
    )
    measured = _common_record(records, joined.index)
    if measured is not None:
        index = pd.DatetimeIndex(out["time"])
        if measured.index.tz is None and index.tz is not None:
            measured.index = measured.index.tz_localize("UTC")
        elif measured.index.tz is not None and index.tz is None:
            measured.index = measured.index.tz_localize(None)
        out["observed"] = measured.reindex(index).to_numpy()
    out.attrs["runs"] = len(columns)
    out.attrs["band"] = (low, high)
    return out


# -- the figures ------------------------------------------------------------------------------


def sites_map(
    sites: pd.DataFrame,
    variable: Variable,
    *,
    case: Case = None,
    scale: Scale = "auto",
    min_padding: Annotated[
        float,
        "least margin around the sites on a map in metres, else 3 % of their span",
        dev(ge=0.0, unit="m"),
    ] = 100.0,
    one_site_window: Annotated[
        float,
        "width of the map of a single site in metres, wider when its catchment is larger",
        expert(gt=0.0, unit="m"),
    ] = 5000.0,
    width: theme.Width = "medium",
    style: theme.Look = theme.Style(),
) -> Figure:
    """One symbol per site at the centre of its catchment, coloured by a column of the table.

    The catchment polygons are drawn as outlines under the symbols. A site without a value is
    drawn hollow, never dropped. When the table holds several cases per site, one is named with
    `case`. A table in degrees gets no scale bar; one site gets a window of `one_site_window` metres.
    """
    keep = _keep_case(sites, case)
    table = sites_map_table(sites, variable, case)
    valued = table["valued"].to_numpy(dtype=bool)
    values = table["value"].to_numpy(float)
    fig, axes = theme.new_figure(width, 1.0, style=style)
    ax = axes[0, 0]
    shapes = [
        g
        for g, held in zip(sites.geometry, keep, strict=True)
        if held and g is not None and not g.is_empty and g.geom_type != "Point"
    ]
    for shape in shapes:
        lines_on(ax, shape.boundary, style.colours.outline, style.line_width)
    held = values[valued]
    if not held.size:
        raise DisplayError(f"no site of the table has a {variable!r} to colour", code="E700")
    log = _wants_log(values, scale, style.log_span)
    norm = LogNorm(held.min(), held.max()) if log else Normalize(held.min(), held.max())
    points = ax.scatter(table.loc[valued, "x"], table.loc[valued, "y"], c=held, cmap=colour_map("viridis"), norm=norm, s=30, edgecolors=style.colours.ink, linewidths=style.line_width, zorder=10)  # fmt: skip
    empty = ~table["valued"]
    if empty.any():
        ax.scatter(table.loc[empty, "x"], table.loc[empty, "y"], s=30, facecolors="none", edgecolors=style.colours.muted, linewidths=style.line_width, label=f"no {variable}", zorder=10)  # fmt: skip
    theme.colour_bar(ax, points, label=column_label(variable))
    crs = getattr(sites, "crs", None)
    geographic = bool(crs is not None and crs.is_geographic)
    if shapes:
        bounds = sites.total_bounds
    else:
        bounds = np.array([table["x"].min(), table["y"].min(), table["x"].max(), table["y"].max()])
    xs, ys = table.loc[valued, "x"].to_numpy(float), table.loc[valued, "y"].to_numpy(float)
    if xs.size == 1 or (xs.max() == xs.min() and ys.max() == ys.min()):
        # one site: a window around it, wider when its catchment is larger
        half = max(one_site_window / 2, (bounds[2] - bounds[0]) / 2, (bounds[3] - bounds[1]) / 2)
        ax.set_xlim(float(xs[0]) - half, float(xs[0]) + half)
        ax.set_ylim(float(ys[0]) - half, float(ys[0]) + half)
    else:
        span = max(bounds[2] - bounds[0], bounds[3] - bounds[1])
        pad = 0.03 * span if geographic else max(min_padding, 0.03 * span)
        ax.set_xlim(bounds[0] - pad, bounds[2] + pad)
        ax.set_ylim(bounds[1] - pad, bounds[3] + pad)
    theme.map_frame(ax)
    if not geographic:
        theme.scale_bar(ax)  # a scale bar reads metres, a table in degrees gets none
    if empty.any():
        theme.legend(ax)
    theme.title(ax, f"{variable} of {table['site'].nunique()} sites")
    theme.fit_the_map(fig)
    return fig


def sites_distribution(
    sites: pd.DataFrame,
    variable: Variable,
    *,
    scale: Scale = "auto",
    width: theme.Width = "single",
    style: theme.Look = theme.Style(),
) -> Figure:
    """The share of the sites at or above each value of a column, one line per case."""
    table = sites_distribution_table(sites, variable)
    if table.empty:
        raise DisplayError(f"no site of the table has a {variable!r}", code="E700")
    fig, axes = theme.new_figure(width, 0.7, style=style)
    ax = axes[0, 0]
    cases = list(dict.fromkeys(table["case"]))
    for case, colour in zip(cases, theme.colours(len(cases), style), strict=True):
        one = table[table["case"] == case].sort_values("value")
        # steps-pre: the share at or above a value holds until the next one, and a marker keeps a single site visible
        ax.plot(one["value"], one["exceedance"], color=colour, linewidth=style.data_line_width, drawstyle="steps-pre", marker="o", markersize=3, label=str(case))  # fmt: skip
    if _wants_log(table["value"].to_numpy(float), scale, style.log_span):
        ax.set_xscale("log")
    if ax.get_xscale() != "log":
        ax.xaxis.set_major_locator(MaxNLocator(6))  # a column of 85 mm holds six labels
        # a column in m/s or m2 has exponents, not decimals, in its tick labels
        ax.ticklabel_format(axis="x", style="sci", scilimits=(-3, 3))
    theme.dress(ax, column_label(variable), "Sites at or above (%)")
    theme.note(ax, f"{len(table)} values, {table.attrs['missing']} missing", x=0.98, y=0.98)
    theme.legend(ax)
    return fig


def parameter_space(
    sites: pd.DataFrame,
    x: Annotated[str, "column on the x axis, a parameter of the design"],
    y: Annotated[str, "column on the y axis, a parameter of the design"],
    score: Annotated[str, "column that colours the points, a score"],
    *,
    scale: Scale = "auto",
    width: theme.Width = "single",
    style: theme.Look = theme.Style(),
) -> Figure:
    """The rows of the table over two of its columns, coloured by a score."""
    table = parameter_space_table(sites, x, y, score)
    if table.empty:
        raise DisplayError(f"no row of the table holds both {x!r} and {y!r}", code="E700")
    xs, ys, marks = (
        table["x"].to_numpy(float),
        table["y"].to_numpy(float),
        table["score"].to_numpy(float),
    )
    held = np.isfinite(marks)
    fig, axes = theme.new_figure(width, 0.85, style=style)
    ax = axes[0, 0]
    if held.any():
        low, high = marks[held].min(), marks[held].max()
        log = _wants_log(marks, scale, style.log_span) and low > 0
        norm = LogNorm(low, high) if log else Normalize(low, high)
        points = ax.scatter(xs[held], ys[held], c=marks[held], cmap=colour_map("viridis"), norm=norm, s=30, edgecolors=style.colours.ink, linewidths=style.line_width, zorder=10)  # fmt: skip
        theme.colour_bar(ax, points, label=column_label(score))
    if (~held).any():
        ax.scatter(xs[~held], ys[~held], s=30, facecolors="none", edgecolors=style.colours.muted, linewidths=style.line_width, label=f"no {score}", zorder=2)  # fmt: skip
        theme.legend(ax)
    for setter, values in ((ax.set_xscale, xs), (ax.set_yscale, ys)):
        if _wants_log(values, scale, style.log_span):
            setter("log")
    theme.dress(ax, column_label(x), column_label(y))
    missing = table.attrs["missing"]
    right = f"{len(table)} points, {missing} without both" if missing else f"{len(table)} points"
    theme.title(ax, right=right)
    return fig


def ensemble_band(
    sites: pd.DataFrame,
    variable: Series = "discharge",
    *,
    station: Station = None,
    runs: Runs = "runs",
    min_runs: MinRuns = 2,
    band: Band = (10.0, 90.0),
    width: theme.Width = "double",
    style: theme.Look = theme.Style(),
) -> Figure:
    """The median and the band between two percentiles of one series over the runs of the table."""
    table = ensemble_band_table(
        sites, variable, station=station, runs=runs, min_runs=min_runs, band=band
    )
    low, high = table.attrs["band"]
    fig, axes = theme.new_figure(width, 0.55, style=style)
    ax = axes[0, 0]
    time = table["time"].to_numpy()
    ax.fill_between(time, table["low"], table["high"], color=style.colours.band, linewidth=0, label=f"{low:g} to {high:g} % of {table.attrs['runs']} runs", zorder=2)  # fmt: skip
    ax.plot(time, table["median"], color=style.colours.simulated, linewidth=style.data_line_width, label="median", zorder=3)  # fmt: skip
    if "observed" in table:
        ax.plot(time, table["observed"], ".", color=style.colours.observed, markersize=4, label="measured", zorder=4)  # fmt: skip
    theme.dress(ax, ylabel=shown(variable).title)
    theme.legend(ax)
    return fig


FIGURES = {
    "sites_map": sites_map,
    "sites_distribution": sites_distribution,
    "parameter_space": parameter_space,
    "ensemble_band": ensemble_band,
}
"""The figures of this family."""
