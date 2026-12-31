"""`Workers`: the processes that play the trials, with small functions of this module.

Each test starts its own pool of two processes (about two seconds each). An error of the
function comes back with its class and its message, a call past its limit is refused and the
next one runs on a new process, a process that dies is replaced, `near` picks the process that
served last, `each` answers once per started process, a stop flag ends the waiting call, and a
single worker runs in this process. A process leaves its standard input free, and ends when the
one that started it is gone.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

import pytest

from hydromodpy.calibration.workers import Workers
from hydromodpy.call import Call, StopRequested, request_stop, stop_flag_of
from hydromodpy.errors import CalibrationError

# a process of `Workers` unpickles the functions of this module, so it imports the clone root
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def opening(folder: Path) -> list:
    """The bench of a process: a list, so a call can tell two processes apart by it."""
    return []


def add(bench: list, a: int, b: int) -> int:
    """Add two numbers and keep the sum in the bench."""
    bench.append(a + b)
    return a + b


def boom(bench: list) -> None:
    """Fail like a solver that crashes."""
    raise RuntimeError("the model failed")


def slow(bench: list, seconds: float) -> float:
    """Sleep, like a long solve."""
    time.sleep(seconds)
    return seconds


def die(bench: list) -> None:
    """Kill its own process, like a solver that segfaults."""
    os.kill(os.getpid(), 9)


def who(bench: list) -> int:
    """The identity of the bench, to see which process answered."""
    return id(bench)


def read_stdin(bench: list) -> bytes:
    """Read the standard input, as a library that looks at it while it loads."""
    return os.read(0, 1)


def pool(scratch: Path) -> Workers:
    """Two processes on `scratch`."""
    return Workers(2, Call.local(scratch), opening)


def test_an_error_comes_back_with_its_class_and_its_message(scratch):
    with pool(scratch) as workers:
        assert workers.call(add, 2, 3) == 5
        with pytest.raises(RuntimeError, match="the model failed"):
            workers.call(boom)
        assert workers.call(add, 4, 5) == 9  # the pool goes on


def test_a_call_past_its_limit_is_refused_and_the_next_one_runs(scratch):
    with pool(scratch) as workers:
        with pytest.raises(CalibrationError, match="E600.*took more than 0.4 s") as caught:
            workers.call(slow, 5.0, limit_s=0.4)
        assert caught.value.code == "E600"
        assert workers.call(add, 6, 7) == 13


def test_a_process_that_dies_is_replaced(scratch):
    with pool(scratch) as workers:
        with pytest.raises(CalibrationError, match="E600.*died with code -9"):
            workers.call(die)
        assert workers.call(add, 8, 9) == 17


def test_the_standard_input_of_a_process_is_free(scratch):
    with pool(scratch) as workers:
        assert workers.call(read_stdin, limit_s=10.0) == b""


def test_a_process_ends_when_the_one_that_started_it_is_gone(scratch):
    with pool(scratch) as workers:
        workers.call(who)
        process = workers._alive[0].process
        process.stdin.close()  # what the system does when this process dies
        process.wait(timeout=10.0)


def test_near_takes_the_process_that_served_last_and_each_answers_once_per_process(scratch):
    with pool(scratch) as workers:
        first = workers.call(who, near="a")
        assert workers.call(who, near="a") == first  # the same process
        second = workers.call(who, near="b")
        assert second != first
        assert sorted(workers.each(add, 1, 1)) == [2, 2]  # one answer per started process


def test_a_stop_flag_ends_the_waiting_call(scratch):
    folder = scratch / "session"
    folder.mkdir()
    call = Call(root=scratch, data_root=scratch, stop_flag=stop_flag_of(folder))
    with Workers(2, call, opening) as workers:
        threading.Timer(1.0, request_stop, args=(folder, "now", "test")).start()
        with pytest.raises(StopRequested, match="stop requested at now"):
            workers.call(slow, 8.0)
        stop_flag_of(folder).unlink()
        assert workers.call(add, 1, 2) == 3  # the killed process is replaced


def test_a_session_that_gives_up_ends_its_calls_and_takes_no_other(scratch):
    with Workers(2, Call.local(scratch), opening) as workers:
        threading.Timer(1.0, workers.give_up).start()
        for seconds in (8.0, 0.0):
            with pytest.raises(StopRequested, match="the session ended"):
                workers.call(slow, seconds)


def test_a_single_worker_runs_in_this_process(scratch):
    with Workers(1, Call.local(scratch), opening) as workers:
        bench = workers.call(who)
        assert workers.call(who) == bench  # no process was started, the bench is one
        assert workers.each(add, 1, 2) == [3]
