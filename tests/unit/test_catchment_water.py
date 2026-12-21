"""The loaded climate of the catchment on its lakes and streams: where each water goes, once.

The lakes sit on a 6 x 6 grid of 10 m cells where every cell drains east. Lake b is
upstream of lake a on the same two rows. The streams are two networks of known reach lengths.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from shapely.geometry import box

from hydromodpy.data.source import Loaded, Record
from hydromodpy.model.climate import catchment_rate
from hydromodpy.model.lakes import (
    LakeOptions,
    catchment_lake_series,
    lake_forcings,
    lake_runoff_areas,
)
from hydromodpy.model.model import lake_climate_of
from hydromodpy.model.streams import ReachNetwork, route_catchment_runoff
from hydromodpy.terrain.dem import Raster
from hydromodpy.time import TimeAxis, undated

RATE = np.array([2.0e-8, 5.0e-8, 0.0])  # m/s
BASIN = 3600.0  # m2, the whole grid
UPSTREAM = box(10, 20, 20, 40)
DOWNSTREAM = box(40, 20, 60, 40)
LAKES = {"a": DOWNSTREAM, "b": UPSTREAM}


def east_pointer() -> Raster:
    pointer = np.full((6, 6), 2, dtype="int16")
    return Raster(pointer, (10.0, 0.0, 0.0, 0.0, -10.0, 60.0), "EPSG:2154", -32768.0)


def three_periods() -> TimeAxis:
    t0 = np.datetime64("2003-01-01T00:00:00", "s")
    return TimeAxis(
        start=t0,
        ends=t0 + np.arange(1, 4) * np.timedelta64(5, "D"),
        steady=np.zeros(3, dtype=bool),
        nstp=np.ones(3, dtype=np.int64),
        tsmult=np.ones(3),
    )


# (land area in m2, expected area of each lake in m2)
AREAS = [
    (BASIN, {"a": 400.0, "b": 200.0}),  # disjoint: b up to its shore, a the ground between
    (300.0, {"a": 200.0, "b": 100.0}),  # above the land: scaled down to it
]


@pytest.mark.parametrize(("land", "expected"), AREAS)
def test_without_streams_each_lake_takes_the_runoff_of_the_ground_it_drains(land, expected):
    areas = lake_runoff_areas(["a", "b"], land, east_pointer(), LAKES, None)
    assert areas == pytest.approx(expected)
    series = catchment_lake_series(["a", "b"], None, None, RATE, areas)
    total = series["a"]["runoff"] + series["b"]["runoff"]
    np.testing.assert_allclose(total, RATE * sum(expected.values()), rtol=1e-12)
    assert np.all(total <= RATE * land * (1 + 1e-12))


def test_a_lone_lake_takes_the_basin():
    assert lake_runoff_areas(["a"], BASIN, None, {}, None) == {"a": BASIN}


@pytest.mark.parametrize(
    ("pointer", "polygons"), [(None, LAKES), (east_pointer(), {"a": UPSTREAM})]
)
def test_without_pointer_or_polygons_the_basin_is_split_evenly(pointer, polygons):
    with pytest.warns(UserWarning, match="split evenly"):
        areas = lake_runoff_areas(["a", "b"], BASIN, pointer, polygons, None)
    assert areas == {"a": BASIN / 2, "b": BASIN / 2}


def network(name: str, lengths: list[float], runoff: np.ndarray | None = None) -> ReachNetwork:
    n = len(lengths)
    floats = ("rwid", "rgrd", "rtp", "rbth", "rhk", "man", "ustrf", "area_km2")
    ints = ("cell", "layer", "strahler", "terminal_lake")
    ptr, links = np.zeros(n + 1, dtype=np.int64), np.zeros(0, dtype=np.int64)
    return ReachNetwork(
        name=name,
        rlen=np.array(lengths),
        **{f: np.zeros(n) for f in floats},
        **{f: np.zeros(n, dtype=np.int64) for f in ints},
        headwater=np.ones(n, dtype=bool),
        terminal=np.zeros(n, dtype=bool),
        up_ptr=ptr,
        up_val=links,
        down_ptr=ptr,
        down_val=links,
        runoff=runoff,
    )


def test_the_reaches_receive_the_basin_runoff_exactly_once():
    discharge = RATE * BASIN
    nets = route_catchment_runoff([network("x", [30.0, 10.0]), network("y", [60.0])], discharge)
    total = sum(net.runoff.sum(axis=1) for net in nets)
    np.testing.assert_allclose(total, discharge, rtol=1e-12)
    np.testing.assert_allclose(nets[0].runoff[:, 0], discharge * 0.3, rtol=1e-12)  # by length


def test_with_streams_the_lakes_get_the_rain_and_no_direct_runoff():
    time = three_periods()
    record = Record(stamps=np.array([time.start]), values=np.ones(1), unit="mm/day", source="test")
    loaded = {"precipitation": Loaded("precipitation", records=(record,))}
    # the streams take the runoff, so the site gives no drainage area
    site = SimpleNamespace(polygons={})
    series = lake_climate_of(
        loaded, time, ["a"], site, LAKES, RATE, BASIN, routed=True, policy="ignore"
    )
    assert set(series["a"]) == {"rainfall"}


def test_a_declared_stream_runoff_stays():
    written = np.full((3, 1), 7.0)
    nets = route_catchment_runoff(
        [network("x", [30.0], runoff=written), network("y", [60.0])], RATE * BASIN
    )
    assert nets[0].runoff is written
    np.testing.assert_allclose(nets[1].runoff[:, 0], RATE * BASIN, rtol=1e-12)


def test_a_declared_lake_forcing_wins():
    loaded = catchment_lake_series(["a"], RATE, RATE, RATE, {"a": BASIN})["a"]
    options = LakeOptions(
        enabled=True,
        initial_stage=1.0,
        bedleak=1e-6,
        rainfall={"kind": "constant", "value": 4.0e-9},
        runoff={"kind": "constant", "value": 2.0},
    )
    forcings = lake_forcings(options, "a", three_periods(), Path("."), series_values=loaded)
    np.testing.assert_allclose(forcings["rainfall"], 4.0e-9)
    np.testing.assert_allclose(forcings["runoff"], 2.0)
    np.testing.assert_allclose(forcings["evaporation"], RATE)


def test_rain_and_evaporation_in_mm_per_day_become_m_per_s():
    time = three_periods()
    days = np.arange(time.start, time.ends[-1], np.timedelta64(1, "D"))
    values = np.repeat([1.0, 3.0, 5.0], 5)
    values[1] = np.nan  # a missing day is left out of its period mean
    for variable in ("precipitation", "etp"):
        record = Record(stamps=days, values=values, unit="mm/day", source="test")
        rate = catchment_rate(time, Loaded(variable, records=(record,)), variable, "fail")
        np.testing.assert_allclose(rate, np.array([1.0, 3.0, 5.0]) / 86400e3, rtol=1e-12)


def test_an_undated_run_reads_no_series():
    record = Record(stamps=np.array(["2003-01-01"], "datetime64[s]"), values=np.ones(1),
                    unit="mm/day", source="test")  # fmt: skip
    assert catchment_rate(undated(), Loaded("etp", records=(record,)), "etp", "fail") is None
