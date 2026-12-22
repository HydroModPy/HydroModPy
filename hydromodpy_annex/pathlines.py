"""The particle paths of a run: lines, endpoints, filters, flux weights, residence times.

A transport solver (MODPATH 6 behind MODFLOW-NWT, PRT behind MODFLOW 6) writes one row per
recorded position of every particle in the table `particle_tracks` of the run, with x, y,
z in m and the time in s from the release (`run.table`). This module turns those rows into
what a catchment study reads: one line per particle (`paths`), its two endpoints
(`endpoints`), the filters (`filter_paths`), the flux each path carries (`weights`) and the
residence time distribution the paths form (`residence_times`). Both transports land in the
same table, so every function serves both. Files are written by the caller,
`GeoDataFrame.to_file`, in the CRS of the mesh.

A path starts where its water enters the aquifer and exits where it leaves, whatever the
direction of the tracking: the records of a backward tracking are read from the last to the first.

The weight of a path is the flux it carries, `hydromodpy.figures.particles.particle_flux`, the same
as in the figure `residence_times`: the recharge of its start cell less what that cell gives back to
the surface, in m3/s, shared by the paths that start there.

The residence time of a path is its travel time, the last recorded time minus the first one.
Weighted by the flux each path carries, the travel times form the residence time
distribution (RTD) of the aquifer. A well-mixed store of pore volume V = n * (saturated
volume) crossed by a flux Q holds the exponential RTD of mean tau = V / Q, so the weighted
mean of the particle times is the water balance of the run read the other way round:
tau = porosity * volume / flux.

Reference: Goode (1996), MODPATH particle tracking (USGS); PRT of MODFLOW 6; the exponential
RTD of a well-mixed store, e.g. Zheng and Bennett (2002), Applied contaminant transport
modeling, Wiley.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import numpy as np

from hydromodpy.errors import NotFoundError, UsageError
from hydromodpy.figures.particles import STILL_IN_AQUIFER, particle_flux, tracked_backward
from hydromodpy.grid import locate
from hydromodpy.solvers.transport import tracks_of

if TYPE_CHECKING:
    import geopandas as gpd
    import pandas as pd

    from hydromodpy.runs.run import Run

SECONDS_PER_YEAR = 365.25 * 86400.0
"""A year of 365.25 days, the year of the residence times in years."""


@dataclass(frozen=True)
class PathFilters:
    """The choices of a filter of the paths, all off or at zero by default.

    `min_time_s` drops the paths whose travel time is not above it, so 0.0 drops the
    zero-time ones (a particle released in a held cell). `seepage_exit` keeps only the paths
    whose exit cell is a seepage cell of the last period. `drop_same_cell` drops the paths
    that end in the cell they started in. `min_share` drops the paths whose share of the
    total weight is below it. `n_random` keeps a random subset of that many paths, drawn
    with `seed`.
    """

    min_time_s: float = 0.0
    seepage_exit: bool = False
    drop_same_cell: bool = False
    min_share: float = 0.0
    n_random: int | None = None
    seed: int = 0


@dataclass(frozen=True)
class ResidenceTimes:
    """The weighted residence times of a set of paths.

    `mean_s` is the weighted mean of the travel times, tau in s. `quantile_s` maps each
    asked probability to its weighted quantile, in s. `bin_centre` and `density` are the
    weighted density of the travel times scaled by tau, in log-spaced bins between the
    1 % and 99 % quantiles of t / tau: `density` integrates to 1 over `bin_centre`.
    """

    mean_s: float
    quantile_s: dict[float, float]
    bin_centre: np.ndarray  # t / tau at the centre of each bin
    density: np.ndarray  # 1 / (t / tau) in each bin


def _tracks_of_run(run: Run, transport: str | None):
    """The `particle_tracks` table of the run and its tracks, one row per particle."""
    frame = run.table("particle_tracks")
    if transport is not None:
        frame = frame[frame["transport"] == transport]
    if frame.empty:
        names = ", ".join(sorted(run.table("particle_tracks")["transport"].unique())) or "none"
        raise NotFoundError(
            f"no particle track{'' if transport is None else f' of {transport!r}'} in "
            f"{run.name}, it holds {names}",
            code="E002",
        )
    names = sorted(frame["transport"].unique())
    if len(names) > 1:  # each transport counts its particles from 0
        raise UsageError(
            f"{run.name} holds the tracks of {', '.join(names)}, name one with transport=",
            code="E001",
        )
    frame = frame.sort_values(["particle", "step"])
    columns = {
        name: frame[name].to_numpy(dtype=float, na_value=np.nan)
        for name in ("x", "y", "z", "time", "status", "reason")
    }
    return frame, tracks_of(frame["particle"].to_numpy(), columns)


def _first_last(tracks) -> tuple[np.ndarray, np.ndarray]:
    """The first and last recorded position of each particle, NaN padding excluded."""
    finite = np.isfinite(tracks.x)
    first = np.argmax(finite, axis=1)
    last = tracks.x.shape[1] - 1 - np.argmax(finite[:, ::-1], axis=1)
    return first, last


def _water_ends(run: Run, frame, tracks) -> tuple[np.ndarray, np.ndarray]:
    """The record of each particle where its water enters the aquifer, and the one where it leaves."""
    first, last = _first_last(tracks)
    if tracked_backward(run, frame["transport"].iloc[0]):
        return last, first
    return first, last


def paths(run: Run, transport: str | None = None) -> gpd.GeoDataFrame:
    """One line per particle of the run: its track as a LineString, with the start and exit.

    The start is where the water enters the aquifer and the exit where it leaves; the line keeps
    the order of the tracking.

    Columns: `particle`, `transport`, `start_x`, `start_y`, `exit_x`, `exit_y` in m,
    `start_cell` and `exit_cell` (the cell of each endpoint, -1 outside the mesh),
    `time_s` (the travel time between the two, s), `status` and `reason` (the solver
    codes of the last record of the tracking), and the line as geometry. The CRS is the one of the mesh.
    """
    import geopandas as gpd
    from shapely.geometry import LineString, Point

    frame, tracks = _tracks_of_run(run, transport)
    grid = run.grid()
    first, last = _first_last(tracks)
    enter, leave = _water_ends(run, frame, tracks)
    rows = np.arange(tracks.x.shape[0])
    finite = np.isfinite(tracks.x)
    lines = []
    for i in rows:
        xy = np.column_stack([tracks.x[i, finite[i]], tracks.y[i, finite[i]]])
        lines.append(LineString(xy) if len(xy) > 1 else Point(xy[0]))
    start_xy = np.column_stack([tracks.x[rows, enter], tracks.y[rows, enter]])
    exit_xy = np.column_stack([tracks.x[rows, leave], tracks.y[rows, leave]])
    return gpd.GeoDataFrame(
        {
            "particle": np.unique(frame["particle"]),
            "transport": frame.groupby("particle")["transport"].first().to_numpy(),
            "start_x": start_xy[:, 0],
            "start_y": start_xy[:, 1],
            "exit_x": exit_xy[:, 0],
            "exit_y": exit_xy[:, 1],
            "start_cell": locate(grid, start_xy),
            "exit_cell": locate(grid, exit_xy),
            "time_s": tracks.time[rows, last] - tracks.time[rows, first],
            "status": tracks.status[rows, last] if tracks.status is not None else np.nan,
            "reason": tracks.reason[rows, last] if tracks.reason is not None else np.nan,
        },
        geometry=lines,
        crs=grid.crs,
    )


def endpoints(
    run: Run, at: Literal["start", "end"] = "end", transport: str | None = None
) -> gpd.GeoDataFrame:
    """One point per particle, where its water enters the aquifer (`at="start"`) or leaves it
    (`at="end"`).

    Columns: `particle`, `cell` (the cell of the point, -1 outside the mesh), `time_s` (the
    recorded time of the point, s), `status`, `reason`, and the point as geometry.
    """
    import geopandas as gpd
    from shapely.geometry import Point

    frame, tracks = _tracks_of_run(run, transport)
    grid = run.grid()
    enter, leave = _water_ends(run, frame, tracks)
    rows = np.arange(tracks.x.shape[0])
    at_row = enter if at == "start" else leave
    xy = np.column_stack([tracks.x[rows, at_row], tracks.y[rows, at_row]])
    return gpd.GeoDataFrame(
        {
            "particle": np.unique(frame["particle"]),
            "cell": locate(grid, xy),
            "time_s": tracks.time[rows, at_row],
            "status": tracks.status[rows, at_row] if tracks.status is not None else np.nan,
            "reason": tracks.reason[rows, at_row] if tracks.reason is not None else np.nan,
        },
        geometry=[Point(p) for p in xy],
        crs=grid.crs,
    )


def weights(run: Run, frame: gpd.GeoDataFrame | None = None) -> pd.Series:
    """The flux each path carries, in m3/s, one value per particle of `frame`.

    It is `particle_flux` of the start cell: the recharge of the cell less what its drain or its
    seepage face gives back, shared by the paths of `frame` that start there.
    """
    import pandas as pd

    frame = paths(run) if frame is None else frame
    flux = particle_flux(run, frame["start_cell"].to_numpy(dtype=np.int64))
    if flux is None:
        raise NotFoundError(
            f"{run.name} keeps no budget_recharge, the flux of its paths is unknown: keep the "
            "field, or give residence_times your own weights",
            code="E002",
        )
    return pd.Series(flux, index=frame["particle"].to_numpy(), name="flux_m3_s")


def filter_paths(
    run: Run, frame: gpd.GeoDataFrame | None = None, filters: PathFilters = PathFilters()
) -> gpd.GeoDataFrame:
    """The paths of `frame` (all of them when None) that pass every choice of `filters`."""
    frame = paths(run) if frame is None else frame
    keep = np.ones(len(frame), dtype=bool)
    keep &= frame["time_s"].to_numpy(dtype=float) > filters.min_time_s
    if filters.drop_same_cell:
        keep &= frame["start_cell"].to_numpy() != frame["exit_cell"].to_numpy()
    if filters.seepage_exit:
        seepage = run.field("seepage_mask").isel(time=-1).values
        exit_cell = frame["exit_cell"].to_numpy(dtype=np.int64)
        keep &= np.where(exit_cell >= 0, seepage[exit_cell.clip(0)] == 1.0, False)
    if filters.min_share > 0.0:
        share = weights(run, frame)
        share = share / share.sum()
        keep &= share.to_numpy() >= filters.min_share
    if filters.n_random is not None:
        ids = frame["particle"].to_numpy()[keep]
        drawn = np.random.default_rng(filters.seed).choice(
            ids, size=min(filters.n_random, ids.size), replace=False
        )
        keep &= np.isin(frame["particle"].to_numpy(), drawn)
    return frame[keep].reset_index(drop=True)


def residence_times(
    run: Run,
    frame: gpd.GeoDataFrame | None = None,
    w: pd.Series | None = None,
    quantiles: tuple[float, ...] = (0.1, 0.25, 0.5, 0.75, 0.9),
) -> ResidenceTimes:
    """The weighted residence time distribution of the paths, in s.

    `frame` defaults to every path of the run and `w` to their weights (`weights`), read by the
    number of the particle, so the travel times are weighted by the flux each path carries. Paths of
    zero travel time are left out, they carry no residence time, and so are the ones stopped while
    still in the aquifer (`status` 10), whose residence time is not known. The density is the weighted histogram of
    t / tau on log-spaced bins between the 1 % and 99 % quantiles of t / tau, with
    nbin = 2 n^(2/5) bins (n the number of paths), and its bin centres are the geometric
    means of the bin edges, the centres of log bins.
    """
    frame = paths(run) if frame is None else frame
    w = weights(run, frame) if w is None else w
    times = frame["time_s"].to_numpy(dtype=float)
    missing = ~frame["particle"].isin(w.index)
    if missing.any():
        raise UsageError(
            f"no weight for the particle {frame['particle'][missing].iloc[0]}, give the weights of "
            "the paths of `frame`",
            code="E001",
        )
    w = w.loc[frame["particle"]].to_numpy(dtype=float)
    known = (times > 0.0) & (frame["status"].to_numpy(dtype=float) != STILL_IN_AQUIFER)
    times, w = times[known], w[known]
    if not w.sum() > 0.0:
        raise NotFoundError(
            f"no path of {run.name} carries water for some time, there is no residence time",
            code="E002",
        )
    tau = float(np.sum(w * times) / np.sum(w))
    scaled = times / tau
    order = np.argsort(scaled, kind="stable")
    cumulative = np.cumsum(w[order])
    asked = {
        float(p): scaled[order][np.searchsorted(cumulative, float(p) * cumulative[-1])]
        for p in quantiles
    }
    low, high = np.quantile(scaled, 0.01), np.quantile(scaled, 0.99)
    nbin = max(2, int(2.0 * scaled.size**0.4))
    edges = np.logspace(np.log10(low), np.log10(high), nbin)
    density, edges = np.histogram(scaled, bins=edges, density=True, weights=w)
    return ResidenceTimes(
        mean_s=tau,
        quantile_s={p: float(v) * tau for p, v in asked.items()},
        bin_centre=np.sqrt(edges[:-1] * edges[1:]),
        density=density,
    )
