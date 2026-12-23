"""The profile of a run: the time each step of the run took, as horizontal bars.

    hmp run --profile project.toml     # writes profile.parquet in the run folder
    fig = hmp.figures.profile(run)       # reads it with `run.profile()`

`call.py` times every step of a run with its `Clock`, nested spans under their parent by a `/`,
and `run.profile()` gives one row per path: its call count, its total and its longest span in
seconds, and its share of its parent. The bars here are the totals, the text at the end of a bar its
share of the whole run and its count, and the peak memory of the process is written in a corner when
the table carries it. A run solved without `--profile` has no table and is refused.
"""

from __future__ import annotations

from typing import Annotated

import numpy as np
from matplotlib.figure import Figure

from hydromodpy.errors import DisplayError, NotFoundError
from hydromodpy.options import dev
from hydromodpy.runs.run import Run

from . import theme


def profile(
    run: Run,
    *,
    bar_height: Annotated[
        float,
        "height of one bar as a share of the width of the figure, so a long profile stays readable",
        dev(gt=0.0, unit="-"),
    ] = 0.055,
    width: theme.Width = "double",
    style: theme.Look = theme.Style(),
) -> Figure:
    """The time of each step of the run as horizontal bars, nested under their parent.

    One bar per span of `run.profile()`, a parent above its children, labelled with its path
    indented by its depth, the longest first. The text at the end of a bar is its share of the total time of the run
    and, when the clock counted something in the span, its count. The peak memory of the run is in
    the corner when the profile carries it.

    Parameters
    ----------
    run : Run
        Run whose `profile` table is drawn.
    bar_height : float, optional
        Height of one bar as a share of the width of the figure, so a long profile stays readable.
    width : theme.Width, optional
        Width on the page, 85, 120 or 180 mm.
    style : theme.Look, optional
        Look shared by every figure, from `[figures.style]`.

    Returns
    -------
    Figure
        Horizontal bars of the time of each step.

    Raises
    ------
    DisplayError
        When the run kept no profile, or an empty one.
    """
    try:
        table = run.profile()
    except NotFoundError:
        raise DisplayError(
            f"{run.name} kept no profile, run it with hmp run --profile", code="E700"
        ) from None
    # a counter without a span (Newton iterations) is drawn as a bar of no length with its count
    timed = table.assign(total_s=table["total_s"].fillna(0.0))
    if timed.empty:
        raise DisplayError(f"{run.name} kept an empty profile", code="E700")
    # the longest step first, and the ones inside it under it
    spent = dict(zip(timed["path"], timed["total_s"], strict=True))

    def place(path: str) -> list[tuple[float, str]]:
        """Give the sort key of a span, the longest step first and its children under it.

        Parameters
        ----------
        path : str
            Path of the span, nested names joined by `/`. Set in `figures.profiles.profile`.

        Returns
        -------
        list[tuple[float, str]]
            Pairs (minus the total time in s, path) of the span and of each of its parents, from the
            top one.
        """
        parts = path.split("/")
        above = ["/".join(parts[: k + 1]) for k in range(len(parts))]
        return [(-spent.get(one, 0.0), one) for one in above]

    timed = timed.iloc[sorted(range(len(timed)), key=lambda k: place(timed["path"].iloc[k]))]
    # the total is the sum of the steps of depth 0 only: the nested spans are parts of their parent
    total = float(timed.loc[timed["depth"] == 0, "total_s"].sum())
    labels = [
        f"{'    ' * depth}{path.rpartition('/')[2]}"
        for path, depth in zip(timed["path"], timed["depth"], strict=True)
    ]
    y = np.arange(len(timed))[::-1]
    fig, axes = theme.new_figure(width, min(1.2, bar_height * len(timed) + 0.25), style=style)
    ax = axes[0, 0]
    ax.barh(y, timed["total_s"], color=style.colours.simulated, height=0.8)
    for row, yi in zip(timed.itertuples(), y, strict=True):
        share = f"{100.0 * row.total_s / total:.1f} %" if total > 0 else "0.0 %"
        counted = f"   x{int(row.n)}" if row.n is not None and np.isfinite(row.n) else ""
        ax.text(
            row.total_s + 0.01 * total,
            yi,
            share + counted,
            va="center",
            fontsize=style.small_text_size,
            color=style.colours.muted,
        )
    ax.set_yticks(y, labels, fontsize=style.small_text_size)
    ax.set_xlim(right=total * 1.18 if total > 0 else 1.0)  # room for the share of the longest bar
    theme.dress(ax, xlabel="Time (s)", ylabel="", grid=True)
    theme.title(ax, left="Time of each step of the run", right=f"total {total:.2f} s")
    memory = table.attrs.get("max_rss_mb")
    if memory is not None and np.isfinite(memory):
        theme.note(ax, f"peak memory {memory:.0f} MB", x=0.98, y=0.02)
    return theme.signed(fig, run)


FIGURES = {"profile": profile}
"""The figures of this family."""
