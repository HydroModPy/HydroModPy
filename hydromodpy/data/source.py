"""What a data source receives and returns, and the `@source` wrapper that adds the cache.

A data source is one function `fn(spec, request, call) -> Loaded`: `spec` is its entry
of `[[data.<variable>.sources]]` (its own options class), `request` says where and when,
and `call` bounds what it may touch (hosts, roots, lock of a frozen run). The function
is written in the file of its family of data and has its line in the `SOURCES` dict at
the end of that file, under the key `<variable>_<source>` (the v2 entry-point name).

`@source(...)` wraps the function the way `functools.cache` does, without registering
it: it reads the cache by box and period, records an empty answer, checks the lockfile
of a frozen run and writes the sidecar of each new file (`cache.py`, `lock.py`).
"""

from __future__ import annotations

import functools
import hashlib
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from hydromodpy.call import Call, OutOfBounds, require_host, require_path
from hydromodpy.errors import ConfigError, DataError
from hydromodpy.io import sha256_file
from hydromodpy.terrain.dem import Raster
from hydromodpy.units import kind_of, to_si

from . import cache, http
from .lock import (
    locked_of,
    reject_frozen_download,
    reject_frozen_row,
    reject_frozen_user_file,
)

Kind = Literal["points", "fields", "features", "files"]
Period = Literal["required", "optional", "refused"]


@dataclass(frozen=True)
class Request:
    """Where and when a source is asked. Box and mask in the CRS of the project."""

    variable: str
    folder: Path  # data/<variable> under the data root: the cache of this variable
    bbox: tuple[float, float, float, float] | None = None
    crs: str | None = None
    mask: object | None = None  # shapely Polygon of the watershed, for clipping
    start: datetime | None = None  # first instant of the run, naive UTC
    end: datetime | None = None  # last instant of the run, included, naive UTC
    grid: Raster | None = None  # DEM grid of the domain, to rasterise or resample on


@dataclass(frozen=True)
class Record:
    """A series at one point: sample starts, values in `unit`, and where it comes from."""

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
class Loaded:
    """What one variable loaded: series, rasters, gridded fields, features, files."""

    variable: str
    records: tuple[Record, ...] = ()
    rasters: tuple[Raster, ...] = ()
    fields: tuple = ()  # xarray Datasets of gridded series (SIM2, Explore2), internal units
    features: object | None = None  # a GeoDataFrame (network, geology, lakes, crossings)
    files: tuple[Path, ...] = ()  # every file read, for provenance and the lockfile
    dropped: tuple[str, ...] = ()  # "<station>: why", stations left out
    warnings: tuple[str, ...] = ()


# -- hosts, licences, internal units ---------------------------------------------------------

HOSTS: dict[str, tuple[str, ...]] = {
    "brgm_1m": ("infoterre.brgm.fr",),
    "brgm_50k": ("infoterre.brgm.fr",),
    "ocsge": ("data.geopf.fr",),
    "bdalti": ("data.geopf.fr",),
    "rgealti": ("data.geopf.fr",),
    "bdtopo": ("data.geopf.fr",),
    "worldcover": ("esa-worldcover.s3.eu-central-1.amazonaws.com",),
    "osm": ("overpass-api.de",),
    "bdtopage": ("services.sandre.eaufrance.fr",),
    "roe": ("services.sandre.eaufrance.fr",),
    "euhydro": ("image.discomap.eea.europa.eu",),
    "hubeau": ("hubeau.eaufrance.fr",),
    "sim2": ("api.geosas.fr",),
    "shom": ("services.data.shom.fr",),
}
"""The hosts a fetch of each provider contacts. A source not listed contacts none."""

LICENCES: dict[str, str] = {
    **dict.fromkeys(
        (
            "brgm_1m",
            "brgm_50k",
            "ocsge",
            "bdalti",
            "rgealti",
            "bdtopo",
            "bdtopage",
            "roe",
            "hubeau",
            "sim2",
            "shom",
            "explore2",
        ),
        "etalab-2.0",
    ),
    "worldcover": "CC-BY-4.0",
    "osm": "ODbL-1.0",
    "euhydro": "LicenseRef-Copernicus-1159-2013",
}
"""The SPDX licence each provider states. A source not listed is undetermined."""

INTERNAL_UNIT: dict[str, str] = {
    "dem": "m",
    "hydrometry": "m3/s",
    "piezometry": "m",
    "intermittency": "code",
    "water_quality": "mg/L",
    "oceanic": "m",
    **dict.fromkeys(("recharge", "runoff", "precipitation", "etp"), "mm/day"),
    "temperature": "degC",
    "wind": "m/s",
    "humidity": "%",
    "radiation": "MJ/m2/d",
    "soil_moisture": "%",
    "soil_capacity": "mm",
    **dict.fromkeys(("impervious", "infiltration_ratio", "curve_number"), "-"),
    "lake_levels": "m",
    **dict.fromkeys(("lake_inflow", "lake_outflow", "lake_withdrawal"), "m3/s"),
}
"""The unit a variable is held in after loading, the v2 `INTERNAL_UNIT`."""

# token -> (family, factor to the base unit, offset to the base unit)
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
    token = "".join(str(unit).strip().lower().split())
    token = _CF_SPELLING.get(token, token)
    if token in _AFFINE:
        return _AFFINE[token]
    try:  # the kinds of hydromodpy.units, all multiplicative
        return kind_of(token), float(to_si(1.0, token)), 0.0
    except ValueError:
        raise ValueError(f"Unknown unit: '{unit}'") from None


def convert(data, from_unit: str, to_unit: str):
    """Convert a number or an array between two units of the same family.

    Temperature is affine (K and degF to degC), a percentage and a fraction differ by 100,
    a concentration is relative to mg/L, and CF spellings such as `kg m-2 s-1` read as mm/s.
    Every other family reads `hydromodpy.units`. The operation order is the v2 one.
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


# -- options shared by the file and the url sources -------------------------------------------

StationName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Window(BaseModel):
    """The window of a `[data.<variable>]` section: both dates or none, start before end."""

    model_config = ConfigDict(extra="forbid")

    date_start: str | None = Field(None, description="First day, ISO date. With date_end.")
    date_end: str | None = Field(None, description="Last day, ISO date. With date_start.")

    @model_validator(mode="after")
    def _both_or_none(self) -> Window:
        if bool(self.date_start) != bool(self.date_end):
            missing = "date_end" if self.date_start else "date_start"
            raise ValueError(
                f"{missing} is missing: give date_start and date_end together, or neither"
            )
        if self.date_start and datetime.fromisoformat(self.date_start) >= datetime.fromisoformat(
            str(self.date_end)
        ):
            raise ValueError("date_start must be before date_end")
        return self


class FileOptions(BaseModel):
    """What a source that reads a file or a folder of chronicles shares, the v2 keys.

    A family subclass adds its `source` literal and its own keys. A relative `path` is read
    under the data root of the call.
    """

    model_config = ConfigDict(extra="forbid")

    path: Path | None = Field(
        None,
        description="File or folder to read. Relative: project folder, workspace:<name> reads data/<variable>/<name>.",
    )
    col_id: str = Field("id", description="Column of the station id in a location file.")
    col_x: str = Field("x", description="Column of the X coordinate in a location file.")
    col_y: str = Field("y", description="Column of the Y coordinate in a location file.")
    col_crs: str = Field("crs", description="Column of the CRS in a location file.")
    col_datetime: str = Field("datetime", description="Column of the dates in a chronicle.")
    col_value: str = Field("value", description="Column of the values in a chronicle.")
    default_crs: str = Field("EPSG:4326", description="CRS of a location that names none.")
    station_ids: list[StationName] | None = Field(None, description="Stations to select.")
    extent: Literal["watershed", "study_area"] | None = Field(
        None, description="Search the project extent. Only whether it is set matters."
    )
    force_refresh: bool = Field(False, description="Download again instead of reading the cache.")
    mask_path: Path | None = Field(None, description="Mask to filter stations or clip grids.")
    source_unit: str | None = Field(None, description="Unit of the file, when it names none.")


class UrlOptions(BaseModel):
    """The `url`, `sha256` and `license` of a `source = "url"` entry.

    The URL goes through the guard of every download (scheme, credentials, signature keys)
    when the entry is read, with no DNS lookup.
    """

    model_config = ConfigDict(extra="forbid")

    url: str = Field(description="Remote URL of the one file this source reads.")
    sha256: str | None = Field(
        None, pattern=r"^[0-9a-fA-F]{64}$", description="Digest pinning the file, 64 hex digits."
    )
    license: str | None = Field(
        None, description="Licence of the file, written to its sidecar. Unset: undetermined."
    )

    @model_validator(mode="after")
    def _guarded(self) -> UrlOptions:
        try:
            http.guard_url(Call.local("."), self.url, pinned=bool(self.sha256), resolve_dns=False)
        except ConfigError as error:
            raise ValueError(error.message) from error
        return self


# -- the @source wrapper ----------------------------------------------------------------------


def _refuse_bounds(check: Callable[..., None], *args: Any) -> None:
    try:
        check(*args)
    except OutOfBounds as error:
        raise ConfigError(str(error), code="E107") from error


def _check_period(name: str, need: Period, request: Request) -> None:
    if need == "refused" and request.start is not None:
        raise DataError(
            f"source {name!r} has no time axis to cut, and the request carries the period "
            f"{request.start:%Y-%m-%d}..{request.end:%Y-%m-%d}. Drop the dates for this source",
            code="E208",
        )
    if need == "required" and (request.start is None or request.end is None):
        raise DataError(
            f"source {name!r} needs a period and the request carries none. "
            "Give date_start and date_end, or a simulation window",
            code="E207",
        )


def _check_selectors(name: str, declared: tuple[str, ...], spec: Any, request: Request) -> None:
    asked = [s for s, on in (("extent", request.bbox), ("station_ids", _stations(spec))) if on]
    if not declared:
        return
    if not asked:
        raise DataError(
            f"a request to {name!r} selects nothing: it carries neither an extent nor a station id "
            f"and the source selects by {list(declared)}. Give one of them",
            code="E207",
        )
    if len(asked) > 1:
        raise DataError(
            f"a request to {name!r} carries {asked} at once, and no source intersects them. "
            "Ask twice, or ask for one",
            code="E208",
        )
    if asked[0] not in declared:
        raise DataError(
            f"source {name!r} does not select by {asked}, it declares {list(declared)}. "
            "Asking anyway would ignore the argument",
            code="E208",
        )


def _stations(spec: Any) -> list[str]:
    return list(getattr(spec, "station_ids", None) or [])


def _stamp(values) -> np.ndarray:
    return np.asarray(values).astype("datetime64[s]")


def _frequency(stamps: np.ndarray) -> str:
    """The step of a chronicle as its file name writes it: H, D, M or Y (D for one sample)."""
    if stamps.size < 2:
        return "D"
    step = float(np.median(np.diff(stamps)).astype("timedelta64[s]").astype(float))
    for days, letter in ((1 / 24, "H"), (1, "D"), (30, "M"), (365, "Y")):
        if step <= days * 86400 * 1.1:
            return letter
    return "Y"


def _site_station(station_id: str, site_id: str) -> bool:
    """Whether `station_id` is a station of the Hub'Eau site `site_id` (8 chars + 2 digits)."""
    return (
        len(site_id) == 8
        and site_id.isalnum()
        and len(station_id) == 10
        and station_id.startswith(site_id)
        and station_id[8:].isdigit()
    )


@dataclass(frozen=True)
class _Plan:
    variable: str
    name: str
    hosts: Any
    need: Period
    kind: Kind
    names: tuple[str, ...]
    selectors: tuple[str, ...]


def _run(fn: Callable, plan: _Plan, spec: Any, request: Request, call: Call) -> Loaded:
    """Call the source function once, after the check of its hosts."""
    hosts = plan.hosts(spec) if callable(plan.hosts) else (plan.hosts or HOSTS.get(plan.name, ()))
    for host in hosts:
        _refuse_bounds(require_host, call.bounds, host, f"asking {plan.variable}_{plan.name}")
    return fn(spec, request, call)


INPUT_PATHS = ("path", "mask_path", "hsg_path", "values_table_path")
"""The keys of a source entry that name an input file, read as the v2 read every path field."""
WORKSPACE = "workspace:"
"""Starts an input path read in the data folder of its variable, `workspace:dem.tif`."""


def input_path(given: str | Path, variable: str, call: Call) -> Path:
    """An input path of a source entry, made absolute as the v2 read it.

    `workspace:<name>` is `<data root>/data/<variable>/<name>` and may not leave that folder.
    A relative path is read from the project folder.
    """
    text = str(given)
    if not text.startswith(WORKSPACE):
        path = Path(given)
        return path if path.is_absolute() else call.root / path
    name = text[len(WORKSPACE) :]
    folder = Path(os.path.normpath(call.data_root / "data" / variable))
    target = Path(os.path.normpath(folder / name))
    if not name or not target.is_relative_to(folder):
        raise ConfigError(
            f"{text!r} leaves the folder {folder} or names no file. A workspace name stays in "
            f"data/{variable}/, write 'workspace:.' for the folder itself",
            code="E101",
        )
    return target


def with_input_paths(spec: Any, variable: str, call: Call) -> Any:
    """The entry with each of its `INPUT_PATHS` made absolute by `input_path`."""
    update = {
        key: input_path(getattr(spec, key), variable, call)
        for key in INPUT_PATHS
        if getattr(spec, key, None) is not None
    }
    return spec.model_copy(update=update) if update else spec


def source(
    variable: str,
    name: str,
    *,
    hosts: tuple[str, ...] | Callable[[Any], tuple[str, ...]] | None = None,
    period: Period = "optional",
    kind: Kind = "files",
    names: tuple[str, ...] | None = None,
    selectors: tuple[str, ...] = (),
) -> Callable[[Callable[[Any, Request, Call], Loaded]], Callable[[Any, Request, Call], Loaded]]:
    """Wrap `fn(spec, request, call) -> Loaded` with the cache, the hosts and the lockfile.

    The wrapper keeps the function as it is, registers nothing and holds no state. It
    - refuses a period the source cannot serve (`period`: required, optional, refused) and
      a selector the source does not declare (`selectors`: `extent`, `station_ids`),
    - checks the paths of the spec against the roots of the call,
    - for `kind="fields"` with an extent and no `path`, answers from the cache by box and
      period when it can (`names`: the sidecar variables the source writes, `(variable,)`
      by default), else calls the function and writes each Dataset as
      `<variable>_<name>_<bbox hash>_<start>_<end>.nc` with its sidecar,
    - for `kind="points"`, answers each station of `spec.station_ids` from its chronicle,
      asks the function only for the missing windows, and records a station that answered
      nothing as empty. Records the function returns are written the same way,
    - checks the hosts, then calls the function, only when the cache cannot answer,
    - in a frozen run (`call.lock`), refuses a miss, a download and a user file the lockfile
      does not pin,
    - writes the sidecar of each new file the function leaves in the cache folder.

    A field Dataset holds one data variable named as one of `names`, `crs` in its attrs
    (else the CRS of the request), `units`, and optionally `source_unit` on the variable and
    `frequency` on the Dataset.
    """
    plan = _Plan(variable, name, hosts, period, kind, names or (variable,), selectors)

    def wrap(fn: Callable[[Any, Request, Call], Loaded]) -> Callable[[Any, Request, Call], Loaded]:
        @functools.wraps(fn)
        def run(spec: Any, request: Request, call: Call) -> Loaded:
            _check_period(name, period, request)
            _check_selectors(name, selectors, spec, request)
            spec = with_input_paths(spec, variable, call)
            for key in INPUT_PATHS:
                given = getattr(spec, key, None)
                if given is not None:
                    _refuse_bounds(require_path, call.bounds, given, f"{variable}_{name}")
            locked = locked_of(call)
            entered = time.time_ns()
            if (
                kind == "fields"
                and request.bbox is not None
                and getattr(spec, "path", None) is None
            ):
                loaded = _fields(fn, plan, spec, request, call, locked, entered)
            elif kind == "points" and getattr(spec, "path", None) is None:
                loaded = _points(fn, plan, spec, request, call, locked)
            else:
                loaded = _run(fn, plan, spec, request, call)
                _seal_files(plan, loaded, request, call, locked)
            return loaded

        return run

    return wrap


def _seal_files(plan: _Plan, loaded: Loaded, request: Request, call: Call, locked) -> None:
    """Describe each new cache file by a sidecar and check each user file against the lock."""
    rows = {r.path for r in cache.scan(call.data_root).rows}
    folder = request.folder.resolve()
    for path in map(Path, loaded.files):
        resolved = path.resolve()
        if resolved in rows:
            continue
        if plan.name != "file" and resolved.parent == folder and resolved.is_file():
            cache.record(
                call.data_root,
                resolved,
                variable=plan.variable,
                source=plan.name,
                license=LICENCES.get(plan.name),
                fetched_at=datetime.now(UTC),
                locked=locked,
            )
        else:
            reject_frozen_user_file(locked, variable=plan.variable, path=resolved)


# -- grids ---------------------------------------------------------------------------------------


def _fields(fn, plan: _Plan, spec: Any, request: Request, call: Call, locked, entered: int):
    import xarray as xr

    root = call.data_root
    rows: list[cache.Row] | None = []
    if not getattr(spec, "force_refresh", False):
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
            if row is not None and cache.is_stale(row):
                if locked is not None:
                    raise DataError(
                        f"Frozen data mode detected a SHA-256 mismatch for {var}/{plan.name}/-: "
                        f"{row.path} changed after hydromodpy.lock pinned it. Restore the file",
                        code="E210",
                    )
                cache.forget(row)
                row = None
            if row is None:
                rows = None
                break
            rows.append(row)
    else:
        rows = None
        reject_frozen_download(
            locked,
            variable=plan.variable,
            source=plan.name,
            station_id=None,
            detail="is asked for with force_refresh, which the cache cannot answer. Drop force_refresh",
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
        return Loaded(
            variable=plan.variable, fields=tuple(fields), files=tuple(r.path for r in rows)
        )
    reject_frozen_download(
        locked,
        variable=plan.variable,
        source=plan.name,
        station_id=None,
        detail="is not in the data cache",
    )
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
            start, end = (
                start or times.min().astype("datetime64[s]").item(),
                end or times.max().astype("datetime64[s]").item(),
            )
        path = request.folder / cache.grid_name(var, plan.name, request.bbox, start, end)
        data = ds.copy(deep=False)
        data[var].attrs["units"] = ds[var].attrs.get("units")
        data.attrs["crs"] = str(crs)
        part = path.with_name(f".{path.name}.{os.getpid()}.part")
        try:
            data.to_netcdf(part)
            os.replace(part, path)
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
            license=LICENCES.get(plan.name),
            fetched_at=datetime.now(UTC),
            locked=locked,
        )
        cache.subsume(root, row, since_ns=entered)
        files.append(path)
    return replace(loaded, files=(*loaded.files, *files))


# -- station chronicles -----------------------------------------------------------------------------


def _write_csv(path: Path, text_of: Callable[[Any], None]) -> None:
    part = path.with_name(f".{path.name}.{os.getpid()}.part")
    try:
        text_of(part)
        os.replace(part, path)
    finally:
        part.unlink(missing_ok=True)


def _location(folder: Path, variable: str, name: str, station_id: str):
    import pandas as pd

    path = folder / cache.loc_name(variable, name)
    if not path.is_file():
        return None
    table = pd.read_csv(path)
    hit = table[table["id"].astype(str) == str(station_id)]
    if hit.empty:
        return None
    row = hit.iloc[0]
    return float(row["x"]), float(row["y"]), str(row.get("crs", "EPSG:4326"))


def _read_chronicle(row: cache.Row, plan: _Plan, request: Request) -> Record | None:
    import pandas as pd

    table = pd.read_csv(row.path)
    if table.empty:
        return None
    where = _location(request.folder, plan.variable, plan.name, row.station_id or "")
    x, y, crs = where if where else (None, None, None)
    return Record(
        stamps=_stamp(pd.to_datetime(table["datetime"]).to_numpy()),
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
    stamps = np.concatenate([base.stamps, *(o.stamps for o in others)])
    values = np.concatenate([base.values, *(o.values for o in others)])
    stamps, first = np.unique(stamps, return_index=True)
    first_other = next((o for o in others if o.x is not None), None)
    where = base if base.x is not None or first_other is None else first_other
    return replace(
        base, stamps=stamps, values=values[first], x=where.x, y=where.y, crs=where.crs, path=None
    )


def _persist_station(
    plan: _Plan,
    rec: Record,
    window: tuple[datetime, datetime],
    request: Request,
    call: Call,
    locked,
    product: str | None,
) -> None:
    import pandas as pd

    folder = request.folder
    folder.mkdir(parents=True, exist_ok=True)
    first, last = (
        pd.Timestamp(rec.stamps.min()).to_pydatetime(),
        pd.Timestamp(rec.stamps.max()).to_pydatetime(),
    )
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
            license=LICENCES.get(plan.name),
            fetched_at=datetime.now(UTC),
            locked=locked,
        )
    if rec.x is not None:
        _upsert_location(folder, plan, rec)


def _upsert_location(folder: Path, plan: _Plan, rec: Record) -> None:
    import pandas as pd

    path = folder / cache.loc_name(plan.variable, plan.name)
    with cache.chronicle(folder, path.stem):
        known: dict[str, dict] = {}
        if path.is_file():
            known = {str(r["id"]): r for r in pd.read_csv(path).to_dict("records")}
        known[str(rec.station_id)] = {"id": rec.station_id, "x": rec.x, "y": rec.y, "crs": rec.crs}
        frame = pd.DataFrame(list(known.values()))
        _write_csv(path, lambda part: frame.to_csv(part, index=False))


def _gaps(
    have: tuple[datetime, datetime], start: datetime, end: datetime
) -> list[tuple[datetime, datetime]]:
    """The parts of `start..end` that `have` does not cover, as the v2 asks them."""
    out = []
    if start < have[0]:
        out.append((start, have[0] - timedelta(days=1)))
    if end > have[1]:
        out.append((have[1] + timedelta(days=1), end))
    return out


def _points(fn, plan: _Plan, spec: Any, request: Request, call: Call, locked) -> Loaded:
    import pandas as pd

    named = _stations(spec)
    product = getattr(spec, "product", None)
    window = (request.start, request.end) if request.start and request.end else None
    cached = bool(named) and not getattr(spec, "force_refresh", False) and window is not None
    if not cached:
        if locked is not None:
            reject_frozen_download(
                locked,
                variable=plan.variable,
                source=plan.name,
                station_id=None,
                detail="is asked for by extent or with force_refresh, which the cache cannot "
                "answer. Name the stations in station_ids and drop force_refresh",
            )
        loaded = _run(fn, plan, spec, request, call)
        if window is not None:
            for rec in loaded.records:
                if rec.stamps.size:
                    _persist_station(plan, rec, window, request, call, locked, product)
        return loaded
    index = cache.scan(call.data_root)
    ready: list[Record] = []
    missing: list[str] = []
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
        if row is not None and cache.is_stale(row):
            if locked is not None:
                raise DataError(
                    f"Frozen data mode detected a SHA-256 mismatch for {plan.variable}/{plan.name}/"
                    f"{sid}: {row.path} changed after hydromodpy.lock pinned it. Restore the file",
                    code="E210",
                )
            cache.forget(row)
            row = None
        rec = None if row is None else _read_chronicle(row, plan, request)
        if rec is None:
            missing.append(sid)
            continue
        first, last = (
            pd.Timestamp(rec.stamps.min()).to_pydatetime(),
            pd.Timestamp(rec.stamps.max()).to_pydatetime(),
        )
        asked = row.window()
        covered = (min(first, asked[0]), max(last, asked[1])) if asked else (first, last)
        gaps = _gaps(covered, *window)
        if not gaps:
            ready.append(rec)
            continue
        reject_frozen_download(
            locked,
            variable=plan.variable,
            source=plan.name,
            station_id=sid,
            detail=f"is cached from {covered[0]:%Y-%m-%d} to {covered[1]:%Y-%m-%d} and the run asks "
            f"for {window[0]:%Y-%m-%d} to {window[1]:%Y-%m-%d}",
        )
        parts: list[Record] = []
        for gap in gaps:
            got = _run(
                fn,
                plan,
                spec.model_copy(update={"station_ids": [sid]}),
                replace(request, start=gap[0], end=gap[1]),
                call,
            )
            parts.extend(got.records)
        grown = (min(covered[0], window[0]), max(covered[1], window[1]))
        if parts:
            rec = _merge(rec, *parts)
        _persist_station(plan, rec, grown, request, call, locked, product)
        ready.append(rec)
    fresh: list[Record] = []
    if missing:
        got = _run(fn, plan, spec.model_copy(update={"station_ids": missing}), request, call)
        fresh = [r for r in got.records if r.stamps.size]
        for rec in fresh:
            _persist_station(plan, rec, window, request, call, locked, product)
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
                    license=LICENCES.get(plan.name),
                    fetched_at=datetime.now(UTC),
                    locked=locked,
                )
    return Loaded(variable=plan.variable, records=(*ready, *fresh))


# -- the generic url source -----------------------------------------------------------------------------


def _url_hosts(spec: Any) -> tuple[str, ...]:
    host = urlsplit(spec.url).hostname
    return (host.lower(),) if host else ()


def fetch_url(variable: str, spec: UrlOptions, request: Request, call: Call) -> Path:
    """Fill the data cache from the URL of `spec` and return the cached file.

    A pinned file is found by its digest. An unpinned one is revalidated by a HEAD request
    (ETag, Last-Modified) unless the run is frozen, where the lockfile pins its bytes. A
    frozen run never downloads.
    """
    locked = locked_of(call)
    folder = request.folder
    folder.mkdir(parents=True, exist_ok=True)
    parts = urlsplit(spec.url)
    host = (parts.hostname or "unknown").lower().replace(".", "-")[:32]
    suffix = Path(parts.path).suffix or ".bin"
    digest = spec.sha256.strip().lower() if spec.sha256 else None
    if digest:
        for path in folder.glob(f"{variable}_url_*_{digest[:8]}.*"):
            plain = not path.name.endswith((".json", ".part"))
            if path.is_file() and plain and sha256_file(path) == digest:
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
                reject_frozen_row(
                    locked,
                    variable=variable,
                    source="url",
                    station_id=None,
                    path=cache.relative(index, row.path),
                    sha256=row.sha256,
                )
                return row.path
            try:
                seen = http.resolve(call, spec.url)
            except (DataError, ConfigError):
                continue
            same = seen.etag and row.etag and seen.etag == row.etag
            same = same or (
                seen.last_modified and row.last_modified and seen.last_modified == row.last_modified
            )
            if same or not (seen.etag or seen.last_modified):
                return row.path
    reject_frozen_download(
        locked,
        variable=variable,
        source="url",
        station_id=None,
        detail=f"is not cached ({spec.url})",
    )
    token = digest[:8] if digest else hashlib.sha256(spec.url.encode()).hexdigest()[:8]
    dest = folder / f"{variable}_url_{host}_{token}{suffix}"
    got = http.download(call, spec.url, dest, digest)
    if not Path(parts.path).suffix:  # the server names the suffix, e.g. a WCS GetCoverage
        named = _suffix_of(got)
        if named is not None and named != suffix:
            os.replace(dest, dest.with_suffix(named))
            dest = dest.with_suffix(named)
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


_SUFFIX_OF_TYPE = {
    "image/tiff": ".tif",
    "image/geotiff": ".tif",
    "application/geotiff": ".tif",
    "application/netcdf": ".nc",
    "application/x-netcdf": ".nc",
    "application/zip": ".zip",
    "application/geo+json": ".geojson",
    "application/geopackage+sqlite3": ".gpkg",
    "text/csv": ".csv",
}


def _suffix_of(got: http.Fetched) -> str | None:
    """The suffix the answer names, by `Content-Disposition` then `Content-Type`."""
    if got.filename:
        suffix = Path(got.filename).suffix.lower()
        if 1 < len(suffix) <= 8 and suffix[1:].isascii() and suffix[1:].isalnum():
            return suffix
    if got.content_type:
        return _SUFFIX_OF_TYPE.get(got.content_type.split(";")[0].strip().lower())
    return None


def url_source(variable: str, read: Callable[[Any, Request, Call], Loaded]):
    """The `<variable>_url` source: download into the cache, then read the file with `read`.

    `read` is the file source of the family. It receives the spec with `source="file"` and
    `path` set to the cached file, so a URL only fills the cache and the run reads a file.
    """

    @source(variable, "url", hosts=_url_hosts, kind="files")
    def url(spec: Any, request: Request, call: Call) -> Loaded:
        path = fetch_url(variable, spec, request, call)
        return read(spec.model_copy(update={"source": "file", "path": path}), request, call)

    return url
