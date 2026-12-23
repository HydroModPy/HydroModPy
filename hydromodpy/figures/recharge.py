"""The recharge estimates of a run, set beside the recharge the solver read.

The numbers are the rows of the `recharge_estimates` report of `provenance.json`, written from
`[model.recharge_estimates]`: one row per method, year or month, with its quantity, value and
unit (mm, or "-" for a ratio). The model never reads them; they are the independent estimates
(weather formulas, baseflow filters, water-table fluctuation, soil laws, a loaded product) that
the run's own recharge, method "run", is set beside.

`recharge_estimates` sums the yearly rows of each method and station (one slot per piezometer) to
a mean and a range. `recharge_signals` draws the monthly series of each method that gives one,
with the mean of each calendar month on top, which is the regime of the method; a month without a
row is a gap. `water_balance_loop` draws the monthly rain minus the soil's evapotranspiration against
the gauged discharge, month by month: on the 1:1 line the catchment passes on what it receives
within the month, above it it stores water, below it the aquifer drains, and the loop the mean month
draws is the storage of the catchment.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
from matplotlib.axes import Axes
from matplotlib.figure import Figure

from hydromodpy.errors import DisplayError
from hydromodpy.runs.run import Run

from . import theme

MM = 1000.0  # millimetres per metre: the report writes mm, the tables hold m
RUN = "run"
INPUT = "input"
YEARLY_QUANTITIES = ("recharge", "effective_rainfall")
"""The quantities the yearly rows hold, in mm/year; `effective_rainfall` is marked as such."""
MONTHLY_QUANTITIES = ("recharge", "runoff", "precipitation", "pet")
"""The quantities the monthly rows hold, in mm/month."""
WEATHER = ("precipitation", "pet")
BALANCE_QUANTITIES = ("rain_minus_etr", "gauged_discharge")
"""The two quantities the `water_balance` rows hold, both needed for the same month."""


# -- the numbers: the tables -------------------------------------------------------------------


def estimates_rows(run: Run) -> pd.DataFrame:
    """The rows of the `recharge_estimates` report of `provenance.json`, as written.

    Parameters
    ----------
    run : Run
        Run whose `provenance.json` is read.

    Returns
    -------
    pd.DataFrame
        One row per method, year or month, with its quantity, value and unit.

    Raises
    ------
    DisplayError
        When the run has no `recharge_estimates` report.
    """
    reports = run.provenance().get("reports", {})
    if "recharge_estimates" not in reports or not reports["recharge_estimates"]["rows"]:
        raise DisplayError(
            f"{run.name} has no recharge_estimates report, add [model.recharge_estimates] to the project",
            code="E700",
        )
    return pd.DataFrame(reports["recharge_estimates"]["rows"])


def recharge_estimates_table(run: Run) -> pd.DataFrame:
    """One row per method and station of the yearly recharge estimates, in m/year.

    Columns `method`, `station` (a piezometer for the water-table fluctuation, one row per
    piezometer), `quantity`, `mean`, `lowest` and `highest` of its yearly values and `years`,
    its count. The run itself is the method "run", last.

    Parameters
    ----------
    run : Run
        Run whose `recharge_estimates` report is read.

    Returns
    -------
    pd.DataFrame
        Columns `method`, `station`, `quantity`, `mean`, `lowest`, `highest` (m/year) and `years`.

    Raises
    ------
    DisplayError
        When the run has no yearly estimate.
    """
    rows = estimates_rows(run)
    yearly = rows[rows["month"].isna() & rows["quantity"].isin(YEARLY_QUANTITIES)]
    if yearly.empty:
        raise DisplayError(
            f"{run.name} has no yearly estimate, set methods under [model.recharge_estimates]",
            code="E700",
        )
    yearly = yearly.assign(station=yearly["station"].fillna(""))
    slots = list(dict.fromkeys(zip(yearly["method"], yearly["station"], strict=False)))
    slots = [s for s in slots if s[0] != RUN] + [s for s in slots if s[0] == RUN]

    def summary(group: pd.DataFrame) -> pd.Series:
        """Summarize the yearly values of one method and station.

        Parameters
        ----------
        group : pd.DataFrame
            Yearly rows of one method and station, in mm/year.

        Returns
        -------
        pd.Series
            Quantity, mean, lowest and highest value in m/year, and number of years.
        """
        values = group["value"].to_numpy(float) / MM
        return pd.Series(
            {
                "quantity": group["quantity"].iloc[0],
                "mean": float(np.mean(values)),
                "lowest": float(np.min(values)),
                "highest": float(np.max(values)),
                "years": int(group["value"].size),
            }
        )

    table = (
        yearly.groupby(["method", "station"], sort=False)
        .apply(summary, include_groups=False)
        .reindex(slots)
        .reset_index()
    )
    return table.dropna(subset=["mean"])


def recharge_signals_table(run: Run) -> pd.DataFrame:
    """The monthly rows of the estimates, one row per month, method and quantity, in m/month.

    Columns `date` (the first day of the month), `method`, `quantity`, `value` and `mean_month`, the
    mean of that calendar month over the years, which is the regime the figure draws on top. The
    months are continuous from the first to the last of each method and quantity: a month without
    a row is a gap, with NaN values, for the lines and for the steps.

    Parameters
    ----------
    run : Run
        Run whose `recharge_estimates` report is read.

    Returns
    -------
    pd.DataFrame
        Columns `date`, `method`, `quantity`, `value` and `mean_month` (m/month).

    Raises
    ------
    DisplayError
        When the run has no monthly estimate.
    """
    rows = estimates_rows(run)
    monthly = rows[rows["month"].notna() & rows["quantity"].isin(MONTHLY_QUANTITIES)]
    if monthly.empty:
        raise DisplayError(
            f"{run.name} has no monthly estimate, set soil_methods or compare_loaded "
            "under [model.recharge_estimates]",
            code="E700",
        )
    monthly = monthly.assign(
        date=pd.to_datetime(
            {
                "year": monthly["year"].astype(int),
                "month": monthly["month"].astype(int),
                "day": 1,
            }
        )
    )
    monthly["value"] = monthly["value"].to_numpy(float) / MM
    mean_month = monthly.groupby(["method", "quantity", monthly["date"].dt.month])[
        "value"
    ].transform("mean")
    monthly = monthly.assign(mean_month=mean_month)
    frames = []
    for (method, quantity), group in monthly.groupby(["method", "quantity"], sort=False):
        dates = pd.date_range(group["date"].min(), group["date"].max(), freq="MS")
        held = group.set_index("date").reindex(dates)
        frames.append(
            held.assign(date=dates.to_numpy(), method=method, quantity=quantity).reset_index(
                drop=True
            )[["date", "method", "quantity", "value", "mean_month"]]
        )
    return pd.concat(frames, ignore_index=True)


def water_balance_loop_table(run: Run) -> pd.DataFrame:
    """The monthly water balance of a soil run: rain minus ETR and gauged discharge, in m/month.

    One row per month of the `water_balance` rows of the report, with `year`, `month`,
    `rain_minus_etr` and `gauged_discharge`, both over the catchment area.

    Parameters
    ----------
    run : Run
        Run whose `recharge_estimates` report is read.

    Returns
    -------
    pd.DataFrame
        Columns `year`, `month`, `rain_minus_etr` and `gauged_discharge` (m/month).

    Raises
    ------
    DisplayError
        When the run has no month with both quantities of the water balance.
    """
    rows = estimates_rows(run)
    balance = rows[(rows["method"] == "water_balance") & rows["month"].notna()]
    if balance.empty:
        raise DisplayError(
            f"{run.name} has no water_balance row, the run needs a soil reservoir and a gauge "
            "at the outlet under [model.recharge_estimates]",
            code="E700",
        )
    months = balance.pivot_table(
        index=["year", "month"], columns="quantity", values="value", aggfunc="first"
    ).reindex(columns=BALANCE_QUANTITIES)
    table = (
        months.dropna()
        .assign(
            rain_minus_etr=lambda frame: frame["rain_minus_etr"] / MM,
            gauged_discharge=lambda frame: frame["gauged_discharge"] / MM,
        )
        .reset_index()
    )
    if table.empty:
        raise DisplayError(
            f"{run.name} has no month with both rain_minus_etr and gauged_discharge in its "
            "water_balance rows, the run needs a soil reservoir and a gauge at the outlet "
            "under [model.recharge_estimates]",
            code="E700",
        )
    table = table.assign(year=table["year"].astype(int), month=table["month"].astype(int))
    return table[["year", "month", "rain_minus_etr", "gauged_discharge"]]


# -- the figures ------------------------------------------------------------------------------


def recharge_estimates(
    run: Run, *, width: theme.Width = "medium", style: theme.Look = theme.Style()
) -> Figure:
    """The yearly recharge of each method: its mean and its range over the years, in mm/year.

    One slot per method (per piezometer for the water-table fluctuation), the run last. A method
    that gives an effective rainfall rather than a recharge is marked as such.

    Parameters
    ----------
    run : Run
        Run whose estimates are drawn.
    width : theme.Width, optional
        Width on the page, 85, 120 or 180 mm.
    style : theme.Look, optional
        Look shared by every figure, from `[figures.style]`.

    Returns
    -------
    Figure
        Mean and range of the yearly recharge of each method.
    """
    table = recharge_estimates_table(run)
    fig, axes = theme.new_figure(width, 0.62, style=style)
    ax = axes[0, 0]
    labels = []
    for x, row in enumerate(table.itertuples()):
        colour = style.colours.simulated if row.method == RUN else style.colours.recharge
        ax.plot(
            [x, x],
            [row.lowest * MM, row.highest * MM],
            color=colour,
            linewidth=style.line_width,
            zorder=3,
        )
        ax.plot([x - 0.25, x + 0.25], [row.mean * MM] * 2, color=colour, linewidth=style.data_line_width, zorder=4)  # fmt: skip
        ax.scatter([x], [row.mean * MM], s=12, color=colour, zorder=5)
        label = row.method.replace("_", " ") + (f"\n{row.station}" if row.station else "")
        if row.quantity == "effective_rainfall":
            label += "\n(effective rain)"
        labels.append(label)
    run_mean = table[table["method"] == RUN]["mean"]
    if len(run_mean):
        ax.axhline(float(run_mean.iloc[0]) * MM, color=style.colours.simulated, linewidth=style.data_line_width, ls="--")  # fmt: skip
    ax.set_xticks(range(len(labels)), labels, rotation=45, ha="right")
    ax.tick_params(axis="x", labelsize=style.small_text_size)
    theme.dress(ax, ylabel="Recharge (mm year$^{-1}$)")
    theme.title(ax, left="Recharge estimated from the data", right="mean and range over the years")
    return theme.signed(fig, run)


def recharge_signals(
    run: Run, *, width: theme.Width = "double", style: theme.Look = theme.Style()
) -> Figure:
    """The monthly rain, ETP, recharge and runoff of each method, with its mean year on top.

    Panels share the time axis: the weather every method reads, the recharge of each method, and
    their runoff when one value of it is not zero. The thin line of each method is its monthly
    series, the thick one the mean of each calendar month, its regime, and a month without a row
    is a gap in both. The run is dashed.

    Parameters
    ----------
    run : Run
        Run whose estimates are drawn.
    width : theme.Width, optional
        Width on the page, 85, 120 or 180 mm.
    style : theme.Look, optional
        Look shared by every figure, from `[figures.style]`.

    Returns
    -------
    Figure
        Panels of the monthly weather, recharge and runoff.
    """
    table = recharge_signals_table(run)
    methods = [m for m in dict.fromkeys(table["method"]) if m != INPUT and m != RUN] + (
        [RUN] if RUN in set(table["method"]) else []
    )
    runoff_values = table.loc[table["quantity"] == "runoff", "value"].to_numpy(float)
    finite = runoff_values[np.isfinite(runoff_values)]
    with_runoff = bool(finite.size and float(np.abs(finite).max()) > 0.0)
    ratios = [0.26, 0.40, 0.34] if with_runoff else [0.45, 0.55]
    fig, axes = theme.new_figure(
        width,
        0.30,
        len(ratios),
        1,
        sharex=True,
        style=style,
        gridspec_kw={"height_ratios": ratios},
    )
    weather, recharge = axes[0, 0], axes[1, 0]
    runoff = axes[2, 0] if with_runoff else None
    for quantity in WEATHER:
        held = table[(table["method"] == INPUT) & (table["quantity"] == quantity)]
        if not len(held):
            continue
        colour = (
            style.colours.recharge
            if quantity == "precipitation"
            else style.colours.evapotranspiration
        )
        label = "rain" if quantity == "precipitation" else "ETP"
        steps_of(weather, held, "value", colour, fill=quantity == "precipitation", label=label)
        steps_of(weather, held, "mean_month", colour, thick=True)
    panels = [(recharge, "recharge")] + ([(runoff, "runoff")] if with_runoff else [])
    for panel, quantity in panels:
        for rank, method in enumerate(methods):
            held = table[(table["method"] == method) & (table["quantity"] == quantity)]
            if not len(held):
                continue
            colour, dashes = (
                (style.colours.simulated, "--")
                if method == RUN
                else (theme.colours(len(methods), style)[rank], "-")
            )
            dates = pd.DatetimeIndex(held["date"])
            middle = dates + pd.to_timedelta(
                dates.days_in_month / 2, unit="D"
            )  # as the steps above
            panel.plot(middle, held["value"] * MM, dashes, color=colour, linewidth=style.line_width, marker="o", markersize=2.5, label=method.replace("_", " "))  # fmt: skip
            panel.plot(middle, held["mean_month"] * MM, color=colour, linewidth=style.data_line_width * 1.4)  # fmt: skip
    theme.dress(weather, ylabel="Weather\n(mm month$^{-1}$)")
    theme.title(weather, left="Recharge and runoff of each method", right="monthly sums")
    theme.legend(weather, ncols=2)
    theme.dress(recharge, ylabel="Recharge\n(mm month$^{-1}$)")
    theme.legend(recharge, ncols=2)
    if runoff is not None:
        theme.dress(runoff, ylabel="Runoff\n(mm month$^{-1}$)")
    theme.letter(axes[:, 0])
    return theme.signed(fig, run)


def water_balance_loop(
    run: Run, *, width: theme.Width = "medium", style: theme.Look = theme.Style()
) -> Figure:
    """The monthly rain minus evapotranspiration against the gauged discharge, in mm/month.

    Each dot is one month, coloured by its calendar month, and the line joins the mean of each
    month in calendar order: the storage loop of the catchment, closed by its last month. The
    dotted line is the 1:1 line.

    Parameters
    ----------
    run : Run
        Run whose water balance is drawn.
    width : theme.Width, optional
        Width on the page, 85, 120 or 180 mm.
    style : theme.Look, optional
        Look shared by every figure, from `[figures.style]`.

    Returns
    -------
    Figure
        Storage loop of the catchment.
    """
    table = water_balance_loop_table(run)
    fig, axes = theme.new_figure(width, 0.78, style=style)
    ax = axes[0, 0]
    x = table["gauged_discharge"].to_numpy(float) * MM
    y = table["rain_minus_etr"].to_numpy(float) * MM
    months = table["month"].to_numpy(int)
    ax.scatter(x, y, c=months, cmap="twilight", vmin=0.5, vmax=12.5, s=8, alpha=0.6, linewidths=0, zorder=3)  # fmt: skip
    mean = table.groupby("month")[["rain_minus_etr", "gauged_discharge"]].mean().reindex(range(1, 13)).dropna()  # fmt: skip
    loop_x = np.append(
        mean["gauged_discharge"].to_numpy() * MM, mean["gauged_discharge"].iloc[0] * MM
    )
    loop_y = np.append(mean["rain_minus_etr"].to_numpy() * MM, mean["rain_minus_etr"].iloc[0] * MM)
    ax.plot(
        loop_x, loop_y, color=style.colours.simulated, linewidth=style.data_line_width, zorder=4
    )
    for month, row in zip(mean.index, mean.itertuples(), strict=True):
        ax.annotate(str(month), (row.gauged_discharge * MM, row.rain_minus_etr * MM), fontsize=style.small_text_size, xytext=(2, 2), textcoords="offset points")  # fmt: skip
    high = float(max(np.nanmax(x), np.nanmax(y)))
    ax.plot(
        [0.0, high],
        [0.0, high],
        color=style.colours.muted,
        linewidth=style.line_width,
        ls=":",
        zorder=2,
    )
    ax.set_xlim(left=0.0)
    theme.dress(ax, xlabel="Gauged discharge Q/A (mm month$^{-1}$)", ylabel="Rain minus ETR (mm month$^{-1}$)")  # fmt: skip
    theme.title(ax, left="Storage loop of the catchment", right=f"{len(table)} months")
    return theme.signed(fig, run)


# -- the drawing ------------------------------------------------------------------------------


def steps_of(
    ax: Axes,
    table: pd.DataFrame,
    column: str,
    colour: str,
    *,
    fill: bool = False,
    thick: bool = False,
    label: str | None = None,
) -> None:
    """A monthly series as steps held to the end of each month, the last one too.

    Parameters
    ----------
    ax : Axes
        Axes that receive the steps, from `figures.theme.new_figure`.
    table : pd.DataFrame
        Monthly rows of one method and quantity, from `figures.recharge.recharge_signals_table`.
    column : str
        Column to draw, in m/month, drawn in mm/month.
    colour : str
        Colour of the steps. Set in `figures.recharge.recharge_signals`.
    fill : bool, optional
        True fills the steps down to zero. Set in `figures.recharge.recharge_signals`.
    thick : bool, optional
        True draws a thicker line.
    label : str | None, optional
        Name in the legend, None for none. Set in `figures.recharge.recharge_signals`.
    """
    style = theme.style_of(ax)
    dates = pd.DatetimeIndex(table["date"])
    edges = np.append(dates.to_numpy(), (dates[-1] + pd.offsets.MonthBegin(1)).to_numpy())
    ax.stairs(
        table[column].to_numpy(float) * MM, edges, color=colour, fill=fill,
        linewidth=style.data_line_width * 1.4 if thick else style.data_line_width,
        baseline=0 if fill else None, label=label,
    )  # fmt: skip


FIGURES = {
    "recharge_estimates": recharge_estimates,
    "recharge_signals": recharge_signals,
    "water_balance_loop": water_balance_loop,
}
"""The figures of this family."""
