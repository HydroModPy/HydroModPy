"""What a run does around its solve: windows, twins, scripts, a crash and its resume, a replay."""

from __future__ import annotations

import shutil
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import numpy as np
import pytest

from hydromodpy.call import Call
from hydromodpy.errors import ConfigError, DisplayError, PipelineError, SolverError
from hydromodpy.model.wells import Well
from hydromodpy.pipeline.prepare import prepare
from hydromodpy.pipeline.replay import replay
from hydromodpy.pipeline.run import after_its_twin, run
from hydromodpy.runs.catalog import purge
from hydromodpy.runs.folder import RunFolder, now, reopen, write_outcome
from hydromodpy.runs.identity import edits_between
from hydromodpy.runs.run import open as open_run
from tests.small_project import small


def heads(done) -> np.ndarray:
    return done.dataset()["head"].values


def test_a_run_in_windows_gives_the_run_in_one_piece(scratch):
    whole = run(small(scratch / "whole"))
    last = run(small(scratch / "cut", 'run.chunk="4 months"'))
    chain = last.chain()
    assert [r.name for r in chain] == ["small_w1", "small_w2", "small_w3"]
    np.testing.assert_array_equal(np.concatenate([heads(r) for r in chain]), heads(whole))
    assert [r.provenance()["chain"]["index"] for r in chain] == [1, 2, 3]
    assert chain[1].provenance()["parents"][0]["run_id"] == chain[0].run_id


def test_a_dated_figure_is_drawn_in_the_window_that_holds_its_date(scratch):
    maps = 'figures.draw.map={ time = ["2001-02-10", "2001-06-10"], overlays = [] }'
    one = 'figures.draw.june={ figure = "map", time = "2001-06-10", overlays = [] }'
    raises = 'figures.on_error="raise"'
    last = run(small(scratch, 'run.chunk="4 months"', maps, one, raises))
    drawn = [sorted(f.name for f in (r.path / "figures").glob("*")) for r in last.chain()]
    assert drawn == [["map.png"], ["june.png", "map.png"], []]
    nowhere = 'figures.draw.map={ time = "1990-01-01" }'
    with pytest.raises(DisplayError, match="figure map is not drawn"):
        run(small(scratch, 'run.chunk="4 months"', nowhere, raises))


def test_a_chain_goes_on_from_its_last_completed_window(scratch):
    project = small(scratch, 'run.chunk="4 months"')
    seen = []

    def stop(view):
        seen.append(view)
        if len(seen) == 6:  # the second window has begun
            raise RuntimeError("the power went off")

    with pytest.raises(RuntimeError):
        run(project, on_step=stop)
    first = open_run(scratch / "runs" / "small_w1")
    last = run(project, resume=True)
    assert last.chain()[0].run_id == first.run_id
    assert [r.name for r in last.chain()] == ["small_w1", "small_w2", "small_w3"]


def test_the_same_project_is_not_solved_twice(scratch):
    first = run(small(scratch))
    assert run(small(scratch)).run_id == first.run_id
    assert run(small(scratch, 'study.title="Other words, same water"')).run_id == first.run_id
    slower = small(scratch, "data.network.retries=9", "data.network.river_time_limit=900")
    assert run(slower).run_id == first.run_id  # the network changes no number
    assert run(small(scratch), force=True).name == "small_v2"
    assert run(small(scratch, "model.K=2e-4")).name == "small_v3"


def test_a_run_solved_elsewhere_now_is_refused_and_leaves_no_folder(scratch):
    refused = []

    def ask_again(view):
        with pytest.raises(PipelineError, match="E507") as caught:
            run(small(scratch))
        refused.append(caught.value)

    first = run(small(scratch), on_step=ask_again)
    assert refused and first.status == "completed"
    assert [p.name for p in (scratch / "runs").iterdir()] == ["small"]


def test_a_kept_trial_waits_for_the_run_that_solves_it_now(scratch):
    """Two sessions with one answer: the second said it did not converge, its search had."""
    looks = iter(["E507", "E507", None, "E504"])

    def play():
        if (code := next(looks)) is not None:
            raise PipelineError("another run", code=code)
        return "cal"

    call = Call.local(scratch)
    assert after_its_twin(play, call) == "cal"
    with pytest.raises(PipelineError, match="E504"):  # any other refusal is said at once
        after_its_twin(play, call)


def test_a_failed_solve_names_the_folder_where_its_files_are_now(scratch):
    """The work folder it was solved in is moved into the run, so its path would lead nowhere."""
    with pytest.raises(SolverError, match="read the listing in") as caught:
        run(small(scratch, "solver.outer_maximum=1", "solver.outer_dvclose=1e-12"))
    kept = scratch / "runs" / "small" / "solver" / "model"
    assert str(kept) in str(caught.value)
    assert str(kept) in open_run(scratch / "runs" / "small").outcome()["error"]
    assert (kept / "mfsim.lst").is_file()


def test_a_crashed_run_is_resumed_in_its_folder(scratch):
    project = small(scratch)

    def stop(view):
        raise RuntimeError("the power went off")

    with pytest.raises(PipelineError, match="E504"):
        run(project, resume=True)
    with pytest.raises(RuntimeError):
        run(project, on_step=stop)
    crashed = open_run(scratch / "runs" / "small")
    assert crashed.status == "failed"
    assert "the power went off" in str(crashed.outcome()["error"])
    done = run(project, resume=True)
    assert (done.name, done.status, done.outcome()["attempt"]) == ("small", "completed", 2)
    assert list((done.path / "attempts").iterdir()), "what the first attempt wrote is kept"
    assert done.problems() == []


def test_a_script_changes_the_model_and_the_run_says_it(scratch):
    project = small(scratch)
    model = prepare(project).model
    drier = run(project, model=replace(model, recharge=0.5 * model.recharge))
    asked = run(project)
    assert drier.provenance()["origin"] == "script"
    assert asked.provenance()["origin"] == "project"
    assert drier.provenance()["solution_key"] != asked.provenance()["solution_key"]
    assert np.nanmean(heads(drier)) < np.nanmean(heads(asked))
    again, gaps = replay(drier, Call.local(scratch))
    np.testing.assert_array_equal(heads(again), heads(drier))
    assert max(gaps.values()) == 0.0


def test_a_run_replays_from_its_own_folder(scratch):
    first = run(small(scratch))
    again, gaps = replay(first, Call.local(scratch))
    assert again.name == "small_replay"
    assert {"head", "budget_drain"} <= gaps.keys()
    assert max(gaps.values()) == 0.0


def test_a_run_starts_from_the_last_state_of_another(scratch):
    first = run(small(scratch))
    child = run(small(scratch, 'run.name="child"', 'model.initial={run="small"}'))
    assert child.provenance()["parents"][0]["run_id"] == first.run_id
    with pytest.raises(Exception, match="nobody"):
        run(small(scratch, 'run.name="lost"', 'model.initial={run="nobody"}'))


def test_the_time_of_a_run_is_shared_by_its_steps(scratch):
    call = Call.local(scratch)
    with pytest.raises(SolverError, match="E402"):
        run(small(scratch), replace(call, bounds=replace(call.bounds, seconds=0.05)))


def test_a_run_keeps_what_it_read_and_says_how_to_read_it(scratch):
    done = run(small(scratch, 'study.title="A plane"', 'study.creators=["A. Name"]'))
    assert done.dataset().attrs["title"] == "A plane"
    readme = (done.path / "README.md").read_text()
    assert readme.startswith("# A plane") and "`water_table_altitude`" in readme
    assert done.profile()["path"].str.contains("record").any()


def test_points_are_followed_by_layer_or_by_depth(scratch):
    done = run(
        small(
            scratch,
            "model.layers=3",
            "run.points.top={at=[150, 850]}",
            'run.points.deep={at=[150, 850], depth="25 m"}',
        )
    )
    stations = done.table("stations").set_index("station_id")
    assert dict(stations["layer"]) == {"top": 0, "deep": 2}
    face = stations.loc["deep", "face"]
    np.testing.assert_allclose(
        done.series("groundwater_level", "deep"), heads(done)[:, 2, face], rtol=1e-4
    )
    with pytest.raises(ConfigError, match="under the bottom"):
        run(small(scratch, 'run.name="well"', 'run.points.p={at=[150, 850], depth="80 m"}'))


@pytest.mark.parametrize(
    ("sets", "says"),
    [
        (['model.initial="steady"'], "first_period"),
        (['run.chunk="1 day"'], "period"),
        (['solver.name="boussinesq"', 'solver.driver="none"'], ""),
    ],
)
def test_windows_refuse_what_they_cannot_cut(scratch, sets, says):
    with pytest.raises(ConfigError, match=says):
        run(small(scratch, 'run.chunk="4 months"', *sets))


def test_three_runs_in_three_threads(scratch):
    projects = [small(scratch / str(i)) for i in range(3)]
    with ThreadPoolExecutor(3) as pool:
        found = [heads(r) for r in pool.map(run, projects)]
    np.testing.assert_array_equal(found[0], found[1])
    np.testing.assert_array_equal(found[0], found[2])


def test_two_changes_of_a_script_are_two_solutions(scratch):
    project = small(scratch)
    model = prepare(project).model
    first = run(project, model=replace(model, K_over_Kv=10.0))
    assert run(project, model=replace(model, K_over_Kv=9.0)).name == f"{first.name}_v2"
    rate = np.full(12, -1e-5)
    one, two = ({"wells": (Well(name="w", layer=0, cell=c, rate=rate),)} for c in (5, 6))
    edits = [edits_between(model, replace(model, **wells), ["wells"]) for wells in (one, two)]
    assert edits[0].digest != edits[1].digest, "a plain value of an edited field counts too"
    assert [e.lost for e in edits] == [("wells",), ("wells",)]


def test_a_field_a_script_empties_is_a_change(scratch):
    model = prepare(small(scratch)).model
    well = Well(name="w", layer=0, cell=5, rate=np.full(12, -1e-5))
    model = replace(model, wells=(well,), barriers=(well,))
    dry = edits_between(model, replace(model, wells=()), ["wells"])
    open_ = edits_between(model, replace(model, barriers=()), ["barriers"])
    same = edits_between(model, model, [])
    assert len({dry.digest, open_.digest, same.digest}) == 3
    assert (dry.lost, open_.lost, same.lost) == (("wells",), ("barriers",), ())


def test_a_replay_starts_from_the_same_run(scratch):
    first = run(small(scratch, 'run.name="base"'))
    child = run(small(scratch, 'run.name="child"', 'model.initial={run="base"}'))
    run(small(scratch, 'run.name="base"', "model.K=1e-5"))
    again, gaps = replay(child, Call.local(scratch))
    assert again.provenance()["parents"][0]["run_id"] == first.run_id
    assert max(gaps.values()) == 0.0
    shutil.rmtree(first.path)
    with pytest.raises(PipelineError, match="another one now"):
        replay(child, Call.local(scratch))


def test_every_window_writes_the_exports(scratch):
    sets = [
        'run.chunk="4 months"',
        'export=[{variable="head", format="csv", space="points", deliver_to=["out"]}, '
        '{variable="head", time="2001-06-30", folder="june"}]',
        "run.points.p={at=[150, 850]}",
    ]
    chain = run(small(scratch, *sets)).chain()
    assert [(r.path / "exports" / "head.csv").is_file() for r in chain] == [True] * 3
    assert [(r.path / "exports" / "june").is_dir() for r in chain] == [False, True, False]
    assert sorted(p.parent.name for p in (scratch / "out").rglob("head.csv")) == [
        r.name for r in chain
    ]


def test_a_purged_run_is_not_given_back(scratch):
    project = small(scratch)
    first = run(project)
    assert run(small(scratch, "run.keep_solver_files=true")).name == "small_v2"
    assert run(project).run_id == first.run_id
    purge(first, ["head"])
    assert run(project).name == "small_v2", "the twin that still has its fields"


@pytest.mark.parametrize("moved", [False, True])
def test_a_run_killed_before_its_outcome_is_resumed(scratch, moved):
    folder = scratch / "runs" / "small"
    folder.mkdir(parents=True)
    if moved:
        (folder / "attempts" / "2").mkdir(parents=True)
        write_outcome(RunFolder(folder / "attempts" / "2", "an-id", now(), attempt=2), "failed")
    (folder / "notes.json").write_text("{}")
    done = run(small(scratch), resume=True)
    assert (done.name, done.outcome()["attempt"]) == ("small", 3 if moved else 1)
    assert (folder / "notes.json").is_file()


def test_two_resumes_take_one_folder(scratch):
    folder = scratch / "runs" / "small"
    folder.mkdir(parents=True)
    write_outcome(RunFolder(folder, "an-id", now()), "failed")

    def take(_):
        try:
            return reopen(scratch, "small").attempt
        except PipelineError as error:
            return error.code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(take, range(2)), key=str) == [2, "E504"]
