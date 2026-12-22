"""A calibration of the small project, played end to end: sessions, runs, stop, phases.

One module fixture builds the project (a plane of 100 cells, a drain, a discharge record) and
plays one session of three trials in this process. The tests then ask the same question again,
ask for more trials, another seed or another method, play at three processes, stop a session
from `on_trial`, kill the parent of a session, play two phases, keep runs, promote a trial,
replay `found/`, and read the warnings. The network chain (K on the mapped streams, then Sy on
the discharge, on a 20 x 20 mesh) is a second fixture.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from hydromodpy.api.verbs import run_of
from hydromodpy.calibration.journal import lines_of, open_session
from hydromodpy.call import StopRequested, request_stop
from hydromodpy.config.load import load
from hydromodpy.errors import CalibrationError, TerrainError
from hydromodpy.pipeline.calibrate import calibrate, promote
from hydromodpy.pipeline.run import run
from tests.small_project import TEXT, small, small_file, write_record

CLONE = Path(__file__).resolve().parents[2]

CAL = """
[data.discharge]
sources=[{ source = "file", path = "discharge", unit = "m3/s" }]
[calibration]
name="cal"
method="random_search"
uncertainty=false
[calibration.parameters.K]
bounds=["1e-6 m/s","1e-3 m/s"]
scale="log"
[calibration.targets.q]
observed="data.discharge"
metric="rmse"
"""

DAYS = pd.date_range("2001-01-01", "2001-12-31")
RECORD = pd.Series(0.01 + 0.002 * np.sin(np.arange(365) / 29), DAYS)


def _root() -> Path:
    base = Path(os.environ.get("HMP_TEST_SCRATCH_ROOT", Path.home() / ".cache/hmp-test-scratch"))
    folder = base / uuid.uuid4().hex[:12]
    folder.mkdir(parents=True)
    return folder


@pytest.fixture(scope="module")
def project():
    """The small project with a discharge record and a [calibration] of one parameter."""
    root = _root()
    small_file(root)
    write_record(root, "discharge", "m3/s", {"Q1": (500.0, 500.0, RECORD)})
    file = root / "project.toml"
    file.write_text(file.read_text() + CAL)
    return root


@pytest.fixture(scope="module")
def session(project):
    """One session of three trials, played in this process."""
    return calibrate(small(project), max_trials=3, parallel=1)


def _profile(session) -> pd.DataFrame:
    return pd.read_parquet(session.path / "profile.parquet")


def _solves(session) -> int:
    row = _profile(session).set_index("path").loc["trial/solve"]
    return int(row["count"])


def _calibrated(done) -> set[str]:
    """The parameters a run says a calibration found."""
    table = done.table("parameters")
    assert (table["calibrated"] == (table["origin"] == "calibrated")).all()
    return set(table.loc[table["calibrated"], "param_name"])


def test_the_answer_becomes_a_run_without_a_new_solve(session, project):
    lines = list(lines_of(session.path))
    assert _solves(session) == len(lines) == 3  # the run of the answer added no solve
    assert len(session.runs()) == 1  # keep = "best" by default
    name = next(iter(session.runs()))
    done = run_of(project / "runs" / name)
    assert _calibrated(done) == {"K"}
    assert done.score(observed=RECORD, metric="rmse") == pytest.approx(
        session.document["best"]["cost"], rel=1e-9
    )


def test_the_profile_sums_the_trials(session):
    profile = _profile(session).set_index("path")
    assert profile.loc["trial", "count"] == 3
    assert profile.loc["trial/solve", "count"] == 3
    assert profile.loc["trial/score", "count"] == 3


def test_the_same_question_gives_the_completed_session_back(session, project):
    again = calibrate(small(project), max_trials=3, parallel=1)
    assert again.path == session.path and again.status == "completed"
    assert again.values == session.values
    assert _solves(again) == 3  # nothing was solved again


def test_more_trials_find_the_points_already_solved(session, project):
    more = calibrate(small(project), max_trials=5, parallel=1)
    assert more.path.name == "cal_v2"
    known = {line["trial"]: line["known"] for line in lines_of(more.path)}
    assert known == {1: True, 2: True, 3: True, 4: False, 5: False}
    assert _solves(more) == 2  # only the two new points were solved
    assert more.values == session.values  # the best trial is the same


def test_another_seed_and_another_method_find_the_points_already_solved(project):
    grid = calibrate(small(project), method={"name": "grid", "points": 3}, max_trials=3, parallel=1)
    assert _solves(grid) == 3
    other_seed = calibrate(
        small(project), method={"name": "grid", "points": 3}, max_trials=3, seed=42, parallel=1
    )
    # a grid does not draw from the seed: the same two points, both read back
    assert all(line["known"] for line in lines_of(other_seed.path))
    assert not (other_seed.path / "profile.parquet").is_file()  # nothing was solved
    simplex = calibrate(small(project), method="scipy_nelder_mead", max_trials=4, parallel=1)
    known = [line["known"] for line in lines_of(simplex.path) if line["trial"] == 1]
    assert known == [True]  # the simplex starts at the middle of the bounds, a point of the grid


def test_the_best_trial_at_one_and_at_three_processes_is_the_same(session, project):
    three = calibrate(small(project), max_trials=3, parallel=3, force=True)
    assert three.status == "completed"
    assert three.values == session.values
    assert three.document["best"]["cost"] == pytest.approx(session.document["best"]["cost"])
    costs = {(round(t["K"], 12), t["cost"]) for t in session.trials().to_dict("records")}
    other = {(round(t["K"], 12), t["cost"]) for t in three.trials().to_dict("records")}
    assert costs == other


def test_a_stop_from_on_trial_leaves_aborted_and_the_same_call_goes_on(project):
    folder = project / "sessions" / "stopme"

    def stop_at_two(line):
        if line["trial"] == 2:
            request_stop(folder, at="now", host="test")

    with pytest.raises(StopRequested, match="stop requested at now"):
        calibrate(
            small(project, 'calibration.name="stopme"'),
            max_trials=6,
            parallel=1,
            on_trial=stop_at_two,
        )
    stopped = open_session(folder)
    assert stopped.status == "aborted"
    assert "stop requested" in stopped.document["error"]
    work = project / ".hmp" / "work"
    assert not (work.is_dir() and list(work.glob("trials-*")))  # no work folder is left
    gone_on = calibrate(small(project, 'calibration.name="stopme"'), max_trials=6, parallel=1)
    assert gone_on.status == "completed"
    assert len(list(lines_of(gone_on.path))) == 6


KILLED = """
import sys
from pathlib import Path

sys.path.insert(0, {clone!r})
from tests.small_project import small
from hydromodpy.pipeline.calibrate import calibrate

calibrate(small(Path(sys.argv[1])), parallel=2, max_trials=40)
"""


def _children_of(pid: int) -> list[int]:
    try:
        task = Path(f"/proc/{pid}/task/{pid}/children")
        return [int(word) for word in task.read_text().split()]
    except (OSError, ValueError):
        return []


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def test_a_killed_parent_leaves_no_process(project):
    root = project / "killed"
    root.mkdir()
    small_file(root)
    write_record(root, "discharge", "m3/s", {"Q1": (500.0, 500.0, RECORD)})
    file = root / "project.toml"
    file.write_text(file.read_text() + CAL.replace('name="cal"', 'name="killed"'))
    script = root / "killed.py"
    script.write_text(KILLED.format(clone=str(CLONE)))
    env = {
        **os.environ,
        "PYTHONPATH": str(CLONE),
        "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
    }
    process = subprocess.Popen([sys.executable, str(script), str(root)], env=env)
    try:
        deadline = time.monotonic() + 60
        children = []
        while time.monotonic() < deadline:
            children = _children_of(process.pid)
            if len(children) >= 2:  # the two processes of the trials are up
                break
            time.sleep(0.2)
        assert len(children) >= 2, "the trials never started their processes"
        os.kill(process.pid, signal.SIGKILL)
        process.wait(timeout=30)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and any(_alive(pid) for pid in children):
            time.sleep(0.2)
        assert not any(_alive(pid) for pid in children)  # the processes ended with their parent
        session = open_session(root / "sessions" / "killed")
        assert session.status == "dead"
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=30)


# -- two phases on the mapped streams, then Sy on the discharge -----------------------------------------

NET = """
[data.discharge]
sources=[{ source = "file", path = "discharge", unit = "m3/s" }]
[data.hydrography]
sources=[{ source = "file", path = "streams.gpkg" }]
[calibration]
name="{name}"
uncertainty=false
[calibration.parameters.K]
bounds=["1e-6 m/s","1e-3 m/s"]
scale="log"
[calibration.parameters.Sy]
bounds=[0.02,0.14]
[calibration.targets.streams]
observed="data.hydrography"
metric="distance_gap"
[calibration.targets.q]
observed="data.discharge"
metric="nse"
[[calibration.phases]]
name="conductivity"
parameters=["K"]
targets=["streams"]
regime="steady"
set={ "model.recharge" = "0.65 mm/day" }
method="bisection"
[[calibration.phases]]
name="storage"
after="conductivity"
parameters=["Sy"]
targets=["q"]
method={ name = "grid", points = 3 }
max_trials=3
"""

SIZE = 20
NET_TEXT = (
    TEXT.replace("30 m", "5 m")
    .replace("cells = [10, 10]", f"cells = [{SIZE}, {SIZE}]")
    .replace("right_to_left_amplitude = 5", "right_to_left_amplitude = 20")
)


@pytest.fixture(scope="module")
def network():
    """A 20 x 20 mesh with its mapped streams, drawn from the release of a steady run."""
    import geopandas as gpd
    from shapely.geometry import LineString

    root = _root()
    small_file(root, NET_TEXT)
    truth = run(small(root, 'run.name="truth"', "model.K='2e-5 m/s'", "model.Sy=0.08"))
    flat = run(
        small(
            root,
            'run.name="mean"',
            "model.K='2e-5 m/s'",
            'run.regime="steady"',
            'model.recharge="0.65 mm/day"',
        )
    )
    q = truth.table("timeseries")
    q = q[(q.variable == "discharge") & (q.station_id == "catchment")]
    ser = pd.Series(q.value.to_numpy(), pd.to_datetime(q.time).dt.tz_localize(None))
    ser = pd.Series(
        ser.to_numpy()[np.searchsorted(ser.index.values, DAYS.values, side="right")], DAYS
    )
    write_record(root, "discharge", "m3/s", {"Q1": (500.0, 500.0, ser)})
    data, xy = flat.dataset(), flat.grid().centres
    cell = (1000.0 / SIZE) ** 2
    wet = np.flatnonzero(
        flat.field("groundwater_release").values[-1] > 0.02 * data.attrs["mean_recharge_m_s"] * cell
    )
    to = data["descent_receiver"].values.astype(int)
    gpd.GeoDataFrame(
        geometry=[LineString([xy[c], xy[to[c]]]) for c in wet if to[c] >= 0], crs="EPSG:2154"
    ).to_file(root / "streams.gpkg")
    return root, ser


def test_two_phases_one_after_the_other(network):
    root, ser = network
    file = root / "project.toml"
    file.write_text(file.read_text() + NET.replace("{name}", "two"))
    session = calibrate(small(root), parallel=1)
    assert session.status == "completed"
    assert [(p["name"], p["status"]) for p in session.document["phases"]] == [
        ("conductivity", "completed"),
        ("storage", "completed"),
    ]
    assert session.values["K"] == pytest.approx(2e-5, rel=0.05)  # the K of the truth run
    assert session.values["Sy"] == pytest.approx(0.08, abs=0.07)  # the Sy of the truth run
    assert sorted(p.name for p in (session.path / "found").iterdir()) == [
        "conductivity.toml",
        "storage.toml",
    ]
    replayed = run(load(session.path / "found" / "storage.toml"))
    kept = run_of(root / "runs" / next(iter(session.runs())))
    assert _calibrated(kept) == {"K", "Sy"}  # each by its own phase
    np.testing.assert_allclose(replayed.field("head").values, kept.field("head").values, rtol=1e-6)
    assert replayed.score(observed=ser, metric="nse") == pytest.approx(
        kept.score(observed=ser, metric="nse")
    )


NOCONV = (
    "[calibration]\n"
    'name="nc"\nmethod="scipy_nelder_mead"\nmax_trials=2\n'
    "[calibration.parameters.K]\n"
    'bounds=["1e-6 m/s","1e-3 m/s"]\nscale="log"\n'
    "[calibration.targets.q]\n"
    'observed="data.discharge"\nmetric="rmse"\n'
    "[[calibration.phases]]\n"
    'name="first"\nparameters=["K"]\ntargets=["q"]\nmethod="scipy_nelder_mead"\nmax_trials=2\n'
    "[[calibration.phases]]\n"
    'name="second"\nafter="first"\nparameters=["K"]\ntargets=["q"]\n'
    'method={ name = "grid", points = 2 }\nmax_trials=2\n'
)


def test_a_phase_that_does_not_converge_skips_the_one_that_depends_on_it(project):
    file = project / "noconv.toml"
    head = (project / "project.toml").read_text().split("[calibration]")[0]
    file.write_text(head + NOCONV)
    session = calibrate(load(file), parallel=1)
    assert session.status == "partial"
    assert [(p["name"], p["status"]) for p in session.document["phases"]] == [
        ("first", "partial"),
        ("second", "skipped"),
    ]
    assert "did not end by its own rule" in session.document["phases"][1]["says"]


def test_keep_all_and_keep_two(project):
    for name, keep, expected in (("keepall", '"all"', 3), ("keep2", "2", 2)):
        file = project / f"{name}.toml"
        file.write_text(
            (project / "project.toml")
            .read_text()
            .replace('name="cal"', f'name="{name}"')
            .replace('method="random_search"', 'method={ name = "grid", points = 3 }\nmax_trials=3')
            .replace("uncertainty=false", f"uncertainty=false\nkeep={keep}")
        )
        session = calibrate(load(file), parallel=1)
        assert session.status == "completed"
        assert len(session.runs()) == expected


def test_promote_makes_a_run_of_any_trial(session, project):
    done = promote(session, 1)
    assert _calibrated(done) == {"K"}
    line = next(line for line in lines_of(session.path) if line["trial"] == 1)
    assert done.score(observed=RECORD, metric="rmse") == pytest.approx(line["cost"], rel=1e-9)


def test_fixed_range_says_how_much_the_fitted_values_move(project):
    file = project / "fixed.toml"
    file.write_text(
        (project / "project.toml")
        .read_text()
        .replace('name="cal"', 'name="fixed"')
        .replace('method="random_search"', 'method={ name = "grid", points = 2 }\nmax_trials=2')
        .replace("uncertainty=false", 'fixed_range={ "model.Sy" = [0.01, 0.2] }')
    )
    session = calibrate(load(file), parallel=1)
    whys = [line["why"] for line in lines_of(session.path)]
    assert "model.Sy at its low end" in whys and "model.Sy at its high end" in whys
    sentences = session.document["phases"][0]["uncertainty"]["sentences"]
    assert any("the fitted values move" in text for text in sentences)


def test_the_double_use_of_a_file_is_warned(project):
    file = project / "double.toml"
    file.write_text(
        (project / "project.toml")
        .read_text()
        .replace('name="cal"', 'name="dbl"')
        .replace('method="random_search"', 'method={ name = "grid", points = 2 }\nmax_trials=2')
        + '[data.groundwater_level]\nsources=[{ source = "file", path = "discharge", unit = "m" }]\n'
        '[data.lake_level]\nsources=[{ source = "file", path = "discharge", unit = "m" }]\n'
        '[calibration.targets.h]\nobserved="data.groundwater_level"\nvariable="head"\nmetric="rmse"\n'
        '[[calibration.phases]]\nname="all"\nparameters=["K"]\ntargets=["h"]\n'
    )
    session = calibrate(load(file), parallel=1)
    assert session.status == "completed"
    assert session.document["warnings"], "the double use of the record is not warned"
    assert any("does not show" in text for text in session.document["warnings"])


def test_the_recharge_moving_with_a_parameter_beside_a_network_warns(network):
    root, _ = network
    text = NET_TEXT.replace(
        'values = [1.0, 0.4, 0.9, 1.6, 0.2, 0.0, 0.1, 0.0, 0.5, 1.2, 1.4, 0.7]\nunit = "mm/day"',
        'value = 0.65\nunit = "mm/day"',
    )
    file = root / "rech.toml"
    file.write_text(
        text
        + """
[data.hydrography]
sources=[{ source = "file", path = "streams.gpkg" }]
[calibration]
name="rech"
method={ name = "grid", points = 2 }
max_trials=4
uncertainty=false
[calibration.parameters.K]
bounds=["1e-6 m/s","1e-3 m/s"]
scale="log"
[calibration.parameters.R]
key="model.recharge.value"
bounds=[0.2, 2.0]
[calibration.targets.streams]
observed="data.hydrography"
metric="distance_gap"
[[calibration.phases]]
name="both"
parameters=["K","R"]
targets=["streams"]
regime="steady"
"""
    )
    session = calibrate(load(file), parallel=1)
    assert session.status == "completed"
    assert any("the streams tell the ratio K / R" in text for text in session.document["warnings"])


@pytest.mark.parametrize("processes", [1, 2])
def test_a_trial_over_its_limit_fails_and_a_roomy_limit_changes_nothing(project, processes):
    def limited(limit: str, name: str):
        file = project / f"{name}{processes}.toml"
        text = (
            (project / "project.toml")
            .read_text()
            .replace('name="cal"', f'name="{name}{processes}"')
        )
        file.write_text(
            text.replace('method="random_search"', f'method="random_search"\ntrial_limit="{limit}"')
        )
        return calibrate(load(file), max_trials=2, parallel=processes)

    with pytest.raises(CalibrationError, match=r"none of the 2 trials.*(more than|over) 0\.001 s"):
        limited("0.001 seconds", "short")
    session = limited("5 minutes", "roomy")
    assert session.status == "completed"
    # the project a session keeps holds the limit too, and it is read again
    assert promote(session, trial=1).status == "completed"


def test_a_period_without_a_year_is_refused_before_the_search(network):
    root, _ = network
    file = root / "season.toml"
    file.write_text(
        NET_TEXT
        + """
[data.hydrography]
sources=[{ source = "file", path = "streams.gpkg" }]
[calibration]
name="season"
method={ name = "grid", points = 2 }
period=["2001-03-01", "2001-06-30"]
[calibration.parameters.K]
bounds=["1e-6 m/s","1e-3 m/s"]
scale="log"
[calibration.targets.streams]
kind="network"
observed="data.hydrography"
"""
    )
    with pytest.raises(TerrainError, match="HMPY.E1002.*complete calendar years"):
        calibrate(load(file), parallel=1)
