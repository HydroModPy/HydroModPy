"""Particle tracking by MODFLOW 6 (PRT), forward, in the flow it follows.

PRT advects point particles in the velocity field of a solved GWF model: each face of the
mesh carries the specific discharge q (m/s, the Darcy velocity) of the flow, and a particle
moves at the pore velocity v = q / n, with n the porosity of the MIP package. The flow and
the tracking run in one simulation coupled by a GWF6-PRT6 exchange, so the particles see
every time step of the flow, the ones cut by the adaptive time step too.

Inside a cell, PRT follows the generalized Pollock method: on a quadrilateral cell with a
linear head field, the exit face and the exit time have a closed form (Pollock, 1988), and
PRT extends it to the polygons of a DISV mesh by solving the exit time on each face, with an
iteration bounded by `exit_solve_tolerance`. The path is therefore piecewise made of segments
that cross whole cells, recorded at each time step, at the user times and at the events.

At the water table the vertical face flows carry the particle up or down inside the top
cell. A cell whose head is below its bottom is dry and holds no water to follow, and
`dry_tracking_method` says what happens to a particle there: `drop` lets it fall to the water
table and go on, `stop` ends its track, `stay` keeps it in place until the cell is wet again. A
particle leaves from the top active layer. Where that layer is dry, `drop` brings it to the
water and the two others keep it at its release point.

The recharge enters by the top face of its cell, and the drains and the evaporation leave by it,
so a particle that rises to a seepage face ends there. A well, a river reach or a lake takes its
water inside the cell. When it takes less than the cell receives it is a weak sink, and PRT lets
the particle through.

The track file holds one row per recorded position, with two codes of the solver. `ireason`
says why the row was written: 0 the release, 1 the entry in another cell, 2 the end of a time
step, 3 the end of the track, 5 a time of `track_times`. `istatus` is 1 while the particle
moves; above 1 it says how the track ended: 2 at a face of the boundary, 3 in a weak sink, 5 in
a cell that no water leaves by a face (a fixed head, a drain that takes all), 7 in an inactive
cell, 8 never released, 10 at the stop time or at the end of the run.
The tracks are stored in seconds from the start of the run, positions in the CRS of the mesh,
one row per particle, NaN after the last record of a particle.

A release point is one cell of the mesh: the particle starts at the cell centre, in its top
active layer, at `local_z` of the water column. The zones name which cells: `domain` takes
every active cell, the `nonriver` ones take them minus the river cells, `upstream` takes the
cells whose ground is in the top quantile of the active cells, `outlet` the lowest quantile
of the river cells (or of all the cells without rivers), `river` the river cells, and `custom`
the cells `cells` lists.

`max_particles` keeps a spread of the zone, not the first cells: the kept cells are the ones
that are the farthest apart, picked one per round (a farthest-point walk on the cell centres).

The times of [transport.<label>] with solver = "modflow6_prt" are texts with their unit
("30 days"), in s once read.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import numpy as np
from pydantic import model_validator

from hydromodpy.call import Call
from hydromodpy.errors import SolverError
from hydromodpy.model import Model
from hydromodpy.model.boundaries import FixedHead
from hydromodpy.model.column import top_active_layer
from hydromodpy.model.streams import drain_cells_of
from hydromodpy.options import Options as OptionsBase
from hydromodpy.options import dev, expert, needs, needs_one, user
from hydromodpy.solvers import Sim, transport
from hydromodpy.solvers.modflow6 import coupled_transport, packages
from hydromodpy.solvers.transport import SECONDS_PER_DAY, Duration
from hydromodpy.time import lengths

KIND = "transport"
REQUIRES = (("flow", "modflow6"), ("field", "connection_flow"))
SUPPORTS = frozenset()
MESHES = frozenset({"regular", "triangle", "voronoi"})
COLUMN = None
MUTABLE = frozenset()
WRITES = ("particle_tracks",)
BINARIES = ("mf6", "libmf6")

TRANSPORT = "modflow6_prt"
"""The name of this transport in `TRANSPORTS` and in [transport]."""

PRT_TAG = "prt"
"""The tag of the work folder and of the PRT model name, after the one of the flow."""

TRACK_TIME_TOLERANCE_S = 1.0e-9 * SECONDS_PER_DAY
"""Two track times this close are the same one, s."""


class Options(OptionsBase):
    """[transport.<label>] with solver = "modflow6_prt": particles tracked forward, with the flow, by PRT."""

    solver: Literal["modflow6_prt"] = "modflow6_prt"
    release: Literal[
        "domain",
        "domain_nonriver",
        "upstream",
        "upstream_nonriver",
        "river",
        "outlet",
        "custom",
    ] = user("domain", description="The cells the particles leave from, one particle per cell.")
    upstream_top_quantile: float = user(
        0.90,
        ge=0.0,
        le=1.0,
        unit="-",
        description='Quantile of the ground elevations above which a cell is of the zone "upstream": '
        "0.9 takes the highest tenth of the cells.",
    )
    outlet_bottom_quantile: float = user(
        0.10,
        ge=0.0,
        le=1.0,
        unit="-",
        description="Quantile of the ground elevations of the river cells under which a cell is of "
        'the zone "outlet": 0.1 takes the lowest tenth of them.',
    )
    porosity: float | None = user(
        None,
        gt=0.0,
        le=1.0,
        unit="-",
        unset="the specific yield, with a warning",
        examples=[0.05],
        description="Effective porosity. A particle moves at the specific discharge over it, so "
        "the travel times are in proportion to it.",
    )
    local_z: float = user(
        0.5,
        ge=0.0,
        le=1.0,
        unit="-",
        description="Release height in the water of its cell: 0 at the bottom, 1 at the water table.",
    )
    cells: list[int] | None = user(
        None,
        min_length=1,
        unset="no cell",
        examples=[[120, 121]],
        description='The release cells of release = "custom", numbered from 0.',
    )
    max_particles: int | None = user(
        None,
        ge=1,
        unset="every cell of the zone",
        examples=[500],
        description="Most release cells kept, as far from each other as the zone allows.",
    )
    every: int | None = user(
        None,
        ge=1,
        unset="every cell of the zone",
        examples=[10],
        description="Keep one release cell out of this many.",
    )
    release_times: list[Duration] | None = user(
        None,
        min_length=1,
        unset="once, at the start of the run",
        examples=[["0 days", "30 days"]],
        description="Times of the releases, from the start of the run.",
    )
    track_times: list[Duration] | None = user(
        None,
        min_length=1,
        unset="the ends of the time steps and the changes of cell only",
        examples=[["30 days", "60 days"]],
        description="Times the positions are written at as well, from the start of the run.",
    )
    track_time_step: Duration | None = user(
        None,
        gt=0.0,
        unset="no regular time",
        examples=["1 day"],
        description="Spacing of regular times the positions are written at, from 0 to stop_time. "
        "`track_times` wins over it.",
    )
    stop_time: Duration | None = user(
        None,
        gt=0.0,
        unset="the end of the tracking",
        examples=["10 years"],
        description="Time all the particles stop at, from the start of the run.",
    )
    stop_travel_time: Duration | None = user(
        None,
        gt=0.0,
        unset="no limit",
        examples=["10 years"],
        description="Longest travel time of a particle, from its own release.",
    )
    extend_tracking: bool = user(
        True,
        description="Go on after the last time step, in the last flow field held as it is, until "
        "the particles leave the aquifer.",
    )
    dry_tracking_method: Literal["drop", "stop", "stay"] = expert(
        "drop",
        description="What happens to a particle in a dry cell: it falls to the water table, ends "
        "its track, or waits for the water.",
    )
    exit_solve_tolerance: float = expert(
        1.0e-5,
        gt=0.0,
        description="Tolerance on the place and the time a particle leaves its cell at, where the path "
        "has no closed form. A smaller one gives more exact paths and costs time.",
    )
    weak_sinks: Literal["pass", "stop"] = expert(
        "pass",
        description="A cell with a sink that takes less water than the cell receives lets the particle "
        "through, or stops it (STOP_AT_WEAK_SINK).",
    )
    drape: bool = expert(
        False,
        description="Release a particle in the highest active cell under its point, when the point is in "
        "a dry cell (DRAPE). Else `dry_tracking_method` rules.",
    )
    release_tolerance: float | None = dev(
        None,
        gt=0,
        unit="s",
        unset="the value of MODFLOW",
        examples=[1e-6],
        description="Difference under which two release times are the same one "
        "(RELEASE_TIME_TOLERANCE).",
    )
    check_coordinates: bool = dev(
        True,
        description="Check that each particle is released inside its cell (COORDINATE_CHECK_METHOD). "
        "Without it a very large release starts faster.",
    )
    release_delay: float = dev(
        1.0e-3,
        gt=0.0,
        unit="s",
        description="Delay of a release that is not at the start of the run. Exactly between two "
        "time steps, MODFLOW 6 would release the particle twice.",
    )
    write_track_csv: bool = expert(
        True, description="Write the tracks as a CSV file beside the files of the solver."
    )
    write_track_binary: bool = expert(
        True, description="Write the tracks as a binary file, which is read first: it is exact."
    )

    ties = (
        needs_one(
            None, "write_track_csv", "write_track_binary", why="the tracks are read from that file"
        ),
        needs(("release", "custom"), "cells"),
        needs_one(
            "track_time_step",
            "track_times",
            "stop_time",
            why="it spaces the times from 0 to stop_time",
        ),
    )

    @model_validator(mode="after")
    def _particles_leave_before_they_stop(self) -> Options:
        """Every one of release_times comes before stop_time."""
        if self.stop_time and self.release_times and max(self.release_times) >= self.stop_time:
            raise ValueError(
                f"release_times holds {max(self.release_times):g} s and all particles stop at "
                f"stop_time = {self.stop_time:g} s; release before it"
            )
        return self


# --- where and when the particles leave, and when they are written -----------------------------


def river_mask(model: Model) -> np.ndarray:
    """The cells the flow holds as rivers, (n,) bool.

    The Model holds them as the cells of a `stream` fixed head and as the cells of the SFR
    reaches. When the run traced no reach and holds no stream head, the channel of the
    descent is the river.

    Parameters
    ----------
    model : Model
        Model of the flow the particles follow.

    Returns
    -------
    np.ndarray
        True on the river cells, (n,) bool.
    """
    n = model.grid.n_cells
    mask = np.zeros(n, dtype=bool)
    for boundary in model.boundaries:
        if isinstance(boundary, FixedHead) and boundary.name == "stream":
            mask[np.asarray(boundary.cells, dtype=np.int64)] = True
    for network in model.rivers:
        mask[drain_cells_of(network)] = True
    if not mask.any() and model.descent is not None:
        mask |= np.asarray(model.descent.channel, dtype=bool)
    return mask


def active_planar(model: Model) -> np.ndarray:
    """The cells with at least one active layer, (n,) bool.

    Parameters
    ----------
    model : Model
        Model of the flow the particles follow.

    Returns
    -------
    np.ndarray
        True on the cells with at least one active layer, (n,) bool.
    """
    return (np.asarray(model.column.idomain) > 0).any(axis=0)


def _upstream_mask(model: Model, active: np.ndarray, quantile: float) -> np.ndarray:
    """The active cells whose ground is at or above the `quantile` of the active grounds.

    Parameters
    ----------
    model : Model
        Model of the flow the particles follow.
    active : np.ndarray
        True on the active cells, (n,) bool, from `solvers.modflow6.particles.active_planar`.
    quantile : float
        Quantile of the ground of the active cells, from 0 to 1.

    Returns
    -------
    np.ndarray
        True on the cells of the upstream zone, (n,) bool.

    Raises
    ------
    SolverError
        When no active cell has a finite ground elevation.
    """
    ground = np.asarray(model.ground, dtype=float)
    valid = active & np.isfinite(ground)
    if not valid.any():
        raise SolverError(
            "the upstream release zone has no active cell with a ground elevation",
            code="E405",
        )
    cutoff = float(np.nanpercentile(ground[valid], 100.0 * float(quantile)))
    return active & (ground >= cutoff)


def _custom_cells(model: Model, cells: list[int], active: np.ndarray) -> np.ndarray:
    """The cells `cells` lists, refused when they are not active cells.

    Parameters
    ----------
    model : Model
        Model of the flow the particles follow.
    cells : list[int]
        Release cells, numbered from 0, from `cells` in `[transport.<label>]`.
    active : np.ndarray
        True on the active cells, (n,) bool, from `solvers.modflow6.particles.active_planar`.

    Returns
    -------
    np.ndarray
        Cell numbers, sorted and without duplicates.

    Raises
    ------
    SolverError
        When a cell is outside the mesh or has no active layer.
    """
    ids = np.asarray(cells, dtype=np.int64)
    n = model.grid.n_cells
    outside = (ids < 0) | (ids >= n)
    if outside.any():
        raise SolverError(
            f"cells holds cell ids outside the mesh (0 to {n - 1}): "
            f"{sorted(set(ids[outside].tolist()))}",
            code="E405",
        )
    inactive = ids[~active[ids]]
    if inactive.size:
        raise SolverError(
            f"cells holds cells with no active layer: {inactive.tolist()}",
            code="E405",
        )
    return np.unique(ids)


def spread_over(cells: np.ndarray, centres: np.ndarray, count: int) -> np.ndarray:
    """The `count` cells of `cells` that are the farthest apart, one per round.

    Each round takes the cell that has the largest distance to the ones already chosen, so
    the kept cells cover the zone instead of sitting in one corner of it.

    Parameters
    ----------
    cells : np.ndarray
        Cells of the release zone. Set in `solvers.modflow6.particles.release_cells`.
    centres : np.ndarray
        Centres of all the cells of the mesh, indexed by cell number, from `Grid.centres`.
    count : int
        Number of cells to keep, the `max_particles` of `[transport.<label>]`.

    Returns
    -------
    np.ndarray
        The chosen cells, in the order they were picked. All of `cells` when it has no more than
        `count`.
    """
    cells = np.asarray(cells, dtype=np.int64)
    if cells.size <= count:
        return cells
    coords = np.asarray(centres, dtype=float)[cells]
    chosen = [int(np.argmin(((coords - coords.mean(axis=0)) ** 2).sum(axis=1)))]
    nearest_d2 = ((coords - coords[chosen[0]]) ** 2).sum(axis=1)
    while len(chosen) < count:
        farthest = int(np.argmax(nearest_d2))
        chosen.append(farthest)
        nearest_d2 = np.minimum(nearest_d2, ((coords - coords[farthest]) ** 2).sum(axis=1))
    return cells[chosen]


def release_cells(model: Model, options: Options) -> np.ndarray:
    """The cells the particles are released from, one particle per cell, in cell order.

    Parameters
    ----------
    model : Model
        Model of the flow the particles follow.
    options : Options
        Options of the particles, from `[transport.<label>]`.

    Returns
    -------
    np.ndarray
        Release cells, int64.

    Raises
    ------
    SolverError
        When the zone selects no cell, a custom cell is not valid or no active cell has a ground for
        the upstream zone.
    """
    zone = options.release
    active = active_planar(model)
    rivers = river_mask(model)
    ground = np.asarray(model.ground, dtype=float)
    if zone == "custom":
        selected = _custom_cells(model, options.cells or [], active)
    elif zone == "river":
        selected = np.flatnonzero(rivers & active)
    elif zone == "domain":
        selected = np.flatnonzero(active)
    elif zone == "domain_nonriver":
        selected = np.flatnonzero(active & ~rivers)
    elif zone == "upstream":
        selected = np.flatnonzero(_upstream_mask(model, active, options.upstream_top_quantile))
    elif zone == "upstream_nonriver":
        upstream = _upstream_mask(model, active, options.upstream_top_quantile)
        selected = np.flatnonzero(upstream & ~rivers)
    else:  # outlet: the lowest cells of the rivers, or of the domain without rivers
        candidate = active & rivers
        if not candidate.any():
            candidate = active
        with_ground = candidate & np.isfinite(ground)
        quantile = float(options.outlet_bottom_quantile)
        cutoff = float(np.nanpercentile(ground[with_ground], 100.0 * quantile))
        selected = np.flatnonzero(candidate & (ground <= cutoff))
    if options.every is not None:
        selected = selected[:: options.every]
    if options.max_particles is not None and selected.size > options.max_particles:
        selected = spread_over(selected, model.grid.centres, options.max_particles)
    if selected.size == 0:
        raise SolverError(f"release {zone!r} selected no cell", code="E405")
    return np.asarray(selected, dtype=np.int64)


def release_points(model: Model, cells: np.ndarray, local_z: float) -> list[tuple]:
    """The PRP packagedata rows: (index, (layer, cell), x, y, local_z, name) per release cell.

    The point is the cell centre, in its top active layer. A cell of three vertices is the
    exception: PRT splits a cell into sub-triangles that all meet at the centre, and a point
    exactly there is on the edge of each of them, which MODFLOW 6.8.2 still refuses ("initial
    triangle not found"); the point then moves inside one sub-triangle.

    Parameters
    ----------
    model : Model
        Model of the flow the particles follow.
    cells : np.ndarray
        Release cells, from `solvers.modflow6.particles.release_cells`.
    local_z : float
        Release height in the water of the cell, 0 at the bottom and 1 at the water table, from
        `[transport.<label>]`.

    Returns
    -------
    list[tuple]
        PRP rows (index, (layer, cell), x, y, local_z, name), one per release cell.
    """
    grid = model.grid
    centres = np.asarray(grid.centres, dtype=float)
    vertices = np.asarray(grid.vertices, dtype=float)
    rings = np.asarray(grid.cells, dtype=np.int64)
    layers = top_active_layer(model.column.idomain)
    rows = []
    for index, cell in enumerate(np.asarray(cells, dtype=np.int64)):
        nodes = rings[cell][rings[cell] >= 0]
        if nodes.size == 3:
            point = 0.5 * centres[cell] + 0.25 * vertices[nodes[0]] + 0.25 * vertices[nodes[1]]
        else:
            point = centres[cell]
        rows.append(
            (
                index,
                (int(layers[int(cell)]), int(cell)),
                float(point[0]),
                float(point[1]),
                float(local_z),
                f"prt_{int(cell)}",
            )
        )
    return rows


def release_times_s(model: Model, options: Options) -> list[float]:
    """The times the particles are released at, in s from the start of the run, sorted.

    Unset, one release at the start of the run. MODFLOW 6 takes a time that falls between two
    steps in both of them and releases the particle twice under one number, so a release after
    the start is moved by `release_delay`, inside the step that begins there.

    Parameters
    ----------
    model : Model
        Model of the flow the particles follow.
    options : Options
        Options of the particles, from `[transport.<label>]`.

    Returns
    -------
    list[float]
        Release times in s from the start of the run, sorted. A release after the start is moved by
        `release_delay`.

    Raises
    ------
    SolverError
        When a release is at or after the end of the run.
    """
    if options.release_times is None:
        return [0.0]
    delay = options.release_delay
    end = float(lengths(model.time).sum())
    times = np.unique(np.asarray(options.release_times, dtype=float))
    if times[-1] + delay >= end:
        raise SolverError(
            f"release_times holds {times[-1] / SECONDS_PER_DAY:g} d and the run ends at "
            f"{end / SECONDS_PER_DAY:g} d, no water moves after it; release before the end",
            code="E405",
        )
    return [0.0 if t == 0.0 else float(t) + delay for t in times]


def track_times_s(
    track_times: list[float] | None, track_time_step: float | None, stop_time: float | None
) -> list[float] | None:
    """The times the positions are written at, in s and sorted, None for the solver's own.

    `track_times` wins over `track_time_step`, which spaces regular times from 0 to
    `stop_time`.

    Parameters
    ----------
    track_times : list[float] | None
        Times to write the positions at, in s, None when unset.
    track_time_step : float | None
        Spacing of regular times in s, used without `track_times`, None for no regular time.
    stop_time : float | None
        Last of the regular times in s, from the start of the run.

    Returns
    -------
    list[float] | None
        Sorted times in s, None to keep only the times of the solver.
    """
    if track_times is not None:
        return [float(t) for t in np.unique(track_times)]
    if track_time_step is None:
        return None
    step, stop = float(track_time_step), float(stop_time)
    values = np.arange(0.0, stop + 0.5 * step, step, dtype=float)
    values = values[values <= stop + TRACK_TIME_TOLERANCE_S]
    if not np.isclose(values[-1], stop):
        values = np.append(values, stop)
    return [float(value) for value in values]


# --- the solver contract --------------------------------------------------------------------


def foresee(model: Model, options: Options, label: str = TRANSPORT) -> None:
    """Refuse, before the flow is solved, a porosity, a zone or a release time PRT cannot take.

    Parameters
    ----------
    model : Model
        Model of the flow the particles follow.
    options : Options
        Options of the particles, from `[transport.<label>]`.
    label : str, optional
        Name of the `[transport.<label>]` table, written in the refusals.
    """
    transport.require_porosity(options.porosity, model, label)
    release_cells(model, options)
    release_times_s(model, options)


def release_switches(options: Options) -> dict:
    """The arguments of the PRP package the user asked for, MODFLOW 6 has its own for the others.

    Parameters
    ----------
    options : Options
        Options of the particles, from `[transport.<label>]`.

    Returns
    -------
    dict
        Optional arguments of the PRP package of flopy, only those the user changed.
    """
    found = {}
    if options.weak_sinks == "stop":
        found["stop_at_weak_sink"] = True
    if options.drape:
        found["drape"] = True
    if options.release_tolerance is not None:
        found["release_time_tolerance"] = options.release_tolerance
    if not options.check_coordinates:
        found["coordinate_check_method"] = "none"
    return found


def build(model: Model, options: Options, call: Call, upstream=(), label: str | None = None) -> Sim:
    """Add the PRT model to a copy of the solved flow, and write the files beside its own.

    `upstream` holds the one Sim of the flow, `label` names the particles of the
    [transport.<label>] table in the store. The PRT model gets the DISV of the flow, a MIP
    with the porosity, a PRP with the release points and times, an OC with the track files,
    an EMS solution and the GWF6-PRT6 exchange.

    Parameters
    ----------
    model : Model
        Model of the flow the particles follow.
    options : Options
        Options of the particles, from `[transport.<label>]`.
    call : Call
        Bounds and working folder of this run.
    upstream : tuple, optional
        The one Sim of the solved flow.
    label : str | None, optional
        Name of the `[transport.<label>]` table, the name of the particles in the store. None writes
        "particles".

    Returns
    -------
    Sim
        Sim of the tracking, its files written beside those of the flow.
    """
    (flow,) = upstream
    with coupled_transport.followed(flow, call, PRT_TAG) as (simulation, disv):
        import flopy

        name = f"{flow.native['name']}_{PRT_TAG}"
        safe = packages.safe_name(name)
        prt = flopy.mf6.ModflowPrt(simulation, modelname=safe, save_flows=True)
        flopy.mf6.ModflowPrtdisv(prt, **disv)
        flopy.mf6.ModflowPrtmip(
            prt, porosity=transport.porosity_of(options.porosity, model, label or "particles")
        )
        ems = flopy.mf6.ModflowEms(simulation, filename=f"{safe}.ems")
        simulation.register_solution_package(ems, [prt.name])
        cells = release_cells(model, options)
        packagedata = release_points(model, cells, options.local_z)
        releasetimes = release_times_s(model, options)
        flopy.mf6.ModflowPrtprp(
            prt,
            boundnames=True,
            local_z=True,
            extend_tracking=options.extend_tracking,
            stoptime=options.stop_time,
            stoptraveltime=options.stop_travel_time,
            dry_tracking_method=options.dry_tracking_method,
            exit_solve_tolerance=options.exit_solve_tolerance,
            nreleasepts=len(packagedata),
            nreleasetimes=len(releasetimes),
            packagedata=packagedata,
            releasetimes=[(time,) for time in releasetimes],
            pname="PRP",
            **release_switches(options),
        )
        track_times = track_times_s(options.track_times, options.track_time_step, options.stop_time)
        flopy.mf6.ModflowPrtoc(
            prt,
            budget_filerecord=f"{safe}.bud",
            track_filerecord=f"{safe}.trk" if options.write_track_binary else None,
            trackcsv_filerecord=f"{safe}.trk.csv" if options.write_track_csv else None,
            track_release=True,
            track_exit=True,
            track_timestep=True,
            track_terminate=True,
            track_usertime=track_times is not None,
            ntracktimes=len(track_times) if track_times is not None else None,
            tracktimes=[(value,) for value in track_times] if track_times is not None else None,
            saverecord=[("BUDGET", "ALL")],
        )
        exchange = flopy.mf6.ModflowGwfprt(
            simulation,
            exgtype="GWF6-PRT6",
            exgmnamea=simulation.model_names[0],
            exgmnameb=prt.name,
            filename=f"{safe}.gwfprt",
        )
        coupled_transport.write_beside(simulation, prt, ems, exchange)
        folder = Path(str(simulation.simulation_data.mfpath.get_sim_path()))
        coupled_transport.cross_the_top_face(folder)
        native = {
            "name": name,
            "flow": flow,
            "label": label or "particles",
            "track_binary": f"{safe}.trk",
            "track_csv": f"{safe}.trk.csv",
        }
    return Sim(model, options, call, solver=__name__, native=native, folder=folder)


def run(sim: Sim, on_step=None) -> Sim:
    """Solve the flow again with the PRT model in it, in the folder of the transport.

    Parameters
    ----------
    sim : Sim
        Built tracking, from `solvers.modflow6.particles.build`.
    on_step : Callable | None, optional
        Not used.

    Returns
    -------
    Sim
        The same Sim, once solved.
    """
    coupled_transport.play_both(sim)
    return sim


def _particle_codes(iprp: np.ndarray, irpt: np.ndarray, trelease: np.ndarray) -> np.ndarray:
    """The 0-based particle number of each row, one per (release point, particle, release time).

    Parameters
    ----------
    iprp : np.ndarray
        Release point number of each row of the track file. Set in
        `solvers.modflow6.particles.read`.
    irpt : np.ndarray
        Particle number of each row within its release point. Set in
        `solvers.modflow6.particles.read`.
    trelease : np.ndarray
        Release time of each row. Set in `solvers.modflow6.particles.read`.

    Returns
    -------
    np.ndarray
        Particle number of each row, from 0.
    """
    key = np.stack([np.asarray(iprp), np.asarray(irpt), np.asarray(trelease, dtype=float)], axis=1)
    _, codes = np.unique(key, axis=0, return_inverse=True)
    return codes


def read(sim: Sim, store, keep: frozenset[str] | None = None) -> None:
    """Read the track file of the run into the store, as one row per particle, NaN padded.

    The binary track file is read with NumPy, exact float64 and one pass; the CSV is read
    with pandas when the binary was not written. Times are in s from the start of the run.

    Parameters
    ----------
    sim : Sim
        Solved tracking, from `solvers.modflow6.particles.run`.
    store : Store
        Store of the run that receives the tracks.
    keep : frozenset[str] | None, optional
        Names of the outputs to keep, None for all. Nothing is read when it has no
        `particle_tracks`.

    Raises
    ------
    SolverError
        When the run wrote no track file.
    """
    if keep is not None and not (set(keep) & set(WRITES)):
        return
    # the folder of a run moves once the run ends, so the names are joined to it here
    binary = sim.folder / sim.native["track_binary"]
    csv = sim.folder / sim.native["track_csv"]
    if binary.is_file() and binary.stat().st_size % TRACK_DTYPE.itemsize == 0:
        records = np.fromfile(binary, dtype=TRACK_DTYPE)
        ints = records["ints"]
        # one particle per (release point, particle, release time): a point released again
        # at another time reuses its irpt and only its trelease tells the releases apart
        particle = _particle_codes(ints[:, 3], ints[:, 4], records["trelease"])
        columns = {
            "x": records["x"],
            "y": records["y"],
            "z": records["z"],
            "time": records["t"],
            "status": ints[:, 8].astype(float),  # istatus
            "reason": ints[:, 9].astype(float),  # ireason
        }
    elif csv.is_file():
        import pandas as pd

        frame = pd.read_csv(
            csv, usecols=["iprp", "irpt", "trelease", "istatus", "ireason", "t", "x", "y", "z"]
        )
        particle = _particle_codes(
            frame["iprp"].to_numpy(dtype=np.int64),
            frame["irpt"].to_numpy(dtype=np.int64),
            frame["trelease"].to_numpy(dtype=float),
        )
        columns = {
            "x": frame["x"].to_numpy(dtype=float),
            "y": frame["y"].to_numpy(dtype=float),
            "z": frame["z"].to_numpy(dtype=float),
            "time": frame["t"].to_numpy(dtype=float),
            "status": frame["istatus"].to_numpy(dtype=float),
            "reason": frame["ireason"].to_numpy(dtype=float),
        }
    else:
        raise SolverError(
            f"the PRT run wrote no track file in {sim.folder}, read its listing there",
            code="E406",
        )
    tracks = transport.tracks_of(particle, columns)
    transport.write_tracks(store, tracks, transport_name=str(sim.native["label"]))


TRACK_DTYPE = np.dtype(
    [
        # kper, kstp, imdl, iprp, irpt, ilay, icell, izone, istatus, ireason
        ("ints", "<i4", (10,)),
        ("trelease", "<f8"),
        ("t", "<f8"),
        ("x", "<f8"),
        ("y", "<f8"),
        ("z", "<f8"),
        ("name", "S40"),  # the boundname, LENBOUNDNAME of MODFLOW 6
    ]
)
"""One record of the binary track file of PRT: 10 int32, 5 float64 and the 40-char name."""
