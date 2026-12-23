"""Stream networks of a run: simulated streams against mapped ones, channel heads, and descent.

Three maps read the network criterion (Abherve et al. 2023) and the surface descent of a run:

- `network`: simulated against mapped cells (`agreement`), active flowing cells at one time
  (`flowing`), share of the periods each cell flows (`frequency`), downslope distance to the
  other network (`distance`), or the drainage network extracted from the DEM (`drained`).
- `observed_network_heads`: mapped channel heads landed on the mesh and traced down the receiver
  graph (`terrain/network_heads.py`).
- `flow_directions`: binned mean unit vectors of the surface descent over the relief, with the
  cells raised by priority flood to fill depressions.

All distances, supports and frequencies come from `runs/network.py` and `terrain/network.py`.
Lengths are in metres and areas in square metres.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Any, Literal

import numpy as np
from matplotlib.axes import Axes
from matplotlib.collections import LineCollection, PolyCollection
from matplotlib.colors import Normalize
from matplotlib.figure import Figure
from matplotlib.lines import Line2D
from matplotlib.patches import Patch
from matplotlib.patheffects import withStroke

from hydromodpy.errors import DisplayError, HmpError, nearest
from hydromodpy.options import expert, user
from hydromodpy.runs.network import (
    flowing_of_run,
    ground_of_run,
    prepare_network,
)
from hydromodpy.runs.network_options import NetworkOptions
from hydromodpy.runs.run import Run
from hydromodpy.terrain.network import (
    build_simulated_network,
    criterion_supports,
    score_on_geometry,
)
from hydromodpy.terrain.network_heads import HeadTrace
from hydromodpy.terrain.routing import downslope_distance_to_mask
from hydromodpy.terrain.streams import line_parts, network_in_crs, table_name

from . import theme
from .backdrop import KNOWN_OVERLAYS, Backdrop, backdrop_at, overlay
from .maps import Instant, Overlays, draw_cells, period_name
from .quantities import Shown, norm_of, shown
from .zones import zone_area

Show = Annotated[
    Literal["agreement", "flowing", "frequency", "distance", "drained"],
    "what to map: agreement, flowing, frequency, distance or drained",
]
Observed = Annotated[
    Literal["reference", "reference_permanent", "generated"],
    "hydrographic network role stored in the run",
]
VisibleFlow = Annotated[
    str,
    "routed discharge for a flowing cell, e.g. '1 L/s' or '0 L/s'",
    expert(examples=["1 L/s"]),
]
Threshold = Annotated[
    float,
    "share of mean recharge times cell area that seeds a stream",
    expert(ge=0.0, unit="-"),
]

_DEFAULTS = NetworkOptions.model_fields
VISIBLE_FLOW = _DEFAULTS["visible_flow"].default
SEEPAGE_THRESHOLD = _DEFAULTS["seepage_threshold"].default
METRES_PER_KM = 1_000.0
SQUARE_METRES_PER_KM2 = 1_000_000.0
AGREEMENT_STYLE = (
    ("recharge", "simulated and mapped"),
    ("other", "simulated only"),
    ("storage", "mapped only"),
)
"""The classes of the agreement map, each with its colour name in `figure_style.Colours`."""
DEFAULT_OVERLAYS: dict[str, tuple[str, ...]] = {
    "agreement": ("relief", "outline"),
    "flowing": ("relief", "outline", "streams"),
    "frequency": ("relief", "outline", "streams"),
    "distance": ("relief", "outline", "outlet"),
    "drained": ("relief", "outline", "outlet"),
}


# -- network ----------------------------------------------------------------------------------


def network(
    run: Run,
    *,
    show: Show = "agreement",
    observed: Observed = "reference",
    time: Instant = "last",
    visible_flow: VisibleFlow = VISIBLE_FLOW,
    seepage_threshold: Threshold = SEEPAGE_THRESHOLD,
    overlays: Annotated[
        Sequence[str] | None,
        "what is drawn over the map, by its names",
        user(unset="the ones of show"),
        KNOWN_OVERLAYS,
    ] = None,
    width: theme.Width = "medium",
    style: theme.Look = theme.Style(),
) -> Figure:
    """Map the simulated stream network, its agreement with the mapped one, or the DEM network.

    `agreement` colours cells mapped and simulated (blue), simulated only (rose) and mapped only
    (green), with mean downslope distances D_so, D_os and gap J in the title. `flowing` shows
    the active simulated network at `time` and `frequency` the share of periods each cell flows.
    The distances are those of the one period drawn; `run.score` reads the yearly extents.
    `distance` maps D_so on simulated-only cells and D_os on mapped-only cells (m). `drained`
    draws the stream lines extracted from the DEM over the relief.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    show : Show, optional
        What to map, "agreement", "flowing", "frequency", "distance" or "drained".
    observed : Observed, optional
        Role of the mapped network stored in the run, "reference", "reference_permanent" or
        "generated".
    time : Instant, optional
        Date, "first", "last" or the rank of a period.
    visible_flow : VisibleFlow, optional
        Routed discharge from which a cell flows, with its unit, such as "1 L/s".
    seepage_threshold : Threshold, optional
        Share of mean recharge times cell area that seeds a stream.
    overlays : Sequence[str] | None, optional
        Names drawn over the map, keys of `figures.backdrop.OVERLAYS`. None takes the ones of
        `show`.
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
        When `show` or an option is invalid, or the run lacks what the map needs.
    """
    if show not in DEFAULT_OVERLAYS or seepage_threshold < 0.0:
        said = nearest(show, DEFAULT_OVERLAYS) if show not in DEFAULT_OVERLAYS else ""
        raise DisplayError(
            f"show = {show!r}{said}" if said else "seepage_threshold is negative, give 0 or more",
            code="E700",
        )
    if show not in ("flowing", "frequency") and visible_flow != VISIBLE_FLOW:
        raise DisplayError(
            f"visible_flow sets the flowing cells, show = {show!r} does not draw them: leave it "
            "out, or ask for show = 'flowing' or 'frequency'",
            code="E700",
        )
    chosen = DEFAULT_OVERLAYS[show] if overlays is None else tuple(overlays)
    period = run.period(time) if show not in ("drained", "frequency") else -1
    back = backdrop_at(run, chosen, period)
    fig, axes = theme.new_figure(width, 1.0, style=style)
    ax = axes[0, 0]
    if show == "drained":
        _draw_drained(ax, run, back, chosen)
    elif show in ("flowing", "frequency"):
        _draw_flow_state(ax, run, back, show, period, visible_flow, seepage_threshold, chosen)
    else:
        _draw_comparison(ax, run, back, show, observed, period, seepage_threshold, chosen)
    theme.signed(fig, run)
    theme.fit_the_map(fig)
    return fig


def _draw_drained(ax: Axes, run: Run, back: Backdrop, overlays: tuple[str, ...]) -> None:
    """Draw the stream network extracted from the DEM.

    Parameters
    ----------
    ax : Axes
        Axes of the map. From `figures.theme.new_figure`.
    run : Run
        Run folder, read on demand.
    back : Backdrop
        Backdrop of the run, from `figures.backdrop.backdrop_at`.
    overlays : tuple[str, ...]
        Names drawn over the map, keys of `figures.backdrop.OVERLAYS`. Set in
        `figures.networks.network`.
    """
    style = theme.style_of(ax)
    lines = _read_network(run, "generated")
    _prepare_canvas(ax, back)
    overlay(ax, back, overlays)
    frame = network_in_crs(lines, back.grid.crs) if back.grid.crs else lines
    parts = [np.asarray(p.coords, dtype=float)[:, :2] for p in line_parts(frame.geometry)]
    # Contrast against mapped streams when both are drawn on the same map.
    colour = style.colours.well if "streams" in overlays else style.colours.streams
    ax.add_collection(
        LineCollection(
            parts,
            color=colour,
            linewidth=1.6 * style.line_width,
            zorder=10,
            path_effects=[
                withStroke(linewidth=3.2 * style.line_width, foreground=style.colours.paper)
            ],
        )  # fmt: skip
    )
    length_km = float(frame.geometry.length.sum()) / METRES_PER_KM
    area_km2 = zone_area(run) / SQUARE_METRES_PER_KM2
    right = (
        f"{length_km:.1f} km · {length_km / area_km2:.2f} km km$^{{-2}}$"
        if area_km2 > 0
        else f"{length_km:.1f} km"
    )
    theme.title(ax, "DEM-drained network", right)
    if "streams" in overlays and back.streams is not None:
        handles = [
            Line2D([], [], color=colour, linewidth=1.6 * style.line_width, label="DEM-drained"),
            Line2D(
                [],
                [],
                color=style.colours.streams,
                linewidth=1.6 * style.line_width,
                label="mapped",
            ),
        ]
        _top_legend(ax, handles, ncol=2)


def _draw_flow_state(
    ax: Axes,
    run: Run,
    back: Backdrop,
    show: str,
    period: int,
    visible_flow: str,
    seepage_threshold: float,
    overlays: tuple[str, ...],
) -> None:
    """Draw the flowing cells at one period, or their share of the periods.

    Parameters
    ----------
    ax : Axes
        Axes of the map. From `figures.theme.new_figure`.
    run : Run
        Run folder, read on demand.
    back : Backdrop
        Backdrop of the run, from `figures.backdrop.backdrop_at`.
    show : str
        "flowing" or "frequency".
    period : int
        Rank of the period drawn by "flowing". Set in `figures.networks.network`.
    visible_flow : str
        Routed discharge from which a cell flows, with its unit, such as "1 L/s".
    seepage_threshold : float
        Share of mean recharge times cell area that seeds a stream.
    overlays : tuple[str, ...]
        Names drawn over the map, keys of `figures.backdrop.OVERLAYS`. Set in
        `figures.networks.network`.

    Raises
    ------
    DisplayError
        When the flowing cells cannot be computed, or "frequency" meets a single period.
    """
    style = theme.style_of(ax)
    try:
        flowing, _ = flowing_of_run(
            run, visible_flow=visible_flow, seepage_threshold=seepage_threshold
        )
    except (HmpError, ValueError) as error:
        raise DisplayError(str(error), code="E700") from None
    if show == "frequency" and flowing.shape[0] < 2:
        raise DisplayError(
            f"{run.name} has only one period, frequency needs a transient run; use show='flowing'",
            code="E700",
        )
    if show == "flowing":
        cells = flowing[period]
        _prepare_canvas(ax, back)
        _paint_cells(ax, back, cells, style.colours.recharge, zorder=3)
        overlay(ax, back, overlays)
        when = period_name(run, period) if flowing.shape[0] > 1 else ""
        theme.title(ax, "Simulated network", when)
        label = f"flowing ({int(cells.sum())})"
        _top_legend(ax, [Patch(facecolor=style.colours.recharge, label=label)])
        return
    freq = flowing.mean(axis=0)
    how = Shown("", colours="YlGnBu", label="Share of periods flowing")
    artist = draw_cells(ax, back, np.where(freq > 0.0, freq, np.nan), how, Normalize(0.0, 1.0))
    overlay(ax, back, overlays)
    theme.title(ax, "Simulated network", f"{flowing.shape[0]} periods")
    theme.colour_bar(ax, artist, label=how.title)


def _draw_comparison(
    ax: Axes,
    run: Run,
    back: Backdrop,
    show: str,
    observed: str,
    period: int,
    seepage_threshold: float,
    overlays: tuple[str, ...],
) -> None:
    """Draw the agreement or the downslope distance between the two networks.

    Parameters
    ----------
    ax : Axes
        Axes of the map. From `figures.theme.new_figure`.
    run : Run
        Run folder, read on demand.
    back : Backdrop
        Backdrop of the run, from `figures.backdrop.backdrop_at`.
    show : str
        "agreement" or "distance".
    observed : str
        Role of the mapped network stored in the run, "reference", "reference_permanent" or
        "generated".
    period : int
        Rank of the period compared. Set in `figures.networks.network`.
    seepage_threshold : float
        Share of mean recharge times cell area that seeds a stream.
    overlays : tuple[str, ...]
        Names drawn over the map, keys of `figures.backdrop.OVERLAYS`. Set in
        `figures.networks.network`.
    """
    style = theme.style_of(ax)
    mapped = _read_network(run, observed)
    release = _read_release(run)
    options = NetworkOptions(seepage_threshold=seepage_threshold, max_catchment_mismatch=False)
    geometry = prepare_network(ground_of_run(run), mapped, options).geometry
    when = period_name(run, period)
    simulated = build_simulated_network(
        release[period], threshold_m3_s=geometry.threshold_m3_s, metric=geometry.metric
    )
    supports = criterion_supports(
        simulated=simulated, observed=geometry.observed, catchment=geometry.catchment,
        active=geometry.metric.graph.active, excluded=geometry.excluded,
    )  # fmt: skip
    scored = score_on_geometry(simulated, geometry)
    d_so, d_os, gap = scored.components["D_so"], scored.components["D_os"], scored.components["J"]
    if show == "agreement":
        _prepare_canvas(ax, back)
        masks = (supports.valid, supports.excess, supports.missing)
        handles = []
        for mask, (key, label) in zip(masks, AGREEMENT_STYLE, strict=True):
            colour = getattr(style.colours, key)
            _paint_cells(ax, back, mask, colour, zorder=3)
            handles.append(Patch(facecolor=colour, label=f"{label} ({int(mask.sum())})"))
        overlay(ax, back, overlays)
        right = (
            "empty simulated network"
            if scored.status == "empty_network"
            else f"$D_{{so}}$ {d_so:.0f} m · $D_{{os}}$ {d_os:.0f} m · $J$ {gap:.0f} m"
        )
        theme.title(ax, f"Network agreement, {when}", right)
        _top_legend(ax, handles, ncol=2)
        return

    distances = np.full(geometry.metric.graph.active.size, np.nan)
    distances[supports.excess] = geometry.distance_to_observed[supports.excess]
    if supports.missing.any():
        distances[supports.missing] = downslope_distance_to_mask(
            geometry.metric, simulated.network
        )[supports.missing]
    distances[~np.isfinite(distances)] = np.nan
    how = Shown("m", colours="viridis", label="Downslope distance")
    norm, extend = norm_of(distances, how, None, False)
    artist = draw_cells(ax, back, distances, how, norm)
    overlay(ax, back, overlays)
    right = (
        f"$D_{{os}}$ {d_os:.0f} m"
        if scored.status == "empty_network"
        else f"$D_{{so}}$ {d_so:.0f} m · $D_{{os}}$ {d_os:.0f} m"
    )
    theme.title(ax, f"Downslope distance, {when}", right)
    theme.colour_bar(ax, artist, label=how.title, extend=extend)


# -- observed_network_heads -------------------------------------------------------------------


def observed_network_heads(
    run: Run,
    *,
    observed: Observed = "reference",
    heads_radius: Annotated[
        float,
        "largest distance in m from a mapped head to its landing cell",
        expert(ge=0.0, unit="m"),
    ] = _DEFAULTS["heads_radius"].default,
    heads_min_area: Annotated[
        float, "minimum drained area in m2 for a landing cell", expert(ge=0.0, unit="m2")
    ] = _DEFAULTS["heads_min_area"].default,
    clip_to_catchment: Annotated[
        bool, "cut the mapped lines to the catchment before tracing", expert()
    ] = True,
    width: theme.Width = "medium",
    style: theme.Look = theme.Style(),
) -> Figure:
    """Mapped channel heads landed on the mesh and traced down the receiver graph.

    Draws the mapped stream lines (thin black), traced cells (cyan, plus permanent trace in dark
    blue when stored), snap segments from kept heads (orange triangles) to landing cell centres
    (black dots), lost heads (red crosses) and forced cells (green diamonds).

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    observed : Observed, optional
        Role of the mapped network stored in the run, "reference", "reference_permanent" or
        "generated".
    heads_radius : float, optional
        Largest distance from a mapped head to its landing cell, in m.
    heads_min_area : float, optional
        Smallest drained area of a landing cell, in m2.
    clip_to_catchment : bool, optional
        True to cut the mapped lines to the catchment before tracing.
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
        When the run holds no mapped network or the heads rule gives no trace.
    """
    mapped = _read_network(run, observed)
    ground = ground_of_run(run)
    opts = NetworkOptions(
        drawn_by="heads", heads_radius=heads_radius, heads_min_area=heads_min_area,
        clip_to_catchment=clip_to_catchment, seepage_threshold=0.0, max_catchment_mismatch=False,
    )  # fmt: skip
    prepared = prepare_network(ground, mapped, opts)
    trace = prepared.geometry.heads
    if trace is None:
        raise DisplayError(f"{run.name}: heads rule produced no trace", code="E700")
    permanent: HeadTrace | None = None
    if observed == "reference" and table_name("reference_permanent") in run.tables():
        mapped_permanent = _read_network(run, "reference_permanent")
        permanent = prepare_network(ground, mapped_permanent, opts).geometry.heads

    back = backdrop_at(run, ("outline",), -1)
    fig, axes = theme.new_figure(width, 0.85, style=style)
    ax = axes[0, 0]
    ax.set_facecolor(style.colours.paper)
    centres = np.asarray(prepared.geometry.metric.centroids, dtype=float)[:, :2]
    frame = network_in_crs(mapped, back.grid.crs) if back.grid.crs else mapped
    parts = [np.asarray(p.coords, dtype=float)[:, :2] for p in line_parts(frame.geometry)]
    ax.add_collection(
        LineCollection(parts, color=style.colours.outline, linewidth=style.line_width, zorder=2)
    )
    _paint_cells(
        ax,
        back,
        trace.traced,
        style.colours.seepage,
        zorder=3,
        label=f"Traced ({int(trace.traced.sum())})",
    )
    if permanent is not None:
        _paint_cells(
            ax,
            back,
            permanent.traced,
            style.colours.streams,
            zorder=3.5,
            label=f"Permanent ({int(permanent.traced.sum())})",
        )
    _draw_head_markers(ax, trace, centres, "^", style.colours.well, "Head", show_landing=True)
    if permanent is not None:
        _draw_head_markers(
            ax,
            permanent,
            centres,
            "v",
            style.colours.streams,
            "Permanent head",
            show_landing=False,
        )

    chosen = prepared.geometry.catchment | trace.traced
    rings = [back.grid.vertices[c[c >= 0]] for c in back.grid.cells[chosen]]
    box = np.concatenate(rings)
    low, high = box.min(axis=0), box.max(axis=0)
    pad = 0.05 * float(np.ptp(box, axis=0).max())
    ax.set_xlim(low[0] - pad, high[0] + pad)
    ax.set_ylim(low[1] - pad, high[1] + pad)
    theme.map_frame(ax)
    overlay(ax, back, ("outline",))

    n_kept = int(np.count_nonzero(trace.head_cell >= 0))
    near = f"{trace.near_map_share:.0%} near map · " if np.isfinite(trace.near_map_share) else ""
    theme.title(
        ax,
        "Observed network heads",
        f"{n_kept} traced · {trace.n_lost} lost · {near}r={heads_radius:g} m",
    )
    handles, labels = ax.get_legend_handles_labels()
    handles.insert(
        0,
        Line2D(
            [], [], color=style.colours.outline, linewidth=style.line_width, label="Mapped lines"
        ),
    )
    _top_legend(ax, handles, ncol=3)
    theme.signed(fig, run)
    theme.fit_the_map(fig)
    return fig


def _draw_head_markers(
    ax: Axes,
    trace: HeadTrace,
    centres: np.ndarray,
    marker: str,
    colour: str,
    prefix: str,
    *,
    show_landing: bool,
) -> None:
    """Draw the channel heads, their snap segments and their landing cells.

    Parameters
    ----------
    ax : Axes
        Axes of the map. From `figures.theme.new_figure`.
    trace : HeadTrace
        Traced channel heads, the `heads` of a prepared network geometry. From
        `NetworkGeometry.heads` or set in `figures.networks.observed_network_heads`.
    centres : np.ndarray
        (n, 2) centre of each cell. From `DownslopeMetric.centroids`.
    marker : str
        Matplotlib marker of the kept heads.
    colour : str
        Colour of the kept heads.
    prefix : str
        First words of the legend labels.
    show_landing : bool
        True to also draw the landing cells and the forced cells.
    """
    style = theme.style_of(ax)
    kept = trace.head_cell >= 0
    if kept.any():
        landed = centres[trace.head_cell[kept]]
        ax.add_collection(
            LineCollection(
                np.stack([trace.head_xy[kept], landed], axis=1),
                colors=style.colours.reference,
                linewidths=style.line_width,
                zorder=4,
            )  # fmt: skip
        )
        if show_landing:
            ax.scatter(*landed.T, s=4, color=style.colours.ink, zorder=5, label="Landing cell")
        ax.scatter(
            *trace.head_xy[kept].T,
            s=22,
            marker=marker,
            color=colour,
            zorder=7,
            label=f"{prefix} kept ({int(kept.sum())})",
        )
    if (~kept).any():
        ax.scatter(
            *trace.head_xy[~kept].T, s=22, marker="x", color=style.colours.barrier, zorder=7,
            label=f"{prefix} lost ({int((~kept).sum())})",
        )  # fmt: skip
    if show_landing and trace.forced_cell.size:
        ax.scatter(
            *centres[trace.forced_cell].T, s=18, marker="D", color=style.colours.storage, zorder=7,
            label=f"Forced ({trace.forced_cell.size})",
        )  # fmt: skip


# -- flow_directions --------------------------------------------------------------------------


def flow_directions(
    run: Run,
    *,
    bins: Annotated[int, "arrows across the widest side of the mesh"] = 18,
    overlays: Overlays = ("outline",),
    width: theme.Width = "medium",
    style: theme.Look = theme.Style(),
) -> Figure:
    """Surface descent directions as binned mean unit arrows over the relief.

    Cells are grouped on a square grid of `bins` cells along the longest side. Each arrow is the
    mean unit vector from cell centre to receiver: full length where all cells agree, shorter
    where flow converges or splits. Red rings mark cells raised by priority flood to fill pits.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    bins : int, optional
        Number of arrows across the longest side of the mesh.
    overlays : Overlays, optional
        Names drawn over the map, keys of `figures.backdrop.OVERLAYS`.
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
        When `bins` is below 1 or the run has no descent receiver.
    """
    if bins < 1:
        raise DisplayError(f"bins must be at least 1, got {bins}", code="E700")
    data = run.dataset()
    if "descent_receiver" not in data:
        raise DisplayError(
            f"{run.name} has no descent_receiver; run a model with surface descent", code="E700"
        )
    receiver = np.asarray(data["descent_receiver"].values, dtype=np.int64).reshape(-1)
    raised = (
        np.asarray(data["descent_raised"].values, dtype=bool).reshape(-1)
        if "descent_raised" in data
        else np.zeros(receiver.size, dtype=bool)
    )
    back = backdrop_at(run, overlays, -1)
    valid = back.active & np.isfinite(back.ground)
    centres = back.grid.centres
    delta = centres[np.where(receiver >= 0, receiver, 0)] - centres
    length = np.hypot(delta[:, 0], delta[:, 1])
    moving = valid & (receiver >= 0) & (length > 0.0)
    if not moving.any():
        raise DisplayError(f"{run.name}: no cell of the descent has a receiver", code="E700")

    arrows, step = _binned_arrows(centres[moving], delta[moving] / length[moving, None], bins)
    fig, axes = theme.new_figure(width, 0.9, style=style)
    ax = axes[0, 0]
    how = shown("ground_altitude")
    norm, extend = norm_of(back.ground[valid], how, None, False)
    artist = draw_cells(ax, back, back.ground, how, norm)
    artist.set_alpha(0.6)
    artist.set_antialiased(False)
    artist.set_edgecolor("none")
    ax.quiver(
        *arrows.T, angles="xy", scale_units="xy", scale=1.0 / (0.85 * step),
        width=0.003, pivot="mid", color=style.colours.ink, zorder=5,
    )  # fmt: skip
    raised_cells = raised & valid
    if raised_cells.any():
        ax.scatter(
            *centres[raised_cells].T, s=8, facecolors="none",
            edgecolors=style.colours.barrier, linewidths=style.line_width, zorder=6,
        )  # fmt: skip
    overlay(ax, back, overlays)
    n_sink = int(np.count_nonzero(valid & (receiver < 0)))
    n_raised = int(np.count_nonzero(raised_cells))
    theme.title(ax, "Flow directions", f"{len(arrows)} bins · {n_sink} sinks")
    theme.colour_bar(ax, artist, label=how.title, extend=extend)
    handles = [
        Line2D(
            [],
            [],
            color=style.colours.ink,
            marker=">",
            markersize=3,
            linewidth=style.line_width,
            label=f"Mean direction ({len(arrows)})",
        ),
    ]
    if n_raised:
        handles.append(
            Line2D(
                [],
                [],
                color="none",
                marker="o",
                markersize=4,
                markerfacecolor="none",
                markeredgecolor=style.colours.barrier,
                markeredgewidth=style.line_width,
                label=f"Raised ({n_raised})",
            )  # fmt: skip
        )
    _top_legend(ax, handles, ncol=2)
    theme.signed(fig, run)
    theme.fit_the_map(fig)
    return fig


def _binned_arrows(points: np.ndarray, unit: np.ndarray, bins: int) -> tuple[np.ndarray, float]:
    """Average the unit vectors on a square grid.

    Parameters
    ----------
    points : np.ndarray
        (n, 2) position of each cell. From `Grid.centres`.
    unit : np.ndarray
        (n, 2) unit vector of each cell toward its receiver. Set in
        `figures.networks.flow_directions`.
    bins : int
        Number of grid cells along the longest side.

    Returns
    -------
    arrows : np.ndarray
        (m, 4) mean position and mean vector (x, y, u, v) of each occupied grid cell.
    step : float
        Side of a grid cell, in the unit of `points`.
    """
    origin = points.min(axis=0)
    span = float(np.ptp(points, axis=0).max())
    step = span / bins if span > 0.0 else 1.0
    col_row = np.minimum(((points - origin) / step).astype(np.int64), bins - 1)
    key = col_row[:, 1] * bins + col_row[:, 0]
    count = np.bincount(key, minlength=bins * bins)
    held = count > 0
    columns = (points[:, 0], points[:, 1], unit[:, 0], unit[:, 1])
    mean = [np.bincount(key, weights=c, minlength=bins * bins)[held] / count[held] for c in columns]
    return np.column_stack(mean), step


# -- shared helpers ---------------------------------------------------------------------------


def _prepare_canvas(ax: Axes, back: Backdrop) -> None:
    """Set the background, the limits and the frame of a map.

    Parameters
    ----------
    ax : Axes
        Axes of the map. From `figures.theme.new_figure`.
    back : Backdrop
        Backdrop of the run, from `figures.backdrop.backdrop_at`.
    """
    style = theme.style_of(ax)
    ax.set_facecolor(style.colours.paper)
    (x0, y0), (x1, y1) = (
        back.grid.vertices[:, :2].min(axis=0),
        back.grid.vertices[:, :2].max(axis=0),
    )
    ax.set_xlim(x0, x1)
    ax.set_ylim(y0, y1)
    theme.map_frame(ax)


def _paint_cells(
    ax: Axes,
    back: Backdrop,
    mask: np.ndarray,
    colour: str,
    *,
    zorder: float,
    label: str | None = None,
) -> None:
    """Fill the active cells of a mask with one colour.

    Parameters
    ----------
    ax : Axes
        Axes of the map. From `figures.theme.new_figure`.
    back : Backdrop
        Backdrop of the run, from `figures.backdrop.backdrop_at`.
    mask : np.ndarray
        (n,) bool, the cells to fill.
    colour : str
        Fill colour.
    zorder : float
        Drawing order.
    label : str | None, optional
        Legend label, None for none. Set in `figures.networks.observed_network_heads`.
    """
    rings = [back.grid.vertices[c[c >= 0]] for c in back.grid.cells[mask & back.active]]
    if rings:
        ax.add_collection(
            PolyCollection(
                rings,
                facecolor=colour,
                edgecolor=colour,
                linewidths=0.2,
                zorder=zorder,
                label=label,
            )
        )


def _top_legend(ax: Axes, handles: list[Any], *, ncol: int = 1) -> None:
    """Put a legend above the map.

    Parameters
    ----------
    ax : Axes
        Axes of the map. From `figures.theme.new_figure`.
    handles : list[Any]
        Legend entries.
    ncol : int, optional
        Number of columns.
    """
    style = theme.style_of(ax)
    ax.legend(
        handles=handles,
        loc="lower center",
        bbox_to_anchor=(0.5, 1.09),
        ncol=ncol,
        fontsize=style.small_text_size,
        frameon=False,
    )


def _read_network(run: Run, role: str) -> Any:
    """Read a stream network table of a run.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    role : str
        Role of the network, "reference", "reference_permanent" or "generated".

    Returns
    -------
    Any
        Table of the stream lines.

    Raises
    ------
    DisplayError
        When the run has no such table or it is empty.
    """
    name = table_name(role)
    if name not in run.tables():
        raise DisplayError(
            f"{run.name} has no {name} table; declare the {role} hydrography in the project",
            code="E700",
        )
    frame = run.table(name)
    if frame is None or len(frame) == 0:
        raise DisplayError(f"{run.name}: table {name} holds no stream line", code="E700")
    return frame


def _read_release(run: Run) -> np.ndarray:
    """Read the groundwater release of a run.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.

    Returns
    -------
    np.ndarray
        (periods, cells) release in m3/s, one row for a field without time.

    Raises
    ------
    DisplayError
        When the run has no `groundwater_release`.
    """
    try:
        values = np.asarray(run.field("groundwater_release").values, dtype=float)
    except HmpError as error:
        raise DisplayError(f"{run.name} has no groundwater_release: {error}", code="E700") from None
    return values.reshape(1, -1) if values.ndim == 1 else values


FIGURES = {
    "network": network,
    "observed_network_heads": observed_network_heads,
    "flow_directions": flow_directions,
}
"""The figures of this family."""
