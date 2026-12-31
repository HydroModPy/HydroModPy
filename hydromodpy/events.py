"""What a run says while it works: its steps, how far a loop is, its notes and its warnings.

    with doing(call, "mesh"):                   # a span of the clock, told to who listens
        note(f"{n} cells")                      # a fact: in the log, and beside the step
        count(k, n, f"period {k} of {n}")       # how far a loop is
        warn("the lake is narrower than a cell")

A listener is a function that takes an `Event`. A call holds its listeners: the display of the
command line (`screen.py`), and the file `logs/run.log` that `logged` adds for the time of a run.

`doing` takes the listeners of the call and holds them for its block, in its own thread. So what is
said inside needs no call, and a science module writes `warn(text)` without knowing who listens.
"""

from __future__ import annotations

import dataclasses
import platform
import sys
import threading
import time
import warnings
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path

from hydromodpy.call import Call, Event

# %% constants
COUNT_S = 30.0
"""Seconds between two lines that say how far a loop is, in a log or a pipe."""

_OPEN: ContextVar[tuple[str, float, tuple]] = ContextVar("open step", default=("", 0.0, ()))
"""The step this thread is in: its path, when it started, who listens. `doing` and `heard` set it and
put it back, so two runs in two threads never see each other's."""


# %% saying something
def tell(kind: str, text: str = "", **more) -> bool:
    """Tell the listeners of the open step. True when a person reads one of them now.

    Parameters
    ----------
    kind : str
        Kind of the event: start, end, failed, stopped, count, note, detail, warning or error.
    text : str, optional
        Words of the event.
    **more : float, str or None
        Other fields of `call.Event`, namely `done`, `total` and `under` of a count.

    Returns
    -------
    bool
        True when a person reads one of the listeners now.
    """
    path, since, listeners = _OPEN.get()
    event = Event(kind, path, since, text, **more)
    read = False
    for listener in listeners:
        with suppress(OSError):  # a full disk or a closed pipe does not stop a run
            read |= listener(event)
    return read


def note(text: str) -> None:
    """A fact worth a line of the log. The display shows the last one beside its step.

    Parameters
    ----------
    text : str
        The fact to tell, in words.
    """
    tell("note", text)


def detail(text: str) -> None:
    """A text the display never draws, what a program printed for instance. Plain lines have it.

    Parameters
    ----------
    text : str
        Text to tell, such as what a program printed. Set in `pipeline.run._play`.
    """
    tell("detail", text)


def count(done: float, total: float | None, text: str, under: str = "") -> None:
    """How far a loop is. `text` says it in words, `period 12 of 36`, `under` what runs now.

    Parameters
    ----------
    done : float
        Amount of the loop already done, in the unit of `total`.
    total : float | None
        Amount to reach, None when nobody knows it.
    text : str
        Progress in words, such as `period 12 of 36`.
    under : str, optional
        Lines about what runs now, for a display only. Set in `campaign.run._play_all`.
    """
    tell("count", text, done=done, total=total, under=under)


def warn(text: str, stacklevel: int = 2) -> None:
    """Something the user has to look at. The log keeps it, and the display shows it.

    Without a display it is also a Python warning, so a script sees it like the one of any library.

    Parameters
    ----------
    text : str
        Warning to tell the user.
    stacklevel : int, optional
        Frame the Python warning points to, counted from the caller of this function as in
        `warnings.warn`. Used only when no display reads the warning.
    """
    if not tell("warning", text):
        warnings.warn(text, UserWarning, stacklevel=stacklevel + 1)


@contextmanager
def doing(call: Call, name: str) -> Iterator[None]:
    """One step a user waits for: a span of the clock that the listeners of the call hear about.

    Parameters
    ----------
    call : Call
        Call of the run, whose listeners hear the step and whose clock times it.
    name : str
        Name of the step, such as "mesh", joined with "/" to the steps open around it.
    """
    around, _, _ = _OPEN.get()
    path = f"{around}/{name}" if around else name
    before = _OPEN.set((path, time.perf_counter(), call.listeners))
    tell("start")
    ended = "end"
    try:
        with call.clock.span(name):
            yield
    except BaseException as error:
        ended = "stopped" if isinstance(error, KeyboardInterrupt) else "failed"
        raise
    finally:
        try:
            tell(ended)
        finally:  # even if Ctrl-C falls while the last line is drawn
            _OPEN.reset(before)


# %% listening
@contextmanager
def heard(call: Call) -> Iterator[None]:
    """Let the listeners of the call hear what is said in the block, outside of its steps too.

    Parameters
    ----------
    call : Call
        Call of the run, whose listeners hear the events of the block. Set in `cli.main.main` or
        `events.logged`.
    """
    path, since, _ = _OPEN.get()
    before = _OPEN.set((path, since, call.listeners))
    try:
        yield
    finally:
        _OPEN.reset(before)


@contextmanager
def logged(call: Call, path: Path) -> Iterator[Call]:
    """Give the call whose events are also written in the file `path`, for one block.

    An error is written too, and says where the log is.

    Parameters
    ----------
    call : Call
        Call of the run, to which the log listener is added.
    path : Path
        Log file, such as the one `runs.folder.log_of` gives. Its parent folder is created if
        needed. From `runs.folder.log_of`.

    Yields
    ------
    Call
        Copy of the call with one more listener that writes the file.
    """

    def write(line: str) -> None:
        """Append one line to the log file.

        Parameters
        ----------
        line : str
            Text of the line, without its final newline.
        """
        # opened for each line: a killed run loses nothing, and its folder can be moved or deleted
        with path.open("a", encoding="utf-8") as file:
            file.write(line + "\n")

    with suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            from importlib.metadata import version

            python = f"python {platform.python_version()}, {platform.platform()}"
            write(f"{_now()} hydromodpy {version('hydromodpy')}, {python}")
    call = dataclasses.replace(call, listeners=(*call.listeners, Lines(write)))
    with heard(call):
        try:
            yield call
        except BaseException as error:
            tell("error", str(error) or type(error).__name__)
            error.add_note(f"log: {path}")
            raise


# %% the listeners that write
WORDS = {
    "start": "starts",
    "end": "done in",
    "failed": "FAILED after",
    "stopped": "stopped after",
    "warning": "WARNING",
    "error": "ERROR",
}
"""How a line of a log begins, for the events that are not a plain text."""


class Lines:
    """A listener that writes one line per event: a log, a pipe, the file of a campaign case."""

    def __init__(self, write: Callable[[str], None], *, read: bool = False) -> None:
        """Set the writer of the lines and whether a person reads them.

        Parameters
        ----------
        write : Callable[[str], None]
            Function that receives each line, without its final newline.
        read : bool, optional
            True when a person looks at these lines now.
        """
        self.write, self.read = write, read  # `read`: a person looks at these lines now
        self.last = time.monotonic()
        self.said: set[tuple[str, str]] = set()
        self.lock = threading.Lock()  # the trials of a calibration end in several threads

    def __call__(self, event: Event) -> bool:
        """Write the line of one event.

        A count within `COUNT_S` seconds of the last line is skipped, and so is a warning or a
        detail already said.

        Parameters
        ----------
        event : Event
            Event told by the run, from `events.tell`.

        Returns
        -------
        bool
            The `read` flag of the listener.
        """
        with self.lock:
            if event.kind == "count" and time.monotonic() - self.last < COUNT_S:
                return self.read
            # a model is read twice, and a library repeats itself
            if event.kind in ("warning", "detail"):
                if (event.kind, event.text) in self.said:
                    return self.read
                self.said.add((event.kind, event.text))
            self.last = time.monotonic()
            self.write(self.line(event))
        return self.read

    def line(self, event: Event) -> str:
        """The date, the step, the words. The other lines of a long text are moved right.

        Parameters
        ----------
        event : Event
            Event to format, from `events.tell`.

        Returns
        -------
        str
            Date in UTC, step and words. The following lines of a long text are indented.
        """
        text = event.text
        if event.kind in ("end", "failed", "stopped"):
            text = duration(time.perf_counter() - event.since)
        first, *others = text.splitlines() or [""]
        words = " ".join(filter(None, (WORDS.get(event.kind), first)))
        return "\n    ".join([f"{_now()} {event.step:<11} {words}", *others])


class Warnings(list):
    """A listener that keeps the warnings, for a trial: its process has no display."""

    def __call__(self, event: Event) -> bool:
        """Keep the text of the event when it is a warning.

        Parameters
        ----------
        event : Event
            Event told by the run, from `events.tell`.

        Returns
        -------
        bool
            Always True.
        """
        if event.kind == "warning":
            self.append(event.text)
        return True


def to_stream(line: str) -> None:
    """Write a line of `Lines` on the standard error, which leaves the result alone on the output.

    Parameters
    ----------
    line : str
        Text to print, from `events.Lines.line`.
    """
    print(line, file=sys.stderr, flush=True)


def duration(seconds: float) -> str:
    """A duration to read: 0.4 s, 39 s, 2 min 05 s, 1 h 12 min.

    Parameters
    ----------
    seconds : float
        Duration in seconds.

    Returns
    -------
    str
        The duration in words, in s, min or h.
    """
    if seconds < 10:
        return f"{seconds:.1f} s"
    minutes, rest = divmod(round(seconds), 60)
    if minutes < 60:
        return f"{minutes} min {rest:02d} s" if minutes else f"{rest} s"
    return f"{minutes // 60} h {minutes % 60:02d} min"


def _now() -> str:
    """Give the current time in UTC.

    Returns
    -------
    str
        Time as `YYYY-MM-DDTHH:MM:SSZ`.
    """
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
