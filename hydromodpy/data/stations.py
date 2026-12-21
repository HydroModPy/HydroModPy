"""Station series, [data.hydrometry], [data.piezometry], [data.intermittency], [data.water_quality].

Each variable has two sources, `hubeau` (the Hub'Eau web service) and `file` (a folder of
chronicles or one chronicle). The four Hub'Eau chains share one skeleton, `_stations`: find the
stations (named, or in the search box, with the fallback radius and the nearest one), read the
location and the series of each, report the stations left out, and filter by the mask. The file
chronicle reader `read_chronicles` is public, the other families of station series use it too.

Dates are naive UTC. A zone-aware stamp is converted to UTC, then made naive. The v2 dropped the
zone and kept the wall clock, which shifts a stamp written `+02:00` by two hours. UTC is the one
reading that does not depend on where the file was written.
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
from typing import Annotated, Any, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hydromodpy.call import Call
from hydromodpy.errors import ConfigError, DataError

from . import http
from .chronicles import (
    WGS84,
    apply_mask,
    mask_wgs84,
    naive_utc,
    parse_datetime_column,
    read_chronicles,
    warn,
)
from .lock import locked_of, reject_frozen_download
from .source import (
    INTERNAL_UNIT,
    FileOptions,
    Loaded,
    Record,
    Request,
    StationName,
    Window,
    source,
)

HUBEAU = "https://hubeau.eaufrance.fr/api"
TIMEOUT_S = 60.0
MAX_DAYS_PER_CHUNK = 20_000
DEFAULT_WARN_RELATIVE_GAP = 0.20
STATION_CODE = re.compile(r"^[A-Z]\d{7}(\d{2})?$")


@dataclass(frozen=True)
class Product:
    """One Hub'Eau hydrometry product. A served value is divided by `divisor` to reach `unit`.

    The division by 1000 is kept as a division, so each product keeps the float the v2 wrote.
    """

    variable: str
    served_unit: str
    unit: str
    divisor: int


PRODUCTS: dict[str, Product] = {
    **{
        name: Product("discharge", "l/s", "m3/s", 1000)
        for name in ("QmnJ", "QmM", "QINnJ", "QINM", "QIXnJ", "QIXM")
    },
    **{name: Product("water_level", "mm", "m", 1000) for name in ("HIXnJ", "HIXM")},
}

# ONDE `code_ecoulement` to the flow code 1 (dry) to 5 (flowing). "4" is no observation.
FLOW_CODES: dict[str, int] = {"1": 5, "1a": 4, "1f": 3, "2": 2, "3": 1}


# -- options -------------------------------------------------------------------------------------


class HubeauOptions(BaseModel):
    """What the four Hub'Eau entries share: which stations, and where to look for them."""

    model_config = ConfigDict(extra="forbid")

    station_ids: list[StationName] | None = Field(
        None, description="Stations to read. Unset: the stations inside the extent of the run."
    )
    extent: Literal["watershed", "study_area"] | None = Field(
        None, description="Search the project extent. Only whether it is set matters."
    )
    force_refresh: bool = Field(False, description="Download again instead of reading the cache.")
    mask_path: Path | None = Field(
        None, description="Mask of the search box and of the stations kept. Default: watershed."
    )
    fallback_search_radius_km: float | None = Field(
        None, gt=0.0, description="Radius (km) the box grows by when it holds no station."
    )


class HydrometryHubeau(HubeauOptions):
    """Hub'Eau hydrometry: discharge and stage of the gauging stations."""

    source: Literal["hubeau"]
    product: str = Field("QmnJ", description="Hub'Eau variable code, one of PRODUCTS.")
    require_observations: bool = Field(
        True, description="Drop the stations whose service dates miss the window, before download."
    )
    max_stations: int | None = Field(
        None,
        gt=0,
        description="Stations to keep. The stations without data do not count. Caps station_ids too.",
    )

    @field_validator("product")
    @classmethod
    def _known_product(cls, product: str) -> str:
        product = "QIXM" if product == "QixM" else product
        if product not in PRODUCTS:
            allowed = ", ".join(f"'{p}'" for p in sorted(PRODUCTS))
            raise ValueError(f"Hub'Eau product {product!r} is not supported. Use one of {allowed}.")
        return product

    @model_validator(mode="after")
    def _cap_named(self) -> HydrometryHubeau:
        if self.station_ids and self.max_stations is not None:
            self.station_ids = self.station_ids[: self.max_stations]
        return self


class PiezometryHubeau(HubeauOptions):
    """Hub'Eau groundwater levels of the BSS piezometers."""

    source: Literal["hubeau"]
    product: Literal["level", "depth"] = Field(description="'level' (m NGF) or 'depth' (m).")
    require_observations: bool = Field(
        True, description="Drop the piezometers whose measure dates miss the window."
    )
    nearest: bool = Field(
        False, description="Keep only the piezometer nearest to the extent centre."
    )


class IntermittencyHubeau(HubeauOptions):
    """Hub'Eau ONDE flow-state campaigns."""

    source: Literal["hubeau"]
    code_departement: list[str] | None = Field(
        None, description="INSEE department codes that narrow the search of the stations."
    )
    require_observations: bool = Field(True, description="Drop the stations marked frozen.")


class WaterQualityHubeau(HubeauOptions):
    """Hub'Eau water quality analyses, one record per station and parameter."""

    source: Literal["hubeau"]
    site_type: Literal["river", "piezometer"] = Field(
        "river", description="'river' (qualite_rivieres) or 'piezometer' (qualite_nappes)."
    )
    parameters: list[str] | None = Field(
        None, description="Parameters to keep, compared in lower case. Unset: all of them."
    )
    nearest: bool = Field(False, description="Keep only the station nearest to the extent centre.")


class StationFile(FileOptions):
    """A folder of chronicles with their location file, or one chronicle."""

    source: Literal["file"]
    path: Path = Field(description="Folder of chronicles and its location file, or one .csv.")


HydrometrySource = Annotated[HydrometryHubeau | StationFile, Field(discriminator="source")]
PiezometrySource = Annotated[PiezometryHubeau | StationFile, Field(discriminator="source")]
IntermittencySource = Annotated[IntermittencyHubeau | StationFile, Field(discriminator="source")]
WaterQualitySource = Annotated[WaterQualityHubeau | StationFile, Field(discriminator="source")]


class HydrometryData(Window):
    """[data.hydrometry]"""

    sources: list[HydrometrySource] = Field(min_length=1, description="At least one source.")


class PiezometryData(Window):
    """[data.piezometry]"""

    sources: list[PiezometrySource] = Field(min_length=1, description="At least one source.")


class IntermittencyData(Window):
    """[data.intermittency]"""

    sources: list[IntermittencySource] = Field(min_length=1, description="At least one source.")


class WaterQualityData(Window):
    """[data.water_quality]. Without dates the window falls back to the overview of the run."""

    sources: list[WaterQualitySource] = Field(min_length=1, description="At least one source.")


def _search_box(
    spec: Any, request: Request, call: Call
) -> tuple[float, float, float, float] | None:
    """The WGS84 box the stations are searched in: the mask first, then the request box."""
    mask = mask_wgs84(spec, request, call)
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


def expand_box(box: tuple, radius_km: float) -> tuple[float, float, float, float]:
    """Grow a WGS84 box by `radius_km` on each side (approximate)."""
    xmin, ymin, xmax, ymax = box
    deg_lat = radius_km / 111.0
    deg_lon = radius_km / (111.0 * math.cos(math.radians((ymin + ymax) / 2)))
    return (xmin - deg_lon, ymin - deg_lat, xmax + deg_lon, ymax + deg_lat)


def haversine_km(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    """Great-circle distance in km."""
    dlon, dlat = math.radians(lon2 - lon1), math.radians(lat2 - lat1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    )
    return 6371.0 * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


# -- the Hub'Eau skeleton ------------------------------------------------------------------------


def _get(call: Call, url: str, params: dict) -> dict | None:
    return http.get_json(call, url, params, timeout=TIMEOUT_S)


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


def _report_dropped(
    variable: str,
    name: str,
    *,
    named: list[str],
    dropped: list[str],
    kept: list[Record],
    reason: str,
) -> tuple[list[str], list[str]]:
    """The lines and the warning for the stations that answered nothing, or the refusal.

    Every named station dropped is refused, since a calibration scored against nothing still
    reports a number. A search that finds no data only warns.
    """
    listed = sorted(set(dropped))
    if not listed:
        return [], []
    named_dropped = [sid for sid in listed if sid in set(named)]
    if not kept and named:
        raise DataError(
            f"{variable}: every named station of source '{name}' was dropped ({reason}): "
            f"{named_dropped}. No station is left to load. Check the codes and the window",
            code="E204",
        )
    message = (
        f"{variable}: {len(listed)} station(s) of source '{name}' dropped ({reason}): {listed}."
    )
    if not kept:
        message += " No station of the search lies inside: the variable is empty."
    if named_dropped:
        message += f" Named in station_ids and dropped all the same: {named_dropped}."
    return [f"{sid}: {reason}" for sid in listed], [message]


@dataclass(frozen=True)
class _Chain:
    """What differs between the four Hub'Eau variables, given to the shared skeleton."""

    variable: str
    discover: Callable[[tuple], list[str]]
    locate: Callable[[str], tuple[float, float] | None]
    series: Callable[[str, tuple[float, float] | None], list[Record]]
    reason: str
    normalize: Callable[[str], str] = str
    cap: int | None = None  # stations kept from a search, none for named stations


def _stations(spec: Any, request: Request, call: Call, chain: _Chain) -> Loaded:
    """Find the stations, read each one, report the empty ones, filter by the mask."""
    named = [chain.normalize(s) for s in spec.station_ids or []]
    box = _search_box(spec, request, call)
    if named:
        ids = named
    else:
        if box is None:
            raise DataError(
                f"{chain.variable}: a Hub'Eau search needs an extent or station_ids. "
                "Give one of them",
                code="E207",
            )
        ids = chain.discover(box)
        if not ids and spec.fallback_search_radius_km:
            ids = chain.discover(expand_box(box, spec.fallback_search_radius_km))
    nearest = getattr(spec, "nearest", False)
    if nearest and ids and box is not None:
        ids = _keep_nearest(ids, ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2), chain.locate)
    records: list[Record] = []
    empty: list[str] = []
    for sid in ids:
        if chain.cap is not None and not named and len(records) >= chain.cap:
            break
        got = chain.series(sid, chain.locate(sid))
        if got:
            records.extend(got)
        else:
            empty.append(sid)
    dropped, notes = _report_dropped(
        chain.variable,
        "hubeau",
        named=named,
        dropped=empty,
        kept=records,
        reason=chain.reason,
    )
    mask_lines = apply_mask(
        records,
        mask_wgs84(spec, request, call),
        keep_all=bool(named) or nearest,
        refuse_empty=False,
        variable=chain.variable,
        name="hubeau",
        mask=Path(spec.mask_path).name if spec.mask_path else "the watershed",
    )
    records = mask_lines[0]
    for note in (*notes, *mask_lines[2]):
        warn(note)
    return Loaded(
        chain.variable,
        records=tuple(records),
        dropped=(*dropped, *mask_lines[1]),
        warnings=(*notes, *mask_lines[2]),
    )


def _keep_nearest(ids: list[str], target: tuple[float, float], locate) -> list[str]:
    """The one station closest to `target` (lon, lat). None when no station has a location."""
    best, best_km = None, float("inf")
    for sid in ids:
        place = locate(sid)
        if place is None:
            continue
        km = haversine_km(target[0], target[1], place[0], place[1])
        if km < best_km:
            best, best_km = sid, km
    return [] if best is None else [best]


def _station_records(sid: str, frame, unit: str, variable: str, place) -> list[Record]:
    """The record of a station series, in a list. Empty when the series is."""
    return [] if frame.empty else [_record(sid, frame, unit, variable, place)]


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


def _empty_frame():
    import pandas as pd

    return pd.DataFrame(columns=["datetime", "value"])


def _place(info: dict) -> tuple[float, float] | None:
    """(lon, lat) of a station row: its geometry first, then the keys the four services use."""
    coords = (info.get("geometry") or {}).get("coordinates") or []
    if len(coords) >= 2:
        return float(coords[0]), float(coords[1])
    lon = info.get("longitude") or info.get("longitude_station") or info.get("x")
    lat = info.get("latitude") or info.get("latitude_station") or info.get("y")
    return None if lon is None or lat is None else (float(lon), float(lat))


def _first_place(call: Call, url: str, params: dict) -> tuple[float, float] | None:
    rows = (_get(call, url, params) or {}).get("data", [])
    return _place(rows[0]) if rows else None


def _hubeau(variable: str, variable_of: Callable[[Any], str] | None = None, kind="points"):
    """`@source` for a Hub'Eau entry, plus the record name of `variable_of` when it is given.

    The wrapper of `@source` names a cached record after its section, so the name of the record
    (`discharge` for a gauge) is set here, for a cached record as for a fresh one.
    """

    def wrap(fn):
        wrapped = source(
            variable,
            "hubeau",
            period="required",
            kind=kind,
            selectors=("extent", "station_ids"),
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


# -- hydrometry ----------------------------------------------------------------------------------

HYDRO_API = f"{HUBEAU}/v2/hydrometrie"


def _hydro_id(raw: str) -> str:
    """A site code of 8 characters gets the default sensor suffix 01."""
    cleaned = str(raw).strip()
    return cleaned + "01" if len(cleaned) == 8 else cleaned


def _hydro_discover(call: Call, spec: HydrometryHubeau, request: Request, box: tuple) -> list[str]:
    payload = _get(
        call,
        f"{HYDRO_API}/referentiel/stations",
        {"bbox": ",".join(str(v) for v in box), "size": 10_000, "format": "json"},
    )
    if payload is None:
        return []
    ids = []
    for row in payload.get("data", []):
        if not row.get("code_station"):
            continue
        if spec.require_observations and not station_period_overlaps(
            row.get("date_ouverture_station"),
            row.get("date_fermeture_station"),
            request.start,
            request.end,
        ):
            continue
        ids.append(str(row["code_station"]))
    return ids


def _hydro_chunk(call: Call, sid: str, product: str, start: datetime, end: datetime):
    import pandas as pd

    payload = _get(
        call,
        f"{HYDRO_API}/obs_elab",
        {
            "code_entite": sid,
            "grandeur_hydro_elab": product,
            "date_debut_obs_elab": start.strftime("%Y-%m-%d"),
            "date_fin_obs_elab": end.strftime("%Y-%m-%d"),
            "size": 20_000,
            "format": "json",
        },
    )
    raw = [] if payload is None else payload.get("data", [])
    if not raw:
        return _empty_frame()
    df = pd.DataFrame(raw)
    date_col = df["date_obs_elab"] if "date_obs_elab" in df.columns else pd.Series(dtype=object)
    value_col = (
        df["resultat_obs_elab"] if "resultat_obs_elab" in df.columns else pd.Series(dtype=object)
    )
    out = pd.DataFrame()
    out["datetime"] = naive_utc(date_col)
    out["value"] = pd.to_numeric(value_col, errors="coerce")
    out["value"] = out["value"] / PRODUCTS[product].divisor  # a division keeps the v2 bits
    out = out.dropna(subset=["datetime", "value"])
    return out.sort_values("datetime").reset_index(drop=True)


def _hydro_series(call: Call, sid: str, product: str, start: datetime, end: datetime):
    """The observations of one station, in chunks when the window is longer than 20 000 days."""
    import pandas as pd

    if (end - start).days + 1 <= MAX_DAYS_PER_CHUNK:
        return _hydro_chunk(call, sid, product, start, end)
    chunks, current = [], start
    while current <= end:
        chunk_end = min(current + timedelta(days=MAX_DAYS_PER_CHUNK - 1), end)
        frame = _hydro_chunk(call, sid, product, current, chunk_end)
        if not frame.empty:
            chunks.append(frame)
        current = chunk_end + timedelta(days=1)
        if current <= end:
            time.sleep(0.5)  # the service asks for a pause between big requests
    return pd.concat(chunks, ignore_index=True) if chunks else _empty_frame()


@_hubeau("hydrometry", lambda spec: PRODUCTS[spec.product].variable)
def hydrometry_hubeau(spec: HydrometryHubeau, request: Request, call: Call) -> Loaded:
    """Hub'Eau hydrometry, v2 `hydrometry/apis/hubeau.py` `fetch`.

    The pipeline passes `request.bbox` only when `station_ids` is empty, the wrapper refuses both.
    """
    product = PRODUCTS[spec.product]

    def locate(sid):
        return _first_place(
            call,
            f"{HYDRO_API}/referentiel/stations",
            {"code_station": sid, "size": 1, "format": "json"},
        )

    def series(sid, place):
        frame = _hydro_series(call, sid, spec.product, request.start, request.end)
        return _station_records(sid, frame, product.unit, product.variable, place)

    return _stations(
        spec,
        request,
        call,
        _Chain(
            "hydrometry",
            lambda box: _hydro_discover(call, spec, request, box),
            locate,
            series,
            reason=f"returned no {spec.product} observation between {request.start:%Y-%m-%d} and {request.end:%Y-%m-%d}",
            normalize=_hydro_id,
            cap=spec.max_stations,
        ),
    )


# -- piezometry ----------------------------------------------------------------------------------

PIEZO_API = f"{HUBEAU}/v1/niveaux_nappes"
PIEZO_VARIABLE = {"level": "groundwater_level", "depth": "groundwater_depth"}


def _piezo_discover(call: Call, spec: PiezometryHubeau, request: Request, box: tuple) -> list[str]:
    payload = _get(
        call,
        f"{PIEZO_API}/stations",
        {"bbox": ",".join(str(v) for v in box), "size": 10_000, "format": "json"},
    )
    ids = []
    for row in [] if payload is None else payload.get("data", []):
        if not row.get("code_bss"):
            continue
        if spec.require_observations and not station_period_overlaps(
            row.get("date_debut_mesure"), row.get("date_fin_mesure"), request.start, request.end
        ):
            continue
        ids.append(str(row["code_bss"]))
    return ids


def _piezo_series(call: Call, bss: str, product: str, start: datetime, end: datetime):
    """The chronicle of one piezometer, asked year by year to stay under the page limit."""
    import pandas as pd

    rows: list[dict] = []
    for year in range(start.year, end.year + 1):
        payload = _get(
            call,
            f"{PIEZO_API}/chroniques",
            {
                "code_bss": bss,
                "date_debut_mesure": max(start, datetime(year, 1, 1)).strftime("%Y-%m-%d"),
                "date_fin_mesure": min(end, datetime(year, 12, 31)).strftime("%Y-%m-%d"),
                "size": 20_000,
                "format": "json",
            },
        )
        if payload:
            rows.extend(payload.get("data", []))
    if not rows:
        return _empty_frame()
    raw = pd.DataFrame(rows)
    out = pd.DataFrame()
    for col in ("date_mesure", "timestamp_mesure"):
        if col in raw.columns:
            out["datetime"] = parse_datetime_column(raw[col])
            break
    if "datetime" not in out.columns:
        return _empty_frame()
    if product == "level" and "niveau_nappe_eau" in raw.columns:
        out["value"] = pd.to_numeric(raw["niveau_nappe_eau"], errors="coerce")
    elif product == "depth" and "profondeur_nappe" in raw.columns:
        out["value"] = pd.to_numeric(raw["profondeur_nappe"], errors="coerce")
    else:  # the other column is better than nothing, as the v2 reads it
        for col in ("niveau_nappe_eau", "profondeur_nappe"):
            if col in raw.columns:
                out["value"] = pd.to_numeric(raw[col], errors="coerce")
                break
    if "value" not in out.columns:
        return _empty_frame()
    out = out.dropna(subset=["datetime", "value"])
    return out.sort_values("datetime").reset_index(drop=True)


@_hubeau("piezometry", lambda spec: PIEZO_VARIABLE[spec.product])
def piezometry_hubeau(spec: PiezometryHubeau, request: Request, call: Call) -> Loaded:
    """Hub'Eau piezometry, v2 `piezometry/apis/hubeau.py` `fetch`."""

    def series(bss, place):
        frame = _piezo_series(call, bss, spec.product, request.start, request.end)
        return _station_records(bss, frame, "m", PIEZO_VARIABLE[spec.product], place)

    return _stations(
        spec,
        request,
        call,
        _Chain(
            "piezometry",
            lambda box: _piezo_discover(call, spec, request, box),
            lambda bss: _first_place(
                call,
                f"{PIEZO_API}/stations",
                {"code_bss": bss, "size": 1, "format": "json"},
            ),
            series,
            reason=f"returned no {spec.product} observation between {request.start:%Y-%m-%d} and {request.end:%Y-%m-%d}",
        ),
    )


# -- intermittency (ONDE) ------------------------------------------------------------------------

ONDE_API = f"{HUBEAU}/v1/ecoulement"


def _onde_discover(call: Call, spec: IntermittencyHubeau, box: tuple | None) -> list[str]:
    params: dict = {"size": 10_000, "format": "json"}
    if box is not None:
        params["bbox"] = ",".join(str(v) for v in box)
    if spec.code_departement:
        params["code_departement"] = ",".join(spec.code_departement)
    payload = _get(call, f"{ONDE_API}/stations", params)
    ids = []
    for row in [] if payload is None else payload.get("data", []):
        if not row.get("code_station"):
            continue
        state = row.get("etat_station", "")
        if spec.require_observations and state and state.lower() == "gelée":
            continue
        ids.append(str(row["code_station"]))
    return ids


def _onde_series(call: Call, sid: str, start: datetime, end: datetime):
    import pandas as pd

    raw = http.pages(
        call,
        f"{ONDE_API}/observations",
        {
            "code_station": sid,
            "date_observation_min": start.strftime("%Y-%m-%d"),
            "date_observation_max": end.strftime("%Y-%m-%d"),
            "format": "json",
        },
        size=1000,
        timeout=TIMEOUT_S,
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


@_hubeau("intermittency", lambda spec: "flow_state")
def intermittency_hubeau(spec: IntermittencyHubeau, request: Request, call: Call) -> Loaded:
    """Hub'Eau ONDE campaigns, v2 `intermittency/apis/hubeau.py` `fetch`.

    `code_departement` narrows the search of the box. The v2 also turned it into a box through
    a table of departments, which the target does not carry, so it needs the extent of the run.
    """

    def series(sid, place):
        frame = _onde_series(call, sid, request.start, request.end)
        return _station_records(sid, frame, "code", "flow_state", place)

    return _stations(
        spec,
        request,
        call,
        _Chain(
            "intermittency",
            lambda box: _onde_discover(call, spec, box),
            lambda sid: _first_place(
                call,
                f"{ONDE_API}/stations",
                {"code_station": sid, "size": 1, "format": "json"},
            ),
            series,
            reason=f"returned no observations between {request.start:%Y-%m-%d} and {request.end:%Y-%m-%d}",
        ),
    )


# -- water quality -------------------------------------------------------------------------------

WQ_RIVER = f"{HUBEAU}/v2/qualite_rivieres"
WQ_GROUND = f"{HUBEAU}/v1/qualite_nappes"
WQ_MAX_STATIONS = 50


def _wq_urls(site_type: str) -> tuple[str, str]:
    """The analyses and the stations endpoints of river or groundwater quality."""
    return (
        (f"{WQ_RIVER}/analyse_pc", f"{WQ_RIVER}/station_pc")
        if site_type.startswith("river")
        else (f"{WQ_GROUND}/analyses", f"{WQ_GROUND}/stations")
    )


def _wq_key(sid: str, river: bool) -> str:
    """The query key of a station code: a river code, a BSS code (with a slash) or a BSS id."""
    return "code_station" if river else "code_bss" if "/" in sid else "bss_id"


def _wq_discover(call: Call, spec: WaterQualityHubeau, box: tuple) -> list[str]:
    river = spec.site_type.startswith("river")
    payload = _get(
        call,
        _wq_urls(spec.site_type)[1],
        {
            "bbox": f"{box[0]},{box[1]},{box[2]},{box[3]}",
            "size": min(WQ_MAX_STATIONS, 10000),
            "format": "json",
        },
    )
    seen: set[str] = set()
    ids: list[str] = []
    for row in [] if payload is None else payload.get("data", []):
        sid = str(row.get("code_station" if river else "code_bss", "") or row.get("bss_id", ""))
        sid = sid.strip()
        if sid and sid not in seen:
            seen.add(sid)
            ids.append(sid)
        if len(ids) >= WQ_MAX_STATIONS:
            break
    return ids


def _wq_frame(call: Call, spec: WaterQualityHubeau, sid: str, start: datetime, end: datetime):
    """The analyses of one station, asked year by year, as (datetime, parameter, value, unit)."""
    import pandas as pd

    river = spec.site_type.startswith("river")
    rows: list[dict] = []
    for year in range(start.year, end.year + 1):
        params: dict = {"size": 20000, "format": "json", _wq_key(sid, river): sid}
        params["date_debut_prelevement"] = max(start, datetime(year, 1, 1)).strftime("%Y-%m-%d")
        params["date_fin_prelevement"] = min(end, datetime(year, 12, 31)).strftime("%Y-%m-%d")
        payload = _get(call, _wq_urls(spec.site_type)[0], params)
        if payload is not None:
            rows.extend(payload.get("data", []))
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
    """Hub'Eau water quality, v2 `water_quality/apis/hubeau.py` `fetch`. One record per parameter.

    This source keeps no station cache. The v2 cache held one file per station, so a station
    with several parameters kept only the last one it wrote. A frozen run refuses the download.
    """
    import pandas as pd

    reject_frozen_download(
        locked_of(call),
        variable="water_quality",
        source="hubeau",
        station_id=None,
        detail="is downloaded, and this source keeps no cache. Use a file source in a frozen run",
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

    return _stations(
        spec,
        request,
        call,
        _Chain(
            "water_quality",
            lambda box: _wq_discover(call, spec, box),
            lambda sid: _first_place(
                call,
                _wq_urls(spec.site_type)[1],
                {
                    _wq_key(sid, spec.site_type.startswith("river")): sid,
                    "size": 1,
                    "format": "json",
                },
            ),
            series,
            reason=f"returned no analyses between {request.start:%Y-%m-%d} and {request.end:%Y-%m-%d}",
        ),
    )


# -- the gauge area check ------------------------------------------------------------------------


def site_of_station(station_id: str) -> str:
    """The site of a station, its code without the two-digit sensor number."""
    cleaned = str(station_id).strip().upper()
    return cleaned[:-2] if len(cleaned) > 8 else cleaned


def published_area_km2(call: Call, station_id: str) -> float | None:
    """The drainage area Hub'Eau publishes for the site of a station, None when it has none.

    A service that cannot be reached also gives None, since this is only a cross-check.
    """
    try:
        payload = _get(
            call,
            f"{HYDRO_API}/referentiel/sites",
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
    warn_relative_gap: float = DEFAULT_WARN_RELATIVE_GAP,
) -> float | None:
    """Compare the delineated catchment to the area its gauge publishes. Warn on a big gap.

    Returns the signed relative gap (delineated against published), or None when there is
    nothing to compare: a gauge that is no Hub'Eau code, a run without an area, a site without a
    published area. It never refuses. An outlet on the wrong branch of a confluence gives a gap
    that a distance to the station cannot show.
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
            f"catchment area disagrees with the gauge: site {site_of_station(station)} has "
            f"{delineated_km2:.2f} km2 delineated against {published:.2f} km2 published, "
            f"{gap:+.1%}. Check the outlet coordinates and snap_dist against the station position"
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
    "hydrometry_hubeau": hydrometry_hubeau,
    "hydrometry_file": _file_source("hydrometry", "discharge"),
    "piezometry_hubeau": piezometry_hubeau,
    "piezometry_file": _file_source("piezometry", "groundwater_level"),
    "intermittency_hubeau": intermittency_hubeau,
    "intermittency_file": _file_source("intermittency", "flow_state", clamp=(1, 5), expand=False),
    "water_quality_hubeau": water_quality_hubeau,
    "water_quality_file": _file_source("water_quality", "water_quality"),
}

SECTIONS = {
    "hydrometry": HydrometryData,
    "piezometry": PiezometryData,
    "intermittency": IntermittencyData,
    "water_quality": WaterQualityData,
}
