"""One end-to-end scenario: a small NWT island project with an MT3D-USGS transport.

The project is the synthetic island of `island_transient` (31 x 31, one layer, ocean and
drain boundaries, three monthly recharge periods), run with MODFLOW-NWT and followed by
`mt3dms` through `pipeline.run.run_file`. The run must seal its folder with one
concentration slice per stress period under `concentration/NO3` and the solute rows of
`mass_balance` beside the water ones.
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "validation"))

from flow_helpers import solver_binary  # noqa: E402

PROJECT = """export = []

[workflow]
mode = "simulation"

[site]
name = "island"

[geographic]
source_mode = "synthetic"

[geographic.synthetic]
case_id = "island"

[geographic.synthetic.grid]
length_x = 610.0
length_y = 610.0
nx = 31
ny = 31

[geographic.synthetic.topography]
kind = "radial_island"
base_elevation = -1.0
island_radius = 200.0
crest_elevation = 12.0

[domain.depth_model]
kind = "flat_substratum"
substratum_elevation = -5.0

[domain.layers]
nlay = 1

[data]
types = [
    "oceanic",
]

[data.oceanic]
sources = [
    { source = "constant", value = 0.0 },
]

[flow]
flow_regime = "transient"
first_period_steady = true
param_list = [
    "K",
    "Sy",
    "Ss",
]

[flow.param.K.field]
id = "K"
kind = "homogeneous"
unit = "m/s"
value = 5e-06

[flow.param.Sy.field]
id = "Sy"
kind = "homogeneous"
unit = "-"
value = 0.1

[flow.param.Ss.field]
id = "Ss"
kind = "homogeneous"
unit = "m-1"
value = 1e-05

[flow.bc.ocean]
enabled = true
id = "ocean"
value = 0.0
description = "Dirichlet boundary condition 'ocean' on top"
units = "m"
kind = "dirichlet"
data_value = false
application_domain = "top"

[flow.bc.drainage]
enabled = true
id = "drainage"
value = 0.0
description = "Drain boundary condition on top"
units = "m2/s"
kind = "drain"
data_value = false
application_domain = "top"

[flow.ic]

[flow.sinks_sources.recharge]
enabled = true
values = [
    1.0,
    4.0,
    2.0,
]

[transport.mt3dms]
porosity = 0.2
sconc_input = [
    0.05,
    0.1,
    0.05,
]
disp_long = 2.0

[simulation]
name = "nwt_mt3dms_law"

[simulation.time]
start_datetime = 2003-01-01 00:00:00
end_datetime = 2003-03-31 00:00:00
step_value = 1
step_unit = "month"
coverage_policy = "ignore"

[[simulation.process]]
id = "flow_main"
kind = "flow"
solvers = [
    "modflow_nwt",
]

[[simulation.process]]
id = "transport_main"
kind = "transport"
solvers = [
    "mt3dms",
]

[simulation.results]
keep_solver_files = true

[simulation.results.persistence]
field_precision = "exact"

[solver]
backend = "modflow_nwt"

[display]
enabled = false

[observation]
"""


@pytest.mark.skipif(
    not (
        Path(__import__("hydromodpy.platform", fromlist=["bin_dir"]).bin_dir())
        .joinpath("mfnwt")
        .is_file()
    ),
    reason="mfnwt or mt3dusgs binary is missing",
)
def test_the_nwt_mt3dms_project_runs_end_to_end(scratch):
    import pandas as pd
    import zarr

    from hydromodpy.pipeline.run import run_file
    from hydromodpy.platform import bin_dir, binary_name

    if (
        not (bin_dir() / binary_name("mfnwt")).is_file()
        or not (bin_dir() / binary_name("mt3dusgs")).is_file()
    ):
        pytest.skip("mfnwt or mt3dusgs binary is missing")
    project = scratch / "project.toml"
    project.write_text(PROJECT)
    result = run_file(project)
    assert len(result.transports) == 1
    group = zarr.open_group(str(result.folder / "fields.zarr"), mode="r")
    conc = np.asarray(group["concentration/NO3"])
    assert conc.shape == (3, 1, 31 * 31)  # one slice per stress period
    assert np.isfinite(conc).any() and (conc >= 0.0).all()
    # the recharge brought the solute in, so the field is not empty
    assert float(np.nanmax(conc)) > 0.0
    rows = pd.read_parquet(result.folder / "tables.parquet" / "mass_balance.parquet")
    solute = rows[rows["quantity"] == "solute"]
    water = rows[rows["quantity"] == "water"]
    assert list(solute["timestep"]) == [0, 1, 2]
    assert len(water) == 3
    assert (solute["percent_error"].abs() <= 1.0e-3).all()
    assert (result.folder / "outcome.json").is_file()
