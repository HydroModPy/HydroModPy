"""Refusals of the solvers and of the rules on several sections, one input per row."""

from __future__ import annotations

import dataclasses
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from hydromodpy.call import Call
from hydromodpy.config.load import load
from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.pipeline.data import data_of
from hydromodpy.pipeline.mesh import mesh_of
from hydromodpy.pipeline.run import model_of, solver_of
from hydromodpy.pipeline.site import site_of
from hydromodpy.solvers import SOLVERS, solve

PROJECTS = Path(__file__).parents[1] / "scenarios" / "projects"


def demo_model(scratch: Path):
    shutil.copy(PROJECTS / "demo_mf6.toml", scratch / "project.toml")
    config = load(scratch / "project.toml")
    call = Call.local(scratch)
    site = site_of(config.geographic, config.data, call)
    grid = mesh_of(config.mesh, config.geographic, site, call)
    name, options = solver_of(config)
    step = data_of(config, site, call)
    return model_of(config, call, site, grid, name, options, step), options, call


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (
            lambda m, o: (dataclasses.replace(m, K=np.full_like(m.K, np.nan)), o),
            "E405",
        ),
        (
            lambda m, o: (
                dataclasses.replace(
                    m,
                    lakes=(SimpleNamespace(id="l0", band_runoff_rate=np.zeros(1), forcings={}),),
                    lake_bed={"l0": SimpleNamespace(bed_by_cell={0: 1.0}, area_by_cell={0: 1.0})},
                ),
                o.model_copy(
                    update={"runtime": o.runtime.model_copy(update={"mf6_runner": "subprocess"})}
                ),
            ),
            "E407",
        ),
    ],
)
def test_modflow6_refuses_before_it_writes(change, code, scratch):
    model, options, call = demo_model(scratch)
    model, options = change(model, options)
    with pytest.raises(SolverError) as caught:
        solve(model, "modflow6", options, call, build_only=True)
    assert caught.value.code == code


def test_the_reservoir_refuses_a_mesh_of_several_cells(scratch):
    model, _, call = demo_model(scratch)
    with pytest.raises(SolverError) as caught:
        solve(
            model, "linear_reservoir", SOLVERS["linear_reservoir"].Options(time_constant=30.0), call
        )
    assert caught.value.code == "E405"


def test_a_solver_that_cannot_read_the_mesh_is_refused_at_load(scratch):
    project = scratch / "project.toml"
    shutil.copy(PROJECTS / "reservoir_basin.toml", project)
    with pytest.raises(ConfigError) as caught:
        load(project, sets=('mesh.engine="regular"',))
    assert caught.value.code == "E101"


def test_a_missing_solver_section_is_refused_by_name(scratch):
    project = scratch / "project.toml"
    text = (PROJECTS / "reservoir_basin.toml").read_text()
    text = text.replace("[solver.linear_reservoir]\ntime_constant = 30.0\n", "")
    project.write_text(text)
    with pytest.raises(ConfigError) as caught:
        solver_of(load(project))
    assert caught.value.code == "E102"


def test_a_dem_site_without_a_dem_is_refused(scratch):
    project = scratch / "project.toml"
    shutil.copy(PROJECTS / "demo_mf6.toml", project)
    sets = ('geographic.source_mode="standard"', 'geographic.catchment.kind="dem"')
    config = load(project, sets=sets)
    with pytest.raises(ConfigError) as caught:
        site_of(config.geographic, config.data, Call.local(scratch))
    assert caught.value.code == "E102"


@pytest.mark.parametrize(
    ("edges", "values"),
    [
        (3, [1e-8, -1e-9]),  # the recharge goes negative at native step 1
        (2, [1e-8, 1e-8]),  # 2 step edges for 2 values
    ],
)
def test_the_reservoir_refuses_its_native_recharge(edges, values, scratch):
    from hydromodpy.solvers.reservoir import cut_on_periods

    stamps = np.datetime64("2000-01-01") + np.arange(edges).astype("timedelta64[D]")
    with pytest.raises(SolverError) as caught:
        cut_on_periods(stamps, np.array(values), np.array([]), stamps[0])
    assert caught.value.code == "E405"


@pytest.mark.skipif(sys.platform == "win32", reason="the fake solver is a shell script")
def test_modflow6_over_its_time_limit_is_killed_with_its_children(scratch):
    import os
    import time

    from hydromodpy.solvers import execute

    fake = scratch / "fake_mf6"
    fake.write_text("#!/bin/sh\nsleep 30\necho normal termination\n")
    os.chmod(fake, 0o755)
    started = time.monotonic()
    with pytest.raises(SolverError) as caught:
        execute([fake], scratch, Call.local(scratch), 0.5, "MODFLOW 6")
    assert caught.value.code == "E402"
    assert time.monotonic() - started < 10.0


@pytest.mark.skipif(sys.platform == "win32", reason="the fake solver is a shell script")
def test_a_stop_of_the_call_kills_the_binary(scratch):
    import os
    import subprocess
    import time

    from hydromodpy.call import StopRequested, stop_flag_of
    from hydromodpy.solvers import execute

    fake = scratch / "fake_nwt"
    fake.write_text("#!/bin/sh\nsleep 30\necho normal termination\n")
    os.chmod(fake, 0o755)
    flag = stop_flag_of(scratch)
    flag.parent.mkdir(parents=True, exist_ok=True)
    flag.write_text(
        '{"schema": "hydromodpy.stop.v1", "at": "2026-12-21T00:00:00Z", "host": "test"}'
    )
    call = Call.bounded(scratch, stop_flag=flag)
    started = time.monotonic()
    with pytest.raises(StopRequested):
        execute([fake], scratch, call, None, "MODFLOW-NWT")
    assert time.monotonic() - started < 10.0
    # the process group of the binary is gone
    gone = subprocess.run(["pgrep", "-f", str(fake)], capture_output=True)
    assert gone.returncode != 0, "the stopped binary is still running"
