"""The chronicles of a file source: dates, the station mask, and the folder reader.

`read_chronicles` reads a folder of chronicles or one table. The place of each station comes
from `locations` of the entry, else from the location file beside the chronicles. The station series and the climate files read theirs through it. Dates are
naive UTC: a zone-aware stamp is converted to UTC, then the zone is dropped.
"""

from __future__ import annotations

import re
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
from .tables import TABLES, read_dates, read_numbers, read_table, refuse_mixed_series

# %% constants
WGS84 = "EPSG:4326"
CHRONICLE_NAME = re.compile(
    r"^(?P<type>[A-Za-z0-9]+)_(?P<source>[A-Za-z0-9]+)_(?P<id>.+?)_"
    r"(?P<start>\d{8})_(?P<end>\d{8})_(?P<freq>[A-Za-z0-9]+)\.(?P<ext>\w+)$"
)
CHRONICLE_TAIL = re.compile(r"(?:_(?:\d{8}_\d{8}_)?[A-Za-z0-9]+)?\.(?:csv|parquet)")
"""What may follow the station id in a chronicle name: nothing, a step, or dates and a step."""
SHAPEFILE_PARTS = (".shp", ".shx", ".dbf", ".prj", ".cpg")


# %% the mask over the stations
def mask_wgs84(request: Request):
    """The mask of the request as a WGS84 polygon, or None.

    Parameters
    ----------
    request : Request
        Request of the source, whose mask is in its CRS.

    Returns
    -------
    shapely geometry
        Mask in WGS 84, or None.
    """
    if request.mask is None:
        return None
    if request.crs in (None, WGS84):
        return request.mask
    from pyproj import Transformer
    from shapely.ops import transform

    return transform(
        Transformer.from_crs(request.crs, WGS84, always_xy=True).transform, request.mask
    )


def _inside(records: list[Record], geometry) -> set[str]:
    """The ids of the stations whose location touches the polygon.

    Parameters
    ----------
    records : list[Record]
        Series of the stations. One without location is not counted. Set in
        `data.chronicles.read_chronicles` or `data.stations._stations`.
    geometry : shapely geometry
        Mask in WGS 84, from `data.chronicles.mask_wgs84`.

    Returns
    -------
    set[str]
        Ids of the stations inside the mask or on its boundary.
    """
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

    A station that was named, or asked for as the nearest one, is kept even outside
    the mask (a piezometer often lies beside the watershed). The other stations outside
    it are dropped with a warning. When none is left, `refuse_empty` refuses E204: it
    holds for the files of an observation variable, which the user listed. A search over
    an extent (Hub'Eau) only finds candidates, so it warns and answers empty, as does an
    optional file source (the sea level, refused later if a boundary needs it).

    Parameters
    ----------
    records : list[Record]
        Series of the stations, one without location is kept. Set in
        `data.chronicles.read_chronicles` or `data.stations._stations`.
    geometry : shapely geometry
        Mask in WGS 84, None for no mask, from `data.chronicles.mask_wgs84`.
    keep_all : bool
        Keep every station, for named or nearest ones. Set in `data.chronicles.read_chronicles` or
        `data.stations._stations`.
    refuse_empty : bool
        Refuse when no station is left.
    variable : str
        Variable being read, for the messages.
    name : str
        Name of the source, for the messages.
    mask : str
        Name of the mask, for the messages. Set in `data.chronicles.read_chronicles` or
        `data.stations._stations`.

    Returns
    -------
    kept : list[Record]
        Series of the stations kept.
    dropped : list[str]
        One line per station left out.
    warnings : list[str]
        Messages about the stations left out.

    Raises
    ------
    DataError
        When no station is left and `refuse_empty` is set.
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
            f"{variable}: every station of source '{name}' lies outside the mask {mask}: {out}. Name stations inside the mask or change mask",
            code="E204",
        )
    message = f"{variable}: {len(out)} station(s) of source '{name}' outside the mask {mask} dropped: {out}."
    if not kept:
        message += " No station lies inside: the variable is empty."
    return kept, [f"{sid}: outside the mask {mask}" for sid in out], [message]


# %% names and places of the stations
@dataclass(frozen=True)
class Place:
    """A station of a location file.

    Parameters
    ----------
    id : str
        Id of the station.
    x : float
        First coordinate, in the units of `crs`.
    y : float
        Second coordinate, in the units of `crs`.
    crs : str
        CRS of the coordinates.
    meta : dict
        Other filled columns of the location file.
    """

    id: str
    x: float
    y: float
    crs: str
    meta: dict


def parse_chronicle_name(name: str) -> dict[str, str] | None:
    """Split `<type>_<source>_<id>_<start>_<end>_<step>.<ext>`, or None.

    Parameters
    ----------
    name : str
        File name of a chronicle.

    Returns
    -------
    dict[str, str] | None
        Parts `type`, `source`, `id`, `start`, `end`, `freq` and `ext`, or None.
    """
    found = CHRONICLE_NAME.match(name)
    return found.groupdict() if found else None


def _prefixes(variable: str) -> list[str]:
    """Give the file prefixes of a variable.

    Parameters
    ----------
    variable : str
        Name of the variable.

    Returns
    -------
    list[str]
        The name, then its alias of `data.cache.FILE_PREFIX` if any.
    """
    alias = cache.FILE_PREFIX.get(variable)
    return [variable, alias] if alias and alias != variable else [variable]


def _location_file(folder: Path, variable: str) -> Path:
    """The location file of a folder of chronicles.

    `<variable>_file_LOC.*` or `<variable>_custom_LOC.*`, else the only `*_file_LOC.*` or
    `*_custom_LOC.*` of the folder, else its only `*_LOC.*`. The chronicles then start as
    the location file does, so a folder keeps the prefix its author gave it.

    Parameters
    ----------
    folder : Path
        Folder of the chronicles. Set in `data.chronicles.read_chronicles` or
        `data.lock.data_user_files.add`.
    variable : str
        Name of the variable.

    Returns
    -------
    Path
        Path of the location file.

    Raises
    ------
    NotFoundError
        When the folder has no location file that can be chosen.
    """
    extensions = ("csv", "shp", "gpkg", "geojson")
    for prefix in _prefixes(variable):
        for kind in ("file", "custom"):
            for ext in extensions:
                candidate = folder / f"{prefix}_{kind}_LOC.{ext}"
                if candidate.exists():
                    return candidate
    for pattern in ("*_file_LOC", "*_custom_LOC", "*_LOC"):
        found = [
            p
            for ext in extensions
            for p in sorted(folder.glob(f"{pattern}.{ext}"))
            if "EXAMPLE" not in p.stem.upper()
        ]
        if len(found) == 1:
            return found[0]
    raise NotFoundError(
        f"no {variable}_file_LOC.* (or *_LOC.*) in {folder}. Add the location file of the stations",
        code="E211",
    )


def _loc_prefix(loc_file: Path) -> str | None:
    """The prefix before `_file_LOC` or `_custom_LOC` in a location file name, or None.

    Parameters
    ----------
    loc_file : Path
        Location file, from `data.chronicles._location_file`.

    Returns
    -------
    str | None
        Prefix, or None.
    """
    stem = loc_file.stem
    for tail in ("_file_LOC", "_custom_LOC"):
        if stem.endswith(tail):
            return stem[: -len(tail)]
    return None


def _location_parts(loc_file: Path) -> tuple[Path, ...]:
    """Give the files that make up a location file.

    Parameters
    ----------
    loc_file : Path
        Location file, from `data.chronicles._location_file`.

    Returns
    -------
    tuple[Path, ...]
        The file, or the existing parts of a shapefile.
    """
    if loc_file.suffix != ".shp":
        return (loc_file,)
    return tuple(p for p in (loc_file.with_suffix(e) for e in SHAPEFILE_PARTS) if p.is_file())


def files_beside(path: Path, variable: str) -> tuple[Path, ...]:
    """The location file a single chronicle is read with, empty for any other file.

    Parameters
    ----------
    path : Path
        File read alone or as a chronicle. Set in `data.lock.data_user_files.add`.
    variable : str
        Name of the variable.

    Returns
    -------
    tuple[Path, ...]
        Files of the location file.
    """
    if path.suffix.lower() not in TABLES:
        return ()
    try:
        return _location_parts(_location_file(path.parent, variable))
    except NotFoundError:
        return ()  # a table of another kind, which is read alone


def read_places(loc_file: Path, spec: FileOptions) -> list[Place]:
    """The stations of a location file. A vector file gives its geometry and its own CRS.

    Parameters
    ----------
    loc_file : Path
        CSV or vector location file, from `data.chronicles._location_file`.
    spec : FileOptions
        Column names and default CRS, from `[data.<variable>]`.

    Returns
    -------
    list[Place]
        One place per row, in WGS 84 when the file gives no CRS.

    Raises
    ------
    DataError
        When a wanted column is missing.
    """
    import pandas as pd

    vector = loc_file.suffix.lower() in (".shp", ".gpkg", ".geojson")
    if vector:
        import geopandas as gpd

        table = gpd.read_file(loc_file)
        crs = f"EPSG:{table.crs.to_epsg()}" if table.crs else WGS84
    else:
        table, decimal = read_table(
            loc_file, (spec.id_column, spec.x_column, spec.y_column), text=(spec.id_column,)
        )
    wanted = [spec.id_column] if vector else [spec.id_column, spec.x_column, spec.y_column]
    if any(col not in table.columns for col in wanted):
        raise DataError(
            f"location file {loc_file.name} misses one of the columns {wanted}, its columns are {list(table.columns)}. Set id_column, x_column and y_column",
            code="E201",
        )
    if not vector:
        for col in (spec.x_column, spec.y_column):
            table[col] = read_numbers(table[col], loc_file, decimal=spec.decimal or decimal)
    skip = (
        {spec.id_column, "geometry"}
        if vector
        else {spec.id_column, spec.x_column, spec.y_column, spec.crs_column}
    )
    fallback_crs = spec.crs or WGS84
    places = []
    for _, row in table.iterrows():
        if vector:
            x, y = float(row.geometry.x), float(row.geometry.y)
        else:
            x, y = float(row[spec.x_column]), float(row[spec.y_column])
            crs = (
                str(row.get(spec.crs_column, fallback_crs))
                if spec.crs_column in table
                else fallback_crs
            )
        meta = {k: v for k, v in row.items() if k not in skip and pd.notna(v)}
        places.append(Place(str(row[spec.id_column]), x, y, crs, meta))
    return places


def check_places(places: list[Place], variable: str) -> None:
    """Refuse a station whose coordinates cannot be in its CRS.

    A location file without a CRS is read in WGS 84, so metres would pass for degrees and the
    station would leave the mask without the reason.

    Parameters
    ----------
    places : list[Place]
        Stations of the location file, from `data.chronicles.read_places`.
    variable : str
        Name of the variable, for the messages.

    Raises
    ------
    DataError
        When a CRS cannot be read, or a geographic CRS gets coordinates that are not degrees.
    """
    from pyproj import CRS
    from pyproj.exceptions import CRSError

    for place in places:
        at = f"{variable}: station {place.id} at ({place.x:g}, {place.y:g})"
        try:
            geographic = CRS.from_user_input(place.crs).is_geographic
        except CRSError as error:
            raise DataError(
                f"{at} has the CRS {place.crs!r}, which PROJ cannot read. Fix the CRS of the station",
                code="E201",
            ) from error
        if geographic and not (abs(place.x) <= 180 and abs(place.y) <= 90):
            raise DataError(
                f"{at} is not in degrees, and its CRS is {place.crs}. Give the CRS of the "
                "coordinates in crs, or in the CRS column of the location file",
                code="E201",
            )


# %% finding the chronicle of a station
def _chronicle_heads(variable: str, station_id: str, extra_prefix: str | None = None) -> list[str]:
    """List the starts a chronicle name of a station may have.

    Parameters
    ----------
    variable : str
        Name of the variable.
    station_id : str
        Id of the station. Set in `data.chronicles.find_chronicle` or
        `data.chronicles.read_chronicles`.
    extra_prefix : str | None, optional
        Prefix of the location file, from `data.chronicles._loc_prefix`.

    Returns
    -------
    list[str]
        Every `<prefix>_<file or custom>_<id>`.
    """
    tokens = dict.fromkeys((cache.file_token(station_id), station_id))
    prefixes = list(
        dict.fromkeys((*_prefixes(variable), *([extra_prefix] if extra_prefix else ())))
    )
    return [
        f"{prefix}_{kind}_{token}"
        for prefix in prefixes
        for kind in ("file", "custom")
        for token in tokens
    ]


def _is_chronicle_of(name: str, heads: list[str]) -> bool:
    """Tell whether a file name is a chronicle of a station.

    Parameters
    ----------
    name : str
        File name. Set in `data.chronicles.find_chronicle`.
    heads : list[str]
        Starts allowed for the station, from `data.chronicles._chronicle_heads`.

    Returns
    -------
    bool
        True when a head is followed by an allowed tail.
    """
    return any(
        name.startswith(head) and CHRONICLE_TAIL.fullmatch(name[len(head) :]) is not None
        for head in heads
    )


def _covers(name: str, period: tuple[datetime, datetime], *, exactly: bool = False) -> bool:
    """Whether a chronicle named <start>_<end> holds every day of `period`, or just them.

    Parameters
    ----------
    name : str
        File name of a chronicle. Set in `data.chronicles.find_chronicle`.
    period : tuple[datetime, datetime]
        First and last instant of the run. Set in `data.chronicles.read_chronicles`.
    exactly : bool, optional
        Ask for the same two days, not only a superset.

    Returns
    -------
    bool
        False when the name carries no dates.
    """
    parsed = parse_chronicle_name(name)
    if parsed is None:
        return False
    start = datetime.strptime(parsed["start"], "%Y%m%d").date()
    end = datetime.strptime(parsed["end"], "%Y%m%d").date()
    if exactly:
        return start == period[0].date() and end == period[1].date()
    return start <= period[0].date() and end >= period[1].date()


def _dates_as_text(spec: FileOptions) -> tuple[str, ...]:
    """The date column when a format reads it, so that `01022016` keeps its first zero.

    Parameters
    ----------
    spec : FileOptions
        Names of the columns and format of the dates, from `[data.<variable>]`.

    Returns
    -------
    tuple[str, ...]
        Columns to read as text.
    """
    return () if spec.date_format is None else (spec.date_column,)


def _first_step(chronicle: Path, spec: FileOptions):
    """The spacing of the first dates of a chronicle, None when it has fewer than two.

    Parameters
    ----------
    chronicle : Path
        File of a chronicle. Set in `data.chronicles._finest`.
    spec : FileOptions
        Name and format of its dates, from `[data.<variable>]`.

    Returns
    -------
    pandas.Timedelta
        Smallest step between its first three dates, or None.
    """
    import pandas as pd

    table, _ = read_table(chronicle, (spec.date_column,), _dates_as_text(spec))
    if spec.date_column not in table:
        return None
    dates = read_dates(table[spec.date_column], chronicle, spec.date_format).iloc[:3]
    return pd.Timedelta(dates.diff().dropna().min()) if len(dates) >= 2 else None


def _finest(chronicles: list[Path], spec: FileOptions) -> list[Path]:
    """The one chronicle with the finest step when all have the same dates, else all of them.

    Parameters
    ----------
    chronicles : list[Path]
        Candidate chronicles of one station. Set in `data.chronicles.find_chronicle`.
    spec : FileOptions
        Name and format of their dates, from `[data.<variable>]`.

    Returns
    -------
    list[Path]
        The finest one alone, or all of them.
    """
    parsed = [parse_chronicle_name(c.name) for c in chronicles]
    if any(p is None for p in parsed) or len({(p["start"], p["end"]) for p in parsed}) != 1:
        return chronicles
    steps = {c: _first_step(c, spec) for c in chronicles}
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
    spec: FileOptions = FileOptions(),
    extra_prefix: str | None = None,
) -> Path | None:
    """The one chronicle of a station in a folder, None when it has none.

    A file that also reads as the chronicle of a longer id of `known_ids` (`NANCON_REA`
    beside `NANCON`) belongs to that station. With several chronicles, the one whose
    name says it covers the whole `period` is read, then the one with exactly the dates
    of the period, then the finest step among the same dates. Any other tie is refused
    rather than picked by name order. A station with no such name reads `<id>.csv` or
    `<id>.parquet`.

    Parameters
    ----------
    folder : Path
        Folder of the chronicles. Set in `data.chronicles.read_chronicles`.
    variable : str
        Name of the variable.
    station_id : str
        Id of the station. Set in `data.chronicles.read_chronicles`.
    known_ids : list[str], optional
        Ids of all the stations, from `data.chronicles.read_places`.
    period : tuple[datetime, datetime] | None, optional
        First and last instant of the run, None when it has no period. Set in
        `data.chronicles.read_chronicles`.
    spec : FileOptions, optional
        Name and format of the dates of a chronicle, from `[data.<variable>]`.
    extra_prefix : str | None, optional
        Prefix of the location file, from `data.chronicles._loc_prefix`.

    Returns
    -------
    Path | None
        Path of the chronicle, or None.

    Raises
    ------
    DataError
        When several chronicles remain and nothing tells which one to read.
    """
    heads = _chronicle_heads(variable, station_id, extra_prefix)
    token = cache.file_token(station_id)
    longer = [
        _chronicle_heads(variable, other, extra_prefix)
        for other in known_ids
        if other != station_id and cache.file_token(other).startswith(f"{token}_")
    ]
    found = sorted(
        c
        for suffix in TABLES
        for c in folder.glob(f"*{suffix}")
        if _is_chronicle_of(c.name, heads) and not any(_is_chronicle_of(c.name, o) for o in longer)
    )
    if not found:
        plain = dict.fromkeys(f"{t}{s}" for t in (station_id, token) for s in TABLES)
        found = [folder / name for name in plain if "/" not in name and (folder / name).is_file()]
    if len(found) < 2:
        return found[0] if found else None
    covering = [c for c in found if period is not None and _covers(c.name, period)]
    exact = [c for c in covering if _covers(c.name, period, exactly=True)]
    if len(covering) > 1 and len(exact) == 1:
        covering = exact
    if len(covering) > 1:
        covering = _finest(covering, spec)
    if len(covering) == 1:
        return covering[0]
    if period is None:
        why = "Nothing tells which one to read."
    elif covering:
        why = f"{len(covering)} of them cover the run, so nothing tells which one to read."
    else:
        why = f"None covers the run from {period[0]:%Y-%m-%d} to {period[1]:%Y-%m-%d}."
    raise DataError(
        f"{variable}: station {station_id} has {len(found)} chronicles in {folder}: {', '.join(c.name for c in found)}. {why} Point the path of the source at the one to read",
        code="E204",
    )


# %% reading
def _read_chronicle_table(path: Path, spec: FileOptions):
    """A chronicle as a frame with `datetime` (naive UTC) and `value` columns.

    A table of several stations also gives the `station` of each row.

    Parameters
    ----------
    path : Path
        CSV or Parquet file of a chronicle. Set in `data.chronicles.read_chronicles`.
    spec : FileOptions
        Names of the columns and how they are written, from `[data.<variable>]`.

    Returns
    -------
    pandas.DataFrame
        Chronicle, NaN where the value is empty or `nodata`.

    Raises
    ------
    DataError
        When a column is missing, a date or a value cannot be read, or the table holds several
        series and `station_column` is not set.
    """
    import pandas as pd

    columns = [
        ("datetime", "date_column", spec.date_column),
        ("value", "value_column", spec.value_column),
    ]
    if spec.station_column is not None:
        columns.append(("station", "station_column", spec.station_column))
    names = [col for _, _, col in columns]
    df, decimal = read_table(path, names, (*_dates_as_text(spec), *names[2:]))
    for name, key, col in columns:
        if col not in df.columns:
            raise DataError(
                f"chronicle {path.name} has no {name} column '{col}', its columns are {list(df.columns)}. Set {key}",
                code="E201",
            )
    if spec.station_column is None:
        refuse_mixed_series(df, spec.date_column, spec.value_column, spec.id_column, path)
    out = {
        "datetime": read_dates(df[spec.date_column], path, spec.date_format),
        "value": read_numbers(
            df[spec.value_column], path, decimal=spec.decimal or decimal, nodata=spec.nodata
        ),
    }
    if spec.station_column is not None:
        out["station"] = df[spec.station_column].str.strip()
    return pd.DataFrame(out)


def _places_of(spec: FileOptions, folder: Path, variable: str) -> tuple[list[Place], Path | None]:
    """The stations of an entry, from its `locations`, else from the location file of the folder.

    Parameters
    ----------
    spec : FileOptions
        Entry of `[data.<variable>]`.
    folder : Path
        Folder of the chronicles. Set in `data.chronicles.read_chronicles`.
    variable : str
        Name of the variable.

    Returns
    -------
    places : list[Place]
        One place per station.
    loc_file : Path | None
        Location file read, None when the entry gives the places.

    Raises
    ------
    NotFoundError
        When neither gives a place.
    """
    if spec.locations is None:
        try:
            loc_file = _location_file(folder, variable)
        except NotFoundError as error:
            raise NotFoundError(
                f"{variable}: no location file (*_LOC.csv) in {folder}. Add it, or write the "
                "stations in the entry: locations = { id, x, y, crs, unit }",
                code="E211",
            ) from error
        return read_places(loc_file, spec), loc_file
    places = [
        Place(
            one.id,
            one.x,
            one.y,
            one.crs or spec.crs or WGS84,
            {k: v for k, v in (("unit", one.unit), ("file", one.file)) if v is not None},
        )
        for one in spec.locations
    ]
    return places, None


def _file_of(place: Place, folder: Path, variable: str) -> Path | None:
    """The chronicle a place names in its `file`, None when it names none.

    Parameters
    ----------
    place : Place
        Station, from `data.chronicles._places_of`.
    folder : Path
        Folder of the chronicles. Set in `data.chronicles.read_chronicles`.
    variable : str
        Name of the variable, for the messages.

    Returns
    -------
    Path | None
        File of the chronicle.

    Raises
    ------
    DataError
        When the name leaves the folder or is no table.
    NotFoundError
        When the file is missing.
    """
    name = str(place.meta.get("file") or "").strip()
    if not name:
        return None
    path = folder / name
    if Path(name).name != name or path.suffix.lower() not in TABLES:
        raise DataError(
            f"{variable}: station {place.id} has file {name!r}. Give the name of a .csv or a "
            f".parquet of {folder}",
            code="E204",
        )
    if not path.is_file():
        raise NotFoundError(
            f"{variable}: no file {name} of station {place.id} in {folder}. Fix file", code="E211"
        )
    return path


def _station_unit(place: Place, written: str | None, default: str | None, notes: list[str]) -> str:
    """The unit of a station: the one of its location file, else the `written` one of the entry.

    The two must agree. With neither, `default` with a note, else a refusal.

    Parameters
    ----------
    place : Place
        Station, from `data.chronicles.read_places`.
    written : str | None
        Unit of the entry `[data.<variable>]`, None when it gives none. From `FileOptions.unit`.
    default : str | None
        Unit assumed when neither gives one, None to refuse.
    notes : list[str]
        List that receives a note when `default` is used. Set in `data.chronicles.read_chronicles`.

    Returns
    -------
    str
        Unit of the values of the station.

    Raises
    ------
    DataError
        When the two units differ, or none is known and `default` is None.
    """
    unit = str(place.meta.get("unit") or "").strip()
    if unit and written and unit != written:
        raise DataError(
            f"station {place.id!r} has unit {unit!r} in its location file and unit = {written!r} in the config. Make them agree",
            code="E201",
        )
    if unit or written:
        return unit or written
    if default is not None:
        notes.append(
            f"station {place.id} has no unit in its location file, its values are read in {default}. Add a 'unit' column to say otherwise"
        )
        return default
    raise DataError(
        f"station {place.id!r} has no unit. Add a 'unit' column to the location file, or set unit",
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
    refuse_empty: bool = True,
) -> Loaded:
    """Read the chronicles of a folder, or one table, with the places of their stations.

    A table with `station_column` set holds the series of several stations. The stations are
    the ones of `locations`, else of the location file, narrowed to `spec.stations`; a
    named station the file does not hold is refused. Each value is converted from the
    unit of its station to `unit`. `clamp` bounds a flow code to integers. A one-row
    chronicle is a constant, expanded to a daily series over the run when
    `expand_constants` and the request has a period. The station mask and
    `refuse_empty` follow `apply_mask`. A station with no unit is read in `unit` of the
    entry, else in `default_unit` (the climate files pass the internal unit), else refused.
    A location file that says another unit than the entry is refused.

    Parameters
    ----------
    spec : FileOptions
        Path, stations, columns, unit and mask of the source, from `[data.<variable>]`.
    request : Request
        Mask, CRS and period asked.
    call : Call
        Its root resolves a relative path.
    variable : str
        Name of the variable, used in the file names.
    unit : str
        Unit the values are converted to.
    record_variable : str | None, optional
        Variable written in the records, None for `variable`.
    clamp : tuple[int, int] | None, optional
        Lower and upper integers of a flow code, which is then not converted.
    expand_constants : bool, optional
        Turn a one-row chronicle into a daily series over the period.
    default_unit : str | None, optional
        Unit of a station that gives none.
    refuse_empty : bool, optional
        Refuse when no station is left inside the mask.

    Returns
    -------
    Loaded
        Series of the stations kept, the files read, the dropped lines and the warnings.

    Raises
    ------
    DataError
        When the path, a station, a column, a unit or a CRS is refused.
    NotFoundError
        When the path or the location file is missing.
    """
    import pandas as pd

    path = Path(spec.path)
    where = "the location file" if spec.locations is None else "locations"
    path = path if path.is_absolute() else call.root / path
    named_file = path.is_file()
    if named_file and path.suffix.lower() not in TABLES:
        raise DataError(
            f"{variable}: {path.name} is no chronicle. A station source reads a folder of chronicles, one .csv or one .parquet",
            code="E204",
        )
    if not named_file and not path.is_dir():
        raise NotFoundError(f"{variable}: data path not found: {path}. Fix path", code="E211")
    if spec.station_column is not None and not named_file:
        raise DataError(
            f"{variable}: station_column goes with one table of several stations, and {path} is a folder. Point path at the table",
            code="E204",
        )
    folder = path.parent if named_file else path
    places, loc_file = _places_of(spec, folder, variable)
    extra_prefix = None if loc_file is None else _loc_prefix(loc_file)
    known_ids = [p.id for p in places]
    if spec.stations:
        absent = sorted(set(spec.stations) - set(known_ids))
        if absent:
            shown = ", ".join(sorted(known_ids)[:10]) + (", ..." if len(known_ids) > 10 else "")
            raise DataError(
                f"{variable}: stations declares {absent}, absent from {where if loc_file is None else loc_file.name}. Known ids: {shown or '(none)'}. Fix stations or {where}",
                code="E204",
            )
        places = [p for p in places if p.id in set(spec.stations)]
    long_table = _read_chronicle_table(path, spec) if spec.station_column is not None else None
    if named_file and long_table is None:
        places = [_station_of_file(path, places, variable)]
    period = (request.start, request.end) if request.start and request.end else None
    check_places(places, variable)
    notes: list[str] = []
    records: list[Record] = []
    for place in places:
        chronicle = (
            path
            if named_file
            else _file_of(place, folder, variable)
            or find_chronicle(folder, variable, place.id, known_ids, period, spec, extra_prefix)
        )
        if chronicle is None:
            notes.append(
                f"{variable}: no chronicle for station {place.id}, it is left out. Name it {cache.file_token(place.id)}.csv, or give its file in {where}"
            )
            continue
        if long_table is None:
            df = _read_chronicle_table(chronicle, spec)
        else:
            df = long_table[long_table["station"] == place.id]
        if df.empty:
            notes.append(f"{variable}: {chronicle.name} has no row for station {place.id}")
            continue
        df = df.copy()
        if clamp is None:
            source_unit = _station_unit(place, spec.unit, default_unit, notes)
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
    kept, dropped, mask_notes = apply_mask(
        records,
        mask_wgs84(request),
        keep_all=bool(spec.stations),
        refuse_empty=refuse_empty,
        variable=variable,
        name="file",
        mask=Path(spec.mask).name if spec.mask else "the watershed",
    )
    notes.extend(mask_notes)
    return Loaded(
        variable,
        records=tuple(kept),
        files=(
            *dict.fromkeys(r.path for r in kept),
            *(() if loc_file is None else _location_parts(loc_file)),
        ),
        dropped=tuple(dropped),
        warnings=tuple(notes),
    )


def _station_of_file(chronicle: Path, places: list[Place], variable: str) -> Place:
    """The one station a named chronicle belongs to.

    Parameters
    ----------
    chronicle : Path
        CSV file named as the path of the source. Set in `data.chronicles.read_chronicles`.
    places : list[Place]
        Stations still selected, from `data.chronicles.read_places`.
    variable : str
        Name of the variable, for the messages.

    Returns
    -------
    Place
        The single station.

    Raises
    ------
    DataError
        When several stations are selected, or the file is named for another one.
    """
    if len(places) != 1:
        ids = ", ".join(p.id for p in places[:10]) or "none"
        raise DataError(
            f"{variable}: {chronicle.name} is the chronicle of one station, and the source reads {len(places)} ({ids}). Name its station in stations",
            code="E204",
        )
    (place,) = places
    parsed = parse_chronicle_name(chronicle.name)
    if parsed is not None and parsed["id"] not in {place.id, cache.file_token(place.id)}:
        raise DataError(
            f"{variable}: {chronicle.name} is named for station {parsed['id']}, and the source reads station {place.id}. Point the path at the chronicle of {place.id}, or set stations to {parsed['id']}",
            code="E204",
        )
    return place
