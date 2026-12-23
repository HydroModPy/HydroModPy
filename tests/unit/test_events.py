"""What a run says: the log and the display hear the same events, and two runs never mix."""

from __future__ import annotations

import dataclasses
import json
import os
import pickle
import subprocess
import sys
import threading
import warnings

import pytest

from hydromodpy.call import Call, Clock, Event
from hydromodpy.cli.main import _say_a_warning
from hydromodpy.errors import SolverError
from hydromodpy.events import Lines, count, doing, duration, logged, note, tell, warn
from hydromodpy.pipeline.run import run
from hydromodpy.runs.folder import log_of, reopen, seal_problems
from hydromodpy.screen import Screen, display
from tests.small_project import small, small_file

STORM = "model.recharge.values=[0.1, 0.1, 0.1, 0.1, 400.0, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1]"


class Heard(list):
    """A listener that keeps every event."""

    def __call__(self, event: Event) -> bool:
        self.append(event)
        return True


def test_a_step_tells_its_start_its_words_and_its_end(scratch):
    heard = Heard()
    call = dataclasses.replace(Call.local(scratch, clock=Clock()), listeners=(heard,))
    with doing(call, "solve"), doing(call, "period"):
        count(1, 2, "1 of 2")
    with pytest.raises(ValueError), doing(call, "record"):
        raise ValueError
    said = [(e.kind, e.step) for e in heard]
    assert said == [
        ("start", "solve"),
        ("start", "solve/period"),
        ("count", "solve/period"),
        ("end", "solve/period"),
        ("end", "solve"),
        ("start", "record"),
        ("failed", "record"),
    ]
    assert set(call.clock.totals) == {"solve", "solve/period", "record"}  # the paths of the profile
    assert not tell("note", "nobody listens outside of a step")


def test_a_warning_is_a_python_one_unless_a_person_reads_it(scratch):
    lines, heard = [], Heard()
    call = dataclasses.replace(Call.local(scratch), listeners=(Lines(lines.append),))
    with pytest.warns(UserWarning, match="shallow"), doing(call, "mesh"):
        warn("the lake is shallow")
        warn("the lake is shallow")  # the log says it once
    assert sum("WARNING the lake is shallow" in line for line in lines) == 1
    call = dataclasses.replace(call, listeners=(heard,))
    with warnings.catch_warnings(), doing(call, "mesh"):
        warnings.simplefilter("error")
        warn("the lake is shallow")


def test_the_deprecations_of_a_library_are_not_drawn(scratch, capfd):
    lines = []
    call = dataclasses.replace(Call.local(scratch), listeners=(Lines(lines.append),))
    with doing(call, "site"):
        _say_a_warning("use `@`", PendingDeprecationWarning, "rasterio/windows.py", 360)
    _say_a_warning("use `@`", PendingDeprecationWarning, "rasterio/windows.py", 360)
    assert "use `@`" in lines[1] and "WARNING" not in lines[1]
    assert capfd.readouterr().err == ""


def test_a_call_with_a_display_travels_without_it(scratch):
    call = dataclasses.replace(Call.local(scratch), listeners=(Screen(),))
    assert pickle.loads(pickle.dumps(call)).listeners == ()


def test_the_log_is_no_part_of_the_seal(scratch):
    done = run(small(scratch, 'export=[{variable="discharge"}]'))
    log = log_of(done.path).read_text(encoding="utf-8")
    assert log.index("seal        done in") < log.index("export      done in")
    assert seal_problems(done.path) == []


def test_a_log_that_cannot_be_written_stops_nothing(scratch):
    folder = scratch / "gone"
    with logged(Call.local(scratch), folder / "run.log") as call:
        (folder / "run.log").unlink()
        folder.rmdir()  # what `withdraw` does when the same solution is there
        with doing(call, "site"):
            note("said to nobody")
    assert not folder.exists()


def test_a_failed_run_says_where_its_log_is(scratch):
    with pytest.raises(SolverError) as raised:
        run(small(scratch, STORM, "solver.outer_maximum=8"))
    folder = scratch / "runs" / "small"
    log = log_of(folder).read_text(encoding="utf-8")
    assert "solve       FAILED after" in log and "ERROR HMPY.E401" in log
    assert "convergence failure" in log  # the last lines of MODFLOW
    assert raised.value.__notes__ == [f"log: {log_of(folder)}"]
    reopen(scratch, "small")
    assert (folder / "attempts" / "1" / "logs" / "run.log").is_file()


def test_two_runs_in_two_threads_keep_their_own_log(scratch):
    gate = threading.Barrier(2)

    def work(name: str) -> None:
        with logged(Call.local(scratch), scratch / name / "run.log") as call:
            gate.wait(timeout=60)
            for k in range(200):
                with doing(call, "solve"):
                    note(f"{name} {k}")

    threads = [threading.Thread(target=work, args=(name,)) for name in ("a", "b")]
    for one in threads:
        one.start()
    for one in threads:
        one.join(timeout=60)
    for name, other in (("a", "b"), ("b", "a")):
        text = (scratch / name / "run.log").read_text()
        assert f"{name} 199" in text and f" {other} " not in text


def test_a_listener_that_cannot_write_stops_nothing(scratch):
    def closed(line: str) -> None:
        raise BrokenPipeError

    call = dataclasses.replace(Call.local(scratch), listeners=(Lines(closed, read=True),))
    with doing(call, "solve"):
        assert not tell("note", "said to a closed pipe")


def test_the_display_leaves_the_streams_of_the_process_alone(scratch):
    streams = sys.stdout, sys.stderr
    call = dataclasses.replace(Call.local(scratch), listeners=(Screen(),))
    with doing(call, "solve"):
        assert (sys.stdout, sys.stderr) == streams


@pytest.mark.parametrize("encoding", ["utf-8", "cp1252"])
def test_a_pipe_gets_plain_lines_and_a_clean_result(scratch, encoding):
    file = small_file(scratch)
    done = subprocess.run(
        [sys.executable, "-m", "hydromodpy", "run", str(file), "-o", "json"],
        capture_output=True,
        env=os.environ | {"PYTHONIOENCODING": encoding},
        check=True,
    )
    assert json.loads(done.stdout)["status"] == "completed"
    assert b"\x1b" not in done.stderr and b"solve       done in" in done.stderr


def test_a_script_is_silent_and_a_quiet_command_too(scratch, capfd):
    run(small(scratch))
    assert capfd.readouterr() == ("", "")
    assert isinstance(display(), Lines)  # pytest is no terminal


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(0.04, "0.0 s"), (39.3, "39 s"), (125, "2 min 05 s"), (4320, "1 h 12 min")],
)
def test_a_duration_reads(seconds, text):
    assert duration(seconds) == text
