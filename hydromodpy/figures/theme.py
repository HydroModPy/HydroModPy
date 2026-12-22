"""The look shared by every figure: sizes, colours by meaning, axes, colour bar, scale bar, footer.

A figure is a `matplotlib.figure.Figure` of its own. `pyplot` is never used and nothing writes
`rcParams`, so two threads may draw at once and the settings of a notebook stay as they are. This is
why each function here sets the size of its texts itself.

Sizes are those of a printed page: a column of 85 mm, 120 mm, or the full width of 180 mm, with a
text of 8 points.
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

from hydromodpy.runs.run import Run

MM = 1 / 25.4  # inches
WIDTHS_MM = {"single": 85.0, "medium": 120.0, "double": 180.0}
"""The widths of a figure in a two-column journal."""
Width = Annotated[Literal["single", "medium", "double"], "width on the page: 85, 120 or 180 mm"]

DPI = 300
"""Resolution of a saved image, the usual request of a journal for a line drawing with colours."""
TEXT, SMALL, TITLE = 8.0, 7.0, 9.0  # points
LINE, DATA_LINE = 0.6, 1.2  # points
INK, MUTED, PAPER = "black", "#555555", "white"

COLOURS = {
    "observed": "#222222",
    "simulated": "#004488",
    "other": "#BB5566",
    "reference": "#999999",
    # on a map
    "outline": "#222222",
    "streams": "#004488",
    "outlet": "#BB5566",
    "station": "#CC3311",
    "well": "#EE7733",
    "lake": "#4477AA",
    "barrier": "#CC3311",
    "seepage": "#33BBEE",
    "pathline": "#222222",
    "no_data": "#E6E6E6",
    # on a section
    "ground": "#6B4423",
    "unsaturated": "#D9B88F",
    "saturated": "#9CCBEE",
    "water_table": "#0B5394",
    "bed": "#997700",
    # the terms of a budget
    "recharge": "#4477AA",
    "drain": "#BB5566",
    "storage": "#228833",
    "evapotranspiration": "#CCBB44",
    "constant_head": "#66CCEE",
    "stream": "#009988",
    "runoff": "#44BB99",
    # a calibration
    "trial": "#9AA5AD",
    "best": "#BB5566",
    "band": "#BBCCEE",
}
"""Colours by meaning, from the palettes of Paul Tol, which stay apart for a colour-blind reader."""

SERIES_COLOURS = ("#4477AA", "#EE6677", "#228833", "#CCBB44", "#66CCEE", "#AA3377", "#BBBBBB")
"""Colours of lines that have no meaning of their own: runs, stations, classes."""


def colours(count: int) -> list[str]:
    """`count` colours, the ones of `SERIES_COLOURS` in turn."""
    return [SERIES_COLOURS[i % len(SERIES_COLOURS)] for i in range(count)]


# -- a figure and its axes --------------------------------------------------------------------


def new_figure(
    width: str = "single", height: float = 0.75, rows: int = 1, columns: int = 1, **subplots: Any
) -> tuple[Figure, np.ndarray]:
    """An empty figure and the array of its axes, (rows, columns).

    `height` is the height of one panel as a share of its width.
    """
    across = WIDTHS_MM[width] * MM
    fig = Figure(
        figsize=(across, across / columns * height * rows),
        dpi=DPI / 2,  # on a screen; `write` saves at DPI
        layout="constrained",
        facecolor=PAPER,
    )
    return fig, fig.subplots(rows, columns, squeeze=False, **subplots)


def dress(ax: Axes, xlabel: str = "", ylabel: str = "", *, grid: bool = True) -> None:
    """The frame, the ticks and the labels of a plot. A time axis writes short dates."""
    ax.set_xlabel(xlabel, fontsize=TEXT)
    ax.set_ylabel(ylabel, fontsize=TEXT)
    for spine in ax.spines.values():
        spine.set_linewidth(LINE)
    ax.tick_params(which="major", width=LINE, length=3.5, labelsize=TEXT, pad=2)
    ax.tick_params(which="minor", width=0.75 * LINE, length=1.8, labelsize=TEXT)
    if isinstance(ax.xaxis.get_major_locator(), DateLocator):
        locator = AutoDateLocator(minticks=3, maxticks=7)
        ax.xaxis.set_major_locator(locator)
        ax.xaxis.set_major_formatter(ConciseDateFormatter(locator))
        ax.xaxis.offsetText.set_fontsize(SMALL)
    for axis in (ax.xaxis, ax.yaxis):
        named = isinstance(axis.get_major_locator(), FixedLocator)
        if axis.get_scale() == "linear" and not named:
            axis.set_minor_locator(AutoMinorLocator())
    if grid:
        ax.grid(True, which="major", color=INK, alpha=0.1, linewidth=0.5)
        ax.set_axisbelow(True)


def title(ax: Axes, left: str = "", right: str = "") -> None:
    """What a panel shows on its left, and when or how well on its right, above it when both are long."""
    room = 72 * ax.figure.get_figwidth() * ax.get_position().width  # points, before the layout
    letters = 0.55  # the usual width of a letter, in shares of its size
    if left and right and letters * (TITLE * len(left) + TEXT * (len(right) + 2)) > room:
        right = f"{right}\n"
    ax.set_title(left, loc="left", fontsize=TITLE, pad=4)
    ax.set_title(right, loc="right", fontsize=TEXT, color=MUTED, pad=4)


def letter(axes: Sequence[Axes]) -> None:
    """(a), (b), ... before the left title of each panel, when there are several."""
    if len(axes) < 2:
        return
    for i, ax in enumerate(axes):
        held = ax.get_title(loc="left")
        ax.set_title(f"({chr(97 + i)}) {held}".rstrip(), loc="left", fontsize=TITLE, pad=4)


def legend(ax: Axes, **options: Any) -> None:
    """The legend of the axes, without a frame that hides the data. Nothing when no artist has a label."""
    if ax.get_legend_handles_labels()[0]:
        ax.legend(**{"fontsize": SMALL, "framealpha": 0.8, "edgecolor": "none"} | options)


def note(ax: Axes, text: str, x: float = 0.02, y: float = 0.98) -> None:
    """A short text in a corner of the axes, in shares of the axes."""
    ax.text(
        x,
        y,
        text,
        transform=ax.transAxes,
        fontsize=SMALL,
        ha="left" if x < 0.5 else "right",
        va="top" if y > 0.5 else "bottom",
        bbox={"facecolor": PAPER, "alpha": 0.8, "edgecolor": "none", "pad": 2},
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
        spine.set_linewidth(LINE)


def scale_bar(ax: Axes) -> None:
    """A bar of a round length in metres, close to a fifth of the width of the map."""
    (x0, x1), (y0, y1) = ax.get_xlim(), ax.get_ylim()
    fifth = (x1 - x0) / 5
    decade = 10 ** np.floor(np.log10(fifth))
    length = min((1, 2, 5, 10), key=lambda m: abs(m * decade - fifth)) * decade
    x, y = x0 + 0.05 * (x1 - x0), y0 + 0.05 * (y1 - y0)
    ax.plot(
        [x, x + length],
        [y, y],
        color=INK,
        linewidth=2,
        solid_capstyle="butt",
        zorder=25,
        path_effects=[withStroke(linewidth=4, foreground=PAPER)],
    )
    ax.text(
        x + length / 2,
        y + 0.015 * (y1 - y0),
        f"{length / 1000:g} km" if length >= 1000 else f"{length:g} m",
        ha="center",
        va="bottom",
        fontsize=SMALL,
        zorder=25,
        path_effects=[withStroke(linewidth=2.5, foreground=PAPER)],
    )
    ax.set_xlim(x0, x1)
    ax.set_ylim(y0, y1)


def colour_bar(ax: Axes, drawn: Any, label: str = "", extend: str = "neither") -> Any:
    """The colour bar of a map, on its right and as tall as it."""
    bar = ax.figure.colorbar(drawn, ax=ax, fraction=0.05, pad=0.02, aspect=30, extend=extend)
    bar.outline.set_linewidth(LINE)
    bar.ax.tick_params(which="both", width=LINE, length=3, labelsize=SMALL, pad=2)
    bar.ax.yaxis.offsetText.set_fontsize(SMALL)
    bar.set_label(label, fontsize=TEXT)
    return bar


TALLEST_MAP = 1.5  # height of a map figure over its width


def fit_the_map(fig: Figure) -> None:
    """Give the figure the height its maps need, so a wide catchment leaves no white band.

    The layout moves with the size of the figure, so the height settles in a few passes.
    """
    ax = next((a for a in fig.axes if a.get_aspect() == 1.0), None)
    if ax is None:
        return
    for _ in range(4):
        fig.draw_without_rendering()
        room, box = ax.get_position(original=True), ax.get_position()
        width, height = fig.get_size_inches()
        if box.height < 0.995 * room.height:
            fig.set_size_inches(width, height * (1 - (room.height - box.height)))
        elif box.width < 0.995 * room.width and height < TALLEST_MAP * width:
            fig.set_size_inches(width, min(height * room.width / box.width, TALLEST_MAP * width))
        else:
            return


# -- the end of a figure ----------------------------------------------------------------------


def signed(fig: Figure, run: Run) -> Figure:
    """The figure with a line under it: the run, its version of HydroModPy and how far to trust it."""
    version = run.provenance()["hydromodpy"]["version"]
    text = f"{run.name} · HydroModPy {version} · {run.label().name}"
    fig.supxlabel(text, fontsize=5, color=MUTED)
    return fig
