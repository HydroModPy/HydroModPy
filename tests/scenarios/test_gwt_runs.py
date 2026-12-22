"""A small project with a GWT transport runs end to end, on a regular and on a triangle mesh.

The project file is written in the scratch folder and run, with a steady and
with a transient flow. The run must complete, store one concentration slice per stress
period under `concentration_no3` on the time axis of the flow, and close its solute balance
in `mass_balance` beside the water rows.
"""

from __future__ import annotations

import numpy as np
import pytest

from hydromodpy.config.load import load, read_assignments
from hydromodpy.errors import ConfigError
from hydromodpy.pipeline.run import run
from tests.small_project import small

PROJECT = """
[run]
name = "gwt"
keep_solver_files = true
precision = "exact"

[site.synthetic]
size = [400.0, 100.0]
cells = [20, 5]
corner = [0.0, 0.0]
shape = "flat"
base_elevation = 20.0

[data]
recharge = { sources = [{ source = "synthetic", values = [3.0] }] }

[mesh]
cell_size = 25.0

[model]
thickness = 20.0
K = 1e-4
Sy = 0.1
Ss = 1e-5
initial = { head = "5.0 m" }
recharge = { steady_rate = "mean" }

[model.boundaries]
west = "5.0 m"
east = "5.0 m"

[solver]
name = "modflow6"

[transport.NO3]
solver = "modflow6_gwt"
initial_concentration = 0.0
recharge_concentration = 0.05
porosity = 0.2
disp_long = 2.0
react_order = 1
decay_rate = "1e-9 1/s"
"""

TRANSIENT = (
    "run.start=2003-01-01",
    "run.end=2003-03-31",
    'run.step="1 month"',
    'run.regime="transient"',
    'run.first_period="transient"',
    'run.outside_record="ignore"',
)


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
    nper = 3 if regime == "transient" else 1
    project = scratch / "project.toml"
    project.write_text(PROJECT, encoding="utf-8")
    sets = [f'mesh.engine="{engine}"', *(TRANSIENT if regime == "transient" else ())]
    done = run(load(project, set=read_assignments(sets)))
    assert done.status == "completed"
    assert [n for n in done.dataset() if n.startswith("concentration_")] == ["concentration_no3"]

    head = done.field("head").values
    concentration = done.field("concentration_no3").values
    assert head.shape[0] == nper
    assert concentration.shape == (nper, 1, head.shape[-1])  # one slice per stress period
    assert np.isfinite(concentration).all()
    assert (concentration >= 0.0).all()
    # only the recharge brings the solute, at 0.05 kg/m3, and it decays
    assert 0.0 < float(concentration.max()) <= 0.05

    balance = done.table("mass_balance")
    solute = balance[balance["quantity"] == "NO3"].reset_index(drop=True)
    water = balance[balance["quantity"] == "water"]
    assert list(solute["timestep"]) == list(range(nper))
    assert len(water) == nper
    assert solute["total_in"].sum() > 0.0
    np.testing.assert_allclose(solute["total_in"], solute["total_out"], rtol=1e-3)
    assert (solute["percent_error"].abs() <= 0.1).all()


def test_the_solute_of_a_run_goes_down_the_streams_of_its_dem(scratch):
    """On a plane every row of pixels leaves by the low side: nothing is lost on the way."""
    done = run(
        small(
            scratch,
            'transport.NO3 = { solver = "modflow6_gwt", initial_concentration = 0.02, '
            "recharge_concentration = 0.05, porosity = 0.2 }",
        )
    )
    routed = done.downstream("NO3", time="2001-06-15")
    june = 5
    water = done.field("groundwater_release").isel(time=june)
    mass = done.field("seepage_mass_flow", "NO3").isel(time=june)
    low_side = routed.isel(x=-1)
    np.testing.assert_allclose(low_side["discharge"].sum(), water.sum(), rtol=1e-5)
    np.testing.assert_allclose(low_side["mass_flow"].sum(), mass.sum(), rtol=1e-5)
    # the last column of cells is the one that seeps, so the stream has the water of its cells
    held = done.field("concentration", "NO3").isel(time=june).values.reshape(10, 10)[:, -1]
    np.testing.assert_allclose(low_side["concentration"], held, rtol=1e-4)
    assert set(done.downstream().data_vars) == {"discharge"}
    with pytest.raises(ConfigError, match="outside the record"):
        done.downstream("NO3", time="2020-01-01")
