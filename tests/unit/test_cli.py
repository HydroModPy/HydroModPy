"""The command line: every verb once on a tiny project, its help, its JSON, its exit codes.

Each verb is called through `main([...])` with `-o json`, and the printed result must be
valid JSON. The tiny project is the one of `tests/small_project.py`, solved in a few
seconds by the default solver.
"""

from __future__ import annotations

import csv
import json
import subprocess
import sys
from pathlib import Path

import pytest

import hydromodpy
from hydromodpy.cli.main import main, printed
from tests.small_project import small_file

CLONE = Path(hydromodpy.__file__).parent.parent
EXAMPLE = "00_quick_test_of_wide_hydromodpy_capabilities"


@pytest.fixture
def project(scratch, monkeypatch):
    monkeypatch.setenv("HMP_EXAMPLES_SOURCE", str(CLONE))
    file = small_file(scratch)
    assert main(["run", str(file), "-o", "json"]) == 0
    return scratch, file


def _json(capsys, code: int) -> object:
    assert code == 0
    out = capsys.readouterr().out
    return json.loads(out)


def test_every_verb_once_with_valid_json(project, capsys, monkeypatch):
    scratch, file = project
    run = str(scratch / "runs" / "small")
    assert main(["run", str(file), "-o", "json"]) == 0  # the same solution is given back
    capsys.readouterr()
    assert main(["check", str(file), "-o", "json"]) == 0
    assert _json(capsys, 0)["valid"] is True
    assert main(["check", str(file), "--inputs", "-o", "json"]) == 0
    assert _json(capsys, 0)["periods"] >= 1
    transient = ["--set", 'run.first_period="transient"', "--set", "run.spinup.max_cycles=2"]
    assert main(["run", str(file), *transient, "--set", "run.mode=spinup", "-o", "json"]) == 0
    assert isinstance(_json(capsys, 0), list)
    assert main(["replay", run, "--strict", "-o", "json"]) == 0
    again = _json(capsys, 0)
    assert (
        Path(again["run"]) == scratch / "runs" / "small_replay"
    )  # beside the run, from any folder
    assert again["largest_gap"]["head"] == 0.0
    assert main(["stop", run, "-o", "json"]) == 2  # nothing to stop, the run is completed
    capsys.readouterr()
    assert main(["status", str(scratch), "-o", "json"]) == 0
    assert isinstance(_json(capsys, 0), list)
    assert main(["show", run, "-o", "json"]) == 0
    assert _json(capsys, 0)["status"] == "completed"
    assert main(["note", run, "the good one", "-o", "json"]) == 0
    assert _json(capsys, 0) == {"note": "the good one"}
    assert main(["note", run, "-o", "json"]) == 0
    assert _json(capsys, 0) == {"note": "the good one"}
    assert main(["show", run, "-o", "json"]) == 0
    assert _json(capsys, 0)["note"] == "the good one"
    monkeypatch.chdir(scratch)  # no folder is named: the project is the current one
    assert main(["status", "-o", "json"]) == 0
    assert [row["run"] for row in _json(capsys, 0)][:1] == [Path(run).name + "_replay"]
    assert main(["query", "select count(*) as n from runs", "-o", "json"]) == 0
    assert _json(capsys, 0)[0]["n"] >= 1
    (scratch / "other").mkdir()
    assert main(["status", str(scratch), str(scratch / "other"), "-o", "json"]) == 0
    assert _json(capsys, 0)[0]["project"] == scratch.name
    assert main(["show", run, "fields", "-o", "json"]) == 0
    assert isinstance(_json(capsys, 0), list)
    assert main(["show", run, "head", "-o", "json"]) == 0
    assert _json(capsys, 0)["field"] == "head"
    assert main(["query", "select count(*) as n from budgets", str(scratch), "-o", "json"]) == 0
    assert _json(capsys, 0)[0]["n"] >= 1
    assert main(["export", run, "head", "--file", "head.nc", "-o", "json"]) == 0
    assert (scratch / "runs" / "small" / "exports" / "head.nc").is_file()
    capsys.readouterr()
    assert main(["export", run, "--list", "-o", "json"]) == 0
    assert isinstance(_json(capsys, 0), list)
    assert main(["publish", run, str(scratch / "published"), "-o", "json"]) == 0
    assert _json(capsys, 0)["published"]
    assert main(["privacy", run, "-o", "json"]) == 0
    assert isinstance(_json(capsys, 0), list)
    assert main(["clean", str(scratch), "--dry-run", "-o", "json"]) == 0
    assert _json(capsys, 0) is not None
    assert main(["init", str(scratch / "new"), "-o", "json"]) == 0
    assert (scratch / "new" / "project.toml").is_file()
    capsys.readouterr()
    assert main(["example", "-o", "json"]) == 0
    assert isinstance(_json(capsys, 0), list)
    assert main(["example", EXAMPLE, "-o", "json"]) == 0
    assert _json(capsys, 0)["name"] == EXAMPLE
    assert main(["config", str(file), "-o", "json"]) == 0
    assert "run" in _json(capsys, 0)
    assert main(["explain", "model.K", "-o", "json"]) == 0
    assert _json(capsys, 0)["key"] == "model.K"
    assert main(["schema", "-o", "json"]) == 0
    assert "properties" in _json(capsys, 0)
    assert main(["lock", str(file), "-o", "json"]) == 0
    assert _json(capsys, 0)["lock"]
    assert main(["doctor", str(scratch), "-o", "json"]) == 0
    rows = _json(capsys, 0)
    assert all(set(row) == {"check", "state", "detail", "what_to_do"} for row in rows)
    assert main(["install-binaries", "-o", "json"]) == 0
    assert _json(capsys, 0)


def test_two_runs_compare_and_one_goes_to_the_trash(project, capsys, monkeypatch):
    scratch, file = project
    monkeypatch.chdir(scratch)
    assert main(["run", str(file), "--set", "model.Sy=0.2", "-o", "json"]) == 0
    capsys.readouterr()
    first, second = scratch / "runs" / "small", scratch / "runs" / "small_v2"
    assert main(["compare", str(first), str(second), "-o", "json"]) == 0
    assert isinstance(_json(capsys, 0), list)
    assert main(["compare", str(first), str(second), "--field", "head", "-o", "json"]) == 0
    assert isinstance(_json(capsys, 0), list)
    assert main(["trash", str(second), "-o", "json"]) == 0
    assert _json(capsys, 0)["trash"]
    assert main(["trash", "-o", "json"]) == 0  # no run named: the trash lists what it holds
    assert _json(capsys, 0)
    assert main(["trash", str(second), "--restore", "-o", "json"]) == 0
    assert _json(capsys, 0)["run"]
    assert main(["purge", str(second), "head", "-o", "json"]) == 0  # the names are positional
    assert _json(capsys, 0)["freed_bytes"] > 0


def test_the_help_of_every_verb_fits_a_screen(capsys, monkeypatch):
    from hydromodpy.api.verbs import VERBS

    monkeypatch.setenv("COLUMNS", "100")  # a normal terminal
    for verb in VERBS:
        assert main([verb, "--help"]) == 0
        text = capsys.readouterr().out
        assert text.startswith(f"usage: hmp {verb} [-h] [options]")
        assert len(text.splitlines()) <= 50, f"the help of {verb} is longer than a screen"


def test_the_version(capsys):
    assert main(["-V"]) == 0
    assert capsys.readouterr().out.strip() == f"hydromodpy {hydromodpy.__version__}"


def test_python_minus_m_hydromodpy(scratch):
    done = subprocess.run(
        [sys.executable, "-m", "hydromodpy", "-V"],
        cwd=scratch,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0
    assert done.stdout.strip() == f"hydromodpy {hydromodpy.__version__}"


def test_init_refuses_an_existing_project(project, capsys):
    scratch, _ = project
    assert main(["init", str(scratch)]) == 12
    assert "E804" in capsys.readouterr().err


def test_a_refusal_keeps_its_exit_code(project, capsys):
    scratch, file = project
    assert main(["show", str(scratch / "runs" / "no_such_run")]) == 10
    assert "E002" in capsys.readouterr().err
    assert main(["explain", "model.no_such_key"]) == 10
    assert "E002" in capsys.readouterr().err


def test_an_option_never_takes_the_argument_after_it(project, capsys):
    scratch, file = project
    run = str(scratch / "runs" / "small")
    assert main(["check", "--set", "model.K=2e-4", "--set", "model.Sy=0.1", str(file)]) == 0
    assert main(["export", run, "head", "--folder", "out", "--every", "year"]) == 0
    assert (scratch / "runs" / "small" / "exports" / "out").is_dir()
    period = ["--period", "2001-02-01", "2001-03-31"]
    assert main(["export", *period, "--deliver-to", str(scratch / "copy"), run, "head"]) == 0
    assert list((scratch / "copy").iterdir())
    capsys.readouterr()
    assert main(["status", str(scratch), "--name", "nobody", "-o", "json"]) == 0
    assert _json(capsys, 0) == []


def test_the_config_of_a_run_plays_in_its_project(project, capsys):
    scratch, _ = project
    config = scratch / "runs" / "small" / "config.toml"
    capsys.readouterr()
    assert main(["run", str(config), "-o", "json"]) == 0
    assert Path(_json(capsys, 0)["run"]) == scratch / "runs" / "small"
    assert not (config.parent / "runs").exists()


@pytest.mark.parametrize(
    ("words", "says"),
    [
        (["export", "{run}", "head", "--every", "decade"], "every"),
        (["show", "{run}", "head", "--time", "garbage"], "is not a date"),
    ],
)
def test_a_mistake_is_one_line(project, capsys, words, says):
    run = str(project[0] / "runs" / "small")
    capsys.readouterr()
    assert main([word.format(run=run) for word in words]) == 14
    said = capsys.readouterr().err.strip()
    assert says in said and "\n" not in said


def test_a_difference_names_its_statistics(project, capsys):
    run = str(project[0] / "runs" / "small")
    capsys.readouterr()
    assert main(["compare", run, run, "--field", "head", "-o", "json"]) == 0
    rows = {row["statistic"]: row["head"] for row in _json(capsys, 0)}
    assert rows["max"] == rows["min"] == 0.0


def test_a_key_of_an_export_is_explained(capsys):
    assert main(["explain", "export.variable", "-o", "json"]) == 0


def test_a_comparison_names_what_differs(project, capsys):
    scratch, file = project
    assert main(["run", str(file), "--set", "model.K=2e-4"]) == 0
    capsys.readouterr()
    runs = [str(scratch / "runs" / name) for name in ("small", "small_v2")]
    assert main(["compare", *runs, "-o", "json"]) == 0
    assert "model.K" in {row["name"] for row in _json(capsys, 0)}


def test_csv_quotes_a_value_that_holds_a_comma():
    text = printed({"label": "failed", "reason": "no head, no budget"}, "csv")
    assert list(csv.reader(text.splitlines())) == [
        ["label", "failed"],
        ["reason", "no head, no budget"],
    ]


def test_privacy_takes_the_name_of_a_run(project, capsys, monkeypatch):
    scratch, _ = project
    monkeypatch.chdir(scratch)
    capsys.readouterr()
    assert main(["privacy", "small", "-o", "json"]) == 0
    assert _json(capsys, 0), "a run says where it was solved"
    assert main(["privacy", "nothing"]) != 0
    assert "HMPY.E" in capsys.readouterr().err


def test_verify_takes_a_published_folder_and_refuses_a_changed_one(project, capsys):
    scratch, _ = project
    target = scratch / "published"
    assert main(["publish", str(scratch / "runs" / "small"), str(target), "-o", "json"]) == 0
    capsys.readouterr()
    assert main(["verify", str(target), "-o", "json"]) == 0
    assert _json(capsys, 0)["whole"] is True
    (target / "runs" / "small" / "config.toml").write_text("")
    assert main(["verify", str(target)]) != 0
    assert "HMPY.E800" in capsys.readouterr().err


def test_compare_reads_the_values_and_not_the_way_they_are_written(project, capsys):
    scratch, file = project
    run = str(scratch / "runs" / "small")
    assert main(["replay", run, "-o", "json"]) == 0
    capsys.readouterr()

    def differences(other: str) -> set[str]:
        assert main(["compare", run, str(scratch / "runs" / other), "-o", "json"]) == 0
        return {row["name"] for row in _json(capsys, 0) if row["what"] == "option"}

    assert not {"model.thickness", "model.K"} & differences("small_replay")
    sets = ["--set", "run.name=thick", "--set", "model.thickness=31 m"]
    assert main(["run", str(file), *sets, "-o", "json"]) == 0
    capsys.readouterr()
    assert "model.thickness" in differences("thick")


def test_a_strict_replay_fails_on_a_gap(project, capsys, monkeypatch):
    from hydromodpy.pipeline import replay as module

    monkeypatch.setattr(module, "gaps", lambda first, second: {"head": 0.02, "drain_flux": 0.0})
    run = str(project[0] / "runs" / "small")
    assert main(["replay", run]) == 0
    assert main(["replay", run, "--strict"]) != 0
    assert "'head': 0.02" in capsys.readouterr().err


def test_check_inputs_names_a_file_that_is_missing(project, capsys):
    file = str(project[1])
    absent = ["--set", 'data.temperature={sources=[{source="file", path="absent.csv"}]}']
    assert main(["check", file, *absent]) == 0
    assert main(["check", file, *absent, "--inputs"]) != 0
    assert "absent.csv" in capsys.readouterr().err
