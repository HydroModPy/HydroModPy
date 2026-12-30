"""A run whose MODFLOW 6 fails, with each runner: one named error, a failed run, no seal.

The failures are real ones: a step that does not converge, first or later, an input MODFLOW 6
refuses (it ends the process with a Fortran STOP), a solve over its time, a process killed.
"""

from __future__ import annotations

import os
import signal
import threading
import time
from pathlib import Path

import pytest

from hydromodpy.errors import SolverError
from hydromodpy.pipeline.run import run
from hydromodpy.runs.folder import outcome_of, sealed, status_of
from hydromodpy.solvers.modflow6 import flow as mf6
from hydromodpy.solvers.modflow6 import packages
from tests.small_project import small

pytestmark = pytest.mark.parametrize("runner", ["api", "subprocess"])

# one storm month on a dry year: the five outer iterations are enough for every other month
STORM = "model.recharge.values=[0.1, 0.1, 0.1, 0.1, 400.0, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1]"
LONG = ('run.step="1 day"', f"model.recharge.values={[1.0] * 365}")


def refused(scratch: Path, runner: str, *sets: str) -> SolverError:
    """The error of a run that fails, after the checks every failure has to pass."""
    with pytest.raises(SolverError) as raised:
        run(small(scratch, f'solver.runner="{runner}"', *sets))
    folder = scratch / "runs" / "small"
    assert status_of(folder) == "failed" and not sealed(folder)
    assert raised.value.code in str(outcome_of(folder))
    return raised.value


def test_the_first_step_does_not_converge(scratch, runner):
    error = refused(scratch, runner, "solver.outer_maximum=1")
    assert error.code == "E401"


def test_a_later_step_does_not_converge(scratch, runner):
    error = refused(scratch, runner, STORM, "solver.outer_maximum=8")
    assert error.code == "E401"


def test_modflow_refuses_an_input(scratch, runner, monkeypatch):
    write = mf6.write

    def write_a_wrong_word(sim):
        write(sim)
        npf = next(Path(sim.folder).glob("*.npf"))
        npf.write_text(npf.read_text().replace("BEGIN options", "BEGIN options\n  NOT_AN_OPTION"))

    monkeypatch.setattr(mf6, "write", write_a_wrong_word)
    error = refused(scratch, runner)
    assert error.code == "E405" and "NOT_AN_OPTION" in str(error)


def test_the_solve_is_over_its_time(scratch, runner):
    error = refused(scratch, runner, *LONG, 'solver.time_limit="1e-3 s"')
    assert error.code == "E402"


def children() -> set[int]:
    """The processes this one started, from /proc."""
    tasks = Path("/proc/self/task").glob("*/children")
    return {int(pid) for task in tasks for pid in task.read_text().split()}


@pytest.mark.skipif(not Path("/proc/self/task").is_dir(), reason="reads the processes in /proc")
def test_the_process_of_modflow_is_killed(scratch, runner):
    before, killed, over = children(), [], threading.Event()

    def kill_the_first_child():
        while not over.is_set() and not killed:
            for pid in children() - before:
                name = Path(f"/proc/{pid}/cmdline").read_bytes()
                if b"mf6" in name:
                    os.kill(pid, signal.SIGKILL)
                    killed.append(pid)
            time.sleep(0.001)

    watcher = threading.Thread(target=kill_the_first_child)
    watcher.start()
    try:
        error = refused(scratch, runner, *LONG)
    finally:
        over.set()
        watcher.join()
    assert killed and error.code == "E403"


@pytest.mark.parametrize(("xt3d", "said"), [("true", True), ("false", False)])
def test_no_convergence_on_triangles_names_the_full_gradient(scratch, runner, xt3d, said):
    mesh = ('mesh.engine="triangle"', "mesh.cell_size=100", f"solver.xt3d={xt3d}")
    error = refused(scratch, runner, "solver.outer_maximum=1", *mesh)
    assert error.code == "E401"
    assert ('engine = "voronoi"' in str(error)) is said
