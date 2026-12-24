"""Sea level for the ocean boundary: a constant, chronicles of the user, or a SHOM gauge.

A constant is one value over every day of the run. A file entry is a folder of
chronicles read by `chronicles.read_chronicles`. A SHOM entry names its gauges with
`stations`, or searches the gauge nearest to the centre of the mask. The hourly
series of a gauge is kept in the data folder as `sea_level_shom_<id>_<start>_<end>_H.csv`.

The sea level is an optional boundary: a file source whose stations all lie outside
the watershed mask warns and answers empty, and the model step refuses later if an
ocean boundary needs a level it cannot get.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, ClassVar, Literal

import numpy as np
from pydantic import Field

from hydromodpy.call import Call
from hydromodpy.errors import DataError
from hydromodpy.options import Options, expert
from hydromodpy.units import Length

from . import http
from .chronicles import read_chronicles
from .hydrography import box_in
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
from .stations import haversine_km
from .tables import naive_utc


class SeaLevelFile(FileOptions):
    """A folder of sea level chronicles with their location file, or one chronicle."""

    source: Literal["file"] = "file"
    path: Path = Field(
        examples=["data:sea_level"],
        description="Folder of chronicles and its location file, or one .csv or .parquet.",
    )


class SeaLevelConstant(Options):
    """A fixed mean sea level over the whole run."""

    source: Literal["constant"] = "constant"
    value: Length = Field(
        examples=[0.0],
        description="Mean sea level above the vertical reference, the same every day.",
    )


class SeaLevelShom(StationSearch):
    """The hourly sea level of a SHOM tide gauge, in m above the vertical reference."""

    source: Literal["shom"] = "shom"
    require_observations: bool = expert(
        True, description="Refuse the run when a tide gauge has no value over the period."
    )


class SeaLevelData(Window):
    """[data.sea_level] the level of the sea at the coast."""

    variable: ClassVar[str] = "sea_level"
    sources: list[
        Annotated[SeaLevelFile | SeaLevelConstant | SeaLevelShom, Field(discriminator="source")]
    ] = Field(
        min_length=1,
        examples=[[{"source": "shom"}]],
        description="Where the sea level comes from: a tide gauge of the SHOM, files or a "
        "constant.",
    )


# -- constant -------------------------------------------------------------------------------


@source("sea_level", "constant", kind="files", period="required")
def sea_level_constant(spec: SeaLevelConstant, request: Request, call: Call) -> Loaded:
    """One value on every day from the first to the last day of the run.

    Parameters
    ----------
    spec : SeaLevelConstant
        Source entry of `[data.sea_level]`, with the constant level.
    request : Request
        Variable, cache folder, box, CRS, mask and period asked, from `pipeline.data._request_of`.
    call : Call
        Bounds, lock, data root and stop flag of the run.

    Returns
    -------
    Loaded
        One record with the same value on every day of the period, in m.
    """
    import pandas as pd

    days = pd.date_range(start=request.start, end=request.end, freq="D")
    record = Record(
        stamps=days.to_numpy().astype("datetime64[s]"),
        values=np.full(len(days), float(spec.value)),
        unit=INTERNAL_UNIT["sea_level"],
        source="constant",
        variable="mean_sea_level",
        station_id="constant",
    )
    return Loaded("sea_level", records=(record,))


# -- file -----------------------------------------------------------------------------------


@source("sea_level", "file", kind="points")
def sea_level_file(spec: SeaLevelFile, request: Request, call: Call) -> Loaded:
    """The chronicles of the folder, in metres.

    The sea level is an optional boundary: a gauge lies on the coast, so an empty
    result inside the basin warns and answers empty instead of refusing.

    Parameters
    ----------
    spec : SeaLevelFile
        Source entry of `[data.sea_level]`, a folder of chronicles or one file.
    request : Request
        Variable, cache folder, box, CRS, mask and period asked, from `pipeline.data._request_of`.
    call : Call
        Bounds, lock, data root and stop flag of the run.

    Returns
    -------
    Loaded
        Chronicles of the gauges in m, empty when no gauge is kept.
    """
    return read_chronicles(
        spec,
        request,
        call,
        variable="sea_level",
        unit=INTERNAL_UNIT["sea_level"],
        refuse_empty=False,
    )


# -- SHOM -----------------------------------------------------------------------------------


def _get(call: Call, path: str):
    """The answer of one request to the SHOM service, `path` under its address.

    Parameters
    ----------
    call : Call
        Bounds, lock, data root and stop flag of the run.
    path : str
        Path and query of the request, appended to the address of the SHOM service.

    Returns
    -------
    dict or list or None
        Decoded JSON answer.
    """
    network = http.network_of(call)
    url = f"{network.addresses.shom_tides}/{path}"
    return http.get_json(call, url, timeout=network.station_time_limit)


def _gauges(call: Call):
    """Fetch the list of SHOM tide gauges.

    Parameters
    ----------
    call : Call
        Bounds, lock, data root and stop flag of the run.

    Returns
    -------
    pd.DataFrame
        One row per tide gauge, empty when the service answers nothing.
    """
    import pandas as pd

    found = _get(call, "service/tidegauges")
    return pd.DataFrame(found if found is not None else [])


def _gauge_by_id(gauges, station_id: str) -> str:
    """Check that a tide gauge id exists and return it.

    Parameters
    ----------
    gauges : pd.DataFrame
        Tide gauges with a shom_id column, from `data.oceanic._gauges`.
    station_id : str
        Gauge id asked, an item of `stations` in `[data.sea_level]`. Set in
        `data.oceanic._one_gauge`.

    Returns
    -------
    str
        Id as the service writes it.

    Raises
    ------
    DataError
        When no gauge has this id.
    """
    match = gauges[gauges["shom_id"].astype(str) == str(station_id)]
    if match.empty:
        raise DataError(f"no SHOM tide gauge with id {station_id!r}. Check stations", code="E204")
    return str(match.iloc[0]["shom_id"])


def _find_nearest(gauges, *, lat: float, lon: float, radius_km: float | None) -> str:
    """The gauge nearest to a WGS84 point, by great-circle distance (haversine).

    Parameters
    ----------
    gauges : pd.DataFrame
        Tide gauges with shom_id, longitude and latitude, from `data.oceanic._gauges`.
    lat : float
        Latitude of the search point, WGS84 degrees. Set in `data.oceanic.sea_level_shom`.
    lon : float
        Longitude of the search point, WGS84 degrees. Set in `data.oceanic.sea_level_shom`.
    radius_km : float | None
        Farthest distance accepted in km, None for no limit. Set in `data.oceanic._one_gauge`.

    Returns
    -------
    str
        Id of the nearest gauge.

    Raises
    ------
    DataError
        When no gauge lies within `radius_km`.
    """
    gauges = gauges.copy()
    gauges["_dist_km"] = [
        haversine_km(lon, lat, float(row.longitude), float(row.latitude))
        for row in gauges.itertuples()
    ]
    if radius_km is not None:
        gauges = gauges[gauges["_dist_km"] <= radius_km]
        if gauges.empty:
            raise DataError(
                f"no SHOM tide gauge within {radius_km} km of ({lat}, {lon}). Raise search_radius",
                code="E204",
            )
    return str(gauges.loc[gauges["_dist_km"].idxmin()]["shom_id"])


def _download(call: Call, gauge: str, start: datetime, end: datetime):
    """The hourly series of a gauge in parts of `sea_level_request_days`, on the vertical reference.

    Parameters
    ----------
    call : Call
        Bounds, lock, data root and stop flag of the run.
    gauge : str
        SHOM id of the tide gauge. Set in `data.oceanic._one_gauge`.
    start : datetime
        First day asked.
    end : datetime
        Last day asked, included.

    Returns
    -------
    pd.DataFrame
        Columns timestamp and value, the water level in m above the vertical reference.
    """
    import pandas as pd

    info = _get(call, f"service/completetidegauge/{gauge}")
    days = http.network_of(call).sea_level_request_days
    zh_ref = float(info["verticalRef"]["zh_ref"])
    chunks = []
    current = start
    while current <= end:
        chunk_end = min(current + timedelta(days=days - 1), end)
        query = (
            f"observation/json/{gauge}?sources=3"
            f"&dtStart={current:%Y-%m-%d}T00%3A00%3A00Z"
            f"&dtEnd={chunk_end:%Y-%m-%d}T23%3A00%3A00Z&interval=60"
        )
        data = (_get(call, query) or {}).get("data", [])
        if data:
            chunks.append(pd.DataFrame(data).reindex(columns=["timestamp", "value"]))
        current = chunk_end + timedelta(days=1)
    if not chunks:
        return pd.DataFrame(columns=["timestamp", "value"])
    frame = pd.concat(chunks, ignore_index=True)
    frame["value"] = pd.to_numeric(frame["value"], errors="coerce") + zh_ref
    frame["timestamp"] = pd.to_datetime(frame["timestamp"])
    return frame[frame["timestamp"] < end + timedelta(days=1)]  # `end` is the last day, included


def _one_gauge(
    call: Call, spec: SeaLevelShom, request: Request, gauge: str | None, point
) -> tuple[Record | None, Path | None]:
    """The series of one gauge: from its file in the data folder, else from the service.

    Parameters
    ----------
    call : Call
        Bounds, lock, data root and stop flag of the run.
    spec : SeaLevelShom
        SHOM source entry of `[data.sea_level]`.
    request : Request
        Cache folder and period asked, from `pipeline.data._request_of`.
    gauge : str | None
        SHOM id of the gauge, None to search the one nearest to `point`. Set in
        `data.oceanic.sea_level_shom`.
    point : tuple[float, float] or None
        Search point (longitude, latitude) in WGS84, None for a named gauge. Set in
        `data.oceanic.sea_level_shom`.

    Returns
    -------
    record : Record | None
        Series of the gauge in m, None when it has no observation.
    path : Path | None
        Cache file of the series, None when it has no observation.

    Raises
    ------
    DataError
        When there is no observation and `require_observations` is set.
    """
    import pandas as pd

    def path_of(gauge_id: str) -> Path:
        """Return the cache file of a gauge over the period.

        Parameters
        ----------
        gauge_id : str
            SHOM id of the gauge. Set in `data.oceanic._one_gauge`.

        Returns
        -------
        Path
            CSV file in the folder of the variable.
        """
        name = f"sea_level_shom_{gauge_id}_{request.start:%Y%m%d}_{request.end:%Y%m%d}_H.csv"
        return request.folder / name

    def cached(gauge_id: str) -> bool:
        """Tell whether the cache file of a gauge can be read.

        Parameters
        ----------
        gauge_id : str
            SHOM id of the gauge. Set in `data.oceanic._one_gauge`.

        Returns
        -------
        bool
            True when the file exists and no refresh is asked.
        """
        return not spec.refresh and path_of(gauge_id).is_file()

    if gauge is None or not cached(gauge):
        reject_frozen(
            locked_of(call),
            f"forbids a download: {key_of('sea_level', 'shom', gauge)} is not in the data cache",
        )
        gauges = _gauges(call)
        if gauge is not None:
            gauge = _gauge_by_id(gauges, gauge)
        else:
            radius_km = None if spec.search_radius is None else float(spec.search_radius) / 1000.0
            gauge = _find_nearest(gauges, lat=point[1], lon=point[0], radius_km=radius_km)
    target = path_of(gauge)
    if cached(gauge):
        frame = pd.read_csv(target, parse_dates=["timestamp"])
    else:
        frame = _download(call, gauge, request.start, request.end)
        target.parent.mkdir(parents=True, exist_ok=True)
        frame.to_csv(target, index=False)
    if frame.empty:
        if spec.require_observations:
            raise DataError(
                f"SHOM returned no observation for gauge {gauge}. Check the period, or set "
                "require_observations = false",
                code="E204",
            )
        return None, None
    stamps = naive_utc(frame["timestamp"]).to_numpy().astype("datetime64[s]")
    record = Record(
        stamps=stamps,
        values=frame["value"].to_numpy(dtype=float),
        unit=INTERNAL_UNIT["sea_level"],
        source="shom",
        variable="sea_level",
        station_id=gauge,
    )
    return record, target


@source(
    "sea_level",
    "shom",
    hosts=lambda spec: (),
    kind="files",
    period="required",
    license="etalab-2.0",
)
def sea_level_shom(spec: SeaLevelShom, request: Request, call: Call) -> Loaded:
    """Named gauges, else the gauge nearest to the centre of the mask, in WGS84.

    Parameters
    ----------
    spec : SeaLevelShom
        Source entry of `[data.sea_level]`, with the named gauges or the search radius.
    request : Request
        Variable, cache folder, box, CRS, mask and period asked, from `pipeline.data._request_of`.
    call : Call
        Bounds, lock, data root and stop flag of the run.

    Returns
    -------
    Loaded
        One record per gauge that has observations, in m above the vertical reference.

    Raises
    ------
    DataError
        When no gauge is named and the request holds neither a box nor a mask.
    """
    point = None
    if not spec.stations:
        if request.bbox is None and request.mask is None:
            raise DataError(
                "a SHOM source reads one gauge: name it with stations, or give a mask whose "
                "centre is the point to search from",
                code="E207",
            )
        xmin, ymin, xmax, ymax = box_in(request, "EPSG:4326")
        point = ((xmin + xmax) / 2.0, (ymin + ymax) / 2.0)
    records, files = [], []
    for gauge in spec.stations or [None]:
        record, path = _one_gauge(call, spec, request, gauge, point)
        if record is not None:
            records.append(record)
            files.append(path)
    return Loaded("sea_level", records=tuple(records), files=tuple(files))


SOURCES = {
    "sea_level_file": sea_level_file,
    "sea_level_constant": sea_level_constant,
    "sea_level_shom": sea_level_shom,
}
SECTIONS = {"sea_level": SeaLevelData}
