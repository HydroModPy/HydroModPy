"""The chronicles of station sources: dates, the mask, and the reader of a folder of files.

`read_chronicles` is the one reader of a location file with its chronicles, v2 `ingest/custom_points.py`
`load_file_points`. The station series and the climate series read their files through it.

Dates are naive UTC. A zone-aware stamp is converted to UTC, then made naive. The v2 dropped the
zone and kept the wall clock, which shifts a stamp written `+02:00` by two hours. UTC is the one
reading that does not depend on where the file was written.
"""

from __future__ import annotations

import re
import warnings
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

from hydromodpy.call import Call
from hydromodpy.errors import DataError, NotFoundError
from hydromodpy.io import sha256_file

from . import cache
from .source import FileOptions, Loaded, Record, Request, convert

WGS84 = "EPSG:4326"
CHRONICLE_NAME = re.compile(
    r"^(?P<type>[A-Za-z0-9]+)_(?P<source>[A-Za-z0-9]+)_(?P<id>.+?)_"
    r"(?P<start>\d{8})_(?P<end>\d{8})_(?P<freq>[A-Za-z0-9]+)\.(?P<ext>\w+)$"
)
CHRONICLE_TAIL = re.compile(r"(?:_(?:\d{8}_\d{8}_)?[A-Za-z0-9]+)?\.csv")
"""What may follow the station id in a chronicle name: nothing, a step, or two dates and a step."""
SHAPEFILE_PARTS = (".shp", ".shx", ".dbf", ".prj", ".cpg")


# -- dates and the mask ----------------------------------------------------------------------


def naive_utc(series):
    """Parse dates, convert a zone-aware stamp to UTC, and drop the zone."""
    import pandas as pd

    return pd.to_datetime(series, errors="coerce", utc=True).dt.tz_localize(None)


def parse_datetime_column(series):
    """Parse a column of ISO strings or Unix stamps (ms, then s) to naive UTC, the v2 order."""
    import pandas as pd

    numeric = pd.to_numeric(series, errors="coerce")
    if numeric.notna().any():
        dt_ms = pd.to_datetime(numeric, unit="ms", errors="coerce")
        dt_s = pd.to_datetime(numeric, unit="s", errors="coerce")
        out = dt_ms.where(dt_ms.notna(), dt_s)
        return out.where(out.notna(), naive_utc(series))
    return naive_utc(series)


def mask_wgs84(spec: Any, request: Request, call: Call):
    """The mask of the spec, else the watershed of the request, as a WGS84 polygon. Else None."""
    path = getattr(spec, "mask_path", None)
    if path is not None:
        return _mask_file(call.data_root / path)
    if request.mask is None:
        return None
    if request.crs in (None, WGS84):
        return request.mask
    from pyproj import Transformer
    from shapely.ops import transform

    return transform(
        Transformer.from_crs(request.crs, WGS84, always_xy=True).transform, request.mask
    )


def _mask_file(path: Path):
    """A vector mask file as one WGS84 polygon (a mask with no CRS is taken as WGS84)."""
    if path.suffix.lower() not in (".shp", ".gpkg", ".geojson"):
        raise DataError(
            f"unsupported mask format {path.suffix!r} for {path.name}. Use SHP, GPKG or GeoJSON",
            code="E201",
        )
    import geopandas as gpd

    frame = gpd.read_file(path)
    if frame.empty:
        raise DataError(f"mask {path} holds no feature. Give a mask with a polygon", code="E201")
    if frame.crs is not None and not frame.crs.equals(WGS84):
        frame = frame.to_crs(WGS84)
    return frame.geometry.union_all()


def _inside(records: list[Record], geometry) -> set[str]:
    """The ids of the stations whose location touches the polygon."""
    from pyproj import Transformer
    from shapely.geometry import Point

    moves: dict[str, Any] = {}
    found: set[str] = set()
    for rec in records:
        if rec.x is None:
            continue
        x, y, crs = rec.x, rec.y, rec.crs or WGS84
        if crs != WGS84:
            if crs not in moves:
                moves[crs] = Transformer.from_crs(crs, WGS84, always_xy=True)
            x, y = moves[crs].transform(x, y)
        if geometry.intersects(Point(x, y)):  # a station on the boundary stays
            found.add(str(rec.station_id))
    return found


def warn(message: str) -> None:
    warnings.warn(message, UserWarning, stacklevel=3)


def apply_mask(
    records: list[Record],
    geometry,
    *,
    keep_all: bool,
    refuse_empty: bool,
    variable: str,
    name: str,
    mask: str,
) -> tuple[list[Record], list[str], list[str]]:
    """Drop the stations outside the mask. Returns (kept, dropped lines, warnings).

    A station that was named, or asked for as the nearest one, is kept even outside the mask
    (a piezometer often lies beside the watershed). A listed source whose every station is
    outside is refused, since the variable the user asked for cannot be had.
    """
    if geometry is None or keep_all:
        return records, [], []
    ids = _inside(records, geometry)
    kept = [r for r in records if r.x is None or str(r.station_id) in ids]
    out = sorted({str(r.station_id) for r in records if r.x is not None} - ids)
    if not out:
        return kept, [], []
    if not kept and refuse_empty:
        raise DataError(
            f"{variable}: every station of source '{name}' lies outside the mask {mask}: {out}. "
            "No station is left to load. Name stations inside the mask or change mask_path",
            code="E204",
        )
    message = f"{variable}: {len(out)} station(s) of source '{name}' outside the mask {mask} dropped: {out}."
    if not kept:
        message += " No station of the search lies inside: the variable is empty."
    return kept, [f"{sid}: outside the mask {mask}" for sid in out], [message]


# -- the file chronicle reader -------------------------------------------------------------------


@dataclass(frozen=True)
class Place:
    """A station of a location file."""

    id: str
    x: float
    y: float
    crs: str
    meta: dict


def parse_chronicle_name(name: str) -> dict[str, str] | None:
    """Split `<type>_<source>_<id>_<start>_<end>_<step>.<ext>`, or None."""
    found = CHRONICLE_NAME.match(name)
    return found.groupdict() if found else None


def frequency_of(name: str, default: str = "D") -> str:
    """The step a chronicle name writes (`_D`, `_M`, ...), else `default`."""
    parsed = parse_chronicle_name(name)
    return parsed["freq"] if parsed else default


def _prefixes(variable: str) -> list[str]:
    alias = cache.FILE_PREFIX.get(variable)
    return [variable, alias] if alias and alias != variable else [variable]


def _location_file(folder: Path, variable: str) -> Path:
    """`<variable>_file_LOC.*`, or `_custom_` as the v2 example data name it."""
    for prefix in _prefixes(variable):
        for kind in ("file", "custom"):
            for ext in ("csv", "shp", "gpkg", "geojson"):
                candidate = folder / f"{prefix}_{kind}_LOC.{ext}"
                if candidate.exists():
                    return candidate
    raise NotFoundError(
        f"no {variable}_file_LOC.* (or {variable}_custom_LOC.*) in {folder}. "
        "Add the location file of the stations",
        code="E211",
    )


def _location_parts(loc_file: Path) -> tuple[Path, ...]:
    if loc_file.suffix != ".shp":
        return (loc_file,)
    parts = (loc_file.with_suffix(ext) for ext in SHAPEFILE_PARTS)
    return tuple(p for p in parts if p.is_file())


def read_places(loc_file: Path, spec: FileOptions) -> list[Place]:
    """The stations of a location file. A vector file gives its geometry and its own CRS."""
    import pandas as pd

    vector = loc_file.suffix.lower() in (".shp", ".gpkg", ".geojson")
    if vector:
        import geopandas as gpd

        table = gpd.read_file(loc_file)
        crs = f"EPSG:{table.crs.to_epsg()}" if table.crs else WGS84
    else:
        table = pd.read_csv(loc_file)
    wanted = [spec.col_id] if vector else [spec.col_id, spec.col_x, spec.col_y]
    if any(col not in table.columns for col in wanted):
        raise DataError(
            f"location file {loc_file.name} misses one of the columns {wanted}, its columns are "
            f"{list(table.columns)}. Set col_id, col_x and col_y",
            code="E201",
        )
    places = []
    for _, row in table.iterrows():
        if vector:
            x, y = float(row.geometry.x), float(row.geometry.y)
            meta = {
                k: v for k, v in row.items() if k not in (spec.col_id, "geometry") and pd.notna(v)
            }
        else:
            x, y = float(row[spec.col_x]), float(row[spec.col_y])
            crs = (
                str(row.get(spec.col_crs, spec.default_crs))
                if spec.col_crs in table
                else spec.default_crs
            )
            meta = {
                k: v
                for k, v in row.items()
                if k not in (spec.col_id, spec.col_x, spec.col_y, spec.col_crs)
            }
        places.append(Place(str(row[spec.col_id]), x, y, crs, meta))
    return places


def _chronicle_heads(variable: str, station_id: str) -> list[str]:
    tokens = dict.fromkeys((cache.file_token(station_id), station_id))
    return [
        f"{prefix}_{kind}_{token}"
        for prefix in _prefixes(variable)
        for kind in ("file", "custom")
        for token in tokens
    ]


def _is_chronicle_of(name: str, heads: list[str]) -> bool:
    return any(
        name.startswith(head) and CHRONICLE_TAIL.fullmatch(name[len(head) :]) is not None
        for head in heads
    )


def _covers(name: str, period: tuple[datetime, datetime], *, exactly: bool = False) -> bool:
    """Whether a chronicle named <start>_<end> holds every day of `period`, or just them."""
    parsed = parse_chronicle_name(name)
    if parsed is None:
        return False
    start = datetime.strptime(parsed["start"], "%Y%m%d").date()
    end = datetime.strptime(parsed["end"], "%Y%m%d").date()
    if exactly:
        return start == period[0].date() and end == period[1].date()
    return start <= period[0].date() and end >= period[1].date()


def _first_step(chronicle: Path, col_datetime: str):
    """The spacing of the first dates of a chronicle, None when it has fewer than two."""
    import pandas as pd

    head = pd.read_csv(chronicle, usecols=[col_datetime], nrows=3)
    dates = pd.to_datetime(head[col_datetime], errors="coerce").dropna()
    return pd.Timedelta(dates.diff().dropna().min()) if len(dates) >= 2 else None


def _finest(chronicles: list[Path], col_datetime: str) -> list[Path]:
    """The one chronicle with the finest step when all have the same dates, else all of them."""
    parsed = [parse_chronicle_name(c.name) for c in chronicles]
    if any(p is None for p in parsed) or len({(p["start"], p["end"]) for p in parsed}) != 1:
        return chronicles
    steps = {c: _first_step(c, col_datetime) for c in chronicles}
    if any(step is None for step in steps.values()):
        return chronicles
    chosen = [c for c, step in steps.items() if step == min(steps.values())]
    return chosen if len(chosen) == 1 else chronicles


def find_chronicle(
    folder: Path,
    variable: str,
    station_id: str,
    known_ids: list[str] = (),
    period: tuple[datetime, datetime] | None = None,
    col_datetime: str = "datetime",
) -> Path | None:
    """The one chronicle of a station in a folder, None when it has none.

    A file that also reads as the chronicle of a longer id of `known_ids` (`NANCON_REA` beside
    `NANCON`) belongs to that station. With several chronicles the one whose name says it covers
    the whole `period` is read, then the one with exactly the dates of the period, then the
    finest step among the same dates. Any other tie, or none that covers the run, is refused
    rather than picked by name order.
    """
    heads = _chronicle_heads(variable, station_id)
    token = cache.file_token(station_id)
    longer = [
        _chronicle_heads(variable, other)
        for other in known_ids
        if other != station_id and cache.file_token(other).startswith(f"{token}_")
    ]
    found = sorted(
        c
        for c in folder.glob("*.csv")
        if _is_chronicle_of(c.name, heads) and not any(_is_chronicle_of(c.name, o) for o in longer)
    )
    if len(found) < 2:
        return found[0] if found else None
    covering = [c for c in found if period is not None and _covers(c.name, period)]
    exact = [c for c in covering if _covers(c.name, period, exactly=True)]
    if len(covering) > 1 and len(exact) == 1:
        covering = exact
    if len(covering) > 1:
        covering = _finest(covering, col_datetime)
    if len(covering) == 1:
        return covering[0]
    if period is None:
        why = "Nothing tells which one to read."
    elif covering:
        why = f"{len(covering)} of them cover the run, so nothing tells which one to read."
    else:
        why = f"None covers the run from {period[0]:%Y-%m-%d} to {period[1]:%Y-%m-%d}."
    raise DataError(
        f"{variable}: station {station_id} has {len(found)} chronicles in {folder}: "
        f"{', '.join(c.name for c in found)}. {why} Point the path of the source at the one to read",
        code="E204",
    )


def _read_chronicle_csv(path: Path, spec: FileOptions):
    """A chronicle as a frame with `datetime` (naive UTC) and `value` columns."""
    import pandas as pd

    df = pd.read_csv(path)
    rename = {
        col: name
        for col, name in ((spec.col_datetime, "datetime"), (spec.col_value, "value"))
        if col != name and col in df.columns
    }
    df = df.rename(columns=rename)
    for name, col in (("datetime", spec.col_datetime), ("value", spec.col_value)):
        if name not in df.columns:
            raise DataError(
                f"chronicle {path.name} has no {name} column '{col}', its columns are "
                f"{list(df.columns)}. Set col_{name}",
                code="E201",
            )
    df["datetime"] = parse_datetime_column(df["datetime"])
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    return df


def _station_unit(place: Place, fallback: str | None, default: bool, notes: list[str]) -> str:
    """The unit of a station: its location file wins, else `fallback`, else a refusal.

    `default` is the v2 climate reading, where the fallback is the internal unit, taken as is.
    """
    unit = place.meta.get("unit")
    if unit is not None and str(unit).strip():
        return str(unit).strip()
    if fallback is not None:
        if default:
            notes.append(
                f"station {place.id} has no unit in its location file, its values are taken as "
                f"{fallback} and not converted. Add a 'unit' column to say otherwise"
            )
        else:
            notes.append(
                f"station {place.id} has no unit in its location file, its values are read in "
                f"{fallback}, the source_unit of the entry. Add a 'unit' column to say otherwise"
            )
        return fallback
    raise DataError(
        f"station {place.id!r} has no unit. Add a 'unit' column to the location file, "
        "or set source_unit",
        code="E201",
    )


def read_chronicles(
    spec: FileOptions,
    request: Request,
    call: Call,
    *,
    variable: str,
    unit: str,
    record_variable: str | None = None,
    clamp: tuple[int, int] | None = None,
    expand_constants: bool = True,
    default_unit: str | None = None,
) -> Loaded:
    """Read the chronicles of a folder, or one chronicle, with their location file.

    v2 `ingest/custom_points.py` `load_file_points`. The stations are the ones of the location
    file, narrowed to `spec.station_ids`, and a named station the file does not hold is refused.
    Each value is converted from the unit of its station to `unit`. `clamp` bounds a flow code
    to integers. A chronicle of one row is a constant, expanded to a daily series over the run
    when `expand_constants` and the request has a period. A station outside the mask is dropped,
    unless it was named. The step of each chronicle is `frequency_of(path.name)`. The climate
    files pass `default_unit`, as the v2 did: a station with no unit is read in it, and
    `source_unit` of the entry is left to the grids.
    """
    import pandas as pd

    path = Path(spec.path)
    path = path if path.is_absolute() else call.data_root / path
    named_file = path.is_file()
    if named_file and path.suffix.lower() != ".csv":
        raise DataError(
            f"{variable}: {path.name} is no chronicle. A station source reads a folder of "
            "chronicles or one .csv chronicle",
            code="E204",
        )
    if not named_file and not path.is_dir():
        raise NotFoundError(f"{variable}: data path not found: {path}. Fix path", code="E211")
    folder = path.parent if named_file else path
    loc_file = _location_file(folder, variable)
    places = read_places(loc_file, spec)
    known_ids = [p.id for p in places]
    if spec.station_ids:
        absent = sorted(set(spec.station_ids) - set(known_ids))
        if absent:
            shown = ", ".join(sorted(known_ids)[:10]) + (", ..." if len(known_ids) > 10 else "")
            raise DataError(
                f"{variable}: station_ids declares {absent}, absent from {loc_file.name}. "
                f"Known ids: {shown or '(none)'}. Fix station_ids or the location file",
                code="E204",
            )
        places = [p for p in places if p.id in set(spec.station_ids)]
    if named_file:
        places = [_station_of_file(path, places, variable)]
    period = (request.start, request.end) if request.start and request.end else None
    notes: list[str] = []
    records: list[Record] = []
    for place in places:
        chronicle = (
            path
            if named_file
            else find_chronicle(folder, variable, place.id, known_ids, period, spec.col_datetime)
        )
        if chronicle is None:
            notes.append(f"{variable}: no chronicle for station {place.id}, it is left out")
            continue
        df = _read_chronicle_csv(chronicle, spec)
        if df.empty:
            continue
        if clamp is None:
            fallback = default_unit or spec.source_unit
            source_unit = _station_unit(place, fallback, default_unit is not None, notes)
            declared = str(place.meta.get("unit") or "").strip()
            if (
                default_unit is None
                and spec.source_unit
                and declared
                and declared != spec.source_unit
            ):
                raise DataError(
                    f"station {place.id!r} has unit {declared!r} in its location file and "
                    f"source_unit = {spec.source_unit!r} in the config. Drop one of them, or "
                    "make them agree",
                    code="E201",
                )
            df["value"] = convert(df["value"], source_unit, unit)
        else:
            df["value"] = df["value"].clip(lower=clamp[0], upper=clamp[1]).astype(int)
        if len(df) == 1 and expand_constants and period is not None:
            dates = pd.date_range(start=period[0], end=period[1], freq="D")
            df = pd.DataFrame({"datetime": dates, "value": df.iloc[0]["value"]})
        records.append(
            Record(
                stamps=np.asarray(df["datetime"].to_numpy()).astype("datetime64[s]"),
                values=df["value"].to_numpy(dtype=float),
                unit=unit,
                source="file",
                sha256=sha256_file(chronicle),
                variable=record_variable or variable,
                station_id=place.id,
                x=place.x,
                y=place.y,
                crs=place.crs,
                path=chronicle,
            )
        )
    named = bool(spec.station_ids)
    kept, dropped, mask_notes = apply_mask(
        records,
        mask_wgs84(spec, request, call),
        keep_all=named,
        refuse_empty=True,
        variable=variable,
        name="file",
        mask=Path(spec.mask_path).name if spec.mask_path else "the watershed",
    )
    notes.extend(mask_notes)
    for note in notes:
        warn(note)
    return Loaded(
        variable,
        records=tuple(kept),
        files=(*(r.path for r in kept), *_location_parts(loc_file)),
        dropped=tuple(dropped),
        warnings=tuple(notes),
    )


def _station_of_file(chronicle: Path, places: list[Place], variable: str) -> Place:
    """The one station a named chronicle belongs to."""
    if len(places) != 1:
        ids = ", ".join(p.id for p in places[:10]) or "none"
        raise DataError(
            f"{variable}: {chronicle.name} is the chronicle of one station, and the source reads "
            f"{len(places)} ({ids}). Name its station in station_ids",
            code="E204",
        )
    (place,) = places
    parsed = parse_chronicle_name(chronicle.name)
    if parsed is not None and parsed["id"] not in {place.id, cache.file_token(place.id)}:
        raise DataError(
            f"{variable}: {chronicle.name} is named for station {parsed['id']}, and the source "
            f"reads station {place.id}. Point the path at the chronicle of {place.id}, or set "
            f"station_ids to {parsed['id']}",
            code="E204",
        )
    return place
