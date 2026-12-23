"""The water budget of a run over a zone, and the closure error of its solver.

The solver writes every per-cell budget term positive when water enters the cell and negative when
it leaves it, storage included (`budget.py`), so the table `budgets` gives each term of a zone an
inflow and an outflow per period, and over one period the sum of all the terms of a cell is zero.

`water_budget` draws each term along time as stacked steps, the inflow above zero and the outflow
below, and beside it the mean of each side over the run, weighted by the length of the periods. The
elastic and yield storage are one storage term, and a term that stays at zero is left out. A period
the solver did not save is a gap: nothing is drawn there and it does not count in the mean. The
figure is in mm/day over the area of the zone, or in m3/s with `unit="m3/s"`; `water_budget_table`
gives the numbers in m3/s with both sides of every term and their net. A coastal strip has no
catchment and is drawn with `zone="domain"`.

Over the catchment the terms do not close by themselves: what crosses the divide underground is
the closing term, drawn as "Across the divide" when it is above 0.1 % of the largest term. It is
found by difference, the negative sum of the other terms, there is no face flow to check it against.
Over the domain there is no such term: the sum of the terms is the closure error of the solver,
drawn by `budget_error` at each period, in percent, one panel per quantity of the table
`mass_balance`.
"""

from __future__ import annotations

from typing import Annotated, Literal

import numpy as np
import pandas as pd
from matplotlib.axes import Axes
from matplotlib.cbook import contiguous_regions
from matplotlib.figure import Figure

from hydromodpy.errors import DisplayError, NotFoundError, nearest
from hydromodpy.fields import FIELDS, SERIES
from hydromodpy.options import expert
from hydromodpy.runs.run import Run

from . import theme
from .quantities import MM_PER_DAY, shown
from .timeseries import days_axis, on_axis, time_bounds_of
from .zones import Zone, zone_area, zone_cells, zone_of

Unit = Annotated[Literal["mm/day", "m3/s"], "mm/day over the area of the zone, or m3/s"]
DivideShare = Annotated[
    float,
    "share of the largest term above which the flow across the divide is drawn",
    expert(ge=0.0, le=1.0, unit="-"),
]

ZONES = ("catchment", "domain")
"""The zones a run can be summed over, the ones `zones.py` gives."""
UNITS = ("mm/day", "m3/s")
"""The units of `water_budget`."""
STORAGE_TERMS = ("budget_storage_elastic", "budget_storage_yield")
"""The two storage terms of a cell, drawn as one `budget_storage` term."""
EXCLUDED_TERMS = ("constant_head_stream", "transfer_lake")
"""No aquifer term of their own: a subset of `budget_constant_head`, and a lake transfer the mover
routes, not a loss of the aquifer."""
ZERO_SHARE = 1.0e-12  # a term below this share of the largest one stays at zero and is left out
DIVIDE_TERM = "across_the_divide"
"""The closing term of the catchment, found by difference, drawn as "Across the divide"."""


# -- the numbers: the tables -------------------------------------------------------------------


def per_period(run: Run, frame: pd.DataFrame, key: str, values: tuple[str, ...]) -> pd.DataFrame:
    """One row per period and per `key` of a table, with `start`, `end`, the key and the values.

    A period the table has no row for keeps a row with NaN values: it is a gap, not a zero.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    frame : pd.DataFrame
        Table with a column `timestep`, a column `key` and the columns `values`, such as one of
        `runs.run.Run.table`. From `Run.table` or set in `figures.budget.water_budget_table`.
    key : str
        Column that names the series, such as "term" or "quantity".
    values : tuple[str, ...]
        Columns to keep. Set in `figures.budget.budget_error_table` or
        `figures.budget.water_budget_table`.

    Returns
    -------
    pd.DataFrame
        Table with columns `start`, `end`, the key and the values, with `attrs["dated"]`.
    """
    starts, ends, dated = time_bounds_of(run)
    axis_start, axis_end = on_axis(starts, ends, dated)
    frames = []
    for name, group in frame.groupby(key, sort=False):
        held = group.set_index("timestep").reindex(np.arange(len(starts)))
        frames.append(
            pd.DataFrame(
                {
                    "start": axis_start,
                    "end": axis_end,
                    key: name,
                    **{value: held[value].to_numpy(float) for value in values},
                }
            )
        )
    table = pd.concat(frames, ignore_index=True)
    table.attrs["dated"] = dated
    return table


def peak_of(values: np.ndarray) -> float:
    """The largest absolute value of a per-period series, 0 when it has no finite one.

    Parameters
    ----------
    values : np.ndarray
        One value per period, NaN where the period has none. Set in
        `figures.budget.water_budget_table`.

    Returns
    -------
    float
        Largest absolute finite value, or 0.
    """
    finite = values[np.isfinite(values)]
    return float(np.abs(finite).max()) if finite.size else 0.0


def mean_of_periods(values: np.ndarray, lengths: np.ndarray) -> float:
    """The mean of a per-period series, each saved period weighted by its length in seconds.

    A period without a value (NaN) does not count in the mean.

    Parameters
    ----------
    values : np.ndarray
        One value per period, NaN where the period has none. Set in
        `figures.budget.water_budget_table`.
    lengths : np.ndarray
        Length of each period, in s. Set in `figures.budget.water_budget_table`.

    Returns
    -------
    float
        Weighted mean, NaN when no period has a value.
    """
    held = np.isfinite(values)
    total = float(np.sum(lengths[held]))
    return float(np.sum(values[held] * lengths[held]) / total) if total > 0.0 else float("nan")


def water_budget_table(
    run: Run, *, zone: Zone = "catchment", divide_share: DivideShare = 1.0e-3
) -> pd.DataFrame:
    """The budget terms of a zone along time and their mean over the run, in m3/s.

    One row per period and term, with `start` and `end` on the axis of the figure, `term`,
    `flux_in` and `flux_out` (the two sides of the term in the period) and `flux`, their net,
    positive when water enters the aquifer. `mean_in` and `mean_out` are the means of the two
    sides over the run, each period weighted by its length and a period the solver did not save
    left out. The elastic and yield storage are one `budget_storage` term, and a term that stays
    at zero is left out. Over the catchment, the closing term `across_the_divide` (found by
    difference, the negative sum of the other terms) is added when it is above `divide_share`
    of the largest term; over the domain there is none.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    zone : Zone, optional
        "catchment" for the cells that drain to the outlet, "domain" for every active cell.
    divide_share : DivideShare, optional
        Share of the largest term above which the flow across the divide is added.

    Returns
    -------
    pd.DataFrame
        One row per period and term, fluxes in m3/s, with `attrs["zone"]` and `attrs["dated"]`.

    Raises
    ------
    DisplayError
        When the zone is unknown, the run holds no budget for it, or every term is zero.
    """
    if zone not in ZONES:
        raise DisplayError(f"{run.name} has no zone {zone!r}{nearest(zone, ZONES)}", code="E700")
    try:
        budgets = run.table("budgets")
    except NotFoundError:
        raise DisplayError(
            f"{run.name} kept no budget term, the solver wrote no budget listing", code="E700"
        ) from None
    name = zone_of(run, zone)
    rows = budgets[budgets["zone_id"] == name]
    if rows.empty:
        raise DisplayError(
            f"the table budgets of {run.name} holds no {name!r} rows, it has "
            f"{', '.join(sorted(set(budgets['zone_id'])))} zone(s)",
            code="E700",
        )
    starts, ends, dated = time_bounds_of(run)
    steps = np.arange(len(starts))
    lengths = (ends - starts).astype(float)
    inflow: dict[str, np.ndarray] = {}
    outflow: dict[str, np.ndarray] = {}
    for term, group in rows.groupby("term"):
        if term in EXCLUDED_TERMS:
            continue
        held = group.set_index("timestep").reindex(steps)
        inflow[term] = held["flux_in"].to_numpy(float)
        outflow[term] = held["flux_out"].to_numpy(float)
    for part in STORAGE_TERMS:  # one storage term, however the solver split it
        if part in inflow:
            inflow["budget_storage"] = inflow.pop(part) + inflow.get("budget_storage", 0.0)
            outflow["budget_storage"] = outflow.pop(part) + outflow.get("budget_storage", 0.0)
    largest = max((max(peak_of(inflow[t]), peak_of(outflow[t])) for t in inflow), default=0.0)
    if largest == 0.0:
        raise DisplayError(f"{run.name} has every budget term at zero over the {name}", code="E700")
    order = [t for t in dict.fromkeys((*TERMS, *inflow)) if t in inflow]
    order = [
        t for t in order if max(peak_of(inflow[t]), peak_of(outflow[t])) > ZERO_SHARE * largest
    ]
    # over the catchment, what crosses the divide closes the budget; a catchment that is the whole
    # domain has no divide, and what is left is the closure error of the solver
    if name == "catchment" and not np.array_equal(zone_cells(run), zone_cells(run, "domain")):
        residual = -np.sum([inflow[t] - outflow[t] for t in order], axis=0)
        if peak_of(residual) > divide_share * largest:
            order.append(DIVIDE_TERM)
            inflow[DIVIDE_TERM] = np.maximum(residual, 0.0)
            outflow[DIVIDE_TERM] = np.maximum(-residual, 0.0)
    long = pd.concat(
        pd.DataFrame(
            {"timestep": steps, "term": term, "flux_in": inflow[term], "flux_out": outflow[term]}
        )
        for term in order
    )
    long["flux"] = long["flux_in"] - long["flux_out"]
    table = per_period(run, long, "term", ("flux_in", "flux_out", "flux"))
    table["mean_in"] = table["term"].map({t: mean_of_periods(inflow[t], lengths) for t in order})
    table["mean_out"] = table["term"].map({t: mean_of_periods(outflow[t], lengths) for t in order})
    table.attrs["zone"] = name
    table.attrs["dated"] = dated
    return table


def budget_error_table(run: Run) -> pd.DataFrame:
    """The closure error of the solver at each period, one row per quantity, in percent.

    Columns `start` and `end` on the axis of the figure, `quantity` (water, each solute as the
    project writes its name) and `percent_error` of the table `mass_balance`.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.

    Returns
    -------
    pd.DataFrame
        One row per period and quantity, with `percent_error` in percent.

    Raises
    ------
    DisplayError
        When the run kept no `mass_balance` table.
    """
    if "mass_balance" not in run.tables():
        raise DisplayError(
            f"{run.name} kept no mass_balance table, the solver wrote no listing", code="E700"
        )
    table = per_period(run, run.table("mass_balance"), "quantity", ("percent_error",))
    table.attrs["dated"] = time_bounds_of(run)[2]
    return table


# -- the figures ------------------------------------------------------------------------------


def water_budget(
    run: Run,
    *,
    zone: Zone = "catchment",
    unit: Unit = "mm/day",
    divide_share: DivideShare = 1.0e-3,
    width: theme.Width = "double",
    style: theme.Look = theme.Style(),
) -> Figure:
    """The budget terms of a zone along time as stacked steps, and their mean over the run.

    Above zero what enters the aquifer, below what leaves it, a term that does both in the same
    period keeps its two sides. `unit="mm/day"` draws the terms over the area of the zone,
    `unit="m3/s"` the flows of the table. Over the catchment the closing term "Across the divide"
    is drawn when it is above `divide_share` of the largest term; over the domain there is none.
    A steady run draws only the means.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    zone : Zone, optional
        "catchment" for the cells that drain to the outlet, "domain" for every active cell.
    unit : Unit, optional
        "mm/day" over the area of the zone, or "m3/s".
    divide_share : DivideShare, optional
        Share of the largest term above which the flow across the divide is drawn.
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
        When the unit or the zone is unknown, the run holds no budget for the zone, or every term is
        zero.
    """
    if unit not in UNITS:
        raise DisplayError(f"unit {unit!r} is not drawn{nearest(unit, UNITS)}", code="E700")
    table = water_budget_table(run, zone=zone, divide_share=divide_share)
    name = table.attrs["zone"]
    if unit == "mm/day":
        factor = MM_PER_DAY / zone_area(run, name)
        unit_text = shown("recharge_rate").unit
    else:
        factor, unit_text = 1.0, shown("discharge").unit
    terms = list(dict.fromkeys(table["term"]))
    colours = term_colours(terms, style)
    data = run.dataset()
    flags = np.asarray(data["period_steady"].values) if "period_steady" in data else None
    steady = table["start"].nunique() == 1 or (flags is not None and bool(np.all(flags)))
    # the two panels do not share their x axis: time on the steps, term names on the means
    fig, axes = theme.new_figure(
        width, 0.45 if steady else 0.80, 1, 1 if steady else 2, style=style
    )
    panel = axes[:, 0] if steady else axes[0]
    if not steady:
        stack_steps(panel[0], table, terms, factor, colours)
        if not table.attrs["dated"]:
            days_axis(panel[0])
        theme.dress(panel[0], ylabel=f"Budget terms\n({unit_text})")
        theme.legend(panel[0], loc="lower right", bbox_to_anchor=(1.0, 1.01), ncols=2)
    means = panel[-1]
    first = table.drop_duplicates("term").set_index("term")
    x = np.arange(len(terms))
    bottom = -np.asarray([first.loc[t, "mean_out"] for t in terms]) * factor
    heights = (
        np.asarray([first.loc[t, "mean_in"] + first.loc[t, "mean_out"] for t in terms]) * factor
    )
    means.bar(x, heights, bottom=bottom, color=[colours[t] for t in terms], width=0.8)
    means.axhline(0.0, color=style.colours.ink, linewidth=style.line_width)
    means.set_xticks(x, [label_of(term) for term in terms], rotation=30, ha="right")
    means.tick_params(axis="x", labelsize=style.small_text_size)
    theme.dress(
        means,
        xlabel="positive enters the aquifer, negative leaves it",
        ylabel=f"Mean budget terms\n({unit_text})",
    )
    theme.title(means, left="Mean over the run" if not steady else "Steady run")
    theme.letter(list(panel))
    return theme.signed(fig, run)


def budget_error(
    run: Run, *, width: theme.Width = "double", style: theme.Look = theme.Style()
) -> Figure:
    """The closure error of the solver at each period, in percent, one panel per quantity.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    width : theme.Width, optional
        Width on the page, "single", "medium" or "double".
    style : theme.Look, optional
        Look shared by every figure, the keys of `[figures.style]`.

    Returns
    -------
    Figure
        The matplotlib figure.
    """
    table = budget_error_table(run)
    quantities = list(dict.fromkeys(table["quantity"]))
    fig, axes = theme.new_figure(width, 0.36, len(quantities), 1, sharex=True, style=style)
    for ax, quantity in zip(axes[:, 0], quantities, strict=True):
        held = table[table["quantity"] == quantity]
        edges = np.append(held["start"].to_numpy(), held["end"].to_numpy()[-1])
        ax.stairs(held["percent_error"].to_numpy(float), edges, color=style.colours.other, linewidth=style.data_line_width)  # fmt: skip
        ax.axhline(0.0, color=style.colours.ink, linewidth=style.line_width)
        theme.dress(ax, ylabel="Closure error (%)")
        worst = float(np.nanmax(np.abs(held["percent_error"])))
        theme.title(ax, left=quantity, right=f"max |{worst:.3g} %|")
    if not table.attrs["dated"]:
        days_axis(axes[-1, 0])
    theme.letter(axes[:, 0])
    return theme.signed(fig, run)


# -- the drawing ------------------------------------------------------------------------------


def stack_steps(
    ax: Axes,
    table: pd.DataFrame,
    terms: list[str],
    factor: float,
    colours: dict[str, str] | None = None,
) -> None:
    """Each term as filled steps: what enters the aquifer stacked above zero, what leaves below.

    When the table gives `flux_in` and `flux_out` the two sides are stacked as they are, else the
    positive part of the net `flux` goes above and its negative part below. A period without a row
    leaves a gap. `colours` gives the colour of each term, `term_colours` builds one when it is None.

    Parameters
    ----------
    ax : Axes
        Axes to draw on. From `figures.theme.new_figure` or set in `figures.budget.water_budget`.
    table : pd.DataFrame
        One row per period and term, with `start`, `end`, `term` and either `flux_in` and `flux_out`
        or the net `flux`. From `figures.budget.water_budget_table` or set in
        `figures.lakes.lake_budget`.
    terms : list[str]
        Names of the terms, in stacking order. Set in `figures.budget.water_budget` or
        `figures.lakes.lake_budget`.
    factor : float
        Multiplier from the unit of the table to the unit of the axis.
    colours : dict[str, str] | None, optional
        Colour of each term. None builds them with `figures.budget.term_colours`. From
        `figures.budget.term_colours` or `figures.lakes._flow_colours`.
    """
    style = theme.style_of(ax)
    if colours is None:
        colours = term_colours(terms, style)
    one = table[table["term"] == terms[0]]
    edges = np.append(one["start"].to_numpy(), one["end"].to_numpy()[-1])
    if {"flux_in", "flux_out"} <= set(table.columns):
        entering = {t: table.loc[table["term"] == t, "flux_in"].to_numpy(float) for t in terms}
        leaving = {t: -table.loc[table["term"] == t, "flux_out"].to_numpy(float) for t in terms}
    else:
        net = {t: table.loc[table["term"] == t, "flux"].to_numpy(float) for t in terms}
        entering = {t: np.maximum(net[t], 0.0) for t in terms}
        leaving = {t: np.minimum(net[t], 0.0) for t in terms}
    top = np.zeros(len(edges) - 1)
    bottom = np.zeros(len(edges) - 1)
    for term in terms:
        colour = colours[term]
        top = fill_step(ax, edges, top, entering[term] * factor, colour, label_of(term))
        bottom = fill_step(ax, edges, bottom, leaving[term] * factor, colour)
    ax.axhline(0.0, color=style.colours.ink, linewidth=style.line_width)


def fill_step(
    ax: Axes,
    edges: np.ndarray,
    base: np.ndarray,
    part: np.ndarray,
    colour: str,
    label: str | None = None,
) -> np.ndarray:
    """One stacked filled step from `base` to `base + part`, held to the end of each period.

    Parameters
    ----------
    ax : Axes
        Axes to draw on. From `figures.theme.new_figure` or set in `figures.budget.water_budget`.
    edges : np.ndarray
        Ends of the periods along x, one more value than `base`. Set in
        `figures.budget.stack_steps`.
    base : np.ndarray
        Value each step starts from, one per period. Set in `figures.budget.stack_steps`.
    part : np.ndarray
        Height of each step, NaN for a gap. Set in `figures.budget.stack_steps`.
    colour : str
        Fill colour. Set in `figures.budget.stack_steps`.
    label : str | None, optional
        Legend label, None for none. From `figures.budget.label_of`.

    Returns
    -------
    np.ndarray
        Top of the steps, `base + part`.
    """
    high = base + part
    # one polygon per run of periods without a gap: a step ends with its period, not at the gap
    for first, end in contiguous_regions(np.isfinite(high)):
        ax.fill_between(
            edges[first : end + 1],
            np.append(base[first:end], base[end - 1]),
            np.append(high[first:end], high[end - 1]),
            step="post",
            color=colour,
            linewidth=0,
            label=label,
        )
        label = None
    return high


def label_of(term: str) -> str:
    """The label of a budget term, the one written for it, else the one of its field or series.

    Parameters
    ----------
    term : str
        Name of a budget term. Set in `figures.budget.stack_steps` or `figures.budget.water_budget`.

    Returns
    -------
    str
        Label to show for the term.
    """
    if term in LABELS:
        return LABELS[term]
    row = FIELDS.get(term) or SERIES.get(term)
    return row.label if row is not None else term.replace("budget_", "").replace("_", " ")


def term_colours(terms: list[str], style: theme.Look = theme.Style()) -> dict[str, str]:
    """One colour per term: its colour name in `TERMS` when it has one, else the series palette.

    Two terms of a run never share a colour: a name already taken by another term sends the next
    one to the palette, and the palette entries already taken are skipped.

    Parameters
    ----------
    terms : list[str]
        Names of the terms, in stacking order. Set in `figures.budget.water_budget` or
        `figures.lakes.lake_budget`.
    style : theme.Look, optional
        Look shared by every figure, the keys of `[figures.style]`.

    Returns
    -------
    dict[str, str]
        Colour of each term, by name.
    """
    colours: dict[str, str] = {}
    taken: set[str] = set()
    for term in terms:
        name = TERMS.get(term)
        colour = getattr(style.colours, name) if name is not None else None
        if colour is not None and colour not in taken:
            colours[term] = colour
            taken.add(colour)
    for rank, term in enumerate(terms):
        if term in colours:
            continue
        colours[term] = next(
            (c for c in style.series_colours if c not in taken),
            style.series_colours[rank % len(style.series_colours)],
        )
        taken.add(colours[term])
    return colours


TERMS = {
    "budget_recharge": "recharge",
    "budget_constant_head": "constant_head",
    "budget_well": None,
    "budget_dry_deficit": None,
    "budget_stream": "stream",
    "aquifer_to_stream": "stream",
    "budget_lake": None,
    "aquifer_to_lake": None,
    "budget_evapotranspiration": "evapotranspiration",
    "budget_drain": "drain",
    "budget_drain_to_mover": "drain",
    "budget_surface_excess": None,
    "budget_storage": "storage",
}
"""The budget terms in stacking order, each with its colour name in `figure_style.Colours`; None takes the
series palette, for the terms that have no colour of their own."""
LABELS = {DIVIDE_TERM: "Across the divide"}
"""The labels written for the terms that have no field or series to name them."""


FIGURES = {"water_budget": water_budget, "budget_error": budget_error}
"""The figures of this family."""
