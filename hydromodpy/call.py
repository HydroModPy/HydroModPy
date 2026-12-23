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
    """One thing a run says, told to each listener of its call. The functions of `events.py` make them.

    `kind` is start, end, failed or stopped for a step, else count, note, detail, warning or error.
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
    """Comparison form of a host: lower case, IDNA, port removed."""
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
    """

    hosts: frozenset[str] | None = None
    roots: tuple[Path, ...] | None = None
    max_download_bytes: int = MAX_DOWNLOAD_BYTES
    timeout_s: float | None = None
    seconds: float | None = None

    def __post_init__(self) -> None:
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
    if not isinstance(host, str) or not host.strip():
        raise ValueError(f"hosts carries {host!r}, which is not a host name")
    if "://" in host:
        raise ValueError(f"hosts carries {host!r} with a scheme. Name the host only")
    if any(c in host for c in "/?#"):
        raise ValueError(f"hosts carries {host!r} with a path. Name the host only")
    return host_key(host)


def _checked_root(root: Path | str) -> Path:
    path = Path(root).expanduser()
    if not path.is_absolute():
        raise ValueError(f"roots carries {root}, a relative path. Pass an absolute one")
    return path.resolve()


def permits_host(bounds: Bounds, host: str) -> bool:
    """True when the call may contact `host`."""
    if bounds.hosts is None:
        return True
    return host_key(host) in bounds.hosts


def permits_path(bounds: Bounds, path: Path | str) -> bool:
    """True when `path`, resolved, sits under a root of the call."""
    if bounds.roots is None:
        return True
    candidate = Path(path).expanduser().resolve()
    return any(candidate.is_relative_to(root) for root in bounds.roots)


def require_host(bounds: Bounds, host: str, why: str) -> None:
    """Refuse a host the call does not allow, with the sentence to act on."""
    if not permits_host(bounds, host):
        allowed = ", ".join(sorted(bounds.hosts or ())) or "none: this call is offline"
        raise OutOfBounds(
            f"{why}: the host {host!r} is not allowed ({allowed}). Allow it with --allow-host {host}"
        )


def require_path(bounds: Bounds, path: Path | str, why: str) -> None:
    """Refuse a path outside the roots of the call."""
    if not permits_path(bounds, path):
        roots = ", ".join(str(r) for r in bounds.roots or ()) or "none"
        raise OutOfBounds(
            f"{why}: the path {Path(path)} is outside the allowed roots ({roots}). Allow it with --allow-root"
        )


# --- the clock ---------------------------------------------------------------------


def _rss_mb() -> float | None:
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
    """

    on: bool = True
    timeline: bool = False
    totals: dict = field(default_factory=dict)  # path -> [count, total_s, max_s]
    events: list = field(default_factory=list)  # (path, thread, start_s, duration_s)
    counts: dict = field(default_factory=dict)  # path -> number
    _local: threading.local = field(default_factory=threading.local, repr=False)
    _origin: float = field(default_factory=time.perf_counter, repr=False)

    def __getstate__(self) -> dict:
        # a thread local does not travel to another process, where the clock starts from nothing
        return {"on": self.on, "timeline": self.timeline}

    def __setstate__(self, state: dict) -> None:
        self.__init__(**state)

    def _path(self, name: str) -> tuple[list, str]:
        stack = getattr(self._local, "stack", None)
        if stack is None:
            stack = self._local.stack = []
        return stack, "/".join([*stack, name])

    @contextmanager
    def span(self, name: str) -> Iterator[None]:
        """Time the block under `name`, nested under the open spans."""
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
        """Add `n` to a counter under the open spans, Newton iterations for instance."""
        if self.on:
            _, path = self._path(name)
            self.counts[path] = self.counts.get(path, 0) + n

    def add(self, name: str, seconds: float, n: int = 1) -> None:
        """Record a time measured elsewhere, read from a solver listing for instance."""
        if self.on:
            _, path = self._path(name)
            row = self.totals.setdefault(path, [0, 0.0, 0.0])
            row[0] += n
            row[1] += seconds
            row[2] = max(row[2], seconds / max(n, 1))

    def merge(self, other: Clock) -> None:
        """Sum another clock into this one, the trials of a calibration for instance."""
        for path, (c, t, m) in other.totals.items():
            row = self.totals.setdefault(path, [0, 0.0, 0.0])
            row[0] += c
            row[1] += t
            row[2] = max(row[2], m)
        for path, n in other.counts.items():
            self.counts[path] = self.counts.get(path, 0) + n


def profile_table(clock: Clock):
    """One row per path with its share of its parent, written as profile.parquet."""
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
    """A clock that measures nothing."""
    return Clock(on=False)


# --- the call ----------------------------------------------------------------------


@dataclass(frozen=True)
class Call:
    """What one run may touch, passed by argument, never global.

    `root` holds `runs/` and `.hmp/` (the project folder). `data_root` holds the input
    data. `lock` is the lockfile of a frozen run, where a cache miss is refused.
    `stop_flag` is read at every step: its presence stops the run. `pulse` is called at the
    same places, so a run says it is alive. `work` is the folder the solvers write in, another
    one for each process of a calibration, so what a killed process leaves is found and deleted.
    `listeners` hear what the run says, see `events.py`. They stay in this process.
    `network` is the [data.network] table of the project, which the steps that load data set and
    `data/http.py` reads. None stands for its defaults.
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

    def __getstate__(self) -> dict:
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
        """A call for a script: every host and path allowed."""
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
        """
        base = Path(root).expanduser().resolve()
        data = Path(data_root).expanduser().resolve() if data_root is not None else base
        allowed = (base, data, *(roots or ()))
        bounds = Bounds(hosts=frozenset(hosts), roots=allowed, seconds=seconds, timeout_s=timeout_s)
        flag = Path(stop_flag) if stop_flag is not None else None
        return cls(root=base, data_root=data, bounds=bounds, stop_flag=flag, clock=clock or off())


def stop_flag_of(folder: Path) -> Path:
    """The stop flag of a run or a session folder, `<folder>/.hmp/stop.json`."""
    return Path(folder) / ".hmp" / "stop.json"


def check_stop(call: Call) -> None:
    """Beat the pulse, then raise StopRequested when the stop flag is on disk.

    One stat, about 5 microseconds.

    A flag that cannot be read still stops: the file is there, so someone asked.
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
    """Write the stop flag of a run or a session folder and return its path."""
    flag = stop_flag_of(folder)
    flag.parent.mkdir(parents=True, exist_ok=True)
    tmp = flag.with_suffix(".tmp")
    tmp.write_text(json.dumps({"schema": STOP_SCHEMA, "at": at, "host": host}), encoding="utf-8")
    tmp.replace(flag)
    return flag
