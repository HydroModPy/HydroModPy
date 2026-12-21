"""A Boussinesq project from its TOML file to its run folder, on a flat strip.

The strip is 400 m long, closed at x = 0 and held at h0 = 5 m at x = L. Under a uniform
recharge R the steady water table is Dupuit's parabola h^2 = h0^2 + R (L^2 - x^2) / K.
Over a transient run the water balance of every period closes. The mesh of a project is
unstructured, where the two-point flux converges to the parabola as the cells shrink.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import zarr

from hydromodpy.config.load import load
from hydromodpy.pipeline.run import run

LENGTH_M = 400.0
K_M_S = 1.0e-4
RECHARGE_M_S = 2.0e-8
EAST_HEAD_M = 5.0

PROJECT = f"""
[geographic]
source_mode = "synthetic"

[geographic.synthetic]
case_id = "boussinesq_strip"

[geographic.synthetic.grid]
length_x = {LENGTH_M}
length_y = 40.0
nx = NX
ny = NY

[geographic.synthetic.topography]
kind = "flat"
base_elevation = 20.0

[domain.depth_model]
kind = "constant_thickness"
thickness = 20.0

[mesh]
engine = "triangle"

[flow]
flow_regime = "REGIME"
param_list = ["K", "Sy"]

[flow.param.K.field]
id = "K"
kind = "homogeneous"
unit = "m/s"
value = {K_M_S}

[flow.param.Sy.field]
id = "Sy"
kind = "homogeneous"
value = 0.1

[flow.bc.east_side]
enabled = true
id = "east_side"
kind = "dirichlet"
application_domain = "east side"
value = {EAST_HEAD_M}
units = "m"

[flow.ic.h]
kind = "custom"
value = "6.0 m"

[flow.sinks_sources.recharge]
enabled = true
values = {RECHARGE_M_S}
units = "m/s"

[simulation]
name = "strip"
TIME
[solver]
backend = "boussinesq"
"""

TRANSIENT_TIME = """
[simulation.time]
start_datetime = 2000-01-01
end_datetime = 2000-01-30
step_value = 10
step_unit = "day"
"""


def _run_project(folder: Path, regime: str, time: str, nx: int = 40) -> Path:
    """Run the strip with `nx` by `nx / 10` grid cells and return its run folder."""
    folder.mkdir(parents=True, exist_ok=True)
    text = PROJECT.replace("REGIME", regime).replace("TIME\n", time)
    file = folder / "project.toml"
    file.write_text(text.replace("NX", str(nx)).replace("NY", str(nx // 10)))
    return run(load(file), folder).folder


@pytest.mark.parametrize(
    ("regime", "time", "periods"),
    [("steady", "", 1), ("transient", TRANSIENT_TIME, 3)],
    ids=["steady", "transient"],
)
def test_a_strip_run_closes_its_water_balance(
    regime: str, time: str, periods: int, scratch: Path
) -> None:
    tables = _run_project(scratch, regime, time) / "tables.parquet"
    balance = pd.read_parquet(tables / "mass_balance.parquet")
    assert len(balance) == periods
    assert float(balance["percent_error"].abs().max()) < 1.0e-3
    budgets = pd.read_parquet(tables / "budgets.parquet")
    exchanged = budgets.groupby("timestep")[["flux_in", "flux_out"]].sum()
    np.testing.assert_allclose(exchanged["flux_in"], exchanged["flux_out"], rtol=1.0e-5)


def _dupuit_error(folder: Path) -> float:
    """Largest gap (m) between the run and the parabola that ends on its fixed-head cells."""
    head = zarr.open(str(folder / "fields.zarr"), mode="r")["head"][-1, 0]
    with np.load(folder / "mesh" / "mesh.npz") as mesh:
        x = mesh["centers"][:, 0]
    free = np.abs(head - EAST_HEAD_M) > 1.0e-6
    x_fixed = float(x[~free].mean())
    exact = np.sqrt(EAST_HEAD_M**2 + RECHARGE_M_S * (x_fixed**2 - x[free] ** 2) / K_M_S)
    return float(np.abs(head[free] - exact).max())


def test_the_steady_strip_run_converges_to_dupuit(scratch: Path) -> None:
    coarse = _dupuit_error(_run_project(scratch / "coarse", "steady", "", nx=40))
    fine = _dupuit_error(_run_project(scratch / "fine", "steady", "", nx=80))
    assert fine < 0.5 * coarse
    assert fine < 0.1
