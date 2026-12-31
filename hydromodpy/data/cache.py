"""The data cache of a project: one JSON sidecar next to each fetched file.

`scan(root)` reads every sidecar under the data root in one walk and returns an `Index` of
rows; a sidecar of `source = "file"` describes a user file: counted, never a row.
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

from pydantic import ConfigDict

from hydromodpy.errors import DataError
from hydromodpy.io import atomic_write_text, sha256_file
from hydromodpy.options import Options

from .lock import (
    UNDETERMINED_LICENSE,
    USER_FILE_SOURCE,
    LockedInputs,
    key_of,
    reject_frozen,
)

# %% constants
SIDECAR_SUFFIX = ".json"
SIDECAR_DATA_SUFFIXES = frozenset(
    {".asc", ".csv", ".geojson", ".gpkg", ".json", ".nc", ".parquet", ".shp", ".tif", ".tiff"}
)
"""A file `<name><suffix>.json` is a sidecar when `<suffix>` is one of these."""
IGNORED_DIRECTORIES = {"blobs": True, "sites": True, "extracted_ign": False}
"""Folders the scan never enters. The value says whether it holds only at the top."""
IGNORED_SUFFIXES = (".lock", ".part")
STALE_S = 1.0
"""A file newer than its sidecar by more than this is hashed again."""
FILE_PREFIX = {"water_quality": "waterquality"}
"""Variables whose chronicle files use another prefix than their name."""


# %% file names
def bbox_hash(bbox: tuple[float, float, float, float]) -> str:
    """Short deterministic hash of a box (degrees or m), the part of a file name that says where.

    Parameters
    ----------
    bbox : tuple[float, float, float, float]
        Box as (xmin, ymin, xmax, ymax), in degrees or m. From `data.hydrography.box_in` or set in
        `data.source.source.wrap.run`.

    Returns
    -------
    str
        First 8 hex digits of the MD5 of the four values.
    """
    text = f"{bbox[0]:.6f}_{bbox[1]:.6f}_{bbox[2]:.6f}_{bbox[3]:.6f}"
    return hashlib.md5(text.encode()).hexdigest()[:8]  # noqa: S324 - a name, not a secret


def file_token(value: str) -> str:
    """A station id made safe for a file name.

    Parameters
    ----------
    value : str
        Station id.

    Returns
    -------
    str
        The id, each character that is not alphanumeric replaced by "_".
    """
    return "".join(c if c.isalnum() else "_" for c in str(value))


def grid_name(
    variable: str, source: str, bbox: tuple | None, start: datetime | None, end: datetime | None
) -> str:
    """`<variable>_<source>_<bbox hash>_<start>_<end>.nc`, each part only when known.

    Parameters
    ----------
    variable : str
        Name of the gridded variable. Set in `data.source._fields`.
    source : str
        Name of the data source.
    bbox : tuple | None
        Box as (xmin, ymin, xmax, ymax), None to leave it out of the name. Set in
        `data.source.source.wrap.run`.
    start : datetime | None
        First date of the grid, None to leave it out. Set in `data.source._fields`.
    end : datetime | None
        Last date of the grid, None to leave it out. Set in `data.source._fields`.

    Returns
    -------
    str
        File name of the grid.
    """
    parts = [variable, source]
    if bbox is not None:
        parts.append(bbox_hash(bbox))
    if start is not None:
        parts.append(start.strftime("%Y%m%d"))
    if end is not None:
        parts.append(end.strftime("%Y%m%d"))
    return "_".join(parts) + ".nc"


def chronicle_stem(variable: str, source: str, station_id: str) -> str:
    """`<prefix>_<source>_<station>`, the start of every file name of one station.

    Parameters
    ----------
    variable : str
        Name of the variable, replaced by its prefix of `FILE_PREFIX` when it has one.
    source : str
        Name of the data source.
    station_id : str
        Id of the station, made safe by `data.cache.file_token`. From `Record.station_id` or set in
        `data.source._points`.

    Returns
    -------
    str
        Stem of the file names of the station.
    """
    return f"{FILE_PREFIX.get(variable, variable)}_{source}_{file_token(station_id)}"


def chronicle_name(stem: str, start: datetime, end: datetime, frequency: str) -> str:
    """Build the file name of one chronicle of a station.

    Parameters
    ----------
    stem : str
        Start of the name, from `data.cache.chronicle_stem`.
    start : datetime
        First date of the chronicle. Set in `data.source._persist_station`.
    end : datetime
        Last date of the chronicle. Set in `data.source._persist_station`.
    frequency : str
        Time step of the chronicle as written in the name, such as D. From `data.source._frequency`.

    Returns
    -------
    str
        Name `<stem>_<start>_<end>_<frequency>.csv`.
    """
    return f"{stem}_{start:%Y%m%d}_{end:%Y%m%d}_{frequency}.csv"


def loc_name(variable: str, source: str) -> str:
    """The location file shared by the stations of one source.

    Parameters
    ----------
    variable : str
        Name of the variable, replaced by its prefix of `FILE_PREFIX` when it has one.
    source : str
        Name of the data source.

    Returns
    -------
    str
        Name of the location file.
    """
    return f"{FILE_PREFIX.get(variable, variable)}_{source}_LOC.csv"


def empty_path_for(folder: Path, stem: str) -> Path:
    """`<folder>/<stem>_empty.csv`, the name an empty sidecar stands for. No file is there.

    Parameters
    ----------
    folder : Path
        Cache folder of the variable. Set in `data.source.source.wrap.run`.
    stem : str
        Start of the name, from `data.cache.chronicle_stem`.

    Returns
    -------
    Path
        Path that stands for an empty answer.
    """
    return Path(folder) / f"{stem}_empty.csv"


# %% sidecars
def sidecar_path_for(file_path: Path | str) -> Path:
    """Give the path of the sidecar of a file.

    Parameters
    ----------
    file_path : Path | str
        Data file.

    Returns
    -------
    Path
        Path of the file with `.json` added.
    """
    target = Path(file_path)
    return target.with_name(target.name + SIDECAR_SUFFIX)


def data_path_for_sidecar(path: Path) -> Path | None:
    """The file a sidecar describes, or None when `path` is no sidecar (by its name alone).

    Parameters
    ----------
    path : Path
        Path that may be a sidecar.

    Returns
    -------
    Path | None
        Path of the described file, or None.
    """
    if path.suffix.lower() != SIDECAR_SUFFIX:
        return None
    data = path.with_name(path.name[: -len(SIDECAR_SUFFIX)])
    return data if data.suffix.lower() in SIDECAR_DATA_SUFFIXES else None


class Sidecar(Options):
    """Provenance of one fetched file, stored next to it as `<file>.json`."""

    model_config = ConfigDict(frozen=True)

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


# Keys dropped when unset, so the bytes of a sidecar never move.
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
    """Write the sidecar of `file_path` in one rename. Keys are sorted, unset ones dropped.

    Parameters
    ----------
    file_path : Path | str
        Data file the sidecar describes. From `data.cache._inside` or set in
        `data.cache.record_empty`.
    sidecar : Sidecar
        Provenance of the file. Set in `data.cache.record` or `data.cache.record_empty`.

    Returns
    -------
    Path
        Path of the sidecar written.

    Raises
    ------
    DataError
        When the sidecar names no variable, or its sha256 and bytes do not fit an empty or a full
        file.
    """
    if not sidecar.variable:
        raise DataError(
            f"the sidecar of {file_path} names no variable. Name the variable of its file",
            code="E202",
        )
    if sidecar.empty:
        if sidecar.sha256 is not None or sidecar.bytes is not None:
            raise DataError(
                f"the sidecar of {file_path} is empty, so it carries no sha256 and no bytes",
                code="E202",
            )
    elif sidecar.bytes is None:
        raise DataError(
            f"the sidecar of {file_path} carries no bytes. Give the size of its file", code="E202"
        )
    elif sidecar.sha256 is None and sidecar.source != USER_FILE_SOURCE:
        raise DataError(f"the sidecar of {file_path} carries no sha256 of its file", code="E202")
    payload = sidecar.model_dump(mode="json")
    for key in _OPTIONAL_KEYS:
        if payload[key] is None:
            del payload[key]
    if not payload["empty"]:
        del payload["empty"]
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    return atomic_write_text(sidecar_path_for(file_path), text)


def read_sidecar(file_path: Path | str) -> Sidecar:
    """Read the sidecar of a file.

    Parameters
    ----------
    file_path : Path | str
        Data file, not its sidecar. Set in `data.landcover._land_source.wrap.run`.

    Returns
    -------
    Sidecar
        Provenance of the file.
    """
    return _read(sidecar_path_for(file_path))


def _read(sidecar_path: Path) -> Sidecar:
    """Read a sidecar from its own path.

    Parameters
    ----------
    sidecar_path : Path
        JSON file of the sidecar, unknown keys are kept.

    Returns
    -------
    Sidecar
        Provenance it holds.
    """
    payload = json.loads(sidecar_path.read_text(encoding="utf-8"))
    return Sidecar.model_validate(payload, extra="allow")


def naive(value: datetime | date | str | None) -> datetime | None:
    """`value` as a naive datetime in UTC, or None when it is not a date.

    Parameters
    ----------
    value : datetime | date | str | None
        Date as a datetime, a date or an ISO text.

    Returns
    -------
    datetime | None
        Naive datetime in UTC, or None.
    """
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
    """Write a date as ISO text.

    Parameters
    ----------
    value : datetime | date | str | None
        Date, datetime or text, None for no date.

    Returns
    -------
    str | None
        ISO text of a date or datetime, any other value as a string, or None.
    """
    if value is None:
        return None
    return value.isoformat() if isinstance(value, datetime | date) else str(value)


# %% the index of a data folder
class Row(Sidecar):
    """One fetched file: its sidecar, plus the path of the file it describes."""

    path: Path

    @classmethod
    def of(cls, path: Path, sidecar: Sidecar) -> Row:
        """Build the row of a file from its sidecar.

        Parameters
        ----------
        path : Path
            File the sidecar describes.
        sidecar : Sidecar
            Sidecar read for this file.

        Returns
        -------
        Row
            Row of the file.

        Raises
        ------
        DataError
            When the sidecar names no variable.
        """
        if not sidecar.variable:
            raise DataError(
                f"the sidecar of {path} names no variable, so it is no row", code="E202"
            )
        return cls(path=Path(path), **sidecar.model_dump())

    @property
    def sidecar_path(self) -> Path:
        """Path of the sidecar of the file."""
        return sidecar_path_for(self.path)

    def window(self) -> tuple[datetime, datetime] | None:
        """The period the provider was asked for, or None when it is not recorded.

        Returns
        -------
        tuple[datetime, datetime] | None
            Start and end of the asked period, naive UTC.
        """
        if self.asked_window is None:
            return None
        start, end = (naive(v) for v in self.asked_window)
        return None if start is None or end is None else (start, end)


@dataclass(frozen=True)
class Index:
    """What one walk of a data folder found.

    Parameters
    ----------
    root : Path
        Data folder that was walked.
    rows : tuple[Row, ...], optional
        One row per sidecar of a fetched file or of an empty answer.
    user_files : tuple[Path, ...], optional
        Files whose sidecar says `source = "file"`.
    orphans : tuple[Path, ...], optional
        Sidecars whose file is gone.
    """

    root: Path
    rows: tuple[Row, ...] = ()
    user_files: tuple[Path, ...] = ()
    orphans: tuple[Path, ...] = ()

    def select(
        self, variable: str | None = None, source: str | None = None, station_id: str | None = None
    ) -> list[Row]:
        """The rows matching each argument given, sorted by path.

        Parameters
        ----------
        variable : str | None, optional
            Variable of the rows, None for all.
        source : str | None, optional
            Data source of the rows, None for all.
        station_id : str | None, optional
            Station of the rows, None for all.

        Returns
        -------
        list[Row]
            Matching rows.
        """
        found = [
            r
            for r in self.rows
            if (variable is None or r.variable == variable)
            and (source is None or r.source == source)
            and (station_id is None or r.station_id == station_id)
        ]
        return sorted(found, key=lambda r: str(r.path))


def resolve(index: Index, path: Path | str) -> Path:
    """`path` resolved; a relative path is read under the data folder.

    Parameters
    ----------
    index : Index
        Index of the data folder, from `data.cache.scan`.
    path : Path | str
        Path to resolve, `~` is expanded. Set in `data.lock.verify`.

    Returns
    -------
    Path
        Absolute path.
    """
    target = Path(path).expanduser()
    if not target.is_absolute():
        target = index.root / target
    return target.resolve()


def relative(index: Index, path: Path) -> str:
    """`path` relative to the data folder, in POSIX form.

    Parameters
    ----------
    index : Index
        Index of the data folder, from `data.cache.scan`.
    path : Path
        Path under the data folder.

    Returns
    -------
    str
        Relative path as text.
    """
    return PurePosixPath(Path(path).relative_to(index.root).as_posix()).as_posix()


def _walk(root: Path) -> Iterator[Path]:
    """Yield the sidecars of a data folder, in sorted order.

    Hidden files and folders, and the folders of `IGNORED_DIRECTORIES`, are skipped.

    Parameters
    ----------
    root : Path
        Data folder to walk. Set in `data.cache.scan`.

    Yields
    ------
    Path
        Path of each sidecar.
    """
    # `Path.walk` of Python 3.12 stops at a folder it cannot list, `os.walk` goes on
    for folder, dirs, names in os.walk(root):
        top = Path(folder) == root
        dirs[:] = sorted(
            d
            for d in dirs
            if not d.startswith(".")
            and not (d in IGNORED_DIRECTORIES and (top or not IGNORED_DIRECTORIES[d]))
        )
        for name in sorted(names):
            if (
                name.startswith(".")
                or not name.endswith(SIDECAR_SUFFIX)
                or name.endswith(IGNORED_SUFFIXES)
            ):
                continue
            path = Path(folder) / name
            if data_path_for_sidecar(path) is not None:
                yield path


def scan(data_root: Path | str) -> Index:
    """Read every sidecar under `data_root` and sort them into rows and the rest.

    Parameters
    ----------
    data_root : Path | str
        Data folder, a missing one gives an empty index.

    Returns
    -------
    Index
        Rows, user files and orphans of the folder. An unreadable sidecar is skipped.
    """
    root = Path(data_root).expanduser().resolve()
    if not root.is_dir():
        return Index(root)
    rows: list[Row] = []
    users: list[Path] = []
    orphans: list[Path] = []
    for path in _walk(root):
        data = data_path_for_sidecar(path)
        try:
            sidecar = _read(path)
        except Exception:  # noqa: BLE001 - an unreadable sidecar is skipped, not fatal
            continue
        if sidecar.source == USER_FILE_SOURCE:
            users.append(data)
        elif not sidecar.empty and not data.is_file():
            orphans.append(path)
        elif sidecar.variable:
            rows.append(Row.of(data, sidecar))
    return Index(root, tuple(rows), tuple(users), tuple(orphans))


# %% finding a row
def contains(outer: tuple | None, inner: tuple) -> bool:
    """Whether the box `outer` holds the box `inner`.

    Parameters
    ----------
    outer : tuple | None
        Box as (xmin, ymin, xmax, ymax), None holds nothing.
    inner : tuple
        Box as (xmin, ymin, xmax, ymax), in the same coordinates.

    Returns
    -------
    bool
        True when `inner` lies in `outer`, edges included.
    """
    return (
        outer is not None
        and outer[0] <= inner[0]
        and outer[1] <= inner[1]
        and outer[2] >= inner[2]
        and outer[3] >= inner[3]
    )


def covers(row: Row, start: datetime | None, end: datetime | None) -> bool:
    """Whether the period of `row` covers `start` to `end`, each side only when given.

    Parameters
    ----------
    row : Row
        Row of the cache. An empty one is judged on its asked window. Set in `data.cache.find`.
    start : datetime | None
        First instant needed, naive UTC, None for no bound. From `data.cache.naive`.
    end : datetime | None
        Last instant needed, naive UTC, None for no bound. From `data.cache.naive`.

    Returns
    -------
    bool
        True when the period is covered.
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
    """Give the sort key that puts the latest row last.

    Parameters
    ----------
    row : Row
        Row of the cache.

    Returns
    -------
    tuple[float, float]
        Fetch timestamp then modification time, in s, -inf when unknown.
    """
    fetched = -math.inf if row.fetched_at is None else row.fetched_at.timestamp()
    try:
        mtime = (row.sidecar_path if row.empty else row.path).stat().st_mtime
    except OSError:
        mtime = -math.inf
    return fetched, mtime


# %% rows a lockfile pins
def _check_pinned(locked: LockedInputs | None, index: Index, row: Row) -> None:
    """A row the lockfile pins with the same bytes and the same emptiness, or a refusal.

    Parameters
    ----------
    locked : LockedInputs | None
        Lockfile of a frozen run, None for no check, from `data.lock.locked_of`.
    index : Index
        Index of the data folder, from `data.cache.scan`.
    row : Row
        Row to check against the lockfile. Set in `data.cache.find` or `data.source._seal_files`.
    """
    if locked is None:
        return
    key = key_of(row.variable, row.source, row.station_id)
    pinned = locked.pinned(row.variable, row.source, row.station_id)
    for item in pinned:
        if item.empty != row.empty:
            reject_frozen(
                locked,
                f"found {'an empty answer' if row.empty else 'a file'} for {key}, and "
                "hydromodpy.lock pins "
                f"{'the file ' + item.path if row.empty else 'an empty answer'} for it. "
                "Write the lockfile again with `hmp lock`",
            )
    if row.empty:
        if not pinned:
            reject_frozen(
                locked,
                f"forbids data cache rows absent from hydromodpy.lock: {key} (an empty answer). "
                "Pin it with `hmp lock`",
            )
        return
    match = locked.row(row.variable, row.source, row.station_id, relative(index, row.path))
    if match is None:
        reject_frozen(
            locked,
            f"forbids data cache rows absent from hydromodpy.lock: {key}. Pin it with `hmp lock`",
        )
    if row.sha256 != match.sha256:
        reject_frozen(
            locked,
            f"detected a SHA-256 mismatch for {key}. Restore the file or write the lockfile again",
        )


def _check_record(
    locked: LockedInputs | None,
    variable: str,
    source: str,
    station_id: str | None,
    path: str,
    sha256: str | None,
) -> None:
    """A new row the lockfile pins with the same bytes, or a refusal.

    Parameters
    ----------
    locked : LockedInputs | None
        Lockfile of a frozen run, None for no check, from `data.lock.locked_of`.
    variable : str
        Variable of the new row.
    source : str
        Data source of the new row.
    station_id : str | None
        Station of the row, None for a row without one.
    path : str
        Path of the file relative to the data folder, in POSIX form. Set in `data.cache.record` or
        `data.cache.record_empty`.
    sha256 : str | None
        Digest of the file, None for an empty answer. From `io.sha256_file`.
    """
    if locked is None:
        return
    key = key_of(variable, source, station_id)
    if sha256 is not None and any(i.empty for i in locked.pinned(variable, source, station_id)):
        reject_frozen(
            locked,
            f"found a file for {key}, and hydromodpy.lock pins an empty answer for it. "
            "Write the lockfile again with `hmp lock`",
        )
    pinned = locked.row(variable, source, station_id, path)
    if pinned is None:
        reject_frozen(
            locked,
            "forbids registering a downloaded artefact absent from hydromodpy.lock: "
            f"{key}. Run once without --frozen, then pin it with `hmp lock`",
        )
    if sha256 != pinned.sha256:
        reject_frozen(
            locked,
            "forbids registering an artefact whose SHA-256 does not match hydromodpy.lock: "
            f"{key}. Restore the file or write the lockfile again",
        )


# %% finding a row, frozen or not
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

    Parameters
    ----------
    index : Index
        Index of the data folder, from `data.cache.scan`.
    variable : str
        Variable asked.
    source : str
        Data source asked.
    station_id : str | None, optional
        Station asked, None for any. An empty answer is returned only when a station is named. Set
        in `data.source._points`.
    product : str | None, optional
        Product asked, None for any. From `data.source._declared`.
    product_version : str | None, optional
        Version of the product, None for any. From `data.dem._rge_version`.
    bbox : tuple | None, optional
        Box the row must hold, as (xmin, ymin, xmax, ymax). An inverted box finds nothing.
    start : datetime | date | str | None, optional
        First date needed, None for no bound. Set in `data.source.source.wrap.run`.
    end : datetime | date | str | None, optional
        Last date needed, None for no bound. Set in `data.source.source.wrap.run`.
    locked : LockedInputs | None, optional
        Lockfile of a frozen run, which refuses a miss or an unpinned row, from
        `data.lock.locked_of`.

    Returns
    -------
    Row | None
        Row found, or None.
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
        reject_frozen(
            locked,
            f"forbids cache misses: {key_of(variable, source, station_id)} is absent from the "
            f"data cache at {index.root}. Run once without --frozen to fill it",
        )
        return None
    row = max(candidates, key=_newest)
    _check_pinned(locked, index, row)
    return row


def check_bytes(locked: LockedInputs | None, index: Index, row: Row) -> None:
    """In a frozen run, refuse a row the lockfile does not pin or a file that changed since.

    Parameters
    ----------
    locked : LockedInputs | None
        Lockfile of a frozen run, None for no check, from `data.lock.locked_of`.
    index : Index
        Index of the data folder, from `data.cache.scan`.
    row : Row
        Row whose file is hashed. Set in `data.source._seal_files`.
    """
    if locked is None:
        return
    _check_pinned(locked, index, row)
    if sha256_file(row.path) != row.sha256:
        reject_frozen(
            locked,
            f"detected a SHA-256 mismatch for {key_of(row.variable, row.source, row.station_id)}: "
            f"{row.path} changed after hydromodpy.lock pinned it. Restore the file",
        )


def is_stale(row: Row) -> bool:
    """Whether the file of `row` no longer holds the bytes its sidecar names.

    Parameters
    ----------
    row : Row
        Row of the cache. An empty one is never stale.

    Returns
    -------
    bool
        True when the file is gone or its digest differs.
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


# %% writing and removing rows
def _inside(root: Path, path: Path) -> Path:
    """Resolve a path and refuse it outside the data folder.

    Parameters
    ----------
    root : Path
        Data folder.
    path : Path
        Path to check.

    Returns
    -------
    Path
        Resolved path.

    Raises
    ------
    DataError
        When the path lies outside the data folder.
    """
    resolved = Path(path).resolve()
    if not resolved.is_relative_to(Path(root).resolve()):
        raise DataError(
            f"{resolved} lies outside the data folder {root}, so it cannot be a row of its cache. "
            "Write it under the data folder",
            code="E202",
        )
    return resolved


def forget(row: Row, *, delete_file: bool = False) -> None:
    """Remove a row: its sidecar, and its file when `delete_file` is set. The sidecar goes first.

    Parameters
    ----------
    row : Row
        Row to remove.
    delete_file : bool, optional
        Also delete the data file.
    """
    row.sidecar_path.unlink(missing_ok=True)
    if delete_file and not row.empty:
        row.path.unlink(missing_ok=True)


@contextmanager
def chronicle(folder: Path, stem: str) -> Iterator[list[Row]]:
    """Hold the lock of one station and yield its rows, read again from the disk.

    Parameters
    ----------
    folder : Path
        Cache folder of the variable, created when missing. Set in `data.source.source.wrap.run`.
    stem : str
        Start of the file names of the station, from `data.cache.chronicle_stem`, or stem of the
        location file.

    Yields
    ------
    list[Row]
        Rows of the station, valid while the lock is held.
    """
    from filelock import FileLock

    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    with FileLock(str(folder / f".{stem}.lock"), is_singleton=True):
        yield _station_rows(folder, stem)


def _station_rows(folder: Path, stem: str) -> list[Row]:
    """Read the rows of one station from the disk.

    Parameters
    ----------
    folder : Path
        Cache folder of the variable. Set in `data.cache.chronicle`.
    stem : str
        Start of the file names of the station. From `data.cache.chronicle_stem` or set in
        `data.source._upsert_location`.

    Returns
    -------
    list[Row]
        Rows whose file exists or whose answer is empty.
    """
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
    """A station keeps one row: the others of its variable and source leave with their files.

    Parameters
    ----------
    root : Path
        Data folder, not used.
    row : Row
        Row just written, which stays. A row without station is left alone. Set in
        `data.cache.record` or `data.cache.record_empty`.
    """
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
    """Choose the licence written in a sidecar.

    Parameters
    ----------
    given : str | None
        Licence of this fetch, it wins when set.
    existing : Sidecar | None
        Previous sidecar of the same bytes, or None. Set in `data.cache.record`.

    Returns
    -------
    str
        Licence, `UNDETERMINED_LICENSE` when neither tells.
    """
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

    A previous sidecar of the same bytes fills the values left to None and keeps its fetch time.

    Parameters
    ----------
    root : Path | str
        Data folder.
    path : Path | str
        Fetched file, under the data folder.
    variable : str
        Variable the file holds.
    source : str
        Name of the data source, never "file".
    station_id : str | None, optional
        Station of a chronicle, None for a file without station.
    product : str | None, optional
        Product the file comes from.
    product_version : str | None, optional
        Version of the product.
    bbox : tuple | None, optional
        Extent of the data as (xmin, ymin, xmax, ymax).
    crs : str | None, optional
        CRS of the data.
    date_start : datetime | date | str | None, optional
        First date of the data.
    date_end : datetime | date | str | None, optional
        Last date of the data.
    asked_window : tuple | None, optional
        Start and end of the period the provider was asked for.
    frequency : str | None, optional
        Time step of the data.
    unit : str | None, optional
        Unit of the values in the file.
    source_unit : str | None, optional
        Unit of the values before conversion.
    origin : str | None, optional
        Address the file comes from.
    etag : str | None, optional
        HTTP ETag of the download.
    last_modified : str | None, optional
        HTTP Last-Modified of the download.
    state : str | None, optional
        Processing state of the file, such as "raw".
    license : str | None, optional
        Licence of the file.
    fetch_metadata : dict[str, Any] | None, optional
        Details of the question asked to the provider.
    notes : str | None, optional
        Free text.
    fetched_at : datetime | None, optional
        Time of the fetch.
    locked : LockedInputs | None, optional
        Lockfile of a frozen run, None for no check, from `data.lock.locked_of`.

    Returns
    -------
    Row
        Row of the file. The other rows of the same station are removed with their files.

    Raises
    ------
    DataError
        When the source is "file", or the path is not a file of the data folder.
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
    _check_record(locked, variable, source, station_id, rel, digest)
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
    """Write the sidecar of a station that answered nothing. `path` comes from `empty_path_for`.

    Parameters
    ----------
    root : Path | str
        Data folder. From `Call.data_root`.
    path : Path | str
        Name that stands for the answer, from `data.cache.empty_path_for`.
    variable : str
        Variable that was asked.
    source : str
        Name of the data source.
    station_id : str
        Station that answered nothing. Set in `data.source._points`.
    product : str | None, optional
        Product that was asked. From `data.source._declared`.
    asked_window : tuple | None, optional
        Start and end of the period the provider was asked for. Set in `data.source._points`.
    license : str | None, optional
        Licence of the source, None for `UNDETERMINED_LICENSE`.
    fetched_at : datetime | None, optional
        Time of the request. Set in `data.source._points`.
    locked : LockedInputs | None, optional
        Lockfile of a frozen run, None for no check, from `data.lock.locked_of`.

    Returns
    -------
    Row
        Empty row of the station. Its other rows are removed with their files.
    """
    target = _inside(Path(root), Path(path).parent) / Path(path).name
    rel = PurePosixPath(target.relative_to(Path(root).resolve()).as_posix()).as_posix()
    _check_record(locked, variable, source, station_id, rel, None)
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

    A grid goes when its box and its dates lie within those of `keep`, for the same variable and
    source.

    Parameters
    ----------
    root : Path | str
        Data folder. From `Call.data_root`.
    keep : Row
        Row that stays, from `data.cache.record`. Without a box it removes nothing.
    since_ns : int | None, optional
        Rows whose sidecar was written at or after this time, in ns, stay. None for no limit. Set in
        `data.source.source.wrap.run`.
    cited : Callable[[], frozenset[str]] | None, optional
        Function that gives the digests in use, whose rows stay.

    Returns
    -------
    int
        Number of grids removed.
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


# %% pruning
@dataclass(frozen=True)
class PruneReport:
    """What one prune removed, and what it kept because a run or a lockfile cites it.

    Parameters
    ----------
    removed : tuple[Path, ...], optional
        Files of the rows removed, or to remove in a dry run.
    kept_cited : tuple[Path, ...], optional
        Files of the old rows kept because they are cited.
    orphans : tuple[Path, ...], optional
        Sidecars whose file is gone.
    user_files : int, optional
        Number of user files.
    dry_run : bool, optional
        True when nothing was deleted.
    """

    removed: tuple[Path, ...] = ()
    kept_cited: tuple[Path, ...] = ()
    orphans: tuple[Path, ...] = ()
    user_files: int = 0
    dry_run: bool = False


def _age_of(row: Row) -> datetime:
    """When a row was fetched, else the mtime of its sidecar or file.

    Parameters
    ----------
    row : Row
        Row of the cache. Set in `data.cache.prune`.

    Returns
    -------
    datetime
        Fetch or modification time, naive UTC, `datetime.min` when unknown.
    """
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

    Parameters
    ----------
    data_root : Path | str
        Data folder.
    keep : Iterable[str]
        SHA-256 digests cited by a run or a lockfile, from `runs.catalog.cited` and
        `data.lock.read_inputs`.
    keep_empty : Iterable[str], optional
        Paths of the empty answers to keep, relative to the data folder.
    older_than_days : float | None, optional
        Minimum age of a removed row, in days, None for any age.
    delete_files : bool, optional
        Delete the data files, not only the sidecars.
    dry_run : bool, optional
        Report only, delete nothing.
    now : datetime | None, optional
        Instant the age is counted from, None for the present.

    Returns
    -------
    PruneReport
        What was removed and kept.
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
