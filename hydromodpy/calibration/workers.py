"""Processes that stay alive between trials, so the next one finds what the last one left.

A trial runs in a process of its own because a solver is a library that may crash, take too long, or
hold the interpreter while it builds its input. The process is kept for the next trials: starting one
costs two seconds of imports, and the simulation it keeps makes the next one shorter.

    with Workers(8, call, open_bench) as workers:            # open_bench(folder) in each process
        score = workers.call(play_trial, place, values)      # play_trial(bench, place, values)
        names = workers.each(kept_runs)                      # kept_runs(bench) in every process

What a process opens is its bench: what it keeps from one call to the next. `call` blocks its thread,
so the loop of `search.py` drives the processes with plain threads. A trial past its limit, or a
stop, kills its process with everything it started, and the next trial gets a new one. A process
whose parent died ends by itself.

A single worker is this process: nothing is started, and an error shows where it happened.
"""

from __future__ import annotations

import os
import pickle
import secrets
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from multiprocessing.connection import Client, Connection, Listener
from pathlib import Path
from typing import Any

from hydromodpy.call import Call, StopRequested, check_stop
from hydromodpy.errors import CalibrationError, HmpError
from hydromodpy.platform import ONE_THREAD, group_options, kill_process_tree

from .method import what_failed, where_from

# %% constants
START_LIMIT_S = 120.0
"""How long a process may take to import the package and answer."""

LOOK_S = 0.2
"""Seconds between two looks at the stop flag while a trial runs."""


# %% the side of the parent
class _Process:
    """One process, and the connection to it."""

    def __init__(self, folder: Path, opening: Callable[[Path], Any]) -> None:
        """Start a process and send it what opens its bench.

        Parameters
        ----------
        folder : Path
            Folder where the solvers of the process write, deleted with it.
        opening : Callable[[Path], Any]
            Function that opens the bench from a folder, such as a partial of
            `pipeline.trial.open_bench`.
        """
        self.folder = folder  # where its solvers write, deleted with it
        self.near: Any = None  # what its last call was about
        self.words = folder.with_suffix(".txt")  # what it prints: the terminal is for the display
        self.words.parent.mkdir(parents=True, exist_ok=True)
        key = secrets.token_bytes(16)
        with Listener(authkey=key) as door, self.words.open("wb") as words:
            path = os.pathsep.join(p or str(Path.cwd()) for p in sys.path)
            self.process = subprocess.Popen(
                [sys.executable, "-c", "from hydromodpy.calibration.workers import main; main()"],
                stdin=subprocess.PIPE,
                stdout=words,
                stderr=words,
                env={**os.environ, **ONE_THREAD, "PYTHONPATH": path},
                **group_options(),
            )
            pickle.dump((door.address, key, folder), self.process.stdin)
            self.process.stdin.flush()  # left open: its end tells the process that we died
            self.link = self._answered(door)
        self.link.send_bytes(pickle.dumps(opening))

    def _answered(self, door: Listener) -> Connection:
        """The connection the process opens, refused when it dies before.

        Parameters
        ----------
        door : Listener
            Listener the process connects to. Set in `calibration.workers._Process.__init__`.

        Returns
        -------
        Connection
            Connection to the process.

        Raises
        ------
        CalibrationError
            When the process dies or does not answer within `START_LIMIT_S`.
        """
        opened: list[Connection] = []
        waiting = threading.Thread(target=lambda: opened.append(door.accept()), daemon=True)
        waiting.start()
        end = time.monotonic() + START_LIMIT_S
        while waiting.is_alive() and time.monotonic() < end and self.process.poll() is None:
            waiting.join(LOOK_S)
        if not opened:
            self.kill()
            raise CalibrationError("a process of the trials did not start", code="E600")
        return opened[0]

    def kill(self) -> None:
        """End the process and everything it started, and delete what its solvers wrote."""
        if self.process.poll() is None:
            kill_process_tree(self.process.pid)
        self.process.wait()
        shutil.rmtree(self.folder, ignore_errors=True)


class Workers:
    """`n` processes, each with its bench."""

    def __init__(self, n: int, call: Call, opening: Callable[[Path], Any]) -> None:
        """Set up the workers, without starting a process.

        Parameters
        ----------
        n : int
            Number of processes, 1 to work in this process.
        call : Call
            Call of the run, whose root holds the work folders and whose stop flag is read.
        opening : Callable[[Path], Any]
            Function that opens the bench from a folder, such as a partial of
            `pipeline.trial.open_bench`.
        """
        self.n, self.stops, self.opening = n, call, opening
        self.root = Path(call.root) / ".hmp" / "work" / f"trials-{secrets.token_hex(4)}"
        self._here: Any = None  # the bench of this process, for a single worker
        self._started = 0
        self._alive: list[_Process] = []
        self._free: list[_Process] = []
        self._busy = 0
        self._over = threading.Event()
        self._moved = threading.Condition()

    def __enter__(self) -> Workers:
        """Enter the context of the workers.

        Returns
        -------
        Workers
            The workers themselves.
        """
        return self

    def give_up(self) -> None:
        """End every call that runs or waits, in its own thread, and refuse the next ones."""
        self._over.set()

    def _go_on(self) -> None:
        """Raise when the user asked to stop, or when the session gave up.

        Raises
        ------
        StopRequested
            When the stop flag is set or the session gave up.
        """
        check_stop(self.stops)
        if self._over.is_set():
            raise StopRequested("the session ended while this trial ran")

    def __exit__(self, *_: object) -> None:
        """Kill every process and delete the work folder.

        Parameters
        ----------
        *_ : object
            Exception details of the context, unused.
        """
        self.give_up()
        with self._moved:
            processes, self._alive, self._free = self._alive, [], []
        for process in processes:
            process.kill()
        self._here = None
        shutil.rmtree(self.root, ignore_errors=True)

    def call(
        self,
        function: Callable[..., Any],
        *args: Any,
        near: Any = None,
        limit_s: float | None = None,
    ) -> Any:
        """`function(bench, *args)` in a free process. An error of the function is raised here.

        `near` says what the call is about: the free process that saw it last is taken first. Past
        `limit_s` the process is killed. In this process, the function bounds itself.

        Parameters
        ----------
        function : Callable[..., Any]
            Function to call with the bench as its first argument.
        *args : Any
            Further arguments of the function.
        near : Any, optional
            What the call is about. The free process that saw it last is taken first.
        limit_s : float | None, optional
            Time limit in s past which the process is killed, None for no limit. With one worker,
            the function bounds itself.

        Returns
        -------
        Any
            What the function returns.
        """
        self._go_on()
        if self.n == 1:
            return function(self._bench_here(), *args)
        process = self._taken(near)
        try:
            process = process or self._start()
            process.near = near
            return self._ask(process, function, args, limit_s)
        finally:
            self._released(process)

    def each(self, function: Callable[..., Any], *args: Any) -> list[Any]:
        """`function(bench, *args)` in every process that was started, once its call is over.

        Parameters
        ----------
        function : Callable[..., Any]
            Function to call with the bench as its first argument.
        *args : Any
            Further arguments of the function.

        Returns
        -------
        list[Any]
            One answer per process that is still alive.
        """
        if self.n == 1:
            return [function(self._bench_here(), *args)]
        answers = []
        for process in list(self._alive):
            if process.process.poll() is not None:  # killed while it waited, with what it kept
                self._drop(process)
            elif self._reserved(process):
                try:
                    answers.append(self._ask(process, function, args))
                finally:
                    self._released(process)
        return answers

    def _reserved(self, process: _Process) -> bool:
        """Wait until a process is free and take it. False when it died in between.

        Parameters
        ----------
        process : _Process
            Process to take, from `calibration.workers.Workers._start`.

        Returns
        -------
        bool
            True once the process is taken, False when it died in between.
        """
        with self._moved:
            while process in self._alive and process not in self._free:
                self._moved.wait(LOOK_S)
                self._go_on()
            if process not in self._free:
                return False
            self._free.remove(process)
            self._busy += 1
            return True

    def _released(self, process: _Process | None) -> None:
        """Give a process back to the free ones.

        Parameters
        ----------
        process : _Process | None
            Process taken for a call, None when none could be started. Set in
            `calibration.workers.Workers.call` or `calibration.workers.Workers.each`.
        """
        with self._moved:
            self._busy -= 1
            if process is not None and process in self._alive:
                self._free.append(process)
            self._moved.notify_all()

    def _bench_here(self) -> Any:
        """Open the bench of this process once and give it.

        Returns
        -------
        Any
            Bench of this process, for a single worker.
        """
        if self._here is None:
            self._here = self.opening(self.root / "0")
        return self._here

    def _taken(self, near: Any) -> _Process | None:
        """A free process, or None when one may be started. It waits for the others.

        Parameters
        ----------
        near : Any
            What the call is about.

        Returns
        -------
        _Process | None
            A free process, or None when a new one may be started.
        """
        with self._moved:
            while self._busy >= self.n:
                self._moved.wait(LOOK_S)
                self._go_on()
            self._busy += 1
            for dead in [one for one in self._free if one.process.poll() is not None]:
                self._free.remove(dead)
                self._drop(dead)
            for process in self._free:
                if process.near == near:
                    self._free.remove(process)
                    return process
            if len(self._alive) < self.n or not self._free:
                return None
            return self._free.pop(0)

    def _start(self) -> _Process:
        """Start one more process and wait until its bench is open.

        Returns
        -------
        _Process
            The new process.
        """
        with self._moved:
            self._started += 1
            folder = self.root / str(self._started)
        process = _Process(folder, self.opening)
        with self._moved:
            if self._over.is_set():
                process.kill()
                self._go_on()
            self._alive.append(process)
        self._ask(process, _nothing, ())  # its imports are no part of the time of a trial
        return process

    def _drop(self, process: _Process) -> None:
        """Forget a process and kill it.

        Parameters
        ----------
        process : _Process
            Process to remove.
        """
        with self._moved:
            if process in self._alive:
                self._alive.remove(process)
        process.kill()

    def _ask(
        self,
        process: _Process,
        function: Callable[..., Any],
        args: tuple,
        limit_s: float | None = None,
    ) -> Any:
        """Send a call and wait for its answer, within the time limit and the stop flag.

        Parameters
        ----------
        process : _Process
            Process that receives the call.
        function : Callable[..., Any]
            Function the process calls with its bench first.
        args : tuple
            Further arguments of the function.
        limit_s : float | None, optional
            Time limit in s, None for no limit.

        Returns
        -------
        Any
            What the function returns.

        Raises
        ------
        CalibrationError
            When the process dies or the call takes longer than `limit_s`.
        """
        started = time.monotonic()
        try:
            process.link.send_bytes(pickle.dumps((function, args)))
            while not process.link.poll(LOOK_S):
                self._go_on()
                if limit_s is not None and time.monotonic() - started > limit_s:
                    raise CalibrationError(
                        f"the trial took more than {limit_s:g} s, raise trial_limit",
                        code="E600",
                    )
            failed, answer = pickle.loads(process.link.recv_bytes())
        except (EOFError, OSError):
            self._drop(process)
            code = process.process.returncode
            last = process.words.read_text(errors="replace").strip().rpartition("\n")[2]
            raise CalibrationError(
                f"the process of the trial died with code {code}, {last or 'without a word'}: the "
                "model may need more memory",
                code="E600",
            ) from None
        except BaseException:
            self._drop(process)
            raise
        if failed:
            raise answer
        return answer


# %% the side of the process
def _nothing(bench: Any) -> None:
    """The first call of a process, answered once its bench is open.

    Parameters
    ----------
    bench : Any
        Bench of the process, unused.
    """


def _pipe_of_the_parent() -> int:
    """Take the pipe of the parent off the standard input, which becomes empty.

    On Windows a read that waits on a pipe locks it, and a library that looks at the standard input
    while it loads, or a solver that inherits it, would wait for ever.

    Returns
    -------
    int
        File descriptor of the pipe.
    """
    pipe = os.dup(0)
    empty = os.open(os.devnull, os.O_RDONLY)
    os.dup2(empty, 0)
    os.close(empty)
    return pipe


def _watch(pipe: int) -> None:
    """End this process, with the solver it runs, when the one that started it is gone.

    Parameters
    ----------
    pipe : int
        File descriptor of the pipe of the parent, whose end means that it is gone.
    """
    while os.read(pipe, 1):
        pass
    kill_process_tree(os.getpid())


def main() -> None:
    """The loop of one process: open its bench, and answer the calls one by one."""
    # what it reads comes from the parent, on this machine: it is no foreign pickle
    address, key, folder = pickle.load(sys.stdin.buffer)
    link = Client(address, authkey=key)
    threading.Thread(target=_watch, args=(_pipe_of_the_parent(),), daemon=True).start()
    bench = pickle.loads(link.recv_bytes())(folder)
    while True:
        try:
            function, args = pickle.loads(link.recv_bytes())
        except EOFError:
            return
        try:
            answer = (False, function(bench, *args))
        except Exception as error:  # noqa: BLE001 - it is raised again by the parent
            answer = (True, _portable(error))
        link.send_bytes(pickle.dumps(answer))


def _portable(error: Exception) -> Exception:
    """The error as it can cross to the parent: some do not pickle, or lose their message.

    Parameters
    ----------
    error : Exception
        Error raised in the process.

    Returns
    -------
    Exception
        The same error, or a `CalibrationError` with its text when it does not pickle.
    """
    if not isinstance(error, HmpError):
        error.add_note(where_from(error))
    try:
        if str(pickle.loads(pickle.dumps(error))) == str(error):
            return error
    except Exception:  # noqa: BLE001 - whatever the reason, its text goes instead
        pass
    return CalibrationError(what_failed(error), code="E600")
