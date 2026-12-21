"""The stream network of a site and the canonical network tools.

The Whitebox chain runs on a synthetic V-shaped DEM: the laws of the method, not copied
values. The D8 accumulation (O'Callaghan and Mark 1984) grows downstream and the outlet
holds the whole basin; the stream threshold keeps exactly the cells above it; pruning never
adds a cell; the Strahler order (Strahler 1957) never decreases downstream and rises by one
only where two equal orders meet. Whitebox runs here, so run this file alone, never under
xdist.
"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest
from pydantic import ValidationError

from hydromodpy.errors import ConfigError, TerrainError
from hydromodpy.terrain import streams as st
from hydromodpy.terrain.dem import Raster, Site

# -- the threshold ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "cell", "expected"),
    [
        # 0.1 km2 over 25 m cells: 1e5 m2 / 625 m2 = 160 cells
        ({"threshold_area_km2": 0.1}, 25.0, 160.0),
        # 1 km2 over 10 m cells: 1e6 / 100
        ({"threshold_area_km2": 1.0}, 10.0, 10000.0),
        ({"threshold_mode": "cells", "threshold_cells": 37.5}, 25.0, 37.5),
    ],
)
def test_threshold_cells(kwargs, cell, expected):
    assert st.threshold_cells(st.RiverNetwork(enabled=True, **kwargs), cell) == expected


@pytest.mark.parametrize(
    "kwargs",
    [
        {"threshold_mode": "area_km2"},
        {"threshold_mode": "cells"},
        {"threshold_area_km2": 1.0, "threshold_cells": 5.0},
        {"threshold_mode": "cells", "threshold_cells": 5.0, "threshold_area_km2": 1.0},
    ],
)
def test_threshold_validator_refusals(kwargs):
    with pytest.raises(ValidationError, match=r"HMPY\.E102: "):
        st.RiverNetwork(enabled=True, **kwargs)


def test_threshold_negative_refusal():
    with pytest.raises(ValidationError):
        st.RiverNetwork(enabled=True, threshold_area_km2=-1.0)


def test_threshold_cells_refusals():
    with pytest.raises(TerrainError) as err:
        st.threshold_cells(st.RiverNetwork(enabled=True, threshold_area_km2=1.0), 0.0)
    assert err.value.code == "E1003"
    with pytest.raises(ConfigError) as cfg_err:
        st.threshold_cells(st.RiverNetwork(enabled=False), 10.0)
    assert cfg_err.value.code == "E102"


def test_table_name():
    assert st.table_name("generated") == "geographic_hydrographic_network_generated"
    assert st.table_name("reference") == "geographic_hydrographic_network_reference"
    with pytest.raises(ConfigError) as err:
        st.table_name("nope")
    assert err.value.code == "E101"


# -- the canonical network: names, CRS, clip, trace ------------------------------


def _frame(lines, crs="EPSG:2154"):
    import geopandas as gpd

    return gpd.GeoDataFrame(geometry=lines, crs=crs)


def test_network_in_crs_and_cut():
    from shapely.geometry import LineString

    line = LineString([(0, 0), (100, 0), (100, 100)])
    frame = _frame([line], crs="EPSG:4326")
    moved = st.network_in_crs(frame, "EPSG:2154")
    assert str(moved.crs) == "EPSG:2154"
    assert moved.geometry.iloc[0].length > 0
    # a frame with no CRS is read as WGS84
    assert str(st.network_in_crs(_frame([line]), "EPSG:4326").crs) == "EPSG:4326"


def test_cut_network_keeps_only_the_parts_inside():
    from shapely.geometry import LineString, box

    frame = _frame([LineString([(0, 0), (100, 0)]), LineString([(200, 0), (300, 0)])])
    cut = st.cut_network(frame, box(0, -10, 150, 10), "EPSG:2154")
    assert len(cut) == 1
    assert cut.geometry.iloc[0].length == pytest.approx(100.0)


def test_river_trace_opens_multi_part_lines():
    from shapely.geometry import LineString, MultiLineString

    frame = _frame(
        [MultiLineString([[(0, 0), (1, 1)], [(2, 2), (3, 3)]]), LineString([(5, 5), (6, 6)])]
    )
    assert len(st.river_trace(frame)) == 3
    assert st.river_trace(_frame([])) == ()
    assert st.river_trace(_frame([LineString([(0, 0), (1, 1)])], crs=None)) == ()


def test_line_parts_refuse_a_non_line():
    from shapely.geometry import LineString, box

    assert len(st.line_parts([LineString([(0, 0), (1, 1)]), None])) == 1
    with pytest.raises(TerrainError) as err:
        st.line_parts([box(0, 0, 1, 1)], refusal="the rule rasterizes lines")
    assert err.value.code == "E1003"


def test_d8_receivers_follow_the_codes():
    pointer = np.zeros((3, 3), dtype=np.int16)
    pointer[0, 0] = 2  # east
    pointer[1, 1] = 8  # south
    pointer[2, 2] = 4  # south-east, off the grid
    pointer[0, 2] = 64  # north-west, off the grid
    receivers = st.d8_receivers(pointer)
    n = 3
    assert receivers[0 * n + 0] == 0 * n + 1
    assert receivers[1 * n + 1] == 2 * n + 1
    assert receivers[2 * n + 2] == -1  # south-east of the last row leaves the grid
    assert receivers[0 * n + 2] == -1  # north-west of the first row leaves the grid
    assert receivers[1 * n + 0] == -1  # code 0 is a pit


def _site(**kw):
    base = dict(
        dem=np.zeros((1, 1)),
        xmin=0.0,
        ymax=1.0,
        dx=1.0,
        dy=1.0,
        crs="EPSG:2154",
        nodata=-9999.0,
        outline=None,
    )
    base.update(kw)
    return Site(**base)


def test_network_table_of_a_site_without_network():
    assert st.network_table(_site()) is None


def test_disabled_network_is_empty(tmp_path):
    assert st.network(_site(), st.RiverNetwork(), tmp_path) == ({}, None, {"enabled": False})
    with pytest.raises(TerrainError) as err:
        st.network(_site(), st.RiverNetwork(enabled=True, threshold_area_km2=1.0), tmp_path)
    assert err.value.code == "E1002"


# -- the Whitebox chain on a synthetic V-shaped DEM --------------------------------


def _valley_dem(n=15, cell=10.0):
    """A V-shaped valley of n x n cells draining to the middle of the last column."""
    rows, cols = np.meshgrid(np.arange(n), np.arange(n), indexing="ij")
    z = (n - 1 - cols) + 2.0 * np.abs(rows - (n - 1) // 2)
    transform = (cell, 0.0, 0.0, 0.0, -cell, n * cell)
    return Raster(z.astype(float), transform, "EPSG:2154", None)


@pytest.fixture(scope="module")
def chain(tmp_path_factory):
    from hydromodpy.terrain import whitebox

    work = tmp_path_factory.mktemp("whitebox")
    dem = _valley_dem()
    pointer = whitebox.d8_pointer(dem, work)
    acc = whitebox.accumulation_of_dem(dem, work)
    return dem, pointer, acc, work


def _accumulation(acc):
    values = np.asarray(acc.values, dtype=float)
    nodata = acc.nodata
    if nodata is not None:
        values = np.where(values == nodata, 0.0, values)
    return np.nan_to_num(values, nan=0.0)


def test_accumulation_grows_downstream_and_the_outlet_holds_the_basin(chain):
    dem, pointer, acc, _ = chain
    receivers = st.d8_receivers(pointer.values)
    accumulation = _accumulation(acc).reshape(-1)
    n = dem.shape[0] * dem.shape[1]
    for cell in range(receivers.size):
        down = receivers[cell]
        if down >= 0:
            assert accumulation[down] >= accumulation[cell]
    outlet = int(np.argmax(accumulation))
    assert accumulation[outlet] == n  # every cell drains to the outlet


def test_stream_threshold_keeps_exactly_the_cells_above_it(chain):
    from hydromodpy.terrain import whitebox

    _, _, acc, work = chain
    threshold = 20.0
    streams = whitebox.extract_streams(acc, threshold, True, work)
    accumulation = _accumulation(acc)
    cells = np.asarray(streams.values)
    assert np.array_equal(cells > 0, accumulation > threshold)


def test_pruning_never_adds_a_cell(chain):
    from hydromodpy.terrain import whitebox

    dem, pointer, acc, work = chain
    streams = whitebox.extract_streams(acc, 20.0, True, work)
    pruned = whitebox.remove_short_streams(pointer, streams, 50.0, work)
    before = np.asarray(streams.values) > 0
    after = np.asarray(pruned.values) > 0
    assert np.all(after <= before)
    assert after.any()  # the main stem is longer than 50 m


def test_strahler_never_decreases_downstream_and_rises_by_one(chain):
    from hydromodpy.terrain import whitebox

    _, pointer, acc, work = chain
    streams = whitebox.extract_streams(acc, 20.0, True, work)
    order = np.asarray(whitebox.strahler_order(pointer, streams, work).values).reshape(-1)
    receivers = st.d8_receivers(pointer.values)
    stream = (np.asarray(streams.values) > 0).reshape(-1)
    for cell in range(receivers.size):
        down = receivers[cell]
        if down >= 0 and stream[cell] and stream[down]:
            assert order[down] >= order[cell]
            if order[down] > order[cell]:
                assert order[down] == order[cell] + 1
    assert order.max() >= 2  # the two arms of the V meet


def test_each_link_has_one_outlet(chain):
    from hydromodpy.terrain import whitebox

    _, pointer, acc, work = chain
    streams = whitebox.extract_streams(acc, 20.0, True, work)
    links = np.asarray(whitebox.stream_links(pointer, streams, work).values)
    receivers = st.d8_receivers(pointer.values)
    assert np.all(links[streams.values > 0] > 0)
    for link_id in np.unique(links[links > 0]):
        cells = np.flatnonzero(links.reshape(-1) == link_id)
        leaving = sum(
            1 for c in cells if receivers[c] < 0 or links.reshape(-1)[receivers[c]] != link_id
        )
        assert leaving == 1


def test_the_active_channel_is_the_pruned_network_when_pruning_is_on():
    raw, pruned, links = object(), object(), object()
    site = SimpleNamespace(rasters={"dem_streams_full": raw})
    assert st.active_channel(site) is raw
    site.rasters["dem_streams_pruned_full"] = pruned
    assert st.active_channel(site) is pruned
    site.rasters["dem_stream_link_id_full"] = links  # numbered on the pruned network
    assert st.active_channel(site) is links
    assert st.active_channel(SimpleNamespace(rasters={})) is None
