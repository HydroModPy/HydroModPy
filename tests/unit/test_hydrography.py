"""Hydrography sources: the stream raster of the oracle, the offline replay, the refusals.

Expected numbers come from the v2: the oracle `forcing|hydrography_streams` of example_00 and
example_04, and `cut_network` of the v2 on the cached BD Topage file `2a58bb92`.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import numpy as np
import pytest
from pydantic import ValidationError

from hydromodpy.call import Bounds, Call
from hydromodpy.data import hydrography as hy
from hydromodpy.data.source import Request
from hydromodpy.errors import DataError, NotFoundError
from hydromodpy.terrain.dem import Raster

REF = Path("/home/bb/.cache/hmp-frozen/74654eb1d/examples/data/hydrography")
NOTES = Path("/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21")
ORACLE = NOTES / "oracle/cases/projects"
RUNS = Path.home() / ".cache/hmp-cible-oracle/runs/projects"
need_ref = pytest.mark.skipif(not REF.exists(), reason="v2 example data missing")

ORACLE_CASES = [
    ("example_00", "aber_example_00", "regional_stream_network.shp", (28, 35), 22.0),
    ("example_04", "nancon_intermittence_mf6", "nancon_stream_network.gpkg", (172, 157), 59592.0),
]


def _grid_and_mask(case: str, run: str):
    fields = ORACLE / case / run / "fields.npz"
    watershed = next((RUNS / case).glob("**/exports/watershed.gpkg"), None)
    if not fields.exists() or watershed is None:
        pytest.skip("oracle snapshot missing")
    f = np.load(fields)
    x, y = f["geographic|watershed_dem_x"], f["geographic|watershed_dem_y"]
    dx, dy = x[1] - x[0], y[1] - y[0]
    shape, crs = hy.read_mask(watershed)
    grid = Raster(
        f["geographic|watershed_dem"], (dx, 0.0, x[0] - dx / 2, 0.0, dy, y[0] - dy / 2), crs, None
    )
    return grid, shape, crs, f["forcing|hydrography_streams"]


@need_ref
@pytest.mark.parametrize(("case", "run", "name", "shape", "total"), ORACLE_CASES)
def test_file_source_burns_the_oracle_raster(tmp_path, case, run, name, shape, total):
    grid, mask, crs, expected = _grid_and_mask(case, run)
    request = Request(variable="hydrography", folder=tmp_path / "d", crs=crs, mask=mask, grid=grid)
    loaded = hy.SOURCES["hydrography_file"](
        hy.HydrographyFile(path=REF / name), request, Call.local(tmp_path)
    )
    burned = loaded.rasters[0].values
    assert burned.shape == shape == expected.shape
    assert burned.dtype == expected.dtype
    assert np.array_equal(burned, expected, equal_nan=True)
    assert np.nansum(burned) == total
    assert loaded.features.crs == crs


# -- BD Topage replayed from the cache, offline ------------------------------------------------


def _replayed(tmp_path):
    folder = tmp_path / "data" / "hydrography"
    folder.mkdir(parents=True)
    for suffix in ("", ".json"):
        shutil.copy(REF / f"hydrography_bdtopage_2a58bb92.gpkg{suffix}", folder)
    from shapely.geometry import box as rectangle

    request = Request(
        variable="hydrography",
        folder=folder,
        crs="EPSG:2154",
        mask=rectangle(325000, 6803000, 330000, 6806000),
    )
    call = Call.bounded(tmp_path, hosts=frozenset())  # offline: any download is refused
    return request, call


@need_ref
def test_bdtopage_replays_offline_from_the_cache(tmp_path):
    request, call = _replayed(tmp_path)
    loaded = hy.SOURCES["hydrography_bdtopage"](hy.HydrographyBdtopage(), request, call)
    net = loaded.features
    assert len(net) == 88
    assert round(float(net.length.sum()), 3) == 18540.748
    assert net["permanence"].value_counts().to_dict() == {"permanent": 65, "intermittent": 23}
    assert len(hy.permanent_reaches(net)) == 65
    assert loaded.rasters == ()


@need_ref
def test_bdtopage_force_refresh_reaches_for_the_network_and_is_refused_offline(tmp_path):
    request, call = _replayed(tmp_path)
    with pytest.raises(Exception, match="E107|offline|not allowed|host"):
        hy.SOURCES["hydrography_bdtopage"](
            hy.HydrographyBdtopage(force_refresh=True), request, call
        )


@need_ref
def test_bdtopage_cache_row_of_another_question_is_a_miss(tmp_path):
    request, call = _replayed(tmp_path)
    sidecar = request.folder / "hydrography_bdtopage_2a58bb92.gpkg.json"
    sidecar.write_text(sidecar.read_text().replace("Topage2026", "Topage2030"))
    with pytest.raises(Exception, match="E107|host"):
        hy.SOURCES["hydrography_bdtopage"](hy.HydrographyBdtopage(), request, call)


# -- kernels -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("column", "expected"),
    [
        ("num", [10.0, 20.0, 30.0]),  # a numeric column is kept
        ("txt", [1, 2, 3]),  # text is replaced by the feature number
        ("absent", [1, 2, 3]),  # a missing column too
    ],
)
def test_numeric_field(column, expected):
    import pandas as pd

    frame = pd.DataFrame({"num": [10, 20, 30], "txt": ["a", "b", "c"]})
    assert hy.numeric_field(frame, column).tolist() == expected


@pytest.mark.parametrize(
    ("values", "mapped", "warned"),
    [
        (["Permanent", "Intermittent", "Éphémère", "Sec", "Inconnue"], None, False),
        (["permanent", "weird"], ["permanent", "unknown"], True),
        (["permanent", None], ["permanent", "unknown"], False),
    ],
)
def test_with_permanence(values, mapped, warned):
    import geopandas as gpd
    from shapely.geometry import Point

    frame = gpd.GeoDataFrame(
        {"PersistanceTH": values}, geometry=[Point(0, 0)] * len(values), crs="EPSG:2154"
    )
    out, notes = hy.with_permanence(frame)
    if mapped is None:
        mapped = ["permanent", "intermittent", "ephemeral", "dry", "unknown"]
    assert out["permanence"].tolist() == mapped
    assert bool(notes) is warned


def test_merge_networks_unknown_permanence_and_cut():
    import geopandas as gpd
    from shapely.geometry import LineString, box

    a = gpd.GeoDataFrame(
        {"permanence": ["permanent"]}, geometry=[LineString([(0, 0), (10, 0)])], crs="EPSG:2154"
    )
    b = gpd.GeoDataFrame(geometry=[LineString([(2, 1), (8, 1)])], crs="EPSG:2154")
    out = hy.merge_networks([a, b], box(0, -1, 5, 2), "EPSG:2154")
    assert out["permanence"].tolist() == ["permanent", "unknown"]
    assert [round(g.length, 6) for g in out.geometry] == [5.0, 3.0]


# -- refusals ------------------------------------------------------------------------------


def test_request_without_a_shape_is_refused(tmp_path):
    request = Request(variable="hydrography", folder=tmp_path)
    with pytest.raises(DataError, match="E207"):
        hy.shape_of(request)


def test_missing_file_is_refused(tmp_path):
    request = Request(variable="hydrography", folder=tmp_path)
    with pytest.raises(NotFoundError, match="E211"):
        hy.SOURCES["hydrography_file"](
            hy.HydrographyFile(path=Path("nothing.gpkg")), request, Call.local(tmp_path)
        )


def test_folder_without_network_is_refused(tmp_path):
    (tmp_path / "net").mkdir()
    request = Request(variable="hydrography", folder=tmp_path)
    with pytest.raises(DataError, match="E201"):
        hy.SOURCES["hydrography_file"](
            hy.HydrographyFile(path=Path("net")), request, Call.local(tmp_path)
        )


def test_file_without_crs_is_refused(tmp_path):
    import geopandas as gpd
    from shapely.geometry import LineString

    gpd.GeoDataFrame(geometry=[LineString([(0, 0), (1, 1)])]).to_file(tmp_path / "n.gpkg")
    request = Request(variable="hydrography", folder=tmp_path)
    with pytest.raises(DataError, match="E201.*no CRS"):
        hy.SOURCES["hydrography_file"](
            hy.HydrographyFile(path=Path("n.gpkg")), request, Call.local(tmp_path)
        )


@pytest.mark.parametrize(
    "entry",
    [
        {"source": "bdtopage", "page_size": 0},
        {"source": "euhydro", "euhydro_page_size": 0},
        {"source": "osm", "waterway_types": []},
        {"source": "osm", "waterway_types": [" "]},
        {"source": "file"},
        {"source": "file", "path": "a", "page_size": 5},
        {"source": "nowhere"},
    ],
)
def test_options_refuse(entry):
    with pytest.raises(ValidationError):
        hy.HydrographyData(sources=[entry])


def test_sources_and_sections():
    assert sorted(hy.SOURCES) == [
        "hydrography_bdtopage",
        "hydrography_euhydro",
        "hydrography_file",
        "hydrography_osm",
        "hydrography_url",
    ]
    assert hy.SECTIONS == {"hydrography": hy.HydrographyData}
    assert hy.HydrographyData(sources=[{"source": "osm"}]).sources[0].waterway_types == [
        "river",
        "stream",
    ]
    assert Bounds(hosts=frozenset()).hosts == frozenset()
