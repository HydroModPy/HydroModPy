"""A particle tracking project from its TOML file to its run folder, on two meshes.

The strip is 400 m long, held at 10 m on the west side and 5 m on the east side, in a
20 m thick aquifer under a flat ground at 20 m, so the flow runs west to east. The transport
releases 20 particles spread over the domain and tracks them for 30 days. The same project
runs on a regular mesh and on a triangle mesh, the two engines PRT reads.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import numpy as np
import zarr

from hydromodpy.pipeline.run import run_file

PROJECT = """
export = []

[workflow]
mode = "simulation"

[geographic]
source_mode = "synthetic"

[geographic.synthetic]
case_id = "validation_linear_head"

[geographic.synthetic.grid]
length_x = 400.0
length_y = 100.0
nx = 20
ny = 5

[geographic.synthetic.topography]
kind = "flat"
base_elevation = 20.0

[domain.depth_model]
kind = "constant_thickness"
thickness = 20.0

[domain.layers]
nlay = 1

[data]
types = []

[flow]
flow_regime = "steady"
param_list = ["K", "Sy"]

[flow.param.K.field]
id = "K"
kind = "homogeneous"
unit = "m/s"
value = 0.0001

[flow.param.Sy.field]
id = "Sy"
kind = "homogeneous"
unit = "-"
value = 0.12

[flow.bc.west_side]
enabled = true
id = "west_side"
value = 10.0
description = "Dirichlet boundary condition on the west side"
units = "m"
kind = "dirichlet"
data_value = false
application_domain = "west side"

[flow.bc.east_side]
enabled = true
id = "east_side"
value = 5.0
description = "Dirichlet boundary condition on the east side"
units = "m"
kind = "dirichlet"
data_value = false
application_domain = "east side"

[flow.ic.h]
value = "7.5 m"
description = "Initial condition"
units = "m"
kind = "custom"

[flow.sinks_sources]

[transport.modflow6_prt]
porosity = 0.2
release_zone = "domain"
max_particles = 20
stop_time = 30.0

[simulation]
name = "prt_strip"
description = "A steady strip with particle tracking."

[[simulation.process]]
id = "flow_main"
kind = "flow"
solvers = ["modflow6"]

[[simulation.process]]
id = "particles"
kind = "transport"
solvers = ["modflow6_prt"]

[simulation.results]
keep_solver_files = true

[simulation.results.persistence]
field_precision = "exact"

[solver.modflow6.runtime]
mf6_ims_complexity = "SIMPLE"

[display]
enabled = false

[observation]
"""


def run_project(scratch: Path, sets: tuple[str, ...] = ()):
    project = scratch / "project.toml"
    project.write_text(PROJECT)
    result = run_file(project, sets=sets)
    assert (result.folder / "outcome.json").read_text().count('"completed"') == 1
    return result.folder


def tracks_of(folder: Path) -> dict[str, np.ndarray]:
    particles = zarr.open_group(str(folder / "fields.zarr"), mode="r")["particles"]
    return {name: np.asarray(particles[name], dtype=float) for name in ("x", "y", "z", "time")}


def check_the_run_tracks_particles(folder: Path) -> None:
    tracks = tracks_of(folder)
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
