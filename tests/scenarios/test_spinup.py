"""The cyclic spin-up of `projects/island_spinup/spinup`: each cycle restarts from the previous one.

The loop runs the window, restarts cycle 1 from cycle 0's final state (its MODFLOW 6
`strt` equals cycle 0's `final_state/head`, bit for bit) and stops when the heads
settle. The result names each cycle and the converged run to point `restart_from` at.
Skipped when the reference snapshot or the shared harness is missing.
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.config.load import load
from hydromodpy.config.schema import project_class
from hydromodpy.model.initial import SpinupOptions
from hydromodpy.pipeline.spinup import cycle_converged, spinup

NOTES = Path("/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21")
ORACLE = NOTES / "oracle"
HARNESS = NOTES / "work" / "L04" / "shared"

CASE = "projects/island_spinup/spinup"


def oracle_ready(case: str) -> bool:
    """Whether the snapshot of the case and the harness are on disk."""
    parts = case.split("/")
    snapshot = ORACLE / "cases" / parts[0] / parts[1]
    return snapshot.is_dir() and (HARNESS / "oracle_run.py").is_file()


def load_case(case: str, scratch: Path, settings: SpinupOptions):
    """(config, project file, call) of the case with the given [spinup] settings.

    The `[spinup]` section is attached by hand when the project schema has no key for
    it; otherwise `load` reads it from the project file itself.
    """
    sys.path.insert(0, str(HARNESS))
    import tomli_w
    from oracle_run import call_of, prepare, sources_of

    path, doc, _gone, raw = prepare(case, scratch)
    if "spinup" in project_class().model_fields:
        config = load(path)
    else:
        doc.pop("spinup", None)
        stripped = scratch / "project_without_spinup.toml"
        stripped.write_bytes(tomli_w.dumps(doc).encode())
        config = load(stripped)
    return (
        config.model_copy(update={"spinup": settings}),
        path,
        call_of(path.parent, raw, sources_of(case)[0]),
    )


def final_head(folder: Path) -> np.ndarray:
    """The final head a cycle's run folder left, in float64."""
    import zarr

    return np.asarray(zarr.open_group(str(folder / "final_state"), mode="r")["head"][:])


def ic_strt(run_folder: Path) -> np.ndarray:
    """The `strt` the MODFLOW 6 simulation of a run started from, read back from its kept files."""
    import flopy

    ic_file = next((run_folder / "solver").rglob("*.ic"))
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
    if not oracle_ready(CASE):
        pytest.skip(f"no reference snapshot or harness for {CASE}")
    settings = SpinupOptions(max_cycles=3, tol_head=0.05, tol_stage=0.05)
    config, path, call = load_case(CASE, scratch, settings)
    before = config.model_dump()
    result = spinup(config, path.parent, call=call)

    assert result.converged
    assert len(result.cycles) >= 2
    first, second = result.cycles[0], result.cycles[1]
    assert first.d_head is None and first.d_stage is None
    assert second.d_head is not None and second.d_head <= settings.tol_head
    assert second.d_stage is not None and second.d_stage <= settings.tol_stage
    for cycle in result.cycles:
        assert (cycle.folder / "final_state" / "head").exists()
        assert (cycle.folder / "outcome.json").is_file()
    assert result.restart_from == str(result.cycles[-1].folder / "fields.zarr")
    assert Path(result.restart_from).is_dir()

    # cycle 1 starts exactly where cycle 0 ended, and cycle 0 starts from the top
    # the input file of MODFLOW 6 is text, so the last digit may move
    assert np.allclose(ic_strt(second.folder), final_head(first.folder), rtol=1e-14, atol=0)
    assert float(np.asarray(ic_strt(first.folder)).std()) > 0.1

    # the loop never assigns on the config it is given
    assert config.model_dump() == before


def test_one_cycle_reports_no_change_and_names_its_store(scratch):
    if not oracle_ready(CASE):
        pytest.skip(f"no reference snapshot or harness for {CASE}")
    settings = SpinupOptions(max_cycles=1, tol_head=0.05, tol_stage=0.05)
    config, path, call = load_case(CASE, scratch, settings)
    result = spinup(config, path.parent, call=call)

    assert not result.converged
    assert len(result.cycles) == 1
    cycle = result.cycles[0]
    assert cycle.d_head is None and cycle.d_stage is None
    assert cycle.folder.name == "spinup_0"
    assert result.restart_from == str(cycle.folder / "fields.zarr")
    assert Path(result.restart_from).is_dir()


def test_two_loops_in_two_threads_on_one_config_get_distinct_cycle_folders(scratch):
    if not oracle_ready(CASE):
        pytest.skip(f"no reference snapshot or harness for {CASE}")
    # two cycles, so the second one runs the restart copy of the loop as well
    settings = SpinupOptions(max_cycles=2, tol_head=0.05, tol_stage=0.05)
    config, path, call = load_case(CASE, scratch, settings)
    before = config.model_dump()
    folders: list[Path] = []
    failures: list[BaseException] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def one_loop() -> None:
        try:
            barrier.wait(timeout=120)  # both threads call spinup at the same time
            result = spinup(config, path.parent, call=call)
            with lock:
                folders.extend(cycle.folder for cycle in result.cycles)
        except BaseException as exc:  # re-raised in the main thread below
            with lock:
                failures.append(exc)

    threads = [threading.Thread(target=one_loop) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    if failures:
        raise failures[0]
    assert config.model_dump() == before
    assert len(folders) == 4  # two cycles per loop
    assert len({folder.name for folder in folders}) == 4
    for folder in folders:
        assert (folder / "final_state" / "head").exists()
