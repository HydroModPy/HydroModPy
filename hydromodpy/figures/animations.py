"""The animation of a run: one map per saved period, written as a GIF.

    hmp.figures.animation(run, "water_table_depth", Path("figures") / "depth.gif", seconds=0.2)

One frame per saved period, every `every`-th period, all on the same colour scale so the colours
compare between frames. The relief and the overlays that do not change with the period are drawn
once on one figure, and only the cells are recoloured between frames, which is what makes 36 frames
of a 27 000-cell mesh draw in seconds. The frames are assembled into the GIF by Pillow, straight
from the PNG buffers of the figure, so no writer of matplotlib and no pyplot is needed.

A mesh of one row or one column has no map to animate: the frames are a sliver, and `animation`
refuses it and names `figures.section`, the figure that suits a line of cells.
"""

from __future__ import annotations

import io
from dataclasses import replace
from pathlib import Path
from typing import Annotated

import numpy as np
from pydantic import Field

from hydromodpy.errors import DisplayError
from hydromodpy.runs.run import Run
from hydromodpy.runs.score import how_of, steps_in

from . import theme
from .backdrop import backdrop_at, overlay, seepage, wells
from .interactive import checked_layer
from .maps import (
    USUAL,
    Layer,
    Limits,
    Overlays,
    Scale,
    Solute,
    cell_values,
    draw_cells,
    period_name,
)
from .quantities import norm_of, shown
from .timeseries import time_bounds_of

Seconds = Annotated[float, "seconds a frame stays on screen", Field(gt=0)]
Every = Annotated[int, "one frame every so many saved periods", Field(ge=1)]
Period = Annotated[
    tuple[str, str] | None, "two days, both included, that keep only the frames between them"
]


def _checked_period(period: Period) -> Period:
    """The `period` option, refused when one of its two days is not a date.

    Parameters
    ----------
    period : Period
        Two days (first, last) as dates, both included, or None to keep every period. Set in
        `figures.animations.animation`.

    Returns
    -------
    Period
        The same value.

    Raises
    ------
    DisplayError
        When the value is not two dates or the end is before the start.
    """
    if period is None:
        return None
    try:
        first, last = (np.datetime64(str(day), "D") for day in period)
    except (TypeError, ValueError):
        raise DisplayError(
            f"period takes two days (YYYY-MM-DD), got {period!r}", code="E700"
        ) from None
    if first > last:
        raise DisplayError(
            f"the end {period[1]!r} of the period is before its start {period[0]!r}, exchange them",
            code="E700",
        )
    return period


def animation(
    run: Run,
    variable: str,
    path: Path,
    *,
    every: Every = 1,
    period: Period = None,
    seconds: Seconds = 0.2,
    overlays: Overlays = USUAL,
    limits: Limits = None,
    scale: Scale = None,
    layer: Layer = None,
    solute: Solute = None,
    width: theme.Width = "single",
    style: theme.Look = theme.Style(),
) -> list[Path]:
    """One map per saved period of a field of the run, written as a GIF at `path`.

    The frames share one colour scale, computed over every drawn period. `period` keeps only the
    frames between two days, both included. The GIF loops forever, one frame for `seconds`.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    variable : str
        Name of the field to map, a key of `fields.FIELDS`.
    path : Path
        GIF file to write. Its parent folder is created.
    every : Every, optional
        One frame every this many saved periods, 1 or more.
    period : Period, optional
        Two days (YYYY-MM-DD), both included, that keep only the frames between them. None keeps
        all.
    seconds : Seconds, optional
        Time a frame stays on screen, in s.
    overlays : Overlays, optional
        Names drawn over the values, keys of `figures.backdrop.OVERLAYS`.
    limits : Limits, optional
        Ends of the colour scale, in the unit the figure shows.
    scale : Scale, optional
        "linear" or "log" colour scale, None for the usual one of the variable.
    layer : Layer, optional
        Layer to map, 0 at the top. None takes the first active one, or their sum for a flow.
    solute : Solute, optional
        Solute of a concentration, when the run has several.
    width : theme.Width, optional
        Width on the page, "single", "medium" or "double".
    style : theme.Look, optional
        Look shared by every figure, the keys of `[figures.style]`.

    Returns
    -------
    list[Path]
        List with the path of the GIF.

    Raises
    ------
    DisplayError
        When an option is invalid, the mesh is one row or one column, or no saved period is inside
        `period`.
    """
    import PIL.Image

    if every < 1:
        raise DisplayError(f"every takes one saved period or more, got {every}", code="E700")
    if seconds <= 0:
        raise DisplayError(f"seconds takes a positive time, got {seconds}", code="E700")
    period = _checked_period(period)
    grid = run.grid()
    if grid.shape is not None and min(grid.shape) == 1:
        rows, cols = grid.shape
        raise DisplayError(
            f"the mesh is one {'row' if rows == 1 else 'column'} of {grid.n_cells} cells, an "
            "animation of it is a sliver: draw it with figures.section",
            code="E700",
        )
    checked_layer(run, variable, layer, solute)
    how = shown(variable)
    starts, ends, dated = time_bounds_of(run)
    kept = steps_in(
        starts.astype("datetime64[s]"), ends.astype("datetime64[s]"), how_of(variable), period
    )
    periods = [p for p in range(len(starts))[::every] if kept[p]]
    if not periods:
        raise DisplayError(f"no saved period of {run.name} is inside {period}", code="E700")
    values = [cell_values(run, variable, p, None, layer, solute) for p in periods]
    log = how.log if scale is None else scale == "log"
    norm, _ = norm_of(np.concatenate(values), how, limits, log)

    fig, axes = theme.new_figure(width, 1.0, style=style)
    ax = axes[0, 0]
    back = backdrop_at(run, overlays, periods[0])
    # the seepage mask and the pumping wells change per frame
    static = [name for name in overlays if name not in ("seepage", "wells")]
    colours = draw_cells(ax, back, values[0], how, norm)
    overlay(ax, back, static)  # after the cells: the scale bar reads the limits of the map
    bar = theme.colour_bar(ax, colours, how.title)
    bar.ax.tick_params(labelsize=style.small_text_size)
    theme.signed(fig, run)
    theme.fit_the_map(fig)

    frames = []
    seeping = pumping = None
    for p, drawn in zip(periods, values, strict=True):
        if "seepage" in overlays:
            if seeping is not None:
                seeping.remove()
            wet = run.field("seepage_mask").isel(time=p).values == 1
            seepage(ax, replace(back, seepage=wet))
            seeping = ax.collections[-1]
        if "wells" in overlays and back.wells is not None:
            if pumping is not None:
                pumping.remove()
            wells(ax, backdrop_at(run, ["wells"], p))
            pumping = ax.lines[-1]
        colours.set_array(np.where(back.active, drawn, np.nan))  # the relief stays as it was drawn
        theme.title(ax, how.title, period_name(run, p))
        buffer = io.BytesIO()
        fig.savefig(buffer, format="png", dpi=style.screen_dpi)
        buffer.seek(0)
        frames.append(PIL.Image.open(buffer).copy())
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    frames[0].save(path, save_all=True, append_images=frames[1:], duration=seconds * 1000, loop=0)
    for frame in frames:
        frame.close()
    return [path]
