"""A small project with a GWT transport runs end to end, on a regular and on a triangle mesh.

The project file is written in the scratch folder and run by `run_file`, with a steady and
with a transient flow. The run must complete, store one concentration slice per stress
period under `concentration/NO3` on the time axis of the flow, and close its solute balance
in `mass_balance` beside the water rows.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from hydromodpy.pipeline.run import run_file

PROJECT = """export = []

[workflow]
mode = "simulation"

[geographic]
source_mode = "synthetic"

[geographic.synthetic]
case_id = "validation_dupuit_uniform_recharge"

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
types = [
    "recharge",
]
inference_mode = "warn"

[[data.recharge.sources]]
source = "synthetic"
values = [
    3.0,
]

[flow]
flow_regime = "{regime}"
first_period_steady = false
param_list = [
    "K",
    "Sy",
    "Ss",
]

[flow.param.K.field]
id = "K"
kind = "homogeneous"
unit = "m/s"
value = 0.0001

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

[flow.bc.west_side]
enabled = true
id = "west_side"
value = 5.0
description = "Dirichlet boundary condition 'west_side' on west side"
units = "m"
kind = "dirichlet"
data_value = false
application_domain = "west side"

[flow.bc.east_side]
enabled = true
id = "east_side"
value = 5.0
description = "Dirichlet boundary condition 'east_side' on east side"
units = "m"
kind = "dirichlet"
data_value = false
application_domain = "east side"

[flow.ic.h]
value = "5.0 m"
description = "Initial condition 'h'"
units = "m"
kind = "custom"

[flow.sinks_sources.recharge]
enabled = true
first_clim = "mean"

[transport.modflow6]
spc_name = "NO3"
sconc_init = 0.0
sconc_input = 0.05
porosity = 0.2
disp_long = 2.0
react_order = 1
rate_decay = 1.0e-9

[simulation]
name = "gwt_{tag}"

{time_section}

[[simulation.process]]
id = "flow_main"
kind = "flow"
solvers = [
    "modflow6",
]

[[simulation.process]]
id = "transport_main"
kind = "transport"
solvers = [
    "modflow6",
]

[simulation.results]
keep_solver_files = true

[simulation.results.persistence]
field_precision = "exact"

[solver]

[mesh]
engine = "{engine}"
cell_size = 25.0

[display]
enabled = false

[observation]
"""

TIME_SECTION = """
[simulation.time]
start_datetime = 2003-01-01 00:00:00
end_datetime = 2003-03-31 00:00:00
step_value = 1
step_unit = "month"
coverage_policy = "ignore"
"""


@pytest.mark.parametrize(
    ("engine", "regime"),
    [
        ("regular", "steady"),
        ("regular", "transient"),
        ("triangle", "steady"),
        ("triangle", "transient"),
    ],
)
def test_a_project_with_a_gwt_transport_runs_end_to_end(engine, regime, scratch):
    import pandas as pd
    import zarr

    nper = 3 if regime == "transient" else 1
    project = scratch / "project.toml"
    project.write_text(
        PROJECT.format(
            engine=engine,
            regime=regime,
            tag=f"{engine}_{regime}",
            time_section=TIME_SECTION if regime == "transient" else "",
        ),
        encoding="utf-8",
    )
    result = run_file(project)
    assert (result.folder / "outcome.json").read_text().count('"completed"') == 1
    assert len(result.transports) == 1

    group = zarr.open_group(str(result.folder / "fields.zarr"), mode="r")
    head = np.asarray(group["head"])
    concentration = np.asarray(group["concentration/NO3"])
    assert head.shape[0] == nper
    assert concentration.shape == (nper, 1, head.shape[-1])  # one slice per stress period
    assert np.isfinite(concentration).all()
    assert (concentration >= 0.0).all()
    # only the recharge brings the solute, at 0.05 kg/m3, and it decays
    assert 0.0 < float(concentration.max()) <= 0.05

    balance = pd.read_parquet(result.folder / "tables.parquet" / "mass_balance.parquet")
    solute = balance[balance["quantity"] == "solute"].reset_index(drop=True)
    water = balance[balance["quantity"] == "water"]
    assert list(solute["timestep"]) == list(range(nper))
    assert len(water) == nper
    assert solute["total_in"].sum() > 0.0
    np.testing.assert_allclose(solute["total_in"], solute["total_out"], rtol=1e-3)
    assert (solute["percent_error"].abs() <= 0.1).all()
