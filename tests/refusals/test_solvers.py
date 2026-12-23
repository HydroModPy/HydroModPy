"""Refusals of the solvers and of the rules on the flat [solver] options, one input per row."""

from __future__ import annotations

import dataclasses
import sys
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.call import Call
from hydromodpy.config.load import load
from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.grid import Grid
from hydromodpy.mesh.regular import quad_grid
from hydromodpy.model import Model, ModelOptions
from hydromodpy.model.barriers import Barrier
from hydromodpy.model.column import Column
from hydromodpy.model.initial import CyclicSpinupStrategy, CyclicStart, HeadRule
from hydromodpy.pipeline.prepare import prepare
from hydromodpy.solvers import SOLVERS, rules, solve
from hydromodpy.solvers.modflow6 import flow as mf6
from hydromodpy.solvers.modflow_nwt import flow as nwt
from hydromodpy.time import TimeAxis
from tests.small_project import small_file

START = np.datetime64("2003-01-01T00:00:00", "s")
SIDE = 10.0  # m, the side of a cell


def small_model(nrow=1, ncol=5, **changes) -> Model:
    """A flat aquifer of 5 m, K = 1e-4 m/s, on cells of 10 m, one day long."""
    vertices, cells = quad_grid(nrow, ncol, SIDE, SIDE, 0.0, 0.0)
    grid = Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine="regular",
        shape=(nrow, ncol),
        crs="EPSG:2154",
    )
    n, shape = nrow * ncol, (1, nrow * ncol)
    model = Model(
        grid=grid,
        column=Column(
            ground=np.full(n, 10.0),
            top=np.full(n, 10.0),
            botm=np.full(shape, 5.0),
            idomain=np.ones(shape, dtype=np.int32),
        ),
        ground=np.full(n, 10.0),
        K=np.full(shape, 1e-4),
        K33=None,
        Sy=np.full(shape, 0.1),
        Ss=np.full(shape, 1e-5),
        time=TimeAxis(
            start=START,
            ends=np.array([START + np.timedelta64(1, "D")], dtype="datetime64[s]"),
            steady=np.array([False]),
            nstp=np.ones(1, dtype=np.int64),
            tsmult=np.ones(1),
        ),
        recharge=np.full((1, n), 1e-8),
        initial=HeadRule("top"),
    )
    return dataclasses.replace(model, **changes) if changes else model


@pytest.mark.parametrize(
    "change",
    [
        lambda m: dataclasses.replace(m, K=None),
        lambda m: dataclasses.replace(m, K=np.full_like(m.K, np.nan)),
    ],
)
def test_modflow6_refuses_a_model_without_a_k_on_every_cell(change, scratch):
    with pytest.raises(SolverError) as caught:
        mf6.build(change(small_model()), mf6.Options(), Call.local(scratch))
    assert caught.value.code == "E405"
    assert not list(scratch.rglob("*.disv"))


def test_modflow6_refuses_a_catchment_mesh_of_one_cell(scratch):
    model = small_model(ncol=1)
    model = dataclasses.replace(
        model, grid=dataclasses.replace(model.grid, engine="catchment", shape=None)
    )
    with pytest.raises(SolverError, match="catchment") as caught:
        solve(model, "modflow6", mf6.Options(), Call.local(scratch), build_only=True)
    assert caught.value.code == "E407"
    assert not list(scratch.rglob("*.disv"))


def test_the_reservoir_refuses_a_mesh_of_several_cells(scratch):
    with pytest.raises(SolverError) as caught:
        solve(
            small_model(),
            "linear_reservoir",
            SOLVERS["linear_reservoir"].Options(time_constant="30 days"),
            Call.local(scratch),
        )
    assert caught.value.code == "E405"


def test_the_reservoir_refuses_a_time_constant_without_a_unit():
    with pytest.raises(Exception, match="write the unit"):
        SOLVERS["linear_reservoir"].Options(time_constant=30.0)


def test_a_solver_that_cannot_read_the_mesh_is_refused_by_the_rule():
    grid = dataclasses.replace(small_model().grid, engine="voronoi", shape=None)
    text = rules.solver_reads_the_mesh(nwt.Options(), grid)
    assert text is not None and "voronoi" in text
    assert rules.solver_reads_the_mesh(nwt.Options(), small_model().grid) is None


def test_an_unknown_solver_name_is_refused_at_load(scratch):
    project = scratch / "project.toml"
    project.write_text(
        '[site]\nsynthetic = { size = [100.0, 100.0], cells = [5, 5] }\n\n[solver]\nname = "nope"\n'
    )
    with pytest.raises(ConfigError) as caught:
        load(project)
    assert caught.value.code == "E101"
    assert "nope" in str(caught.value)


@pytest.mark.parametrize(
    ("edges", "values"),
    [
        (3, [1e-8, -1e-9]),  # the recharge goes negative at native step 1
        (2, [1e-8, 1e-8]),  # 2 step edges for 2 values
    ],
)
def test_the_reservoir_refuses_its_native_recharge(edges, values):
    from hydromodpy.solvers.reservoir import cut_on_periods

    stamps = START + np.arange(edges).astype("timedelta64[D]")
    with pytest.raises(SolverError) as caught:
        cut_on_periods(stamps, np.array(values), np.array([]), START)
    assert caught.value.code == "E405"


@pytest.mark.skipif(sys.platform == "win32", reason="the fake solver is a shell script")
def test_modflow6_over_its_time_limit_is_killed_with_its_children(scratch):
    import os
    import time

    from hydromodpy.solvers import execute

    fake = scratch / "fake_mf6"
    fake.write_text("#!/bin/sh\nsleep 30\necho normal termination\n")
    fake.chmod(0o755)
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
    fake.chmod(0o755)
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


@pytest.mark.parametrize("name", ["boussinesq", "linear_reservoir"])
def test_a_negative_recharge_is_refused_by_a_solver_without_evapotranspiration(name, scratch):
    """The model turns it into an uptake, which these solvers would drop without a word."""
    file = small_file(scratch)
    file.write_text(file.read_text().replace("0.0, 0.1", "-0.3, 0.1"))
    model = prepare(load(file)).model
    given = {"time_constant": "30 days"} if name == "linear_reservoir" else {}
    with pytest.raises(SolverError, match="E407.*negative recharge.*modflow6 or modflow_nwt"):
        solve(model, name, SOLVERS[name].Options(**given), Call.local(scratch))


def on_one_cell(**changes) -> Model:
    """The Model of a catchment of 1 km2, meshed as one cell."""
    vertices, cells = quad_grid(1, 1, 1000.0, 1000.0, 0.0, 0.0)
    grid = Grid(vertices, cells, vertices[cells].mean(axis=1), engine="catchment", crs="EPSG:2154")
    return dataclasses.replace(small_model(ncol=1), grid=grid, K=None, **changes)


def reservoir_options():
    return SOLVERS["linear_reservoir"].Options(time_constant="30 days")


@dataclasses.dataclass(frozen=True)
class GeneralHead:
    """A boundary no solver of the library reads."""

    cells: np.ndarray


WALL = Barrier("w", np.array([1]), np.array([2]), np.array([0]), np.array([1e-9]))


@pytest.mark.parametrize(
    ("name", "changes", "said"),
    [
        ("modflow_nwt", {"barriers": (WALL,)}, "flow_barriers"),
        ("modflow_nwt", {"K22": np.full((1, 5), 1e-5)}, "k_tensor"),
        ("modflow_nwt", {"angles": {"angle1": np.full((1, 5), 30.0)}}, "k_tensor"),
        ("modflow_nwt", {"initial": CyclicStart(CyclicSpinupStrategy(4, 0.01))}, "cyclic_start"),
        ("modflow_nwt", {"boundaries": (GeneralHead(np.array([1])),)}, "GeneralHead"),
        ("boussinesq", {"rivers": ("a network",)}, "sfr"),
        ("boussinesq", {"lakes": ("a lake",)}, "lake"),
        ("boussinesq", {"boundaries": (GeneralHead(np.array([1])),)}, "GeneralHead"),
        ("modflow6", {"boundaries": (GeneralHead(np.array([1])),)}, "GeneralHead"),
    ],
)
def test_a_model_part_the_solver_would_drop_is_refused(name, changes, said, scratch):
    """A script can give any Model to any solver, after the rules of the project ran."""
    model = small_model(**changes)
    with pytest.raises(SolverError, match=f"{name} does not read {said} ") as caught:
        solve(model, name, SOLVERS[name].Options(), Call.local(scratch), build_only=True)
    assert caught.value.code == "E407"


@pytest.mark.parametrize("start", [HeadRule("custom", 0.01), HeadRule("top_offset", 1.0)])
def test_the_reservoir_refuses_a_start_level_it_does_not_read(start, scratch):
    with pytest.raises(SolverError, match="does not read start_level") as caught:
        solve(
            on_one_cell(initial=start), "linear_reservoir", reservoir_options(), Call.local(scratch)
        )
    assert caught.value.code == "E407"


def test_the_reservoir_refuses_a_model_without_recharge(scratch):
    model = on_one_cell(recharge=None)
    with pytest.raises(SolverError, match=r"set \[model\] recharge") as caught:
        solve(model, "linear_reservoir", reservoir_options(), Call.local(scratch))
    assert caught.value.code == "E405"


@pytest.mark.parametrize(
    ("options", "table", "said"),
    [
        (reservoir_options(), {"initial": {"head": 3.0}}, "start_level"),
        (reservoir_options(), {"initial": {"depth": 1.0}}, "start_level"),
        (SOLVERS["boussinesq"].Options(), {"drain": {"cells": "west"}}, "drain_cells"),
    ],
)
def test_a_project_key_the_solver_would_ignore_is_refused(options, table, said):
    with pytest.raises(SolverError, match=rf"\({said}\)") as caught:
        rules.refuse_the_traits_the_solver_ignores(options, ModelOptions(**table))
    assert caught.value.code == "E407"
