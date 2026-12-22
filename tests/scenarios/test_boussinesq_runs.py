"""A Boussinesq project from its TOML file to its run folder, on a flat strip.

The strip is 400 m long, closed at x = 0 and held at h0 = 5 m at x = L. Under a uniform
recharge R the steady water table is Dupuit's parabola h^2 = h0^2 + R (L^2 - x^2) / K.
Over a transient run the water balance of every period closes. The mesh of a project is
unstructured, where the two-point flux converges to the parabola as the cells shrink.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from hydromodpy.config.load import load
from hydromodpy.pipeline.run import run
from hydromodpy.runs.run import Run

LENGTH_M = 400.0
K_M_S = 1.0e-4
RECHARGE_M_S = 2.0e-8
EAST_HEAD_M = 5.0

PROJECT = f"""
[run]
name = "strip"
regime = "REGIME"
TIME
[site.synthetic]
size = [{LENGTH_M}, 40.0]
cells = [NX, NY]
corner = [0.0, 0.0]
shape = "flat"
base_elevation = 20.0

[mesh]
engine = "triangle"

[model]
thickness = 20.0
K = {K_M_S}
Sy = 0.1
initial = {{ head = "6.0 m" }}
recharge = {{ value = {RECHARGE_M_S}, unit = "m/s" }}

[model.boundaries]
east = {EAST_HEAD_M}

[solver]
name = "boussinesq"
"""

TRANSIENT_TIME = """start = 2000-01-01
end = 2000-01-30
step = "10 day"
"""


def _run_project(folder: Path, regime: str, time: str, nx: int = 40) -> Run:
    """Run the strip with `nx` by `nx / 10` grid cells and return its run."""
    folder.mkdir(parents=True, exist_ok=True)
    text = PROJECT.replace("REGIME", regime).replace("TIME\n", time)
    file = folder / "project.toml"
    file.write_text(text.replace("NX", str(nx)).replace("NY", str(nx // 10)))
    return run(load(file))


@pytest.mark.parametrize(
    ("regime", "time", "periods"),
    [("steady", "", 1), ("transient", TRANSIENT_TIME, 3)],
    ids=["steady", "transient"],
)
def test_a_strip_run_closes_its_water_balance(
    regime: str, time: str, periods: int, scratch: Path
) -> None:
    done = _run_project(scratch, regime, time)
    balance = done.table("mass_balance")
    assert len(balance) == periods
    assert float(balance["percent_error"].abs().max()) < 1.0e-3
    exchanged = done.table("budgets").groupby("timestep")[["flux_in", "flux_out"]].sum()
    np.testing.assert_allclose(exchanged["flux_in"], exchanged["flux_out"], rtol=1.0e-5)


def _dupuit_error(done: Run) -> float:
    """Largest gap (m) between the run and the parabola that ends on its fixed-head cells."""
    head = done.field("head").values[-1, 0]
    x = done.grid().centres[:, 0]
    free = np.abs(head - EAST_HEAD_M) > 1.0e-6
    x_fixed = float(x[~free].mean())
    exact = np.sqrt(EAST_HEAD_M**2 + RECHARGE_M_S * (x_fixed**2 - x[free] ** 2) / K_M_S)
    return float(np.abs(head[free] - exact).max())


def test_the_steady_strip_run_converges_to_dupuit(scratch: Path) -> None:
    coarse = _dupuit_error(_run_project(scratch / "coarse", "steady", "", nx=40))
    fine = _dupuit_error(_run_project(scratch / "fine", "steady", "", nx=80))
    assert fine < 0.5 * coarse
    assert fine < 0.1
