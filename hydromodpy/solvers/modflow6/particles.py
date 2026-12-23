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

The times of [transport.<label>] with solver = "modflow6_prt" are texts with their unit
("30 days"), in s once read.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import numpy as np
from pydantic import Field, model_validator

from hydromodpy.call import Call
from hydromodpy.errors import SolverError
from hydromodpy.model import Model
from hydromodpy.options import Options as OptionsBase
from hydromodpy.solvers import Sim, transport
from hydromodpy.solvers.modflow6 import follow, packages, release
from hydromodpy.solvers.transport import Duration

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
    ] = Field("domain", description="The cells the particles leave from, one per cell.")
    upstream_top_quantile: float = Field(
        0.90, ge=0.0, le=1.0, description="Upstream cutoff, as a quantile of the grounds."
    )
    outlet_bottom_quantile: float = Field(
        0.10, ge=0.0, le=1.0, description="Outlet cutoff, as a quantile of the grounds."
    )
    porosity: float | None = Field(None, gt=0.0, le=1.0, description="Effective porosity, -.")
    local_z: float = Field(
        0.5, ge=0.0, le=1.0, description="Release height in its cell, 0 bottom, 1 top."
    )
    cells: list[int] | None = Field(
        None, min_length=1, description="The release cells of release = 'custom', from 0."
    )
    max_particles: int | None = Field(
        None, ge=1, description="Most release cells kept, spread over the zone."
    )
    every: int | None = Field(None, ge=1, description="Keep one release cell out of this many.")
    release_times: list[Duration] | None = Field(
        None,
        min_length=1,
        description='Release times from the start of the run, e.g. ["0 days", "30 days"]; unset, once at the start.',
    )
    track_times: list[Duration] | None = Field(
        None, min_length=1, description='Times the positions are written at, e.g. ["30 days"].'
    )
    track_time_step: Duration | None = Field(
        None,
        gt=0.0,
        description='Spacing of regular track times from 0 to stop_time, e.g. "1 day".',
    )
    stop_time: Duration | None = Field(None, gt=0.0, description="Time all particles stop at.")
    stop_travel_time: Duration | None = Field(
        None, gt=0.0, description="Longest travel time of a particle."
    )
    extend_tracking: bool = Field(
        True, description="Keep tracking after the last flow step, with the last flow field."
    )
    dry_tracking_method: Literal["drop", "stop", "stay"] = Field(
        "drop", description="What happens to a particle in a dry cell."
    )
    exit_solve_tolerance: float = Field(1.0e-5, gt=0.0, description="Pollock exit solve tolerance.")
    write_track_csv: bool = Field(True, description="Write the track CSV beside the solver files.")
    write_track_binary: bool = Field(True, description="Write the binary track file as well.")

    @model_validator(mode="after")
    def _what_prt_can_honor(self) -> Options:
        if not (self.write_track_csv or self.write_track_binary):
            raise ValueError(
                "the tracks are read from the track file, keep write_track_csv = true or "
                "write_track_binary = true"
            )
        if self.release == "custom" and self.cells is None:
            raise ValueError("release = 'custom' needs its cells in cells")
        if self.track_time_step is not None and self.track_times is None and not self.stop_time:
            raise ValueError("track_time_step spaces the times from 0 to stop_time, set stop_time")
        if self.stop_time and self.release_times and max(self.release_times) >= self.stop_time:
            raise ValueError(
                f"release_times holds {max(self.release_times):g} s and all particles stop at "
                f"stop_time = {self.stop_time:g} s; release before it"
            )
        return self


def _release_cells(model: Model, options: Options) -> np.ndarray:
    """The release cells the section asks for."""
    return release.release_cells(
        model,
        options.release,
        cells=options.cells,
        upstream_top_quantile=options.upstream_top_quantile,
        outlet_bottom_quantile=options.outlet_bottom_quantile,
        every=options.every,
        max_particles=options.max_particles,
    )


# --- the solver contract --------------------------------------------------------------------


def foresee(model: Model, options: Options, label: str = TRANSPORT) -> None:
    """Refuse, before the flow is solved, a porosity, a zone or a release time PRT cannot take."""
    transport.require_porosity(options.porosity, model, label)
    _release_cells(model, options)
    release.release_times_s(model, options.release_times)


def build(model: Model, options: Options, call: Call, upstream=(), label: str | None = None) -> Sim:
    """Add the PRT model to a copy of the solved flow, and write the files beside its own.

    `upstream` holds the one Sim of the flow, `label` names the particles of the
    [transport.<label>] table in the store. The PRT model gets the DISV of the flow, a MIP
    with the porosity, a PRP with the release points and times, an OC with the track files,
    an EMS solution and the GWF6-PRT6 exchange.
    """
    (flow,) = upstream
    with follow.followed(flow, call, PRT_TAG) as (simulation, disv):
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
        cells = _release_cells(model, options)
        packagedata = release.packagedata(model, cells, options.local_z)
        releasetimes = release.release_times_s(model, options.release_times)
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
        )
        track_times = release.track_times_s(
            options.track_times, options.track_time_step, options.stop_time
        )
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
        follow.write_beside(simulation, prt, ems, exchange)
        folder = Path(str(simulation.simulation_data.mfpath.get_sim_path()))
        follow.cross_the_top_face(folder)
        native = {
            "name": name,
            "flow": flow,
            "label": label or "particles",
            "track_binary": f"{safe}.trk",
            "track_csv": f"{safe}.trk.csv",
        }
    return Sim(model, options, call, solver=__name__, native=native, folder=folder)


def run(sim: Sim, on_step=None) -> Sim:
    """Solve the flow again with the PRT model in it, in the folder of the transport."""
    follow.play_both(sim)
    return sim


def _particle_codes(iprp: np.ndarray, irpt: np.ndarray, trelease: np.ndarray) -> np.ndarray:
    """The 0-based particle number of each row, one per (release point, particle, release time)."""
    key = np.stack([np.asarray(iprp), np.asarray(irpt), np.asarray(trelease, dtype=float)], axis=1)
    _, codes = np.unique(key, axis=0, return_inverse=True)
    return codes


def read(sim: Sim, store, keep: frozenset[str] | None = None) -> None:
    """Read the track file of the run into the store, as one row per particle, NaN padded.

    The binary track file is read with NumPy, exact float64 and one pass; the CSV is read
    with pandas when the binary was not written. Times are in s from the start of the run.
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
