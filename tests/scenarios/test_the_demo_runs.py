"""The demo runs end to end, by a script and by `hmp run`, and the two runs agree.

Then the transient island (3 monthly MODFLOW 6 periods) and the linear reservoir of the
basin run the same way and close their water balance.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np

from hydromodpy.config.load import load
from hydromodpy.pipeline.run import run
from hydromodpy.runs.catalog import query

PROJECTS = Path(__file__).parent / "projects"


def test_the_demo_runs_by_script_and_by_the_command_line(scratch):
    shutil.copy(PROJECTS / "demo_mf6.toml", scratch / "project.toml")
    by_script = run(load(scratch / "project.toml"))
    assert by_script.status == "completed"
    done = subprocess.run(
        [sys.executable, "-m", "hydromodpy", "run", "project.toml", "--force"],
        cwd=scratch,
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert done.returncode == 0, done.stderr
    by_command = Path(
        next(line.split()[1] for line in done.stdout.splitlines() if line.startswith("run "))
    )
    assert by_command.name == "demo_mf6_v2"
    assert by_command != by_script.path
    assert by_script.status == "completed"
    assert by_script.field("head").shape == (1, 1, 400)
    np.testing.assert_array_equal(
        by_script.field("head").values, run(load(scratch / "project.toml")).field("head").values
    )
    from hydromodpy.runs.run import open as open_run

    assert np.array_equal(by_script.field("head").values, open_run(by_command).field("head").values)
    balance = by_script.table("mass_balance")
    assert abs(balance["percent_error"].iloc[0]) < 0.1
    budgets = by_script.table("budgets")
    assert sorted(budgets["term"].unique()) == [
        "budget_drain",
        "budget_recharge",
        "budget_storage_elastic",
        "budget_storage_yield",
    ]
    assert any((by_script.path / "solver").rglob("*.disv"))
    runs = query(scratch, "select count(distinct run_id) as n from budgets")
    assert int(runs["n"].iloc[0]) == 2


def test_the_transient_island_runs_three_monthly_periods(scratch):
    shutil.copy(PROJECTS / "island_transient.toml", scratch / "project.toml")
    done = run(load(scratch / "project.toml"))
    h = done.field("head")
    assert h.shape[0] == 3
    assert np.isfinite(h.values).all()
    balance = done.table("mass_balance")
    assert len(balance) == 3
    assert balance["percent_error"].abs().max() < 1.0


def test_the_linear_reservoir_holds_its_steady_storage(scratch):
    shutil.copy(PROJECTS / "reservoir_basin.toml", scratch / "project.toml")
    done = run(load(scratch / "project.toml"))
    storage = done.series("reservoir_storage").to_numpy()
    assert storage.size == 20
    assert np.allclose(storage, 1.5e-3 / 86400.0 * 30.0 * 86400.0, rtol=1e-12)
    checks = done.table("checks")
    assert set(checks["solver"]) == {"linear_reservoir"}
    assert checks["value"].abs().max() < 1e-9
