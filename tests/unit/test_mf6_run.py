"""The two ways to run MODFLOW 6: same results, one view per step, limits and errors."""

from __future__ import annotations

import dataclasses
import subprocess
import threading

import numpy as np
import pytest

from hydromodpy.call import Clock, StopRequested, request_stop, stop_flag_of
from hydromodpy.errors import SolverError
from hydromodpy.model.barriers import Barrier
from hydromodpy.model.recharge import Evaporation
from hydromodpy.model.wells import Well
from hydromodpy.runs.zarr_store import FolderStore
from hydromodpy.solvers import forcing
from hydromodpy.solvers.modflow6 import flow as mf6
from hydromodpy.solvers.modflow6 import results as mf6_read
from hydromodpy.solvers.modflow6 import run_modflow
from hydromodpy.store import MemoryStore
from tests.unit.test_mf6_build import SIDE, built, drain, fixed_head, small_model, time_axis

RUNNERS = ("api", "subprocess")


def busy_model():
    """Two layers of 4 x 5 cells, one inactive, with every package of a list or an array."""
    idomain = np.ones((2, 20), dtype=np.int32)
    idomain[:, 7] = 0
    recharge = np.full((2, 20), 3e-8)
    recharge[1] = np.linspace(0.0, 2e-7, 20)
    model = small_model(
        nrow=4,
        ncol=5,
        nlay=2,
        time=time_axis((5.0, 10.0), nstp=3),
        idomain=idomain,
        boundaries=(
            fixed_head([0, 5, 10], [[8.0] * 3, [7.5] * 3], layer=1),
            fixed_head([4], [[7.0], [7.2]], name="stream", where="top"),
            drain([12, 13, 18], 7.6),
        ),
        wells=(Well("w", 1, 16, np.array([-2e-5, -4e-5])),),
        barriers=(Barrier("b", np.array([11]), np.array([12]), np.array([0]), np.array([1e-9])),),
        evaporation=Evaporation(np.full((2, 20), 2e-8), np.full(20, 9.0), 2.0),
    )
    return dataclasses.replace(model, recharge=recharge)


@pytest.mark.parametrize("cadence", ["period", "step"])
def test_both_runners_give_the_same_heads_and_flows(scratch, cadence):
    model = busy_model()
    sims = {}
    for runner in RUNNERS:
        sims[runner] = mf6.run(built(model, scratch, runner=runner, every_step=(cadence == "step")))
    one, two = (sims[runner] for runner in RUNNERS)
    active = np.asarray(model.column.idomain) > 0
    for a, b in zip(one.native["heads"], two.native["heads"], strict=True):
        np.testing.assert_allclose(a[active], b[active], rtol=1e-6)
    names = set(two.native["means"].shapes)
    assert set(one.native["means"].shapes) == names
    assert {
        "budget_constant_head", "budget_drain", "budget_evapotranspiration", "connection_flow",
        "budget_recharge", "saturated_fraction", "budget_storage_elastic", "budget_storage_yield",
        "budget_well", *mf6_read.SPECIFIC_DISCHARGE_FIELDS,
    } == names  # fmt: skip
    for name in names:
        a, b = mf6_read.mean_of(one, name), mf6_read.mean_of(two, name)
        assert a.shape[0] == (6 if cadence == "step" else 2)
        # The two programs may order the operations of the discharge differently.
        tolerance = 3e-3 if name.startswith("specific_discharge") else 1e-6
        assert np.abs(a - b).max() <= tolerance * np.abs(b).max(), name
    stores = [MemoryStore(precision="exact"), MemoryStore(precision="exact")]
    for sim, store in zip((one, two), stores, strict=True):
        mf6.read(sim, store)
    assert stores[0].fields.keys() == stores[1].fields.keys()
    budgets = [store.tables["budgets"] for store in stores]
    assert budgets[0]["term"].tolist() == budgets[1]["term"].tolist()
    np.testing.assert_allclose(budgets[0]["flux_in"], budgets[1]["flux_in"], atol=1e-12)


def front_that_needs_small_steps(recharge=(1e-8, 1e-6, 1e-8)):
    """A recharge a hundred times stronger on the second day, over drains near the surface."""
    recharge = np.repeat(np.array(recharge)[:, None], 5, axis=1)
    model = small_model(
        time=time_axis((1.0,) * len(recharge)), boundaries=(drain(range(5), 9.0, 1e-2),)
    )
    return dataclasses.replace(model, recharge=recharge)


FEW_ITERATIONS = {
    "outer_maximum": 5,
    "backtracking_number": 20,
    "matrix_solver": {"relaxation_theta": 0.8, "relaxation_kappa": 1e-4},
}
"""The preset COMPLEX alone, whose backtracking makes the front fail: the defaults pass it."""


@pytest.mark.parametrize("runner", RUNNERS)
def test_the_saturation_and_the_discharge_can_be_left_out(scratch, runner):
    off = {"save_saturation": False, "save_specific_discharge": False}
    sim = mf6.run(built(small_model(), scratch, runner=runner, **off))
    assert set(sim.native["means"].shapes) == {
        "budget_recharge",
        "budget_storage_elastic",
        "budget_storage_yield",
        "connection_flow",
    }


def test_the_adaptive_step_cuts_a_step_that_fails_with_both_runners(scratch):
    model, runs = front_that_needs_small_steps(), []
    for runner in RUNNERS:
        sim = built(model, scratch, ats=True, runner=runner, **FEW_ITERATIONS)
        runs.append(mf6.run(sim))
    retries = [(s.folder / "mfsim.lst").read_text().count("will be retried") for s in runs]
    assert retries[0] == retries[1] > 0
    api, exe = (sim.native["means"] for sim in runs)
    assert api.step_ends.size > model.time.ends.size
    np.testing.assert_allclose(api.step_ends, exe.step_ends, rtol=1e-12)
    np.testing.assert_allclose(api.seconds, [86400.0] * 3)
    np.testing.assert_allclose(runs[0].native["heads"], runs[1].native["heads"], rtol=1e-9)


def test_a_step_cut_in_the_last_period_needs_the_library(scratch):
    model = front_that_needs_small_steps(recharge=(1e-8, 1e-6))
    api = mf6.run(built(model, scratch, ats=True, **FEW_ITERATIONS))
    assert api.native["means"].step_ends[-1] == pytest.approx(2 * 86400.0)
    exe = built(model, scratch, ats=True, runner="subprocess", **FEW_ITERATIONS)
    with pytest.raises(SolverError, match="stopped at 89856 s of 172800 s") as refusal:
        mf6.run(exe)
    assert refusal.value.code == "E401"


def test_on_step_sees_the_head_of_each_step_read_only(scratch):
    west = fixed_head([0], [[5.0], [6.0]])
    model = small_model(time=time_axis((1.0, 2.0), nstp=2), boundaries=(west,))
    views = []
    sim = mf6.run(built(model, scratch), on_step=views.append)
    np.testing.assert_allclose([v.time for v in views], [43200.0, 86400.0, 172800.0, 259200.0])
    np.testing.assert_allclose([v.dt for v in views], [43200.0, 43200.0, 86400.0, 86400.0])
    assert not any(v.head.flags.writeable for v in views)
    np.testing.assert_allclose(views[-1].head, sim.native["heads"][-1], rtol=1e-12)
    np.testing.assert_allclose(views[1].head, sim.native["heads"][0], rtol=1e-12)


def test_the_stop_flag_ends_a_run_after_its_step(scratch):
    sim = built(small_model(time=time_axis((1.0,) * 3)), scratch)
    sim = dataclasses.replace(
        sim, call=dataclasses.replace(sim.call, stop_flag=stop_flag_of(scratch))
    )
    seen = []

    def stop(view):
        seen.append(view.time)
        request_stop(scratch, "2026-01-01T00:00:00", "test")

    with pytest.raises(StopRequested):
        mf6.run(sim, on_step=stop)
    assert seen == [86400.0]


@pytest.mark.parametrize("runner", RUNNERS)
def test_a_run_over_its_time_is_ended(scratch, runner):
    model = small_model(time=time_axis((1.0,) * 20, nstp=1000))
    sim = built(model, scratch, runner=runner, time_limit="1e-3 s")
    with pytest.raises(SolverError) as refusal:
        mf6.run(sim)
    assert refusal.value.code == "E402"


def test_a_step_that_does_not_converge_is_refused_with_its_period(scratch):
    sim = built(front_that_needs_small_steps(), scratch, **FEW_ITERATIONS)
    with pytest.raises(SolverError, match="no convergence in period 2") as refusal:
        mf6.run(sim)
    assert refusal.value.code == "E401"


def test_an_input_modflow_refuses_says_why(scratch):
    sim = built(small_model(), scratch)
    npf = sim.folder / "model.npf"
    npf.write_text(npf.read_text().replace("BEGIN options", "BEGIN options\n  NOT_AN_OPTION"))
    with pytest.raises(SolverError, match="NOT_AN_OPTION") as refusal:
        mf6.run(sim)
    assert refusal.value.code == "E405"


def test_a_missing_library_is_refused(scratch, monkeypatch):
    monkeypatch.setattr(run_modflow, "bin_dir", lambda: scratch)
    with pytest.raises(SolverError, match="is missing, run") as refusal:
        mf6.run(built(small_model(), scratch))
    assert refusal.value.code == "E403"


def test_two_runs_in_two_threads_give_what_each_gives_alone(scratch):
    models = [small_model(boundaries=(fixed_head([0], [h]),)) for h in (6.0, 9.0)]
    alone = [mf6.run(built(model, scratch)).native["heads"] for model in models]
    together, gate = {}, threading.Barrier(2)

    def work(i):
        sim = built(models[i], scratch)
        gate.wait(timeout=60)
        together[i] = mf6.run(sim).native["heads"]

    threads = [threading.Thread(target=work, args=(i,)) for i in (0, 1)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    for i in (0, 1):
        np.testing.assert_array_equal(together[i], alone[i])


@pytest.mark.parametrize("runner", RUNNERS)
def test_the_profile_of_modflow_goes_to_the_clock(scratch, runner):
    sim = built(small_model(), scratch, profile=True, runner=runner)
    sim = dataclasses.replace(sim, call=dataclasses.replace(sim.call, clock=Clock(on=True)))
    tree = run_modflow.profile_tree(mf6.run(sim).folder / "mfsim.lst")
    paths = [path for path, _, _ in tree]
    assert paths[0] == "Run" and "Run/Initialize" in paths
    assert all(path.rpartition("/")[0] in paths for path in paths[1:])
    assert "mf6/Run" in sim.call.clock.totals


def test_add_profile_hands_the_tree_to_the_clock():
    clock = Clock()
    run_modflow.add_profile(clock, [("Run", 1.0, 1), ("Run/Solve", 0.5, 4)])
    assert clock.totals["mf6/Run/Solve"][:2] == [4, 0.5]


def test_no_process_is_left_when_the_reader_stops_early(scratch, monkeypatch):
    started = []
    popen = subprocess.Popen

    def recorded(*args, **kwargs):
        started.append(popen(*args, **kwargs))
        return started[-1]

    monkeypatch.setattr(run_modflow.subprocess, "Popen", recorded)
    sim = built(small_model(time=time_axis((1.0,) * 50)), scratch)
    steps = run_modflow.library_steps(sim.folder, "model", (1, 5), sim.call)
    next(steps)
    steps.close()
    assert started[0].poll() is not None


# --- a forcing function during the run -------------------------------------------------------


def test_a_forcing_function_sets_the_recharge_of_each_step_and_records_it(scratch):
    west = fixed_head([0], [[8.0], [8.0]])
    model = small_model(time=time_axis((1.0, 2.0), nstp=2), boundaries=(west,))
    seen = []

    def stronger(step):
        seen.append((step.time, step.dt, step.period))
        return {"recharge": step.model.recharge[step.period] * (1.0 + 0.1 * len(seen))}

    sim = mf6.run(built(model, scratch, every_step=True), forcing=stronger)
    assert len(seen) == 4  # two steps in each of the two periods
    assert [s[2] for s in seen] == [0, 0, 1, 1]
    assert sim.applied_forcing is not None and sim.applied_forcing.name == "applied_forcing.npz"
    with np.load(sim.applied_forcing) as record:
        assert sorted(record.files) == sorted(
            f"step{k}/{name}" for k in range(4) for name in ("time", "planned_dt", "dt", "recharge")
        )
        for k in range(4):
            np.testing.assert_allclose(record[f"step{k}/recharge"], 1e-8 * (1.0 + 0.1 * (k + 1)))
            np.testing.assert_allclose(record[f"step{k}/time"], seen[k][0])
    # the recharge term of each solved step is the applied one, m3/s = m/s * the cell area
    # (cell 0 is the fixed head: MODFLOW 6 counts no recharge term on a constant-head cell)
    recharge = mf6_read.mean_of(sim, "budget_recharge")
    for k in range(4):
        np.testing.assert_allclose(
            recharge[k, 0, 1:], 1e-8 * (1.0 + 0.1 * (k + 1)) * SIDE**2, rtol=1e-9
        )


def test_a_function_that_returns_none_gives_the_run_without_one(scratch):
    west = fixed_head([0], [[8.0], [8.0]])
    model = small_model(
        time=time_axis((1.0, 2.0), nstp=2),
        boundaries=(west,),
        wells=(Well("w", 0, 4, np.array([-2e-5, -3e-5])),),
    )
    plain = mf6.run(built(model, scratch))
    none = mf6.run(built(model, scratch), forcing=lambda step: None)
    np.testing.assert_array_equal(none.native["heads"], plain.native["heads"])
    with np.load(none.applied_forcing) as record:  # only the time and dt of each step
        assert sorted(record.files) == sorted(
            f"step{k}/{n}" for k in range(4) for n in ("time", "planned_dt", "dt")
        )


def _recorded_popen(monkeypatch):
    started = []
    popen = subprocess.Popen

    def recorded(*args, **kwargs):
        started.append(popen(*args, **kwargs))
        return started[-1]

    monkeypatch.setattr(run_modflow.subprocess, "Popen", recorded)
    return started


def test_no_process_is_left_when_the_forcing_function_raises(scratch, monkeypatch):
    started = _recorded_popen(monkeypatch)
    calls = []

    def boom(step):
        calls.append(step.time)
        if len(calls) == 2:
            raise ValueError("the function of the user failed")
        return None

    sim = built(small_model(time=time_axis((1.0,) * 5)), scratch)
    with pytest.raises(ValueError, match="the function of the user failed"):
        mf6.run(sim, forcing=boom)
    assert started[0].poll() is not None  # the child blocked on its input is gone
    record = sim.folder / "applied_forcing.npz"  # the run keeps what it did
    assert len(forcing.read_record(record)) == 1


def test_a_run_stopped_by_the_call_with_a_forcing_leaves_no_process(scratch, monkeypatch):
    started = _recorded_popen(monkeypatch)

    def stop(step):
        request_stop(scratch, "2026-01-01T00:00:00", "test")
        return None

    sim = built(small_model(time=time_axis((1.0,) * 5)), scratch)
    sim = dataclasses.replace(
        sim, call=dataclasses.replace(sim.call, stop_flag=stop_flag_of(scratch))
    )
    with pytest.raises(StopRequested):
        mf6.run(sim, forcing=stop)
    assert started[0].poll() is not None


def test_a_time_limit_with_a_forcing_leaves_no_process(scratch, monkeypatch):
    import time

    started = _recorded_popen(monkeypatch)

    def slow(step):  # the callback time does not count in the limit of the run
        time.sleep(1.0)
        return None

    sim = built(small_model(time=time_axis((1.0,) * 20, nstp=100)), scratch, time_limit="0.2 s")
    with pytest.raises(SolverError) as refusal:
        mf6.run(sim, forcing=slow)
    assert refusal.value.code == "E402"
    assert started[0].poll() is not None


def test_the_time_of_the_function_is_not_the_time_of_the_solver():
    import time

    limit = run_modflow._TimeLimit(0.3, lambda: None)
    limit.start()
    limit.pause()
    time.sleep(0.5)  # the function of the user runs
    limit.start()
    assert not limit.passed.is_set() and 0.0 < limit.left <= 0.3
    assert limit.passed.wait(2.0)  # then the solver uses what is left


def test_a_run_replays_its_own_record_and_a_plain_run_forgets_it(scratch):
    west = fixed_head([0], [[8.0]] * 3)
    sim = built(small_model(time=time_axis((1.0,) * 3), boundaries=(west,)), scratch)
    mf6.run(sim, forcing=lambda step: {"recharge": 1.0e-8 * (1.0 + step.period)})
    heads = sim.native["heads"].copy()
    mf6.run(sim, forcing=forcing.replay(sim.applied_forcing))
    np.testing.assert_array_equal(sim.native["heads"], heads)
    assert len(forcing.read_record(sim.applied_forcing)) == 3
    mf6.run(sim)
    assert sim.applied_forcing is None


def test_no_process_is_left_when_the_reader_stops_early_with_a_forcing(scratch, monkeypatch):
    started = _recorded_popen(monkeypatch)
    sim = built(small_model(time=time_axis((1.0,) * 50)), scratch)
    session = run_modflow.open_forcing(sim, lambda step: None, sim.folder)
    steps = run_modflow.library_steps(sim.folder, "model", (1, 5), sim.call, forcing=session)
    next(steps)  # one step asked, answered and solved
    steps.close()
    session.close()
    assert started[0].poll() is not None


def test_a_mesh_of_one_cell_has_no_face_and_its_run_is_stored(scratch):
    """A closed box is a legal model: its face flow is an empty array, in memory and on the disk."""
    model = small_model(ncol=1, time=time_axis((1.0,) * 2), recharge=0.0)
    sim = mf6.run(built(model, scratch))
    memory = MemoryStore()
    folder = FolderStore(
        scratch / "run", "id", n_cells=1, n_layers=1, precision="exact", footer={}, defaults={}
    )
    (scratch / "run").mkdir()
    for store in (memory, folder):
        mf6_read.write(sim, store)
    assert memory.fields["connection_flow"].shape == (2, 0)
    assert folder.root()["connection_flow"].shape == (2, 0)


@pytest.mark.parametrize("runner", RUNNERS)
def test_another_version_of_modflow_is_refused_or_named(scratch, monkeypatch, runner):
    """libmf6 of another version is refused, because its memory may differ; mf6 only warns."""
    monkeypatch.setattr(run_modflow, "MODFLOW_VERSION", "6.0.0")
    sim = built(small_model(), scratch, runner=runner)
    if runner == "subprocess":
        with pytest.warns(UserWarning, match="is MODFLOW 6 .*, HydroModPy is tried with 6.0.0"):
            mf6.run(sim)
        return
    with pytest.raises(SolverError, match='runner = "subprocess"') as refusal:
        mf6.run(sim)
    assert refusal.value.code == "E403"
