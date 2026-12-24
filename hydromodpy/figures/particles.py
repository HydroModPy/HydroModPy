"""The paths of the water and its residence time, from the `particle_tracks` table of a run.

A transport (PRT forward with the flow, MODPATH forward or backward) writes one row per recorded
position of each particle: x, y in the CRS of the mesh, the time in s from the start of the run
(counted back from its end when backward), and on the last record the `istatus` code of the solver,
10 when the particle was stopped at the stop time and is still in the aquifer (MODPATH writes no
code). A particle that never moved has no travel time: it is not a path, it is counted apart. The
travel time of a particle is the time from its first to its last record.

`travel_time` maps, per active cell, the travel time of the particle released in that cell (the mean
when there are several), interpolated linearly between the release cells. With a backward tracking
the particles are released at the end of the run, so the map gives the age of the water at the
cell. `residence_times` weighs each particle by the flux it carries (`particle_flux`): the recharge
of the cell where the water entered the aquifer (the last record when backward), less what that cell
gives back to the surface, shared by the particles that entered there. It compares the distribution
with the exponential law of the same mean (Haitjema 1995, WRR 31(11)), whose mean is the pore volume
over the flow entering the aquifer: the pore volume is the sum over the cells and the layers of the porosity times the
saturated volume, the porosity being the one of the transport section or, cell by cell and layer by
layer, the specific yield the transport tracked with.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Annotated, Literal

import numpy as np
import pandas as pd
from matplotlib.collections import LineCollection
from matplotlib.figure import Figure

from hydromodpy.budget import SURFACE_TERMS
from hydromodpy.errors import DisplayError, NotFoundError, nearest
from hydromodpy.figure_style import Percent
from hydromodpy.grid import locate
from hydromodpy.options import dev, expert, user
from hydromodpy.runs.run import Run

from . import theme
from .backdrop import KNOWN_OVERLAYS, backdrop_at, overlay
from .maps import USUAL, cell_values, draw_cells, in_shown_unit
from .quantities import KNOWN, SHOWN, colour_map, norm_of, shown
from .timeseries import saved_bounds_of
from .zones import saturated_thickness, zone_cells

Transport = Annotated[
    str | None,
    "the transport to draw, the only one of the run when unset",
    user(unset="the only one"),
]
Variable = Annotated[
    str | None,
    "a field under the paths, by its name in FIELDS; unset, the paths alone",
    user(unset="the paths alone"),
    KNOWN,
]
Time = Annotated[str, 'date of the backdrop, "first" or "last"']
Limits = Annotated[
    tuple[float, float] | None,
    "ends of the colour scale, in years; unset, a percentile of the times",
    user(unset="a percentile of the times", unit="years"),
]
PathScale = Annotated[
    Literal["linear", "log"] | None,
    "scale of the path colours, linear when unset",
    user(unset="linear"),
]
Scale = Annotated[Literal["linear", "log"], "scale of the map colours, log"]
Overlays = Annotated[
    tuple[str, ...],
    "what is drawn over the map, beside the paths: outline, streams, ...",
    KNOWN_OVERLAYS,
]
MinReleaseCells = Annotated[
    int,
    "fewest release cells that let the travel time of the other cells be interpolated",
    dev(ge=3),
]

PATH_OVERLAYS = ("outline", "streams", "outlet", "seepage", "wells")
"""The overlays of a path map that names none: no relief, and where the paths end."""
TRAVEL_OVERLAYS = (*USUAL, "seepage")
"""The overlays of a travel-time map that names none: the seepage cells are where the water leaves."""

STILL_IN_AQUIFER = 10  # `istatus` of a particle stopped at the stop time, still in the aquifer


# -- the numbers ------------------------------------------------------------------------------


def _label_of(run: Run, transport: str | None) -> str:
    """The transport a figure reads: the one asked for, the only one of the run when unset.

    Parameters
    ----------
    run : Run
        Run whose table `particle_tracks` is read.
    transport : str | None
        Name of the transport asked for, None for the only one of the run.

    Returns
    -------
    str
        Name of the transport to read.

    Raises
    ------
    DisplayError
        When the run has no `particle_tracks`, no particle, several transports and none is named, or
        not the named one.
    """
    if "particle_tracks" not in run.tables():
        raise DisplayError(
            f"{run.name} has no particle_tracks, add a transport with particles to its project, "
            "a [transport] section with a solver that tracks them",
            code="E700",
        )
    table = run.table("particle_tracks")
    found = sorted(table["transport"].unique()) if len(table) else []
    if not found:
        raise DisplayError(
            f"particle_tracks of {run.name} holds no particle, run a transport that tracks them",
            code="E700",
        )
    if transport is None:
        if len(found) > 1:
            raise DisplayError(
                f"particle_tracks holds {len(found)} transports ({', '.join(found)}), "
                "name one with transport=",
                code="E700",
            )
        return found[0]
    if transport not in found:
        raise DisplayError(
            f"no transport {transport!r} in particle_tracks{nearest(transport, found)}", code="E701"
        )
    return transport


def _tracks(run: Run, label: str) -> pd.DataFrame:
    """The rows of one transport, sorted along each path.

    Parameters
    ----------
    run : Run
        Run whose table `particle_tracks` is read.
    label : str
        Name of the transport, from `figures.particles._label_of`.

    Returns
    -------
    pd.DataFrame
        Records of this transport, sorted by particle and step.
    """
    table = run.table("particle_tracks")
    return table[table["transport"] == label].sort_values(["particle", "step"])


def tracked_backward(run: Run, label: str) -> bool:
    """Whether the transport tracked backward, against the flow.

    Parameters
    ----------
    run : Run
        Run whose configuration is read.
    label : str
        Name of the transport, from `figures.particles._label_of`.

    Returns
    -------
    bool
        True when the direction of the transport section is "backward".
    """
    section = (run.config().get("transport") or {}).get(label) or {}
    return str(section.get("direction", "forward")) == "backward"


def _per_particle(tracks: pd.DataFrame, backward: bool) -> pd.DataFrame:
    """One row per particle, indexed by its number.

    `x0, y0` is the release point, the first record. `xw, yw` is where the water entered the aquifer:
    the first record forward, the last one backward. `travel_time` is the time from the first to the
    last record, s, and `status` the code of the last record, NaN when the solver wrote none. The
    records are taken by position, not with `groupby.last`, which would skip a NaN status.

    Parameters
    ----------
    tracks : pd.DataFrame
        Records sorted along each path, from `figures.particles._tracks`.
    backward : bool
        True when the tracking ran against the flow, from `figures.particles.tracked_backward`.

    Returns
    -------
    pd.DataFrame
        Columns `x0`, `y0`, `xw`, `yw`, `travel_time` (s) and `status`, one row per particle.
    """
    particle = tracks["particle"].to_numpy()
    starts = np.flatnonzero(np.r_[True, particle[1:] != particle[:-1]])
    ends = np.r_[starts[1:] - 1, len(tracks) - 1]
    enter = ends if backward else starts
    time, status = tracks["time"].to_numpy(), tracks["status"].to_numpy()
    x, y = tracks["x"].to_numpy(), tracks["y"].to_numpy()
    return pd.DataFrame(
        {
            "x0": x[starts],
            "y0": y[starts],
            "xw": x[enter],
            "yw": y[enter],
            "travel_time": np.abs(time[ends] - time[starts]),
            "status": status[ends],
        },
        index=pd.Index(particle[starts], name="particle"),
    )


def _period_lengths(run: Run) -> np.ndarray:
    """The length of each saved period, s.

    Parameters
    ----------
    run : Run
        Run whose `time_bounds` are read.

    Returns
    -------
    np.ndarray
        Length of each saved period, in s.
    """
    bounds = saved_bounds_of(run)
    if bounds.dtype.kind == "M":
        bounds = bounds.astype("datetime64[s]").astype("int64")
    return np.diff(bounds, axis=1)[:, 0].astype(float)


def _entering_flux_per_cell(run: Run) -> np.ndarray | None:
    """Compute the flow each cell hands to the aquifer, in m3/s.

    The flow of a cell is its recharge less what its drain or its seepage face gives back, never
    below zero in a period, averaged over the periods by their length.

    Parameters
    ----------
    run : Run
        Run whose recharge and surface budget fields are read.

    Returns
    -------
    np.ndarray | None
        Flow of each cell, in m3/s, None when the run keeps no field `budget_recharge`.
    """
    stored = set(run.fields()["field"])
    if "budget_recharge" not in stored:
        return None
    net = 0.0  # (time, face)
    for term in ("budget_recharge", *SURFACE_TERMS, "budget_drain_to_mover"):
        if term in stored:  # a surface term is negative: it leaves the aquifer
            field = run.field(term)
            # the surface excess has no layer
            net = net + (field.sum("layer") if "layer" in field.dims else field.fillna(0.0)).values
    lengths = _period_lengths(run)
    return (np.clip(net, 0.0, None) * lengths[:, None]).sum(axis=0) / lengths.sum()


def particle_flux(run: Run, cells: np.ndarray) -> np.ndarray | None:
    """Compute the flow each particle carries, in m3/s.

    The flow comes from the cell where the water of the particle entered. The flow of a cell is
    shared by the particles that entered there, so a cell crossed by many paths counts once.

    Parameters
    ----------
    run : Run
        Run whose flow per cell is read.
    cells : np.ndarray
        Cell where the water of each particle entered, -1 outside the mesh, which carries nothing,
        from `grid.locate`.

    Returns
    -------
    np.ndarray | None
        Flow of each particle, in m3/s, None when the run keeps no recharge per cell.
    """
    per_cell = _entering_flux_per_cell(run)
    if per_cell is None:
        return None
    inside = cells >= 0
    entered = np.bincount(cells[inside], minlength=per_cell.size)
    flux = np.zeros(cells.size)
    flux[inside] = per_cell[cells[inside]] / entered[cells[inside]]
    return flux


def _budget_recharge_flow(run: Run) -> float:
    """Compute the recharge flow of the domain from the table `budgets`, in m3/s.

    The domain rows are used, each period weighted by its length. The result is 0 when the table
    holds no recharge.

    Parameters
    ----------
    run : Run
        Run whose table `budgets` is read.

    Returns
    -------
    float
        Recharge flow, in m3/s.
    """
    try:
        budgets = run.table("budgets")
    except NotFoundError:
        return 0.0
    rows = budgets[budgets["term"] == "budget_recharge"]
    if "domain" in set(rows["zone_id"]):
        rows = rows[rows["zone_id"] == "domain"]
    if not len(rows):
        return 0.0
    per_step = rows.groupby("timestep")["flux_in"].sum()
    steps = per_step.index.to_numpy(dtype=int)
    lengths = _period_lengths(run)
    if steps.min() < 0 or steps.max() >= len(lengths):
        return 0.0
    return float((per_step.to_numpy() * lengths[steps]).sum() / lengths[steps].sum())


def _turnover_s(run: Run, label: str) -> tuple[float, str]:
    """Compute the mean of the exponential law of Haitjema (1995), in s.

    The pore volume is the sum over the cells and the layers of the porosity times the saturated
    volume at the last period, the porosity being the one of the transport section or, cell by cell
    and layer by layer, the specific yield the transport tracked with. The flow is the one entering
    the aquifer over the same active cells (`_entering_flux_per_cell`), or the domain recharge of
    `budgets` when the run keeps no field. The law alone is dropped when the run keeps neither, not
    the whole figure.

    Parameters
    ----------
    run : Run
        Run whose fields and configuration are read.
    label : str
        Name of the transport, from `figures.particles._label_of`.

    Returns
    -------
    turnover : float
        Mean of the law, in s, NaN when unknown.
    why : str
        Reason why the mean is unknown, empty when it is known.
    """
    section = (run.config().get("transport") or {}).get(label) or {}
    porosity = section.get("porosity")
    active = run.field("cell_activity").values > 0
    column = active.any(axis=0)
    saturated = saturated_thickness(run)
    area = run.field("cell_area").values
    if porosity is not None:
        pore = float(porosity) * float((saturated * area * column).sum())
    else:
        try:
            sy = run.field("specific_yield").values
        except NotFoundError:
            return float("nan"), "the run keeps no porosity, so no exponential law"
        pore = float((np.where(active, sy, 0.0) * saturated * area * column).sum())
    per_cell = _entering_flux_per_cell(run)
    if per_cell is not None:
        flow = float(per_cell[column].sum())
    else:
        flow = _budget_recharge_flow(run)
    if not flow > 0.0:
        return float("nan"), "no recharge in the run, so no exponential law"
    return pore / flow, ""


def _weights(run: Run, one: pd.DataFrame) -> np.ndarray:
    """`particle_flux` of each particle, m3/s, 1 when the run has no recharge at all.

    Parameters
    ----------
    run : Run
        Run whose flow per cell is read.
    one : pd.DataFrame
        Particles with their entry point `xw`, `yw`, from `figures.particles._per_particle`.

    Returns
    -------
    np.ndarray
        Weight of each particle, its flow in m3/s, or 1 when the run has no recharge at all.
    """
    flux = particle_flux(run, locate(run.grid(), one[["xw", "yw"]].to_numpy()))
    if flux is None or not flux.sum() > 0.0:
        return np.ones(len(one))  # no recharge anywhere: every particle weighs the same
    return flux


def residence_times_table(run: Run, transport: Transport = None) -> pd.DataFrame:
    """The residence times of the particles of a run, one row per particle, in SI.

    `travel_time` is the time from the release to the last record, s, NaN for a particle that never
    moved. `weight` is the flow the particle carries (`particle_flux`), m3/s, 1 when the run has no
    recharge. `still_in_aquifer` tells a particle stopped at the end of the tracking, and
    `status_unknown` one whose solver wrote no status. In `attrs`: `mean_s` and `median_s`, the
    weighted mean and median of the particles that left the aquifer, s, `turnover_s` (Haitjema 1995)
    with its reason when unknown, `transport` and `backward`.

    Parameters
    ----------
    run : Run
        Run with tracked particles.
    transport : Transport, optional
        Name of the transport to read, None for the only one of the run.

    Returns
    -------
    pd.DataFrame
        One row per particle with `travel_time` (s), `weight`, `still_in_aquifer` and
        `status_unknown`, and the statistics in `attrs`.
    """
    label = _label_of(run, transport)
    backward = tracked_backward(run, label)
    one = _per_particle(_tracks(run, label), backward)
    one["travel_time"] = one["travel_time"].where(one["travel_time"] > 0)
    one["weight"] = _weights(run, one)
    one["still_in_aquifer"] = one["status"].eq(STILL_IN_AQUIFER).fillna(False)
    one["status_unknown"] = one["status"].isna()
    left = one[~one["still_in_aquifer"] & one["travel_time"].notna()]
    times, weights = left["travel_time"].to_numpy(), left["weight"].to_numpy()
    if len(left) >= 2 and weights.sum() > 0.0:
        order = np.argsort(times)
        mean_s = float(np.average(times, weights=weights))
        median_s = float(times[order][np.cumsum(weights[order]) >= weights.sum() / 2.0][0])
    else:
        mean_s = median_s = float("nan")
    turnover, why = _turnover_s(run, label)
    out = one.reset_index()
    out.attrs = {
        "mean_s": mean_s,
        "median_s": median_s,
        "turnover_s": turnover,
        "turnover_why": why,
        "transport": label,
        "backward": backward,
    }
    return out


def travel_time_table(
    run: Run, transport: Transport = None, *, min_release_cells: MinReleaseCells = 4
) -> pd.DataFrame:
    """The time the water released in each cell takes to leave the aquifer, one row per cell, s.

    The travel time of the particle released in the cell (the mean when there are several),
    interpolated linearly between the release cells; NaN outside the active cells and where the
    particle is still in the aquifer at the end of the tracking (`still_in_aquifer` there). With a
    backward tracking the map gives the age of the water at the cell. In `attrs`: `transport`,
    `backward` and `still_cells`, the number of cells whose particle is still in the aquifer.

    Parameters
    ----------
    run : Run
        Run with tracked particles.
    transport : Transport, optional
        Name of the transport to read, None for the only one of the run.
    min_release_cells : MinReleaseCells, optional
        Fewest release cells that let the travel time of the other cells be interpolated.

    Returns
    -------
    pd.DataFrame
        Columns `cell`, `travel_time` (s) and `still_in_aquifer`, one row per cell of the grid.
    """
    from scipy.interpolate import griddata
    from scipy.spatial import QhullError

    label = _label_of(run, transport)
    backward = tracked_backward(run, label)
    grid = run.grid()
    one = _per_particle(_tracks(run, label), backward)
    active = (run.field("cell_activity").values > 0).any(axis=0)
    moved = one[one["travel_time"] > 0]
    still = moved["status"].eq(STILL_IN_AQUIFER).fillna(False).to_numpy()
    field = np.full(grid.n_cells, np.nan)
    flag = np.zeros(grid.n_cells, bool)
    if len(moved):
        cells = locate(grid, moved[["x0", "y0"]].to_numpy())
        inside = cells >= 0
        flag[cells[inside]] = still[inside] & active[cells[inside]]
        gone = moved[~still]
        if len(gone):
            cells = locate(grid, gone[["x0", "y0"]].to_numpy())
            inside = cells >= 0
            times = gone["travel_time"].to_numpy()[inside]
            sums = np.bincount(cells[inside], weights=times, minlength=grid.n_cells)
            counts = np.bincount(cells[inside], minlength=grid.n_cells)
            held = (counts > 0) & active
            field[held] = sums[held] / counts[held]
            fill = active & ~held
            if min_release_cells <= int(held.sum()) and fill.any():
                try:
                    field[fill] = griddata(
                        grid.centres[held], field[held], grid.centres[fill], method="linear"
                    )
                except QhullError:
                    pass  # the release cells on one line have no triangle to interpolate in
    field[flag] = np.nan
    out = pd.DataFrame(
        {
            "cell": np.arange(grid.n_cells),
            "travel_time": field,
            "still_in_aquifer": flag,
        }
    )
    out.attrs = {"transport": label, "backward": backward, "still_cells": int(flag.sum())}
    return out


# -- the figures ------------------------------------------------------------------------------


def _thin(count: int, rng: np.random.Generator, most: int) -> np.ndarray:
    """The indices kept among `count` paths: all of them, or a seeded draw of at most `most`.

    Parameters
    ----------
    count : int
        Number of paths. Set in `figures.particles.particle_tracks`.
    rng : np.random.Generator
        Seeded random generator of the draw. Set in `figures.particles.particle_tracks`.
    most : int
        Largest number of paths kept.

    Returns
    -------
    np.ndarray
        Sorted indices of the paths kept, all of them when `count` is at most `most`.
    """
    if count <= most:
        return np.arange(count)
    return np.sort(rng.choice(count, most, replace=False))


def particle_tracks(
    run: Run,
    *,
    variable: Variable = None,
    time: Time = "last",
    overlays: Overlays = PATH_OVERLAYS,
    limits: Limits = None,
    scale: PathScale = None,
    transport: Transport = None,
    ends: Annotated[
        bool, "mark where the water of each path enters and leaves the aquifer"
    ] = False,
    max_paths: Annotated[
        int,
        "most paths drawn in the catchment, and most outside it; beyond, a seeded draw keeps some",
        expert(ge=1),
    ] = 350,
    clip_percentile: Annotated[
        float,
        "percentile of the travel times where the colour scale of the paths stops, when limits is unset",
        expert(gt=0.0, le=100.0, unit="%"),
    ] = 99.0,
    seed: Annotated[
        int,
        "seed of the draw that thins the paths: the same seed always draws the same ones",
        dev(ge=0),
    ] = 0,
    width: theme.Width = "single",
    style: theme.Look = theme.Style(),
) -> Figure:
    """The paths of the particles, coloured by the age of the water along each path.

    The paths released in the catchment are coloured by the age, the others are light grey. With
    `ends`, a dot marks where the water enters the aquifer and a cross where it leaves. With `variable`
    the paths are drawn in one colour over that field at `time`, and `limits` and `scale` set its
    colours. Beyond `max_paths` paths of a kind, a seeded draw keeps some and the title says how many
    of how many are drawn.

    Parameters
    ----------
    run : Run
        Run with tracked particles.
    variable : Variable, optional
        Field drawn under the paths, by its name in FIELDS, None for the paths alone.
    time : Time, optional
        Date of the backdrop, "first" or "last".
    overlays : Overlays, optional
        What is drawn over the map, beside the paths, such as the outline and the streams.
    limits : Limits, optional
        Ends of the colour scale, of the field when `variable` is set, else of the age of the water
        in years. None picks them from the values.
    scale : PathScale, optional
        Scale of the path colours, or of the field colours when `variable` is set. None is linear
        for the paths and the usual scale of the field.
    transport : Transport, optional
        Name of the transport to draw, None for the only one of the run.
    ends : bool, optional
        True marks where the water of each path enters and leaves the aquifer.
    max_paths : int, optional
        Most paths drawn in the catchment, and most outside it, beyond which a seeded draw keeps
        some.
    clip_percentile : float, optional
        Percentile of the travel times, in %, where the colour scale of the paths stops when
        `limits` is None.
    seed : int, optional
        Seed of the draw that thins the paths, the same seed always draws the same ones.
    width : theme.Width, optional
        Width on the page, 85, 120 or 180 mm.
    style : theme.Look, optional
        Look shared by every figure, from `[figures.style]`.

    Returns
    -------
    Figure
        Map of the paths.

    Raises
    ------
    DisplayError
        When no particle moved, or when the transport cannot be read.
    """
    label = _label_of(run, transport)
    backward = tracked_backward(run, label)
    tracks = _tracks(run, label)
    one = _per_particle(tracks, backward)
    moved = one[one["travel_time"] > 0]
    never = int(len(one) - len(moved))
    if not len(moved):
        raise DisplayError(f"no particle of {label!r} moved, no path to draw", code="E700")
    by_particle = {
        p: g[["x", "y", "time"]].to_numpy(float) for p, g in tracks.groupby("particle", sort=True)
    }
    paths = [by_particle[p] for p in moved.index]
    period = run.period(time)
    back = backdrop_at(run, overlays, period)
    fig, axes = theme.new_figure(width, 1.0, style=style)
    ax = axes[0, 0]
    age_how = replace(SHOWN["duration"], label="Age of the water")

    def pieces(which: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Cut the paths into segments with the age of the water on each.

        Parameters
        ----------
        which : np.ndarray
            Positions of the paths to cut, among the particles that moved. Set in
            `figures.particles.particle_tracks`.

        Returns
        -------
        segments : np.ndarray
            End points (x, y) of each segment, (segments, 2, 2).
        ages : np.ndarray
            Age of the water at the end of each segment, in years.
        """
        segments, ages = [], []
        for i in which:
            path = paths[i]
            elapsed = np.abs(path[:, 2] - path[0, 2]) * age_how.factor
            age = moved["travel_time"].iloc[i] * age_how.factor - elapsed if backward else elapsed
            segments.append(np.stack([path[:-1, :2], path[1:, :2]], axis=1))
            ages.append(age[1:])
        return np.concatenate(segments), np.concatenate(ages)

    catchment = zone_cells(run)
    cells = locate(run.grid(), moved[["x0", "y0"]].to_numpy())
    inside = np.zeros(len(moved), bool)
    known = cells >= 0
    inside[known] = catchment[cells[known]]
    if not inside.any():
        inside[:] = True  # no particle released in the catchment: every path is coloured
    rng = np.random.default_rng(seed)
    in_all, out_all = np.flatnonzero(inside), np.flatnonzero(~inside)
    in_kept = in_all[_thin(len(in_all), rng, max_paths)]
    out_kept = out_all[_thin(len(out_all), rng, max_paths)]
    drawn = np.concatenate([in_kept, out_kept])

    if variable is None:
        (x0, y0), (x1, y1) = (
            back.grid.vertices[:, :2].min(axis=0),
            back.grid.vertices[:, :2].max(axis=0),
        )
        ax.set_xlim(x0, x1)
        ax.set_ylim(y0, y1)
        theme.map_frame(ax)
    else:
        how = shown(variable)
        values = cell_values(run, variable, period)
        norm, extend = norm_of(
            values[back.active], how, limits, how.log if scale is None else scale == "log"
        )
        theme.colour_bar(ax, draw_cells(ax, back, values, how, norm), how.title, extend=extend)
    overlay(ax, back, overlays)

    segments, ages = pieces(in_kept)
    order = np.argsort(-ages)  # old water first, so the young segments stay visible over it
    if variable is None:
        oldest = moved["travel_time"].to_numpy()[in_kept] * age_how.factor
        if limits is None and scale != "log":
            high = float(np.percentile(oldest, clip_percentile))
            limits = (0.0, high if high > 0.0 else 1.0)
        norm, extend = norm_of(ages, age_how, limits, scale == "log")
        lines = LineCollection(
            segments[order],
            array=ages[order],
            cmap=colour_map(age_how.colours, style.ramps),
            norm=norm,
            linewidths=0.8,
            capstyle="round",
            zorder=6,
        )
        ax.add_collection(lines)
        theme.colour_bar(ax, lines, age_how.title, extend=extend)
        left_title = "Age of the water along the paths"
    else:
        ax.add_collection(
            LineCollection(
                segments, color=style.colours.pathline, linewidths=0.5, alpha=0.8, zorder=6
            )
        )
        left_title = shown(variable).title
    if len(out_kept) and variable is None:
        outside, _ = pieces(out_kept)
        ax.add_collection(
            LineCollection(
                outside,
                color=style.series_colours[-1],  # light grey by default, the last series colour
                linewidths=0.5,
                alpha=0.7,
                zorder=5,
                label="outside the catchment",
            )
        )
    right = f"{len(drawn)} of {len(one)} drawn"
    if never:
        right += f"\n{never} never moved"
    theme.title(ax, age_how.label if variable is None else left_title, right)
    if ends:
        for marker, record, colour, text in (
            ("o", -1 if backward else 0, theme.colours(3, style)[2], "enters"),
            ("X", 0 if backward else -1, style.colours.outlet, "leaves"),
        ):
            x, y = np.asarray([paths[i][record, :2] for i in drawn]).T
            ax.plot(x, y, marker, ms=2, color=colour, mec="none", ls="none", label=text, zorder=12)
    if ax.get_legend_handles_labels()[1]:
        theme.legend(ax, loc="upper left", bbox_to_anchor=(0.0, -0.02), frameon=False)
    theme.signed(fig, run)
    theme.fit_the_map(fig)
    return fig


def travel_time(
    run: Run,
    *,
    transport: Transport = None,
    time: Time = "last",
    overlays: Overlays = TRAVEL_OVERLAYS,
    limits: Limits = None,
    scale: Scale = "log",
    colour_percentiles: Annotated[
        tuple[Percent, Percent],
        "percentiles of the values that the colour scale spans, when limits is unset",
        expert(unit="%"),
    ] = (2.0, 98.0),
    min_release_cells: MinReleaseCells = 4,
    width: theme.Width = "single",
    style: theme.Look = theme.Style(),
) -> Figure:
    """A map of the time the water released in each cell takes to leave the aquifer, in years, log scale.

    With a backward tracking the map gives the age of the water at the cell, and the title says so. A
    cell whose particle is still in the aquifer at the end of the tracking is counted in the title
    and left blank.

    Parameters
    ----------
    run : Run
        Run with tracked particles.
    transport : Transport, optional
        Name of the transport to draw, None for the only one of the run.
    time : Time, optional
        Date of the backdrop, "first" or "last".
    overlays : Overlays, optional
        What is drawn over the map, such as the outline and the streams.
    limits : Limits, optional
        Ends of the colour scale, in years, None for `colour_percentiles` of the times.
    scale : Scale, optional
        Scale of the map colours.
    colour_percentiles : tuple[Percent, Percent], optional
        Percentiles of the values, in %, that the colour scale spans when `limits` is None.
    min_release_cells : MinReleaseCells, optional
        Fewest release cells that let the travel time of the other cells be interpolated.
    width : theme.Width, optional
        Width on the page, 85, 120 or 180 mm.
    style : theme.Look, optional
        Look shared by every figure, from `[figures.style]`.

    Returns
    -------
    Figure
        Map of the travel time, or of the age of the water with a backward tracking.

    Raises
    ------
    DisplayError
        When no particle moved, or when the transport cannot be read.
    """
    table = travel_time_table(run, transport, min_release_cells=min_release_cells)
    label, backward = table.attrs["transport"], table.attrs["backward"]
    seconds = table["travel_time"].to_numpy()
    if not np.isfinite(seconds).any():
        raise DisplayError(f"no particle of {label!r} moved, no travel time to map", code="E700")
    how = replace(
        SHOWN["duration"],
        label="Age of the water" if backward else "Travel time to the exit",
    )
    values = in_shown_unit(seconds, how, run.grid().area)
    back = backdrop_at(run, overlays, run.period(time))
    held = values[back.active]
    held = held[np.isfinite(held) & (held > 0)]
    if limits is None:
        limits = tuple(float(np.percentile(held, p)) for p in colour_percentiles)
    norm, extend = norm_of(values[back.active], how, limits, scale == "log")
    fig, axes = theme.new_figure(width, 1.0, style=style)
    ax = axes[0, 0]
    drawn = draw_cells(ax, back, values, how, norm)
    overlay(ax, back, overlays)
    still = table.attrs["still_cells"]
    left = how.label if not still else f"{how.label}\n{still} cells still in the aquifer at the end"
    theme.title(ax, left, label if not still else "")
    theme.colour_bar(ax, drawn, how.title, extend=extend)
    theme.signed(fig, run)
    theme.fit_the_map(fig)
    return fig


def residence_times(
    run: Run,
    *,
    transport: Transport = None,
    width: theme.Width = "single",
    style: theme.Look = theme.Style(),
) -> Figure:
    """The distribution of the residence times of the particles, against the exponential law.

    The step is the share of the carried flux still in the aquifer after each time, on a log axis.
    The dashed line is the exponential law of Haitjema (1995), whose mean is the pore volume over
    the flow entering the aquifer, drawn only when the run keeps both, with a note that says why
    when it does not. The vertical lines are the weighted mean and median. A particle still in the aquifer at the
    end of the tracking is counted apart, in a note, and one whose solver wrote no status is said
    unknown.

    Parameters
    ----------
    run : Run
        Run with tracked particles.
    transport : Transport, optional
        Name of the transport to draw, None for the only one of the run.
    width : theme.Width, optional
        Width on the page, 85, 120 or 180 mm.
    style : theme.Look, optional
        Look shared by every figure, from `[figures.style]`.

    Returns
    -------
    Figure
        Distribution of the residence times against the exponential law.

    Raises
    ------
    DisplayError
        When fewer than two particles left the aquifer, or when the transport cannot be read.
    """
    table = residence_times_table(run, transport)
    label, how = table.attrs["transport"], SHOWN["duration"]
    backward = table.attrs["backward"]
    left = table[~table["still_in_aquifer"] & table["travel_time"].notna()]
    if len(left) < 2:
        raise DisplayError(
            f"fewer than two particles of {label!r} left the aquifer, no distribution", code="E700"
        )
    years = left["travel_time"].to_numpy() * how.factor
    weights = left["weight"].to_numpy()
    order = np.argsort(years)
    years, weights = years[order], weights[order]
    total = weights.sum()
    fig, axes = theme.new_figure(width, 0.75, style=style)
    ax = axes[0, 0]
    ax.step(
        np.r_[0.0, years],
        np.r_[1.0, 1.0 - np.cumsum(weights) / total],
        where="post",
        color=style.colours.simulated,
        lw=style.data_line_width,
        label=f"particles (n = {len(left)})",
    )
    turnover = table.attrs["turnover_s"] * how.factor
    if np.isfinite(turnover) and turnover > 0.0:
        grid = np.linspace(0.0, years.max(), 200)
        ax.plot(
            grid,
            np.exp(-grid / turnover),
            "--",
            color=style.colours.other,
            lw=style.data_line_width,
            label=f"exponential {turnover:.3g} yr",
        )
    else:
        theme.note(ax, table.attrs["turnover_why"], x=0.02, y=0.98)
    for value, name, dashes in (
        (table.attrs["mean_s"] * how.factor, "mean", "-"),
        (table.attrs["median_s"] * how.factor, "median", ":"),
    ):
        ax.axvline(
            value,
            color=style.colours.reference,
            ls=dashes,
            lw=style.data_line_width,
            label=f"{name} {value:.3g} yr",
        )
    shares = weights / total
    ax.set_yscale("log")
    ax.set_ylim(0.5 * shares[shares > 0.0].min(), 1.3)  # a positive floor, the log axis needs one
    ax.set_xlim(0.0, years.max() * 1.03)
    theme.dress(
        ax,
        xlabel=f"{'Age' if backward else 'Residence time'} of the water ({how.unit})",
        ylabel="Share of the flux still in the aquifer",
    )
    still, never = int(table["still_in_aquifer"].sum()), int(table["travel_time"].isna().sum())
    unknown = int(table["status_unknown"].sum())
    counted = f"{still} of {len(table)} still in the aquifer at the end, counted apart"
    if never:
        counted += f"\n{never} never moved"
    if unknown:
        counted += f"\nstatus unknown for {unknown}"
    theme.title(ax, "", counted)
    theme.legend(ax, loc="upper left", bbox_to_anchor=(0.0, -0.24), ncols=2, frameon=False)
    return theme.signed(fig, run)


FIGURES = {
    "particle_tracks": particle_tracks,
    "travel_time": travel_time,
    "residence_times": residence_times,
}
"""The figures of this family."""
