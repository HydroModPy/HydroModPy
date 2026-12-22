"""`hydromodpy.lock`: write it from the sidecars, read it, verify it, freeze a run on it.

A frozen run is a `Call` whose `lock` names the lockfile; every refusal of a frozen run is
a DataError E210 raised by `reject_frozen`.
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

from hydromodpy.call import LOCKFILE_NAME, Call
from hydromodpy.errors import DataError, StoreError
from hydromodpy.io import atomic_write_text, sha256_file

LOCKFILE_SCHEMA = "hydromodpy.lock.v2"
REMEDY = "Write it again with `hmp lock`."
USER_FILE_SOURCE = "file"
"""The `source` of a file the user declared, read where it lies."""
UNDETERMINED_LICENSE = "LicenseRef-undetermined"
"""The SPDX token written when nobody declared a licence."""


def lockfile_path(project_root: Path | str) -> Path:
    """`<project root>/hydromodpy.lock`, the one address of the lockfile."""
    return Path(project_root).expanduser() / LOCKFILE_NAME


@dataclass(frozen=True)
class LockedInput:
    """One `[[input]]`: a row of the data cache, or a user file."""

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

    kind: str  # "missing", "sha256" or "unpinned"
    variable: str
    source: str
    station_id: str | None
    expected: Any
    observed: Any
    path: str | None = None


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


def key_of(variable: str, source: str, station_id: str | None) -> str:
    """The `variable/source/station` key of an input, the one a refusal names."""
    return f"{variable}/{source}/{station_id or '-'}"


def reject_frozen(locked: LockedInputs | None, message: str) -> None:
    """The one refusal of a frozen run: E210 with `message` when a lockfile pins this call.

    `message` says what the lockfile does not pin, in the words of the field, after the
    "Frozen data mode" prefix. The call sites build it from `key_of` and what they found.
    """
    if locked is not None:
        raise DataError(f"Frozen data mode {message}", code="E210")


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


def data_user_files(
    data: Any, project_root: Path, data_root: Path | None = None
) -> list[LockedInput]:
    """Every existing user file declared in a loaded `[data]` section, pinned relative to `project_root`."""
    from .chronicles import files_beside
    from .source import INPUT_PATHS, input_path

    root = Path(project_root).resolve()
    call = Call.local(root, data_root=data_root or root)
    found: list[LockedInput] = []
    seen: set[tuple[str, Path]] = set()

    def add(variable: str, raw: Path | str | None) -> None:
        if raw is None:
            return
        resolved = input_path(raw, variable, call).resolve()
        targets = (
            [p for p in sorted(resolved.iterdir()) if p.is_file() and not p.name.endswith(".json")]
            if resolved.is_dir()
            else ([resolved, *files_beside(resolved, variable)] if resolved.is_file() else [])
        )
        for path in targets:
            key = (variable, path)
            if key not in seen:
                seen.add(key)
                found.append(user_file_input(path, variable=variable, project_root=root))

    for variable in data.declared_kinds():
        section = getattr(data, variable)
        add(variable, getattr(section, "mask", None))
        for entry in getattr(section, "sources", ()):
            for field in INPUT_PATHS:
                add(variable, getattr(entry, field, None))
    for entry in getattr(data, "maps", {}).values():
        add("maps", getattr(entry, "path", None))
    return found


def lock_project(
    dest: Path | str,
    data_root: Path | None,
    *,
    data: Any = None,
    user_files: Sequence[LockedInput] = (),
    schema_sha256: str | None = None,
    project_root: Path | str | None = None,
    now: datetime | None = None,
) -> Path:
    """Write `hydromodpy.lock` at `dest` from the sidecars under `data_root` and user files.

    Pass `data=project.data` (with `project_root=project.root`) to pin every file declared
    in a loaded project alongside the data cache.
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
    anchor = Path(project_root) if project_root is not None else Path(dest).parent
    declared = data_user_files(data, anchor, data_root) if data is not None else []
    items = sorted(
        [*cache_inputs(data_root), *declared, *user_files],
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


def verify(
    data_root: Path | None,
    lockfile: Path | str,
    *,
    project_root: Path | str | None = None,
    strict: bool = False,
) -> list[LockMismatch]:
    """What differs between `lockfile` and the files on disk."""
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
                        "unpinned",
                        row.variable,
                        row.source,
                        row.station_id,
                        None,
                        relative,
                        relative,
                    )
                )
    return found


def check_project(lockfile: Path, data_root: Path, *, data: Any, project_root: Path) -> None:
    """Refuse when the lockfile and the files on disk differ. Nothing is written."""
    if not lockfile.is_file():
        raise DataError(
            f"the check requires an existing lockfile at {lockfile}. {REMEDY}", code="E210"
        )
    found = [
        f"{m.kind} {m.variable}/{m.source} {m.path}"
        for m in verify(data_root, lockfile, project_root=project_root)
    ]
    pinned = {(i.variable, i.path) for i in read_inputs(lockfile) if i.source == USER_FILE_SOURCE}
    found += [
        f"unpinned {i.variable}/{i.source} {i.path}"
        for i in data_user_files(data, project_root, data_root)
        if (i.variable, i.path) not in pinned
    ]
    if found:
        raise DataError(
            f"{lockfile.name} differs from the files on disk: {'; '.join(found)}. "
            "Restore the files, or write it again with `hmp lock`",
            code="E210",
        )
