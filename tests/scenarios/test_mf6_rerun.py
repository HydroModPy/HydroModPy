"""`rerun` of MODFLOW 6: play the same simulation again with other properties, fast.

A calibration rebuilds the Model with other values of K, Sy or a drain conductance and calls
`solve(new, previous=old)`. Only the packages the change reaches are rewritten in a new
folder by the same writer as `build`, the other inputs are hard links, and the flopy
objects of `old` move to the new Sim, which marks `old` spent: its heads, its means and
its files stay readable, but no rerun starts from it again.
"""

from __future__ import annotations

import dataclasses
import hashlib
import os
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.errors import SolverError
from hydromodpy.model import changed
from hydromodpy.model.boundaries import Drain
from hydromodpy.model.initial import CyclicSpinupStrategy, CyclicStart, SteadyStart
from hydromodpy.model.wells import Well
from hydromodpy.pipeline.prepare import prepare, solver_of
from hydromodpy.solvers import LABEL_FIELDS, solve
from hydromodpy.solvers.modflow6 import flow as mf6
from hydromodpy.solvers.modflow6 import rerun
from hydromodpy.solvers.modflow6 import results as out
from tests.scenarios.test_mf6_packages import built
from tests.small_project import small

INPUT_SUFFIXES = {"disv", "ic", "npf", "sto", "drn", "rcha", "oc", "tdis", "ims", "nam"}
RUNNERS = ("api", "subprocess")

TRANSIENT = ('run.end = "2001-03-31"', "model.recharge.values = [0.8, 0.4, 0.9]")
STEADY = ('run.end = "2001-01-31"', "model.recharge.values = [0.8]")
STEADY_START = (*TRANSIENT, "model.initial.steady = {}")

# one change of the calibration, as a set laid over the base project: (label, extra base, change)
CHANGES = (
    ("K", (), ('model.K = "2e-4 m/s"',)),
    ("Sy", (), ("model.Sy = 0.07",)),
    ("K and Sy", (), ('model.K = "2e-4 m/s"', "model.Sy = 0.07")),
    ("drain conductance", ("model.drain.conductance = 0.01",), ("model.drain.conductance = 0.02",)),
    ("recharge", (), ("model.recharge.values = CHANGE_RCH",)),
)


def cases() -> list[tuple]:
    """Every project x change x runner of the proof matrix."""
    rows = []
    for project, base_sets in (("steady", STEADY), ("transient", TRANSIENT)):
        for label, extra, change in CHANGES:
            rch = "[0.6]" if project == "steady" else "[0.6, 0.5, 1.1]"
            rows.append(
                (
                    project,
                    (*base_sets, *extra),
                    label,
                    tuple(c.replace("CHANGE_RCH", rch) for c in change),
                )
            )
    return [
        (project, base_sets, label, change, runner)
        for project, base_sets, label, change in rows
        for runner in RUNNERS
    ]


def case_ids() -> list[str]:
    return [f"{project}-{label}-{runner}" for project, _, label, _, runner in cases()]


def solved(scratch: Path, folder: str, *sets: str):
    """The (model, solver name, options, call) of the small project with `sets` laid over it."""
    prepared = prepare(small(scratch / folder, *sets))
    name, options = solver_of(prepared.project)
    return prepared.model, name, options, prepared.call


def inputs(folder: Path) -> dict[str, str]:
    """The hash of each input file, without the header line where flopy writes the date."""
    return {
        path.name: hashlib.sha256(path.read_bytes().partition(b"\n")[2]).hexdigest()
        for path in folder.iterdir()
        if path.suffix[1:] in INPUT_SUFFIXES
    }


def snapshot(sim) -> tuple:
    """The arrays and the files of a solved Sim, to prove a rerun leaves them alone."""
    means = sim.native["means"]
    return (
        sim.native["heads"].copy(),
        sim.native["times"].copy(),
        list(sim.native["stamps"]),
        means.shapes,
        means.balance,
        means.seconds.copy(),
        means.step_ends.copy(),
        {name: out.mean_of(sim, name).copy() for name in means.shapes},
        {
            str(path.relative_to(sim.folder)): path.read_bytes()
            for path in sim.folder.rglob("*")
            if path.is_file()
        },
    )


def assert_same_snapshot(after: tuple, before: tuple) -> None:
    for a, b in zip(after, before, strict=True):
        if isinstance(a, np.ndarray):
            np.testing.assert_array_equal(a, b)
        elif isinstance(a, dict):
            assert a.keys() == b.keys()
            for key in a:
                if isinstance(a[key], np.ndarray):
                    np.testing.assert_array_equal(a[key], b[key])
                else:
                    assert a[key] == b[key]
        else:
            assert a == b


def assert_same_run(again, fresh) -> None:
    """The same heads and the same budget terms, bit for bit."""
    np.testing.assert_array_equal(again.native["heads"], fresh.native["heads"])
    np.testing.assert_array_equal(again.native["times"], fresh.native["times"])
    assert again.native["stamps"] == fresh.native["stamps"]
    a, f = again.native["means"], fresh.native["means"]
    assert a.shapes == f.shapes
    assert a.balance == f.balance
    np.testing.assert_array_equal(a.seconds, f.seconds)
    np.testing.assert_array_equal(a.step_ends, f.step_ends)
    for name in a.shapes:
        np.testing.assert_array_equal(out.mean_of(again, name), out.mean_of(fresh, name))


@pytest.fixture
def base(scratch):
    """The demo project, solved once."""
    model, name, options, call = built(scratch, "demo_mf6.toml")
    return solve(model, name, options, call)


@pytest.mark.parametrize("project,base_sets,label,change,runner", cases(), ids=case_ids())
def test_a_rerun_of_one_change_gives_a_new_build_bit_for_bit(
    scratch, project, base_sets, label, change, runner
):
    model, name, options, call = solved(scratch, "base", *base_sets)
    options = options.model_copy(update={"runner": runner})
    other, _, _, _ = solved(scratch, "other", *base_sets, *change)
    old = solve(model, name, options, call)
    before = snapshot(old)
    again = solve(other, name, options, call, previous=old)
    fresh = solve(other, name, options, call)
    assert again.folder not in (old.folder, fresh.folder)
    assert old.native["spent"]  # the rerun served, solve did not build
    assert inputs(again.folder) == inputs(fresh.folder)
    assert_same_run(again, fresh)
    assert_same_snapshot(snapshot(old), before)
    npf = again.native["gwf"].get_package("NPF").filename
    disv = again.native["gwf"].get_package("DISV").filename
    moved = changed(old.model, other) - LABEL_FIELDS
    for pname in rerun.changed_packages(
        other, moved, options
    ):  # each rewritten input broke its link
        name = again.native["gwf"].get_package(pname).filename
        assert not (again.folder / name).samefile(old.folder / name)
    assert npf  # the package names above resolve
    probe = scratch / "probe"
    try:  # when the disk can link, an unchanged input is the same file in both folders
        probe.write_bytes(b"x")
        (scratch / "probe2").hardlink_to(probe)
        assert (again.folder / disv).samefile(old.folder / disv)
    except OSError:
        pass  # the disk cannot link, bring copied
    finally:
        probe.unlink(missing_ok=True)
        (scratch / "probe2").unlink(missing_ok=True)


def test_a_rerun_gives_the_inputs_and_the_heads_of_a_new_build(base):
    before, heads = inputs(base.folder), base.native["heads"].copy()
    previous = base
    for factor in (2.0, 3.0):  # two chained trials from one solved run
        model = dataclasses.replace(base.model, K=base.model.K * factor, Sy=base.model.Sy * 0.9)
        again = solve(model, "modflow6", base.options, base.call, previous=previous)
        fresh = solve(model, "modflow6", base.options, base.call)
        assert again.folder not in (base.folder, fresh.folder)
        assert inputs(again.folder) == inputs(fresh.folder)
        assert_same_run(again, fresh)
        previous = again
    assert inputs(base.folder) == before
    np.testing.assert_array_equal(base.native["heads"], heads)


def test_a_steady_start_is_computed_again_on_the_rewritten_packages(scratch):
    model, name, options, call = solved(scratch, "base", *STEADY_START)
    other, _, _, _ = solved(scratch, "other", *STEADY_START, 'model.K = "2e-4 m/s"')
    old = solve(model, name, options, call)
    before = snapshot(old)
    again = solve(other, name, options, call, previous=old)
    fresh = solve(other, name, options, call)
    assert old.native["spent"]  # the rerun served, solve did not build
    assert inputs(again.folder) == inputs(fresh.folder)
    assert_same_run(again, fresh)
    assert_same_snapshot(snapshot(old), before)


def test_a_storage_change_keeps_the_computed_steady_start(scratch):
    model, name, options, call = solved(scratch, "base", *STEADY_START)
    other, _, _, _ = solved(scratch, "other", *STEADY_START, "model.Sy = 0.07")
    old = solve(model, name, options, call)
    before = snapshot(old)
    again = solve(other, name, options, call, previous=old)
    fresh = solve(other, name, options, call)
    assert_same_run(again, fresh)
    assert_same_snapshot(snapshot(old), before)


def test_a_change_of_a_label_field_alone_is_served(base):
    relabelled = dataclasses.replace(base.model, params={"K": {"catchment": 9.9}})
    again = solve(relabelled, "modflow6", base.options, base.call, previous=base)
    assert base.native["spent"]
    np.testing.assert_array_equal(again.native["heads"], base.native["heads"])
    assert inputs(again.folder) == inputs(base.folder)


def test_a_second_rerun_from_the_same_sim_is_refused_and_the_chain_goes_on(base):
    model = dataclasses.replace(base.model, K=base.model.K * 2.0)
    again = solve(model, "modflow6", base.options, base.call, previous=base)
    with pytest.raises(SolverError, match="already took the flopy objects"):
        mf6.rerun(base, dataclasses.replace(base.model, K=base.model.K * 3.0), base.call)
    third = dataclasses.replace(base.model, K=base.model.K * 3.0)
    chained = solve(third, "modflow6", base.options, base.call, previous=again)
    fresh = solve(third, "modflow6", base.options, base.call)
    assert_same_run(chained, fresh)


def test_a_sim_whose_run_never_ended_gives_none_and_builds(base):
    unrun = solve(base.model, "modflow6", base.options, base.call, build_only=True)
    assert "heads" not in unrun.native
    moved = dataclasses.replace(base.model, K=base.model.K * 2.0)
    assert mf6.rerun(unrun, moved, base.call) is None
    built = solve(moved, "modflow6", base.options, base.call, previous=unrun)
    assert "heads" in built.native


def test_a_change_the_rerun_cannot_hold_needs_a_build(base):
    model = base.model
    drain = next(b for b in model.boundaries if isinstance(b, Drain))
    n = model.grid.n_cells
    tilted = {"angle1": np.full(np.shape(model.K), 10.0)}
    per_cell = model.recharge * (1.0 + 0.1 * np.arange(n) / n)
    for changes in (
        {"K22": model.K * 0.5},
        {"angles": tilted},
        {"K_over_Kv": 2.0},
        {"initial": CyclicStart(CyclicSpinupStrategy(4, 0.01))},
        {"recharge": per_cell},  # by cell instead of uniform
        {"recharge": None},
        {"boundaries": (dataclasses.replace(drain, elevation=drain.elevation + 1.0),)},
        {"boundaries": (dataclasses.replace(drain, cells=drain.cells[::-1]),)},
        {"wells": (Well("w", 0, 0, np.zeros(model.time.ends.size)),)},
    ):
        assert mf6.rerun(base, dataclasses.replace(model, **changes), base.call) is None
    rebuilt = solve(
        dataclasses.replace(model, K22=model.K * 0.5),
        "modflow6",
        base.options,
        base.call,
        previous=base,
    )
    assert "heads" in rebuilt.native
