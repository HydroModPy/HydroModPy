"""Progress callback of the MODFLOW backends, driven by the solver stdout.

A ``Solving: Stress period`` line moves the bar to that period of ``nper``. Any other line goes to
the debug log, and the ``writing ...`` lines of the input writer name the file being written.
A time limit kills the process and raises HMPY.E402.
"""

from __future__ import annotations

import logging
import sys
import time

import pytest

from hydromodpy.core.exceptions import SolverTimeoutError
from hydromodpy.core.logging import get_logger
from hydromodpy.solver.modflow_common.progress import (
    SOLVING_LINE_RE,
    WRITING_LINE_RE,
    make_solving_line_callback,
    run_executable,
    run_model_with_progress,
    stdout_to_debug_log,
)

_LOGGER_NAME = "hydromodpy.solver.modflow_common.progress"


class _RecordingLogHandler(logging.Handler):
    """Capture records directly: the hydromodpy logger does not propagate."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def log_records():
    handler = _RecordingLogHandler()
    logger = get_logger(_LOGGER_NAME)
    previous_level = logger.level
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    yield handler.records
    logger.removeHandler(handler)
    logger.setLevel(previous_level)


class _RecordingHandle:
    """Stub TaskHandle recording every completed value it receives."""

    def __init__(self) -> None:
        self.completed: list[float] = []

    def update(
        self,
        *,
        completed: float | None = None,
        total: float | None = None,
        description: str | None = None,
    ) -> None:
        if completed is not None:
            self.completed.append(completed)

    def advance(self, step: float = 1.0) -> None:
        raise AssertionError("the callback must use update(), not advance()")


def test_regex_matches_mf6_and_nwt_solving_lines() -> None:
    mf6_line = "    Solving:  Stress period:     3    Time step:     1"
    nwt_line = " Solving:  Stress period:    12    Time step:     4    Groundwater-Flow Eqn."
    assert SOLVING_LINE_RE.search(mf6_line).group(1) == "3"
    assert SOLVING_LINE_RE.search(nwt_line).group(1) == "12"
    assert SOLVING_LINE_RE.search("SOLVING:  STRESS PERIOD:  2  TIME STEP:  1") is not None
    assert SOLVING_LINE_RE.search("Run end date and time: 2026/06/11") is None


def test_callback_advances_once_per_stress_period() -> None:
    handle = _RecordingHandle()
    callback = make_solving_line_callback(handle, nper=3)
    callback("    Solving:  Stress period:     1    Time step:     1")
    callback("    Solving:  Stress period:     1    Time step:     2")
    callback("    Solving:  Stress period:     2    Time step:     1")
    callback("    Solving:  Stress period:     3    Time step:     1")
    assert handle.completed == [1, 2, 3]


def test_callback_is_monotonic_and_clamped_to_nper() -> None:
    handle = _RecordingHandle()
    callback = make_solving_line_callback(handle, nper=2)
    callback("    Solving:  Stress period:     2    Time step:     1")
    callback("    Solving:  Stress period:     1    Time step:     1")
    callback("    Solving:  Stress period:     5    Time step:     1")
    assert handle.completed == [2, 2]


def test_a_long_chronicle_moves_the_bar_a_thousandth_at_a_time() -> None:
    # A daily run of 34 years writes 1 000 progress events, not 12 418, and still
    # ends on its last period.
    handle = _RecordingHandle()
    callback = make_solving_line_callback(handle, nper=12418)
    for period in range(1, 12419):
        callback(f"    Solving:  Stress period: {period:5d}    Time step:     1")
    assert len(handle.completed) <= 1000
    assert handle.completed[0] == 13
    assert handle.completed[-1] == 12418


def test_callback_forwards_noise_to_debug_log(log_records) -> None:
    handle = _RecordingHandle()
    callback = make_solving_line_callback(handle, nper=2)
    callback("MODFLOW 6 compiled Feb 12 2026")
    callback("    Solving:  Stress period:     1    Time step:     1")
    callback("Normal termination of simulation.")
    messages = [record.getMessage() for record in log_records]
    assert "MODFLOW 6 compiled Feb 12 2026" in messages
    assert "Normal termination of simulation." in messages
    assert not any("Stress period" in message for message in messages)
    assert handle.completed == [1]


def test_callback_skips_empty_lines(log_records) -> None:
    handle = _RecordingHandle()
    callback = make_solving_line_callback(handle, nper=1)
    callback("")
    callback("   ")
    callback("\n")
    assert log_records == []
    assert handle.completed == []


WRITING_LINES = [
    pytest.param("writing simulation...", "simulation", id="simulation"),
    pytest.param("  writing simulation tdis package...", "simulation tdis package", id="tdis"),
    pytest.param("  writing solution package ims_gwf...", "solution package ims_gwf", id="ims"),
    pytest.param("    writing package sfr...", "package sfr", id="sfr"),
    pytest.param("    writing model name file...", "model name file", id="name file"),
]


@pytest.mark.parametrize(("line", "item"), WRITING_LINES)
def test_writing_line(line, item) -> None:
    assert WRITING_LINE_RE.match(line).group(1) == item


def test_writing_line_ignores_information() -> None:
    assert WRITING_LINE_RE.match("INFORMATION: maxbound changed to 3328") is None


def test_stdout_to_debug_log_forwards_lines(log_records) -> None:
    seen: list[str] = []
    with stdout_to_debug_log(seen.append):
        print("writing simulation...")
        print("INFORMATION: maxbound changed")
        print("tail without newline", end="")
    assert seen == [
        "writing simulation...",
        "INFORMATION: maxbound changed",
        "tail without newline",
    ]
    messages = [record.getMessage() for record in log_records]
    assert messages == seen


def _python(code: str) -> list[str]:
    """A command that runs *code* in a fresh interpreter, standing for a MODFLOW executable."""
    return [sys.executable, "-c", code]


@pytest.mark.allow_subprocess
def test_a_process_past_its_time_limit_is_killed_with_e402(tmp_path) -> None:
    # A stuck solve prints nothing, so the limit cannot wait for a line of output.
    started = time.monotonic()
    with pytest.raises(SolverTimeoutError) as raised:
        run_executable(
            _python("import time; time.sleep(60)"), tmp_path, lambda line: None, time_limit_s=0.5
        )
    assert time.monotonic() - started < 10
    assert raised.value.code == "HMPY.E402"
    assert "solve_time_limit_s" in str(raised.value)


@pytest.mark.allow_subprocess
def test_a_process_within_its_time_limit_runs_as_without_one(tmp_path) -> None:
    command = _python("print('Normal termination of simulation')")
    assert run_executable(command, tmp_path, lambda line: None, time_limit_s=30) == (
        True,
        ["Normal termination of simulation"],
    )
    assert run_executable(command, tmp_path, lambda line: None) == (
        True,
        ["Normal termination of simulation"],
    )


@pytest.mark.allow_subprocess
def test_a_model_run_starts_the_executable_on_its_name_file(tmp_path) -> None:
    # NWT runs through run_executable, with the command flopy's run_model builds.
    script = tmp_path / "fake_nwt.py"
    script.write_text("import sys\nprint('name file', sys.argv[1])\nprint('Normal termination')\n")
    script.chmod(0o755)
    launcher = tmp_path / ("fake_nwt.bat" if sys.platform == "win32" else "fake_nwt")
    if sys.platform == "win32":
        launcher.write_text(f'@"{sys.executable}" "{script}" %*\n')
    else:
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        launcher.chmod(0o755)
    success, lines = run_model_with_progress(launcher, "model.nam", tmp_path, nper=1)
    assert success
    assert lines[0] == "name file model.nam"
