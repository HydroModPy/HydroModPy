"""The cyclic spin-up of `[run.spinup]`: each cycle restarts from the previous one.

The loop runs the window, restarts cycle 1 from cycle 0's final state (its MODFLOW 6
`strt` equals cycle 0's `final_state/head`, bit for bit) and stops when the heads
settle. The cycles are runs named `spinup_0`, `spinup_1`...; the run to do next starts
from the last one with `[model] initial = { run = "spinup_1" }`.
"""

from __future__ import annotations

import threading
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.pipeline.spinup import cycle_converged, spinup
from tests.small_project import small


def spinup_project(scratch, *sets: str):
    return small(
        scratch,
        "run.keep_solver_files=true",
        'run.first_period="transient"',
        "run.spinup.tol_head=0.05",
        "run.spinup.tol_stage=0.05",
        *sets,
    )


def final_head(run) -> np.ndarray:
    """The final head a cycle's run folder left, in float64."""
    import zarr

    return np.asarray(zarr.open_group(str(run.path / "final_state.zarr"), mode="r")["head"][:])


def ic_strt(run) -> np.ndarray:
    """The `strt` the MODFLOW 6 simulation of a run started from, read back from its kept files."""
    import flopy

    (ic_file,) = (run.path / "solver").rglob("*.ic")
    sim = flopy.mf6.MFSimulation.load(sim_ws=str(ic_file.parent), verbosity_level=0)
    gwf = sim.get_model(list(sim.model_names)[0])
    return np.asarray(gwf.get_package("ic").strt.array)


CONVERGENCE_CASES = (
    # one row per branch of the convergence rule
    ("tolerance reached", 0.04, 0.04, 0.05, 0.05, True),
    ("head equal to the tolerance", 0.05, 0.01, 0.05, 0.05, False),
    ("stage equal to the tolerance", 0.01, 0.05, 0.05, 0.05, False),
    ("lake set changed", 0.01, None, 0.05, 0.05, False),
    ("first cycle", None, None, 0.05, 0.05, False),
)


@pytest.mark.parametrize(
    ("case", "d_head", "d_stage", "tol_head", "tol_stage", "expected"),
    CONVERGENCE_CASES,
    ids=[c[0] for c in CONVERGENCE_CASES],
)
def test_a_cycle_converges_on_strict_deltas_below_both_tolerances(
    case, d_head, d_stage, tol_head, tol_stage, expected
):
    del case
    assert cycle_converged(d_head, d_stage, tol_head=tol_head, tol_stage=tol_stage) is expected


def test_the_loop_restarts_each_cycle_and_converges(scratch):
    project = spinup_project(scratch, "run.spinup.max_cycles=3")
    before = project.model_dump()
    result = spinup(project)

    assert result.converged
    assert len(result.cycles) >= 2
    first, second = result.cycles[0].run, result.cycles[1].run
    assert result.cycles[0].d_head is None and result.cycles[0].d_stage is None
    assert result.cycles[1].d_head is not None and result.cycles[1].d_head <= 0.05
    assert result.cycles[1].d_stage is not None and result.cycles[1].d_stage <= 0.05
    for cycle in result.cycles:
        assert (cycle.run.path / "final_state.zarr" / "head").exists()
        assert cycle.run.status == "completed"
    assert first.name == "spinup_0" and second.name == "spinup_1"

    # cycle 1 starts exactly where cycle 0 ended, and cycle 0 starts from the top
    # the input file of MODFLOW 6 is text, so the last digit may move
    assert np.allclose(ic_strt(second), final_head(first), rtol=1e-14, atol=0)
    assert float(np.asarray(ic_strt(first)).std()) > 0.1

    # the loop never assigns on the project it is given
    assert project.model_dump() == before


def test_one_cycle_reports_no_change_and_its_run_names_the_restart(scratch):
    project = spinup_project(scratch, "run.spinup.max_cycles=1")
    result = spinup(project)

    assert not result.converged
    assert len(result.cycles) == 1
    cycle = result.cycles[0]
    assert cycle.d_head is None and cycle.d_stage is None
    assert cycle.run.name == "spinup_0"
    assert (cycle.run.path / "final_state.zarr").is_dir()


def test_two_loops_in_two_threads_on_two_projects_claim_distinct_cycle_folders(scratch):
    roots = [scratch / "a", scratch / "b"]
    projects = [
        spinup_project(root, "run.spinup.max_cycles=2", f"model.K={k}")
        for root, k in zip(roots, ("1e-4", "2e-4"), strict=True)
    ]
    before = [project.model_dump() for project in projects]
    folders: list[Path] = []
    failures: list[BaseException] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def one_loop(project) -> None:
        try:
            barrier.wait(timeout=120)  # both threads call spinup at the same time
            result = spinup(project)
            with lock:
                folders.extend(cycle.run.path for cycle in result.cycles)
        except BaseException as exc:  # re-raised in the main thread below
            with lock:
                failures.append(exc)

    threads = [threading.Thread(target=one_loop, args=(project,)) for project in projects]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    if failures:
        raise failures[0]
    assert [project.model_dump() for project in projects] == before
    assert len(folders) == 4  # two cycles per loop
    assert len(set(folders)) == 4  # claim gives each cycle its own folder
    for folder in folders:
        assert (folder / "final_state.zarr" / "head").exists()
