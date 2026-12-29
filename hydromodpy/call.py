"""What one run may touch: its bounds, its folders, its stop flag and its clock.

A `Call` is passed by argument to the functions that leave the process: a data source,
a solve, the record of a run. Science never takes one. It is never global, so two runs
in two threads hold two calls, two stop flags and two clocks.

`Call.local(root)` serves a script. `Call.bounded(root, hosts=..., ...)` serves a server
that plays other people's documents: it names the hosts and the roots a run may use.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

LOCKFILE_NAME = "hydromodpy.lock"
"""The file of a project that pins its input data, see `Call.lock`."""

STOP_SCHEMA = "hydromodpy.stop.v1"
"""Schema of a stop flag `<run>/.hmp/stop.json`: `{"schema", "at", "host"}`."""

MAX_DOWNLOAD_BYTES = 2_147_483_648
"""Ceiling of one download, 2 GiB, of a call that names no other."""


@dataclass(frozen=True)
class Event:
    """One thing a run says, told to each listener of its call.

    The functions of `events.py` make them.

    `kind` is start, end, failed or stopped for a step, else count, note, detail, warning or error.

    Parameters
    ----------
    kind : str
        "start", "end", "failed" or "stopped" for a step, else "count", "note", "detail", "warning"
        or "error".
    step : str
        Open steps joined by "/", as in the profile, empty outside of them.
    since : float
        Start of the step on the performance counter, in s.
    text : str, optional
        Text of the event.
    done : float, optional
        Progress of a count.
    total : float | None, optional
        Total of a count, None when nobody knows it.
    under : str, optional
        Lines of a count about what runs now, for a display only.
    """

    kind: str
    step: str  # the open steps joined by "/", as in the profile, empty outside of them
    since: float  # time.perf_counter() at which the step started
    text: str = ""
    done: float = 0.0  # of a count
    total: float | None = None  # of a count, None when nobody knows it
    under: str = ""  # of a count, lines about what runs now, for a display only


Listener = Callable[[Event], bool]
"""What hears a run. It gives True when a person reads it now, see `events.py`."""


class StopRequested(KeyboardInterrupt):
    """A stop asked through the stop flag. It unwinds the stack like Ctrl-C."""


class OutOfBounds(PermissionError):
    """A host or a path that the bounds of the call do not allow."""


def host_key(host: str) -> str:
    """Comparison form of a host: lower case, IDNA, port removed.

    Parameters
    ----------
    host : str
        Host name, with or without a port.

    Returns
    -------
    str
        Lower-case IDNA host name without the port.
    """
    name = host.strip().lower()
    if name.startswith("[") and "]" in name:
        name = name[1 : name.index("]")]  # an IPv6 literal, with or without its port
    else:
        head, sep, port = name.rpartition(":")
        if sep and ":" not in head and port.isdigit():
            name = head
    try:
        return name.encode("idna").decode("ascii").lower()
    except UnicodeError:  # a label longer than 63 bytes keeps its lowered form
        return name


@dataclass(frozen=True)
class Bounds:
    """Hosts, roots, bytes and seconds a run may use.

    `hosts=None` allows every host, an empty set means offline. `roots=None` bounds no
    path. A named root is absolute and resolved, so a link out of it is refused.
    `timeout_s` is the longest wait for one network request, None when the call gives none.
    A project file may lower these limits in [data.network], never raise them.

    Parameters
    ----------
    hosts : frozenset[str] | None, optional
        Allowed hosts, None for every host, an empty set for offline.
    roots : tuple[Path, ...] | None, optional
        Allowed roots, absolute and resolved, None to bound no path.
    max_download_bytes : int, optional
        Ceiling of one download, in bytes.
    timeout_s : float | None, optional
        Longest wait for one network request, in s, None when the call gives none.
    seconds : float | None, optional
        Time a run may use, in s, None for no limit.
    """

    hosts: frozenset[str] | None = None
    roots: tuple[Path, ...] | None = None
    max_download_bytes: int = MAX_DOWNLOAD_BYTES
    timeout_s: float | None = None
    seconds: float | None = None

    def __post_init__(self) -> None:
        """Check the limits and normalise the hosts and roots.

        Raises
        ------
        ValueError
            When a limit is not positive, or a host or a root is malformed.
        """
        if (
            isinstance(self.max_download_bytes, bool)
            or not isinstance(self.max_download_bytes, int)
            or self.max_download_bytes <= 0
        ):
            raise ValueError(
                f"max_download_bytes={self.max_download_bytes!r} is not a positive number of bytes"
            )
        if self.timeout_s is not None and (
            isinstance(self.timeout_s, bool)
            or not isinstance(self.timeout_s, (int, float))
            or self.timeout_s <= 0
        ):
            raise ValueError(f"timeout_s={self.timeout_s!r} is not a positive delay")
        if self.seconds is not None and self.seconds <= 0:
            raise ValueError(f"seconds={self.seconds!r} is not a positive duration")
        if self.hosts is not None:
            object.__setattr__(self, "hosts", frozenset(_checked_host(h) for h in self.hosts))
        if self.roots is not None:
            object.__setattr__(self, "roots", tuple(_checked_root(r) for r in self.roots))


def _checked_host(host: str) -> str:
    """Check one host name and give its comparison form.

    Parameters
    ----------
    host : str
        Host name without scheme or path. Set in `call.Bounds.__post_init__`.

    Returns
    -------
    str
        Host as `call.host_key` gives it.

    Raises
    ------
    ValueError
        When it is empty or carries a scheme or a path.
    """
    if not isinstance(host, str) or not host.strip():
        raise ValueError(f"hosts carries {host!r}, which is not a host name")
    if "://" in host:
        raise ValueError(f"hosts carries {host!r} with a scheme. Name the host only")
    if any(c in host for c in "/?#"):
        raise ValueError(f"hosts carries {host!r} with a path. Name the host only")
    return host_key(host)


def _checked_root(root: Path | str) -> Path:
    """Check one root and resolve it.

    Parameters
    ----------
    root : Path | str
        Absolute folder, `~` allowed. Set in `call.Bounds.__post_init__`.

    Returns
    -------
    Path
        Resolved path.

    Raises
    ------
    ValueError
        When the path is relative.
    """
    path = Path(root).expanduser()
    if not path.is_absolute():
        raise ValueError(f"roots carries {root}, a relative path. Pass an absolute one")
    return path.resolve()


def permits_host(bounds: Bounds, host: str) -> bool:
    """True when the call may contact `host`.

    Parameters
    ----------
    bounds : Bounds
        Bounds of the call, from `Call.bounds`.
    host : str
        Host to contact.

    Returns
    -------
    bool
        True when the host is allowed.
    """
    if bounds.hosts is None:
        return True
    return host_key(host) in bounds.hosts


def permits_path(bounds: Bounds, path: Path | str) -> bool:
    """True when `path`, resolved, sits under a root of the call.

    Parameters
    ----------
    bounds : Bounds
        Bounds of the call, from `Call.bounds`.
    path : Path | str
        Path to check, resolved before the test.

    Returns
    -------
    bool
        True when the path is under a root.
    """
    if bounds.roots is None:
        return True
    candidate = Path(path).expanduser().resolve()
    return any(candidate.is_relative_to(root) for root in bounds.roots)


def require_host(bounds: Bounds, host: str, why: str) -> None:
    """Refuse a host the call does not allow, with the sentence to act on.

    Parameters
    ----------
    bounds : Bounds
        Bounds of the call, from `Call.bounds`.
    host : str
        Host to contact.
    why : str
        Start of the refusal message, which says what asks for the host.

    Raises
    ------
    OutOfBounds
        When the host is not allowed.
    """
    if not permits_host(bounds, host):
        allowed = ", ".join(sorted(bounds.hosts or ())) or "none: this call is offline"
        raise OutOfBounds(
            f"{why}: the host {host!r} is not allowed ({allowed}). Allow it with --allow-host {host}"
        )


def require_path(bounds: Bounds, path: Path | str, why: str) -> None:
    """Refuse a path outside the roots of the call.

    Parameters
    ----------
    bounds : Bounds
        Bounds of the call, from `Call.bounds`.
    path : Path | str
        Path to check.
    why : str
        Start of the refusal message, which says what asks for the path.

    Raises
    ------
    OutOfBounds
        When the path is outside the allowed roots.
    """
    if not permits_path(bounds, path):
        roots = ", ".join(str(r) for r in bounds.roots or ()) or "none"
        raise OutOfBounds(
            f"{why}: the path {Path(path)} is outside the allowed roots ({roots}). Allow it with --allow-root"
        )


# --- the clock ---------------------------------------------------------------------


def _rss_mb() -> float | None:
    """Read the peak resident memory of this process.

    Returns
    -------
    float | None
        Peak memory in MiB, None on a system without `resource`.
    """
    try:
        import resource
    except ImportError:  # Windows
        return None
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / 2**20 if sys.platform == "darwin" else peak / 1024.0


@dataclass
class Clock:
    """Nested spans and counters of one run, aggregated by path (count, total, max).

    A span is named where it opens, and its path joins the names of the spans open above
    it in the same thread. A million Newton iterations cost one row per path. A clock that
    is off costs one attribute test per span.

    Parameters
    ----------
    on : bool, optional
        False to measure nothing.
    timeline : bool, optional
        True to keep each span in `events`.
    totals : dict, optional
        By path, [count, total time in s, largest time in s].
    events : list, optional
        Spans as (path, thread, start in s, duration in s).
    counts : dict, optional
        Number counted under each path.
    _local : threading.local, optional
        Stack of the open spans of each thread.
    _origin : float, optional
        Performance counter when the clock started, in s.
    """

    on: bool = True
    timeline: bool = False
    totals: dict = field(default_factory=dict)  # path -> [count, total_s, max_s]
    events: list = field(default_factory=list)  # (path, thread, start_s, duration_s)
    counts: dict = field(default_factory=dict)  # path -> number
    _local: threading.local = field(default_factory=threading.local, repr=False)
    _origin: float = field(default_factory=time.perf_counter, repr=False)

    def __getstate__(self) -> dict:
        """Give the settings that travel to another process.

        Returns
        -------
        dict
            The `on` and `timeline` flags only.
        """
        # a thread local does not travel to another process, where the clock starts from nothing
        return {"on": self.on, "timeline": self.timeline}

    def __setstate__(self, state: dict) -> None:
        """Start an empty clock from the pickled settings.

        Parameters
        ----------
        state : dict
            The `on` and `timeline` flags.
        """
        self.__init__(**state)

    def _path(self, name: str) -> tuple[list, str]:
        """Give the span stack of this thread and the path of a name under it.

        Parameters
        ----------
        name : str
            Name of a span or a counter.

        Returns
        -------
        stack : list
            Names of the open spans of this thread.
        path : str
            Names of the open spans and `name`, joined by "/".
        """
        stack = getattr(self._local, "stack", None)
        if stack is None:
            stack = self._local.stack = []
        return stack, "/".join([*stack, name])

    @contextmanager
    def span(self, name: str) -> Iterator[None]:
        """Time the block under `name`, nested under the open spans.

        Parameters
        ----------
        name : str
            Name of the span.
        """
        if not self.on:
            yield
            return
        stack, path = self._path(name)
        stack.append(name)
        start = time.perf_counter()
        try:
            yield
        finally:
            duration = time.perf_counter() - start
            stack.pop()
            row = self.totals.get(path)
            if row is None:
                self.totals[path] = [1, duration, duration]
            else:
                row[0] += 1
                row[1] += duration
                row[2] = max(row[2], duration)
            if self.timeline:
                self.events.append((path, threading.get_ident(), start - self._origin, duration))

    def count(self, name: str, n: float = 1) -> None:
        """Add `n` to a counter under the open spans, Newton iterations for instance.

        Parameters
        ----------
        name : str
            Name of the counter.
        n : float, optional
            Amount to add.
        """
        if self.on:
            _, path = self._path(name)
            self.counts[path] = self.counts.get(path, 0) + n

    def add(self, name: str, seconds: float, n: int = 1) -> None:
        """Record a time measured elsewhere, read from a solver listing for instance.

        Parameters
        ----------
        name : str
            Name of the span.
        seconds : float
            Total measured time, in s.
        n : int, optional
            Number of occurrences this time covers.
        """
        if self.on:
            _, path = self._path(name)
            row = self.totals.setdefault(path, [0, 0.0, 0.0])
            row[0] += n
            row[1] += seconds
            row[2] = max(row[2], seconds / max(n, 1))

    def merge(self, other: Clock) -> None:
        """Sum another clock into this one, the trials of a calibration for instance.

        Parameters
        ----------
        other : Clock
            Clock whose totals and counts are added.
        """
        for path, (c, t, m) in other.totals.items():
            row = self.totals.setdefault(path, [0, 0.0, 0.0])
            row[0] += c
            row[1] += t
            row[2] = max(row[2], m)
        for path, n in other.counts.items():
            self.counts[path] = self.counts.get(path, 0) + n


def profile_table(clock: Clock):
    """One row per path with its share of its parent, written as profile.parquet.

    Parameters
    ----------
    clock : Clock
        Clock of a run.

    Returns
    -------
    pandas.DataFrame
        Columns path, depth, count, total_s, max_s, n and share of the parent time. The peak memory
        in MiB is in `attrs["max_rss_mb"]`.
    """
    import pandas as pd

    rows = [
        {
            "path": p,
            "depth": p.count("/"),
            "count": c,
            "total_s": t,
            "max_s": m,
            "n": clock.counts.get(p),
        }
        for p, (c, t, m) in clock.totals.items()
    ]
    rows += [
        {"path": p, "depth": p.count("/"), "count": None, "total_s": None, "max_s": None, "n": n}
        for p, n in clock.counts.items()
        if p not in clock.totals
    ]
    columns = ["path", "depth", "count", "total_s", "max_s", "n"]
    df = pd.DataFrame(rows, columns=columns).sort_values("path", ignore_index=True)
    parent = [path.rpartition("/")[0] for path in df["path"]]
    totals = dict(zip(df["path"], df["total_s"], strict=True))
    df["share"] = [
        t / totals[p] if totals.get(p) else None for p, t in zip(parent, df["total_s"], strict=True)
    ]
    df.attrs["max_rss_mb"] = _rss_mb()
    return df


def off() -> Clock:
    """A clock that measures nothing.

    Returns
    -------
    Clock
        Clock with `on` False.
    """
    return Clock(on=False)


# --- the call ----------------------------------------------------------------------


@dataclass(frozen=True)
class Call:
    """What one run may touch, passed by argument, never global.

    `root` holds `runs/` and `.hmp/` (the project folder). `data_root` holds `downloads/` and the
    files of the `data:` paths. `lock` is the lockfile of a frozen run, where a cache miss is refused.
    `stop_flag` is read at every step: its presence stops the run. `pulse` is called at the
    same places, so a run says it is alive. `work` is the folder the solvers write in, another
    one for each process of a calibration, so what a killed process leaves is found and deleted.
    `listeners` hear what the run says, see `events.py`. They stay in this process.
    `network` is the [data.network] table of the project, which the steps that load data set and
    `data/http.py` reads. None stands for its defaults.

    Parameters
    ----------
    root : Path
        Project folder, which holds `runs/` and `.hmp/`.
    data_root : Path
        Folder of `downloads/` and of the `data:` paths.
    bounds : Bounds, optional
        Hosts, roots, bytes and seconds the run may use.
    lock : Path | None, optional
        Lockfile of a frozen run, where a cache miss is refused, None for a run that is not frozen.
    stop_flag : Path | None, optional
        File whose presence stops the run, None for none.
    clock : Clock, optional
        Clock of the run.
    pulse : Callable[[], None] | None, optional
        Function called where the stop flag is read, so the run says it is alive.
    deadline : float | None, optional
        Monotonic time at which `bounds.seconds` is used up, in s.
    work : Path | None, optional
        Folder the solvers write in, `<root>/.hmp/work` when None.
    listeners : tuple[Listener, ...], optional
        Functions that hear what the run says, see `events.py`. They stay in this process.
    network : Any, optional
        The [data.network] table of the project, read by `data/http.py`, None for its defaults.
    """

    root: Path
    data_root: Path
    bounds: Bounds = field(default_factory=Bounds)
    lock: Path | None = None
    stop_flag: Path | None = None
    clock: Clock = field(default_factory=off)
    pulse: Callable[[], None] | None = field(default=None, repr=False)
    deadline: float | None = None  # time.monotonic() at which `bounds.seconds` is used up
    work: Path | None = None  # where the solvers write, `<root>/.hmp/work` when None
    listeners: tuple[Listener, ...] = field(default=(), repr=False)
    network: Any = None  # a `NetworkNumbers` of data/http.py, which is above this module

    @property
    def downloads(self) -> Path:
        """Folder of what the sources download, one folder per variable."""
        return self.data_root / "downloads"

    def __getstate__(self) -> dict:
        """Give the state that travels to another process.

        Returns
        -------
        dict
            The fields with no listener.
        """
        # a display or an open log does not travel to another process
        return self.__dict__ | {"listeners": ()}

    @classmethod
    def local(
        cls,
        root: Path | str = ".",
        *,
        data_root: Path | str | None = None,
        clock: Clock | None = None,
    ) -> Call:
        """A call for a script: every host and path allowed.

        Parameters
        ----------
        root : Path | str, optional
            Project folder.
        data_root : Path | str | None, optional
            Folder of the input data, `root` when None.
        clock : Clock | None, optional
            Clock of the run, None for one that measures nothing.

        Returns
        -------
        Call
            Call with no bounds on hosts and paths.
        """
        base = Path(root).expanduser().resolve()
        data = Path(data_root).expanduser().resolve() if data_root is not None else base
        return cls(root=base, data_root=data, clock=clock or off())

    @classmethod
    def bounded(
        cls,
        root: Path | str,
        *,
        hosts: frozenset[str] | set[str] | tuple[str, ...] = (),
        roots: tuple[Path | str, ...] | None = None,
        seconds: float | None = None,
        timeout_s: float | None = 300.0,
        stop_flag: Path | str | None = None,
        data_root: Path | str | None = None,
        clock: Clock | None = None,
    ) -> Call:
        """A call for a server: named hosts (none means offline), the root and named roots.

        One network request waits `timeout_s` at most, the longest default of the data sources,
        whatever the project file asks.

        Parameters
        ----------
        root : Path | str
            Project folder.
        hosts : frozenset[str] | set[str] | tuple[str, ...], optional
            Allowed hosts, none means offline.
        roots : tuple[Path | str, ...] | None, optional
            Further allowed roots, beside `root` and `data_root`.
        seconds : float | None, optional
            Time the run may use, in s, None for no limit.
        timeout_s : float | None, optional
            Longest wait for one network request, in s.
        stop_flag : Path | str | None, optional
            File whose presence stops the run.
        data_root : Path | str | None, optional
            Folder of the input data, `root` when None.
        clock : Clock | None, optional
            Clock of the run, None for one that measures nothing.

        Returns
        -------
        Call
            Call bounded to the named hosts and roots.
        """
        base = Path(root).expanduser().resolve()
        data = Path(data_root).expanduser().resolve() if data_root is not None else base
        allowed = (base, data, *(roots or ()))
        bounds = Bounds(hosts=frozenset(hosts), roots=allowed, seconds=seconds, timeout_s=timeout_s)
        flag = Path(stop_flag) if stop_flag is not None else None
        return cls(root=base, data_root=data, bounds=bounds, stop_flag=flag, clock=clock or off())


def stop_flag_of(folder: Path) -> Path:
    """The stop flag of a run or a session folder, `<folder>/.hmp/stop.json`.

    Parameters
    ----------
    folder : Path
        Folder of a run or a session.

    Returns
    -------
    Path
        The path `<folder>/.hmp/stop.json`.
    """
    return Path(folder) / ".hmp" / "stop.json"


def check_stop(call: Call) -> None:
    """Beat the pulse, then raise StopRequested when the stop flag is on disk.

    One stat, about 5 microseconds.

    A flag that cannot be read still stops: the file is there, so someone asked.

    Parameters
    ----------
    call : Call
        Call of the run.

    Raises
    ------
    StopRequested
        When the stop flag is on disk, even unreadable.
    """
    if call.pulse is not None:
        call.pulse()
    flag = call.stop_flag
    if flag is None or not Path(flag).exists():
        return
    try:
        document = json.loads(Path(flag).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise StopRequested(f"stop requested by {flag}, an unreadable flag") from None
    at = document.get("at") if isinstance(document, dict) else None
    raise StopRequested(
        f"stop requested at {at}" if at else f"stop requested by {flag}, a flag without a date"
    )


def request_stop(folder: Path, at: str, host: str) -> Path:
    """Write the stop flag of a run or a session folder and return its path.

    Parameters
    ----------
    folder : Path
        Folder of a run or a session. From `Run.path` or `Session.path`.
    at : str
        Date of the request, written in the flag. From `runs.folder.now`.
    host : str
        Name of the machine that asks, written in the flag. From `platform.host_name`.

    Returns
    -------
    Path
        Path of the flag written.
    """
    flag = stop_flag_of(folder)
    flag.parent.mkdir(parents=True, exist_ok=True)
    tmp = flag.with_suffix(".tmp")
    tmp.write_text(json.dumps({"schema": STOP_SCHEMA, "at": at, "host": host}), encoding="utf-8")
    tmp.replace(flag)
    return flag
