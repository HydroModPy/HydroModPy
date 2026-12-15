"""A station manager warns about a station outside its extent, in the right frame.

``project_extent`` reaches a station manager in WGS84; a station may be
declared in any CRS. The check reprojects the station before comparing, so a
Lambert-93 station inside the basin is not reported. The same holds for a user's
custom station folder whose locations are written in Lambert-93.
"""

from __future__ import annotations

import json
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from hydromodpy.data.contracts.location import StationLocation
from hydromodpy.data.contracts.timeseries import PointRecord
from hydromodpy.data.loading.store import DataStore
from hydromodpy.data.variables.hydrometry.apis import hubeau as hubeau_api
from hydromodpy.data.variables.hydrometry.config import HydrometryConfig

RENNES_WGS84 = (-1.75, 48.05, -1.60, 48.15)
PERIOD = (pd.Timestamp("2020-01-01").to_pydatetime(), pd.Timestamp("2020-01-10").to_pydatetime())
# J0001 lies in Rennes, J9999 in Brest; both are written in Lambert-93.
CUSTOM_STATIONS_L93 = {"J0001": (351500.0, 6789500.0), "J9999": (146636.0, 6836217.0)}


def _station(station_id: str, x: float, y: float, crs: str) -> PointRecord:
    dates = pd.date_range("2020-01-01", periods=10, freq="D")
    return PointRecord(
        station_id=station_id,
        variable="discharge",
        source="hubeau",
        unit="m3/s",
        frequency="D",
        data=pd.DataFrame({"datetime": dates, "value": np.ones(10)}),
        date_start=dates[0].to_pydatetime(),
        date_end=dates[-1].to_pydatetime(),
        location=StationLocation(id=station_id, x=x, y=y, crs=crs),
    )


def _outside_warnings(monkeypatch, stations: list[PointRecord]) -> list[str]:
    monkeypatch.setattr(hubeau_api, "fetch", lambda **kwargs: stations)
    cfg = HydrometryConfig.model_validate({"sources": [{"source": "hubeau"}]})
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        DataStore().load_variable(
            "hydrometry", cfg, project_extent=RENNES_WGS84, project_period=PERIOD
        )
    return [str(w.message) for w in caught if "outside project_extent" in str(w.message)]


def test_a_lambert93_station_inside_the_basin_is_not_reported(monkeypatch) -> None:
    inside_l93 = _station("J0001", 351500.0, 6789500.0, "EPSG:2154")
    assert _outside_warnings(monkeypatch, [inside_l93]) == []


def test_a_station_outside_the_basin_is_named(monkeypatch) -> None:
    far = _station("J9999", -3.5, 47.0, "EPSG:4326")
    (message,) = _outside_warnings(monkeypatch, [far])
    assert "J9999" in message


def _custom_folder(tmp_path: Path, fmt: str) -> Path:
    """A user's station folder: a Lambert-93 location file and one chronicle per station."""
    folder = tmp_path / "hydrometry"
    folder.mkdir()
    ids = list(CUSTOM_STATIONS_L93)
    xs = [x for x, _ in CUSTOM_STATIONS_L93.values()]
    ys = [y for _, y in CUSTOM_STATIONS_L93.values()]
    if fmt == "gpkg":
        gpd = pytest.importorskip("geopandas")
        gpd.GeoDataFrame(
            {"id": ids, "unit": "m3/s"},
            geometry=gpd.points_from_xy(xs, ys),
            crs="EPSG:2154",
        ).to_file(folder / "hydrometry_custom_LOC.gpkg")
    else:
        pd.DataFrame({"id": ids, "x": xs, "y": ys, "crs": "EPSG:2154", "unit": "m3/s"}).to_csv(
            folder / "hydrometry_custom_LOC.csv", index=False
        )
    dates = pd.date_range("2020-01-01", periods=10, freq="D")
    for station_id in ids:
        pd.DataFrame({"datetime": dates, "value": np.ones(10)}).to_csv(
            folder / f"hydrometry_custom_{station_id}.csv", index=False
        )
    return folder


def _named_outside(caught: list[warnings.WarningMessage]) -> list[str]:
    return [str(w.message) for w in caught if "outside project_extent" in str(w.message)]


@pytest.mark.parametrize("fmt", ["gpkg", "csv"])
def test_a_custom_lambert93_folder_is_judged_in_wgs84(tmp_path: Path, fmt: str) -> None:
    folder = _custom_folder(tmp_path, fmt)
    cfg = HydrometryConfig.model_validate({"sources": [{"source": "file", "path": str(folder)}]})
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result = DataStore(data_root=tmp_path / "data").load_variable(
            "hydrometry", cfg, project_extent=RENNES_WGS84, project_period=PERIOD
        )

    assert {p.location.crs for p in result.points} == {"EPSG:2154"}, (
        "anti-vacuity: the stations must come from the file, in Lambert-93"
    )
    (message,) = _named_outside(caught)
    assert "J9999" in message
    assert "J0001" not in message
