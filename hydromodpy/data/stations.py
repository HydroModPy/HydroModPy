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
    naive_utc,
    parse_datetime_column,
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

HUBEAU_PAGE = 20_000
"""Values asked in one request of observations or analyses, the most Hub'Eau gives at once."""
HUBEAU_SEARCH_PAGE = 10_000
"""Stations asked in one search of a Hub'Eau referential."""
STATION_CODE = re.compile(r"^[A-Z]\d{7}(\d{2})?$")


@dataclass(frozen=True)
class Product:
    """One Hub'Eau hydrometry product: a served value times `factor` reaches `unit` (SI)."""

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
        description="Folder of chronicles and its location file, or one .csv.",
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


def _search_box(
    spec: StationSearch, request: Request, call: Call
) -> tuple[float, float, float, float] | None:
    """The WGS84 box the stations are searched in: the mask first, then the request box."""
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
    """Grow a WGS84 box by `radius_km` on each side (approximate)."""
    xmin, ymin, xmax, ymax = box
    deg_lat = radius_km / KM_PER_DEGREE_LAT
    deg_lon = radius_km / (KM_PER_DEGREE_LAT * math.cos(math.radians((ymin + ymax) / 2)))
    return (xmin - deg_lon, ymin - deg_lat, xmax + deg_lon, ymax + deg_lat)


def haversine_km(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    """Great-circle distance in km between two WGS84 points (haversine, mean Earth radius)."""
    dlon, dlat = math.radians(lon2 - lon1), math.radians(lat2 - lat1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    )
    return 2.0 * MEAN_EARTH_RADIUS_M * math.atan2(math.sqrt(a), math.sqrt(1 - a)) / 1000.0


def station_period_overlaps(
    station_start: str | None, station_end: str | None, start: datetime, end: datetime
) -> bool:
    """True unless the service dates of a station show it closed before or opened after the window."""

    def day(value):  # a date that does not parse says nothing, the station stays
        try:
            return datetime.fromisoformat(value[:10]) if value else None
        except (ValueError, TypeError):
            return None

    opened, closed = day(station_start), day(station_end)
    return not (opened is not None and opened > end) and (closed is None or closed >= start)


def _get(call: Call, url: str, params: dict) -> dict | None:
    return http.get_json(call, url, params, timeout=http.network_of(call).station_time_limit)


def _api(call: Call, path: str) -> str:
    """One Hub'Eau API under the address of the service."""
    return f"{http.network_of(call).addresses.hubeau}/{path}"


def _empty_frame():
    import pandas as pd

    return pd.DataFrame(columns=["datetime", "value"])


def _place(info: dict) -> tuple[float, float] | None:
    """(lon, lat) of a station row: its geometry first, then the keys the services use."""
    coords = (info.get("geometry") or {}).get("coordinates") or []
    if len(coords) >= 2:
        return float(coords[0]), float(coords[1])
    lon = info.get("longitude") or info.get("longitude_station") or info.get("x")
    lat = info.get("latitude") or info.get("latitude_station") or info.get("y")
    return None if lon is None or lat is None else (float(lon), float(lat))


def _first_place(call: Call, url: str, params: dict) -> tuple[float, float] | None:
    rows = (_get(call, url, params) or {}).get("data", [])
    return _place(rows[0]) if rows else None


def _record(sid: str, frame, unit: str, variable: str, place) -> Record:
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
    """The stations of a bbox search of one Hub'Eau referential, filtered as the entry asks."""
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
    """Refuse when every named station was dropped; a search that finds nothing only warns."""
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
    """What differs between the four Hub'Eau variables, given to the shared skeleton."""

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
    """The one station closest to `target` (lon, lat). Empty when no station has a location."""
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
    """Find the stations, read each one, report the empty ones, filter by the mask."""
    named = [chain.normalize(s) for s in spec.stations or []]
    box = _search_box(spec, request, call)

    def discover(search_box):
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
    """`@source` for a Hub'Eau entry, plus the record name of `variable_of` when it is given."""

    def wrap(fn):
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
            loaded = wrapped(spec, request, call)
            name = variable_of(spec)
            return replace(loaded, records=tuple(replace(r, variable=name) for r in loaded.records))

        return run

    return wrap


HYDRO_API = "v2/hydrometrie"


def _hydro_id(raw: str) -> str:
    """A site code of 8 characters gets the default sensor suffix 01."""
    cleaned = str(raw).strip()
    return cleaned + "01" if len(cleaned) == 8 else cleaned


def _hydro_chunk(call: Call, sid: str, code: str, product: Product, start: datetime, end: datetime):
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
    """The observations of one station, in parts of `station_request_days` when the period is longer."""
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
    """Hub'Eau hydrometry: the observations of each station, in the SI unit of the product."""
    product = PRODUCTS[spec.product]

    def series(sid, place):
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


PIEZO_API = "v1/niveaux_nappes"
PIEZO_VARIABLE = {"level": "groundwater_level", "depth": "groundwater_depth"}


def _piezo_series(call: Call, bss: str, product: str, start: datetime, end: datetime):
    """The chronicle of one piezometer, asked year by year to stay under the page limit."""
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
    """Hub'Eau piezometry: the chronicle of each piezometer in metres."""

    def series(bss, place):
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


ONDE_API = "v1/ecoulement"


def _onde_series(call: Call, sid: str, start: datetime, end: datetime):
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
    """Hub'Eau ONDE campaigns: the flow state of each station as a code."""
    params = {"code_departement": ",".join(spec.departments)} if spec.departments else None

    def series(sid, place):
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


WQ_RIVER = "v2/qualite_rivieres"
WQ_GROUND = "v1/qualite_nappes"


def _wq_urls(call: Call, site_type: str) -> tuple[str, str]:
    """The analyses and the stations endpoints of river or groundwater quality."""
    if site_type.startswith("river"):
        return f"{_api(call, WQ_RIVER)}/analyse_pc", f"{_api(call, WQ_RIVER)}/station_pc"
    return f"{_api(call, WQ_GROUND)}/analyses", f"{_api(call, WQ_GROUND)}/stations"


def _wq_key(sid: str, river: bool) -> str:
    """The query key of a station code: a river code, a BSS code (with a slash) or a BSS id."""
    return "code_station" if river else "code_bss" if "/" in sid else "bss_id"


def _wq_frame(call: Call, spec: WaterQualityHubeau, sid: str, start: datetime, end: datetime):
    """The analyses of one station, asked year by year, as (datetime, parameter, value, unit)."""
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
    """Hub'Eau water quality: one record per station and parameter. This source keeps no station cache."""
    import pandas as pd

    reject_frozen(
        locked_of(call),
        f"forbids a download: {key_of('water_quality', 'hubeau', None)} is downloaded, and this "
        "source keeps no cache. Use a file source in a frozen run",
    )
    wanted = None if spec.parameters is None else [p.lower() for p in spec.parameters]

    def series(sid, place):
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


def site_of_station(station_id: str) -> str:
    """The site of a station, its code without the two-digit sensor number."""
    cleaned = str(station_id).strip().upper()
    return cleaned[:-2] if len(cleaned) > 8 else cleaned


def published_area_km2(call: Call, station_id: str) -> float | None:
    """The drainage area Hub'Eau publishes for the site of a station, None when it has none (or is unreachable)."""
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


def _file_source(variable: str, record_variable: str, *, clamp=None, expand=True):
    """The `<variable>_file` source: a folder of chronicles, or one chronicle."""

    @source(variable, "file", kind="points")
    def read(spec: StationFile, request: Request, call: Call) -> Loaded:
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
