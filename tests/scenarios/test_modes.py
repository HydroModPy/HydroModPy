"""What `hmp run` plays is the key [run] mode of the file, and no other command plays a project.

One file holds a model and a calibration. Each mode of it is played on a catchment of 100 cells.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

import hydromodpy as hmp
from hydromodpy.api import verbs
from hydromodpy.api.job import job, progress
from hydromodpy.call import Call
from hydromodpy.cli.main import main
from hydromodpy.config.load import load, read_assignments
from hydromodpy.errors import CalibrationError, ConfigError, UsageError
from tests.small_project import TEXT, small, small_file, write_record

SEARCH = """
[data.discharge]
sources = [{ source = "file", path = "discharge", unit = "m3/s" }]

[calibration]
method = { name = "grid", points = 2 }
max_trials = 2
uncertainty = false

[calibration.parameters.K]
bounds = ["1e-5 m/s", "1e-3 m/s"]
scale = "log"

[calibration.targets.q]
observed = "data.discharge"
metric = "rmse"
"""
DAYS = pd.date_range("2001-01-01", "2001-12-31")


def _mode(name: str) -> list[str]:
    return [f'run.mode="{name}"']


@pytest.fixture
def both(scratch) -> Path:
    """A project file with a model and a calibration, which does not say its mode."""
    flow = pd.Series(0.01 + 0.002 * np.sin(np.arange(365) / 29), DAYS)
    write_record(scratch, "discharge", "m3/s", {"Q1": (500.0, 500.0, flow)})
    return small_file(scratch, TEXT + SEARCH)


def test_a_file_with_a_calibration_says_what_it_plays(both, capsys):
    for command in ("run", "check"):
        assert main([command, str(both), "-o", "json"]) == 14
        said = json.loads(capsys.readouterr().out)["error"]
        assert 'mode = "calibration"' in said and 'mode = "simulation"' in said
    with pytest.raises(ConfigError, match="E101.*does not say what to play"):
        hmp.run(load(both))
    assert not (both.parent / "runs").exists()


def test_one_file_plays_a_simulation_then_a_calibration(both):
    solved = verbs.run(str(both), set=_mode("simulation"))
    assert (solved["mode"], solved["status"]) == ("simulation", "completed")
    assert not (both.parent / "sessions").exists()  # [calibration] is there and is not played
    found = verbs.run(str(both), set=_mode("calibration"))
    assert (found["mode"], found["status"]) == ("calibration", "completed")
    session = Path(found["session"])
    (values,) = (session / "found").glob("*.toml")
    # what the search found is a file to run, whatever the mode of the project under it
    assert tomllib.loads(values.read_text())["run"]["mode"] == "simulation"
    again = verbs.run(str(both), overlay=[str(values)], set=['run.name="again"'])
    assert (again["mode"], again["status"]) == ("simulation", "completed")


def test_the_mode_moves_no_number(both):
    """The same model, asked with and without its mode, is solved once."""
    plain = small_file(both.parent / "plain")
    first = verbs.run(str(plain))
    assert verbs.run(str(plain), set=_mode("simulation"))["run_id"] == first["run_id"]
    by_mode = verbs.run(str(both), set=_mode("calibration"))["session"]
    assert str(hmp.calibrate(load(both)).path) == by_mode  # a script asks the same question


def test_a_project_is_prepared_up_to_its_data(both):
    said = verbs.run(str(both), set=_mode("prepare"))
    assert (said["mode"], said["until"], said["cells"]) == ("prepare", "data", None)


def test_the_last_step_goes_with_the_mode_that_stops(scratch):
    with pytest.raises(ConfigError, match="until needs mode = .prepare"):
        small(scratch, 'run.until="site"')


def test_a_script_plays_what_the_file_says(both):
    """`hmp.run` gives the object of the mode, and the one the function of the mode gives."""
    simulated = hmp.run(load(both, set={"run.mode": "simulation"}))
    assert isinstance(simulated, hmp.Run) and "head" in set(simulated.fields()["field"])
    prepared = hmp.run(load(both, set={"run.mode": "prepare", "run.until": "mesh"}))
    assert isinstance(prepared, hmp.Run) and "head" not in set(prepared.fields()["field"])
    asked = load(both, set={"run.mode": "calibration"})
    session = hmp.run(asked)
    assert session.status == "completed" and session.path == hmp.calibrate(asked).path
    keys = {"run.mode": "spinup", "run.first_period": "transient", "run.spinup.max_cycles": 2}
    cycles = hmp.run(load(both, set=keys)).cycles
    assert [c.run.name for c in cycles] == ["spinup_0", "spinup_1"]


@pytest.mark.parametrize(
    ("mode", "given", "named"),
    [
        ("calibration", {"model": object()}, "model"),
        ("calibration", {"on_step": print, "draw": False}, "on_step, draw"),
        ("spinup", {"forcing": print}, "forcing"),
        ("spinup", {"force": True}, "force"),
    ],
)
def test_an_argument_of_one_run_is_refused_elsewhere(both, mode, given, named):
    with pytest.raises(UsageError, match=rf"E001: {named} is for one run.*{mode}"):
        hmp.run(load(both, set={"run.mode": mode}), **given)
    assert not (both.parent / "sessions").exists() and not (both.parent / "runs").exists()


@pytest.mark.parametrize(
    ("verb", "says"),
    [
        ("calibrate", 'mode = "calibration"'),
        ("campaign", "every site of [sites]"),
        ("spinup", 'mode = "spinup"'),
        ("overview", 'mode = "prepare" in [run], report = true in [figures]'),
    ],
)
def test_no_other_command_plays_a_project(verb, says, capsys):
    assert main([verb, "project.toml", "-o", "json"]) == 2
    said = json.loads(capsys.readouterr().out)
    assert says in said["error"] and "hmp run" in said["error"]
    assert verb not in verbs.VERBS


@pytest.mark.parametrize("option", ["force", "resume"])
def test_an_option_no_one_reads_is_refused(both, option):
    with pytest.raises(UsageError, match="is for one run.*spinup"):
        verbs.run(str(both), set=_mode("spinup"), **{option: True})


def test_a_steady_start_is_refused_by_the_check_of_a_spinup(both):
    with pytest.raises(ConfigError, match="transient first period"):
        verbs.check(str(both), set=_mode("spinup"))


def test_the_old_option_names_the_new_keys(capsys):
    assert main(["run", "project.toml", "--until", "site"]) == 2
    assert 'mode = "prepare"' in capsys.readouterr().err


def test_the_phases_of_a_check_are_a_table(both, capsys):
    assert main(["check", str(both), "--set", "run.mode=calibration"]) == 0
    said = capsys.readouterr().out
    assert "{'phase'" not in said and "phase site parameters" in said


# -- many sites ---------------------------------------------------------------------------------


@pytest.fixture
def two(both) -> Path:
    """The same project on two sites, which differ by their K."""
    (both.parent / "sites.csv").write_text("site,model.K\na,1e-4 m/s\nb,2e-4 m/s\n")
    both.write_text(both.read_text() + '\n[sites]\ntable = "sites.csv"\nparallel = 2\n')
    return both


def test_a_mode_is_done_on_every_site(two):
    table = verbs.run(str(two), set=[*_mode("prepare"), 'run.until="model"'])
    assert table["run"].tolist() == ["a", "b"]
    assert not list(two.parent.glob("runs/*/fields.zarr/head"))
    table = verbs.run(str(two), set=_mode("simulation"))
    assert table["status"].tolist() == ["completed", "completed"]
    assert verbs.check(str(two), set=_mode("simulation"))["cases"] == ["a", "b"]
    found = verbs.run(str(two), set=_mode("calibration"))
    assert (found["mode"], found["status"]) == ("calibration", "completed")
    assert len(list(Path(found["session"]).glob("found/*.toml"))) == 2


@pytest.mark.parametrize(
    ("mode", "asked", "says"),
    [
        ("spinup", {}, "plays one catchment"),
        ("calibration", {"case": 0}, "in the mode simulation or prepare"),
        ("calibration", {"slurm": True}, "in the mode simulation or prepare"),
        ("simulation", {"force": True}, "force is for one run.*trash the runs"),
        ("simulation", {"force": True, "case": 0}, "trash the runs of the cases"),
    ],
)
def test_what_a_mode_does_not_do_on_many_sites(two, mode, asked, says):
    with pytest.raises(UsageError, match=says):
        verbs.run(str(two), set=_mode(mode), **asked)
    assert not (two.parent / "campaign.slurm").exists()


def test_a_script_plays_every_site(two):
    """`hmp.run` once solved one model and said nothing of the table."""
    table = hmp.run(load(two, set={"run.mode": "simulation"}))
    assert table["run"].tolist() == ["a", "b"] and "geometry" in table
    session = hmp.run(load(two, set={"run.mode": "calibration"}))
    assert len(session.table()) == 2
    with pytest.raises(UsageError, match="plays one catchment"):
        hmp.run(load(two, set={"run.mode": "spinup"}))
    with pytest.raises(UsageError, match=r"model is for one run.*\[sites\]"):
        hmp.run(load(two, set={"run.mode": "simulation"}), model=object())


def test_a_check_refuses_what_the_run_refuses(two):
    with pytest.raises(UsageError, match="plays one catchment"):
        verbs.check(str(two), set=_mode("spinup"))


def test_every_prepared_site_has_its_page(two):
    verbs.run(str(two), set=[*_mode("prepare"), "figures.report=true"])
    for name in ("a", "b"):
        assert (two.parent / "runs" / name / "figures" / "map_relief.png").is_file()
        assert (two.parent / "runs" / name / "figures" / "report.html").is_file()


def test_a_check_of_the_inputs_prepares_every_site(two):
    said = verbs.check(str(two), set=_mode("simulation"), inputs=True)
    assert said["cases"] == [{"run": name, "faces": 100, "periods": 12} for name in ("a", "b")]


def test_the_mode_written_or_not_is_the_same_case(scratch):
    (scratch / "sites.csv").write_text("site,model.K\na,1e-4 m/s\n")
    file = small_file(scratch, TEXT + '\n[sites]\ntable = "sites.csv"\n')
    assert verbs.run(str(file), case=0)["mode"] == "simulation"
    table = verbs.run(str(file), set=_mode("simulation"), collect=True)
    assert table["status"].tolist() == ["completed"]


def test_a_campaign_in_a_script_plays_runs_only(two):
    with pytest.raises(UsageError, match="E001.*is no single run"):
        hmp.campaign.run_project(load(two, set={"run.mode": "calibration"}))


def test_cases_need_a_table_of_sites(both):
    with pytest.raises(UsageError, match="share out the cases"):
        verbs.run(str(both), set=_mode("simulation"), case=0)


# -- a server -----------------------------------------------------------------------------------


def test_a_job_plays_the_mode_of_its_document(both):
    folder = both.parent
    document = json.loads(json.dumps(tomllib.loads(both.read_text()), default=str))
    document["run"]["mode"] = "calibration"
    said = job(document, folder, hosts=())
    assert (said["mode"], said["status"]) == ("calibration", "completed")
    seen = progress(folder)
    assert (seen["session"], seen["status"]) == (said["session"], "completed")


def test_the_progress_of_a_job_follows_its_last_document(both):
    folder = both.parent
    document = json.loads(json.dumps(tomllib.loads(both.read_text()), default=str))
    run = document["run"]
    run["mode"] = "calibration"
    job(document, folder, hosts=())
    run["mode"] = "simulation"
    solved = job(document, folder, hosts=())
    assert progress(folder)["run"] == solved["run"]
    run["mode"] = "prepare"
    prepared = job(document, folder, hosts=())
    assert (progress(folder)["run"], prepared["until"]) == (prepared["run"], "data")
    run |= {"mode": "spinup", "first_period": "transient", "spinup": {"max_cycles": 2}}
    cycles = job(document, folder, hosts=())["cycles"]
    assert cycles[0]["head_change_m"] is None and cycles[1]["head_change_m"] >= 0
    json.dumps(cycles, allow_nan=False)


def test_a_check_of_every_mode_solves_nothing(both):
    call = Call.local(both.parent)
    transient = ['run.first_period="transient"']
    for mode in ("simulation", "calibration", "prepare", "spinup"):
        said = verbs.check(str(both), set=_mode(mode) + transient, inputs=True, call=call)
        assert (said["mode"], said["valid"]) == (mode, True)
        assert said.get("not_played") == (None if mode == "calibration" else "[calibration]")
    assert not (both.parent / "runs").exists() and not (both.parent / "sessions").exists()


# -- a search from several starts ---------------------------------------------------------------

WALK = [
    *_mode("calibration"),
    'calibration.method="scipy_nelder_mead"',
    "calibration.max_trials=8",
    "calibration.starts=3",
]


def test_a_calibration_from_several_starts(both):
    said = verbs.check(str(both), set=WALK, inputs=True)
    (phase,) = said["phases"]
    assert (phase["starts"], phase["max_trials"]) == (3, 24)
    session = hmp.run(load(both, set=read_assignments([*WALK, "calibration.parallel=4"])))
    (phase,) = session.document["phases"]
    rows, trials = phase["starts"], session.trials()
    assert len(rows) == 3 and trials["trial"].is_unique
    assert [row["trials"][0] for row in rows] == [1, 9, 17]
    assert phase["best"]["cost"] == min(row["cost"] for row in rows) == trials["cost"].min()
    # the best trial is found by its number, as `promote` and the series do
    best = trials.set_index("trial").loc[phase["best"]["trial"]]
    assert best["K"] == session.values["K"]
    assert session.series(trial=17).size > 0
    page = (session.path / "report.md").read_text()
    assert "played from 3 starts" in page and "trials cost at most 10 % more" in page
    # one trial at a time asks the same trials
    alone = hmp.calibrate(load(both, set=read_assignments(WALK)), force=True).trials()
    pd.testing.assert_frame_equal(alone[["trial", "K", "cost"]], trials[["trial", "K", "cost"]])


def test_a_method_without_a_start_refuses_several(both):
    with pytest.raises(CalibrationError, match="E602.*grid has no start"):
        verbs.run(str(both), set=[*_mode("calibration"), "calibration.starts=3"])
    with pytest.raises(CalibrationError, match="E602"):  # and by a check that reads no input
        verbs.check(str(both), set=[*_mode("calibration"), "calibration.starts=3"])
