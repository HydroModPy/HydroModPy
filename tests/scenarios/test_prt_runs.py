"""A particle tracking project from its TOML file to its run folder, on two meshes.

The strip is 400 m long, held at 10 m on the west side and 5 m on the east side, in a
20 m thick aquifer under a flat ground at 20 m, so the flow runs west to east. The transport
releases 20 particles spread over the domain and tracks them for 30 days. The same project
runs on a regular mesh and on a triangle mesh, the two engines PRT reads.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np

from hydromodpy.config.load import load, read_assignments
from hydromodpy.pipeline.run import run
from hydromodpy.runs.run import Run
from hydromodpy.solvers.transport import SECONDS_PER_DAY, tracks_of

PROJECT = """
[run]
name = "prt_strip"
keep_solver_files = true
precision = "exact"

[site.synthetic]
size = [400.0, 100.0]
cells = [20, 5]
corner = [0.0, 0.0]
shape = "flat"
base_elevation = 20.0

[model]
thickness = 20.0
K = 0.0001
Sy = 0.12
initial = { head = "7.5 m" }

[model.boundaries]
west = 10.0
east = 5.0

[solver]
name = "modflow6"
complexity = "simple"

[transport.particles]
solver = "modflow6_prt"
porosity = 0.2
release = "domain"
max_particles = 20
stop_time = "30 days"
"""


def run_project(scratch: Path, sets: tuple[str, ...] = ()) -> Run:
    project = scratch / "project.toml"
    project.write_text(PROJECT)
    done = run(load(project, set=read_assignments(sets)))
    assert done.status == "completed"
    return done


def tracks_of_run(done: Run) -> dict[str, np.ndarray]:
    frame = done.table("particle_tracks")
    tr = tracks_of(
        frame["particle"].to_numpy(),
        {
            "x": frame["x"].to_numpy(),
            "y": frame["y"].to_numpy(),
            "z": frame["z"].to_numpy(),
            "time": frame["time"].to_numpy() / SECONDS_PER_DAY,
        },
    )
    return {"x": tr.x, "y": tr.y, "z": tr.z, "time": tr.time}


def check_the_run_tracks_particles(done: Run) -> None:
    tracks = tracks_of_run(done)
    x, t = tracks["x"], tracks["time"]
    assert x.shape == t.shape and x.shape[0] == 20  # max_particles spread over the 100 cells
    assert np.isfinite(x).any() and np.isnan(x).any()  # every track ends, padded with NaN
    assert np.nanmax(t) <= 30.0 + 1.0e-9  # stop_time, in days from the start of the run
    assert (t[:, 0] == 0.0).all()  # released once at time 0
    moved = x[:, -1] - x[:, 0]
    finite = np.isfinite(moved)
    # the flow runs west to east; a particle released in a fixed-head cell stops at once
    assert (moved[finite] >= 0.0).all()
    assert moved[finite].max() > 1.0  # and the particles really travel, in m


def test_a_regular_mesh_runs_the_particles(scratch):
    check_the_run_tracks_particles(run_project(scratch))


def test_a_triangle_mesh_runs_the_particles(scratch):
    check_the_run_tracks_particles(run_project(scratch, sets=('mesh.engine = "triangle"',)))
