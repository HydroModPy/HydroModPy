"""A calibration from the command line: `hmp run`, `hmp stop`, `hmp promote`.

The verbs run in this process through `main`, except one calibration that runs as a command
line of its own, stopped by `hmp stop <session>` while it plays. `hmp check` says what each phase
looks for and plays nothing, `--set` changes what is asked, a session that did not converge exits
21, and `hmp promote` makes a run of one trial.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from hydromodpy.calibration.journal import open_session
from hydromodpy.cli.main import main
from tests.small_project import small_file, write_record

CAL = """
[data.discharge]
sources=[{ source = "file", path = "discharge", unit = "m3/s" }]
[calibration]
name="cal"
method={ name = "grid", points = 2 }
max_trials=2
uncertainty=false
[calibration.parameters.K]
bounds=["1e-6 m/s","1e-3 m/s"]
scale="log"
[calibration.targets.q]
observed="data.discharge"
metric="rmse"
[[calibration.phases]]
name="one"
parameters=["K"]
targets=["q"]
[[calibration.phases]]
name="two"
after="one"
parameters=["K"]
targets=["q"]
"""

PROMO = CAL.split("[[calibration.phases]]")[0].replace('name="cal"', 'name="promo"')

SLOW = (
    CAL.replace('name="cal"', 'name="slow"')
    .replace(
        'method={ name = "grid", points = 2 }\nmax_trials=2',
        'method="random_search"\nmax_trials=40',
    )
    .split("[[calibration.phases]]")[0]
)

NOCONV = (
    CAL.replace('name="cal"', 'name="nc"')
    .replace(
        'method={ name = "grid", points = 2 }\nmax_trials=2',
        'method="scipy_nelder_mead"\nmax_trials=2',
    )
    .split("[[calibration.phases]]")[0]
)

DAYS = pd.date_range("2001-01-01", "2001-12-31")
RECORD = pd.Series(0.01 + 0.002 * np.sin(np.arange(365) / 29), DAYS)


@pytest.fixture(scope="module")
def root():
    base = Path(os.environ.get("HMP_TEST_SCRATCH_ROOT", Path.home() / ".cache/hmp-test-scratch"))
    folder = base / uuid.uuid4().hex[:12]
    folder.mkdir(parents=True)
    small_file(folder)
    write_record(folder, "discharge", "m3/s", {"Q1": (500.0, 500.0, RECORD)})
    text = (folder / "project.toml").read_text().replace("[run]\n", '[run]\nmode = "calibration"\n')
    (folder / "project.toml").write_text(text + CAL)
    head = (folder / "project.toml").read_text().split(CAL)[0]
    (folder / "slow.toml").write_text(head + SLOW)
    (folder / "nc.toml").write_text(head + NOCONV)
    (folder / "promo.toml").write_text(head + PROMO)
    (folder / "phase.toml").write_text(head + CAL.replace('name="cal"', 'name="ph"'))
    return folder


def _json(capsys) -> object:
    return json.loads(capsys.readouterr().out)


def test_a_check_lists_the_phases_and_plays_nothing(root, capsys):
    file = str(root / "project.toml")
    assert main(["check", file, "-o", "json"]) == 0
    said = _json(capsys)
    assert (said["mode"], said["valid"]) == ("calibration", True)
    rows = said["phases"]
    assert [row["phase"] for row in rows] == ["one", "two"]
    assert rows[1]["after"] == "one"
    assert main(["check", file, "--inputs", "-o", "json"]) == 0
    rows = _json(capsys)["phases"]
    assert rows[0]["parameters"] == {"K": [1e-06, 0.001]}  # prepared: bounds, targets, cells
    assert rows[0]["targets"] == {"q": 12}
    assert not (root / "sessions").exists()  # no session was started


def test_phase_and_seed_then_the_whole_project(root, capsys):
    file = str(root / "phase.toml")
    keys = ["--set", "calibration.last_phase=one", "--set", "calibration.seed=3"]
    assert main(["run", file, *keys, "-o", "json"]) == 0
    described = _json(capsys)
    assert (described["mode"], described["status"]) == ("calibration", "completed")
    session = open_session(root / "sessions" / "ph")
    assert [p["name"] for p in session.document["phases"]] == ["one"]  # only the first phase
    assert main(["run", file, "-o", "json"]) == 0  # the whole project, another session
    described = _json(capsys)
    assert described["session"].endswith("ph_v2")
    whole = open_session(root / "sessions" / "ph_v2")
    assert [p["name"] for p in whole.document["phases"]] == ["one", "two"]


def test_a_session_that_did_not_converge_exits_21(root, capsys):
    assert main(["run", str(root / "nc.toml"), "-o", "json"]) == 21
    said = " ".join(capsys.readouterr().err.split())
    assert "did NOT converge in 2 trials" in said and "Raise max_trials" in said
    session = open_session(root / "sessions" / "nc")
    assert session.status == "partial"


def test_promote_makes_a_run_of_one_trial(root, capsys):
    assert main(["run", str(root / "promo.toml"), "-o", "json"]) == 0
    capsys.readouterr()
    session = root / "sessions" / "promo"
    assert main(["promote", str(session), "1", "-o", "json"]) == 0
    promoted = _json(capsys)
    assert "t0001" in promoted["run"]
    assert main(["promote", str(session), "99", "-o", "json"]) == 10  # no such trial


def test_stop_asks_a_running_session_to_end(root, capsys):
    env = {**os.environ, "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1"}
    process = subprocess.Popen(
        [sys.executable, "-m", "hydromodpy", "run", str(root / "slow.toml")],
        cwd=root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        session = root / "sessions" / "slow"
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if (session / "session.json").is_file():
                if open_session(session).status == "running":
                    break
            time.sleep(0.2)
        else:
            raise AssertionError("the session never ran")
        assert main(["stop", str(session), "-o", "json"]) == 0
        assert _json(capsys)["asked"] == "stop"
        process.wait(timeout=60)
        assert open_session(session).status == "aborted"
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=30)
    assert main(["stop", str(session), "-o", "json"]) == 2  # aborted, nothing to stop
    assert "nothing to stop" in capsys.readouterr().err
