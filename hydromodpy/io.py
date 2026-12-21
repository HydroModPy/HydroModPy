"""Files: atomic writes, a file lock, canonical JSON, digests and stored documents.

A file a reader may open while a run writes it is written to a sibling and renamed onto
its name in one step, so a reader sees the old file or the new one, never half of one.
Every JSON document a run stores carries its `schema` id and its `version`, and a reader
refuses a document that carries another.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
import uuid
import warnings
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from hydromodpy.errors import StoreError
from hydromodpy.platform import (
    death_is_proven,
    fsync_directory,
    host_name,
    native_path,
    replace_file,
    unlink_when_free,
)

STALE_AFTER_S = 6 * 3600.0
"""Age past which a lock is stale even when its holder still runs."""

TORN_AFTER_S = 5.0
"""Age past which a lock file that does not read is stale: its writer died halfway."""

POLL_S = 0.02
"""Sleep between two tries of a lock that is held."""

PARQUET_OPTIONS: dict[str, Any] = {
    "compression": "zstd",
    "compression_level": 5,
    "row_group_size": 50_000,
    "use_dictionary": True,
    "write_statistics": True,
    "write_page_index": True,
    "version": "2.6",
}
"""Write options of every Parquet table, the ones of the v2."""


# -- Atomic writes ---------------------------------------------------------------


def atomic_write_bytes(path: Path | str, data: bytes) -> Path:
    """Write a file so that a reader never sees it half written.

    The bytes go to a sibling, are flushed to disk, and the sibling is renamed onto
    `path`. The folder is created. A failed write removes the sibling and leaves `path`
    as it was.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    staged = target.with_name(f".{target.name}.tmp-{uuid.uuid4().hex[:8]}")
    try:
        with open(staged, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        replace_file(staged, target)
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    fsync_directory(target.parent)
    return target


def atomic_write_text(path: Path | str, text: str) -> Path:
    """`atomic_write_bytes` of a text, in UTF-8."""
    return atomic_write_bytes(path, text.encode("utf-8"))


# -- Canonical JSON and digests --------------------------------------------------


def _plain(obj: Any) -> Any:
    """A JSON-ready copy: sorted keys, sets as sorted lists, tuples as lists, numpy as Python."""
    if isinstance(obj, Mapping):
        return {str(k): _plain(obj[k]) for k in sorted(obj, key=str)}
    if isinstance(obj, (set, frozenset)):
        return [_plain(v) for v in sorted(obj, key=repr)]
    if isinstance(obj, (list, tuple)):
        return [_plain(v) for v in obj]
    if isinstance(obj, Path):
        return obj.as_posix()
    if hasattr(obj, "tolist"):  # numpy scalar or array
        return _plain(obj.tolist())
    return obj


def canonical_json(obj: Any, *, indent: int | None = None) -> str:
    """The one JSON text of an object: sorted keys, no spaces unless `indent` is given."""
    return json.dumps(
        _plain(obj),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":") if indent is None else (",", ": "),
        indent=indent,
    )


def sha256_value(obj: Any) -> str:
    """The SHA-256 of the canonical JSON of an object, whatever order its keys came in."""
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def sha256_file(path: Path | str) -> str:
    """The hex SHA-256 of a file, read in chunks."""
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


# -- Stored documents ------------------------------------------------------------


def write_document(path: Path | str, obj: Mapping[str, Any], schema: str, version: str) -> Path:
    """Store a JSON document with its `schema` id and its `version`, atomically.

    `schema` names the kind of document (`hydromodpy.outcome`), `version` its format.
    """
    if "schema" in obj or "version" in obj:
        raise StoreError(
            f"{path}: a document sets its schema and version through write_document, "
            "not as keys of its content",
            code="E800",
        )
    document = {"schema": schema, "version": version, **obj}
    return atomic_write_text(path, canonical_json(document, indent=2) + "\n")


def _version_key(text: object) -> tuple[int, ...] | None:
    try:
        return tuple(int(part) for part in str(text).split("."))
    except ValueError:
        return None


def read_document(path: Path | str, schema: str, *, version: str | None = None) -> dict[str, Any]:
    """Read a stored document, with its `schema` and `version` keys.

    Refused with E824 when the file carries no schema, another schema, no version, or a
    version other than `version` when it is given. The message says what to do: upgrade
    for a newer document, run again for an older one.
    """
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise
    except (OSError, ValueError) as error:
        raise StoreError(
            f"{path} does not read as JSON ({error}), run it again", code="E800"
        ) from error
    found = document.get("schema") if isinstance(document, dict) else None
    if found != schema:
        raise StoreError(
            f"{path} has schema {found!r}, HydroModPy reads {schema!r}. It is another "
            "kind of document, or it has no schema and a pre-release wrote it: run again",
            code="E824",
        )
    stored = document.get("version")
    if stored is None or (version is not None and stored != version):
        seen = "no version" if stored is None else f"version {stored!r}"
        have, want = _version_key(stored), _version_key(version)
        newer = have is not None and want is not None and have > want
        todo = "upgrade HydroModPy to read it" if newer else "a pre-release wrote it, run again"
        raise StoreError(f"{path} has {seen}, HydroModPy reads {version!r}: {todo}", code="E824")
    return document


# -- Parquet ---------------------------------------------------------------------


def write_parquet(
    path: Path | str, frame: Any, metadata: Mapping[str, str], schema: Any = None
) -> Path:
    """Write a pandas table as Parquet with key-value metadata, atomically.

    The metadata sits in the footer of the file, next to the schema, so a table is never
    anonymous. Options are `PARQUET_OPTIONS`.
    """
    import pyarrow as pa
    import pyarrow.parquet as pq

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    table = pa.Table.from_pandas(
        frame, schema=schema, preserve_index=False if schema is not None else None
    )
    merged = dict(table.schema.metadata or {})
    merged.update({str(k).encode(): str(v).encode() for k, v in metadata.items()})
    staged = target.with_name(f".{target.name}.tmp-{uuid.uuid4().hex[:8]}")
    try:
        pq.write_table(
            table.replace_schema_metadata(merged), native_path(staged), **PARQUET_OPTIONS
        )
        replace_file(staged, target)
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    return target


def read_parquet_metadata(path: Path | str) -> dict[str, str]:
    """The key-value metadata of a Parquet file, without the pandas block."""
    import pyarrow.parquet as pq

    raw = pq.read_schema(native_path(path)).metadata or {}
    return {k.decode(): v.decode() for k, v in raw.items() if k != b"pandas"}


# -- File lock -------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LockInfo:
    """Who took a lock: the process, the host, the date and a token drawn at each take."""

    pid: int
    host: str
    created: float
    token: str


def _parse(raw: bytes) -> LockInfo | None:
    try:
        return LockInfo(**json.loads(raw))
    except (ValueError, TypeError):
        return None


def _identity(path: Path) -> tuple[tuple[int, int, int], bytes] | None:
    """Device, inode and date of a lock file, with its bytes. None when it is gone."""
    try:
        stat = os.stat(path)
        return (stat.st_dev, stat.st_ino, stat.st_mtime_ns), path.read_bytes()
    except FileNotFoundError:
        return None


def _is_stale(path: Path, info: LockInfo | None, stale_after_s: float) -> bool:
    """A lock is stale when its holder died on this host or when it is too old.

    A file that does not read is the trace of a writer that died between creating it and
    writing it, so it is stale once it is older than `TORN_AFTER_S`.
    """
    if info is None:
        try:
            return time.time() - path.stat().st_mtime > TORN_AFTER_S
        except FileNotFoundError:
            return True
    return time.time() - info.created > stale_after_s or death_is_proven(info.host, info.pid)


def _discard(path: Path) -> None:
    try:
        unlink_when_free(path)
    except PermissionError as error:
        if os.name != "nt":
            raise
        warnings.warn(f"{path} could not be removed ({error}), it goes when stale", stacklevel=2)


def _put_back(aside: Path, path: Path) -> None:
    """Return a file moved aside, unless a new lock took its place meanwhile."""
    try:
        try:
            os.link(aside, path)
        except FileExistsError:
            raise
        except OSError:  # no hard link here (other volume, FAT, Windows): copy
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0))
            with os.fdopen(fd, "wb") as writer, open(aside, "rb") as reader:
                shutil.copyfileobj(reader, writer)
    except FileExistsError:
        pass  # a newer lock holds the path, the file moved aside lost its turn
    _discard(aside)


def _move_aside(path: Path) -> Path | None:
    aside = path.with_name(f"{path.name}.aside-{os.getpid()}-{uuid.uuid4().hex[:8]}")
    try:
        replace_file(path, aside)
    except FileNotFoundError:
        return None
    return aside


def _take_back_if_stale(path: Path, stale_after_s: float) -> bool:
    """Remove a stale lock file in one step. True when the path is free.

    One process at a time does it, holding the guard `<lock>.takeover` made with O_EXCL.
    The file is renamed aside and removed only when it is the very file judged stale.
    """
    judged = _identity(path)
    if judged is None:
        return True
    if not _is_stale(path, _parse(judged[1]), stale_after_s):
        return False
    guard = path.with_name(f"{path.name}.takeover")
    try:
        os.close(os.open(guard, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        try:
            if time.time() - guard.stat().st_mtime > TORN_AFTER_S:
                _discard(guard)  # its owner died while it held the guard
        except FileNotFoundError:
            pass
        return False
    try:
        if _identity(path) != judged:
            return False
        try:
            aside = _move_aside(path)
        except PermissionError:
            if os.name != "nt":
                raise
            return False  # a Windows reader still holds the stale file, try again later
        if aside is None:
            return True
        if _identity(aside) == judged:
            _discard(aside)
            return True
        _put_back(aside, path)
        return False
    finally:
        _discard(guard)


def _try_take(path: Path, stale_after_s: float) -> LockInfo | None:
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if not _take_back_if_stale(path, stale_after_s):
                return None
            continue
        info = LockInfo(os.getpid(), host_name(), time.time(), uuid.uuid4().hex)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(asdict(info), handle)
        return info
    return None


def lock_is_mine(path: Path | str, info: LockInfo) -> bool:
    """Whether the file still carries the bytes this holder wrote, so no one took it back."""
    try:
        return _parse(Path(path).read_bytes()) == info
    except OSError:
        return False


def renew_lock(path: Path | str, info: LockInfo) -> LockInfo:
    """Date a lock again, for a holder that works longer than the stale age.

    A lock taken back meanwhile is left to its new holder, and `info` is returned as it was.
    """
    if not lock_is_mine(path, info):
        return info
    fresh = LockInfo(info.pid, info.host, time.time(), info.token)
    with open(path, "r+b") as handle:
        handle.truncate(0)
        handle.write(json.dumps(asdict(fresh)).encode("utf-8"))
    return fresh


@contextmanager
def file_lock(
    path: Path | str, timeout_s: float = 120.0, *, stale_after_s: float = STALE_AFTER_S
) -> Iterator[LockInfo]:
    """Hold an exclusive lock on a path, taken with O_CREAT | O_EXCL, for one host.

    The file carries `{pid, host, created, token}`. A lock whose holder died on this host,
    or that is older than `stale_after_s`, is taken back. When the lock is still held after
    `timeout_s` seconds, E804 is raised and the holder is named. The lock is released on
    exit only if the file still carries the token this holder wrote.
    """
    lock = Path(path)
    lock.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout_s
    info = _try_take(lock, stale_after_s)
    while info is None:
        if time.monotonic() > deadline:
            holder = _parse(lock.read_bytes()) if lock.exists() else None
            who = f"pid {holder.pid} on {holder.host}" if holder else "an unknown process"
            raise StoreError(
                f"{lock} is held by {who} after {timeout_s:g} s, wait for it or remove it if stale",
                code="E804",
            )
        time.sleep(POLL_S)
        info = _try_take(lock, stale_after_s)
    try:
        yield info
    finally:
        if lock_is_mine(lock, info):
            aside = _move_aside(lock)
            if aside is not None:
                if _parse(aside.read_bytes()) == info:
                    _discard(aside)
                else:
                    _put_back(aside, lock)
