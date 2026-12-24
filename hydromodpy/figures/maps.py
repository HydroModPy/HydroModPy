"""Maps: a field of a run at one time or several, or an array of a script, over the relief.

    maps.map(run, "water_table_depth", time="2002-10-15", overlays=["seepage", "outline"])
    maps.cells(model.grid, model.K[0], "hydraulic_conductivity")

The cells are drawn as they are, on any mesh, by xugrid. One cell has one colour, so the map shows
what the solver computed and nothing between two centres.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Any, Literal

import numpy as np
from matplotlib.axes import Axes
from matplotlib.colors import BoundaryNorm, ListedColormap
from matplotlib.figure import Figure

from hydromodpy.errors import DisplayError
from hydromodpy.fields import DIMENSIONS, FIELDS
from hydromodpy.grid import Grid
from hydromodpy.model import Model
from hydromodpy.options import expert, user
from hydromodpy.runs.run import Run

from . import theme
from .backdrop import KNOWN_OVERLAYS, Backdrop, backdrop_at, backdrop_of, overlay
from .quantities import KNOWN, Shown, colour_map, norm_of, shown
from .timeseries import saved_bounds_of

Overlays = Annotated[
    Sequence[str],
    "what is drawn over the values: relief, mesh, outline, streams, outlet, stations, wells, lakes, "
    "barriers, seepage, paths",
    KNOWN_OVERLAYS,
]
Limits = Annotated[
    tuple[float, float] | None, "ends of the colour scale, in the unit the figure shows"
]
Scale = Annotated[Literal["linear", "log"] | None, "scale of the values, the usual one when unset"]
Instant = Annotated[
    str | int, 'a date, "first", "last", or the rank of a period of a run without dates'
]
Time = Annotated[
    str | int | Sequence[str | int],
    'date of the map, "first", "last" or the rank of a period; several give one map each',
]
Variable = Annotated[str, "a field of the run, by its name in FIELDS", KNOWN]
Layer = Annotated[
    int | None, "layer, 0 at the top; unset, the first active one, or their sum for a flow"
]
Statistic = Annotated[
    Literal["mean", "min", "max"] | None, "one map of the whole run in place of one time"
]
Solute = Annotated[str | None, "the solute of a concentration, when the run has several"]

USUAL = ("relief", "outline", "streams", "outlet")
"""The overlays of a map that names none."""


# -- the figures ------------------------------------------------------------------------------


def map(  # noqa: A001  (`figures.map` reads better than any other name)
    run: Run,
    variable: Variable = "water_table_depth",
    *,
    time: Time = "last",
    statistic: Statistic = None,
    layer: Layer = None,
    solute: Solute = None,
    overlays: Overlays = USUAL,
    limits: Limits = None,
    scale: Scale = None,
    contours: Annotated[bool | None, "lines of equal value, drawn on a head when unset"] = None,
    line: Annotated[
        Sequence[tuple[float, float]] | None, "a line to show, the one of a section"
    ] = None,
    window: Annotated[
        tuple[float, float, float, float] | None,
        "part of the map to show: xmin, ymin, xmax, ymax, m",
        user(unset="the whole mesh", unit="m"),
    ] = None,
    columns: Annotated[int, "most maps on one row when time holds several dates", user(ge=1)] = 3,
    contour_levels: Annotated[
        int, "number of contour lines, when contours are drawn", expert(ge=1)
    ] = 10,
    width: theme.Width = "single",
    style: theme.Look = theme.Style(),
) -> Figure:
    """A field over the relief of the catchment.

    `statistic` is taken over the length of the periods: the mean of `seepage_mask` is the share of
    the time a cell seeps. A flow per cell is drawn over the area of the cell.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    variable : Variable, optional
        Name of a field of the run, a key of `fields.FIELDS`.
    time : Time, optional
        Date, "first", "last" or the rank of a period. Several give one map each.
    statistic : Statistic, optional
        "mean", "min" or "max" for one map of the whole run in place of one time.
    layer : Layer, optional
        Layer, 0 at the top. None takes the first active one, or their sum for a flow.
    solute : Solute, optional
        Solute of a concentration, when the run has several.
    overlays : Overlays, optional
        Names drawn over the values, keys of `figures.backdrop.OVERLAYS`.
    limits : Limits, optional
        Ends of the colour scale, in the unit the figure shows.
    scale : Scale, optional
        "linear" or "log" colour scale, None for the usual one of the variable.
    contours : bool | None, optional
        True to draw lines of equal value, None to draw them on a head.
    line : Sequence[tuple[float, float]] | None, optional
        Points (x, y) of a line to show, such as the one of a section.
    window : tuple[float, float, float, float] | None, optional
        Part of the map to show (xmin, ymin, xmax, ymax) in m, None for the whole mesh.
    columns : int, optional
        Most maps on one row when `time` holds several dates.
    contour_levels : int, optional
        Number of contour lines.
    width : theme.Width, optional
        Width on the page, "single", "medium" or "double".
    style : theme.Look, optional
        Look shared by every figure, the keys of `[figures.style]`.

    Returns
    -------
    Figure
        The matplotlib figure.
    """
    how = shown(variable)
    varies = "time" in DIMENSIONS[FIELDS[variable].shape] and statistic is None
    times = [time] if isinstance(time, str | int) or not varies else list(time)
    # the overlays follow the date even under a field without time, unless nothing was solved yet
    dated = varies or "time_bounds" in run.dataset()
    periods = [run.period(t) for t in times] if dated else [0]
    values = [cell_values(run, variable, p, statistic, layer, solute) for p in periods]
    if statistic == "mean" and how.classes:
        how = Shown("", colours="YlGnBu", label=f"Share of the time, {how.classes[-1][1]}")
    # one scale for all the maps, so their colours compare
    norm, extend = norm_of(np.concatenate(values), how, limits, _is_log(how, scale))
    columns = min(len(times), columns)
    rows = -(-len(times) // columns)
    fig, axes = theme.new_figure(
        "double" if columns > 1 else width, 1.0, rows, columns, style=style
    )
    for ax in axes.flat[len(times) :]:
        ax.set_visible(False)
    for ax, period, drawn in zip(axes.flat, periods, values, strict=False):
        back = backdrop_at(run, overlays, period)
        wanted = how.colours == "water_level" if contours is None else contours
        colours = draw_cells(ax, back, drawn, how, norm, contours=wanted, levels=contour_levels)
        if window is not None:
            ax.set_xlim(window[0], window[2])
            ax.set_ylim(window[1], window[3])
        overlay(ax, back, overlays)
        if line is not None:
            ax.plot(*np.asarray(line).T, "--", color=style.colours.ink, linewidth=1.5, zorder=14)
        when = (
            f"{statistic} of the run" if statistic else period_name(run, period) if varies else ""
        )
        theme.title(ax, how.title if columns == 1 else "", when)
        if columns == 1:
            _bar(ax, colours, how, extend=extend)
    if columns > 1:
        shared = [ax for ax in axes.flat if ax.get_visible()]
        bar = fig.colorbar(colours, ax=shared, fraction=0.05, pad=0.02, aspect=30, extend=extend)
        bar.set_label(how.title, fontsize=style.text_size)
        bar.ax.tick_params(labelsize=style.small_text_size)
    theme.signed(fig, run)
    theme.fit_the_map(fig)
    return fig


def cells(
    where: Run | Model | Grid | Backdrop,
    values: np.ndarray,
    variable: str | None = None,
    *,
    label: str = "",
    overlays: Sequence[str] = ("relief", "outline", "streams", "outlet"),
    limits: tuple[float, float] | None = None,
    scale: Literal["linear", "log"] | None = None,
    width: theme.Width = "single",
    style: theme.Look = theme.Style(),
) -> Figure:
    """An array of a script, one value per cell, on a mesh, a Model or a run.

    `variable` is a name of FIELDS when the array holds this field in SI: it gives the unit, the
    colours and the label. Without it the values are drawn as they are, under `label`.

    Parameters
    ----------
    where : Run | Model | Grid | Backdrop
        Run, Model, mesh or backdrop that gives the mesh.
    values : np.ndarray
        One value per cell, in SI when `variable` is given.
    variable : str | None, optional
        Name of a field of `fields.FIELDS`, which gives the unit, the colours and the label. None
        draws the values as they are.
    label : str, optional
        Label of the values when `variable` is None.
    overlays : Sequence[str], optional
        Names drawn over the values, keys of `figures.backdrop.OVERLAYS`.
    limits : tuple[float, float] | None, optional
        Ends of the colour scale, in the unit the figure shows.
    scale : Literal['linear', 'log'] | None, optional
        "linear" or "log" colour scale, None for the usual one of the variable.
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
        When the number of values is not the number of cells.
    """
    back = backdrop_of(where)
    values = np.asarray(values, dtype=float).reshape(-1)
    if len(values) != back.grid.n_cells:
        raise DisplayError(
            f"the array has {len(values)} values and the mesh {back.grid.n_cells} cells, give one "
            "layer at one time",
            code="E700",
        )
    how = Shown(label=label) if variable is None else shown(variable)
    values = in_shown_unit(values, how, back.grid.area)
    fig, axes = theme.new_figure(width, 1.0, style=style)
    ax = axes[0, 0]
    norm, extend = norm_of(values[back.active], how, limits, _is_log(how, scale))
    colours = draw_cells(ax, back, values, how, norm)
    overlay(ax, back, overlays)
    theme.title(ax, how.title)
    _bar(ax, colours, how, extend=extend)
    theme.fit_the_map(fig)
    return fig


# -- the values -------------------------------------------------------------------------------


def cell_values(
    run: Run,
    variable: str,
    period: int,
    statistic: str | None = None,
    layer: int | None = None,
    solute: str | None = None,
) -> np.ndarray:
    """One value per cell of a field, in the unit a figure shows it, NaN out of the model.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    variable : str
        Name of a field of the run, a key of `fields.FIELDS`.
    period : int
        Rank of the saved period, read when `statistic` is None.
    statistic : str | None, optional
        "mean", "min" or "max" over time, None for one period. The mean is weighted by the period
        lengths.
    layer : int | None, optional
        Layer, 0 at the top. None takes the first active one, or their sum for a flow.
    solute : str | None, optional
        Solute of a concentration, when the run has several.

    Returns
    -------
    np.ndarray
        One value per cell in the shown unit, NaN out of the model.

    Raises
    ------
    DisplayError
        When the field has no value per cell.
    """
    how = shown(variable)
    field = run.field(variable, solute)
    if "face" not in field.dims:
        raise DisplayError(f"{variable} has no value per cell, a map cannot show it", code="E700")
    if "time" in field.dims:
        if statistic is None:
            field = field.isel(time=period)
        elif statistic == "mean":
            field = field.weighted(_lengths(run)).mean("time")
        else:
            field = getattr(field, statistic)("time")
    active = run.field("cell_activity").values > 0
    values = field.values.astype(float)
    if values.ndim == 2:
        values = np.where(active, values, np.nan)
        values = values[layer] if layer is not None else _one_per_column(values, how)
    values = np.where(active.any(axis=0), values, np.nan)
    return in_shown_unit(values, how, run.grid().area)


def _one_per_column(values: np.ndarray, how: Shown) -> np.ndarray:
    """(layers, cells) to (cells,): the sum of the flows, or the first layer that has a value.

    Parameters
    ----------
    values : np.ndarray
        (layers, cells) array, NaN without a value. Set in `figures.maps.cell_values`.
    how : Shown
        How the quantity is drawn, from `figures.quantities.shown`.

    Returns
    -------
    np.ndarray
        (cells,) array, the sum of the flows or the first layer with a value.
    """
    held = np.isfinite(values)
    if how.layers == "sum":
        return np.where(held.any(axis=0), np.nansum(values, axis=0), np.nan)
    return np.take_along_axis(values, held.argmax(axis=0)[None], axis=0)[0]


def _lengths(run: Run) -> Any:
    """The length of each saved period, in seconds, as weights of a mean over time.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.

    Returns
    -------
    Any
        Length of each saved period in seconds, along `time`.
    """
    import xarray as xr

    bounds = saved_bounds_of(run)
    lengths = (
        (bounds[:, 1] - bounds[:, 0]) / np.timedelta64(1, "s")
        if bounds.dtype.kind == "M"
        else (bounds[:, 1] - bounds[:, 0])
    )
    return xr.DataArray(np.asarray(lengths, dtype=float), dims="time")


def in_shown_unit(values: np.ndarray, how: Shown, area: np.ndarray) -> np.ndarray:
    """SI values in the unit of the figure, a flow per cell over the `area` of its cell, m2.

    Parameters
    ----------
    values : np.ndarray
        Values in SI.
    how : Shown
        How the quantity is drawn, from `figures.quantities.shown`.
    area : np.ndarray
        Area of each cell in m2, from `Grid.area`, used for a flow drawn per area.

    Returns
    -------
    np.ndarray
        Values in the unit of the figure.
    """
    return values * how.factor / (area if how.per_area else 1.0)


def period_name(run: Run, period: int) -> str:
    """What a reader calls a period: October 2002, 2002, 2002-10-15, or day 30 without a date.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    period : int
        Rank of the saved period.

    Returns
    -------
    str
        Name of the period, such as a month, a year, a date or a day number.
    """
    data = run.dataset()
    start, end = data["time_bounds"].values[period]
    if not int(data.attrs.get("dated", 1)):
        if data.sizes["time"] == 1:
            return "steady state"
        seconds = (end - data["time_bounds"].values[0][0]) / np.timedelta64(1, "s")
        return f"day {seconds / 86_400:g}"
    days = (end - start) / np.timedelta64(1, "D")
    first = start.astype("datetime64[D]").item()
    if first.day == 1 and 28 <= days <= 31:
        return f"{first:%B %Y}"
    if days < 1:
        return f"{start.astype('datetime64[m]').item():%Y-%m-%d %H:%M}"
    if days == 1:
        return f"{first:%Y-%m-%d}"
    after = end.astype("datetime64[D]").item()
    if (first.month, first.day, after.month, after.day) == (1, 1, 1, 1):
        last_year = after.year - 1
        return f"{first.year}" if last_year == first.year else f"{first.year} to {last_year}"
    last = (end - np.timedelta64(1, "s")).astype("datetime64[D]").item()
    return f"{first:%Y-%m-%d} to {last:%Y-%m-%d}"


# -- the drawing ------------------------------------------------------------------------------


def draw_cells(
    ax: Axes,
    back: Backdrop,
    values: np.ndarray,
    how: Shown,
    norm: Any,
    *,
    contours: bool = False,
    levels: int = 10,
) -> Any:
    """The coloured cells on the axes of a map. Gives what a colour bar reads.

    Parameters
    ----------
    ax : Axes
        Axes of the map.
    back : Backdrop
        Backdrop of the map, from `figures.backdrop.backdrop_of` or `figures.backdrop.backdrop_at`.
    values : np.ndarray
        One value per cell, in the shown unit.
    how : Shown
        How the quantity is drawn, from `figures.quantities.shown`.
    norm : Any
        Colour normalisation, replaced for a category.
    contours : bool, optional
        True to draw lines of equal value. Set in `figures.maps.map`.
    levels : int, optional
        Number of contour lines.

    Returns
    -------
    Any
        The plotted collection a colour bar reads.
    """
    style = theme.style_of(ax)
    import xarray as xr
    import xugrid

    grid = back.grid
    if how.classes:
        colours, norm = class_colours(how, style)
    else:
        colours = colour_map(how.colours, style.ramps)
    mesh = xugrid.Ugrid2d(*grid.vertices[:, :2].T.astype(float), -1, grid.cells)
    drawn = np.where(back.active, values, np.nan)
    array = xugrid.UgridDataArray(xr.DataArray(drawn, dims=mesh.face_dimension), mesh)
    ax.set_facecolor(style.colours.paper)
    found = array.ugrid.plot(ax=ax, cmap=colours, norm=norm, add_colorbar=False, zorder=1)
    known = np.isfinite(drawn)
    if contours and np.unique(drawn[known]).size > 1:
        # the contours are drawn between the centres of the cells, and an empty one has no value
        lines = array.isel({mesh.face_dimension: known}).ugrid.plot.contour(
            ax=ax,
            levels=levels,
            colors=style.colours.ink,
            linewidths=0.4,
            add_colorbar=False,
            zorder=3,
        )
        ax.clabel(lines, fontsize=style.tiny_size, fmt="%g")
    (x0, y0), (x1, y1) = grid.vertices[:, :2].min(axis=0), grid.vertices[:, :2].max(axis=0)
    ax.set_xlim(x0, x1)
    ax.set_ylim(y0, y1)
    theme.map_frame(ax)
    return found


def class_colours(
    how: Shown, style: theme.Style = theme.Style()
) -> tuple[ListedColormap, BoundaryNorm]:
    """One colour per class of a category, the first one being the absence of the others.

    Parameters
    ----------
    how : Shown
        How the quantity is drawn, from `figures.quantities.shown`.
    style : theme.Style, optional
        Look shared by every figure, the keys of `[figures.style]`.

    Returns
    -------
    colours : ListedColormap
        Colour map with one colour per class.
    norm : BoundaryNorm
        Boundaries around each class value.
    """
    values = [value for value, _ in how.classes]
    palette = [style.colours.no_data, *theme.colours(len(values) - 1, style)]
    edges = [values[0] - 0.5, *(value + 0.5 for value in values)]
    return ListedColormap(palette), BoundaryNorm(edges, len(values))


def _bar(ax: Axes, colours: Any, how: Shown, extend: str) -> None:
    """The colour bar, with the names of the classes for a category.

    Parameters
    ----------
    ax : Axes
        Axes of the map. From `figures.theme.new_figure` or set in `figures.maps.map`.
    colours : Any
        Plotted cells, from `figures.maps.draw_cells`.
    how : Shown
        How the quantity is drawn, from `figures.quantities.shown`.
    extend : str
        Arrowed ends of the colour bar, from `figures.quantities.norm_of`.
    """
    bar = theme.colour_bar(ax, colours, extend="neither" if how.classes else extend)
    if how.classes:
        bar.set_ticks([value for value, _ in how.classes], labels=[name for _, name in how.classes])


def _is_log(how: Shown, scale: str | None) -> bool:
    """Tell whether the colour scale is logarithmic.

    Parameters
    ----------
    how : Shown
        How the quantity is drawn, from `figures.quantities.shown`.
    scale : str | None
        "linear" or "log", None for the usual one of the quantity.

    Returns
    -------
    bool
        True for a log scale.
    """
    return how.log if scale is None else scale == "log"


FIGURES = {"map": map}
"""The figures of this family. `cells` takes an array, so only a script calls it."""
