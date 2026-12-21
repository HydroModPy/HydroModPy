"""Refusals met while a run builds its inputs, one input per row, with code and sentence."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from hydromodpy.config.load import load
from hydromodpy.errors import ConfigError, DataError, HmpError, SolverError
from hydromodpy.pipeline.run import run_file, time_of

PROJECTS = Path(__file__).parents[1] / "scenarios" / "projects"


def project(scratch: Path, name: str) -> Path:
    path = scratch / "project.toml"
    shutil.copy(PROJECTS / name, path)
    return path


@pytest.mark.parametrize(
    ("sets", "error", "code", "part"),
    [
        (
            ("flow.sinks_sources.recharge.first_clim=-1.0",),
            SolverError,
            "E407",
            "writes no EVT package",
        ),
        (('simulation.time.step_value="1 fortnight"',), ConfigError, "E101", "[simulation.time]"),
    ],
)
def test_a_run_refuses_its_inputs(scratch, sets, error, code, part):
    path = project(scratch, "demo_mf6.toml")
    with pytest.raises(error) as caught:
        run_file(path, sets=sets)
    assert caught.value.code == code
    assert str(caught.value).startswith(f"HMPY.{code}: ") and part in str(caught.value)


@pytest.mark.parametrize("name", ["../../x", "a/b", "", "-x"])
def test_a_run_name_that_is_not_a_folder_name_is_refused(scratch, name):
    path = project(scratch, "demo_mf6.toml")
    with pytest.raises(ConfigError) as caught:
        load(path, sets=(f'simulation.name="{name}"',))
    assert caught.value.code == "E101"


@pytest.mark.parametrize("assignment", ["=3", "a..b=3", ".a=3"])
def test_a_set_with_an_empty_key_is_refused(scratch, assignment):
    path = project(scratch, "demo_mf6.toml")
    with pytest.raises(ConfigError) as caught:
        load(path, sets=(assignment,))
    assert str(caught.value).startswith("HMPY.E101: --set")


def test_an_inline_month_step_reads_without_step_unit(scratch):
    path = scratch / "project.toml"
    text = (PROJECTS / "island_transient.toml").read_text()
    path.write_text(
        text.replace('step_value = 1\nstep_unit = "month"\n', 'step_value = "1 month"\n')
    )
    config = load(path)
    assert config.simulation.time.step_unit is None
    assert time_of(config).ends.size == 3


def test_a_reservoir_refuses_a_record_that_starts_after_the_run(scratch):
    import dataclasses

    import numpy as np

    from hydromodpy.call import Call
    from hydromodpy.data.source import Record
    from hydromodpy.model.recharge import native_rates
    from hydromodpy.pipeline.data import data_of
    from hydromodpy.pipeline.mesh import mesh_of
    from hydromodpy.pipeline.run import model_of, solver_of
    from hydromodpy.pipeline.site import site_of
    from hydromodpy.solvers import solve

    config = load(project(scratch, "reservoir_basin.toml"))
    call = Call.local(scratch)
    site = site_of(config.geographic, config.data, call)
    name, options = solver_of(config)
    grid = mesh_of(config.mesh, config.geographic, site, call)
    model = model_of(config, call, site, grid, name, options, data_of(config, site, call))
    stamps = np.datetime64("2003-01-08") + np.arange(30).astype("timedelta64[D]")
    late = Record(stamps=stamps, values=np.ones(30), unit="mm/day", source="test")
    model = dataclasses.replace(model, recharge_native=native_rates(late, model.time))
    with pytest.raises(DataError) as caught:
        solve(model, name, options, call)
    assert caught.value.code == "E206"
    assert "does not cover the run start" in str(caught.value)


def test_a_failed_solve_keeps_its_files_in_the_run_folder(scratch):
    path = project(scratch, "dupuit_fixed_head_1d.toml")
    sets = ('solver.modflow6.runtime.mf6_executable_name="no_such_mf6"',)
    with pytest.raises(SolverError) as caught:
        run_file(path, sets=sets)
    assert caught.value.code == "E403"
    folder = next((scratch / "runs").iterdir())
    assert json.loads((folder / "outcome.json").read_text())["status"] == "failed"
    assert any((folder / "solver").rglob("*.disv"))
    assert not any((scratch / ".hmp" / "work").iterdir())


def test_every_refusal_here_is_an_hmp_error():
    assert issubclass(ConfigError, HmpError) and issubclass(DataError, HmpError)
