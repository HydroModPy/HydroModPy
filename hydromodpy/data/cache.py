"""The data cache of a project: one JSON sidecar next to each fetched file.

A file fetched from a provider or a URL sits in `data/<variable>/`, and `<file>.json`
beside it says where the bytes came from (source, origin, product, licence), what they
cover (variable, station, box, period, window asked) and their digest. The sidecar is the
only record: no database holds a row the disk does not hold. `scan(root)` reads every
sidecar in one walk and returns an `Index` of rows. Nothing is kept between two calls, so
two runs never share state, and a search is a filter over a tuple.

Name rules decide what is a row. A sidecar names its variable. Locks, writes in progress,
hidden names, the `blobs/` and `sites/` folders at the top, the tiles extracted from an
archive and any JSON that is no sidecar are ignored. A sidecar of `source = "file"`
describes a user file: it is counted, never a row, never pruned. A station that answered
nothing is a sidecar marked `empty` and named like the chronicle it would have described.
One station has one live row per variable and source.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import BaseModel, ConfigDict, model_validator

from hydromodpy.errors import DataError
from hydromodpy.io import atomic_write_text, sha256_file

from .lock import (
    UNDETERMINED_LICENSE,
    USER_FILE_SOURCE,
    LockedInputs,
    reject_frozen_cache_miss,
    reject_frozen_empty,
    reject_frozen_record,
    reject_frozen_row,
)

SIDECAR_SUFFIX = ".json"
SIDECAR_DATA_SUFFIXES = frozenset(
    {".asc", ".csv", ".geojson", ".gpkg", ".json", ".nc", ".parquet", ".shp", ".tif", ".tiff"}
)
"""A file `<name><suffix>.json` is a sidecar when `<suffix>` is one of these."""

FORMER_DATABASE = "cache.duckdb"
"""The data cache database of a pre-release of 2.0, refused by name."""

IGNORED_DIRECTORIES = {"blobs": True, "sites": True, "extracted_ign": False}
"""Folders the scan never enters. The value says whether it holds only at the top."""

IGNORED_SUFFIXES = (".lock", ".part")
STALE_S = 1.0
"""A file newer than its sidecar by more than this is hashed again."""

FILE_PREFIX = {"water_quality": "waterquality"}
"""Variables whose chronicle files use another prefix than their name."""

# -- names ---------------------------------------------------------------------------------


def bbox_hash(bbox: tuple[float, float, float, float]) -> str:
    """Short deterministic hash of a box, the one of the v2 file names."""
    text = f"{bbox[0]:.6f}_{bbox[1]:.6f}_{bbox[2]:.6f}_{bbox[3]:.6f}"
    return hashlib.md5(text.encode()).hexdigest()[:8]  # noqa: S324 - a name, not a secret


def file_token(value: str) -> str:
    """A station id made safe for a file name."""
    return "".join(c if c.isalnum() else "_" for c in str(value))


def grid_name(
    variable: str,
    source: str,
    bbox: tuple | None,
    start: datetime | None,
    end: datetime | None,
) -> str:
    """`<variable>_<source>_<bbox hash>_<start>_<end>.nc`, each part only when known."""
    parts = [variable, source]
    if bbox is not None:
        parts.append(bbox_hash(bbox))
    if start is not None:
        parts.append(start.strftime("%Y%m%d"))
    if end is not None:
        parts.append(end.strftime("%Y%m%d"))
    return "_".join(parts) + ".nc"


def chronicle_stem(variable: str, source: str, station_id: str) -> str:
    """`<prefix>_<source>_<station>`, the start of every file name of one station."""
    return f"{FILE_PREFIX.get(variable, variable)}_{source}_{file_token(station_id)}"


def chronicle_name(stem: str, start: datetime, end: datetime, frequency: str) -> str:
    return f"{stem}_{start:%Y%m%d}_{end:%Y%m%d}_{frequency}.csv"


def loc_name(variable: str, source: str) -> str:
    """The location file shared by the stations of one source."""
    return f"{FILE_PREFIX.get(variable, variable)}_{source}_LOC.csv"


def empty_path_for(folder: Path, stem: str) -> Path:
    """`<folder>/<stem>_empty.csv`, the name an empty sidecar stands for. No file is there."""
    return Path(folder) / f"{stem}_empty.csv"


def sidecar_path_for(file_path: Path | str) -> Path:
    target = Path(file_path)
    return target.with_name(target.name + SIDECAR_SUFFIX)


def data_path_for_sidecar(path: Path) -> Path | None:
    """The file a sidecar describes, or None when `path` is no sidecar (by its name alone)."""
    if path.suffix.lower() != SIDECAR_SUFFIX:
        return None
    data = path.with_name(path.name[: -len(SIDECAR_SUFFIX)])
    return data if data.suffix.lower() in SIDECAR_DATA_SUFFIXES else None


# -- the sidecar -----------------------------------------------------------------------------


class Sidecar(BaseModel):
    """Provenance of one fetched file, stored next to it as `<file>.json`.

    `fetched_at` is None for a user file and when the caller gives none. `empty` marks a
    station that answered nothing: it has no file, so no sha256 and no bytes. Any other
    sidecar carries the sha256 of its file, except the one of a user file.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    source: str
    fetched_at: datetime | None = None
    sha256: str | None = None
    origin: str | None = None
    etag: str | None = None
    last_modified: str | None = None
    product_version: str | None = None
    state: str | None = None
    license: str | None = None
    crs: str | None = None
    bbox: tuple[float, float, float, float] | None = None
    notes: str | None = None
    variable: str | None = None
    unit: str | None = None
    source_unit: str | None = None
    frequency: str | None = None
    date_start: str | None = None
    date_end: str | None = None
    station_id: str | None = None
    product: str | None = None
    asked_window: tuple[str, str] | None = None
    empty: bool = False
    bytes: int | None = None
    fetch_metadata: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _bytes_or_empty(self) -> Sidecar:
        if self.empty:
            if self.sha256 is not None or self.bytes is not None:
                raise ValueError(
                    "an empty sidecar describes a station that answered nothing, "
                    "so it carries no sha256 and no bytes"
                )
        elif self.sha256 is None and self.source != USER_FILE_SOURCE:
            raise ValueError("a sidecar carries the sha256 of its file")
        return self


# Keys dropped when unset. The others stay as null, so the bytes of a sidecar never move.
_OPTIONAL_KEYS = (
    "variable",
    "unit",
    "source_unit",
    "frequency",
    "date_start",
    "date_end",
    "origin",
    "etag",
    "last_modified",
    "product_version",
    "state",
    "station_id",
    "product",
    "asked_window",
    "bytes",
    "fetch_metadata",
    "sha256",
)


def write_sidecar(file_path: Path | str, sidecar: Sidecar) -> Path:
    """Write the sidecar of `file_path` in one rename. Keys are sorted, unset ones dropped."""
    if not sidecar.variable:
        raise DataError(
            f"the sidecar of {file_path} names no variable. Name the variable of its file",
            code="E202",
        )
    if not sidecar.empty and sidecar.bytes is None:
        raise DataError(
            f"the sidecar of {file_path} carries no bytes. Give the size of its file", code="E202"
        )
    payload = sidecar.model_dump(mode="json")
    for key in _OPTIONAL_KEYS:
        if payload[key] is None:
            del payload[key]
    if not payload["empty"]:
        del payload["empty"]
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    return atomic_write_text(sidecar_path_for(file_path), text)


def read_sidecar(file_path: Path | str) -> Sidecar:
    return _read(sidecar_path_for(file_path))


def _read(sidecar_path: Path) -> Sidecar:
    payload = json.loads(sidecar_path.read_text(encoding="utf-8"))
    if payload.get("source") == "custom":  # a sidecar of a pre-release names a user file so
        payload["source"] = USER_FILE_SOURCE
    return Sidecar.model_validate(payload, extra="allow")


def naive(value: datetime | date | str | None) -> datetime | None:
    """`value` as a naive datetime in UTC, or None when it is not a date."""
    if value is None or value == "":
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        value = datetime(value.year, value.month, value.day)
    if value.tzinfo is not None:
        value = value.astimezone(UTC).replace(tzinfo=None)
    return value


def _iso(value: datetime | date | str | None) -> str | None:
    if value is None:
        return None
    return value.isoformat() if isinstance(value, datetime | date) else str(value)


# -- rows and the index ------------------------------------------------------------------------


@dataclass(frozen=True)
class Row:
    """One fetched file as its sidecar describes it. For an `empty` row `path` has no file."""

    path: Path
    variable: str
    source: str
    station_id: str | None = None
    product: str | None = None
    product_version: str | None = None
    bbox: tuple[float, float, float, float] | None = None
    crs: str | None = None
    date_start: str | None = None
    date_end: str | None = None
    asked_window: tuple[str, str] | None = None
    frequency: str | None = None
    unit: str | None = None
    source_unit: str | None = None
    sha256: str | None = None
    bytes: int | None = None
    license: str | None = None
    fetched_at: datetime | None = None
    origin: str | None = None
    etag: str | None = None
    last_modified: str | None = None
    state: str | None = None
    fetch_metadata: dict[str, Any] | None = None
    empty: bool = False
    notes: str | None = None

    @classmethod
    def of(cls, path: Path, sidecar: Sidecar) -> Row:
        if not sidecar.variable:
            raise DataError(
                f"the sidecar of {path} names no variable, so it is no row", code="E202"
            )
        data = {name: getattr(sidecar, name) for name in cls.__dataclass_fields__ if name != "path"}
        return cls(path=Path(path), **data)

    @property
    def sidecar_path(self) -> Path:
        return sidecar_path_for(self.path)

    def window(self) -> tuple[datetime, datetime] | None:
        """The period the provider was asked for, or None when it is not recorded."""
        if self.asked_window is None:
            return None
        start, end = (naive(v) for v in self.asked_window)
        return None if start is None or end is None else (start, end)


@dataclass(frozen=True)
class Index:
    """What one walk of a data folder found."""

    root: Path
    rows: tuple[Row, ...] = ()
    user_files: tuple[Path, ...] = ()
    without_variable: tuple[Path, ...] = ()
    orphans: tuple[Path, ...] = ()
    unreadable: tuple[tuple[Path, str], ...] = ()

    def lines(self) -> list[str]:
        """One sentence per sidecar that is no row and is no user file."""
        out = [
            f"{p}: written by a pre-release of 2.0 without its variable, so it is no row. "
            "Its file is fetched again when a run needs it."
            for p in self.without_variable
        ]
        out += [f"{p}: its file is gone, so it is no row." for p in self.orphans]
        out += [f"{p}: unreadable ({why})." for p, why in self.unreadable]
        return out

    def select(
        self, variable: str | None = None, source: str | None = None, station_id: str | None = None
    ) -> list[Row]:
        """The rows matching each argument given, sorted by path."""
        found = [
            r
            for r in self.rows
            if (variable is None or r.variable == variable)
            and (source is None or r.source == source)
            and (station_id is None or r.station_id == station_id)
        ]
        return sorted(found, key=lambda r: str(r.path))


def resolve(index: Index, path: Path | str) -> Path:
    """`path` resolved; a relative path is read under the data folder."""
    target = Path(path).expanduser()
    if not target.is_absolute():
        target = index.root / target
    return target.resolve()


def relative(index: Index, path: Path) -> str:
    """`path` relative to the data folder, in POSIX form."""
    return PurePosixPath(Path(path).relative_to(index.root).as_posix()).as_posix()


def _walk(root: Path) -> Iterator[Path]:
    for folder, dirs, names in os.walk(root):
        top = Path(folder) == root
        dirs[:] = sorted(
            d
            for d in dirs
            if not d.startswith(".")
            and not (d in IGNORED_DIRECTORIES and (top or not IGNORED_DIRECTORIES[d]))
        )
        for name in sorted(names):
            if name.startswith(".") or not name.endswith(SIDECAR_SUFFIX):
                continue
            if name.endswith(IGNORED_SUFFIXES):
                continue
            path = Path(folder) / name
            if data_path_for_sidecar(path) is not None:
                yield path


def scan(data_root: Path | str) -> Index:
    """Read every sidecar under `data_root` and sort them into rows and the rest.

    A folder that still holds the database of a pre-release is refused. A missing folder
    has no rows.
    """
    root = Path(data_root).expanduser().resolve()
    if (root / FORMER_DATABASE).is_file():
        raise DataError(
            f"{root / FORMER_DATABASE} is the data cache database of a pre-release of 2.0. "
            "This version keeps the cache in the sidecar next to each file and does not read it. "
            "Remove it with `hmp workspace clean --data-cache`. A file it described is fetched "
            "again when a run needs it",
            code="E202",
        )
    if not root.is_dir():
        return Index(root)
    rows: list[Row] = []
    users: list[Path] = []
    nameless: list[Path] = []
    orphans: list[Path] = []
    bad: list[tuple[Path, str]] = []
    for path in _walk(root):
        data = data_path_for_sidecar(path)
        try:
            sidecar = _read(path)
        except Exception as error:  # noqa: BLE001 - any unreadable sidecar is reported, not fatal
            bad.append((path, str(error).splitlines()[0]))
            continue
        if sidecar.source == USER_FILE_SOURCE:
            users.append(data)
        elif not sidecar.empty and not data.is_file():
            orphans.append(path)
        elif not sidecar.variable:
            nameless.append(path)
        else:
            rows.append(Row.of(data, sidecar))
    return Index(root, tuple(rows), tuple(users), tuple(nameless), tuple(orphans), tuple(bad))


# -- search ------------------------------------------------------------------------------------


def contains(outer: tuple | None, inner: tuple) -> bool:
    """Whether the box `outer` holds the box `inner`."""
    return (
        outer is not None
        and outer[0] <= inner[0]
        and outer[1] <= inner[1]
        and outer[2] >= inner[2]
        and outer[3] >= inner[3]
    )


def covers(row: Row, start: datetime | None, end: datetime | None) -> bool:
    """Whether the period of `row` covers `start` to `end`, each side only when given.

    An empty row answers for the window it was asked for, and with no window only a
    request with no dates.
    """
    if row.empty:
        window = row.window()
        if window is None:
            return start is None and end is None
        first, last = window
    else:
        first, last = naive(row.date_start), naive(row.date_end)
    if start is not None and (first is None or first > start):
        return False
    return not (end is not None and (last is None or last < end))


def _newest(row: Row) -> tuple[float, float]:
    fetched = -math.inf if row.fetched_at is None else row.fetched_at.timestamp()
    try:
        mtime = (row.sidecar_path if row.empty else row.path).stat().st_mtime
    except OSError:
        mtime = -math.inf
    return fetched, mtime


def find(
    index: Index,
    variable: str,
    source: str,
    *,
    station_id: str | None = None,
    product: str | None = None,
    product_version: str | None = None,
    bbox: tuple | None = None,
    start: datetime | date | str | None = None,
    end: datetime | date | str | None = None,
    locked: LockedInputs | None = None,
) -> Row | None:
    """The row that holds a superset of what is asked, or None. The newest wins.

    The box of the row contains `bbox` and its period runs from `start` or before to `end`
    or after. `product` and `product_version` must be equal when given. An empty row answers
    a search by station only. In a frozen run a miss, a row the lockfile does not pin and a
    row of other bytes are refused.
    """
    if bbox is not None and not (bbox[0] <= bbox[2] and bbox[1] <= bbox[3]):
        return None
    first, last = naive(start), naive(end)
    candidates = [
        r
        for r in index.rows
        if r.variable == variable
        and r.source == source
        and (station_id is None or r.station_id == station_id)
        and (product is None or r.product == product)
        and (product_version is None or r.product_version == product_version)
        and (not r.empty or station_id is not None)
        and (bbox is None or r.empty or contains(r.bbox, tuple(bbox)))
        and ((first is None and last is None) or covers(r, first, last))
    ]
    if not candidates:
        reject_frozen_cache_miss(
            locked,
            data_root=index.root,
            variable=variable,
            source=source,
            station_id=station_id,
        )
        return None
    row = max(candidates, key=_newest)
    if row.empty:
        reject_frozen_empty(locked, variable=variable, source=source, station_id=row.station_id)
    else:
        reject_frozen_row(
            locked,
            variable=variable,
            source=source,
            station_id=row.station_id,
            path=relative(index, row.path),
            sha256=row.sha256,
        )
    return row


def is_stale(row: Row) -> bool:
    """Whether the file of `row` no longer holds the bytes its sidecar names.

    A file of another size, or newer than its sidecar by more than a second, is hashed
    again, and is stale only when the digest differs. A copy by `cp` keeps its rows. A
    missing file is stale. An empty row never is.
    """
    if row.empty:
        return False
    try:
        stat = row.path.stat()
    except OSError:
        return True
    try:
        stamp = row.sidecar_path.stat().st_mtime
    except OSError:
        stamp = -math.inf
    if (row.bytes is not None and stat.st_size != row.bytes) or stat.st_mtime > stamp + STALE_S:
        return sha256_file(row.path) != row.sha256
    return False


# -- writing -----------------------------------------------------------------------------------


def _inside(root: Path, path: Path) -> Path:
    resolved = Path(path).resolve()
    if not resolved.is_relative_to(Path(root).resolve()):
        raise DataError(
            f"{resolved} lies outside the data folder {root}, so it cannot be a row of its cache. "
            "Write it under the data folder",
            code="E202",
        )
    return resolved


def unlink_with_sidecar(file_path: Path) -> None:
    """Delete a file and its sidecar. The sidecar goes first, so no sidecar outlives its file."""
    sidecar_path_for(file_path).unlink(missing_ok=True)
    Path(file_path).unlink(missing_ok=True)


def forget(row: Row, *, delete_file: bool = False) -> None:
    """Remove a row: its sidecar, and its file when `delete_file` is set."""
    if delete_file and not row.empty:
        unlink_with_sidecar(row.path)
    else:
        row.sidecar_path.unlink(missing_ok=True)


@contextmanager
def chronicle(folder: Path, stem: str) -> Iterator[list[Row]]:
    """Hold the lock of one station and yield its rows, read again from the disk.

    The lock is `<folder>/.<stem>.lock`. Inside the block the caller deletes the old file,
    writes the new one and records it, so two processes that fetch one station leave one
    file and one sidecar. The same thread takes the lock again without blocking.
    """
    from filelock import FileLock

    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    with FileLock(str(folder / f".{stem}.lock"), is_singleton=True):
        yield _station_rows(folder, stem)


def _station_rows(folder: Path, stem: str) -> list[Row]:
    rows = []
    for path in sorted(folder.resolve().glob(f"{stem}_*{SIDECAR_SUFFIX}")):
        data = data_path_for_sidecar(path)
        if data is None:
            continue
        try:
            sidecar = _read(path)
        except Exception:  # noqa: BLE001 - an unreadable sidecar is no row
            continue
        if sidecar.source == USER_FILE_SOURCE or not sidecar.variable:
            continue
        if sidecar.empty or data.is_file():
            rows.append(Row.of(data, sidecar))
    return rows


def _keep_one_row(root: Path, row: Row) -> None:
    """A station keeps one row: the others of its variable and source leave with their files."""
    if row.station_id is None:
        return
    for other in scan(row.path.parent).rows:
        if other.path != row.path and (other.variable, other.source, other.station_id) == (
            row.variable,
            row.source,
            row.station_id,
        ):
            forget(other, delete_file=True)


def _licence(given: str | None, existing: Sidecar | None) -> str:
    if given:
        return str(given)
    if existing is not None and existing.license and existing.license != UNDETERMINED_LICENSE:
        return existing.license
    return UNDETERMINED_LICENSE


def record(
    root: Path | str,
    path: Path | str,
    *,
    variable: str,
    source: str,
    station_id: str | None = None,
    product: str | None = None,
    product_version: str | None = None,
    bbox: tuple | None = None,
    crs: str | None = None,
    date_start: datetime | date | str | None = None,
    date_end: datetime | date | str | None = None,
    asked_window: tuple | None = None,
    frequency: str | None = None,
    unit: str | None = None,
    source_unit: str | None = None,
    origin: str | None = None,
    etag: str | None = None,
    last_modified: str | None = None,
    state: str | None = None,
    license: str | None = None,
    fetch_metadata: dict[str, Any] | None = None,
    notes: str | None = None,
    fetched_at: datetime | None = None,
    locked: LockedInputs | None = None,
) -> Row:
    """Write the sidecar of a fetched file already on disk, and return its row.

    The digest and the size are read from the file. A field left unset takes the value of
    the sidecar already there when it describes the same bytes, so a unit or a declared
    licence is never erased by a rewrite. `fetched_at` is the instant of the download, None
    to write none (a fixture that wants byte-identical sidecars). With a `station_id`, the
    other rows of that station leave with their files: write a station inside `chronicle`.
    """
    if source == USER_FILE_SOURCE:
        raise DataError(
            f"{path} is a user file (source 'file'). A user file is read where it lies and "
            "is no row of the data cache",
            code="E202",
        )
    target = _inside(Path(root), Path(path))
    if not target.is_file():
        raise DataError(f"{target} is not a file, so it cannot be recorded", code="E202")
    digest = sha256_file(target)
    rel = PurePosixPath(target.relative_to(Path(root).resolve()).as_posix()).as_posix()
    reject_frozen_record(
        locked, variable=variable, source=source, station_id=station_id, path=rel, sha256=digest
    )
    existing = None
    if sidecar_path_for(target).is_file():
        try:
            same = _read(sidecar_path_for(target))
            existing = same if same.sha256 == digest else None
        except Exception:  # noqa: BLE001 - an unreadable sidecar is rewritten
            existing = None
    given = {
        "station_id": station_id,
        "product": product,
        "product_version": product_version,
        "bbox": None if bbox is None else tuple(float(v) for v in bbox),
        "crs": None if crs is None else str(crs),
        "date_start": _iso(date_start),
        "date_end": _iso(date_end),
        "asked_window": None if asked_window is None else tuple(str(_iso(v)) for v in asked_window),
        "frequency": frequency,
        "unit": unit,
        "source_unit": source_unit,
        "origin": origin,
        "etag": etag,
        "last_modified": last_modified,
        "state": state,
        "fetch_metadata": fetch_metadata or None,
        "notes": notes,
    }
    if existing is not None:
        for key, value in given.items():
            if value is None:
                given[key] = getattr(existing, key)
        if existing.fetched_at is not None:
            fetched_at = existing.fetched_at
    sidecar = Sidecar(
        source=str(source),
        variable=variable,
        fetched_at=fetched_at,
        sha256=digest,
        bytes=target.stat().st_size,
        license=_licence(license, existing),
        **given,
    )
    write_sidecar(target, sidecar)
    row = Row.of(target, sidecar)
    _keep_one_row(Path(root), row)
    return row


def record_empty(
    root: Path | str,
    path: Path | str,
    *,
    variable: str,
    source: str,
    station_id: str,
    product: str | None = None,
    asked_window: tuple | None = None,
    license: str | None = None,
    fetched_at: datetime | None = None,
    locked: LockedInputs | None = None,
) -> Row:
    """Write the sidecar of a station that answered nothing. `path` comes from `empty_path_for`."""
    target = _inside(Path(root), Path(path).parent) / Path(path).name
    rel = PurePosixPath(target.relative_to(Path(root).resolve()).as_posix()).as_posix()
    reject_frozen_record(
        locked, variable=variable, source=source, station_id=station_id, path=rel, sha256=None
    )
    sidecar = Sidecar(
        source=str(source),
        variable=variable,
        fetched_at=fetched_at,
        station_id=station_id,
        product=product,
        asked_window=None if asked_window is None else tuple(str(_iso(v)) for v in asked_window),
        empty=True,
        license=license or UNDETERMINED_LICENSE,
    )
    write_sidecar(target, sidecar)
    row = Row.of(target, sidecar)
    _keep_one_row(Path(root), row)
    return row


def subsume(
    root: Path | str,
    keep: Row,
    *,
    since_ns: int | None = None,
    cited: Callable[[], frozenset[str]] | None = None,
) -> int:
    """Remove the grids that `keep` contains, files included. Returns the count.

    A row leaves when it has no station, is not empty, has the variable and the source of
    `keep`, and its box and period lie inside those of `keep`. A row whose sidecar was
    written at or after `since_ns` stays: another process may still read it. A row whose
    sha256 `cited()` returns stays too, so a sealed run and a frozen run still find it.
    """
    if keep.bbox is None:
        return 0
    first, last = naive(keep.date_start), naive(keep.date_end)
    count = 0
    cited_set: frozenset[str] | None = None
    for row in scan(root).rows:
        if (
            row.path == keep.path
            or row.station_id is not None
            or row.empty
            or (row.variable, row.source) != (keep.variable, keep.source)
            or not contains(keep.bbox, row.bbox or (math.nan,) * 4)
        ):
            continue
        try:
            written = row.sidecar_path.stat().st_mtime_ns
        except OSError:
            continue
        if since_ns is not None and written >= since_ns:
            continue
        if first is not None and not ((s := naive(row.date_start)) is not None and s >= first):
            continue
        if last is not None and not ((e := naive(row.date_end)) is not None and e <= last):
            continue
        if cited is not None:
            cited_set = cited() if cited_set is None else cited_set
            if row.sha256 in cited_set:
                continue
        forget(row, delete_file=True)
        count += 1
    return count


@dataclass(frozen=True)
class PruneReport:
    """What one prune removed, and what it kept because a run or a lockfile cites it."""

    removed: tuple[Path, ...] = ()
    kept_cited: tuple[Path, ...] = ()
    orphans: tuple[Path, ...] = ()
    user_files: int = 0
    dry_run: bool = False


def _age_of(row: Row) -> datetime:
    if row.fetched_at is not None:
        return naive(row.fetched_at) or datetime.min
    try:
        mtime = (row.sidecar_path if row.empty else row.path).stat().st_mtime
    except OSError:
        return datetime.min
    return datetime.fromtimestamp(mtime, UTC).replace(tzinfo=None)


def prune(
    data_root: Path | str,
    *,
    keep: Iterable[str],
    keep_empty: Iterable[str] = (),
    older_than_days: float | None = None,
    delete_files: bool = False,
    dry_run: bool = False,
    now: datetime | None = None,
) -> PruneReport:
    """Remove the rows fetched more than `older_than_days` ago, but never a cited one.

    `keep` is every digest a run or a lockfile cites. An empty answer has no digest: it
    stays when its path relative to `data_root` is in `keep_empty`. A sidecar whose file is
    gone always leaves. Without `delete_files` only the sidecars leave. A user file never does.
    """
    cited, cited_empty = frozenset(keep), frozenset(keep_empty)
    index = scan(data_root)
    limit = None
    if older_than_days is not None:
        instant = naive(now) if now is not None else datetime.now(UTC).replace(tzinfo=None)
        limit = instant - timedelta(days=float(older_than_days))
    removed: list[Path] = []
    kept: list[Path] = []
    for row in index.select():
        if limit is not None and _age_of(row) >= limit:
            continue
        if (row.sha256 is not None and row.sha256 in cited) or (
            row.empty and relative(index, row.path) in cited_empty
        ):
            kept.append(row.path)
            continue
        removed.append(row.path)
        if not dry_run:
            forget(row, delete_file=delete_files)
    if not dry_run:
        for sidecar_path in index.orphans:
            sidecar_path.unlink(missing_ok=True)
    return PruneReport(tuple(removed), tuple(kept), index.orphans, len(index.user_files), dry_run)
