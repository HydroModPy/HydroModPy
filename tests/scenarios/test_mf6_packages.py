"""What a project gives to MODFLOW 6, and what a run gives to the store and to `on_step`."""

from __future__ import annotations

import dataclasses
import re
import shutil
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.config.load import load
from hydromodpy.errors import SolverError
from hydromodpy.model.boundaries import Drain, FixedHead
from hydromodpy.pipeline.prepare import prepare, solver_of
from hydromodpy.pipeline.run import run
from hydromodpy.solvers import solve
from hydromodpy.solvers.modflow6 import results as mf6_read
from tests.small_project import small

PROJECTS = Path(__file__).parent / "projects"


def built(scratch: Path, project: str):
    shutil.copy(PROJECTS / project, scratch / "project.toml")
    prepared = prepare(load(scratch / "project.toml"))
    name, options = solver_of(prepared.project)
    return prepared.model, name, options, prepared.call


def periods(path: Path) -> dict[int, list[list[float]]]:
    """The rows of each BEGIN PERIOD block of a list package file, 1-based as MF6 writes them."""
    out: dict[int, list[list[float]]] = {}
    current = None
    for line in path.read_text().splitlines():
        found = re.match(r"\s*BEGIN period\s+(\d+)", line, re.IGNORECASE)
        if found:
            current = out.setdefault(int(found.group(1)), [])
        elif re.match(r"\s*END period", line, re.IGNORECASE):
            current = None
        elif current is not None and line.strip():
            current.append([float(x) for x in line.split()])
    return out


def test_a_head_and_a_conductance_that_change_get_their_own_period(scratch):
    model, name, options, call = built(scratch, "island_transient.toml")
    assert model.time.ends.size == 3
    cells = np.flatnonzero(np.asarray(model.column.idomain)[0] > 0)[:4]
    head = FixedHead(
        "west_side",
        "west",
        np.zeros(2, dtype=np.int64),
        cells[:2],
        np.array([[1.0, 1.0], [1.0, 1.0], [2.0, 2.5]]),
    )
    drain = Drain(
        np.zeros(2, dtype=np.int64),
        cells[2:],
        np.zeros(2),
        np.array([[1e-3, 1e-3], [3e-3, 3e-3]]),
        np.array([0, 2]),
    )
    model = dataclasses.replace(model, boundaries=(head, drain), recharge_deficit=None)
    sim = solve(model, name, options, call, build_only=True)
    chd = periods(next(Path(sim.folder).glob("*.chd")))
    drn = periods(next(Path(sim.folder).glob("*.drn")))
    assert sorted(chd) == [1, 3]
    assert [row[-1] for row in chd[1]] == [1.0, 1.0]
    assert [row[-1] for row in chd[3]] == [2.0, 2.5]
    assert sorted(drn) == [1, 3]
    assert [row[-1] for row in drn[1]] == [1e-3, 1e-3]
    assert [row[-1] for row in drn[3]] == [3e-3, 3e-3]


def test_on_step_goes_through_solve(scratch):
    model, name, options, call = built(scratch, "island_transient.toml")
    views = []
    sim = solve(model, name, options, call, on_step=views.append)
    assert len(views) == model.time.nstp.sum()
    active = np.asarray(model.column.idomain) > 0
    np.testing.assert_allclose(views[-1].head[active], sim.native["heads"][-1][active])


def test_the_run_folder_is_the_same_when_the_flows_are_written_period_by_period(
    scratch, monkeypatch
):
    def fields(tag: str):
        (scratch / tag).mkdir()
        shutil.copy(PROJECTS / "island_transient.toml", scratch / tag / "project.toml")
        data = run(load(scratch / tag / "project.toml")).dataset()
        return {name: data[name].values for name in data if name.startswith("budget_")}

    whole = fields("whole")
    monkeypatch.setattr(mf6_read, "BLOCK_BYTES", 1)
    by_period = fields("by_period")
    assert set(whole) == set(by_period) >= {"budget_recharge", "budget_drain"}
    for name, array in whole.items():
        assert array.shape[0] == 3
        np.testing.assert_array_equal(by_period[name], array, err_msg=name)


FLASHY = (  # a little Sy under a wet month: the water table reaches many drains in one step
    "model.K=1e-5",
    "model.Sy=0.002",
    "site.synthetic.right_to_left_amplitude=40",
    "model.recharge.values=[0.1, 3.0, 0.0, 4.0, 0.0, 0.0, 0.0, 0.0, 2.0, 3.0, 1.0, 2.0]",
    "solver.outer_maximum=30",
)
PRESET = (  # what COMPLEX gives alone
    "solver.backtracking_number=20",
    "solver.matrix_solver.relaxation_theta=0.8",
    "solver.matrix_solver.relaxation_kappa=1e-4",
)


def test_a_table_that_reaches_its_drains_converges_without_backtracking(scratch):
    """26 of 96 couples of K and Sy failed on the Nancon, where 500 iterations moved 1 % each."""
    with pytest.raises(SolverError, match="E401.*no convergence"):
        run(small(scratch / "preset", *FLASHY, *PRESET))
    assert run(small(scratch / "damped", *FLASHY)).status == "completed"
