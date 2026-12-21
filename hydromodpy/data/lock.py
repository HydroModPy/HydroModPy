"""`hydromodpy.lock`: write it from the sidecars, read it, verify it, freeze a run on it.

A lockfile pins every file a project reads. It is a TOML document of schema
`hydromodpy.lock.v2`: a `[hydromodpy]` header (versions, git commits, the instant of the
snapshot) and one `[[input]]` per row of the data cache and per user file. The `path` of a
cache row is relative to the data folder, the `path` of a user file is relative to the
project root, both in POSIX form.

A frozen run is a `Call` whose `lock` names the lockfile. `locked_of(call)` reads it, and
the `reject_frozen_*` functions take the result first: `None` means the run is not frozen.
A frozen run refuses a cache miss, a row the lockfile does not pin, a file of other bytes,
any new download, and a user file the lockfile does not pin by its bytes. Each refusal is
a DataError E210.
"""

from __future__ import annotations

import importlib.metadata
import os
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from hydromodpy.call import Call
from hydromodpy.errors import DataError, StoreError
from hydromodpy.io import atomic_write_text, sha256_file

LOCKFILE_NAME = "hydromodpy.lock"
LOCKFILE_SCHEMA = "hydromodpy.lock.v2"
REMEDY = "Write it again with `hmp data lock`."
USER_FILE_SOURCE = "file"
"""The `source` of a file the user declared, read where it lies."""
UNDETERMINED_LICENSE = "LicenseRef-undetermined"
"""The SPDX token written when nobody declared a licence."""


def lockfile_path(project_root: Path | str) -> Path:
    """`<project root>/hydromodpy.lock`, the one address of the lockfile."""
    return Path(project_root).expanduser() / LOCKFILE_NAME


@dataclass(frozen=True)
class LockedInput:
    """One `[[input]]`: a row of the data cache, or a user file.

    An `empty` input pins a station that answered nothing: its `path` is the name its
    sidecar describes, and it has no digest and no size.
    """

    variable: str
    source: str
    station_id: str | None
    product: str | None
    path: str
    sha256: str | None
    bytes: int | None
    license: str | None
    fetched_at: str
    empty: bool = False


@dataclass(frozen=True)
class LockedInputs:
    """The lockfile of a frozen project, read once. `project_root` anchors user file paths."""

    project_root: Path
    path: Path
    inputs: tuple[LockedInput, ...]

    def pinned(self, variable: str, source: str, station_id: str | None) -> list[LockedInput]:
        return [
            i
            for i in self.inputs
            if (i.variable, i.source, i.station_id) == (variable, source, station_id)
        ]

    def row(
        self, variable: str, source: str, station_id: str | None, path: str
    ) -> LockedInput | None:
        """The input of the file at `path` (relative to the data folder), or None."""
        wanted = PurePosixPath(path)
        for item in self.pinned(variable, source, station_id):
            if PurePosixPath(item.path) == wanted:
                return item
        return None


@dataclass(frozen=True)
class LockMismatch:
    """A difference between the lockfile and the files on disk."""

    kind: str  # "missing" or "sha256"
    variable: str
    source: str
    station_id: str | None
    expected: Any
    observed: Any
    path: str | None = None


# -- read ------------------------------------------------------------------------------


def _parse(path: Path | str):
    import tomlkit

    target = Path(path)
    doc = tomlkit.parse(target.read_text(encoding="utf-8"))
    found = doc.get("schema")
    if found != LOCKFILE_SCHEMA:
        raise StoreError(
            f"{target} has schema {found!r}, HydroModPy reads {LOCKFILE_SCHEMA!r}. {REMEDY}",
            code="E824",
        )
    return doc


def read_inputs(path: Path | str) -> list[LockedInput]:
    """Every `[[input]]` of the lockfile. A record that is not `empty` carries its sha256."""
    out: list[LockedInput] = []
    for item in _parse(path).get("input", []):
        empty = bool(item.get("empty", False))
        out.append(
            LockedInput(
                variable=str(item["variable"]),
                source=str(item["source"]),
                station_id=str(item["station_id"]) if "station_id" in item else None,
                product=str(item["product"]) if "product" in item else None,
                path=str(item["path"]),
                sha256=None if empty else str(item["sha256"]),
                bytes=int(item["bytes"]) if "bytes" in item and not empty else None,
                license=str(item["license"]) if "license" in item else None,
                fetched_at=str(item.get("fetched_at", "")),
                empty=empty,
            )
        )
    return out


def read_meta(path: Path | str) -> dict[str, Any]:
    """The `[hydromodpy]` header as a plain dict."""
    header = _parse(path).get("hydromodpy")
    return {str(k): v for k, v in header.items()} if isinstance(header, dict) else {}


def locked_of(call: Call) -> LockedInputs | None:
    """The lockfile of a frozen call, read once, or None when the call is not frozen."""
    if call.lock is None:
        return None
    path = Path(call.lock)
    if not path.is_file():
        raise DataError(
            f"frozen data mode requires an existing lockfile at {path}. {REMEDY}", code="E210"
        )
    return LockedInputs(path.parent.resolve(), path, tuple(read_inputs(path)))


# -- the six refusals of a frozen run ----------------------------------------------------


def _key(variable: str, source: str, station_id: str | None) -> str:
    return f"{variable}/{source}/{station_id or '-'}"


def _frozen(message: str) -> DataError:
    return DataError(message, code="E210")


def _not_pinned_empty(locked: LockedInputs, variable: str, source: str, station_id: str | None):
    if station_id is not None and any(i.empty for i in locked.pinned(variable, source, station_id)):
        raise _frozen(
            f"Frozen data mode found a file for {_key(variable, source, station_id)}, and "
            "hydromodpy.lock pins an empty answer for it. Write the lockfile again with `hmp data lock`"
        )


def reject_frozen_cache_miss(
    locked: LockedInputs | None,
    *,
    data_root: Path | None,
    variable: str,
    source: str,
    station_id: str | None,
) -> None:
    """Refuse a search the data cache cannot answer."""
    if locked is None:
        return
    raise _frozen(
        f"Frozen data mode forbids cache misses: {_key(variable, source, station_id)} is absent "
        f"from the data cache at {data_root or 'a store without a data folder'}. "
        "Run once without --frozen to fill it"
    )


def reject_frozen_row(
    locked: LockedInputs | None,
    *,
    variable: str,
    source: str,
    station_id: str | None,
    path: str,
    sha256: str | None,
) -> None:
    """Refuse a row the lockfile does not pin, or pins with other bytes."""
    if locked is None:
        return
    _not_pinned_empty(locked, variable, source, station_id)
    pinned = locked.row(variable, source, station_id, path)
    key = _key(variable, source, station_id)
    if pinned is None:
        raise _frozen(
            f"Frozen data mode forbids data cache rows absent from hydromodpy.lock: {key}. "
            "Pin it with `hmp data lock`"
        )
    if sha256 != pinned.sha256:
        raise _frozen(
            f"Frozen data mode detected a SHA-256 mismatch for {key}. "
            "Restore the file or write the lockfile again"
        )


def reject_frozen_empty(
    locked: LockedInputs | None, *, variable: str, source: str, station_id: str | None
) -> None:
    """Refuse an empty answer the lockfile does not pin, or a station it pins a file for."""
    if locked is None:
        return
    key = _key(variable, source, station_id)
    pinned = locked.pinned(variable, source, station_id)
    for item in pinned:
        if not item.empty:
            raise _frozen(
                f"Frozen data mode found an empty answer for {key}, and hydromodpy.lock pins "
                f"the file {item.path} for it. Write the lockfile again with `hmp data lock`"
            )
    if not pinned:
        raise _frozen(
            f"Frozen data mode forbids data cache rows absent from hydromodpy.lock: {key} "
            "(an empty answer). Pin it with `hmp data lock`"
        )


def reject_frozen_record(
    locked: LockedInputs | None,
    *,
    variable: str,
    source: str,
    station_id: str | None,
    path: str,
    sha256: str | None,
) -> None:
    """Refuse a new row of the cache that the lockfile does not pin."""
    if locked is None:
        return
    if sha256 is not None:
        _not_pinned_empty(locked, variable, source, station_id)
    pinned = locked.row(variable, source, station_id, path)
    key = _key(variable, source, station_id)
    if pinned is None:
        raise _frozen(
            "Frozen data mode forbids registering a downloaded artefact absent from "
            f"hydromodpy.lock: {key}. Run once without --frozen, then pin it with `hmp data lock`"
        )
    if sha256 != pinned.sha256:
        raise _frozen(
            "Frozen data mode forbids registering an artefact whose SHA-256 does not match "
            f"hydromodpy.lock: {key}. Restore the file or write the lockfile again"
        )


def reject_frozen_download(
    locked: LockedInputs | None,
    *,
    variable: str,
    source: str,
    station_id: str | None,
    detail: str,
) -> None:
    """Refuse a request that would reach the network, before it is made."""
    if locked is None:
        return
    raise _frozen(
        f"Frozen data mode forbids a download: {_key(variable, source, station_id)} {detail}"
    )


def reject_frozen_user_file(locked: LockedInputs | None, *, variable: str, path: Path) -> None:
    """Refuse a user file the lockfile does not pin, or pins with other bytes."""
    if locked is None:
        return
    resolved = Path(path).resolve()
    for item in locked.inputs:
        if (
            item.source == USER_FILE_SOURCE
            and item.variable == variable
            and (locked.project_root / item.path).resolve() == resolved
        ):
            if sha256_file(resolved) != item.sha256:
                raise _frozen(
                    "Frozen data mode forbids a user file whose SHA-256 does not match "
                    f"hydromodpy.lock: {variable}/file/{resolved}. Restore it or write the lockfile again"
                )
            return
    if locked.path.name == LOCKFILE_NAME:
        remedy = "Pin it with `hmp data lock`."
    else:  # the pins of a replay come from the inputs of the run it plays
        remedy = (
            f"{locked.path} does not list it, so this run cannot be replayed frozen. "
            "Run its configuration again: the new run records every file it reads."
        )
    raise _frozen(
        f"Frozen data mode forbids a user file absent from {locked.path.name}: "
        f"{variable}/file/{resolved}. {remedy}"
    )


# -- write -------------------------------------------------------------------------------


def _git_head(cwd: Path) -> str | None:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=str(cwd),
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        )
    except (subprocess.SubprocessError, OSError):
        return None  # no git, or no repository: the commit is simply not recorded
    return out.strip() or None


def user_file_input(
    path: Path, *, variable: str, project_root: Path, license: str | None = None
) -> LockedInput:
    """The input of one user file, its path relative to `project_root`."""
    resolved = Path(path).resolve()
    relative = Path(os.path.relpath(resolved, Path(project_root).resolve())).as_posix()
    return LockedInput(
        variable=variable,
        source=USER_FILE_SOURCE,
        station_id=None,
        product=None,
        path=relative,
        sha256=sha256_file(resolved),
        bytes=resolved.stat().st_size,
        license=license,
        fetched_at="",
    )


def cache_inputs(data_root: Path | None) -> list[LockedInput]:
    """One input per row of the data cache. An empty row is pinned too, with no digest."""
    from . import cache

    if data_root is None:
        return []
    index = cache.scan(data_root)
    return [
        LockedInput(
            variable=row.variable,
            source=row.source,
            station_id=row.station_id,
            product=row.product,
            path=cache.relative(index, row.path),
            sha256=None if row.empty else str(row.sha256),
            bytes=None if row.empty else row.bytes,
            license=row.license,
            fetched_at="",
            empty=row.empty,
        )
        for row in index.rows
    ]


def lock_project(
    dest: Path | str,
    data_root: Path | None,
    *,
    user_files: Sequence[LockedInput] = (),
    schema_sha256: str | None = None,
    project_root: Path | str | None = None,
    now: datetime | None = None,
) -> Path:
    """Write `hydromodpy.lock` at `dest` from the sidecars under `data_root` and `user_files`.

    The sha256 of the config schema is read by `config`, which this layer cannot import,
    so the caller passes it. Every record carries the one instant of the snapshot.
    """
    import tomlkit

    stamp = (now or datetime.now(UTC)).isoformat(timespec="seconds")
    doc = tomlkit.document()
    doc.add("schema", LOCKFILE_SCHEMA)
    header = tomlkit.table()
    header.add("hydromodpy_version", importlib.metadata.version("hydromodpy"))
    for key, cwd in (("git_commit", Path(__file__).parent), ("project_git_commit", project_root)):
        commit = _git_head(Path(cwd)) if cwd else None
        if commit:
            header.add(key, commit)
    header.add("python_version", ".".join(map(str, sys.version_info[:3])))
    if schema_sha256 is not None:
        header.add("config_schema_sha256", schema_sha256)
    header.add("generated_at", stamp)
    doc.add("hydromodpy", header)
    records = tomlkit.aot()
    items = sorted(
        [*cache_inputs(data_root), *user_files],
        key=lambda i: (i.variable, i.source, i.station_id or "", i.path),
    )
    for item in items:
        table = tomlkit.table()
        table.add("variable", item.variable)
        table.add("source", item.source)
        if item.station_id is not None:
            table.add("station_id", item.station_id)
        if item.product is not None:
            table.add("product", item.product)
        table.add("path", item.path)
        if item.empty:
            table.add("empty", True)
        else:
            table.add("sha256", item.sha256)
            if item.bytes is not None:
                table.add("bytes", item.bytes)
        table.add("license", item.license or UNDETERMINED_LICENSE)
        table.add("fetched_at", stamp)
        records.append(table)
    doc["input"] = records
    atomic_write_text(dest, tomlkit.dumps(doc))
    return Path(dest)


# -- verify ------------------------------------------------------------------------------


def verify(
    data_root: Path | None,
    lockfile: Path | str,
    *,
    project_root: Path | str | None = None,
    strict: bool = False,
) -> list[LockMismatch]:
    """What differs between `lockfile` and the files on disk.

    A file gone is `missing`, a file of other bytes is `sha256`, a pinned empty row whose
    sidecar is gone is `missing`. Without `strict`, a row of the cache the lockfile does not
    name is `missing` too. With `strict` only the named files are checked, as a frozen run
    does. A lockfile that names nothing is read without `strict`.
    """
    from . import cache

    lockfile = Path(lockfile)
    locked = read_inputs(lockfile)
    strict = strict and bool(locked)
    anchor = Path(project_root) if project_root is not None else lockfile.parent
    index = cache.scan(data_root) if data_root is not None else cache.Index(Path())
    found: list[LockMismatch] = []
    named: set[str] = set()

    def mismatch(item: LockedInput, kind: str, expected: Any, observed: Any) -> LockMismatch:
        return LockMismatch(
            kind, item.variable, item.source, item.station_id, expected, observed, item.path
        )

    for item in locked:
        if item.source == USER_FILE_SOURCE:
            path = anchor / item.path
        else:
            named.add(PurePosixPath(item.path).as_posix())
            path = cache.resolve(index, item.path)
        if item.empty:
            if not cache.sidecar_path_for(path).is_file():
                found.append(mismatch(item, "missing", None, None))
        elif not path.is_file():
            found.append(mismatch(item, "missing", item.sha256, None))
        elif (actual := sha256_file(path)) != item.sha256:
            found.append(mismatch(item, "sha256", item.sha256, actual))
    if not strict:
        for row in index.rows:
            relative = cache.relative(index, row.path)
            if relative not in named:
                found.append(
                    LockMismatch(
                        "missing",
                        row.variable,
                        row.source,
                        row.station_id,
                        None,
                        relative,
                        relative,
                    )
                )
    return found
