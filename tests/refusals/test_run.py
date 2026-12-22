"""Refusals met while a run builds its inputs, one input per row, with code and sentence."""

from __future__ import annotations

import dataclasses
import json
import shutil
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.call import Call
from hydromodpy.config.load import load, read_assignments
from hydromodpy.data.source import Record
from hydromodpy.errors import ConfigError, DataError, HmpError, SolverError
from hydromodpy.model.recharge import native_rates
from hydromodpy.pipeline.prepare import prepare, solver_of, time_of
from hydromodpy.pipeline.run import run
from hydromodpy.solvers import solve

PROJECTS = Path(__file__).parents[1] / "scenarios" / "projects"


def project(scratch: Path, name: str) -> Path:
    path = scratch / "project.toml"
    shutil.copy(PROJECTS / name, path)
    return path


@pytest.mark.parametrize(
    ("sets", "error", "code", "part"),
    [
        (('run.step="1 fortnight"',), ConfigError, "E101", "[run]"),
    ],
)
def test_a_run_refuses_its_inputs(scratch, sets, error, code, part):
    path = project(scratch, "demo_mf6.toml")
    with pytest.raises(error) as caught:
        run(load(path, set=read_assignments(sets)))
    assert caught.value.code == code
    assert str(caught.value).startswith(f"HMPY.{code}: ") and part in str(caught.value)


@pytest.mark.parametrize("name", ["../../x", "a/b", "", "-x"])
def test_a_run_name_that_is_not_a_folder_name_is_refused(scratch, name):
    path = project(scratch, "demo_mf6.toml")
    with pytest.raises(ConfigError) as caught:
        load(path, set=read_assignments([f'run.name="{name}"']))
    assert caught.value.code == "E101"


@pytest.mark.parametrize(
    ("assignment", "part"),
    [
        ("=3", "'' is not a key"),
        ("a..b=3", "'a..b' is not a key"),
        (".a=3", "'.a' is not a key"),
        ("run.x", "--set 'run.x' has no '='"),
    ],
)
def test_a_set_that_is_no_key_path_is_refused(scratch, assignment, part):
    path = project(scratch, "demo_mf6.toml")
    with pytest.raises(ConfigError) as caught:
        load(path, set=read_assignments((assignment,)))
    assert str(caught.value).startswith(f"HMPY.E101: {part}")


def test_an_inline_month_step_reads_without_a_separate_unit(scratch):
    config = load(project(scratch, "island_transient.toml"))
    assert config.run.step == "1 month"
    assert time_of(config.run).ends.size == 3


def test_a_reservoir_refuses_a_record_that_starts_after_the_run(scratch):
    config = load(project(scratch, "reservoir_basin.toml"))
    prepared = prepare(config)
    name, options = solver_of(config)
    model = prepared.model
    stamps = np.datetime64("2003-01-08") + np.arange(30).astype("timedelta64[D]")
    late = Record(stamps=stamps, values=np.ones(30), unit="mm/day", source="test")
    model = dataclasses.replace(model, recharge_native=native_rates(late, model.time))
    with pytest.raises(DataError) as caught:
        solve(model, name, options, Call.local(scratch))
    assert caught.value.code == "E206"
    assert "does not cover the run start" in str(caught.value)


def test_a_failed_solve_keeps_its_files_in_the_run_folder(scratch, monkeypatch):
    monkeypatch.setenv("HMP_BIN", str(scratch / "no_bin"))
    path = project(scratch, "dupuit_fixed_head_1d.toml")
    sets = ('solver.runner="subprocess"',)
    with pytest.raises(SolverError) as caught:
        run(load(path, set=read_assignments(sets)))
    assert caught.value.code == "E403"
    folder = next((scratch / "runs").iterdir())
    assert json.loads((folder / "outcome.json").read_text())["status"] == "failed"
    assert any((folder / "solver").rglob("*.disv"))
    assert not any((scratch / ".hmp" / "work").iterdir())


def test_every_refusal_here_is_an_hmp_error():
    assert issubclass(ConfigError, HmpError) and issubclass(DataError, HmpError)
