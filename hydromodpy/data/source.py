"""The source contract: a data source is a function from a `Request` to a `Loaded`.

A source is `fn(spec, request, call) -> Loaded`, registered under `<variable>_<source>`
in the `SOURCES` dict of its family file. The `@source` wrapper around it checks the
request, answers from the data cache where the cache covers it, fetches and seals the
rest, and stamps every answer with its provenance. Inside the tree the data is in SI
units: `convert` turns a file or an answer into `INTERNAL_UNIT` of its variable.
"""

from __future__ import annotations

import functools
import hashlib
import os
import re
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal, get_args, get_origin
from urllib.parse import urlsplit

import numpy as np
from pydantic import BaseModel, Field, StringConstraints, field_validator, model_validator

from hydromodpy.call import LOCKFILE_NAME, Call, OutOfBounds, require_host, require_path
from hydromodpy.errors import ConfigError, DataError
from hydromodpy.events import warn
from hydromodpy.io import file_lock, sha256_file, sha256_value
from hydromodpy.options import Options, classes_of, dev, entry_annotation, expert, rises, user
from hydromodpy.terrain.dem import Raster
from hydromodpy.units import Length, kind_of, to_si

from . import cache, http
from .lock import (
    USER_FILE_SOURCE,
    LockedInputs,
    key_of,
    locked_of,
    reject_frozen,
)
from .masks import read_mask

Kind = Literal["points", "fields", "features", "files"]
Period = Literal["required", "optional", "refused"]


@dataclass(frozen=True)
class Request:
    """Where and when a source is asked. Box and mask in the CRS of the project.

    Parameters
    ----------
    variable : str
        Kind of data asked.
    folder : Path
        Folder `downloads/<variable>` under the data root, the cache of this variable.
    bbox : tuple[float, float, float, float] | None, optional
        Box (xmin, ymin, xmax, ymax) in the CRS of the project, None without extent.
    crs : str | None, optional
        CRS of the project, None when unknown.
    mask : object | None, optional
        Polygon (shapely) of the watershed in the CRS of the project, used for clipping.
    start : datetime | None, optional
        First instant of the run, naive UTC.
    end : datetime | None, optional
        Last instant of the run, included, naive UTC.
    grid : Raster | None, optional
        DEM grid of the domain, to rasterise or resample on.
    """

    variable: str
    folder: Path  # downloads/<variable> under the data root: the cache of this variable
    bbox: tuple[float, float, float, float] | None = None
    crs: str | None = None
    mask: object | None = None  # shapely Polygon of the watershed, for clipping
    start: datetime | None = None  # first instant of the run, naive UTC
    end: datetime | None = None  # last instant of the run, included, naive UTC
    grid: Raster | None = None  # DEM grid of the domain, to rasterise or resample on


@dataclass(frozen=True)
class Record:
    """A series at one point: sample starts, values in `unit`, and where it comes from.

    Parameters
    ----------
    stamps : np.ndarray
        Start of each sample, datetime64[s], naive UTC.
    values : np.ndarray
        Values of the series, float64, in `unit`.
    unit : str
        Unit of the values.
    source : str
        Name of the source that gave the series.
    sha256 : str | None, optional
        SHA-256 digest of the file read, None when not set.
    variable : str | None, optional
        Name of the measured variable.
    station_id : str | None, optional
        Station of the series.
    x : float | None, optional
        X coordinate of the point, in `crs`.
    y : float | None, optional
        Y coordinate of the point, in `crs`.
    crs : str | None, optional
        CRS of the coordinates.
    path : Path | None, optional
        File read, kept for provenance.
    """

    stamps: np.ndarray  # datetime64[s], naive UTC
    values: np.ndarray  # float64
    unit: str
    source: str
    sha256: str | None = None
    variable: str | None = None
    station_id: str | None = None
    x: float | None = None  # in `crs`
    y: float | None = None
    crs: str | None = None
    path: Path | None = None  # the file read, for provenance


@dataclass(frozen=True)
class Provenance:
    """Where one piece of an answer comes from.

    The cache file of a fetched answer is told apart from the request that produced it.

    Parameters
    ----------
    source : str
        Key of `SOURCES`.
    origin : str
        URL or API call that produced the data when it was fetched, else the file read.
    read_at : datetime
        Instant the bytes were read, naive UTC.
    sha256 : str
        SHA-256 digest of these bytes, computed at read time.
    path : Path | None, optional
        File the bytes were read from, None for an answer held in memory.
    license : str | None, optional
        Licence of the source or written beside a url, None for a file of the user.
    """

    source: str
    origin: str
    read_at: datetime
    sha256: str
    path: Path | None = None
    license: str | None = None


@dataclass(frozen=True)
class Loaded:
    """What one variable loaded: series, rasters, gridded fields, features, files.

    Parameters
    ----------
    variable : str
        Kind of data.
    records : tuple[Record, ...], optional
        Time series at points.
    rasters : tuple[Raster, ...], optional
        Rasters read.
    fields : tuple, optional
        Gridded series as xarray Datasets, in internal units.
    features : object | None, optional
        GeoDataFrame such as a network, geology, lakes or crossings, None when there is none.
    files : tuple[Path, ...], optional
        Every file read, for provenance and the lockfile.
    dropped : tuple[str, ...], optional
        Stations left out, each as "<station>: why".
    warnings : tuple[str, ...], optional
        Messages to report to the user.
    provenance : tuple[Provenance, ...], optional
        Origin of the data, one entry per file.
    """

    variable: str
    records: tuple[Record, ...] = ()
    rasters: tuple[Raster, ...] = ()
    fields: tuple = ()  # xarray Datasets of gridded series, internal units
    features: object | None = None  # a GeoDataFrame (network, geology, lakes, crossings)
    files: tuple[Path, ...] = ()  # every file read, for provenance and the lockfile
    dropped: tuple[str, ...] = ()  # "<station>: why", stations left out
    warnings: tuple[str, ...] = ()
    provenance: tuple[Provenance, ...] = ()  # where the data comes from, one entry per file

    @property
    def paths(self) -> tuple[Path, ...]:
        """Every file behind the answer, once: the ones of `files`, then the one of each series."""
        named = [*self.files, *(r.path for r in self.records if r.path is not None)]
        return tuple(dict.fromkeys(Path(path) for path in named))


# -- the wrapper ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Plan:
    """Declaration of one source, as given to `source`.

    Parameters
    ----------
    variable : str
        Kind of data.
    name : str
        Name of the source.
    hosts : tuple[str, ...] | Callable[[Any], tuple[str, ...]]
        Hosts contacted, or a function of the spec that gives them.
    license : str | None
        SPDX token of the fetched data, None when not stated.
    need : Period
        Whether a period is required, optional or refused.
    kind : Kind
        Shape of the answer, which decides how the cache is used.
    names : tuple[str, ...]
        Variable names a gridded source produces.
    selectors : tuple[str, ...]
        Ways the source selects, "extent" or "stations".
    service : str, optional
        Key of the service in `[data.network.addresses]`, empty for none.
    """

    variable: str
    name: str
    hosts: tuple[str, ...] | Callable[[Any], tuple[str, ...]]
    license: str | None
    need: Period
    kind: Kind
    names: tuple[str, ...]
    selectors: tuple[str, ...]
    service: str = ""


def _declared(spec: Any, name: str) -> Any:
    """The value of an optional field of a spec: None when it is None or declares no such field.

    Parameters
    ----------
    spec : Any
        Options of a source entry. Set in `data.source.source.wrap.run`.
    name : str
        Field name.

    Returns
    -------
    Any
        Value of the field, None when the spec does not declare it.
    """
    if not isinstance(spec, BaseModel) or name not in type(spec).model_fields:
        return None
    return getattr(spec, name)


def _refuse_bounds(check: Callable[..., None], *args: Any) -> None:
    """Run a bounds check and turn its failure into a configuration refusal.

    Parameters
    ----------
    check : Callable[..., None]
        Check function, such as `call.require_path` or `call.require_host`.
    *args : Any
        Arguments of the check.

    Raises
    ------
    ConfigError
        When the check raises OutOfBounds.
    """
    try:
        check(*args)
    except OutOfBounds as error:
        raise ConfigError(str(error), code="E107") from error


def _check_period(name: str, need: Period, request: Request) -> None:
    """Refuse a request whose period does not fit the source.

    Parameters
    ----------
    name : str
        Name of the source.
    need : Period
        Whether a period is required, optional or refused.
    request : Request
        Request with its `start` and `end`. Set in `data.source.source.wrap.run`.

    Raises
    ------
    DataError
        When a period is given and refused, or required and missing.
    """
    if need == "refused" and request.start is not None:
        raise DataError(
            f"source {name!r} has no time axis to cut, and the request carries the period "
            f"{request.start:%Y-%m-%d}..{request.end:%Y-%m-%d}. Drop the dates for this source",
            code="E208",
        )
    if need == "required" and (request.start is None or request.end is None):
        raise DataError(
            f"source {name!r} needs a period and the request carries none. "
            "Give start and end, or a run window",
            code="E207",
        )


def _check_selectors(name: str, declared: tuple[str, ...], spec: Any, request: Request) -> None:
    """A request selects by what the source declares, and by exactly one of them.

    Parameters
    ----------
    name : str
        Name of the source.
    declared : tuple[str, ...]
        Selectors of the source, "extent" or "stations". Empty means no check.
    spec : Any
        Source entry, which may name stations. Set in `data.source.source.wrap.run`.
    request : Request
        Request, which may carry a box. Set in `data.source.source.wrap.run`.

    Raises
    ------
    DataError
        When the request selects nothing, by two selectors or by one the source does not declare.
    """
    if not declared:
        return
    asked = [
        label
        for label, on in (
            ("extent", request.bbox),
            ("stations", _declared(spec, "stations")),
        )
        if on
    ]
    if not asked:
        raise DataError(
            f"a request to {name!r} selects nothing: it carries neither an extent nor a station id "
            f"and the source selects by {list(declared)}. Give one of them",
            code="E207",
        )
    if len(asked) > 1:
        raise DataError(
            f"a request to {name!r} carries {asked} at once, and no source intersects them. Ask twice, or ask for one",
            code="E208",
        )
    if asked[0] not in declared:
        raise DataError(
            f"source {name!r} does not select by {asked}, it declares {list(declared)}. Asking anyway would ignore the argument",
            code="E208",
        )


def _resolved(spec: Any, plan: _Plan, call: Call) -> Any:
    """The spec with every input path it declares made absolute and checked against the roots.

    Parameters
    ----------
    spec : Any
        Source entry, or None. Set in `data.source.source.wrap.run`.
    plan : _Plan
        Declaration of the source, from `data.source.source`.
    call : Call
        Run context that gives the roots and the bounds.

    Returns
    -------
    Any
        Copy of the spec with absolute input paths, the spec itself when it names none.
    """
    if spec is None:
        return None
    update = {}
    for key in INPUT_PATHS:
        given = _declared(spec, key)
        if given is not None:
            path = input_path(given, plan.variable, call)
            _refuse_bounds(require_path, call.bounds, path, f"{plan.variable}_{plan.name}")
            update[key] = path
    return spec.model_copy(update=update) if update else spec


def over_mask(request: Request, given: Path, call: Call) -> Request:
    """Ask a request over a mask file.

    The request takes the polygon of the file and its box, in its CRS or in that of the mask.

    Parameters
    ----------
    request : Request
        Request to narrow. Set in `data.source.source.wrap.run` or `pipeline.data._request_of`.
    given : Path
        Mask file, from the `mask` key of a section or a source entry. From `data.source._declared`
        or set in `pipeline.data._request_of`.
    call : Call
        Run context that gives the roots and the bounds.

    Returns
    -------
    Request
        Copy of the request with `mask`, `bbox` and `crs` set.
    """
    path = input_path(given, request.variable, call)
    _refuse_bounds(require_path, call.bounds, path, f"the mask of {request.variable}")
    shape, crs = read_mask(path)
    if request.crs is not None and str(request.crs) != crs:
        import geopandas as gpd

        shape = gpd.GeoSeries([shape], crs=crs).to_crs(request.crs).iloc[0]
    box = tuple(float(v) for v in shape.bounds)
    return replace(request, mask=shape, bbox=box, crs=request.crs or crs)


def _hosts(plan: _Plan, spec: Any, call: Call) -> tuple[str, ...]:
    """The hosts a source declares: the one of its service in [data.network.addresses], or its own.

    Parameters
    ----------
    plan : _Plan
        Declaration of the source, from `data.source.source`.
    spec : Any
        Source entry. Set in `data.source._points` or `data.source.source.wrap.run`.
    call : Call
        Run context, which holds the addresses of the services.

    Returns
    -------
    tuple[str, ...]
        Host names the source will contact.
    """
    if plan.service:
        address = getattr(http.network_of(call).addresses, plan.service)
        return (urlsplit(address).hostname or "",)
    return plan.hosts(spec) if callable(plan.hosts) else plan.hosts


def _run(fn: Callable, plan: _Plan, spec: Any, request: Request, call: Call) -> Loaded:
    """Call the source function once, after the check of the hosts it declared.

    Parameters
    ----------
    fn : Callable
        Source function.
    plan : _Plan
        Declaration of the source, from `data.source.source`.
    spec : Any
        Source entry with resolved paths. Set in `data.source._points` or
        `data.source.source.wrap.run`.
    request : Request
        Request given to the function. Set in `data.source.source.wrap.run`.
    call : Call
        Run context, whose bounds allow the hosts.

    Returns
    -------
    Loaded
        Answer of the source function.
    """
    for host in _hosts(plan, spec, call):
        _refuse_bounds(require_host, call.bounds, host, f"asking {plan.variable}_{plan.name}")
    return fn(spec, request, call)


def _request_origin(plan: _Plan, spec: Any, request: Request) -> str:
    """The call a source answered, as the `origin` of a fetched answer: source, selectors, window.

    Parameters
    ----------
    plan : _Plan
        Declaration of the source, from `data.source.source`.
    spec : Any
        Source entry. Set in `data.source.source.wrap.run`.
    request : Request
        Request answered. Set in `data.source.source.wrap.run`.

    Returns
    -------
    str
        One line with the source key, the stations, the box and the period.
    """
    asked = [f"{plan.variable}_{plan.name}"]
    named = _declared(spec, "stations")
    if named:
        asked.append(f"stations={list(named)}")
    if request.bbox is not None:
        asked.append("box=" + ",".join(f"{v:g}" for v in request.bbox))
    if request.start is not None:
        asked.append(f"{request.start:%Y-%m-%d}..{request.end:%Y-%m-%d}")
    return " ".join(asked)


def _record_digest(rec: Record) -> str:
    """The checksum of a series held in memory: the bytes of its stamps, values and unit.

    Parameters
    ----------
    rec : Record
        Series held in memory. Set in `data.source._provenance`.

    Returns
    -------
    str
        SHA-256 digest of its stamps, values and unit, in hexadecimal.
    """
    digest = hashlib.sha256()
    digest.update(np.ascontiguousarray(rec.stamps).tobytes())
    digest.update(np.ascontiguousarray(rec.values).tobytes())
    digest.update(str(rec.unit).encode())
    return digest.hexdigest()


def _carries_data(loaded: Loaded) -> bool:
    """Whether an answer holds anything a caller can read.

    Parameters
    ----------
    loaded : Loaded
        Answer of a source. Set in `data.source.source.wrap.run`.

    Returns
    -------
    bool
        True when it holds records, rasters, fields, features or files.
    """
    return bool(
        loaded.records
        or loaded.rasters
        or loaded.fields
        or loaded.files
        or loaded.features is not None
    )


def _provenance(
    plan: _Plan, spec: Any, request: Request, loaded: Loaded, read_at: datetime, fetched: set[Path]
) -> tuple[Provenance, ...]:
    """One entry per file behind the answer, hashed as the bytes are read.

    A fetched file names the request as its `origin` and the cache file as its `path`; a
    file that was already there, a user file or a cache hit, is its own `origin`. An answer
    held only in memory gets one entry per record, digested from its arrays.

    Parameters
    ----------
    plan : _Plan
        Declaration of the source, from `data.source.source`.
    spec : Any
        Source entry. Set in `data.source.source.wrap.run`.
    request : Request
        Request answered. Set in `data.source.source.wrap.run`.
    loaded : Loaded
        Answer of the source. Set in `data.source.source.wrap.run`.
    read_at : datetime
        Instant of the read, naive UTC. Set in `data.source.source.wrap.run`.
    fetched : set[Path]
        Cache files written by this call. Set in `data.source.source.wrap.run`.

    Returns
    -------
    tuple[Provenance, ...]
        One entry per file read, else one per record.

    Raises
    ------
    DataError
        When the answer carries data but names no file.
    """
    key = f"{plan.variable}_{plan.name}"
    url = _declared(spec, "url")
    origin_fetched = _request_origin(plan, spec, request)
    terms = _declared(spec, "license") or plan.license
    out: list[Provenance] = []
    for path in loaded.paths:
        if url is not None:
            origin = str(url)  # the download request
        elif path.resolve() in fetched:
            origin = origin_fetched  # the API call this answer came from
        else:
            origin = str(path)  # a file read: a user file or a cache hit
        out.append(Provenance(key, origin, read_at, sha256_file(path), path, terms))
    if not out:
        for rec in loaded.records:
            origin = origin_fetched if (url is not None or plan.name != "file") else key
            out.append(Provenance(key, origin, read_at, _record_digest(rec), None, terms))
    if not out and _carries_data(loaded):
        raise DataError(
            f"source {key!r} returned data but named no file it read. "
            "Set `files` on the Loaded, or a `path` on its records",
            code="E209",
        )
    return tuple(out)


def _current_row(row: cache.Row | None, locked: LockedInputs | None, key: str) -> cache.Row | None:
    """A cache row whose file still holds the bytes its sidecar pinned, else None.

    A stale row leaves the cache; in a frozen run it is a refusal instead.

    Parameters
    ----------
    row : cache.Row | None
        Cache row found, or None.
    locked : LockedInputs | None
        Lockfile of a frozen run, from `data.lock.locked_of`.
    key : str
        Text `variable/source/station`, from `data.lock.key_of`.

    Returns
    -------
    cache.Row | None
        The row, None when there is none or its file changed.
    """
    if row is not None and cache.is_stale(row):
        if locked is not None:
            reject_frozen(
                locked,
                f"detected a SHA-256 mismatch for {key}: {row.path} changed after "
                "hydromodpy.lock pinned it. Restore the file",
            )
        cache.forget(row)
        return None
    return row


def _sealed_record(rec: Record, path: Path) -> Record:
    """A chronicle just written to the cache: its record names the file and its digest.

    Parameters
    ----------
    rec : Record
        Series of a station. Set in `data.source._points`.
    path : Path
        Cache file it was written to, from `data.source._persist_station`.

    Returns
    -------
    Record
        Copy of the record with the path and the digest of the file.
    """
    return replace(rec, path=path, sha256=sha256_file(path))


def _check_user_file(locked: LockedInputs | None, variable: str, path: Path) -> None:
    """A user file the lockfile pins with the same bytes, or a refusal.

    Parameters
    ----------
    locked : LockedInputs | None
        Lockfile of a frozen run, None does nothing. From `data.lock.locked_of`.
    variable : str
        Kind of data that reads the file.
    path : Path
        File of the user. Set in `data.source._seal_files`.
    """
    if locked is None:
        return
    resolved = path.resolve()
    for item in locked.inputs:
        if (
            item.source == USER_FILE_SOURCE
            and item.variable == variable
            and (locked.project_root / item.path).resolve() == resolved
        ):
            if sha256_file(resolved) != item.sha256:
                reject_frozen(
                    locked,
                    f"forbids a user file whose SHA-256 does not match hydromodpy.lock: "
                    f"{variable}/file/{resolved}. Restore it or write the lockfile again",
                )
            return
    if locked.path.name == LOCKFILE_NAME:
        remedy = "Pin it with `hmp lock`."
    else:  # the pins of a replay come from the inputs of the run it plays
        remedy = (
            f"{locked.path} does not list it, so this run cannot be replayed frozen. "
            "Run its configuration again: the new run records every file it reads."
        )
    reject_frozen(
        locked,
        f"forbids a user file absent from {locked.path.name}: {variable}/file/{resolved}. {remedy}",
    )


def _seal_files(
    plan: _Plan, loaded: Loaded, request: Request, call: Call, locked: LockedInputs | None
) -> set[Path]:
    """Describe each new cache file by a sidecar and check each file read against the lock.

    Returns the files this call wrote to the cache, the ones a fetched answer came from.

    Parameters
    ----------
    plan : _Plan
        Declaration of the source, from `data.source.source`.
    loaded : Loaded
        Answer whose files are checked. Set in `data.source.source.wrap.run`.
    request : Request
        Request, whose folder is the cache of the variable. Set in `data.source.source.wrap.run`.
    call : Call
        Run context that gives the data root.
    locked : LockedInputs | None
        Lockfile of a frozen run, from `data.lock.locked_of`.

    Returns
    -------
    set[Path]
        Files this call wrote to the cache.
    """
    index = cache.scan(call.data_root)
    known = {r.path: r for r in index.rows}
    folder = request.folder.resolve()
    fetched: set[Path] = set()
    for path in map(Path, loaded.files):
        resolved = path.resolve()
        if resolved in known:
            cache.check_bytes(locked, index, known[resolved])
            continue
        if plan.name != "file" and resolved.parent == folder and resolved.is_file():
            cache.record(
                call.data_root,
                resolved,
                variable=plan.variable,
                source=plan.name,
                license=plan.license,
                fetched_at=datetime.now(UTC),
                locked=locked,
            )
            fetched.add(resolved)
        else:
            _check_user_file(locked, plan.variable, resolved)
    return fetched


@contextmanager
def _one_at_a_time(
    plan: _Plan, spec: Any, request: Request, call: Call, *, frozen: bool
) -> Iterator[None]:
    """Let one process ask a server for a thing, the ones that want the same then find it cached.

    The cases of a campaign often want the same grid or the same station at the same time. A frozen
    call downloads nothing, and a cache that is read only holds what it holds: neither waits.

    Parameters
    ----------
    plan : _Plan
        Declaration of the source, from `data.source.source`.
    spec : Any
        Source entry, part of the lock name. Set in `data.source.source.wrap.run`.
    request : Request
        Request, whose folder holds the lock file. Set in `data.source.source.wrap.run`.
    call : Call
        Run context that gives the waiting time.
    frozen : bool
        True for a frozen run, which takes no lock. Set in `data.source.source.wrap.run`.
    """
    folder = request.folder
    online = plan.service or plan.hosts
    if not online or frozen or (folder.is_dir() and not os.access(folder, os.W_OK)):
        yield
        return
    asked = [plan.name, repr(spec), request.bbox, str(request.start), str(request.end)]
    wait = http.network_of(call).shared_download_wait
    with file_lock(folder / f".{sha256_value(asked)[:16]}.lock", timeout_s=wait):
        yield


def source(
    variable: str,
    name: str,
    *,
    hosts: tuple[str, ...] | Callable[[Any], tuple[str, ...]] | None = None,
    license: str | None = None,
    period: Period = "optional",
    kind: Kind = "files",
    names: tuple[str, ...] | None = None,
    selectors: tuple[str, ...] = (),
    service: str = "",
) -> Callable[[Callable[[Any, Request, Call], Loaded]], Callable[[Any, Request, Call], Loaded]]:
    """Wrap `fn(spec, request, call) -> Loaded` with the checks, the cache and the lockfile.

    `hosts` are the hosts the source contacts, a function of the spec when they depend on
    it; a source of a service names instead `service`, its key in [data.network.addresses].
    A source that names neither is guarded by the HTTP client on each request. `license`
    is the SPDX token written to the sidecars of what the source fetches.

    Parameters
    ----------
    variable : str
        Kind of data.
    name : str
        Name of the source.
    hosts : tuple[str, ...] | Callable[[Any], tuple[str, ...]] | None, optional
        Hosts the source contacts, or a function of the spec, None when it declares none.
    license : str | None, optional
        SPDX token written to the sidecars of what the source fetches.
    period : Period, optional
        Whether a period is required, optional or refused.
    kind : Kind, optional
        Shape of the answer, "fields" and "points" go through the cache.
    names : tuple[str, ...] | None, optional
        Variable names a gridded source produces, the variable itself when None.
    selectors : tuple[str, ...], optional
        Ways the source selects, "extent" or "stations".
    service : str, optional
        Key of the service in `[data.network.addresses]`, instead of `hosts`.

    Returns
    -------
    Callable[[Callable[[Any, Request, Call], Loaded]], Callable[[Any, Request, Call], Loaded]]
        Decorator that wraps a source function.
    """
    plan = _Plan(
        variable,
        name,
        hosts or (),
        license,
        period,
        kind,
        names or (variable,),
        selectors,
        service,
    )

    def wrap(fn: Callable[[Any, Request, Call], Loaded]) -> Callable[[Any, Request, Call], Loaded]:
        """Wrap one source function with the checks, the cache and the provenance.

        Parameters
        ----------
        fn : Callable[[Any, Request, Call], Loaded]
            Source function `fn(spec, request, call)`.

        Returns
        -------
        Callable[[Any, Request, Call], Loaded]
            Wrapped function with the same signature.
        """

        @functools.wraps(fn)
        def run(spec: Any, request: Request, call: Call) -> Loaded:
            """Answer one request with the wrapped source.

            Parameters
            ----------
            spec : Any
                Source entry.
            request : Request
                Variable, cache folder, box, CRS, mask and period asked.
            call : Call
                Bounds, lock, data root and stop flag of the run.

            Returns
            -------
            Loaded
                Answer of the source with its provenance.
            """
            _check_period(name, period, request)
            spec = _resolved(spec, plan, call)
            mask = _declared(spec, "mask")
            # a service asked for named stations takes no box, it reads them wherever they lie
            by_name = "stations" in selectors and _declared(spec, "stations")
            if mask is not None and not by_name:
                request = over_mask(request, mask, call)
            _check_selectors(name, selectors, spec, request)
            locked = locked_of(call)
            entered = time.time_ns()
            read_at = datetime.now(UTC).replace(tzinfo=None)
            with _one_at_a_time(plan, spec, request, call, frozen=locked is not None):
                if (
                    kind == "fields"
                    and request.bbox is not None
                    and _declared(spec, "path") is None
                ):
                    loaded, fetched = _fields(fn, plan, spec, request, call, locked, entered)
                elif kind == "points" and _declared(spec, "path") is None:
                    loaded, fetched = _points(fn, plan, spec, request, call, locked)
                else:
                    loaded = _run(fn, plan, spec, request, call)
                    fetched = _seal_files(plan, loaded, request, call, locked)
            for note in loaded.warnings:
                warn(note)
            return replace(
                loaded, provenance=_provenance(plan, spec, request, loaded, read_at, fetched)
            )

        return run

    return wrap


# -- the grid branch: find in the cache, else fetch and seal ----------------------------------------


def _fields(
    fn, plan: _Plan, spec: Any, request: Request, call: Call, locked, entered: int
) -> tuple[Loaded, set[Path]]:
    """Answer a grid from the cache by box and period, else fetch it and seal the grid.

    Parameters
    ----------
    fn : Callable
        Source function.
    plan : _Plan
        Declaration of the source, from `data.source.source`.
    spec : Any
        Source entry with resolved paths. Set in `data.source.source.wrap.run`.
    request : Request
        Request with a box. Set in `data.source.source.wrap.run`.
    call : Call
        Run context that gives the data root.
    locked : LockedInputs or None
        Lockfile of a frozen run, from `data.lock.locked_of`.
    entered : int
        Time the call started, in ns since the epoch. Set in `data.source.source.wrap.run`.

    Returns
    -------
    loaded : Loaded
        Grids from the cache, else fetched and written to it.
    fetched : set[Path]
        Cache files written by this call, empty on a cache hit.

    Raises
    ------
    DataError
        When a cached grid or a fetched one has no CRS, or a grid has an undeclared name.
    """
    import xarray as xr

    root = call.data_root
    key = key_of(plan.variable, plan.name, None)
    rows: list[cache.Row] | None = []
    if not _declared(spec, "refresh"):
        index = cache.scan(root)
        for var in plan.names:
            row = cache.find(
                index,
                var,
                plan.name,
                bbox=request.bbox,
                start=request.start,
                end=request.end,
                locked=locked,
            )
            row = _current_row(row, locked, key)
            if row is None:
                rows = None
                break
            rows.append(row)
    else:
        rows = None
        reject_frozen(
            locked,
            f"forbids a download: {key} is asked for with refresh, which the cache cannot "
            "answer. Drop refresh",
        )
    if rows:
        fields = []
        for row in rows:
            if not row.crs:
                raise DataError(
                    f"cached field {row.variable!r} of {plan.name!r} has no CRS in its sidecar. "
                    "Remove the file so it is fetched again",
                    code="E203",
                )
            fields.append(xr.open_dataset(row.path))
        return (
            Loaded(variable=plan.variable, fields=tuple(fields), files=tuple(r.path for r in rows)),
            set(),
        )
    reject_frozen(locked, f"forbids a download: {key} is not in the data cache")
    loaded = _run(fn, plan, spec, request, call)
    request.folder.mkdir(parents=True, exist_ok=True)
    files = []
    for ds in loaded.fields:
        var = next((v for v in plan.names if v in ds.data_vars), None)
        if var is None:
            raise DataError(
                f"source {plan.name!r} produced {sorted(ds.data_vars)}, which its declaration "
                f"{list(plan.names)} does not name. Fix the source or its declared names",
                code="E209",
            )
        crs = ds.attrs.get("crs") or request.crs
        if not crs:
            raise DataError(
                f"source {plan.name!r} answered {var!r} with no CRS. Set the crs attribute of the Dataset",
                code="E209",
            )
        start, end = request.start, request.end
        if "time" in ds.coords and (start is None or end is None):
            times = ds["time"].values
            start = start or times.min().astype("datetime64[s]").item()
            end = end or times.max().astype("datetime64[s]").item()
        path = request.folder / cache.grid_name(var, plan.name, request.bbox, start, end)
        data = ds.copy(deep=False)
        data[var].attrs["units"] = ds[var].attrs.get("units")
        data.attrs["crs"] = str(crs)
        part = path.with_name(f".{path.name}.{os.getpid()}.part")
        try:
            data.to_netcdf(part)
            part.replace(path)
        finally:
            part.unlink(missing_ok=True)
        row = cache.record(
            root,
            path,
            variable=var,
            source=plan.name,
            bbox=request.bbox,
            crs=crs,
            date_start=start,
            date_end=end,
            frequency=ds.attrs.get("frequency"),
            unit=ds[var].attrs.get("units"),
            source_unit=ds[var].attrs.get("source_unit"),
            license=plan.license,
            fetched_at=datetime.now(UTC),
            locked=locked,
        )
        cache.subsume(root, row, since_ns=entered)
        files.append(path)
    return replace(loaded, files=(*loaded.files, *files)), set(files)


# -- the station branch: the cache where it covers the window, the source for the gaps ------------


def _write_csv(path: Path, text_of: Callable[[Any], None]) -> None:
    """Write a CSV file through a part file.

    Parameters
    ----------
    path : Path
        Final file. Set in `data.source._persist_station` or `data.source._upsert_location`.
    text_of : Callable[[Any], None]
        Function that writes the content to the path it is given.
    """
    part = path.with_name(f".{path.name}.{os.getpid()}.part")
    try:
        text_of(part)
        part.replace(path)
    finally:
        part.unlink(missing_ok=True)


def _read_chronicle(row: cache.Row, plan: _Plan, request: Request) -> Record | None:
    """The record of a cached chronicle, with its location from the shared LOC file.

    Parameters
    ----------
    row : cache.Row
        Cache row of the chronicle. Set in `data.source._points`.
    plan : _Plan
        Declaration of the source, from `data.source.source`.
    request : Request
        Request, whose folder holds the location file. Set in `data.source.source.wrap.run`.

    Returns
    -------
    Record | None
        Series with its location, None when the file holds no sample.
    """
    import pandas as pd

    table = pd.read_csv(row.path)
    if table.empty:
        return None
    x = y = crs = None
    loc = request.folder / cache.loc_name(plan.variable, plan.name)
    if loc.is_file():
        hit = pd.read_csv(loc)
        hit = hit[hit["id"].astype(str) == str(row.station_id)]
        if not hit.empty:
            x, y, crs = (
                float(hit.iloc[0]["x"]),
                float(hit.iloc[0]["y"]),
                str(hit.iloc[0].get("crs", "EPSG:4326")),
            )
    return Record(
        stamps=np.asarray(pd.to_datetime(table["datetime"]).to_numpy()).astype("datetime64[s]"),
        values=table["value"].to_numpy(dtype=float),
        unit=row.unit or "",
        source=plan.name,
        sha256=row.sha256,
        variable=plan.variable,
        station_id=row.station_id,
        x=x,
        y=y,
        crs=crs,
        path=row.path,
    )


def _merge(base: Record, *others: Record) -> Record:
    """Stack the records of one station on their time axis, unique stamps, first value.

    Parameters
    ----------
    base : Record
        Series whose values win on a shared stamp.
    *others : Record
        Other series of the same station, the first one wins among them.

    Returns
    -------
    Record
        Series on sorted unique stamps, with no path.
    """
    stamps = np.concatenate([base.stamps, *(o.stamps for o in others)])
    values = np.concatenate([base.values, *(o.values for o in others)])
    stamps, first = np.unique(stamps, return_index=True)
    first_other = next((o for o in others if o.x is not None), None)
    where = base if base.x is not None or first_other is None else first_other
    return replace(
        base, stamps=stamps, values=values[first], x=where.x, y=where.y, crs=where.crs, path=None
    )


def _frequency(stamps: np.ndarray) -> str:
    """The step of a chronicle as its file name writes it: H, D, M or Y (D for one sample).

    Parameters
    ----------
    stamps : np.ndarray
        Sample stamps, datetime64. From `Record.stamps`.

    Returns
    -------
    str
        Letter H, D, M or Y from the median step, D for one sample.
    """
    if stamps.size < 2:
        return "D"
    step = float(np.median(np.diff(stamps)).astype("timedelta64[s]").astype(float))
    for days, letter in ((1 / 24, "H"), (1, "D"), (30, "M"), (365, "Y")):
        if step <= days * 86400 * 1.1:
            return letter
    return "Y"


def _site_station(station_id: str, site_id: str) -> bool:
    """Whether `station_id` is a station of the Hub'Eau site `site_id` (8 chars + 2 digits).

    Parameters
    ----------
    station_id : str
        Station code. Set in `data.source._points`.
    site_id : str
        Hub'Eau site code. Set in `data.source._points`.

    Returns
    -------
    bool
        True when the station has 10 characters that start with the 8 of the site.
    """
    return (
        len(site_id) == 8
        and site_id.isalnum()
        and len(station_id) == 10
        and station_id.startswith(site_id)
        and station_id[8:].isdigit()
    )


def _persist_station(
    plan: _Plan,
    rec: Record,
    window: tuple[datetime, datetime],
    request: Request,
    call: Call,
    locked,
    product: str | None,
) -> Path:
    """Write the chronicle of one station to the cache and return its path.

    Parameters
    ----------
    plan : _Plan
        Declaration of the source, from `data.source.source`.
    rec : Record
        Series of one station, not empty. Set in `data.source._points`.
    window : tuple[datetime, datetime]
        First and last instant asked from the source. Set in `data.source._points`.
    request : Request
        Request, whose folder is the cache of the variable. Set in `data.source.source.wrap.run`.
    call : Call
        Run context that gives the data root.
    locked : LockedInputs or None
        Lockfile of a frozen run, from `data.lock.locked_of`.
    product : str | None
        Product asked from the source, None when there is none. From `data.source._declared`.

    Returns
    -------
    Path
        Cache file of the chronicle.
    """
    import pandas as pd

    folder = request.folder
    folder.mkdir(parents=True, exist_ok=True)
    first = pd.Timestamp(rec.stamps.min()).to_pydatetime()
    last = pd.Timestamp(rec.stamps.max()).to_pydatetime()
    stem = cache.chronicle_stem(plan.variable, plan.name, str(rec.station_id))
    freq = _frequency(rec.stamps)
    path = folder / cache.chronicle_name(stem, first, last, freq)
    asked = (min(first, window[0]), max(last, window[1]))
    with cache.chronicle(folder, stem) as rows:
        for old in rows:
            if old.station_id == rec.station_id and old.source == plan.name:
                cache.forget(old, delete_file=True)
        frame = pd.DataFrame({"datetime": rec.stamps, "value": rec.values})
        _write_csv(path, lambda part: frame.to_csv(part, index=False))
        cache.record(
            call.data_root,
            path,
            variable=plan.variable,
            source=plan.name,
            station_id=rec.station_id,
            product=product,
            bbox=None if rec.x is None else (rec.x, rec.y, rec.x, rec.y),
            crs=rec.crs,
            date_start=first,
            date_end=last,
            asked_window=asked,
            frequency=freq,
            unit=rec.unit,
            license=plan.license,
            fetched_at=datetime.now(UTC),
            locked=locked,
        )
    if rec.x is not None:
        _upsert_location(folder, plan, rec)
    return path


def _upsert_location(folder: Path, plan: _Plan, rec: Record) -> None:
    """Add or update a station in the location file of the cache.

    Parameters
    ----------
    folder : Path
        Cache folder of the variable. Set in `data.source.source.wrap.run`.
    plan : _Plan
        Declaration of the source, from `data.source.source`.
    rec : Record
        Series with its station id and coordinates. Set in `data.source._points`.
    """
    import pandas as pd

    path = folder / cache.loc_name(plan.variable, plan.name)
    with cache.chronicle(folder, path.stem):
        known = (
            {str(r["id"]): r for r in pd.read_csv(path).to_dict("records")}
            if path.is_file()
            else {}
        )
        known[str(rec.station_id)] = {"id": rec.station_id, "x": rec.x, "y": rec.y, "crs": rec.crs}
        frame = pd.DataFrame(list(known.values()))
        _write_csv(path, lambda part: frame.to_csv(part, index=False))


def _points(
    fn, plan: _Plan, spec: Any, request: Request, call: Call, locked
) -> tuple[Loaded, set[Path]]:
    """Answer station by station: the cache where it covers the window, the source for the gaps.

    Parameters
    ----------
    fn : Callable
        Source function.
    plan : _Plan
        Declaration of the source, from `data.source.source`.
    spec : Any
        Source entry with resolved paths. Set in `data.source.source.wrap.run`.
    request : Request
        Request with its period and box. Set in `data.source.source.wrap.run`.
    call : Call
        Run context that gives the data root.
    locked : LockedInputs or None
        Lockfile of a frozen run, from `data.lock.locked_of`.

    Returns
    -------
    loaded : Loaded
        Series of the stations.
    persisted : set[Path]
        Cache files written by this call.
    """
    import pandas as pd

    named = list(_declared(spec, "stations") or [])
    product = _declared(spec, "product")
    window = (request.start, request.end) if request.start and request.end else None
    cached = bool(named) and not _declared(spec, "refresh") and window is not None
    persisted: set[Path] = set()
    if not cached:
        if locked is not None:
            reject_frozen(
                locked,
                f"forbids a download: {key_of(plan.variable, plan.name, None)} is asked for by "
                "extent or with refresh, which the cache cannot answer. Name the stations "
                "in stations and drop refresh",
            )
        loaded = _run(fn, plan, spec, request, call)
        if window is not None:
            kept = []
            for rec in loaded.records:
                if rec.stamps.size:
                    path = _persist_station(plan, rec, window, request, call, locked, product)
                    persisted.add(path)
                    kept.append(_sealed_record(rec, path))
                else:
                    kept.append(rec)
            loaded = replace(loaded, records=tuple(kept))
        return loaded, persisted
    index = cache.scan(call.data_root)
    ready: list[Record] = []
    missing: list[str] = []
    asked_again: list[Loaded] = []
    for sid in named:
        have = {r.station_id for r in index.select(plan.variable, plan.name)}
        site = {s for s in have if s and _site_station(s, sid)} if sid not in have else set()
        key = site.pop() if len(site) == 1 else sid
        row = cache.find(
            index, plan.variable, plan.name, station_id=key, product=product, locked=locked
        )
        if row is not None and row.empty:
            asked = row.window()
            if asked is None or (asked[0] <= window[0] and window[1] <= asked[1]):
                continue  # known to answer nothing for this window
            row = None
        row = _current_row(row, locked, key_of(plan.variable, plan.name, sid))
        rec = None if row is None else _read_chronicle(row, plan, request)
        if rec is None:
            missing.append(sid)
            continue
        first = pd.Timestamp(rec.stamps.min()).to_pydatetime()
        last = pd.Timestamp(rec.stamps.max()).to_pydatetime()
        asked = row.window()
        covered = (min(first, asked[0]), max(last, asked[1])) if asked else (first, last)
        gaps = []
        if window[0] < covered[0]:
            gaps.append((window[0], covered[0] - timedelta(days=1)))
        if window[1] > covered[1]:
            gaps.append((covered[1] + timedelta(days=1), window[1]))
        if not gaps:
            ready.append(rec)
            continue
        reject_frozen(
            locked,
            f"forbids a download: {key_of(plan.variable, plan.name, sid)} is cached from "
            f"{covered[0]:%Y-%m-%d} to {covered[1]:%Y-%m-%d} and the run asks for "
            f"{window[0]:%Y-%m-%d} to {window[1]:%Y-%m-%d}",
        )
        parts: list[Record] = []
        for gap in gaps:
            got = _run(
                fn,
                plan,
                spec.model_copy(update={"stations": [sid]}),
                replace(request, start=gap[0], end=gap[1]),
                call,
            )
            asked_again.append(got)
            parts.extend(got.records)
        if parts:
            rec = _merge(rec, *parts)
        grown = (min(covered[0], window[0]), max(covered[1], window[1]))
        path = _persist_station(plan, rec, grown, request, call, locked, product)
        persisted.add(path)
        ready.append(_sealed_record(rec, path))
    fresh: list[Record] = []
    if missing:
        got = _run(fn, plan, spec.model_copy(update={"stations": missing}), request, call)
        asked_again.append(got)
        for rec in got.records:
            if not rec.stamps.size:
                continue
            path = _persist_station(plan, rec, window, request, call, locked, product)
            persisted.add(path)
            fresh.append(_sealed_record(rec, path))
        seen = {r.station_id for r in fresh}
        for sid in missing:
            if sid in seen or any(_site_station(s or "", sid) for s in seen):
                continue
            stem = cache.chronicle_stem(plan.variable, plan.name, sid)
            with cache.chronicle(request.folder, stem):
                cache.record_empty(
                    call.data_root,
                    cache.empty_path_for(request.folder, stem),
                    variable=plan.variable,
                    source=plan.name,
                    station_id=sid,
                    product=product,
                    asked_window=window,
                    license=plan.license,
                    fetched_at=datetime.now(UTC),
                    locked=locked,
                )
    loaded = Loaded(
        variable=plan.variable,
        records=(*ready, *fresh),
        dropped=tuple(note for got in asked_again for note in got.dropped),
        warnings=tuple(note for got in asked_again for note in got.warnings),
    )
    return loaded, persisted


# -- the url source -------------------------------------------------------------------------------------


def _url_hosts(spec: Any) -> tuple[str, ...]:
    """Return the host of the URL of a source entry.

    Parameters
    ----------
    spec : Any
        Source entry with a `url`.

    Returns
    -------
    tuple[str, ...]
        The host in lower case, empty when the URL has none.
    """
    host = urlsplit(spec.url).hostname
    return (host.lower(),) if host else ()


NO_SUFFIX = ".bin"
"""Suffix of a download that neither its address nor the server names."""

PROGRAM_SUFFIXES = ("", ".asp", ".ashx", ".aspx", ".cgi", ".dll", ".exe", ".fcgi", ".jsp", ".php")
"""Suffixes of an address that names a program of the server, `/wcs` or `/mapserv.fcgi`, no file."""

SUFFIX_OF_CONTENT_TYPE = {
    "image/tiff": ".tif",
    "image/geotiff": ".tif",
    "application/geotiff": ".tif",
    "application/netcdf": ".nc",
    "application/x-netcdf": ".nc",
    "application/geo+json": ".geojson",
    "application/gml+xml": ".gml",
    "application/xml": ".gml",
    "text/xml": ".gml",
    "application/json": ".geojson",
    "application/geopackage+sqlite3": ".gpkg",
    "text/csv": ".csv",
}
"""Suffix of a file whose address has none, by the type the server says it has."""


def _suffix_of_answer(got: http.Fetched) -> str | None:
    """Give the suffix of a downloaded file, from what the server said of it.

    A WCS answers from an address such as `https://host/wcs?request=GetCoverage`, which has no
    suffix, and the readers choose how to open a file by its suffix. The name of
    `Content-Disposition` comes first, then `Content-Type`. Of the name, only the suffix is taken.

    Parameters
    ----------
    got : http.Fetched
        File downloaded, with the headers of the answer. From `data.http.download`.

    Returns
    -------
    str | None
        Suffix of a data file, None when the server says nothing of it.
    """
    named = Path(got.filename or "").suffix.lower()
    if named in cache.SIDECAR_DATA_SUFFIXES - {".json"}:
        return named
    said = (got.content_type or "").split(";")[0].strip().lower()
    return SUFFIX_OF_CONTENT_TYPE.get(said)


def _refuse_a_message(got: http.Fetched, url: str, bare: bool) -> None:
    """Refuse an answer that is a page or an error message in place of a file.

    A map service says its errors in XML, in HTML, in JSON or in plain text, with the status of a
    success. GML and GeoJSON are data and pass.

    Parameters
    ----------
    got : http.Fetched
        File downloaded, deleted when it is a message. From `data.http.download`.
    url : str
        Address asked. From `UrlOptions.url`.
    bare : bool
        True when the address names no format, so a plain text can only be a message.

    Raises
    ------
    DataError
        When the answer is a message, with its first words.
    """
    said = (got.content_type or "").split(";")[0].strip().lower()
    if said.endswith(("html", "xml")):
        with got.path.open(encoding="utf-8", errors="replace") as handle:
            root = re.search(r"<([\w.-]+:)?([A-Za-z][\w.-]*)", handle.read(http.HEAD_CHARS))
        name = root[2].lower() if root else "html"
        is_message = said.endswith("html") or "exception" in name or name in ("html", "error")
    elif said.endswith("json") and bare:
        text = got.path.read_text(encoding="utf-8", errors="replace")
        is_message = '"features"' not in text and '"coordinates"' not in text
    else:
        is_message = said == "text/plain" and bare and got.filename is None
    if not is_message:
        return
    words = http.first_words(got.path, said)
    got.path.unlink()
    raise DataError(f"{url} answers with a message ({said}), not with a file: {words}", code="E205")


def fetch_url(variable: str, spec: UrlOptions, request: Request, call: Call) -> Path:
    """Fill the data cache from the URL of `spec` and return the cached file.

    A pinned digest finds its file by name. Without a pin, the cached file is revalidated
    by its ETag or Last-Modified and downloaded again when the server says it changed.
    An address without the suffix of a data file, a WCS for instance, takes the one of the answer.

    Parameters
    ----------
    variable : str
        Kind of data.
    spec : UrlOptions
        URL source entry, with `url`, `sha256` and `license`.
    request : Request
        Request, whose folder is the cache of the variable.
    call : Call
        Run context that gives the lock, the data root and the network settings.

    Returns
    -------
    Path
        Cached file.
    """
    locked = locked_of(call)
    folder = request.folder
    folder.mkdir(parents=True, exist_ok=True)
    parts = urlsplit(spec.url)
    host = (parts.hostname or "unknown").lower().replace(".", "-")[:32]
    suffix = Path(parts.path).suffix.lower()
    digest = spec.sha256.strip().lower() if spec.sha256 else None
    if digest:
        for path in folder.glob(f"{variable}_url_*_{digest[:8]}.*"):
            if (
                path.is_file()
                and not path.name.endswith((".json", ".part", NO_SUFFIX))
                and sha256_file(path) == digest
            ):
                return path
    else:
        index = cache.scan(call.data_root)
        for row in index.select(variable, "url"):
            if (
                row.origin != spec.url
                or not row.path.is_file()
                or row.path.parent != folder.resolve()
            ):
                continue
            if locked is not None:
                key = key_of(variable, "url", None)
                pinned = locked.row(variable, "url", None, cache.relative(index, row.path))
                if pinned is None:
                    reject_frozen(
                        locked,
                        f"forbids data cache rows absent from hydromodpy.lock: {key}. "
                        "Pin it with `hmp lock`",
                    )
                if pinned.sha256 != row.sha256:
                    reject_frozen(
                        locked,
                        f"detected a SHA-256 mismatch for {key}. Restore the file or write the lockfile again",
                    )
                return row.path
            try:
                seen = http.resolve(call, spec.url)
            except (DataError, ConfigError):
                continue
            same = (seen.etag and row.etag and seen.etag == row.etag) or (
                seen.last_modified and row.last_modified and seen.last_modified == row.last_modified
            )
            if same or not (seen.etag or seen.last_modified):
                return row.path
    reject_frozen(
        locked, f"forbids a download: {key_of(variable, 'url', None)} is not cached ({spec.url})"
    )
    token = digest[:8] if digest else hashlib.sha256(spec.url.encode()).hexdigest()[:8]
    dest = (
        folder
        / f"{variable}_url_{host}_{token}{NO_SUFFIX if suffix in PROGRAM_SUFFIXES else suffix}"
    )
    got = http.download(call, spec.url, dest, digest)
    bare = suffix in PROGRAM_SUFFIXES
    _refuse_a_message(got, spec.url, bare)
    if bare and (found := _suffix_of_answer(got)) is not None:
        dest = dest.replace(dest.with_suffix(found))
    cache.record(
        call.data_root,
        dest,
        variable=variable,
        source="url",
        origin=spec.url,
        etag=got.etag,
        last_modified=got.last_modified,
        license=spec.license,
        state="raw",
        fetched_at=datetime.now(UTC),
        locked=locked,
    )
    return dest


def url_source(variable: str, read: Callable[[Any, Request, Call], Loaded]):
    """The `<variable>_url` source: `fetch_url` fills the cache, `read` reads the file.

    Parameters
    ----------
    variable : str
        Kind of data.
    read : Callable[[Any, Request, Call], Loaded]
        Function that reads a file entry of this variable.

    Returns
    -------
    Callable
        Registered source function.
    """

    @source(variable, "url", hosts=_url_hosts, kind="files")
    def url(spec: Any, request: Request, call: Call) -> Loaded:
        """Download the file of the URL and read it.

        Parameters
        ----------
        spec : Any
            URL source entry.
        request : Request
            Request, whose folder is the cache of the variable.
        call : Call
            Run context of the download.

        Returns
        -------
        Loaded
            Answer of the file reader.
        """
        path = fetch_url(variable, spec, request, call)
        return read(spec.model_copy(update={"source": "file", "path": path}), request, call)

    return url


# -- units ----------------------------------------------------------------------------------------------

INTERNAL_UNIT: dict[str, str] = {
    "dem": "m",
    "discharge": "m3/s",
    "groundwater_level": "m",
    "flow_state": "code",
    "water_quality": "mg/L",
    "sea_level": "m",
    **dict.fromkeys(("recharge", "runoff", "precipitation", "pet"), "mm/day"),
    "temperature": "degC",
    "wind": "m/s",
    "humidity": "%",
    "radiation": "MJ/m2/d",
    "soil_moisture": "%",
    "soil_capacity": "mm",
    **dict.fromkeys(("impervious", "infiltration_ratio", "curve_number"), "-"),
    "lake_level": "m",
    **dict.fromkeys(("lake_inflow", "lake_outflow", "lake_withdrawal"), "m3/s"),
}
"""The unit a variable is held in after loading."""

# unit token -> (family, factor to the base unit, offset to the base unit)
_AFFINE: dict[str, tuple[str, float, float]] = {
    **dict.fromkeys(("degc", "°c", "c", "celsius"), ("temperature", 1.0, 0.0)),
    **dict.fromkeys(("k", "kelvin"), ("temperature", 1.0, -273.15)),
    **dict.fromkeys(("degf", "°f", "f", "fahrenheit"), ("temperature", 5.0 / 9.0, -160.0 / 9.0)),
    **dict.fromkeys(("%", "percent", "percentage", "pct"), ("percent", 1.0, 0.0)),
    **dict.fromkeys(("fraction", "0-1", "ratio"), ("percent", 100.0, 0.0)),
    "mg/l": ("concentration", 1.0, 0.0),
    **dict.fromkeys(("ug/l", "µg/l", "μg/l"), ("concentration", 1.0e-3, 0.0)),
    "ng/l": ("concentration", 1.0e-6, 0.0),
    "g/l": ("concentration", 1000.0, 0.0),
    "code": ("code", 1.0, 0.0),
}
_CF_SPELLING = {
    **dict.fromkeys(("kgm-2s-1", "kg.m-2.s-1", "kg/m2/s", "kg/m^2/s", "kg/m²/s"), "mm/s"),
    **dict.fromkeys(("kgkg-1", "kg/kg"), "fraction"),
}


def _resolve(unit: str) -> tuple[str, float, float]:
    """Find the family of a unit and its conversion to the base unit.

    Parameters
    ----------
    unit : str
        Unit as written.

    Returns
    -------
    family : str
        Name of the unit family.
    factor : float
        Factor to the base unit.
    offset : float
        Offset to the base unit.

    Raises
    ------
    ValueError
        When the unit is unknown.
    """
    token = "".join(str(unit).strip().lower().split())
    token = _CF_SPELLING.get(token, token)
    if token in _AFFINE:
        return _AFFINE[token]
    try:  # the kinds of hydromodpy.units, all multiplicative
        return kind_of(token), float(to_si(1.0, token)), 0.0
    except ValueError:
        raise ValueError(f"Unknown unit: '{unit}'") from None


def convert(data, from_unit: str, to_unit: str):
    """Convert between two units of the same family (temperature is affine, see `_AFFINE`).

    Parameters
    ----------
    data : float, array or Series
        Values to convert.
    from_unit : str
        Unit of the values.
    to_unit : str
        Unit wanted.

    Returns
    -------
    float, array or Series
        Converted values, `data` itself when both units are equal.

    Raises
    ------
    ValueError
        When a unit is unknown or the two families differ.
    """
    if from_unit == to_unit:
        return data
    src, dst = _resolve(from_unit), _resolve(to_unit)
    if src[0] != dst[0]:
        raise ValueError(f"Incompatible units: '{from_unit}' ({src[0]}) -> '{to_unit}' ({dst[0]})")
    out = data * src[1] + src[2]
    if dst[2] != 0.0 or dst[1] != 1.0:
        out = (out - dst[2]) / dst[1]
    return out


# -- the options of a source entry ------------------------------------------------------------------------

StationName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
DATA_PREFIX = "data:"
"""Starts an input path read under the data root of the call, `data:dem/site.tif`."""
INPUT_PATHS = ("path", "mask", "hsg_path", "labels", "curve_number_table")
"""The keys of a source entry that name an input file."""


def _is_path_text(text: str) -> bool:
    """Whether a bare string names a path (has a suffix, a slash or `data:`) rather than a source.

    Parameters
    ----------
    text : str
        Bare string of a source entry.

    Returns
    -------
    bool
        True when it starts with `data:`, holds a slash or has a suffix.
    """
    return text.startswith(DATA_PREFIX) or "/" in text or "\\" in text or bool(Path(text).suffix)


def expand_source(value: Any) -> Any:
    """Expand one source entry: bare text/Path or a table with implied `file`/`url`.

    Parameters
    ----------
    value : Any
        Source entry as written, a name, a path, a URL or a table.

    Returns
    -------
    Any
        Table with `source` set when it can be told, any other value unchanged.

    Raises
    ------
    ValueError
        When a table gives both path and url.
    """
    if isinstance(value, Path):
        return {"source": "file", "path": value}
    if isinstance(value, str):
        if "://" in value:
            return {"source": "url", "url": value}
        if _is_path_text(value):
            return {"source": "file", "path": value}
        return {"source": value}
    if isinstance(value, dict):
        if "path" in value and "url" in value:
            raise ValueError("path and url say the same thing, keep one")
        if "source" not in value:
            if "path" in value:
                return {"source": "file", **value}
            if "url" in value:
                return {"source": "url", **value}
    return value


class DataSection(Options):
    """One `[data.<kind>]` section: bare text, single-source table, or `sources = [...]`."""

    variable: ClassVar[str] = ""
    retired_sources: ClassVar[Mapping[str, str]] = {}
    short_form = {
        "anyOf": [
            {"type": "string"},
            *(
                {"type": "object", "required": [key]}
                for key in ("source", "path", "url", "sources")
            ),
        ]
    }

    @classmethod
    def source_names(cls) -> tuple[str, ...]:
        """The source names accepted by this section, read from the `sources` union.

        Returns
        -------
        tuple[str, ...]
            Sorted source names, empty when the section has no `sources`.
        """
        field = cls.model_fields.get("sources")
        if field is None:
            return ()
        entry = entry_annotation(field.annotation, list)
        names: list[str] = []
        for member in classes_of(entry):
            src = member.model_fields.get("source")
            if src is not None and get_origin(src.annotation) is Literal:
                names.extend(str(a) for a in get_args(src.annotation))
        return tuple(sorted(dict.fromkeys(names)))

    @classmethod
    def expand(cls, value: Any) -> Any:
        """Expand the three forms of a `[data.<kind>]` section into the full table.

        Parameters
        ----------
        value : Any
            Section as written in `[data.<kind>]`.

        Returns
        -------
        Any
            Full table with a `sources` list, any other value unchanged.

        Raises
        ------
        ValueError
            When `sources` comes with `source`, `path` or `url`.
        """
        if isinstance(value, str | Path):
            return {"sources": [expand_source(value)]}
        if not isinstance(value, dict):
            return value
        if "sources" in value:
            used = [k for k in ("source", "path", "url") if k in value]
            if used:
                raise ValueError(f"sources and {', '.join(used)} say the same thing, keep one")
            raw = value["sources"]
            if isinstance(raw, list):
                return {**value, "sources": [expand_source(item) for item in raw]}
            return value
        if any(k in value for k in ("source", "path", "url")):
            section_keys = set(cls.model_fields) - {"sources"}
            section_part = {k: v for k, v in value.items() if k in section_keys}
            source_part = {k: v for k, v in value.items() if k not in section_keys}
            return {**section_part, "sources": [expand_source(source_part)]}
        return value

    @field_validator("sources", mode="before", check_fields=False)
    @classmethod
    def _check_source_names(cls, value: Any) -> Any:
        if not isinstance(value, list):
            return value
        known = cls.source_names()
        if not known:
            return value
        kind = cls.variable or cls.__name__
        for item in value:
            if not isinstance(item, Mapping):
                continue
            tag = item.get("source")
            if tag is None:
                raise ValueError(
                    f"[data.{kind}] source is missing; write path, url, or source = one of "
                    f"{', '.join(known)}"
                )
            if isinstance(tag, str) and tag in cls.retired_sources:
                raise ValueError(cls.retired_sources[tag])
            if tag not in known:
                raise ValueError(
                    f"[data.{kind}] unknown source {tag!r}; available sources: {', '.join(known)}"
                )
        return value


class Window(DataSection):
    """The window of a `[data.<kind>]` section: ISO dates `start` and `end`."""

    ties = (rises("start", "end"),)

    start: date | None = user(
        None,
        unset="the start of [run]",
        examples=["2010-01-01"],
        description="First day loaded, as an ISO date.",
    )
    end: date | None = user(
        None,
        unset="the end of [run]",
        examples=["2020-12-31"],
        description="Last day loaded, included, as an ISO date.",
    )


class RefreshOptions(Options):
    """Shared by every source that reads a cache and can force a new fetch or build."""

    refresh: bool = expert(
        False, description="Download or build again instead of reading the cache."
    )


class MaskedOptions(Options):
    """Shared by every spatial or station source that takes a mask polygon or raster."""

    mask: Path | None = user(
        None,
        unset="the watershed",
        examples=["data:masks/area.gpkg"],
        description="Polygon or raster file that says where the source is asked, instead of the "
        "watershed.",
    )


class CrsOptions(Options):
    """Shared by every source that accepts an explicit CRS when the file declares none."""

    crs: str | None = user(
        None,
        unset="the CRS written in the file",
        examples=["EPSG:2154"],
        description="Coordinate reference system of a file that declares none.",
    )


class PointColumns(Options):
    """Shared by every CSV point source (chronicle locations and geology points)."""

    x_column: str = Field("x", description="Name of the column of the X coordinate in a CSV file.")
    y_column: str = Field("y", description="Name of the column of the Y coordinate in a CSV file.")


class StationSelect(Options):
    """Shared by every source that selects named stations (one id or a list)."""

    stations: list[StationName] | None = user(
        None,
        unset="every station found over the domain",
        examples=[["J001401001"]],
        description="Code of the station to read, or a list of codes.",
    )

    @field_validator("stations", mode="before")
    @classmethod
    def _one_or_many(cls, value: Any) -> Any:
        return [value] if isinstance(value, str) else value


class StationSearch(StationSelect, MaskedOptions, RefreshOptions):
    """Shared by online station services (Hub'Eau and SHOM)."""

    search_radius: Length | None = expert(
        None,
        gt=0.0,
        unset="no wider search",
        examples=["10 km"],
        description="Distance the search box grows by when it holds no station. A SHOM search "
        "instead takes no gauge farther than this.",
    )


class WfsPaging(RefreshOptions):
    """Shared by paged vector services (BD Topage, EU-Hydro, BD TOPO, ROE)."""

    page_size: int = dev(
        1000,
        ge=1,
        description="Features asked in one page of the service. Every page is read. A service "
        "may refuse a page that is too large.",
    )


class StationLocation(Options):
    """One station written in the project, with the columns of a location file."""

    id: StationName = Field(examples=["F4"], description="Name of the station.")
    x: float = Field(examples=[363780.7], description="First coordinate, in the CRS.")
    y: float = Field(examples=[6897112.7], description="Second coordinate, in the CRS.")
    crs: str | None = user(
        None,
        unset="the crs of the entry, else WGS 84",
        examples=["EPSG:2154"],
        description="CRS of the coordinates.",
    )
    unit: str | None = user(
        None,
        unset="the unit of the entry",
        examples=["m"],
        description="Unit of the values of the station.",
    )
    file: str | None = user(
        None,
        unset="<id>.csv, or the name with the kind of data before",
        examples=["borehole_2016.csv"],
        description="Name of the chronicle of the station, in the folder of path.",
    )


class FileOptions(PointColumns, StationSelect, CrsOptions, MaskedOptions, RefreshOptions):
    """Shared by every source that reads a file or a folder of chronicles."""

    path: Path | None = user(
        None,
        unset="no file read",
        examples=["data:discharge"],
        description="File or folder to read, relative to the project file, or data:<path> under "
        "the data root.",
    )
    locations: list[StationLocation] | None = user(
        None,
        min_length=1,
        unset="the location file beside the chronicles",
        examples=[[{"id": "F4", "x": 363780.7, "y": 6897112.7, "crs": "EPSG:2154"}]],
        description="Place of each station, one table or a list of them, in place of a location "
        "file.",
    )
    station_column: str | None = user(
        None,
        unset="a file holds one station",
        examples=["code_bss"],
        description="Name of the column of the station id, in one table that holds several "
        "stations.",
    )
    id_column: str = Field(
        "id", description="Name of the column of the station id in a location file."
    )
    crs_column: str = Field("crs", description="Name of the column of the CRS in a location file.")
    date_column: str = Field(
        "datetime", description="Name of the column of the dates in a chronicle."
    )
    value_column: str = Field(
        "value", description="Name of the column of the values in a chronicle."
    )
    unit: str | None = user(
        None,
        unset="the unit of the file, else the SI one of the variable",
        examples=["mm/day"],
        description="Unit of the values of a file that declares none.",
    )
    date_format: str | None = user(
        None,
        unset="ISO dates, or the one order of day and month that fits the file",
        examples=["%d/%m/%Y"],
        description="How the dates of a chronicle are written, in the codes of Python.",
    )
    decimal: Literal[".", ","] | None = user(
        None,
        unset="found from the values",
        examples=[","],
        description="Decimal mark of the numbers of a CSV.",
    )
    nodata: float | int | str | None = user(
        None,
        unset="the code written in a grid, an empty value in a table",
        examples=[-9999],
        description="Value that marks a missing one, in a table or in a grid that declares none.",
    )

    @field_validator("locations", mode="before")
    @classmethod
    def _one_or_many_places(cls, value: Any) -> Any:
        return [value] if isinstance(value, Mapping) else value

    @field_validator("locations")
    @classmethod
    def _each_place_once(cls, value: list[StationLocation] | None) -> list[StationLocation] | None:
        ids = [one.id for one in value or ()]
        twice = sorted({i for i in ids if ids.count(i) > 1})
        if twice:
            raise ValueError(f"locations gives {', '.join(twice)} twice, keep one")
        return value


class UrlOptions(Options):
    """The `url`, `sha256` and `license` of a `source = "url"` entry."""

    url: str = Field(
        examples=["https://example.org/data.tif"],
        description="Remote address of the one file this source reads.",
    )
    sha256: str | None = expert(
        None,
        pattern=r"^[0-9a-fA-F]{64}$",
        unset="not checked",
        examples=["9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"],
        description="SHA-256 digest of the file, 64 hex digits. A download that differs is refused.",
    )
    license: str | None = expert(
        None,
        unset="undetermined",
        examples=["CC-BY-4.0"],
        description="Licence of the file, written beside it in the data cache.",
    )

    @model_validator(mode="after")
    def _guarded(self) -> UrlOptions:
        """A url is https, or http with a sha256, without a password or a signature in it."""
        try:
            http.guard_url(Call.local("."), self.url, pinned=bool(self.sha256), resolve_dns=False)
        except ConfigError as error:
            raise ValueError(error.message) from error
        return self


def input_path(given: str | Path, variable: str, call: Call) -> Path:
    """An input path made absolute: `data:<path>` reads `call.data_root`, else `call.root`.

    Parameters
    ----------
    given : str | Path
        Path as written, relative, absolute or `data:<path>`.
    variable : str
        Kind of data, used in the refusal.
    call : Call
        Run context that gives the data root and the project root.

    Returns
    -------
    Path
        Absolute path.

    Raises
    ------
    ConfigError
        When the path uses `workspace:` or leaves the data root.
    """
    text = str(given)
    if text.startswith("workspace:"):
        rest = text[len("workspace:") :]
        raise ConfigError(
            f"{text!r} uses the removed 'workspace:' prefix; write a relative path or "
            f"'data:data/{variable}/{rest}'",
            code="E101",
        )
    if not text.startswith(DATA_PREFIX):
        path = Path(given)
        return path if path.is_absolute() else call.root / path
    name = text[len(DATA_PREFIX) :]
    # `normpath` removes the `..` without following the links, which pathlib does not do
    root = Path(os.path.normpath(call.data_root))
    target = Path(os.path.normpath(root / name))
    if not name or not target.is_relative_to(root):
        raise ConfigError(
            f"{text!r} leaves the data root {root} or names no file. Keep 'data:' paths "
            "inside the data root",
            code="E101",
        )
    return target
