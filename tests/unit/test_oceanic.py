"""Oceanic sources: constant, file chronicles and the SHOM file kept in the data folder."""

from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from hydromodpy.call import Call
from hydromodpy.data import oceanic
from hydromodpy.data.source import Request
from hydromodpy.errors import ConfigError, DataError

EXAMPLES = Path.home() / ".cache/hmp-frozen/74654eb1d/examples/data/oceanic"
needs_ref = pytest.mark.skipif(not EXAMPLES.exists(), reason="v2 examples are missing")
START, END = datetime(2003, 1, 1), datetime(2003, 1, 30)


def request(folder: Path, **kw) -> Request:
    return Request(variable="oceanic", folder=folder, start=START, end=END, **kw)


def test_the_three_source_keys():
    assert sorted(oceanic.SOURCES) == ["oceanic_constant", "oceanic_file", "oceanic_shom"]


def test_a_constant_is_one_value_per_day_of_the_run(tmp_path):
    call = Call.local(tmp_path, data_root=tmp_path)
    spec = oceanic.OceanicConstant(value=1.5)
    got = oceanic.oceanic_constant(
        spec, Request("oceanic", tmp_path, start=START, end=datetime(2003, 1, 10)), call
    )
    (rec,) = got.records
    # v2: variable mean_sea_level, unit m, 10 rows, sum 15.0
    assert (rec.variable, rec.unit, rec.source, rec.station_id) == (
        "mean_sea_level", "m", "constant", "constant",
    )  # fmt: skip
    assert rec.values.size == 10 and rec.values.sum() == 15.0
    assert rec.stamps[0] == np.datetime64("2003-01-01") and rec.stamps[-1] == np.datetime64(
        "2003-01-10"
    )


def test_a_constant_needs_a_period_and_a_value(tmp_path):
    call = Call.local(tmp_path, data_root=tmp_path)
    with pytest.raises(DataError) as info:
        oceanic.oceanic_constant(
            oceanic.OceanicConstant(value=0.0), Request("oceanic", tmp_path), call
        )
    assert info.value.code == "E207"
    with pytest.raises(ValueError, match="value"):
        oceanic.OceanicData.model_validate({"sources": [{"source": "constant"}]})


@needs_ref
def test_the_file_source_reads_the_v2_folder(tmp_path):
    shutil.copytree(EXAMPLES, tmp_path / "oceanic", ignore=shutil.ignore_patterns("*.nc"))
    call = Call.local(tmp_path, data_root=tmp_path)
    spec = oceanic.OceanicFile(path="oceanic", col_datetime="timestamp")
    got = oceanic.oceanic_file(spec, request(tmp_path / "data/oceanic"), call)
    by = {r.station_id: r for r in got.records}
    # v2 load_file_points: 152 holds 7 hourly rows (sum 31.87), GOUVILLE 366 daily (sum 189.9452)
    assert sorted(by) == ["152", "GOUVILLE"]
    assert by["152"].values.size == 7 and by["152"].values.sum() == pytest.approx(31.87)
    assert by["GOUVILLE"].values.size == 366 and by["GOUVILLE"].values.sum() == pytest.approx(
        189.9452
    )
    assert {r.variable for r in got.records} == {"oceanic"}
    assert by["152"].stamps[0] == np.datetime64("2003-01-01T00:00:00")


@needs_ref
def test_shom_replays_the_cached_file_offline(tmp_path):
    folder = tmp_path / "data/oceanic"
    folder.mkdir(parents=True)
    shutil.copy(EXAMPLES / "sealevel_shom_152_20030101_20030130_H.csv", folder)
    call = Call.bounded(tmp_path, hosts=(), data_root=tmp_path)
    got = oceanic.oceanic_shom(oceanic.OceanicShom(station_ids=["152"]), request(folder), call)
    (rec,) = got.records
    assert (rec.variable, rec.source, rec.unit, rec.station_id) == ("sea_level", "shom", "m", "152")
    assert rec.values.tolist() == [4.52, 4.49, 4.56, 4.61, 4.58, 4.54, 4.57]
    assert rec.stamps[-1] == np.datetime64("2003-01-30T00:00:00")
    pd.testing.assert_series_equal(
        pd.Series(rec.values), pd.read_csv(got.files[0])["value"], check_names=False
    )


def test_shom_without_its_file_reaches_the_host_check_and_is_refused(tmp_path):
    call = Call.bounded(tmp_path, hosts=(), data_root=tmp_path)
    with pytest.raises(ConfigError) as info:
        oceanic.oceanic_shom(
            oceanic.OceanicShom(station_ids=["152"]), request(tmp_path / "data/oceanic"), call
        )
    assert info.value.code == "E107"


def test_shom_needs_a_gauge_or_a_mask(tmp_path):
    call = Call.local(tmp_path, data_root=tmp_path)
    with pytest.raises(DataError, match="name it with station_ids") as info:
        oceanic.oceanic_shom(oceanic.OceanicShom(), request(tmp_path), call)
    assert info.value.code == "E207"


def test_the_nearest_gauge_is_the_one_closest_in_degrees():
    gauges = pd.DataFrame(
        {"shom_id": ["a", "b", "c"], "longitude": [-4.5, -1.0, 0.0], "latitude": [48.4, 48.0, 49.0]}
    )
    assert oceanic._find_nearest(gauges, lat=48.3, lon=-4.4, radius_km=None) == "a"
    with pytest.raises(DataError, match="within 10"):
        oceanic._find_nearest(gauges, lat=40.0, lon=0.0, radius_km=10.0)
