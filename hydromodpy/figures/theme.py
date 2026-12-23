"""The look shared by every figure: sizes, colours by meaning, axes, colour bar, scale bar, footer.

A figure is a `matplotlib.figure.Figure` of its own. `pyplot` is never used and nothing writes
`rcParams`, so two threads may draw at once and the settings of a notebook stay as they are. This is
why each function here sets the size of its texts itself.

Every size and colour is a key of `[figures.style]`, the class `Style` of `figure_style.py`. `new_figure` keeps the style
on the figure it makes, and every function that draws reads it back with `style_of(ax)`. A figure
drawn without a style gets the defaults: sizes of a printed page, a column of 85 mm, 120 mm, or the
full width of 180 mm, with a text of 8 points.

To write a figure that follows the style, take `style: theme.Look = theme.Style()`, pass it to
`new_figure(..., style=style)`, and write `style.colours.simulated`, `style.line_width` and so on.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Any, Literal

import numpy as np
from matplotlib.axes import Axes
from matplotlib.dates import AutoDateLocator, ConciseDateFormatter, DateLocator
from matplotlib.figure import Figure
from matplotlib.patheffects import withStroke
from matplotlib.ticker import AutoMinorLocator, FixedLocator

from hydromodpy.figure_style import Style
from hydromodpy.runs.run import Run

MM = 1 / 25.4  # inches
Look = Annotated[Style, "the look shared by every figure, [figures.style]"]
Width = Annotated[Literal["single", "medium", "double"], "width on the page: 85, 120 or 180 mm"]


def style_of(drawn: Figure | Axes) -> Style:
    """The style of a figure or of its axes, the default look for a figure made elsewhere."""
    return getattr(drawn.figure, "hydromodpy_style", None) or Style()


def colours(count: int, style: Style = Style()) -> list[str]:
    """`count` colours, the ones of `series_colours` in turn."""
    cycle = style.series_colours
    return [cycle[i % len(cycle)] for i in range(count)]


# -- a figure and its axes --------------------------------------------------------------------


def new_figure(
    width: str = "single",
    height: float = 0.75,
    rows: int = 1,
    columns: int = 1,
    *,
    style: Style = Style(),
    **subplots: Any,
) -> tuple[Figure, np.ndarray]:
    """An empty figure and the array of its axes, (rows, columns).

    `height` is the height of one panel as a share of its width. The figure keeps `style`.
    """
    across = getattr(style, f"{width}_width") * MM
    fig = Figure(
        figsize=(across, across / columns * height * rows),
        dpi=style.screen_dpi,  # on a screen; `write` saves at print_dpi
        layout="constrained",
        facecolor=style.colours.paper,
    )
    fig.hydromodpy_style = style
    return fig, fig.subplots(rows, columns, squeeze=False, **subplots)


def dress(ax: Axes, xlabel: str = "", ylabel: str = "", *, grid: bool = True) -> None:
    """The frame, the ticks and the labels of a plot. A time axis writes short dates."""
    style = style_of(ax)
    size, line = style.text_size, style.line_width
    ax.set_xlabel(xlabel, fontsize=size)
    ax.set_ylabel(ylabel, fontsize=size)
    for spine in ax.spines.values():
        spine.set_linewidth(line)
    ax.tick_params(which="major", width=line, length=3.5, labelsize=size, pad=2)
    ax.tick_params(which="minor", width=0.75 * line, length=1.8, labelsize=size)
    if isinstance(ax.xaxis.get_major_locator(), DateLocator):
        locator = AutoDateLocator(minticks=3, maxticks=7)
        ax.xaxis.set_major_locator(locator)
        ax.xaxis.set_major_formatter(ConciseDateFormatter(locator))
        ax.xaxis.offsetText.set_fontsize(style.small_text_size)
    for axis in (ax.xaxis, ax.yaxis):
        named = isinstance(axis.get_major_locator(), FixedLocator)
        if axis.get_scale() == "linear" and not named:
            axis.set_minor_locator(AutoMinorLocator())
    if grid:
        ax.grid(True, which="major", color=style.colours.ink, alpha=0.1, linewidth=0.5)
        ax.set_axisbelow(True)


def title(ax: Axes, left: str = "", right: str = "") -> None:
    """What a panel shows on its left, and when or how well on its right, above it when both are long."""
    style = style_of(ax)
    room = 72 * ax.figure.get_figwidth() * ax.get_position().width  # points, before the layout
    letters = 0.55  # the usual width of a letter, in shares of its size
    needed = letters * (style.title_size * len(left) + style.text_size * (len(right) + 2))
    if left and right and needed > room:
        right = f"{right}\n"
    ax.set_title(left, loc="left", fontsize=style.title_size, pad=4)
    ax.set_title(right, loc="right", fontsize=style.text_size, color=style.colours.muted, pad=4)


def letter(axes: Sequence[Axes]) -> None:
    """(a), (b), ... before the left title of each panel, when there are several."""
    if len(axes) < 2:
        return
    for i, ax in enumerate(axes):
        held = ax.get_title(loc="left")
        size = style_of(ax).title_size
        ax.set_title(f"({chr(97 + i)}) {held}".rstrip(), loc="left", fontsize=size, pad=4)


def legend(ax: Axes, **options: Any) -> None:
    """The legend of the axes, without a frame that hides the data. Nothing when no artist has a label."""
    if ax.get_legend_handles_labels()[0]:
        size = style_of(ax).small_text_size
        ax.legend(**{"fontsize": size, "framealpha": 0.8, "edgecolor": "none"} | options)


def note(ax: Axes, text: str, x: float = 0.02, y: float = 0.98) -> None:
    """A short text in a corner of the axes, in shares of the axes."""
    style = style_of(ax)
    ax.text(
        x,
        y,
        text,
        transform=ax.transAxes,
        fontsize=style.small_text_size,
        ha="left" if x < 0.5 else "right",
        va="top" if y > 0.5 else "bottom",
        bbox={"facecolor": style.colours.paper, "alpha": 0.8, "edgecolor": "none", "pad": 2},
        zorder=30,
    )


# -- a map ------------------------------------------------------------------------------------


def map_frame(ax: Axes) -> None:
    """The frame of a map: metres on both axes at the same scale, no tick, since a scale bar says the
    size."""
    ax.set_aspect("equal")
    ax.set_xticks([])
    ax.set_yticks([])
    ax.set_xlabel("")
    ax.set_ylabel("")
    for spine in ax.spines.values():
        spine.set_linewidth(style_of(ax).line_width)


def scale_bar(ax: Axes) -> None:
    """A bar of a round length in metres, close to a fifth of the width of the map."""
    style = style_of(ax)
    ink, paper = style.colours.ink, style.colours.paper
    (x0, x1), (y0, y1) = ax.get_xlim(), ax.get_ylim()
    fifth = (x1 - x0) / 5
    decade = 10 ** np.floor(np.log10(fifth))
    length = min((1, 2, 5, 10), key=lambda m: abs(m * decade - fifth)) * decade
    x, y = x0 + 0.05 * (x1 - x0), y0 + 0.05 * (y1 - y0)
    ax.plot(
        [x, x + length],
        [y, y],
        color=ink,
        linewidth=2,
        solid_capstyle="butt",
        zorder=25,
        path_effects=[withStroke(linewidth=4, foreground=paper)],
    )
    ax.text(
        x + length / 2,
        y + 0.015 * (y1 - y0),
        f"{length / 1000:g} km" if length >= 1000 else f"{length:g} m",
        ha="center",
        va="bottom",
        fontsize=style.small_text_size,
        zorder=25,
        path_effects=[withStroke(linewidth=2.5, foreground=paper)],
    )
    ax.set_xlim(x0, x1)
    ax.set_ylim(y0, y1)


def colour_bar(ax: Axes, drawn: Any, label: str = "", extend: str = "neither") -> Any:
    """The colour bar of a map, on its right and as tall as it."""
    style = style_of(ax)
    bar = ax.figure.colorbar(drawn, ax=ax, fraction=0.05, pad=0.02, aspect=30, extend=extend)
    bar.outline.set_linewidth(style.line_width)
    bar.ax.tick_params(
        which="both", width=style.line_width, length=3, labelsize=style.small_text_size, pad=2
    )
    bar.ax.yaxis.offsetText.set_fontsize(style.small_text_size)
    bar.set_label(label, fontsize=style.text_size)
    return bar


def fit_the_map(fig: Figure) -> None:
    """Give the figure the height its maps need, so a wide catchment leaves no white band.

    The layout moves with the size of the figure, so the height settles in a few passes.
    """
    ax = next((a for a in fig.axes if a.get_aspect() == 1.0), None)
    if ax is None:
        return
    tallest = style_of(fig).tallest_map
    for _ in range(4):
        fig.draw_without_rendering()
        room, box = ax.get_position(original=True), ax.get_position()
        width, height = fig.get_size_inches()
        if box.height < 0.995 * room.height:
            fig.set_size_inches(width, height * (1 - (room.height - box.height)))
        elif box.width < 0.995 * room.width and height < tallest * width:
            fig.set_size_inches(width, min(height * room.width / box.width, tallest * width))
        else:
            return


# -- the end of a figure ----------------------------------------------------------------------


def signed(fig: Figure, run: Run) -> Figure:
    """The figure with a line under it: the run, its version of HydroModPy and how far to trust it."""
    style = style_of(fig)
    version = run.provenance()["hydromodpy"]["version"]
    text = f"{run.name} · HydroModPy {version} · {run.label().name}"
    fig.supxlabel(text, fontsize=style.tiny_size, color=style.colours.muted)
    return fig
