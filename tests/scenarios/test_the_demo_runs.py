"""The demo runs end to end, by a script and by `hmp run`, and the two runs agree.

Then the transient island (3 monthly MODFLOW 6 periods) and the linear reservoir of the
basin run the same way and close their water balance.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from hydromodpy.pipeline.run import run_file
from hydromodpy.runs.index import index, query

PROJECTS = Path(__file__).parent / "projects"


def head(folder: Path) -> np.ndarray:
    import zarr

    return np.asarray(zarr.open_group(str(folder / "fields.zarr"), mode="r")["head"][:])


def outcome(folder: Path) -> str:
    return json.loads((folder / "outcome.json").read_text())["status"]


def test_the_demo_runs_by_script_and_by_the_command_line(scratch):
    shutil.copy(PROJECTS / "demo_mf6.toml", scratch / "project.toml")
    by_script = run_file(scratch / "project.toml").folder
    done = subprocess.run(
        [sys.executable, "-m", "hydromodpy", "run", "project.toml"],
        cwd=scratch,
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert done.returncode == 0, done.stderr
    by_command = Path(done.stdout.strip().splitlines()[-1])
    assert by_command.name == "demo_mf6_v2"
    assert outcome(by_script) == outcome(by_command) == "completed"
    assert head(by_script).shape == (1, 1, 400)
    assert np.array_equal(head(by_script), head(by_command))
    balance = pd.read_parquet(by_script / "tables.parquet" / "mass_balance.parquet")
    assert abs(balance["percent_error"].iloc[0]) < 0.1
    budgets = pd.read_parquet(by_script / "tables.parquet" / "budgets.parquet")
    assert list(budgets["component"]) == ["storage_ss", "storage_sy", "drain", "recharge"]
    assert (by_script / "solver" / "demo_mf6" / "demo_mf6.disv").is_file()
    index(scratch)
    runs = query(scratch, "select count(distinct sim_id) as n from budgets")
    assert int(runs["n"].iloc[0]) == 2


def test_the_transient_island_runs_three_monthly_periods(scratch):
    shutil.copy(PROJECTS / "island_transient.toml", scratch / "project.toml")
    folder = run_file(scratch / "project.toml").folder
    h = head(folder)
    assert h.shape[0] == 3
    assert np.isfinite(h[np.isfinite(h)]).all()
    balance = pd.read_parquet(folder / "tables.parquet" / "mass_balance.parquet")
    assert len(balance) == 3
    assert balance["percent_error"].abs().max() < 1.0


def test_the_linear_reservoir_holds_its_steady_storage(scratch):
    shutil.copy(PROJECTS / "reservoir_basin.toml", scratch / "project.toml")
    folder = run_file(scratch / "project.toml").folder
    series = pd.read_parquet(folder / "tables.parquet" / "timeseries.parquet")
    storage = series[series["variable"] == "reservoir_storage"]["value"].to_numpy()
    assert storage.size == 20
    assert np.allclose(storage, 1.5e-3 / 86400.0 * 30.0 * 86400.0, rtol=1e-12)
    metrics = pd.read_parquet(folder / "tables.parquet" / "metrics.parquet")
    assert set(metrics["station_id"]) == {"flow_main::linear_reservoir"}
    assert metrics["value"].abs().max() < 1e-9
