"""The interactive figures of a run, drawn by plotly and saved as one HTML page each.

    fig = hmp.figures.interactive_map(run, "water_table_depth", time="2002-10-15")
    hmp.figures.request.write(fig, Path("figures") / "depth")   # an HTML page

`interactive_map` is a map the reader pans and zooms, where the pointer names the cell under it,
its value with its unit, the ground and the water table; a cell without water says dry.
`interactive_series` is a series with the measure beside it, a zoom slider and range buttons.
`map_3d` is the block of the model seen in 3D: the ground, the water table and the base as
surfaces, or each layer coloured by a field. plotly is imported inside each function, so
`import hydromodpy` stays fast. A browser keeps every cell of a mesh in the page, so a mesh larger
than `max_cells` is refused with its count and the static figure to draw instead.

The vertical exaggeration of `map_3d` sits only in the aspect ratio of the scene: the elevations
stay in metres on the z axis and in the hover, so the ticks read the real altitudes.
"""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal

import numpy as np
from matplotlib.colors import LogNorm, to_hex

from hydromodpy.errors import DisplayError
from hydromodpy.grid import Grid
from hydromodpy.options import expert, user
from hydromodpy.runs.run import Run

from . import theme
from .maps import (
    Instant,
    Layer,
    Limits,
    Scale,
    Solute,
    Variable,
    cell_values,
    class_colours,
    period_name,
)
from .quantities import colour_map, norm_of, shown
from .timeseries import middle_of, series_table, shown_factor, simulated_label, value_columns

MaxCells = Annotated[
    int,
    "most cells the page draws: a browser keeps each one in memory, about 0.6 kB with its hover "
    "text, so 100 000 cells are about 59 MB",
    expert(ge=1),
]
Exaggeration = Annotated[
    float, "vertical stretch of the 3D block, 1 for the true proportions", user(gt=0, unit="-")
]

SURFACES = ("ground_altitude", "water_table_altitude", "layer_bottom")
"""The fields `map_3d` draws as surfaces; any other field colours the layers."""


# -- the refusals and the shared pieces -------------------------------------------------------


def refuse_too_large(count: int, max_cells: int = 100_000) -> None:
    """Refuse a mesh of more than `max_cells` cells, naming the count and the static figure.

    Parameters
    ----------
    count : int
        Number of cells to draw. From `Run.grid` or set in `figures.interactive.interactive_map`.
    max_cells : int, optional
        Largest number of cells a page draws.

    Raises
    ------
    DisplayError
        When `count` is above `max_cells`.
    """
    if count > max_cells:
        raise DisplayError(
            f"the mesh has {count:,} cells and an interactive figure draws up to {max_cells:,}: "
            "draw it with figures.map, the static map",
            code="E700",
        )


def checked_layer(run: Run, variable: str, layer: int | None, solute: str | None = None) -> None:
    """Refuse a layer the field does not have, naming the number of layers it has.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    variable : str
        Name of a field of the run, a key of `fields.FIELDS`.
    layer : int | None
        Layer asked for, 0 at the top, None for no check.
    solute : str | None, optional
        Solute of a concentration, when the run has several.

    Raises
    ------
    DisplayError
        When the field has no such layer.
    """
    if layer is None:
        return
    sizes = run.field(variable, solute).sizes
    count = int(sizes.get("layer", 0))
    if count == 0 or not 0 <= int(layer) < count:
        raise DisplayError(
            f"layer {layer} is outside {variable}, which has {count} layers (0 to {count - 1})",
            code="E700",
        )


def _fan(grid: Grid, cells: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray, int]:
    """Cut each cell into a fan of triangles.

    Each cell has its own vertices, so the vertices of cell r are r * k to r * k + k - 1. A polygon
    with fewer corners than the widest repeats its first corner, which gives an empty triangle.

    Parameters
    ----------
    grid : Grid
        Mesh of the cells, from `runs.run.Run.grid`.
    cells : np.ndarray
        Indices of the cells to cut. Set in `figures.interactive.interactive_map` or
        `figures.interactive.map_3d`.

    Returns
    -------
    x : np.ndarray
        x of every vertex.
    y : np.ndarray
        y of every vertex.
    triangles : np.ndarray
        (n, 3) vertex numbers of each triangle.
    k : int
        Number of vertices per cell.
    """
    rings = grid.cells[cells]
    corners = np.where(rings >= 0, rings, rings[:, :1])
    n, k = corners.shape
    xy = grid.vertices[corners][:, :, :2].reshape(-1, 2)
    base = (np.arange(n) * k)[:, None]
    inner = np.arange(1, k - 1)
    first, second, third = (
        np.broadcast_to(part, (n, k - 2)).ravel() for part in (base, base + inner, base + inner + 1)
    )
    return xy[:, 0], xy[:, 1], np.column_stack([first, second, third]), k


def _plain(text: str) -> str:
    """Write the unit of a matplotlib label as HTML.

    m$^3$ s$^{-1}$ becomes m<sup>3</sup> s<sup>-1</sup>.

    Parameters
    ----------
    text : str
        Label with a matplotlib mathtext unit.

    Returns
    -------
    str
        The label with the unit written in HTML.
    """
    text = re.sub(r"\$(.*?)\$", r"\1", text)
    text = re.sub(r"\^\{(.*?)\}", r"<sup>\1</sup>", text)
    text = re.sub(r"\^(\d+)", r"<sup>\1</sup>", text)
    return text.replace("\\,", " ").replace("\\%", "%")


def _colouring(how: Any, norm: Any, style: theme.Style) -> tuple[Any, dict]:
    """Build the colours of a quantity for plotly.

    A log scale sends the log10 of the values and writes the values on its bar. A category has one
    flat band per class, with its name.

    Parameters
    ----------
    how : Any
        How the quantity is drawn, from `figures.quantities.shown`.
    norm : Any
        Colour normalisation, from `figures.quantities.norm_of`.
    style : theme.Style
        Look shared by every figure, the keys of `[figures.style]`.

    Returns
    -------
    intensity : Any
        Function that turns values into the intensity to send.
    scaled : dict
        Style of the trace, its colour scale, limits and colour bar.
    """
    bar: dict[str, Any] = {"title": _plain(how.title)}
    if how.classes:
        colours, bands = class_colours(how, style)
        edges = np.asarray(bands.boundaries, dtype=float)
        stops = (edges - edges[0]) / (edges[-1] - edges[0])
        scale = [
            [float(stop), to_hex(colours(i))]
            for i in range(colours.N)
            for stop in (stops[i], stops[i + 1])
        ]
        bar |= {
            "tickvals": [value for value, _ in how.classes],
            "ticktext": [name for _, name in how.classes],
        }
        return np.asarray, {
            "colorscale": scale,
            "cmin": edges[0],
            "cmax": edges[-1],
            "colorbar": bar,
        }
    ramp = colour_map(how.colours, style.ramps)
    scale = [[t, to_hex(ramp(t))] for t in np.linspace(0, 1, 16)]
    if not isinstance(norm, LogNorm):
        return np.asarray, {
            "colorscale": scale,
            "cmin": norm.vmin,
            "cmax": norm.vmax,
            "colorbar": bar,
        }
    low, high = np.log10(norm.vmin), np.log10(norm.vmax)
    ticks = np.arange(np.ceil(low - 1e-9), np.floor(high + 1e-9) + 1)
    if ticks.size < 2:
        ticks = np.linspace(low, high, 4)
    bar |= {"tickvals": ticks.tolist(), "ticktext": [f"{10.0**tick:.3g}" for tick in ticks]}

    def decimal(values: np.ndarray) -> np.ndarray:
        """Take the log10 of the positive values.

        Parameters
        ----------
        values : np.ndarray
            Values to colour, one per cell.

        Returns
        -------
        np.ndarray
            Their log10, NaN where a value is not positive.
        """
        return np.log10(np.where(values > 0, values, np.nan))

    return decimal, {"colorscale": scale, "cmin": low, "cmax": high, "colorbar": bar}


def _scene(
    crs: Any,
    span: tuple[float, float],
    *,
    top: bool = False,
    z_span: float = 0.0,
    exaggeration: float = 1.0,
) -> dict:
    """The 3D scene: a map seen from above with an orthographic camera, or a block from the side.

    The elevations stay in metres on the z axis; `exaggeration` only stretches the z axis of the
    scene, as `exaggeration * z_span / max(x_span, y_span)` against the x and y axes.

    Parameters
    ----------
    crs : Any
        CRS of the mesh, from `Grid.crs`, or None.
    span : tuple[float, float]
        Extent of the mesh along x and y, in m. Set in `figures.interactive.interactive_map` or
        `figures.interactive.map_3d`.
    top : bool, optional
        True for a map seen from above with an orthographic camera.
    z_span : float, optional
        Range of the elevations, in m. Set in `figures.interactive.map_3d`.
    exaggeration : float, optional
        Vertical stretch of the z axis, 1 for the true proportions.

    Returns
    -------
    dict
        Settings of the plotly 3D scene.
    """
    size = max(span)
    z_ratio = 0.01 if top else exaggeration * max(z_span, 1.0) / size
    name = f"EPSG:{crs}" if str(crs).isdigit() else crs
    unit = "m" if crs is None else f"{name}, m"
    scene: dict[str, Any] = {
        "aspectmode": "manual",
        "aspectratio": {"x": span[0] / size, "y": span[1] / size, "z": z_ratio},
        "camera": (
            {
                "eye": {"x": 0, "y": 0, "z": 2},
                "up": {"x": 0, "y": 1, "z": 0},
                "projection": {"type": "orthographic"},
            }
            if top
            else {"eye": {"x": 1.2, "y": -1.6, "z": 0.9}}
        ),
        "xaxis": {"title": f"x ({unit})", "showgrid": not top},
        "yaxis": {"title": f"y ({unit})", "showgrid": not top},
        "zaxis": {"visible": False, "range": [-1, 1]} if top else {"title": "Elevation (m)"},
    }
    if top:
        scene["dragmode"] = "pan"
    return scene


def _active(run: Run) -> np.ndarray:
    """The cells of the model, one bool per cell.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.

    Returns
    -------
    np.ndarray
        One bool per cell, True when a layer of the cell is active.
    """
    active = np.asarray(run.field("cell_activity").values) > 0
    return active.any(axis=0) if active.ndim == 2 else active


def _at_time(run: Run, name: str, period: int) -> np.ndarray:
    """A field of the run at one saved period, or as it is when it does not vary in time.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    name : str
        Name of the field, a key of `fields.FIELDS`.
    period : int
        Rank of the saved period. From `Run.period`.

    Returns
    -------
    np.ndarray
        The field at this period, or as it is when it does not vary in time.
    """
    field = run.field(name)
    return field.isel(time=period) if "time" in field.dims else field


def _surface(
    go: Any,
    x: np.ndarray,
    y: np.ndarray,
    triangles: np.ndarray,
    k: int,
    z: np.ndarray,
    hover: list[str],
    *,
    colour: str | None = None,
    opacity: float = 1.0,
    intensity: np.ndarray | None = None,
    scaled: dict | None = None,
    no_data: str = theme.Style().colours.no_data,
    showscale: bool = False,
) -> list[Any]:
    """The `Mesh3d` of the cells, flat coloured or coloured by `intensity`, with one hover per cell.

    `z`, `intensity` and `hover` have one value per cell, repeated on its k vertices. plotly draws
    nothing, and says nothing, when z and x have two lengths.

    A cell without an intensity (dry, lake, not positive on a log scale) would take the colour of the
    middle of the scale, so its triangles go to a second trace in the colour of no data. A plain
    surface takes no `intensity`: plotly ignores the flat colour when an intensity is set. Only the
    trace with `showscale` carries the colour bar.

    Parameters
    ----------
    go : Any
        The module `plotly.graph_objects`.
    x : np.ndarray
        x of every vertex. From `figures.interactive._fan`.
    y : np.ndarray
        y of every vertex. From `figures.interactive._fan`.
    triangles : np.ndarray
        (n, 3) vertex numbers of each triangle. From `figures.interactive._fan`.
    k : int
        Number of vertices per cell. From `figures.interactive._fan`.
    z : np.ndarray
        One elevation per cell, repeated on its vertices.
    hover : list[str]
        One hover text per cell. Set in `figures.interactive.interactive_map` or
        `figures.interactive.map_3d`.
    colour : str | None, optional
        Flat colour of the surface, None to colour by `intensity`. Set in
        `figures.interactive.map_3d`.
    opacity : float, optional
        Opacity of the flat surface, 0 to 1. Set in `figures.interactive.map_3d`.
    intensity : np.ndarray | None, optional
        One value per cell that the colour scale reads, NaN for a cell without data. Set in
        `figures.interactive.interactive_map` or `figures.interactive.map_3d`.
    scaled : dict | None, optional
        Style of the trace, its colour scale, limits and colour bar, from
        `figures.interactive._colouring`.
    no_data : str, optional
        Colour of the cells without an intensity.
    showscale : bool, optional
        True when this trace carries the colour bar.

    Returns
    -------
    list[Any]
        One or two `Mesh3d` traces.
    """
    shared: dict[str, Any] = {
        "x": x.astype("float32"),
        "y": y.astype("float32"),
        "z": np.repeat(z, k).astype("float32"),
        "text": np.repeat(hover, k),
        "hoverinfo": "text",
        "flatshading": True,
        # no light: a colour is the one of the colour bar, whatever the side a triangle faces
        "lighting": {"ambient": 1, "diffuse": 0, "specular": 0, "fresnel": 0},
    }

    def corners(kept: np.ndarray) -> dict:
        """Give the triangle corners as plotly reads them.

        Parameters
        ----------
        kept : np.ndarray
            (n, 3) vertex numbers of the triangles to draw. From `figures.interactive._fan`.

        Returns
        -------
        dict
            Arrays `i`, `j` and `k` of the trace.
        """
        return {name: kept[:, n].astype("int32") for n, name in enumerate("ijk")}

    if colour is not None:
        return [
            go.Mesh3d(
                **shared, **corners(triangles), color=colour, showscale=False, opacity=opacity
            )
        ]
    valued = np.isfinite(intensity)[triangles[:, 0] // k]
    traces = [
        go.Mesh3d(
            **shared,
            **corners(triangles[valued]),
            **scaled,
            intensity=np.repeat(intensity, k).astype("float32"),
            showscale=showscale,
        )
    ]
    if not valued.all():
        traces.append(
            go.Mesh3d(
                **shared,
                **corners(triangles[~valued]),
                color=no_data,
                showscale=False,
            )
        )
    return traces


def _hover_of(value: float, label: str, unit: str) -> str:
    """The line of a value in a hover, "dry" when the cell holds none.

    Parameters
    ----------
    value : float
        Value of the cell, not finite for a dry cell.
    label : str
        Name of the quantity.
    unit : str
        Unit written after the value.

    Returns
    -------
    str
        One line of hover text.
    """
    if not np.isfinite(value):
        return f"{label}: dry"
    return f"{label}: {value:.4g} {unit}"


# -- the figures ------------------------------------------------------------------------------


def interactive_map(
    run: Run,
    variable: Variable = "water_table_depth",
    *,
    time: Instant = "last",
    layer: Layer = None,
    solute: Solute = None,
    limits: Limits = None,
    scale: Scale = None,
    max_cells: MaxCells = 100_000,
    style: theme.Look = theme.Style(),
) -> Any:
    """A map the reader pans and zooms, with the numbers of each cell under the pointer.

    The pointer names the cell, its value, the ground and the water table.
    Each cell is a fan of triangles with its own vertices, so the hover text of a cell carries its
    own numbers, and a cell without water says dry. The colours are the ones of `maps.map` at the
    same `limits`, so the two figures compare. The page is saved as HTML by `request.write`.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    variable : Variable, optional
        Name of a field of the run, a key of `fields.FIELDS`.
    time : Instant, optional
        Date, "first", "last" or the rank of a period.
    layer : Layer, optional
        Layer, 0 at the top. None takes the first active one, or their sum for a flow.
    solute : Solute, optional
        Solute of a concentration, when the run has several.
    limits : Limits, optional
        Ends of the colour scale, in the unit the figure shows.
    scale : Scale, optional
        "linear" or "log" colour scale, None for the usual one of the variable.
    max_cells : MaxCells, optional
        Largest number of cells the page draws, about 0.6 kB of browser memory each.
    style : theme.Look, optional
        Look shared by every figure, the keys of `[figures.style]`.

    Returns
    -------
    Any
        The plotly figure.
    """
    import plotly.graph_objects as go

    checked_layer(run, variable, layer, solute)
    period = run.period(time)
    how = shown(variable)
    values = cell_values(run, variable, period, None, layer, solute)
    grid = run.grid()
    active = _active(run)
    refuse_too_large(int(active.sum()), max_cells)
    cells = np.flatnonzero(active)
    x, y, triangles, k = _fan(grid, cells)
    ground = np.asarray(run.field("ground_altitude").values, dtype=float).reshape(-1)
    table = np.asarray(_at_time(run, "water_table_altitude", period).values, dtype=float).reshape(
        -1
    )
    unit = _plain(how.unit)
    hover = [
        f"cell {cell}<br>{_hover_of(values[cell], _plain(how.label), unit)}"
        f"<br>ground: {ground[cell]:.4g} m"
        f"<br>{_hover_of(table[cell], 'water table', 'm')}"
        for cell in cells
    ]
    norm, _ = norm_of(
        np.where(active, values, np.nan), how, limits, how.log if scale is None else scale == "log"
    )
    intensity, scaled = _colouring(how, norm, style)
    traces = _surface(
        go,
        x,
        y,
        triangles,
        k,
        np.zeros(cells.size),
        hover,
        intensity=intensity(values[cells]),
        scaled=scaled,
        no_data=style.colours.no_data,
        showscale=True,
    )
    span = (float(x.max() - x.min()), float(y.max() - y.min()))
    fig = go.Figure(traces)
    fig.update_scenes(**_scene(grid.crs, span, top=True))
    fig.update_layout(
        title=f"{_plain(how.title)}, {period_name(run, period)}",
        font={"color": style.colours.ink},
        paper_bgcolor=style.colours.paper,
        margin={"l": 10, "r": 10, "t": 50, "b": 10},
        height=620,
    )
    return fig


def interactive_series(
    run: Run,
    variable: Variable,
    station: Annotated[
        str | None,
        "the station of the series, the only one when unset",
        user(unset="the only one"),
    ] = None,
    *,
    scale: Annotated[Literal["linear", "log"], "scale of the values"] = "linear",
    style: theme.Look = theme.Style(),
) -> Any:
    """A series of the run along time with the measure beside it, a zoom slider and range buttons.

    A value of the run covers a whole period, so the line is a step held from the start to the end
    of its period, the last period included; the measure is drawn at the middle of the period it
    was averaged over. The page is saved as HTML by `request.write`.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    variable : Variable
        Name of the series of the run.
    station : str | None, optional
        Station of the series, None for the only one.
    scale : Literal['linear', 'log'], optional
        "linear" or "log" scale of the values.
    style : theme.Look, optional
        Look shared by every figure, the keys of `[figures.style]`.

    Returns
    -------
    Any
        The plotly figure.
    """
    import plotly.graph_objects as go

    table = series_table(run, variable, station)
    how = shown(variable)
    factor = shown_factor(table, how)
    names = value_columns(table)
    colours = [style.colours.simulated] if len(names) == 1 else theme.colours(len(names), style)
    fig = go.Figure()
    edge_x = np.append(table["start"].to_numpy(), table["end"].to_numpy()[-1])
    for name, colour in zip(names, colours, strict=True):
        drawn = table[name].to_numpy() * factor
        fig.add_trace(
            go.Scatter(
                x=edge_x,
                y=np.append(drawn, drawn[-1]),  # the last period is held to its end
                name=f"{simulated_label(table, name)}, {name}",
                mode="lines",
                line={"color": colour, "shape": "hv"},
            )
        )
        key = f"observed:{name}"
        if key in table:
            fig.add_trace(
                go.Scatter(
                    x=middle_of(table),
                    y=table[key].to_numpy() * factor,
                    name=f"observed, {name}",
                    mode="markers",
                    marker={"color": style.colours.observed, "size": 5},
                )
            )
    fig.update_layout(
        title=_plain(how.title),
        font={"color": style.colours.ink},
        paper_bgcolor=style.colours.paper,
        plot_bgcolor=style.colours.paper,
        margin={"l": 70, "r": 20, "t": 90, "b": 60},  # room for the title above the range buttons
        height=420,
        yaxis={"title": _plain(how.title), "type": "log" if scale == "log" else "linear"},
        xaxis={
            "rangeslider": {"visible": True},
            "rangeselector": {
                "buttons": [
                    {"count": 1, "label": "1m", "step": "month", "stepmode": "backward"},
                    {"count": 3, "label": "3m", "step": "month", "stepmode": "backward"},
                    {"count": 6, "label": "6m", "step": "month", "stepmode": "backward"},
                    {"count": 1, "label": "1y", "step": "year", "stepmode": "backward"},
                    {"label": "all", "step": "all"},
                ]
            },
        },
    )
    if not table.attrs["dated"]:
        fig.update_xaxes(title="day of the run")
    return fig


def map_3d(
    run: Run,
    variable: Variable = "water_table_altitude",
    *,
    time: Instant = "last",
    exaggeration: Exaggeration = 1.0,
    layer: Layer = None,
    solute: Solute = None,
    limits: Limits = None,
    scale: Scale = None,
    max_cells: MaxCells = 100_000,
    style: theme.Look = theme.Style(),
) -> Any:
    """The block of the model in 3D: its surfaces, or its layers coloured by a field.

    `variable` in `SURFACES` draws the three surfaces of the model, the water table at `time`;
    any other field colours the top of each layer, or of `layer` alone, on one colour scale shared
    by the drawn layers, in the unit the figures show. The elevations stay in metres on the z axis
    and in the hover; `exaggeration` only stretches the z axis of the scene, and the title says by
    how much. The page is saved as HTML by `request.write`.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    variable : Variable, optional
        Name of a field. A name of `figures.interactive.SURFACES` draws the surfaces, any other
        colours the layers.
    time : Instant, optional
        Date, "first", "last" or the rank of a period.
    exaggeration : Exaggeration, optional
        Vertical stretch of the 3D block, 1 for the true proportions.
    layer : Layer, optional
        Layer, 0 at the top. None takes the first active one, or their sum for a flow.
    solute : Solute, optional
        Solute of a concentration, when the run has several.
    limits : Limits, optional
        Ends of the colour scale, in the unit the figure shows.
    scale : Scale, optional
        "linear" or "log" colour scale, None for the usual one of the variable.
    max_cells : MaxCells, optional
        Largest number of cells the page draws.
    style : theme.Look, optional
        Look shared by every figure, the keys of `[figures.style]`.

    Returns
    -------
    Any
        The plotly figure.

    Raises
    ------
    DisplayError
        When an option does not fit the variable, `exaggeration` is not positive or the mesh is too
        large.
    """
    import plotly.graph_objects as go

    if exaggeration <= 0:
        raise DisplayError(
            f"exaggeration takes a positive stretch, got {exaggeration}", code="E700"
        )
    period = run.period(time)
    grid = run.grid()
    refuse_too_large(grid.n_cells, max_cells)
    active = _active(run)
    cells = np.flatnonzero(active)
    x, y, triangles, k = _fan(grid, cells)
    span = (float(x.max() - x.min()), float(y.max() - y.min()))
    if variable in SURFACES:
        options = {"layer": layer, "solute": solute, "limits": limits, "scale": scale}
        given = [name for name, value in options.items() if value is not None]
        if given:
            raise DisplayError(
                f"{', '.join(given)} colour a layered field, and {variable} draws the surfaces: "
                "leave them out",
                code="E700",
            )
        ground = np.asarray(run.field("ground_altitude").values, dtype=float).reshape(-1)
        table = np.asarray(
            _at_time(run, "water_table_altitude", period).values, dtype=float
        ).reshape(-1)
        base = np.asarray(run.field("layer_bottom").values, dtype=float)[-1]
        hover = [
            f"cell {cell}<br>ground: {ground[cell]:.4g} m"
            f"<br>{_hover_of(table[cell], 'water table', 'm')}"
            f"<br>base: {base[cell]:.4g} m"
            for cell in cells
        ]
        altitudes = (ground[cells], table[cells], base[cells])
        traces = [
            trace
            for altitude, colour, opacity in (  # plotly sorts one see-through surface, not two
                (ground[cells], style.colours.ground, 0.4),
                (table[cells], style.colours.water_table, 1.0),
                (base[cells], style.colours.bed, 1.0),
            )
            for trace in _surface(
                go, x, y, triangles, k, altitude, hover, colour=colour, opacity=opacity
            )
        ]
        title = f"Ground, water table and base of the model, {period_name(run, period)}"
    else:
        how = shown(variable)
        checked_layer(run, variable, layer, solute)
        field = run.field(variable) if solute is None else run.field(variable, solute)
        if "layer" not in field.dims:  # one value per cell has no block to colour
            raise DisplayError(
                f"{variable} has one value per cell, map_3d draws the surfaces or a layered "
                "field: draw it with interactive_map",
                code="E700",
            )
        chosen = [layer] if layer is not None else list(range(field.sizes["layer"]))
        # one value per cell and layer, in the unit the figures show, as `maps.cell_values` gives it
        values = {one: cell_values(run, variable, period, None, one, solute) for one in chosen}
        log = how.log if scale is None else scale == "log"
        drawn = np.concatenate([values[one][cells] for one in chosen])
        norm, _ = norm_of(drawn, how, limits, log)  # one scale for all the drawn layers
        intensity, scaled = _colouring(how, norm, style)
        tops = np.asarray(run.field("layer_top").values, dtype=float)
        unit = _plain(how.unit)
        traces = []
        altitudes = []
        for rank, one in enumerate(chosen):  # the top of each layer, coloured by its field
            hover = [
                f"cell {cell}, layer {one}<br>"
                f"{_hover_of(values[one][cell], _plain(how.label), unit)}"
                for cell in cells
            ]
            traces += _surface(
                go,
                x,
                y,
                triangles,
                k,
                tops[one][cells],
                hover,
                intensity=intensity(values[one][cells]),
                scaled=scaled,
                no_data=style.colours.no_data,
                showscale=rank == len(chosen) - 1,  # one colour bar for all the layers
            )
            altitudes.append(tops[one][cells])
        title = f"{_plain(how.title)} on the layers"
        if "time" in field.dims:
            title += f", {period_name(run, period)}"
    heights = np.concatenate(altitudes)
    z_span = float(np.nanmax(heights) - np.nanmin(heights))  # NaN under a dry cell
    fig = go.Figure(traces)
    fig.update_scenes(**_scene(grid.crs, span, z_span=z_span, exaggeration=exaggeration))
    fig.update_layout(
        title=f"{title}, vertical exaggeration x{exaggeration:g}",
        font={"color": style.colours.ink},
        paper_bgcolor=style.colours.paper,
        margin={"l": 10, "r": 10, "t": 50, "b": 10},
        height=620,
        showlegend=False,
    )
    return fig


FIGURES = {
    "interactive_map": interactive_map,
    "interactive_series": interactive_series,
    "map_3d": map_3d,
}
"""The figures of this family, all saved as one HTML page by `request.write`."""
