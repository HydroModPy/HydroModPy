"""A calibration asked again after something moved, and what a session keeps of each answer."""

from __future__ import annotations

import os
import re
import signal
import threading
import time
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from hydromodpy.api.verbs import run_of
from hydromodpy.calibration.journal import lines_of, open_session
from hydromodpy.calibration.report import why_not_completed
from hydromodpy.campaign.calibrate import calibrate as calibrate_sites
from hydromodpy.config.load import load
from hydromodpy.errors import CalibrationError, DisplayError, PipelineError, UsageError
from hydromodpy.pipeline.calibrate import calibrate, promote
from hydromodpy.pipeline.run import run
from hydromodpy.runs.label import label
from tests.small_project import TEXT, small_file, write_record

DAYS = pd.date_range("2001-01-01", "2001-12-31")
RECORD = pd.Series(0.01 + 0.002 * np.sin(np.arange(365) / 29), DAYS)
RATES = "values = [1.0, 0.4, 0.9, 1.6, 0.2, 0.0, 0.1, 0.0, 0.5, 1.2, 1.4, 0.7]"
MONTHLY = pd.Series(
    np.repeat(
        [1.0, 0.4, 0.9, 1.6, 0.2, 0.0, 0.1, 0.0, 0.5, 1.2, 1.4, 0.7],
        DAYS.days_in_month[DAYS.day == 1],
    ),
    DAYS,
)
CAL = """
[data.discharge]
sources=[{ source = "file", path = "discharge", unit = "m3/s" }]
[calibration]
name="cal"
method={ name = "grid", points = 3 }
max_trials=3
uncertainty=false
[calibration.parameters.K]
bounds=["1e-6 m/s","1e-3 m/s"]
scale="log"
[calibration.targets.q]
observed="data.discharge"
metric="rmse"
"""
PHASE = '[[calibration.phases]]\nname="p"\nparameters=["K"]\ntargets=["q"]\n'


@pytest.fixture
def made(tmp_path_factory):
    """A project on disk, from its [calibration] and its text."""

    def make(cal: str = CAL, text: str = TEXT, record: pd.Series = RECORD) -> Path:
        root = tmp_path_factory.mktemp("again")
        small_file(root, text)
        write_record(root, "discharge", "m3/s", {"Q1": (500.0, 500.0, record)})
        file = root / "project.toml"
        file.write_text(file.read_text() + cal)
        return root

    return make


def project(root: Path):
    return load(root / "project.toml")


def stops_at(number: int):
    def look(line: dict) -> None:
        if line["trial"] == number:
            raise RuntimeError("stop here")

    return look


def width_of(session) -> dict:
    return session.document["phases"][0]["uncertainty"]["widths"]["K"]


def test_a_session_that_goes_on_reads_no_series_of_the_old_data(made):
    """The rain is corrected between the stop and the next call: the width is the one of the new rain."""
    cal = CAL.replace("uncertainty=false", "uncertainty=true")
    cal = (
        '[data.recharge]\nsources=[{ source = "file", path = "recharge", unit = "mm/day" }]\n' + cal
    )
    text = TEXT.split("[model.recharge]")[0]
    roots = [made(cal, text), made(cal, text)]
    for root, factor in zip(roots, (1.0, 1.5), strict=True):
        write_record(root, "recharge", "mm/day", {"R1": (500.0, 500.0, factor * MONTHLY)})
    with pytest.raises(RuntimeError, match="stop here"):
        calibrate(project(roots[0]), on_trial=stops_at(3))
    write_record(roots[0], "recharge", "mm/day", {"R1": (500.0, 500.0, 1.5 * MONTHLY)})
    gone_on, fresh = (calibrate(project(root)) for root in roots)
    assert gone_on.path.name == "cal" and gone_on.values == fresh.values
    assert width_of(gone_on) == width_of(fresh)
    best = fresh.document["best"]["trial"]
    pd.testing.assert_frame_equal(gone_on.series(best), fresh.series(best))


def test_a_longer_record_does_not_lose_the_session(made):
    root = made(CAL.replace("uncertainty=false", "uncertainty=true"), record=RECORD[:200])
    with pytest.raises(RuntimeError, match="stop here"):
        calibrate(project(root), on_trial=stops_at(3))
    write_record(root, "discharge", "m3/s", {"Q1": (500.0, 500.0, RECORD)})
    assert width_of(calibrate(project(root)))["kind"] == "interval"


def test_a_metric_whose_body_changed_is_another_question(made, tmp_path, monkeypatch):
    """The processes import the metric, so the new body is the one they play."""
    module = tmp_path / "gap_of_mine.py"
    module.write_text("def gap(sim, obs):\n    return float(abs(sim.mean() - obs.mean()))\n")
    monkeypatch.syspath_prepend(tmp_path)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    root = made(CAL.replace('"rmse"', '"gap_of_mine:gap"'))
    first = calibrate(project(root), parallel=2)
    assert calibrate(project(root), parallel=2).path == first.path
    module.write_text("def gap(sim, obs):\n    return float(abs(sim.max() - obs.max()))\n")
    second = calibrate(project(root), parallel=2)
    assert second.path != first.path
    assert not any(line["known"] for line in lines_of(second.path))
    assert second.document["best"]["cost"] != first.document["best"]["cost"]


def test_a_start_state_solved_again_is_another_question(made):
    text = TEXT.replace('first_period = "steady"\n', "").replace(
        "drain = true", 'drain = true\ninitial = { run = "spin" }'
    )
    root = made(CAL, text)
    for depth in ("0 m", "20 m"):
        set_ = {"run.mode": "simulation", "run.name": "spin", "model.initial": {"depth": depth}}
        run(load(root / "project.toml", set=set_), force=True)
        session = calibrate(project(root))
        if depth == "0 m":
            first = session
    assert first.path.name == "cal" and session.path.name == "cal_v2"


def test_the_answer_is_a_run_of_its_own_session(made):
    """A run by hand has the solution of the answer, and says nothing of a calibration."""
    root = made()
    run(
        load(
            root / "project.toml",
            set={"run.mode": "simulation", "run.name": "mine", "model.K": 10**-4.5},
        )
    )
    session = calibrate(project(root))
    (name,) = session.runs()
    assert name == "cal" and session.document["best"]["cases"]["site"]["run"] == "cal"
    assert run_of(root / "runs" / name).manifest()["facts"]["calibration"]["session"] == "cal"
    # asked once more, the session finds its own run and makes no other
    again = calibrate(project(root), force=True)
    (name,) = again.runs()
    assert run_of(root / "runs" / name).manifest()["facts"]["calibration"]["session"] == "cal_v2"


def test_a_search_cut_too_early_gives_no_width_outside_its_bounds(made):
    """The record is a hundred times the recharge, no K fits it, and two trials end the search."""
    cal = CAL.replace('method={ name = "grid", points = 3 }\nmax_trials=3\nuncertainty=false',
        'method="scipy_nelder_mead"\nmax_trials=2\nfixed_range={ "model.Sy" = [0.01, 0.2] }')  # fmt: skip
    session = calibrate(project(made(cal, record=100.0 * RECORD)))
    row = session.document["phases"][0]
    assert row["status"] == "partial"
    width = row["uncertainty"]["widths"]["K"]
    assert 1e-6 <= width["low"] <= session.values["K"] <= width["high"] <= 1e-3
    assert width["kind"] == "none"
    assert "the data do not place it between its bounds, 1e-06 and 0.001" in session.report()
    assert not re.search(r"e[+-]\d{3}|\binf\b", session.report())


def test_values_not_given_to_the_next_phases_are_still_the_answer(made):
    session = calibrate(project(made(CAL + PHASE + "keep_fixed=false\n")))
    assert session.values == session.document["phases"][0]["best"]["values"]
    assert "model.K" in session.table().columns


def test_keep_given_by_the_caller_wins_over_the_phase(made):
    session = calibrate(project(made(CAL + PHASE + 'keep="all"\n')), keep="none")
    assert session.runs() == {}


def test_a_run_that_cannot_be_made_leaves_the_values(made, monkeypatch):
    import hydromodpy.pipeline.trial as trial

    def broken(*_, **__):
        raise RuntimeError("no room left")

    root = made()
    with monkeypatch.context() as patch:
        patch.setattr(trial, "record_solved", broken)
        session = calibrate(project(root))
    assert session.status == "partial" and session.values
    assert any(
        "the run cal could not be made: RuntimeError: no room" in w
        for w in session.document["warnings"]
    )
    assert "a run could not be made" in session.report()
    said = why_not_completed(session.document)  # what the terminal says: the search did converge
    assert "every search ended by its own rule, but the run cal could not be made" in said
    again = calibrate(project(root))
    assert (again.path, again.status, list(again.runs())) == (session.path, "completed", ["cal"])


def test_the_answer_waits_for_the_run_that_solves_it_now(made, monkeypatch):
    """The flow kept for the run is gone after the refusal, so the answer is solved again."""
    import hydromodpy.pipeline.trial as trial

    whole, looks = trial.record_solved, []

    def busy(*args, **keys):
        looks.append(args[1])  # the flow of the trial, None when there is none
        if len(looks) == 1:
            raise PipelineError("t is computing the same solution now", code="E507")
        return whole(*args, **keys)

    monkeypatch.setattr(trial, "record_solved", busy)
    session = calibrate(project(made()))
    assert (session.status, list(session.runs())) == ("completed", ["cal"])
    assert looks[0] is not None and looks[1] is None


def test_a_trial_of_a_phase_that_did_not_end_is_not_promoted(made):
    root = made()
    with pytest.raises(RuntimeError, match="stop here"):
        calibrate(project(root), on_trial=stops_at(1))
    stopped = open_session(root / "sessions" / "cal")
    with pytest.raises(UsageError, match="the phase all did not end, calibrate again"):
        promote(stopped, 1, phase="all")


def test_a_solver_key_of_a_plausible_range_stays_in_its_solves(made):
    """The closures are so loose that their solves fail. The ones on Sy come after, and hold."""
    ranges = [
        '"model.Sy" = [0.01, 0.2]',
        '"solver.outer_dvclose" = [0.5, 1.0], "model.Sy" = [0.01, 0.2]',
    ]
    found = []
    for text in ranges:
        cal = CAL.replace("uncertainty=false", f"fixed_range={{ {text} }}")
        shifts = calibrate(project(made(cal))).document["phases"][0]["uncertainty"]["shifts"]
        found.append([shift for shift in shifts if shift["parameter"] == "model.Sy"])
    assert len(found[0]) == 2 and found[0] == found[1]


@pytest.mark.parametrize("bounds", ['["0.2 mm/day","2 mm/day"]', "[0.2, 2.0]"])
@pytest.mark.parametrize("rate", ['value = 0.65\nunit = "mm/day"', 'value = "0.65 mm/day"'])
def test_a_rate_is_searched_in_its_unit_and_given_in_si(made, bounds, rate):
    if bounds[1] != '"' and "unit" not in rate:
        pytest.skip("a bare rate without a unit in its table is refused")
    cal = CAL.replace(
        '[calibration.parameters.K]\nbounds=["1e-6 m/s","1e-3 m/s"]\nscale="log"',
        f'[calibration.parameters.R]\nkey="model.recharge.value"\nbounds={bounds}',
    )
    text = TEXT.replace(f'{RATES}\nunit = "mm/day"', rate)
    assert text != TEXT
    root = made(cal, text)
    session = calibrate(project(root))
    low, high = (session.document["phases"][0]["parameters"]["R"][end] for end in ("low", "high"))
    assert (low, high) == pytest.approx((0.2e-3 / 86400, 2e-3 / 86400))
    assert low <= session.values["R"] <= high
    found = load(session.path / "found" / "all.toml", set={"run.name": "by_hand"})
    assert run(found).name == "cal"  # the file gives the very solution of the answer


@pytest.mark.skipif(os.name == "nt", reason="reads /proc")
def test_processes_killed_while_they_wait_do_not_fail_the_session(made):
    def children() -> list[int]:
        tasks = Path(f"/proc/{os.getpid()}/task").iterdir()
        return [int(pid) for task in tasks for pid in (task / "children").read_text().split()]

    before = set(children())

    def kill_the_idle(line: dict) -> None:
        if line["trial"] == 3:
            for pid in set(children()) - before:
                os.kill(pid, signal.SIGKILL)
            time.sleep(0.5)

    session = calibrate(project(made()), parallel=2, on_trial=kill_the_idle)
    assert (session.status, list(session.runs())) == ("completed", ["cal"])


SITES = """
[sites]
table="sites.csv"
[calibration]
name="s"
method={ name = "grid", points = 30 }
max_trials=30
uncertainty=false
[calibration.parameters.K]
bounds=["1e-6 m/s","1e-4 m/s"]
scale="log"
[calibration.targets.head]
observed=[0.0]
variable="head"
cell=[0,5,8]
metric="rmse"
accuracy="0.01 m"
"""


def test_nothing_goes_on_once_a_site_failed(tmp_path):
    """One site cannot converge: the others end with it, and write nothing after."""
    steady = TEXT.replace('step = "1 month"\nfirst_period = "steady"', 'regime = "steady"')
    small_file(tmp_path, steady.replace(RATES, "value = 0.8") + SITES)
    head = "site,calibration.targets.head.observed,solver.outer_maximum,solver.inner_maximum"
    rows = [
        f'{name},"[2{k}.0]",{n},{n}'
        for k, (name, n) in enumerate((("a", 1), ("b", 500), ("c", 500)))
    ]
    (tmp_path / "sites.csv").write_text("\n".join([head, *rows]) + "\n")
    before = threading.active_count()
    with pytest.raises(CalibrationError, match="none of the 5 trials gave a score"):
        calibrate_sites(load(tmp_path / "project.toml"), parallel=3)
    journal = tmp_path / "sessions" / "s" / "trials.jsonl"
    lines = journal.read_text()
    assert threading.active_count() == before
    time.sleep(1.0)
    assert journal.read_text() == lines and len(lines.splitlines()) < 90
    assert open_session(journal.parent).status == "failed"
    assert not list((tmp_path / ".hmp" / "work").glob("trials-*"))


def test_a_site_may_compare_its_own_days(tmp_path):
    write_record(tmp_path, "discharge", "m3/s", {"Q1": (500.0, 500.0, RECORD)})
    header = "site,calibration.period"
    rows = ['a,"[""2001-01-01"", ""2001-03-31""]"', 'b,"[""2001-01-01"", ""2001-12-31""]"']
    (tmp_path / "sites.csv").write_text("\n".join([header, *rows]) + "\n")
    small_file(tmp_path, TEXT + '\n[sites]\ntable="sites.csv"\n' + CAL)
    session = calibrate_sites(load(tmp_path / "project.toml"))
    sizes = session.document["phases"][0]["sites"]
    assert [sizes[site]["targets"][site]["q"] for site in "ab"] == [3, 12]


SPLIT = CAL.replace(
    'metric="rmse"\n',
    'metric="nse"\nperiod=["2001-01-01","2001-08-31"]\ncheck_period=["2001-09-01","2001-12-31"]\n',
)


def test_the_run_of_the_answer_holds_its_scores_on_both_periods(made):
    root = made(SPLIT)
    session = calibrate(project(root))
    done = run_of(root / "runs" / next(iter(session.runs())))
    rows = done.table("metrics").set_index("window_role")
    assert list(rows.index) == ["calibration", "check"]
    assert list(rows["n_samples"]) == [8, 4]
    for role, period in (
        ("calibration", ("2001-01-01", "2001-08-31")),
        ("check", ("2001-09-01", "2001-12-31")),
    ):
        assert rows.loc[role, "value"] == pytest.approx(
            done.score(observed=RECORD, metric="nse", period=period), rel=1e-6
        )
        assert tuple(map(str, rows.loc[role, ["window_start", "window_end"]])) == period
    assert label(done).name == "evaluated"


def test_days_a_former_phase_was_fitted_on_are_no_check(made):
    """The first phase reads the whole year, so the second one has no day left to check on."""
    phases = (
        '[calibration.targets.year]\nobserved="data.discharge"\nmetric="rmse"\n'
        "[calibration.parameters.Sy]\nbounds=[0.02,0.2]\n"
        '[[calibration.phases]]\nname="one"\nparameters=["K"]\ntargets=["year"]\n'
        '[[calibration.phases]]\nname="two"\nparameters=["Sy"]\ntargets=["q"]\nafter="one"\n'
    )
    root = made(SPLIT + phases)
    session = calibrate(project(root))
    done = run_of(root / "runs" / next(iter(session.runs())))
    assert done.manifest()["facts"]["calibration"]["windows"] == [
        ["2001-01-01", "2001-08-31"],
        ["2001-01-01", "2001-12-31"],
    ]
    assert label(done).name == "calibrated"


FIGURES = """
[figures]
on_error = "raise"
[figures.draw.too_early]
figure = "map"
time = "1990-01-01"
"""


def test_a_figure_that_fails_leaves_the_session_and_its_run_complete(made):
    root = made(CAL + FIGURES)
    with pytest.raises(DisplayError, match="figure too_early is not drawn"):
        calibrate(project(root))
    session = open_session(root / "sessions" / "cal")
    assert (session.status, list(session.runs())) == ("completed", ["cal"])
    # another figure is drawn in the kept run, and nothing is solved
    small_file(root, TEXT)
    file = root / "project.toml"
    file.write_text(
        file.read_text() + CAL + "[figures]\nreport = true\n[figures.draw.hydrograph]\n"
    )
    again = calibrate(project(root))
    assert again.path == session.path
    assert (root / "runs" / "cal" / "figures" / "hydrograph.png").is_file()
    assert (root / "runs" / "cal" / "figures" / "report.html").is_file()
    assert "<img" in (session.path / "figures" / "report.html").read_text(encoding="utf-8")


# -- the dates a dry cell loses -------------------------------------------------------------------

WELL = pd.Series(23.2 + 0.1 * np.sin(np.arange(365) / 29), DAYS)
DRYING = """
[solver]
newton = false
[data.groundwater_level]
sources=[{ source = "file", path = "groundwater_level", unit = "m" }]
[calibration]
name="cal"
method={ name = "grid", points = 2 }
max_trials=2
uncertainty=false
[calibration.parameters.K]
bounds=["1e-5 m/s","1e-3 m/s"]
scale="log"
[calibration.targets.h]
observed="data.groundwater_level"
metric="rmse"
"""


def drying(root: Path, target: str = "") -> Path:
    """An aquifer of 2 m with a well at its top: at the high K the well dries in May."""
    small_file(root, TEXT.replace('thickness = "30 m"', 'thickness = "2 m"'))
    write_record(root, "groundwater_level", "m", {"W1": (50.0, 500.0, WELL)})
    file = root / "project.toml"
    file.write_text(file.read_text() + DRYING + target)
    return root


def test_the_dates_a_dry_cell_loses_are_counted_and_said(tmp_path):
    session = calibrate(project(drying(tmp_path)), parallel=1)
    (low, high) = [line["cases"]["site"]["sizes"]["h"] for line in lines_of(session.path)]
    assert (low, high) == (12, 4)
    # the wet months left at the high K fit the record better than the whole year at the low one
    assert session.document["phases"][0]["best"]["trial"] == 2
    assert any("4 of the 12 observations of h" in text for text in session.document["warnings"])
    kept = run_of(tmp_path / "runs" / next(iter(session.runs()))).table("metrics")
    assert kept["n_samples"].tolist() == [4]


def test_a_trial_that_loses_too_many_dates_fails_and_the_search_goes_on(tmp_path):
    session = calibrate(project(drying(tmp_path, "min_samples=6\n")), parallel=1)
    phase = session.document["phases"][0]
    assert phase["best"]["trial"] == 1
    assert list(phase["failed"]) == ["2"]
    assert "for 4 of the 12 observations of W1, and min_samples asks for 6" in phase["failed"]["2"]


def test_a_record_shorter_than_the_minimum_is_refused_before_any_trial(tmp_path):
    with pytest.raises(CalibrationError, match="W1 has 12 observations .* asks for 13"):
        calibrate(project(drying(tmp_path, "min_samples=13\n")), parallel=1)


def test_the_score_of_a_run_says_the_steps_it_leaves_out(tmp_path):
    root = drying(tmp_path)
    file = root / "project.toml"
    file.write_text(file.read_text().split("[calibration]")[0].replace("1e-4 m/s", "1e-3 m/s"))
    with pytest.warns(UserWarning, match="gives no head on 8 of the 12 observed steps"):
        run(project(root)).score("head", metric="rmse", station="W1")


def test_a_warning_whose_numbers_move_with_the_trials_is_told_once(made, recwarn):
    # each trial takes another K_over_Kv under 1, which a rule of [model] names with its value
    ratio = CAL.replace("[calibration.parameters.K]", "[calibration.parameters.K_over_Kv]")
    root = made(ratio.replace('"1e-6 m/s","1e-3 m/s"', "0.1,0.9"))
    calibrate(project(root))
    said = [w for w in recwarn if "K_over_Kv = 0." in str(w.message)]
    assert len([w for w in said if "search.py" in w.filename]) == 1
