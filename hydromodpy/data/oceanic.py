"""Sea level for the ocean boundary: a constant, chronicles of the user, or a SHOM gauge.

A constant is one value over every day of the run. A file entry is a folder of
chronicles read by `chronicles.read_chronicles`. A SHOM entry names its gauges with
`station_ids`, or searches the gauge nearest to the centre of the mask. The hourly
series of a gauge is kept in the data folder as `sealevel_shom_<id>_<start>_<end>_H.csv`.

The sea level is an optional boundary: a file source whose stations all lie outside
the watershed mask warns and answers empty, and the model step refuses later if an
ocean boundary needs a level it cannot get.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from hydromodpy.call import Call
from hydromodpy.errors import DataError

from . import http
from .chronicles import naive_utc, read_chronicles
from .hydrography import box_in
from .lock import key_of, locked_of, reject_frozen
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
from .stations import haversine_km

API_BASE = "https://services.data.shom.fr/maregraphie"
CHUNK_DAYS = 31


class OceanicFile(FileOptions):
    """A folder of sea level chronicles with their location file, or one chronicle."""

    source: Literal["file"] = "file"
    path: Path = Field(description="Folder of chronicles and its location file, or one .csv.")


class OceanicConstant(BaseModel):
    """A fixed mean sea level over the whole run."""

    model_config = ConfigDict(extra="forbid")
    source: Literal["constant"] = "constant"
    value: float = Field(description="Mean sea level in m.")


class OceanicShom(BaseModel):
    """The hourly sea level of a SHOM tide gauge, in m above the vertical reference."""

    model_config = ConfigDict(extra="forbid")
    source: Literal["shom"] = "shom"
    station_ids: list[StationName] | None = Field(
        None, description="Gauge ids. Unset: the nearest to the mask centre."
    )
    mask_path: Path | None = Field(
        None, description="Mask whose centre the nearest gauge is searched from."
    )
    fallback_search_radius_km: float | None = Field(
        None, gt=0.0, description="Search radius in km. Unset: no limit."
    )
    require_observations: bool = Field(True, description="Refuse a gauge that answers nothing.")
    force_refresh: bool = Field(False, description="Download again.")


class OceanicData(Window):
    """[data.oceanic]"""

    sources: list[
        Annotated[OceanicFile | OceanicConstant | OceanicShom, Field(discriminator="source")]
    ] = Field(min_length=1, description="At least one sea level source.")


# -- constant -------------------------------------------------------------------------------


@source("oceanic", "constant", kind="files", period="required")
def oceanic_constant(spec: OceanicConstant, request: Request, call: Call) -> Loaded:
    """One value on every day from the first to the last day of the run."""
    import pandas as pd

    days = pd.date_range(start=request.start, end=request.end, freq="D")
    record = Record(
        stamps=days.to_numpy().astype("datetime64[s]"),
        values=np.full(len(days), float(spec.value)),
        unit=INTERNAL_UNIT["oceanic"],
        source="constant",
        variable="mean_sea_level",
        station_id="constant",
    )
    return Loaded("oceanic", records=(record,))


# -- file -----------------------------------------------------------------------------------


@source("oceanic", "file", kind="points")
def oceanic_file(spec: OceanicFile, request: Request, call: Call) -> Loaded:
    """The chronicles of the folder, in metres.

    The sea level is an optional boundary: a gauge lies on the coast, so an empty
    result inside the basin warns and answers empty instead of refusing.
    """
    return read_chronicles(
        spec, request, call, variable="oceanic", unit=INTERNAL_UNIT["oceanic"], refuse_empty=False
    )


# -- SHOM -----------------------------------------------------------------------------------


def _gauges(call: Call):
    import pandas as pd

    found = http.get_json(call, f"{API_BASE}/service/tidegauges", timeout=60.0)
    return pd.DataFrame(found if found is not None else [])


def _gauge_by_id(gauges, station_id: str) -> str:
    match = gauges[gauges["shom_id"].astype(str) == str(station_id)]
    if match.empty:
        raise DataError(
            f"no SHOM tide gauge with id {station_id!r}. Check station_ids", code="E204"
        )
    return str(match.iloc[0]["shom_id"])


def _find_nearest(gauges, *, lat: float, lon: float, radius_km: float | None) -> str:
    """The gauge nearest to a WGS84 point, by great-circle distance (haversine)."""
    gauges = gauges.copy()
    gauges["_dist_km"] = [
        haversine_km(lon, lat, float(row.longitude), float(row.latitude))
        for row in gauges.itertuples()
    ]
    if radius_km is not None:
        gauges = gauges[gauges["_dist_km"] <= radius_km]
        if gauges.empty:
            raise DataError(
                f"no SHOM tide gauge within {radius_km} km of ({lat}, {lon}). Raise fallback_search_radius_km",
                code="E204",
            )
    return str(gauges.loc[gauges["_dist_km"].idxmin()]["shom_id"])


def _download(call: Call, gauge: str, start: datetime, end: datetime):
    """The hourly series of a gauge in windows of 31 days, shifted to the vertical reference."""
    import pandas as pd

    info = http.get_json(call, f"{API_BASE}/service/completetidegauge/{gauge}", timeout=60.0)
    zh_ref = float(info["verticalRef"]["zh_ref"])
    chunks = []
    current = start
    while current <= end:
        chunk_end = min(current + timedelta(days=CHUNK_DAYS), end)
        url = (
            f"{API_BASE}/observation/json/{gauge}?sources=3"
            f"&dtStart={current:%Y-%m-%d}T00%3A00%3A00Z"
            f"&dtEnd={chunk_end:%Y-%m-%d}T00%3A00%3A00Z&interval=60"
        )
        data = (http.get_json(call, url, timeout=60.0) or {}).get("data", [])
        if data:
            chunks.append(pd.DataFrame(data).reindex(columns=["timestamp", "value"]))
        current = chunk_end + timedelta(days=1)
    if not chunks:
        return pd.DataFrame(columns=["timestamp", "value"])
    frame = pd.concat(chunks, ignore_index=True)
    frame["value"] = pd.to_numeric(frame["value"], errors="coerce") + zh_ref
    frame["timestamp"] = pd.to_datetime(frame["timestamp"])
    return frame[frame["timestamp"] <= end]


def _one_gauge(
    call: Call, spec: OceanicShom, request: Request, gauge: str | None, point
) -> tuple[Record | None, Path | None]:
    """The series of one gauge: from its file in the data folder, else from the service."""
    import pandas as pd

    def path_of(gauge_id: str) -> Path:
        name = f"sealevel_shom_{gauge_id}_{request.start:%Y%m%d}_{request.end:%Y%m%d}_H.csv"
        return request.folder / name

    def cached(gauge_id: str) -> bool:
        return not spec.force_refresh and path_of(gauge_id).is_file()

    if gauge is None or not cached(gauge):
        reject_frozen(
            locked_of(call),
            f"forbids a download: {key_of('oceanic', 'shom', gauge)} is not in the data cache",
        )
        gauges = _gauges(call)
        if gauge is not None:
            gauge = _gauge_by_id(gauges, gauge)
        else:
            gauge = _find_nearest(
                gauges, lat=point[1], lon=point[0], radius_km=spec.fallback_search_radius_km
            )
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
        unit=INTERNAL_UNIT["oceanic"],
        source="shom",
        variable="sea_level",
        station_id=gauge,
    )
    return record, target


@source(
    "oceanic", "shom", hosts=lambda spec: (), kind="files", period="required", license="etalab-2.0"
)
def oceanic_shom(spec: OceanicShom, request: Request, call: Call) -> Loaded:
    """Named gauges, else the gauge nearest to the centre of the mask, in WGS84."""
    point = None
    if not spec.station_ids:
        if request.bbox is None and request.mask is None:
            raise DataError(
                "a SHOM source reads one gauge: name it with station_ids, or give a mask whose "
                "centre is the point to search from",
                code="E207",
            )
        xmin, ymin, xmax, ymax = box_in(request, "EPSG:4326")
        point = ((xmin + xmax) / 2.0, (ymin + ymax) / 2.0)
    records, files = [], []
    for gauge in spec.station_ids or [None]:
        record, path = _one_gauge(call, spec, request, gauge, point)
        if record is not None:
            records.append(record)
            files.append(path)
    return Loaded("oceanic", records=tuple(records), files=tuple(files))


SOURCES = {
    "oceanic_file": oceanic_file,
    "oceanic_constant": oceanic_constant,
    "oceanic_shom": oceanic_shom,
}
SECTIONS = {"oceanic": OceanicData}
