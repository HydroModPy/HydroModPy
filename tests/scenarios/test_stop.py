"""Ctrl-C and SIGTERM during a solve: the solver process dies, the outcome says stopped, the code is 130.

The command line is started as `python -m hydromodpy run project.toml` on the small project,
with more cells.
The test waits until the solver runs as a child process, then signals the command line.
Whatever the signal, the run folder ends `stopped` without a seal, the child of the solver
is gone, and the exit code is 130. `hmp stop <run>` asks the same through the stop flag.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hydromodpy.cli.main import main
from tests.small_project import TEXT, small_file

POLL_S = 0.02
TIMEOUT_S = 120

# enough cells for a solve of a few seconds: a stop asked after the last step stops nothing
LONG = TEXT.replace("cells = [10, 10]", "cells = [100, 100]")


def _hear_ctrl_c() -> None:
    """A shell that starts pytest with `&` makes its children deaf to SIGINT."""
    signal.signal(signal.SIGINT, signal.default_int_handler)


def _children_of(pid: int) -> list[int]:
    """The direct children of a process, from /proc."""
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


def _start(scratch: Path) -> subprocess.Popen:
    small_file(scratch, LONG)
    return subprocess.Popen(
        [sys.executable, "-m", "hydromodpy", "run", "project.toml"],
        cwd=scratch,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        preexec_fn=_hear_ctrl_c,
    )


def _wait_for_the_solver(process: subprocess.Popen, scratch: Path) -> list[int]:
    """Wait until the run is solving: an outcome running, and a child process of the command."""
    deadline = time.monotonic() + TIMEOUT_S
    while time.monotonic() < deadline:
        runs = (
            list((scratch / "runs").glob("*/outcome.json")) if (scratch / "runs").is_dir() else []
        )
        if runs:
            outcome = json.loads(runs[0].read_text())
            if outcome["status"] == "running":
                children = _children_of(process.pid)
                if children:
                    return children
        if process.poll() is not None:
            break
        time.sleep(POLL_S)
    raise AssertionError(f"the solver never started: rc={process.poll()}")


def _outcome_of(scratch: Path) -> dict:
    runs = list((scratch / "runs").glob("*/outcome.json"))
    assert len(runs) == 1
    return json.loads(runs[0].read_text())


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT], ids=["SIGTERM", "SIGINT"])
def test_a_signal_during_the_solve_stops_the_run(scratch, sig):
    process = _start(scratch)
    solvers = _wait_for_the_solver(process, scratch)
    process.send_signal(sig)
    code = process.wait(timeout=TIMEOUT_S)
    outcome = _outcome_of(scratch)
    assert code == 130
    assert outcome["status"] == "stopped"
    assert outcome["exit_code"] == 130
    assert not (scratch / "runs" / "small" / "manifest.json").exists()
    for child in solvers:
        assert not _alive(child), f"the solver process {child} is still alive"


def test_a_stop_before_the_first_step_ends_the_run_too(scratch, monkeypatch):
    # the first line of the log asks the system its name, after the run is said to be running
    def stopped_there() -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr("hydromodpy.events.platform.platform", stopped_there)
    monkeypatch.chdir(scratch)
    small_file(scratch, TEXT)
    assert main(["run", "project.toml"]) == 130
    assert _outcome_of(scratch)["status"] == "stopped"


def test_the_stop_verb_stops_a_running_solve(scratch, monkeypatch):
    monkeypatch.chdir(scratch)
    process = _start(scratch)
    solvers = _wait_for_the_solver(process, scratch)
    assert main(["stop", "small"]) == 0
    code = process.wait(timeout=TIMEOUT_S)
    outcome = _outcome_of(scratch)
    assert code == 130
    assert outcome["status"] == "stopped"
    for child in solvers:
        assert not _alive(child), f"the solver process {child} is still alive"
