"""SeaLevel sources: constant, file chronicles, the SHOM file kept in the data folder.

Laws: a constant is one value per day of the run, a file source reads its chronicles in
metres, and a source whose stations all lie outside the watershed mask only warns and
answers empty (an optional boundary).
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from shapely.geometry import box

from hydromodpy.call import Call
from hydromodpy.data import oceanic
from hydromodpy.data.source import Request
from hydromodpy.errors import ConfigError, DataError

START, END = datetime(2003, 1, 1), datetime(2003, 1, 30)


def request(folder: Path, **kw) -> Request:
    return Request(variable="sea_level", folder=folder, start=START, end=END, **kw)


def test_the_three_source_keys():
    assert sorted(oceanic.SOURCES) == ["sea_level_constant", "sea_level_file", "sea_level_shom"]


def test_a_constant_is_one_value_per_day_of_the_run(tmp_path):
    call = Call.local(tmp_path, data_root=tmp_path)
    spec = oceanic.SeaLevelConstant(value=1.5)
    got = oceanic.sea_level_constant(
        spec, Request("sea_level", tmp_path, start=START, end=datetime(2003, 1, 10)), call
    )
    (rec,) = got.records
    days = (datetime(2003, 1, 10) - START).days + 1
    assert (rec.variable, rec.unit, rec.source, rec.station_id) == (
        "mean_sea_level",
        "m",
        "constant",
        "constant",
    )
    assert rec.values.size == rec.stamps.size == days  # one sample per day, all the same
    assert rec.values.tolist() == [1.5] * days
    assert rec.stamps[0] == np.datetime64("2003-01-01") and rec.stamps[-1] == np.datetime64(
        "2003-01-10"
    )


def test_a_constant_needs_a_period_and_a_value(tmp_path):
    call = Call.local(tmp_path, data_root=tmp_path)
    with pytest.raises(DataError) as info:
        oceanic.sea_level_constant(
            oceanic.SeaLevelConstant(value=0.0), Request("sea_level", tmp_path), call
        )
    assert info.value.code == "E207"
    with pytest.raises(ValueError):
        oceanic.SeaLevelData.model_validate({"sources": [{"source": "constant"}]})


def gauge_folder(root: Path) -> Path:
    """A folder of two sea level chronicles with their location file, both in metres."""
    folder = root / "data" / "sea_level"
    folder.mkdir(parents=True)
    (folder / "sea_level_file_LOC.csv").write_text(
        "id,x,y,crs,unit\n"
        "152,-4.4953,48.3816,EPSG:4326,m\n"
        "GOUVILLE,363002.5,6897390.0,EPSG:2154,m\n"
    )
    (folder / "sea_level_file_152_20030101_20030130_H.csv").write_text(
        "datetime,value\n2003-01-01T00:00:00Z,4.52\n2003-01-05T00:00:00Z,4.49\n"
    )
    (folder / "sea_level_file_GOUVILLE_20160101_20161231_D.csv").write_text(
        "datetime,value\n2016-01-01,1.10\n2016-06-01,1.20\n"
    )
    return folder


def test_the_file_source_reads_the_chronicles_of_its_folder_in_metres(tmp_path):
    folder = gauge_folder(tmp_path)
    call = Call.local(tmp_path, data_root=tmp_path)
    spec = oceanic.SeaLevelFile(path="data/sea_level")
    got = oceanic.sea_level_file(spec, request(folder), call)
    by = {r.station_id: r for r in got.records}
    assert sorted(by) == ["152", "GOUVILLE"]
    for rec in by.values():
        assert rec.unit == "m" and rec.variable == "sea_level"
        # each record holds the rows of its own chronicle, inside the window
        raw = pd.read_csv(rec.path)
        assert rec.values.size == len(raw)
        assert np.array_equal(rec.values, raw["value"].to_numpy(dtype=float))
    assert by["152"].stamps[0] == np.datetime64("2003-01-01T00:00:00")


def test_no_station_inside_the_mask_warns_and_answers_empty(tmp_path):
    # the optional boundary: the gauges lie on the coast, the watershed is inland
    folder = gauge_folder(tmp_path)
    call = Call.local(tmp_path, data_root=tmp_path)
    spec = oceanic.SeaLevelFile(path="data/sea_level")
    mask = box(265000.0, 6780000.0, 270000.0, 6785000.0)  # EPSG:2154, inland
    req = request(folder, crs="EPSG:2154", mask=mask)
    with pytest.warns(UserWarning, match="the variable is empty"):
        got = oceanic.SOURCES["sea_level_file"](spec, req, call)
    assert got.records == () and len(got.dropped) == 2


def test_shom_replays_the_cached_file_offline(tmp_path):
    folder = tmp_path / "data/sea_level"
    folder.mkdir(parents=True)
    hours = pd.date_range(START, END, freq="h")
    values = np.linspace(4.0, 4.5, len(hours))
    (folder / "sea_level_shom_152_20030101_20030130_H.csv").write_text(
        "timestamp,value\n"
        + "".join(f"{h:%Y-%m-%dT%H:%M:%SZ},{v:.3f}\n" for h, v in zip(hours, values))
    )
    call = Call.bounded(tmp_path, hosts=(), data_root=tmp_path)
    got = oceanic.sea_level_shom(oceanic.SeaLevelShom(stations=["152"]), request(folder), call)
    (rec,) = got.records
    assert (rec.variable, rec.source, rec.unit, rec.station_id) == ("sea_level", "shom", "m", "152")
    # the record is the file, hour by hour, inside the window
    raw = pd.read_csv(got.files[0])
    assert rec.values.tolist() == raw["value"].tolist()
    assert rec.stamps[-1] == np.datetime64("2003-01-30T00:00:00")


def test_shom_without_its_file_reaches_the_host_check_and_is_refused(tmp_path):
    call = Call.bounded(tmp_path, hosts=(), data_root=tmp_path)
    with pytest.raises(ConfigError) as info:
        oceanic.sea_level_shom(
            oceanic.SeaLevelShom(stations=["152"]), request(tmp_path / "data/sea_level"), call
        )
    assert info.value.code == "E107"


def test_shom_needs_a_gauge_or_a_mask(tmp_path):
    call = Call.local(tmp_path, data_root=tmp_path)
    with pytest.raises(DataError) as info:
        oceanic.sea_level_shom(oceanic.SeaLevelShom(), request(tmp_path), call)
    assert info.value.code == "E207"


def test_the_nearest_gauge_is_the_great_circle_nearest_at_48_north():
    # at 48 N a degree of longitude is ~74 km and a degree of latitude ~111 km: the planar
    # degree distance would pick NORTH (0.5 deg), the great circle picks EAST (~45 km)
    gauges = pd.DataFrame(
        {"shom_id": ["NORTH", "EAST"], "longitude": [-1.6, -1.0], "latitude": [48.5, 48.0]}
    )
    assert oceanic._find_nearest(gauges, lat=48.0, lon=-1.6, radius_km=None) == "EAST"
    with pytest.raises(DataError) as info:
        oceanic._find_nearest(gauges, lat=40.0, lon=0.0, radius_km=10.0)
    assert info.value.code == "E204"


def test_shom_asks_every_hour_of_the_window(tmp_path, monkeypatch):
    """A service that answers the hours between dtStart and dtEnd, both included."""
    from urllib.parse import parse_qs, urlsplit

    def get_json(call, url, **kw):
        if "completetidegauge" in url:
            return {"verticalRef": {"zh_ref": 0.0}}
        if "observation" not in url:
            return [{"shom_id": "152", "latitude": 48.4, "longitude": -4.5}]
        asked = parse_qs(urlsplit(url).query)
        hours = pd.date_range(asked["dtStart"][0], asked["dtEnd"][0], freq="h")
        assert hours[-1] - hours[0] < pd.Timedelta(days=31)  # the window of one request
        return {"data": [{"timestamp": f"{h:%Y/%m/%d %H:%M:%S}", "value": 1.0} for h in hours]}

    monkeypatch.setattr(oceanic.http, "get_json", get_json)
    req = Request("sea_level", tmp_path / "data/sea_level", start=START, end=datetime(2003, 3, 31))
    got = oceanic.sea_level_shom(
        oceanic.SeaLevelShom(stations=["152"]), req, Call.local(tmp_path, data_root=tmp_path)
    )
    assert got.records[0].values.size == 90 * 24
