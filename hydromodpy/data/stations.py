"""Station series: [data.discharge], [data.groundwater_level], [data.flow_state], [data.water_quality].

Each variable has a `hubeau` source (the Hub'Eau web service) and a `file` source (a
folder of chronicles, read by `chronicles.read_chronicles`). The four Hub'Eau chains
share one skeleton, `_stations`. Dates are naive UTC; a served value reaches the SI
unit of its product by one factor.
"""

from __future__ import annotations

import functools
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

import numpy as np
from pydantic import Field, field_validator, model_validator

from hydromodpy.call import Call
from hydromodpy.errors import ConfigError, DataError
from hydromodpy.events import warn
from hydromodpy.options import expert, user

from . import http
from .chronicles import (
    WGS84,
    apply_mask,
    mask_wgs84,
    read_chronicles,
)
from .lock import key_of, locked_of, reject_frozen
from .source import (
    INTERNAL_UNIT,
    FileOptions,
    Loaded,
    Record,
    Request,
    StationSearch,
    Window,
    source,
)
from .tables import naive_utc, parse_datetime_column

# %% constants
HUBEAU_PAGE = 20_000
"""Values asked in one request of observations or analyses, the most Hub'Eau gives at once."""
HUBEAU_SEARCH_PAGE = 10_000
"""Stations asked in one search of a Hub'Eau referential."""
STATION_CODE = re.compile(r"^[A-Z]\d{7}(\d{2})?$")


# %% the Hub'Eau products
@dataclass(frozen=True)
class Product:
    """One Hub'Eau hydrometry product: a served value times `factor` reaches `unit` (SI).

    Parameters
    ----------
    variable : str
        Name of the measured variable.
    unit : str
        SI unit of the values.
    factor : float
        Factor from a served value to `unit`.
    """

    variable: str
    unit: str
    factor: float


PRODUCTS: dict[str, Product] = {
    **{
        n: Product("discharge", "m3/s", 1e-3)
        for n in ("QmnJ", "QmM", "QINnJ", "QINM", "QIXnJ", "QIXM")
    },
    **{n: Product("water_level", "m", 1e-3) for n in ("HIXnJ", "HIXM")},
}

FLOW_CODES: dict[str, int] = {
    "1": 5,
    "1a": 4,
    "1f": 3,
    "2": 2,
    "3": 1,
}  # ONDE code_ecoulement to flow state 1..5


# %% options
class DischargeHubeau(StationSearch):
    """Hub'Eau hydrometry: discharge and stage of the gauging stations."""

    source: Literal["hubeau"]
    product: str = Field(
        "QmnJ",
        description="Hub'Eau code of the series, QmnJ for the daily mean discharge. Others are "
        "QmM, QINnJ, QINM, QIXnJ, QIXM, and HIXnJ, HIXM for the stage.",
    )
    require_observations: bool = expert(
        True, description="Leave out a station whose service dates miss the period."
    )
    max_stations: int | None = user(
        None,
        gt=0,
        unset="every station found",
        examples=[1],
        description="Most stations kept, the ones without data not counted. A longer list of "
        "stations is cut to it.",
    )

    @field_validator("product")
    @classmethod
    def _known_product(cls, product: str) -> str:
        product = "QIXM" if product == "QixM" else product
        if product not in PRODUCTS:
            raise ValueError(
                f"Hub'Eau product {product!r} is not supported. Use one of {', '.join(sorted(PRODUCTS))}."
            )
        return product

    @model_validator(mode="after")
    def _cap_named(self) -> DischargeHubeau:
        """Only the first max_stations of the named stations are read."""
        if self.stations and self.max_stations is not None:
            self.stations = self.stations[: self.max_stations]
        return self


class GroundwaterLevelHubeau(StationSearch):
    """Hub'Eau groundwater levels of the BSS piezometers."""

    source: Literal["hubeau"]
    product: Literal["level", "depth"] = Field(
        examples=["level"],
        description="'level' reads the water table altitude (m NGF), 'depth' its depth below "
        "the ground (m).",
    )
    require_observations: bool = expert(
        True, description="Leave out a piezometer whose measure dates miss the period."
    )
    nearest: bool = expert(
        False, description="Keep only the piezometer nearest to the centre of the domain."
    )


class FlowStateHubeau(StationSearch):
    """Hub'Eau ONDE flow-state campaigns."""

    source: Literal["hubeau"]
    departments: list[str] | None = user(
        None,
        unset="every department of the domain",
        examples=[["35"]],
        description="INSEE department codes that narrow the search.",
    )
    require_observations: bool = expert(
        True, description="Leave out a station that Hub'Eau marks as frozen (gelee)."
    )


class WaterQualityHubeau(StationSearch):
    """Hub'Eau water quality analyses, one record per station and parameter."""

    source: Literal["hubeau"]
    site_type: Literal["river", "piezometer"] = Field(
        "river", description="Whether the analyses of river water or of groundwater are read."
    )
    parameters: list[str] | None = user(
        None,
        unset="every parameter",
        examples=[["nitrates"]],
        description="Names of the parameters to keep, as Hub'Eau writes them. Capitals do not "
        "count.",
    )
    nearest: bool = expert(
        False, description="Keep only the station nearest to the centre of the domain."
    )
    max_stations: int = expert(
        50,
        ge=1,
        le=10_000,
        description="Stations of a search over the domain that are read at most. A larger "
        "number takes more requests.",
    )


class StationFile(FileOptions):
    """A folder of chronicles with their location file, or one chronicle."""

    source: Literal["file"]
    path: Path = Field(
        examples=["data:discharge"],
        description="Folder of chronicles and its location file, or one .csv or .parquet.",
    )


DischargeSource = Annotated[DischargeHubeau | StationFile, Field(discriminator="source")]
GroundwaterLevelSource = Annotated[
    GroundwaterLevelHubeau | StationFile, Field(discriminator="source")
]
FlowStateSource = Annotated[FlowStateHubeau | StationFile, Field(discriminator="source")]
WaterQualitySource = Annotated[WaterQualityHubeau | StationFile, Field(discriminator="source")]


class DischargeData(Window):
    """[data.discharge] the observed discharge of gauging stations."""

    variable: ClassVar[str] = "discharge"

    sources: list[DischargeSource] = Field(
        min_length=1,
        examples=[[{"source": "hubeau", "stations": ["J001401001"]}]],
        description="Where the discharge records come from: Hub'Eau stations or files.",
    )
    area_warning_gap: float = expert(
        0.2,
        ge=0,
        unit="-",
        description="A warning is written when the delineated catchment area and the one "
        "Hub'Eau publishes for the gauge differ by more than this share of the published one.",
    )


class GroundwaterLevelData(Window):
    """[data.groundwater_level] the water table observed in piezometers."""

    variable: ClassVar[str] = "groundwater_level"

    sources: list[GroundwaterLevelSource] = Field(
        min_length=1,
        examples=[[{"source": "hubeau", "product": "level"}]],
        description="Where the groundwater levels come from: Hub'Eau stations or files.",
    )


class FlowStateData(Window):
    """[data.flow_state] whether the streams were seen flowing or dry."""

    variable: ClassVar[str] = "flow_state"

    sources: list[FlowStateSource] = Field(
        min_length=1,
        examples=[[{"source": "hubeau"}]],
        description="Where the flow states of the streams come from: Hub'Eau stations or files.",
    )


class WaterQualityData(Window):
    """[data.water_quality] analyses of river water or groundwater."""

    variable: ClassVar[str] = "water_quality"

    sources: list[WaterQualitySource] = Field(
        min_length=1,
        examples=[[{"source": "hubeau"}]],
        description="Where the water analyses come from: Hub'Eau stations or files.",
    )


# %% the area of a search
def _search_box(
    spec: StationSearch, request: Request, call: Call
) -> tuple[float, float, float, float] | None:
    """The WGS84 box the stations are searched in: the mask first, then the request box.

    Parameters
    ----------
    spec : StationSearch
        Options of the Hub'Eau entry, which may name a mask.
    request : Request
        Request with its mask, box and CRS.
    call : Call
        Bounds, lock, data root and stop flag of the run.

    Returns
    -------
    tuple[float, float, float, float] | None
        Box (xmin, ymin, xmax, ymax) in WGS84, None without mask or box.

    Raises
    ------
    DataError
        When the box has no image in WGS84.
    """
    mask = mask_wgs84(request)
    if mask is not None:
        return tuple(mask.bounds)
    if request.bbox is None:
        return None
    if request.crs in (None, WGS84):
        return tuple(request.bbox)
    from pyproj import Transformer

    box = Transformer.from_crs(request.crs, WGS84, always_xy=True).transform_bounds(*request.bbox)
    if not all(math.isfinite(v) for v in box):
        raise DataError(
            f"the box {request.bbox} of {request.crs} has no image in WGS84. Check the extent",
            code="E207",
        )
    return tuple(box)


MEAN_EARTH_RADIUS_M = 6_371_008.8  # IUGG mean Earth radius, in metres
KM_PER_DEGREE_LAT = MEAN_EARTH_RADIUS_M * math.pi / 180.0 / 1000.0  # one degree of latitude, km


def expand_box(box: tuple, radius_km: float) -> tuple[float, float, float, float]:
    """Grow a WGS84 box by `radius_km` on each side (approximate).

    Parameters
    ----------
    box : tuple
        Box (xmin, ymin, xmax, ymax) in WGS84 degrees. From `data.stations._search_box`.
    radius_km : float
        Distance added on each side, in km. Set in `data.stations._stations`.

    Returns
    -------
    xmin : float
        West edge, in degrees.
    ymin : float
        South edge, in degrees.
    xmax : float
        East edge, in degrees.
    ymax : float
        North edge, in degrees.
    """
    xmin, ymin, xmax, ymax = box
    deg_lat = radius_km / KM_PER_DEGREE_LAT
    deg_lon = radius_km / (KM_PER_DEGREE_LAT * math.cos(math.radians((ymin + ymax) / 2)))
    return (xmin - deg_lon, ymin - deg_lat, xmax + deg_lon, ymax + deg_lat)


def haversine_km(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    """Great-circle distance in km between two WGS84 points (haversine, mean Earth radius).

    Parameters
    ----------
    lon1 : float
        Longitude of the first point, WGS84 degrees. Set in `data.oceanic.sea_level_shom` or
        `data.stations._stations`.
    lat1 : float
        Latitude of the first point, WGS84 degrees. Set in `data.oceanic.sea_level_shom` or
        `data.stations._stations`.
    lon2 : float
        Longitude of the second point, WGS84 degrees. Set in `data.oceanic._find_nearest` or
        `data.stations._keep_nearest`.
    lat2 : float
        Latitude of the second point, WGS84 degrees. Set in `data.oceanic._find_nearest` or
        `data.stations._keep_nearest`.

    Returns
    -------
    float
        Distance in km.
    """
    dlon, dlat = math.radians(lon2 - lon1), math.radians(lat2 - lat1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    )
    return 2.0 * MEAN_EARTH_RADIUS_M * math.atan2(math.sqrt(a), math.sqrt(1 - a)) / 1000.0


def station_period_overlaps(
    station_start: str | None, station_end: str | None, start: datetime, end: datetime
) -> bool:
    """True unless the service dates of a station show it closed before or opened after the window.

    Parameters
    ----------
    station_start : str | None
        Opening date of the station as ISO text, None when unknown. Set in
        `data.stations._discover`.
    station_end : str | None
        Closing date of the station as ISO text, None when unknown. Set in
        `data.stations._discover`.
    start : datetime
        First instant of the period.
    end : datetime
        Last instant of the period.

    Returns
    -------
    bool
        False when the station closed before or opened after the period.
    """

    def day(value):  # a date that does not parse says nothing, the station stays
        """Parse the date part of an ISO text.

        Parameters
        ----------
        value : str or None
            Date as the service writes it. Set in `data.stations._discover`.

        Returns
        -------
        datetime or None
            Parsed date, None when empty or unreadable.
        """
        try:
            return datetime.fromisoformat(value[:10]) if value else None
        except (ValueError, TypeError):
            return None

    opened, closed = day(station_start), day(station_end)
    return not (opened is not None and opened > end) and (closed is None or closed >= start)


# %% one Hub'Eau query
def _get(call: Call, url: str, params: dict) -> dict | None:
    """Send one GET request to Hub'Eau and decode its JSON answer.

    Parameters
    ----------
    call : Call
        Bounds, lock, data root and stop flag of the run.
    url : str
        Address of the endpoint.
    params : dict
        Query parameters.

    Returns
    -------
    dict | None
        Decoded answer, or None.
    """
    return http.get_json(call, url, params, timeout=http.network_of(call).station_time_limit)


def _api(call: Call, path: str) -> str:
    """One Hub'Eau API under the address of the service.

    Parameters
    ----------
    call : Call
        Run context that holds the address of the service.
    path : str
        Path of one Hub'Eau API, such as `data.stations.HYDRO_API`.

    Returns
    -------
    str
        Full URL of the API.
    """
    return f"{http.network_of(call).addresses.hubeau}/{path}"


def _empty_frame():
    """Build a chronicle table without rows.

    Returns
    -------
    pd.DataFrame
        Empty table with the columns datetime and value.
    """
    import pandas as pd

    return pd.DataFrame(columns=["datetime", "value"])


def _place(info: dict) -> tuple[float, float] | None:
    """(lon, lat) of a station row: its geometry first, then the keys the services use.

    Parameters
    ----------
    info : dict
        Station row of a Hub'Eau answer. Set in `data.stations._first_place`.

    Returns
    -------
    tuple[float, float] | None
        Point (longitude, latitude), None when the row has none.
    """
    coords = (info.get("geometry") or {}).get("coordinates") or []
    if len(coords) >= 2:
        return float(coords[0]), float(coords[1])
    lon = info.get("longitude") or info.get("longitude_station") or info.get("x")
    lat = info.get("latitude") or info.get("latitude_station") or info.get("y")
    return None if lon is None or lat is None else (float(lon), float(lat))


def _first_place(call: Call, url: str, params: dict) -> tuple[float, float] | None:
    """Locate the first station that a query returns.

    Parameters
    ----------
    call : Call
        Bounds, lock, data root and stop flag of the run.
    url : str
        Referential endpoint of the stations.
    params : dict
        Query that selects the station. Set in `data.stations._stations.locate`.

    Returns
    -------
    tuple[float, float] | None
        Point (longitude, latitude), None when there is none.
    """
    rows = (_get(call, url, params) or {}).get("data", [])
    return _place(rows[0]) if rows else None


def _record(sid: str, frame, unit: str, variable: str, place) -> Record:
    """Build the record of one Hub'Eau series.

    Parameters
    ----------
    sid : str
        Station code.
    frame : pd.DataFrame
        Columns datetime and value.
    unit : str
        Unit of the values.
    variable : str
        Name of the measured variable.
    place : tuple[float, float] or None
        Station (longitude, latitude) in WGS84, None when unknown.

    Returns
    -------
    Record
        Series with source `hubeau`.
    """
    return Record(
        stamps=np.asarray(frame["datetime"].to_numpy()).astype("datetime64[s]"),
        values=frame["value"].to_numpy(dtype=float),
        unit=unit,
        source="hubeau",
        variable=variable,
        station_id=sid,
        x=None if place is None else float(place[0]),
        y=None if place is None else float(place[1]),
        crs=None if place is None else WGS84,
    )


# %% finding and reading the stations
def _discover(
    call,
    url,
    box,
    request,
    chain: _Chain,
    *,
    id_of,
    dates=None,
    params=None,
    keep=None,
    cap=None,
) -> list[str]:
    """The stations of a bbox search of one Hub'Eau referential, filtered as the entry asks.

    Parameters
    ----------
    call : Call
        Bounds, lock, data root and stop flag of the run.
    url : str
        Referential endpoint of the stations.
    box : tuple or None
        Box (xmin, ymin, xmax, ymax) in WGS84, None for no spatial filter. From
        `data.stations._search_box` or `data.stations.expand_box`.
    request : Request
        Request with its `start` and `end`.
    chain : _Chain
        Description of the Hub'Eau variable, which says whether service dates are checked.
    id_of : Callable
        Function that reads the station id of a row. Set in `data.stations._stations.discover`.
    dates : tuple[str, str] or None, optional
        Keys of the opening and closing dates of a row, None for no check.
    params : dict or None, optional
        Extra query parameters.
    keep : Callable or None, optional
        Extra filter of the rows, None keeps all.
    cap : int or None, optional
        Most stations returned, None for no limit.

    Returns
    -------
    list[str]
        Station ids in the order of the service.
    """
    query: dict = {"size": HUBEAU_SEARCH_PAGE, "format": "json", **(params or {})}
    if box is not None:
        query["bbox"] = ",".join(str(v) for v in box)
    ids: list[str] = []
    for row in (_get(call, url, query) or {}).get("data", []):
        sid = id_of(row)
        if not sid:
            continue
        if (
            chain.require_observations
            and dates is not None
            and not station_period_overlaps(
                row.get(dates[0]), row.get(dates[1]), request.start, request.end
            )
        ):
            continue
        if keep is not None and not keep(row):
            continue
        ids.append(sid)
        if cap is not None and len(ids) >= cap:
            break
    return ids


def _report_dropped(
    variable: str, name: str, *, named, dropped, kept, reason
) -> tuple[list[str], list[str]]:
    """Refuse when every named station was dropped; a search that finds nothing only warns.

    Parameters
    ----------
    variable : str
        Kind of data, written in the message. From `_Chain.variable`.
    name : str
        Source name, written in the message.
    named : list[str]
        Stations named in the entry, empty for a search. Set in `data.stations._stations`.
    dropped : list[str]
        Stations left out. Set in `data.stations._stations`.
    kept : list[Record]
        Records that remain. Set in `data.stations._stations`.
    reason : str
        Why the stations were left out. From `_Chain.reason`.

    Returns
    -------
    notes : list[str]
        One line per dropped station.
    warnings : list[str]
        Warning message, empty when nothing was dropped.

    Raises
    ------
    DataError
        When stations were named and no record remains.
    """
    listed = sorted(set(dropped))
    if not listed:
        return [], []
    if not kept and named:
        raise DataError(
            f"{variable}: every named station of source '{name}' was dropped ({reason}): {[s for s in listed if s in set(named)]}. Check the codes and the window",
            code="E204",
        )
    message = (
        f"{variable}: {len(listed)} station(s) of source '{name}' dropped ({reason}): {listed}."
    )
    if not kept:
        message += " No station of the search lies inside: the variable is empty."
    return [f"{sid}: {reason}" for sid in listed], [message]


@dataclass(frozen=True)
class _Chain:
    """What differs between the four Hub'Eau variables, given to the shared skeleton.

    Parameters
    ----------
    variable : str
        Kind of data.
    stations_url : str
        Referential endpoint that lists and locates the stations.
    id_key : str
        Column of the station id.
    series : Callable
        Function `(sid, place)` that returns the records of a station.
    reason : str
        Text reported for a station without data.
    dates : tuple[str, str] | None, optional
        Service-date columns checked against the period, None for no check.
    params : dict | None, optional
        Extra query parameters of the search.
    keep : Callable[[dict], bool] | None, optional
        Extra row filter of the search.
    id_of : Callable[[dict], str] | None, optional
        Reader of the station id of a search row, None reads `id_key`.
    key_of : Callable[[str], str] | None, optional
        Query key of one station, None uses `id_key`.
    normalize : Callable[[str], str], optional
        Function applied to the named station codes.
    cap : int | None, optional
        Stations kept from a search, those without data do not count.
    search_cap : int | None, optional
        Most stations kept from the referential search.
    require_observations : bool, optional
        True to drop the stations whose service dates miss the period.
    nearest : bool, optional
        True to keep only the station nearest to the centre of the extent.
    """

    variable: str
    stations_url: str  # the referential endpoint that lists and locates the stations
    id_key: str  # its column of the station id
    series: Callable  # (sid, place) -> records
    reason: str
    dates: tuple[str, str] | None = None  # service-date columns checked against the window
    params: dict | None = None  # extra query params of the search
    keep: Callable[[dict], bool] | None = None  # extra row filter of the search
    id_of: Callable[[dict], str] | None = None  # non standard id column of a search row
    key_of: Callable[[str], str] | None = None  # non standard query key of one station
    normalize: Callable[[str], str] = str
    cap: int | None = None  # stations kept from a search, those without data do not count
    search_cap: int | None = None  # rows read from the referential search itself
    require_observations: bool = False  # drop the stations whose service dates miss the window
    nearest: bool = False  # keep only the station nearest to the extent centre


def _keep_nearest(ids: list[str], target: tuple[float, float], locate) -> list[str]:
    """The one station closest to `target` (lon, lat). Empty when no station has a location.

    Parameters
    ----------
    ids : list[str]
        Station ids. Set in `data.stations._stations`.
    target : tuple[float, float]
        Point (longitude, latitude) in WGS84. Set in `data.stations._stations`.
    locate : Callable
        Function that gives the (longitude, latitude) of a station, or None.

    Returns
    -------
    list[str]
        List with the closest station, empty when none has a location.
    """
    best, best_km = None, float("inf")
    for sid in ids:
        place = locate(sid)
        if place is None:
            continue
        km = haversine_km(target[0], target[1], place[0], place[1])
        if km < best_km:
            best, best_km = sid, km
    return [] if best is None else [best]


def _stations(spec: StationSearch, request: Request, call: Call, chain: _Chain) -> Loaded:
    """Find the stations, read each one, report the empty ones, filter by the mask.

    Parameters
    ----------
    spec : StationSearch
        Options of the Hub'Eau entry.
    request : Request
        Request with its mask, box and period.
    call : Call
        Bounds, lock, data root and stop flag of the run.
    chain : _Chain
        Endpoints and filters of the Hub'Eau variable.

    Returns
    -------
    Loaded
        Records of the stations, with the ones left out and the warnings.

    Raises
    ------
    DataError
        When a search has neither mask nor box, or every named station is dropped.
    """
    named = [chain.normalize(s) for s in spec.stations or []]
    box = _search_box(spec, request, call)

    def discover(search_box):
        """Search the stations of the variable in a box.

        Parameters
        ----------
        search_box : tuple or None
            Box (xmin, ymin, xmax, ymax) in WGS84. From `data.stations._search_box` or
            `data.stations.expand_box`.

        Returns
        -------
        list[str]
            Station ids.
        """
        return _discover(
            call,
            chain.stations_url,
            search_box,
            request,
            chain,
            id_of=chain.id_of or (lambda row: row.get(chain.id_key)),
            dates=chain.dates,
            params=chain.params,
            keep=chain.keep,
            cap=chain.search_cap,
        )

    def locate(sid):
        """Locate one station.

        Parameters
        ----------
        sid : str
            Station code.

        Returns
        -------
        tuple or None
            Point (longitude, latitude), None when unknown.
        """
        key = chain.key_of(sid) if chain.key_of else chain.id_key
        return _first_place(call, chain.stations_url, {key: sid, "size": 1, "format": "json"})

    if named:
        ids = named
    else:
        if box is None:
            raise DataError(
                f"{chain.variable}: a Hub'Eau search needs a mask or stations. Give one of them",
                code="E207",
            )
        ids = discover(box)
        if not ids and spec.search_radius:
            ids = discover(expand_box(box, float(spec.search_radius) / 1000.0))
    if chain.nearest and ids and box is not None:
        ids = _keep_nearest(ids, ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2), locate)
    records: list[Record] = []
    empty: list[str] = []
    for sid in ids:
        if chain.cap is not None and not named and len(records) >= chain.cap:
            break
        got = chain.series(sid, locate(sid))
        if got:
            records.extend(got)
        else:
            empty.append(sid)
    dropped, notes = _report_dropped(
        chain.variable, "hubeau", named=named, dropped=empty, kept=records, reason=chain.reason
    )
    kept, dropped_mask, notes_mask = apply_mask(
        records,
        mask_wgs84(request),
        keep_all=bool(named) or chain.nearest,
        refuse_empty=False,
        variable=chain.variable,
        name="hubeau",
        mask=Path(spec.mask).name if spec.mask else "the watershed",
    )
    return Loaded(
        chain.variable,
        records=tuple(kept),
        dropped=(*dropped, *dropped_mask),
        warnings=(*notes, *notes_mask),
    )


def _hubeau(variable: str, variable_of: Callable[[Any], str] | None = None, kind="points"):
    """`@source` for a Hub'Eau entry, plus the record name of `variable_of` when it is given.

    Parameters
    ----------
    variable : str
        Kind of data.
    variable_of : Callable[[Any], str] | None, optional
        Function of the spec that gives the record name, None keeps the records as they are.
    kind : str, optional
        Shape of the answer, given to `data.source.source`.

    Returns
    -------
    Callable
        Decorator of a Hub'Eau source function.
    """

    def wrap(fn):
        """Register one Hub'Eau function as a source.

        Parameters
        ----------
        fn : Callable
            Source function `fn(spec, request, call)`.

        Returns
        -------
        Callable
            Wrapped source function.
        """
        wrapped = source(
            variable,
            "hubeau",
            service="hubeau",
            license="etalab-2.0",
            period="required",
            kind=kind,
            selectors=("extent", "stations"),
        )(fn)
        if variable_of is None:
            return wrapped

        @functools.wraps(wrapped)
        def run(spec, request, call):
            """Run the source and rename its records.

            Parameters
            ----------
            spec : StationSearch
                Options of the Hub'Eau entry.
            request : Request
                Variable, cache folder, box, CRS, mask and period asked.
            call : Call
                Bounds, lock, data root and stop flag of the run.

            Returns
            -------
            Loaded
                Answer whose records carry the name given by `variable_of`.
            """
            loaded = wrapped(spec, request, call)
            name = variable_of(spec)
            return replace(loaded, records=tuple(replace(r, variable=name) for r in loaded.records))

        return run

    return wrap


# %% source: Hub'Eau discharge
HYDRO_API = "v2/hydrometrie"


def _hydro_id(raw: str) -> str:
    """A site code of 8 characters gets the default sensor suffix 01.

    Parameters
    ----------
    raw : str
        Site or station code as written.

    Returns
    -------
    str
        Stripped code, with suffix 01 when it has 8 characters.
    """
    cleaned = str(raw).strip()
    return cleaned + "01" if len(cleaned) == 8 else cleaned


def _hydro_chunk(call: Call, sid: str, code: str, product: Product, start: datetime, end: datetime):
    """Fetch the observations of one station in a single request.

    Parameters
    ----------
    call : Call
        Bounds, lock, data root and stop flag of the run.
    sid : str
        Station code.
    code : str
        Hub'Eau product code, a key of `PRODUCTS`.
    product : Product
        Unit and factor of the product, from `data.stations.PRODUCTS`.
    start : datetime
        First day asked.
    end : datetime
        Last day asked.

    Returns
    -------
    pd.DataFrame
        Columns datetime and value, in the SI unit of the product, sorted.
    """
    import pandas as pd

    payload = _get(
        call,
        f"{_api(call, HYDRO_API)}/obs_elab",
        {
            "code_entite": sid,
            "grandeur_hydro_elab": code,
            "date_debut_obs_elab": start.strftime("%Y-%m-%d"),
            "date_fin_obs_elab": end.strftime("%Y-%m-%d"),
            "size": HUBEAU_PAGE,
            "format": "json",
        },
    )
    raw = [] if payload is None else payload.get("data", [])
    if not raw:
        return _empty_frame()
    df = pd.DataFrame(raw)
    out = pd.DataFrame()
    out["datetime"] = naive_utc(df.get("date_obs_elab", pd.Series(dtype=object)))
    out["value"] = (
        pd.to_numeric(df.get("resultat_obs_elab", pd.Series(dtype=object)), errors="coerce")
        * product.factor
    )
    out = out.dropna(subset=["datetime", "value"])
    return out.sort_values("datetime").reset_index(drop=True)


def _hydro_series(
    call: Call, sid: str, code: str, product: Product, start: datetime, end: datetime
):
    """Fetch the observations of one station.

    A period longer than `station_request_days` is asked in parts.

    Parameters
    ----------
    call : Call
        Bounds, lock, data root and stop flag of the run.
    sid : str
        Station code.
    code : str
        Hub'Eau product code, a key of `PRODUCTS`.
    product : Product
        Unit and factor of the product, from `data.stations.PRODUCTS`.
    start : datetime
        First day asked.
    end : datetime
        Last day asked.

    Returns
    -------
    pd.DataFrame
        Columns datetime and value, in the SI unit of the product.
    """
    import pandas as pd

    network = http.network_of(call)
    days = network.station_request_days
    if (end - start).days + 1 <= days:
        return _hydro_chunk(call, sid, code, product, start, end)
    chunks, current = [], start
    while current <= end:
        chunk_end = min(current + timedelta(days=days - 1), end)
        frame = _hydro_chunk(call, sid, code, product, current, chunk_end)
        if not frame.empty:
            chunks.append(frame)
        current = chunk_end + timedelta(days=1)
        if current <= end:
            time.sleep(network.request_pause)  # the service asks for a pause between big requests
    return pd.concat(chunks, ignore_index=True) if chunks else _empty_frame()


@_hubeau("discharge", lambda spec: PRODUCTS[spec.product].variable)
def discharge_hubeau(spec: DischargeHubeau, request: Request, call: Call) -> Loaded:
    """Hub'Eau hydrometry: the observations of each station, in the SI unit of the product.

    Parameters
    ----------
    spec : DischargeHubeau
        Hub'Eau entry of `[data.discharge]`.
    request : Request
        Variable, cache folder, box, CRS, mask and period asked, from `pipeline.data._request_of`.
    call : Call
        Bounds, lock, data root and stop flag of the run.

    Returns
    -------
    Loaded
        One record per station with data, in the SI unit of the product.
    """
    product = PRODUCTS[spec.product]

    def series(sid, place):
        """Fetch the record of one gauging station.

        Parameters
        ----------
        sid : str
            Station code.
        place : tuple or None
            Station (longitude, latitude) in WGS84.

        Returns
        -------
        list[Record]
            One record, empty when there is no observation.
        """
        frame = _hydro_series(call, sid, spec.product, product, request.start, request.end)
        return [] if frame.empty else [_record(sid, frame, product.unit, product.variable, place)]

    return _stations(
        spec,
        request,
        call,
        _Chain(
            "discharge",
            f"{_api(call, HYDRO_API)}/referentiel/stations",
            "code_station",
            series,
            reason=f"returned no {spec.product} observation between {request.start:%Y-%m-%d} and {request.end:%Y-%m-%d}",
            dates=("date_ouverture_station", "date_fermeture_station"),
            normalize=_hydro_id,
            cap=spec.max_stations,
            require_observations=spec.require_observations,
        ),
    )


# %% source: Hub'Eau groundwater level
PIEZO_API = "v1/niveaux_nappes"
PIEZO_VARIABLE = {"level": "groundwater_level", "depth": "groundwater_depth"}


def _piezo_series(call: Call, bss: str, product: str, start: datetime, end: datetime):
    """The chronicle of one piezometer, asked year by year to stay under the page limit.

    Parameters
    ----------
    call : Call
        Bounds, lock, data root and stop flag of the run.
    bss : str
        BSS code of the piezometer.
    product : str
        "level" for the water table altitude, "depth" for its depth below the ground.
    start : datetime
        First day asked.
    end : datetime
        Last day asked.

    Returns
    -------
    pd.DataFrame
        Columns datetime and value, in m, sorted.
    """
    import pandas as pd

    rows: list[dict] = []
    for year in range(start.year, end.year + 1):
        payload = _get(
            call,
            f"{_api(call, PIEZO_API)}/chroniques",
            {
                "code_bss": bss,
                "date_debut_mesure": max(start, datetime(year, 1, 1)).strftime("%Y-%m-%d"),
                "date_fin_mesure": min(end, datetime(year, 12, 31)).strftime("%Y-%m-%d"),
                "size": HUBEAU_PAGE,
                "format": "json",
            },
        )
        if payload:
            rows.extend(payload.get("data", []))
    if not rows:
        return _empty_frame()
    raw = pd.DataFrame(rows)
    out = pd.DataFrame()
    if "date_mesure" in raw.columns:
        out["datetime"] = parse_datetime_column(raw["date_mesure"])
    elif "timestamp_mesure" in raw.columns:  # milliseconds since 1970, negative before
        out["datetime"] = pd.to_datetime(raw["timestamp_mesure"], unit="ms", errors="coerce")
    else:
        return _empty_frame()
    value_col = "niveau_nappe_eau" if product == "level" else "profondeur_nappe"
    if value_col not in raw.columns:  # a level is not a depth: no data rather than the other one
        return _empty_frame()
    out["value"] = pd.to_numeric(raw[value_col], errors="coerce")
    out = out.dropna(subset=["datetime", "value"])
    return out.sort_values("datetime").reset_index(drop=True)


@_hubeau("groundwater_level", lambda spec: PIEZO_VARIABLE[spec.product])
def groundwater_level_hubeau(spec: GroundwaterLevelHubeau, request: Request, call: Call) -> Loaded:
    """Hub'Eau piezometry: the chronicle of each piezometer in metres.

    Parameters
    ----------
    spec : GroundwaterLevelHubeau
        Hub'Eau entry of `[data.groundwater_level]`.
    request : Request
        Variable, cache folder, box, CRS, mask and period asked, from `pipeline.data._request_of`.
    call : Call
        Bounds, lock, data root and stop flag of the run.

    Returns
    -------
    Loaded
        One record per piezometer with data, in m.
    """

    def series(bss, place):
        """Fetch the record of one piezometer.

        Parameters
        ----------
        bss : str
            BSS code of the piezometer.
        place : tuple or None
            Piezometer (longitude, latitude) in WGS84.

        Returns
        -------
        list[Record]
            One record, empty when there is no observation.
        """
        frame = _piezo_series(call, bss, spec.product, request.start, request.end)
        return (
            [] if frame.empty else [_record(bss, frame, "m", PIEZO_VARIABLE[spec.product], place)]
        )

    return _stations(
        spec,
        request,
        call,
        _Chain(
            "groundwater_level",
            f"{_api(call, PIEZO_API)}/stations",
            "code_bss",
            series,
            reason=f"returned no {spec.product} observation between {request.start:%Y-%m-%d} and {request.end:%Y-%m-%d}",
            dates=("date_debut_mesure", "date_fin_mesure"),
            require_observations=spec.require_observations,
            nearest=spec.nearest,
        ),
    )


# %% source: Hub'Eau flow state
ONDE_API = "v1/ecoulement"


def _onde_series(call: Call, sid: str, start: datetime, end: datetime):
    """Fetch the flow states of one ONDE station.

    Parameters
    ----------
    call : Call
        Bounds, lock, data root and stop flag of the run.
    sid : str
        Station code.
    start : datetime
        First day asked.
    end : datetime
        Last day asked.

    Returns
    -------
    pd.DataFrame
        Columns datetime and value, the value being a flow state from 1 to 5.
    """
    import pandas as pd

    raw = http.pages(
        call,
        f"{_api(call, ONDE_API)}/observations",
        {
            "code_station": sid,
            "date_observation_min": start.strftime("%Y-%m-%d"),
            "date_observation_max": end.strftime("%Y-%m-%d"),
            "format": "json",
        },
        timeout=http.network_of(call).station_time_limit,
    )
    rows = []
    for obs in raw:
        code = FLOW_CODES.get(str(obs.get("code_ecoulement", "")).strip())
        if code is not None:  # "4" (observation impossible) and unknown codes are skipped
            rows.append({"datetime": obs.get("date_observation"), "value": code})
    if not rows:
        return _empty_frame()
    df = pd.DataFrame(rows)
    df["datetime"] = naive_utc(df["datetime"])
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    return df.dropna(subset=["datetime", "value"]).sort_values("datetime").reset_index(drop=True)


@_hubeau("flow_state", lambda spec: "flow_state")
def flow_state_hubeau(spec: FlowStateHubeau, request: Request, call: Call) -> Loaded:
    """Hub'Eau ONDE campaigns: the flow state of each station as a code.

    Parameters
    ----------
    spec : FlowStateHubeau
        Hub'Eau entry of `[data.flow_state]`.
    request : Request
        Variable, cache folder, box, CRS, mask and period asked, from `pipeline.data._request_of`.
    call : Call
        Bounds, lock, data root and stop flag of the run.

    Returns
    -------
    Loaded
        One record of flow state codes per station.
    """
    params = {"code_departement": ",".join(spec.departments)} if spec.departments else None

    def series(sid, place):
        """Fetch the record of one ONDE station.

        Parameters
        ----------
        sid : str
            Station code.
        place : tuple or None
            Station (longitude, latitude) in WGS84.

        Returns
        -------
        list[Record]
            One record, empty when there is no observation.
        """
        frame = _onde_series(call, sid, request.start, request.end)
        return [] if frame.empty else [_record(sid, frame, "code", "flow_state", place)]

    return _stations(
        spec,
        request,
        call,
        _Chain(
            "flow_state",
            f"{_api(call, ONDE_API)}/stations",
            "code_station",
            series,
            reason=f"returned no observations between {request.start:%Y-%m-%d} and {request.end:%Y-%m-%d}",
            params=params,
            keep=(lambda row: (row.get("etat_station") or "").lower() != "gelée")
            if spec.require_observations
            else None,
            require_observations=spec.require_observations,
        ),
    )


# %% source: Hub'Eau water quality
WQ_RIVER = "v2/qualite_rivieres"
WQ_GROUND = "v1/qualite_nappes"


def _wq_urls(call: Call, site_type: str) -> tuple[str, str]:
    """The analyses and the stations endpoints of river or groundwater quality.

    Parameters
    ----------
    call : Call
        Run context that holds the address of the service.
    site_type : str
        "river" or "piezometer". From `WaterQualityHubeau.site_type`.

    Returns
    -------
    analyses : str
        URL of the analyses.
    stations : str
        URL of the stations.
    """
    if site_type.startswith("river"):
        return f"{_api(call, WQ_RIVER)}/analyse_pc", f"{_api(call, WQ_RIVER)}/station_pc"
    return f"{_api(call, WQ_GROUND)}/analyses", f"{_api(call, WQ_GROUND)}/stations"


def _wq_key(sid: str, river: bool) -> str:
    """The query key of a station code: a river code, a BSS code (with a slash) or a BSS id.

    Parameters
    ----------
    sid : str
        Station code.
    river : bool
        True for a river station. Set in `data.stations._wq_frame` or
        `data.stations.water_quality_hubeau`.

    Returns
    -------
    str
        Name of the query parameter.
    """
    return "code_station" if river else "code_bss" if "/" in sid else "bss_id"


def _wq_frame(call: Call, spec: WaterQualityHubeau, sid: str, start: datetime, end: datetime):
    """The analyses of one station, asked year by year, as (datetime, parameter, value, unit).

    Parameters
    ----------
    call : Call
        Bounds, lock, data root and stop flag of the run.
    spec : WaterQualityHubeau
        Hub'Eau entry of `[data.water_quality]`.
    sid : str
        Station code.
    start : datetime
        First day asked.
    end : datetime
        Last day asked.

    Returns
    -------
    tuple
        Table (datetime, parameter, value, unit) and a (longitude, latitude) or None.
    """
    import pandas as pd

    river = spec.site_type.startswith("river")
    rows: list[dict] = []
    for year in range(start.year, end.year + 1):
        params: dict = {"size": HUBEAU_PAGE, "format": "json", _wq_key(sid, river): sid}
        params["date_debut_prelevement"] = max(start, datetime(year, 1, 1)).strftime("%Y-%m-%d")
        params["date_fin_prelevement"] = min(end, datetime(year, 12, 31)).strftime("%Y-%m-%d")
        payload = _get(call, _wq_urls(call, spec.site_type)[0], params)
        found = [] if payload is None else payload.get("data", [])
        if len(found) >= HUBEAU_PAGE:
            warn(
                f"station {sid}, {year}: Hub'Eau gives the first {HUBEAU_PAGE} analyses only, "
                "ask fewer days with start and end"
            )
        rows.extend(found)
    if not rows:
        return pd.DataFrame(), None
    df = pd.DataFrame(rows)

    def first(names):
        """Return the first of the column names that the table holds.

        Parameters
        ----------
        names : tuple[str, ...]
            Candidate names, the preferred one first. Set in `data.stations._wq_frame`.

        Returns
        -------
        str or None
            Column name, None when the table has none.
        """
        return next((c for c in names if c in df.columns), None)

    date_col = first(("date_prelevement", "date_debut_prelevement", "date"))
    value_col = first(("resultat", "valeur"))
    if date_col is None or value_col is None:
        return pd.DataFrame(), None
    unit_col = first(("symbole_unite", "nom_unite", "unite"))
    name_col = "libelle_parametre" if river else "nom_param"
    out = pd.DataFrame(
        {
            "datetime": naive_utc(df[date_col]),
            "parameter": df.get(name_col, df.get("libelle_parametre", pd.Series(dtype=str))),
            "value": pd.to_numeric(df[value_col], errors="coerce"),
            "unit": df[unit_col] if unit_col else "",
        }
    )
    # The coordinates a station that has no entry of its own may carry in its analyses.
    place = next(
        (
            (float(r["longitude"]), float(r["latitude"]))
            for _, r in df.head(5).iterrows()
            if pd.notna(r.get("longitude")) and pd.notna(r.get("latitude"))
        ),
        None,
    )
    return out.dropna(subset=["datetime", "value"]).reset_index(drop=True), place


@_hubeau("water_quality", kind="files")
def water_quality_hubeau(spec: WaterQualityHubeau, request: Request, call: Call) -> Loaded:
    """Hub'Eau water quality: one record per station and parameter. This source keeps no station cache.

    Parameters
    ----------
    spec : WaterQualityHubeau
        Hub'Eau entry of `[data.water_quality]`.
    request : Request
        Variable, cache folder, box, CRS, mask and period asked, from `pipeline.data._request_of`.
    call : Call
        Bounds, lock, data root and stop flag of the run.

    Returns
    -------
    Loaded
        One record per station and parameter, in the unit the service gives.
    """
    import pandas as pd

    reject_frozen(
        locked_of(call),
        f"forbids a download: {key_of('water_quality', 'hubeau', None)} is downloaded, and this "
        "source keeps no cache. Use a file source in a frozen run",
    )
    wanted = None if spec.parameters is None else [p.lower() for p in spec.parameters]

    def series(sid, place):
        """Fetch the records of one station.

        Parameters
        ----------
        sid : str
            Station code.
        place : tuple or None
            Station (longitude, latitude) in WGS84.

        Returns
        -------
        list[Record]
            One record per parameter, empty when there is no analysis.
        """
        raw, found = _wq_frame(call, spec, sid, request.start, request.end)
        place = place or found
        if raw.empty:
            return []
        if wanted is not None:
            raw = raw[raw["parameter"].str.lower().isin(wanted)]
            if raw.empty:
                return []
        records = []
        for name, part in raw.groupby("parameter"):
            ts = part[["datetime", "value"]].sort_values("datetime").reset_index(drop=True)
            unit = part["unit"].iloc[0]
            records.append(_record(sid, ts, str(unit) if pd.notna(unit) else "", str(name), place))
        return records

    river = spec.site_type.startswith("river")
    return _stations(
        spec,
        request,
        call,
        _Chain(
            "water_quality",
            _wq_urls(call, spec.site_type)[1],
            "code_station" if river else "code_bss",
            series,
            reason=f"returned no analyses between {request.start:%Y-%m-%d} and {request.end:%Y-%m-%d}",
            id_of=lambda row: str(
                row.get("code_station" if river else "code_bss", "") or row.get("bss_id", "")
            ).strip(),
            key_of=lambda sid: _wq_key(sid, river),
            search_cap=spec.max_stations,
            nearest=spec.nearest,
        ),
    )


# %% the area a gauge publishes
def site_of_station(station_id: str) -> str:
    """The site of a station, its code without the two-digit sensor number.

    Parameters
    ----------
    station_id : str
        Station or site code. Set in `data.stations.check_gauge_area`.

    Returns
    -------
    str
        Code in upper case without its last two characters when longer than 8.
    """
    cleaned = str(station_id).strip().upper()
    return cleaned[:-2] if len(cleaned) > 8 else cleaned


def published_area_km2(call: Call, station_id: str) -> float | None:
    """Ask Hub'Eau for the drainage area of the site of a station.

    None when it has none or is unreachable.

    Parameters
    ----------
    call : Call
        Run context of the request. Set in `pipeline.data.data_of`.
    station_id : str
        Station or site code. Set in `data.stations.check_gauge_area`.

    Returns
    -------
    float | None
        Drainage area in km2, None when Hub'Eau gives none or cannot be reached.
    """
    try:
        payload = _get(
            call,
            f"{_api(call, HYDRO_API)}/referentiel/sites",
            {"code_site": site_of_station(station_id), "size": 1, "format": "json"},
        )
    except (DataError, ConfigError):  # a refused host or a service that is down
        return None
    rows = (payload or {}).get("data") or []
    try:
        value = float(rows[0].get("surface_bv")) if rows else None
    except (TypeError, ValueError):
        return None
    return value if value is not None and value > 0.0 else None


def gauges_in(call: Call, box: tuple[float, float, float, float]):
    """The discharge stations of a box, with the area the service publishes for their site.

    Parameters
    ----------
    call : Call
        Bounds and network numbers of the requests.
    box : tuple[float, float, float, float]
        Box (xmin, ymin, xmax, ymax) in degrees, WGS 84.

    Returns
    -------
    pandas.DataFrame
        One row per station: `site` and `gauge` (its codes), `name`, `longitude`, `latitude`,
        `opened`, `closed` (dates or NaT) and `area_km2` (nan when unknown).
    """
    import pandas as pd

    asked = {
        "bbox": ",".join(str(v) for v in box),
        "size": HUBEAU_SEARCH_PAGE,
        "format": "json",
    }
    api = f"{_api(call, HYDRO_API)}/referentiel"
    areas = {
        row.get("code_site"): row.get("surface_bv")
        for row in (_get(call, f"{api}/sites", asked) or {}).get("data", [])
    }
    rows = []
    for row in (_get(call, f"{api}/stations", asked) or {}).get("data", []):
        gauge = str(row.get("code_station") or "").strip()
        if not gauge:
            continue
        site = str(row.get("code_site") or site_of_station(gauge)).strip()
        lon, lat = _place(row) or (math.nan, math.nan)
        opened, closed = (
            (row.get(key) or "")[:10] or None
            for key in ("date_ouverture_station", "date_fermeture_station")
        )
        name = " ".join(str(row.get("libelle_station") or "").split())
        rows.append((site, gauge, name, lon, lat, opened, closed, areas.get(site)))
    columns = ["site", "gauge", "name", "longitude", "latitude", "opened", "closed", "area_km2"]
    found = pd.DataFrame(rows, columns=columns)
    for name in ("opened", "closed"):
        found[name] = pd.to_datetime(found[name], errors="coerce")
    found["area_km2"] = pd.to_numeric(found["area_km2"], errors="coerce")
    return found


def check_gauge_area(
    call: Call,
    gauge: str | None,
    delineated_km2: float | None,
    *,
    warn_relative_gap: float = DischargeData.model_fields["area_warning_gap"].default,
) -> float | None:
    """Compare the delineated catchment to the area its gauge publishes; warn on a big gap.

    Returns the signed relative gap (delineated against published), or None when there is
    nothing to compare. It never refuses: an outlet on the wrong branch of a confluence
    gives a gap that a distance to the station cannot show.

    Parameters
    ----------
    call : Call
        Run context of the request. Set in `pipeline.data.data_of`.
    gauge : str | None
        Station code of the gauge, None skips the check. Set in `pipeline.data._check_the_gauge`.
    delineated_km2 : float | None
        Area of the delineated catchment in km2, None skips the check. From `pipeline.data.area_of`.
    warn_relative_gap : float, optional
        Relative gap above which a warning is written, 0.2 for 20 %, set by the key area_warning_gap
        in `[data.discharge]`.

    Returns
    -------
    float | None
        Signed gap (delineated minus published) divided by the published area, None without
        comparison.
    """
    if gauge is None or not delineated_km2 or delineated_km2 <= 0.0:
        return None
    station = str(gauge).strip().upper()
    published = published_area_km2(call, station) if STATION_CODE.match(station) else None
    if published is None:
        return None
    gap = (float(delineated_km2) - published) / published
    if abs(gap) > warn_relative_gap:
        warn(
            f"catchment area disagrees with the gauge: site {site_of_station(station)} has {delineated_km2:.2f} km2 delineated against {published:.2f} km2 published, {gap:+.1%}. Check site.outlet and site.snap_window",
        )
    return gap


# %% source: file
def _file_source(variable: str, record_variable: str, *, clamp=None, expand=True):
    """The `<variable>_file` source: a folder of chronicles, or one chronicle.

    Parameters
    ----------
    variable : str
        Kind of data.
    record_variable : str
        Name given to the records.
    clamp : tuple or None, optional
        Bounds (low, high) passed on to the reader `data.chronicles.read_chronicles`.
    expand : bool, optional
        The `expand_constants` flag passed on to the reader `data.chronicles.read_chronicles`.

    Returns
    -------
    Callable
        Registered `file` source of the variable.
    """

    @source(variable, "file", kind="points")
    def read(spec: StationFile, request: Request, call: Call) -> Loaded:
        """Read the chronicles of the file entry.

        Parameters
        ----------
        spec : StationFile
            File entry of the section, a folder of chronicles or one file.
        request : Request
            Variable, cache folder, box, CRS, mask and period asked.
        call : Call
            Bounds, lock, data root and stop flag of the run.

        Returns
        -------
        Loaded
            Chronicles in the internal unit of the variable.
        """
        return read_chronicles(
            spec,
            request,
            call,
            variable=variable,
            unit=INTERNAL_UNIT[variable],
            record_variable=record_variable,
            clamp=clamp,
            expand_constants=expand,
        )

    return read


# %% registry
SOURCES = {
    "discharge_hubeau": discharge_hubeau,
    "discharge_file": _file_source("discharge", "discharge"),
    "groundwater_level_hubeau": groundwater_level_hubeau,
    "groundwater_level_file": _file_source("groundwater_level", "groundwater_level"),
    "flow_state_hubeau": flow_state_hubeau,
    "flow_state_file": _file_source("flow_state", "flow_state", clamp=(1, 5), expand=False),
    "water_quality_hubeau": water_quality_hubeau,
    "water_quality_file": _file_source("water_quality", "water_quality"),
}

SECTIONS = {
    "discharge": DischargeData,
    "groundwater_level": GroundwaterLevelData,
    "flow_state": FlowStateData,
    "water_quality": WaterQualityData,
}
