"""Vertical sections of a run: the aquifer cut along a line, and the streams along their main branch.

    section(run, "water_table_altitude", line=[[389175, 6815000], [389175, 6826000]], time="2002-10-15")
    section(run, "hydraulic_conductivity", scale="log")
    stream_profile(run, time="last")

A section is a vertical cut: distance along the line against elevation. The cells the line
crosses come from the exact intersection of the line with each cell polygon, so their entry
and exit distances are right on any mesh. `section_table` gives what the figure draws, in SI.
"""

from __future__ import annotations

from collections.abc import Sequence
from functools import partial
from typing import Annotated, Any

import numpy as np
import pandas as pd
from matplotlib.axes import Axes
from matplotlib.collections import PolyCollection
from matplotlib.figure import Figure

from hydromodpy.errors import DisplayError, NotFoundError
from hydromodpy.fields import DIMENSIONS, FIELDS
from hydromodpy.grid import cell_polygons
from hydromodpy.options import dev, user
from hydromodpy.runs.run import Run

from . import theme
from .maps import Instant, Limits, Scale, Solute, Variable, in_shown_unit, period_name
from .quantities import colour_map, norm_of, shown
from .zones import zone_cells

Line = Annotated[
    Sequence[tuple[float, float]] | None,
    "points of the cut, x and y, m; unset, from west to east through the outlet",
    user(unset="west to east through the outlet", unit="m"),
]
TouchLength = Annotated[
    float,
    "a piece of cell shorter than this along the line is a touch of a corner, not a crossing",
    dev(gt=0.0, unit="m"),
]

HEADINGS = (  # the way a line runs, by sector of 45 degrees from the east towards the north
    "west to east", "south-west to north-east", "south to north", "south-east to north-west",
    "east to west", "north-east to south-west", "north to south", "north-west to south-east",
)  # fmt: skip
COLUMNS = (
    "start", "end", "cell", "layer", "top", "bottom", "base", "ground", "bed", "water_table", "value",
)  # fmt: skip


# -- the section ------------------------------------------------------------------------------


def section(
    run: Run,
    variable: Variable = "water_table_altitude",
    *,
    line: Line = None,
    time: Instant = "last",
    solute: Solute = None,
    limits: Limits = None,
    scale: Scale = None,
    touch_length: TouchLength = 1.0e-6,
    width: theme.Width = "double",
    style: theme.Look = theme.Style(),
) -> Figure:
    """The aquifer along a line of two or more points, at one date.

    Without `line`, the cut is the west-east line through the outlet cell, or through the
    middle of the catchment (the mean northing of its cells) when the run has no outlet.
    A variable with one value per column (`water_table_altitude`, the ground) draws the
    ground, the water table, the base, the saturated and unsaturated parts, the layer
    interfaces, the seepage cells as dots and a lake as open water from its bed to its stage. A
    variable per layer (K, concentration, head, Sy) draws the cells of each layer coloured on
    their true thickness, the water table over them and a colour bar. The right title gives
    the date, the direction, the length and the vertical exaggeration.

    Parameters
    ----------
    run : Run
        Run whose section is drawn.
    variable : Variable, optional
        Field of the run, by its name in FIELDS.
    line : Line, optional
        Points (x, y) of the cut, in m, None for the west to east line.
    time : Instant, optional
        Date to draw, "first", "last", or the rank of a period of a run without dates.
    solute : Solute, optional
        Solute of a concentration, needed when the run has several.
    limits : Limits, optional
        Ends of the colour scale, in the unit the figure shows.
    scale : Scale, optional
        Scale of the colours, None for the usual one of the variable.
    touch_length : TouchLength, optional
        Length in m under which a piece of cell is a touch of a corner and not a crossing.
    width : theme.Width, optional
        Width on the page, 85, 120 or 180 mm.
    style : theme.Look, optional
        Look shared by every figure, from `[figures.style]`.

    Returns
    -------
    Figure
        Section along the line.
    """
    table = section_table(
        run, variable, line=line, time=time, solute=solute, touch_length=touch_length
    )
    how, period = shown(variable), run.period(time)
    layered = "layer" in DIMENSIONS[FIELDS[variable].shape]
    fig, axes = theme.new_figure(width, 0.55, style=style)
    ax = axes[0, 0]
    area = run.grid().area[table["cell"].to_numpy()]
    values = in_shown_unit(table["value"].to_numpy(float), how, area)
    if layered:
        norm, extend = norm_of(values, how, limits, how.log if scale is None else scale == "log")
        drawn = _rectangles(ax, table, values, colour_map(how.colours, style.ramps), norm)
        theme.colour_bar(ax, drawn, how.title, extend=extend)
    else:
        _fills(ax, table, touch_length)
    rows = table[table["layer"] == table["layer"].min()]  # one row per piece of cell
    colours = style.colours
    dry_land = rows["ground"].where(rows["bed"].isna())
    step = partial(_stepped, ax, rows, touch_length)
    step(dry_land, colours.ground, style.data_line_width, "Ground", 4)
    step(rows["base"], colours.reference, style.line_width, "Model base", 4)
    tops = run.field("layer_top").values[1:, rows["cell"].to_numpy()]
    for rank, top in enumerate(tops):
        label = "Layer interface" if rank == 0 else None
        step(top, colours.reference, style.line_width, label, 3, dash=True)
    if np.isfinite(rows["water_table"]).any():
        water, thick = rows["water_table"], style.data_line_width * 1.3
        step(water, colours.water_table, thick, "Water table", 5)
    _seepage(ax, run, rows, period)
    level = _lakes(ax, run, rows, period, touch_length)
    ax.set_xlim(float(table["start"].min()), float(table["end"].max()))
    ax.set_ylim(float(np.nanmin(rows["base"])), float(np.nanmax([rows["ground"].max(), level])))
    theme.dress(ax, "Distance along the section (m)", "Elevation (m)")
    trace = _trace(run, line)
    theme.title(ax, how.title, _right_title(run, trace, period, fig, ax))
    theme.legend(ax)
    theme.signed(fig, run)
    # the exaggeration is the one of the axes with all their texts around them
    theme.title(ax, how.title, _right_title(run, trace, period, fig, ax))
    return fig


def section_table(
    run: Run,
    variable: Variable = "water_table_altitude",
    *,
    line: Line = None,
    time: Instant = "last",
    solute: Solute = None,
    touch_length: TouchLength = 1.0e-6,
) -> pd.DataFrame:
    """What `section` draws, in SI: one row per piece of cell and per layer.

    `start` and `end` are the distances in m along the line where it enters and leaves the
    cell piece, `cell` the cell index, `layer` the layer from 0 at the top (-1 when the
    variable has one value per column), `top` and `bottom` the layer elevations, `base`
    the bottom of the model, `ground` the land surface, `bed` the bottom of the open water (NaN
    out of a lake), `water_table` its altitude at the same period (NaN when the run holds
    none), `value` the variable in SI, all in m, NaN on a dry cell.

    Parameters
    ----------
    run : Run
        Run whose section is read.
    variable : Variable, optional
        Field of the run, by its name in FIELDS.
    line : Line, optional
        Points (x, y) of the cut, in m, None for the west to east line.
    time : Instant, optional
        Date to read, "first", "last", or the rank of a period of a run without dates.
    solute : Solute, optional
        Solute of a concentration, needed when the run has several.
    touch_length : TouchLength, optional
        Length in m under which a piece of cell is a touch of a corner and not a crossing.

    Returns
    -------
    pd.DataFrame
        Columns `start`, `end`, `cell`, `layer`, `top`, `bottom`, `base`, `ground`, `bed`,
        `water_table` and `value`.

    Raises
    ------
    DisplayError
        When the variable has no value per cell, or one value per column and is not an altitude, or
        the line cannot be cut.
    """
    shown(variable)  # refuses an unknown name, E701
    shape = DIMENSIONS[FIELDS[variable].shape]
    if "face" not in shape:
        raise DisplayError(
            f"{variable} has no value per cell, a section cannot show it", code="E700"
        )
    if "layer" not in shape and FIELDS[variable].quantity not in ("head", "elevation"):
        raise DisplayError(
            f"{variable} has one value per column and is not an altitude, give a variable per layer, or draw it as a map",
            code="E700",
        )
    field, period = run.field(variable, solute), run.period(time)
    if "time" in field.dims:
        field = field.isel(time=period)
    pieces = _pieces(run, _trace(run, line), touch_length)
    cells = pieces["cell"].to_numpy()
    ground = run.field("ground_altitude").values[cells]
    try:
        water = run.field("water_table_altitude").isel(time=period).values[cells]
    except NotFoundError:
        water = np.full(len(cells), np.nan)
    top, bottom = run.field("layer_top").values, run.field("layer_bottom").values
    base, bed = bottom[-1, cells], _lake_bed(run, cells, ground, bottom)
    layers = range(field.values.shape[0]) if "layer" in shape else (-1,)
    rows = []
    for layer in layers:
        rows.append(
            pieces.assign(
                layer=layer,
                top=top[layer, cells] if layer >= 0 else ground,
                bottom=bottom[layer, cells] if layer >= 0 else base,
                base=base,
                ground=ground,
                bed=bed,
                water_table=water,
                value=field.values[layer, cells] if layer >= 0 else field.values[cells],
            )
        )
    table = pd.concat(rows, ignore_index=True)
    table = table.sort_values(["start", "layer"], kind="stable", ignore_index=True)
    return table[list(COLUMNS)]


def _lake_bed(run: Run, cells: np.ndarray, ground: np.ndarray, bottom: np.ndarray) -> np.ndarray:
    """The bottom of the open water of each cell, NaN where there is none.

    A lake that takes the place of the first layers lies on the bottom of the last layer it took,
    and the solver leaves those layers inactive. A lake that spreads over the relief lies on it.

    Parameters
    ----------
    run : Run
        Run whose open water and cell activity are read.
    cells : np.ndarray
        Cells of the pieces of the section, from `figures.sections._pieces`.
    ground : np.ndarray
        Ground elevation of these cells, in m.
    bottom : np.ndarray
        Bottom elevation of each layer and cell, in m.

    Returns
    -------
    np.ndarray
        Elevation of the bottom of the open water in m, NaN where there is none.
    """
    if "open_water" not in run.dataset():
        return np.full(len(cells), np.nan)
    taken = np.argmax(run.field("cell_activity").values[:, cells] > 0, axis=0)
    bed = np.where(taken > 0, bottom[np.maximum(taken - 1, 0), cells], ground)
    return np.where(run.dataset()["open_water"].values.astype(bool)[cells], bed, np.nan)


# -- the line and the cells it crosses ---------------------------------------------------------


def _trace(run: Run, line: Line) -> np.ndarray:
    """The line of the section as (k, 2) points: `line`, else the west-east default.

    Parameters
    ----------
    run : Run
        Run whose grid and outlet are read.
    line : Line
        Points (x, y) of the cut in m, None for the west to east default.

    Returns
    -------
    np.ndarray
        Points of the line, (points, 2).

    Raises
    ------
    DisplayError
        When the line has fewer than two points (x, y).
    """
    if line is not None:
        if len(line) < 2 or any(len(point) != 2 for point in line):
            raise DisplayError("a section line needs two or more (x, y) points", code="E700")
        return np.asarray(line, dtype=float)
    grid, data = run.grid(), run.dataset()
    outlet = (
        data["descent_receiver"].attrs.get("outlet_face") if "descent_receiver" in data else None
    )
    if outlet is not None:
        northing = float(grid.centres[int(outlet), 1])
    else:  # the middle of the catchment, as the model sees it
        northing = float(grid.centres[zone_cells(run), 1].mean())
    west, east = grid.vertices[:, 0].min(), grid.vertices[:, 0].max()
    return np.array([[west, northing], [east, northing]])


def _pieces(run: Run, trace: np.ndarray, touch: float) -> pd.DataFrame:
    """The pieces of cell the line crosses: `cell`, `start` and `end` in m along the line.

    Each segment of the line is cut by the cell polygons, so the distances are exact on any mesh and
    a line that comes back gives new rows; `grid.locate` on sampled points would need a step
    smaller than the smallest cell and gives no distance. A stretch along the edge of two cells is
    kept for the lower cell id. Inactive cells are dropped: no ground, no base.

    Parameters
    ----------
    run : Run
        Run whose grid and cell activity are read.
    trace : np.ndarray
        Points of the line, (points, 2), from `figures.sections._trace`.
    touch : float
        Length in m under which a piece of cell is not kept.

    Returns
    -------
    pd.DataFrame
        Columns `cell`, `start` and `end`, the last two in m along the line.

    Raises
    ------
    DisplayError
        When the line does not cross the mesh, or crosses only inactive cells.
    """
    import shapely

    grid = run.grid()
    active = (run.field("cell_activity").values > 0).any(axis=0)
    polygons = cell_polygons(grid.vertices, grid.cells)
    tree = shapely.STRtree(polygons)
    rows, before, touched = [], 0.0, False
    for first, last in zip(trace[:-1], trace[1:], strict=True):
        segment = shapely.LineString([first, last])
        found = []
        for cell in np.sort(tree.query(segment, predicate="intersects")):
            for part in shapely.get_parts(shapely.intersection(polygons[cell], segment)):
                if part.length < touch:
                    continue
                touched = True
                if active[cell]:
                    ends = [before + float(np.hypot(*(np.array(p) - first))) for p in part.coords]
                    found.append((min(ends), int(cell), max(ends)))
        reached = before
        for start, cell, end in sorted(found):
            if end - max(start, reached) > touch:  # else the edge of a cell already kept
                rows.append((cell, max(start, reached), end))
                reached = end
        before += segment.length
    if not rows:
        where = "crosses only inactive cells" if touched else "does not cross the mesh"
        raise DisplayError(f"the line {where}, give another line", code="E700")
    return pd.DataFrame(rows, columns=["cell", "start", "end"]).astype({"cell": "int64"})


# -- the drawing of a section -------------------------------------------------------------------


def _broken(rows: pd.DataFrame, touch: float, *values: Any) -> list[np.ndarray]:
    """The distances and each value held along its piece, with a NaN where the line leaves the mesh.

    Parameters
    ----------
    rows : pd.DataFrame
        Pieces with `start` and `end`, from `figures.sections.section_table`.
    touch : float
        Gap in m between two pieces above which the line is broken.
    *values : Any
        Arrays of one value per piece.

    Returns
    -------
    list[np.ndarray]
        Distances and then each array, held along each piece, with a NaN at each gap.
    """
    start, end = rows["start"].to_numpy(float), rows["end"].to_numpy(float)
    after = np.flatnonzero(start[1:] - end[:-1] > touch) + 1  # the pieces that follow a gap
    out = [np.insert(np.stack([start, end], axis=1).ravel(), 2 * after, np.nan)]
    for one in values:
        out.append(np.insert(np.repeat(np.asarray(one, dtype=float), 2), 2 * after, np.nan))
    return out


def _stepped(
    ax: Axes,
    rows: pd.DataFrame,
    touch: float,
    values: Any,
    colour: str,
    width: float,
    label: str | None,
    z: int,
    *,
    dash: bool = False,
) -> None:
    """One step per piece of cell: the value held from `start` to `end`.

    Parameters
    ----------
    ax : Axes
        Axes of the section, from `figures.theme.new_figure`.
    rows : pd.DataFrame
        One row per piece of cell, from `figures.sections.section_table`.
    touch : float
        Gap in m between two pieces above which the line is broken.
    values : Any
        One value per piece, drawn against elevation.
    colour : str
        Colour of the line.
    width : float
        Width of the line.
    label : str | None
        Name in the legend, None for none.
    z : int
        Drawing order.
    dash : bool, optional
        True draws a dashed line.
    """
    ax.plot(
        *_broken(rows, touch, values),
        color=colour,
        linewidth=width,
        linestyle="--" if dash else "-",
        label=label,
        zorder=z,
    )


def _rectangles(ax: Axes, table: pd.DataFrame, values: np.ndarray, cmap: Any, norm: Any) -> Any:
    """One coloured rectangle per row, (start, bottom) to (end, top); gives the colour bar.

    Parameters
    ----------
    ax : Axes
        Axes of the section, from `figures.theme.new_figure`.
    table : pd.DataFrame
        One row per piece of cell and layer, from `figures.sections.section_table`.
    values : np.ndarray
        Value of each row, in the shown unit, from `figures.maps.in_shown_unit`.
    cmap : Any
        Colour map, from `figures.quantities.colour_map`.
    norm : Any
        Scale of the colours, from `figures.quantities.norm_of`.

    Returns
    -------
    Any
        Collection of rectangles, to which the colour bar is attached.
    """
    x0, x1 = table["start"].to_numpy(), table["end"].to_numpy()
    bottom, top = table["bottom"].to_numpy(), table["top"].to_numpy()
    corners = np.stack(
        [np.stack(p, axis=-1) for p in ((x0, bottom), (x1, bottom), (x1, top), (x0, top))], axis=1
    )
    drawn = PolyCollection(
        corners,
        array=np.ma.masked_invalid(values),
        cmap=cmap,
        norm=norm,
        edgecolors="none",
        linewidths=0.0,
        antialiased=False,
    )
    drawn.set_rasterized(True)
    ax.add_collection(drawn)
    return drawn


def _fills(ax: Axes, table: pd.DataFrame, touch: float) -> None:
    """The saturated and unsaturated parts of the aquifer, under the ground or the bed of a lake.

    Parameters
    ----------
    ax : Axes
        Axes of the section, from `figures.theme.new_figure`.
    table : pd.DataFrame
        One row per piece of cell and layer, from `figures.sections.section_table`.
    touch : float
        Gap in m between two pieces above which the fill is broken.
    """
    style = theme.style_of(ax)
    rows = table[table["layer"] == table["layer"].min()]
    x, base, ground, bed, water = _broken(
        rows, touch, rows["base"], rows["ground"], rows["bed"], rows["water_table"]
    )
    top = np.where(np.isnan(bed), ground, bed)
    wet = np.fmin(np.where(np.isnan(water), base, water), top)
    ax.fill_between(x, base, wet, color=style.colours.saturated, linewidth=0.0, zorder=1)
    ax.fill_between(x, wet, top, color=style.colours.unsaturated, linewidth=0.0, zorder=1)


def _seepage(ax: Axes, run: Run, rows: pd.DataFrame, period: int) -> None:
    """The seepage cells as dots on the ground, out of the lakes.

    Parameters
    ----------
    ax : Axes
        Axes of the section, from `figures.theme.new_figure`.
    run : Run
        Run whose `seepage_mask` is read.
    rows : pd.DataFrame
        One row per piece of cell, from `figures.sections.section_table`.
    period : int
        Rank of the period, from `Run.period`.
    """
    style = theme.style_of(ax)
    try:
        mask = run.field("seepage_mask").isel(time=period).values
    except NotFoundError:
        return
    hit = rows[(mask[rows["cell"].to_numpy()] == 1) & rows["bed"].isna()]
    if len(hit):
        ax.scatter(
            (hit["start"] + hit["end"]) / 2,
            hit["ground"],
            s=14,
            color=style.colours.seepage,
            edgecolors=style.colours.ink,
            linewidths=style.line_width,
            zorder=6,
            label="Seepage",
        )


def _lakes(ax: Axes, run: Run, rows: pd.DataFrame, period: int, touch: float) -> float:
    """The bed of the lake cells and the water above it, and the stage (NaN when it is not drawn).

    With several lakes the bed alone is drawn, because a run does not say which lake a cell is in.

    Parameters
    ----------
    ax : Axes
        Axes of the section, from `figures.theme.new_figure`.
    run : Run
        Run whose lake stage is read.
    rows : pd.DataFrame
        One row per piece of cell, from `figures.sections.section_table`.
    period : int
        Rank of the period, from `Run.period`.
    touch : float
        Gap in m between two pieces above which the line is broken.

    Returns
    -------
    float
        Stage of the lake in m, NaN when it is not drawn.
    """
    style = theme.style_of(ax)
    if rows["bed"].isna().all():
        return np.nan
    series = run.table("timeseries")
    stages = series[(series["variable"] == "stage") & series["station_id"].str.startswith("lake:")]
    names = stages["station_id"].unique()
    x, bed = _broken(rows, touch, rows["bed"])
    colour = style.colours.lake
    ax.plot(x, bed, color=colour, linewidth=2.0, zorder=5, label="Lake bed")
    if len(names) != 1:
        return np.nan
    stage = float(run.series("stage", names[0]).iloc[period])
    if np.nanmin(bed) >= stage:  # the section crosses the lake where it is dry
        return np.nan
    water = np.where(bed < stage, stage, np.nan)
    ax.fill_between(x, bed, water, color=colour, alpha=0.6, linewidth=0.0, zorder=4, label="Lake")
    ax.plot(x, water, color=colour, linewidth=1.2, zorder=6)
    return stage


def _right_title(run: Run, trace: np.ndarray, period: int, fig: Figure, ax: Axes) -> str:
    """Write the date, the line and the vertical exaggeration of a section.

    The exaggeration is the ratio of the vertical to the horizontal scale of the axes, with two
    digits.

    Parameters
    ----------
    run : Run
        Run whose period is named.
    trace : np.ndarray
        Points of the line, (points, 2), from `figures.sections._trace`.
    period : int
        Rank of the period, from `Run.period`.
    fig : Figure
        Figure of the section, from `figures.theme.new_figure`.
    ax : Axes
        Axes of the section, with its limits set, from `figures.theme.new_figure`.

    Returns
    -------
    str
        Right title of the section.
    """
    (x0, y0), (x1, y1) = trace[0], trace[-1]
    sector = int(((np.degrees(np.arctan2(y1 - y0, x1 - x0)) + 22.5) % 360.0) // 45.0)
    length = float(np.hypot(*np.diff(trace, axis=0).T).sum())
    span = f"{length / 1000:.1f} km" if length >= 1000 else f"{length:.0f} m"
    fig.draw_without_rendering()
    box, (width, height) = ax.get_position(), fig.get_size_inches()
    west, east = ax.get_xlim()
    low, high = ax.get_ylim()
    exaggeration = (box.height * height / (high - low)) / (box.width * width / (east - west))
    return ", ".join(
        (
            period_name(run, period),
            f"{HEADINGS[sector]}, {span}",
            f"vertical exaggeration x{float(f'{exaggeration:.2g}'):g}",
        )
    )


# -- the streams along their main branch ---------------------------------------------------------


def stream_profile(
    run: Run,
    *,
    time: Instant = "last",
    width: theme.Width = "double",
    style: theme.Look = theme.Style(),
) -> Figure:
    """The bed, the stage and the aquifer head along the main branch of the routed streams.

    The main branch is the longest head-to-outlet path of the `stream_reaches` table; a
    reach that splits sends its flow down the branch of the larger `upstream_fraction`. The x
    axis is the distance from the head at the middle of each reach, in km. The bed comes from
    the reach table, the stage and the depth from the series of each reach, the aquifer head
    from the head under each reach at its layer; the gaining and losing reaches are the sign
    of `aquifer_to_stream`, filled between the stage and the aquifer head.

    Parameters
    ----------
    run : Run
        Run with routed streams.
    time : Instant, optional
        Date to draw, "first", "last", or the rank of a period of a run without dates.
    width : theme.Width, optional
        Width on the page, 85, 120 or 180 mm.
    style : theme.Look, optional
        Look shared by every figure, from `[figures.style]`.

    Returns
    -------
    Figure
        Profile of the bed, stage and aquifer head along the main branch.
    """
    table = stream_profile_table(run, time=time)
    fig, axes = theme.new_figure(width, 0.45, style=style)
    ax = axes[0, 0]
    x = table["distance"].to_numpy() / 1000.0
    thick = style.data_line_width
    ax.plot(x, table["stage"], color=style.colours.streams, linewidth=thick, label="Stage")
    ax.plot(  # dotted over the stage, a few centimetres above it on a scale of tens of metres
        x, table["bed"], color=style.colours.bed, linewidth=thick, linestyle=":",
        label="Streambed", zorder=3,
    )  # fmt: skip
    ax.plot(
        x,
        table["aquifer_head"],
        color=style.colours.simulated,
        linewidth=style.data_line_width,
        linestyle="--",
        label="Aquifer head",
    )
    exchange = table["aquifer_to_stream"].to_numpy()
    for gaining, colour, name in (
        (exchange > 0, style.colours.stream, "Gaining"),
        (exchange < 0, style.colours.drain, "Losing"),
    ):
        if not gaining.any():
            continue
        ax.fill_between(
            x,
            table["stage"],
            table["aquifer_head"],
            where=gaining,
            interpolate=True,
            color=colour,
            alpha=0.4,
            linewidth=0,
            label=name,
        )
    theme.dress(ax, "Distance from the head along the main branch (km)", "Elevation (m)")
    stem = (
        f"{len(table)} reaches, {table['length'].sum() / 1000:.1f} of {_network_length(run):.1f} km"
    )
    theme.title(ax, "Stream profile", f"{period_name(run, run.period(time))}, main branch: {stem}")
    theme.legend(ax)
    return theme.signed(fig, run)


def stream_profile_table(run: Run, *, time: Instant = "last") -> pd.DataFrame:
    """The main branch of the routed streams at one period, from the head to the outlet.

    Columns in SI: `reach_id`, `distance` and `length` in m along the branch (at the middle of
    each reach), `bed`, `stage`, `depth` and `aquifer_head` in m, `aquifer_to_stream` in m3/s,
    positive when the aquifer feeds the reach.

    Parameters
    ----------
    run : Run
        Run with routed streams.
    time : Instant, optional
        Date to read, "first", "last", or the rank of a period of a run without dates.

    Returns
    -------
    pd.DataFrame
        One row per reach of the main branch, with `distance`, `length`, `bed`, `stage`, `depth`,
        `aquifer_head` (m) and `aquifer_to_stream` (m3/s).

    Raises
    ------
    DisplayError
        When the run has no `stream_reaches` table.
    """
    if "stream_reaches" not in run.tables():
        raise DisplayError(
            "the run has no stream_reaches table, it has no routed streams, add a stream package",
            code="E700",
        )
    reaches = (
        run.table("stream_reaches").sort_values(["network_id", "reach"]).reset_index(drop=True)
    )
    period = run.period(time)
    stem, distance = _main_stem(reaches)
    rows = reaches.iloc[stem]
    head = run.field("head")
    if "time" in head.dims:
        head = head.isel(time=period)
    return pd.DataFrame(
        {
            "reach_id": rows["reach_id"].to_numpy(),
            "distance": distance,
            "length": rows["length"].to_numpy(float),
            "bed": rows["bed_top"].to_numpy(float),
            "stage": _at_period(run, "stage", rows["reach_id"], period),
            "depth": _at_period(run, "reach_depth", rows["reach_id"], period),
            "aquifer_head": head.values[rows["layer"].to_numpy(), rows["face"].to_numpy()],
            "aquifer_to_stream": _at_period(run, "aquifer_to_stream", rows["reach_id"], period),
        }
    )


def _at_period(run: Run, variable: str, stations: Any, period: int) -> np.ndarray:
    """One series value per station at the period, NaN where the run holds no such series.

    Parameters
    ----------
    run : Run
        Run whose series are read.
    variable : str
        Name of the series, such as `stage`.
    stations : Any
        Station of each value, such as the reach ids. Set in
        `figures.sections.stream_profile_table`.
    period : int
        Rank of the period, from `Run.period`.

    Returns
    -------
    np.ndarray
        One value per station, NaN where the run holds no such series.
    """
    out = np.full(len(stations), np.nan)
    for i, station in enumerate(stations):
        try:
            series = run.series(variable, str(station)).sort_index()
        except NotFoundError:
            continue
        out[i] = float(series.iloc[min(period, len(series) - 1)])
    return out


def _main_stem(reaches: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
    """Find the longest path from a head to an outlet of the reach graph.

    Reach numbers do not grow downstream on every mesh, so the longest path to each reach is
    accumulated in one pass from the heads downstream, and the stem walks back from the outlet of
    the longest one.

    Parameters
    ----------
    reaches : pd.DataFrame
        Table `stream_reaches`, sorted by network and reach. Set in
        `figures.sections.stream_profile_table`.

    Returns
    -------
    stem : np.ndarray
        Positions of the rows of the main branch, head first.
    distance : np.ndarray
        Distance from the head at the middle of each reach, in m.
    """
    key = {
        (n, int(r)): i
        for i, (n, r) in enumerate(zip(reaches["network_id"], reaches["reach"], strict=True))
    }
    length, share = reaches["length"].to_numpy(float), reaches["upstream_fraction"].to_numpy(float)
    down = []
    for network, targets in zip(reaches["network_id"], reaches["downstream"], strict=True):
        found = [key[(network, int(t))] for t in targets if (network, int(t)) in key]
        down.append(max(found, key=lambda i: (share[i], -i)) if found else -1)
    upstream: list[list[int]] = [[] for _ in range(len(reaches))]
    for i, target in enumerate(down):
        if target >= 0:
            upstream[target].append(i)
    span = length.copy()  # longest path from a head to each reach, lengths included
    waiting = [len(one) for one in upstream]
    order = [i for i, count in enumerate(waiting) if count == 0]
    for i in order:
        target = down[i]
        if target >= 0:
            span[target] = max(span[target], span[i] + length[target])
            waiting[target] -= 1
            if waiting[target] == 0:
                order.append(target)
    outlets = [i for i, target in enumerate(down) if target < 0]
    stem = [max(outlets, key=lambda i: span[i])]
    while upstream[stem[-1]]:
        stem.append(max(upstream[stem[-1]], key=lambda j: span[j]))
    stem = np.asarray(stem[::-1])
    return stem, np.cumsum(length[stem]) - 0.5 * length[stem]


def _network_length(run: Run) -> float:
    """The total length in km of every reach of the run.

    Parameters
    ----------
    run : Run
        Run whose table `stream_reaches` is read.

    Returns
    -------
    float
        Total length of every reach, in km.
    """
    return float(run.table("stream_reaches")["length"].sum()) / 1000.0


FIGURES = {"section": section, "stream_profile": stream_profile}
"""The figures of this family."""
