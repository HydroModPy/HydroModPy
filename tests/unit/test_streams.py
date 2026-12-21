"""The stream network of a site, the canonical network and its tools, against HydroModPy 2.

The oracle test builds the site of the cheze_valley case from its product store and compares
the lines to the oracle table. Whitebox runs here, so run this file alone, never under xdist.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from pydantic import ValidationError

from hydromodpy.errors import ConfigError, TerrainError
from hydromodpy.terrain import streams as st
from hydromodpy.terrain.dem import Raster, Site

ORACLE = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle"
    "/cases/projects/cheze_valley/cheze_valley"
)
STORE = Path.home() / (
    ".cache/hmp-cible-oracle/runs/projects/cheze_valley/projects/case/.hmp/products/d6/"
    "d60dc5e50bcec3094e5b480c396e548301590d93244f300d60709bf1844b2722"
)


@pytest.mark.parametrize(
    ("kwargs", "cell", "expected"),
    [
        ({"threshold_area_km2": 0.1}, 25.0, 160.0),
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
        {"threshold_area_km2": -1.0},
    ],
)
def test_threshold_refusals(kwargs):
    with pytest.raises(ValidationError):
        st.RiverNetwork(enabled=True, **kwargs)


def test_threshold_cell_refusal():
    with pytest.raises(TerrainError) as err:
        st.threshold_cells(st.RiverNetwork(enabled=True, threshold_area_km2=1.0), 0.0)
    assert err.value.code == "E1003"


def test_missing_threshold_sentence():
    assert st.missing_threshold(st.RiverNetwork(threshold_area_km2=0.5), "a mesh") is None
    text = st.missing_threshold(st.RiverNetwork(), "a mesh")
    assert "threshold_area_km2" in text
    assert "threshold_mode = 'area_km2'" in text


def test_table_name():
    assert st.table_name("generated") == "geographic_hydrographic_network_generated"
    with pytest.raises(ConfigError):
        st.table_name("nope")


def _frame(lines, crs="EPSG:2154"):
    import geopandas as gpd

    return gpd.GeoDataFrame(geometry=lines, crs=crs)


def test_compare_networks_rows():
    from shapely.geometry import LineString

    ref = _frame([LineString([(0, 0), (1000, 0)])])
    cand = _frame([LineString([(0, 20), (500, 20)]), LineString([(500, 200), (900, 200)])])
    cmp = st.compare_networks(ref, cand, tolerance_m=50.0)
    assert cmp.reference_total_length_m == pytest.approx(1000.0)
    assert cmp.candidate_total_length_m == pytest.approx(900.0)
    assert cmp.matched_candidate_length_m == pytest.approx(500.0)
    assert cmp.extra_candidate_length_m == pytest.approx(400.0)
    assert cmp.reference_coverage_ratio == pytest.approx(0.55, abs=0.06)
    assert cmp.hausdorff_distance_m == pytest.approx(223.6068, abs=1e-3)
    row = cmp.record(case="a")
    assert row["case"] == "a"
    assert row["candidate_segment_count"] == 2


def test_compare_identical_and_empty():
    from shapely.geometry import LineString

    ref = _frame([LineString([(0, 0), (100, 0)])])
    same = st.compare_networks(ref, ref, tolerance_m=0.0)
    assert same.length_f1_ratio == pytest.approx(1.0)
    assert same.hausdorff_distance_m == 0.0
    none = st.compare_networks(ref, _frame([]), tolerance_m=10.0)
    assert none.candidate_match_ratio is None
    assert none.reference_coverage_ratio == 0.0
    with pytest.raises(ConfigError):
        st.compare_networks(ref, ref, tolerance_m=-1.0)


def test_heads_of_a_y():
    from shapely.geometry import LineString, box

    lines = [
        LineString([(0, 0), (50, 50)]),
        LineString([(100, 0), (50, 50)]),
        LineString([(50, 50), (50, 200)]),
    ]
    found = st.network_head_candidates(lines, mesh_crs="EPSG:2154", geometry_crs="EPSG:2154")
    assert found.n_candidates == 3
    assert found.n_cut_ends == 0
    cut = st.network_head_candidates(
        lines,
        mesh_crs="EPSG:2154",
        geometry_crs="EPSG:2154",
        cut_outline=box(-10, -10, 110, 200),
        cut_crs="EPSG:2154",
        outlet_xy=(50.0, 200.0),
    )
    assert cut.n_candidates == 2
    assert cut.n_cut_ends == 1


def test_heads_refuse_a_polygon():
    from shapely.geometry import box

    with pytest.raises(TerrainError):
        st.network_head_candidates(
            [box(0, 0, 1, 1)], mesh_crs="EPSG:2154", geometry_crs="EPSG:2154"
        )


def test_agreement_on_a_straight_slope():
    from shapely.geometry import LineString, box

    pointer = np.full((5, 5), 8, dtype=np.int16)  # every cell drains south
    pointer[4, :] = 0
    raster = Raster(pointer, (1.0, 0.0, 0.0, 0.0, -1.0, 5.0), "EPSG:2154", -32768.0)
    area = box(0, 0, 5, 5)
    short = st.network_dem_agreement(raster, area, [LineString([(2.5, 4.9), (2.5, 3.1)])])
    assert (short.n_network_cells, short.n_closure_cells, short.alpha) == (2, 5, 0.4)
    assert st.agreement_warning(short) is not None
    across = st.network_dem_agreement(raster, area, [LineString([(0.5, 4.5), (4.5, 4.5)])])
    assert (across.n_closure_cells, across.alpha) == (25, 0.2)
    bottom = st.network_dem_agreement(raster, area, [LineString([(0.5, 0.5), (4.5, 0.5)])])
    assert bottom.alpha == 1.0
    skew = st.network_dem_agreement(raster, area, [LineString([(2.5, 4.5), (2.5, 0.5)])])
    assert skew.alpha == 1.0
    with pytest.raises(TerrainError):
        st.network_dem_agreement(raster, area, [])


def test_agreement_warning_low():
    low = st.NetworkAgreement(n_network_cells=5, n_closure_cells=10, alpha=0.5)
    assert "0.500" in st.agreement_warning(low)


def test_river_trace_and_table():
    from shapely.geometry import LineString, MultiLineString

    frame = _frame(
        [MultiLineString([[(0, 0), (1, 1)], [(2, 2), (3, 3)]]), LineString([(5, 5), (6, 6)])]
    )
    assert len(st.river_trace(frame)) == 3
    assert st.river_trace(_frame([])) == ()
    site = Site(
        dem=np.zeros((1, 1)),
        xmin=0.0,
        ymax=1.0,
        dx=1.0,
        dy=1.0,
        crs="EPSG:2154",
        nodata=-9999.0,
        outline=None,
    )
    assert st.network_table(site) is None


@pytest.mark.skipif(not (STORE / "dem_fill.tif").exists(), reason="oracle store is missing")
def test_oracle_cheze_valley(tmp_path):
    import geopandas as gpd
    import rasterio
    from shapely.geometry import box

    def read(name):
        with rasterio.open(STORE / name) as src:
            return Raster(src.read(1), tuple(src.transform)[:6], src.crs.to_string(), src.nodata)

    conditioned, pointer = read("dem_fill.tif"), read("dem_direc.tif")
    tables = ORACLE / "tables"
    watershed = gpd.read_parquet(tables / "geographic_watershed.parquet").geometry.iloc[0]
    site = Site(
        dem=conditioned.values,
        xmin=300000.0,
        ymax=6702500.0,
        dx=25.0,
        dy=25.0,
        crs="EPSG:2154",
        nodata=-9999.0,
        outline=box(300000, 6700000, 302500, 6702500),
        conditioned=conditioned,
        pointer=pointer,
        polygons={"watershed": watershed},
    )
    options = st.RiverNetwork(enabled=True, threshold_area_km2=0.1)
    rasters, lines, summary = st.network(site, options, tmp_path)
    assert set(rasters) == {
        st.ACCUMULATION, st.STREAMS_FULL, st.STREAMS, st.ORDER_FULL, st.ORDER,
        st.LINKS_FULL, st.LINKS,
    }  # fmt: skip
    # Values of the v2 run of the same inputs.
    assert summary["threshold_cells"] == 160.0
    assert summary["stream_pixel_count"] == 153
    assert summary["segment_count"] == 3
    assert summary["network_total_length_m"] == 3800.0
    assert summary["max_strahler_order"] == 2.0
    assert summary["catchment_area_km2"] == 6.25
    from dataclasses import replace

    table = st.network_table(replace(site, network=lines))
    expected = gpd.read_parquet(tables / "geographic_hydrographic_network_generated.parquet")
    assert list(table.columns) == list(expected.columns)
    assert table.dtypes.equals(expected.dtypes)
    assert table.crs == expected.crs
    assert [g.wkb for g in table.geometry] == [g.wkb for g in expected.geometry]
    assert list(table.FID) == list(expected.FID)


def test_disabled_network_is_empty(tmp_path):
    site = Site(
        dem=np.zeros((1, 1)),
        xmin=0.0,
        ymax=1.0,
        dx=1.0,
        dy=1.0,
        crs="EPSG:2154",
        nodata=-9999.0,
        outline=None,
    )
    assert st.network(site, st.RiverNetwork(), tmp_path) == ({}, None, {"enabled": False})
    with pytest.raises(TerrainError):
        st.network(site, st.RiverNetwork(enabled=True, threshold_area_km2=1.0), tmp_path)
