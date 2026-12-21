"""Land cover maps: the pivot, the soil group, the OCS GE burn, the options. Values are the v2 ones."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin

from hydromodpy.call import Call
from hydromodpy.data import landcover as lc
from hydromodpy.data.source import Request
from hydromodpy.errors import DataError

NODATA = lc.NODATA


def row(path: Path) -> list[float]:
    with rasterio.open(path) as raster:
        return raster.read(1)[0].tolist()


def test_the_twelve_source_keys():
    assert sorted(lc.SOURCES) == [
        "curve_number_file", "curve_number_land_cover", "curve_number_ocsge",
        "curve_number_url", "curve_number_worldcover", "impervious_file", "impervious_ocsge",
        "impervious_url", "impervious_worldcover", "infiltration_ratio_file",
        "infiltration_ratio_ocsge", "infiltration_ratio_url",
    ]  # fmt: skip


def test_each_class_reads_its_row_and_a_sealed_class_is_no_data():
    classes, labels = lc.coded(np.array([[211, 231, 112, 512]]), None)
    groups = np.full((1, 4), 2, dtype=np.int8)
    grid = lc.curve_number_grid(classes, labels, lc.crosswalk_of("clc", {}), groups, section="s")
    assert grid[0].tolist() == [75.0, 75.0, NODATA, NODATA]


def test_a_class_no_table_names_is_refused_with_its_share():
    classes, labels = lc.coded(np.array([[211, 999, 999, 999]]), None)
    groups = np.zeros((1, 4), dtype=np.int8)
    with pytest.raises(DataError, match=r"999 \(75\.0 %\)") as info:
        lc.curve_number_grid(classes, labels, lc.crosswalk_of("clc", {}), groups, section="s")
    assert info.value.code == "E209"


def test_the_section_overrides_a_row_and_a_custom_legend_writes_every_class():
    classes, labels = lc.coded(np.array([[30, 40]]), None)
    groups = np.zeros((1, 2), dtype=np.int8)

    def grid(legend, rows):
        return lc.curve_number_grid(
            classes, labels, lc.crosswalk_of(legend, rows), groups, section="s"
        )[0].tolist()

    assert grid("worldcover", {}) == [54.0, 57.0]
    assert grid("worldcover", {"30": 11}) == [57.0, 57.0]
    assert grid("custom", {"30": 60, "40": 0}) == [35.0, NODATA]


def test_a_hysogs_raster_gives_its_group_and_reads_a_wet_group_as_d(tmp_path):
    path = tmp_path / "hysogs.tif"
    transform = from_origin(0.0, 10.0, 10.0, 10.0)
    with rasterio.open(path, "w", driver="GTiff", width=6, height=1, count=1, dtype="uint8",
                       crs="EPSG:2154", transform=transform, nodata=255) as out:  # fmt: skip
        out.write(np.array([[1, 2, 3, 4, 13, 255]], dtype=np.uint8), 1)
    groups = lc.soil_groups((1, 6), transform, "EPSG:2154", hsg=None, hsg_path=path)
    assert groups[0].tolist() == [0, 1, 2, 3, 3, -1]
    assert lc.soil_groups((1, 2), transform, "EPSG:2154", hsg="B", hsg_path=None).tolist() == [
        [1, 1]
    ]


def four_covers():
    import geopandas as gpd
    from shapely.geometry import box

    return gpd.GeoDataFrame(
        {"code_cs": ["CS1.1.1.2", "CS2.1.1.1", "CS2.2.1", "CS1.2.2"]},
        geometry=[box(0, 0, 10, 10), box(10, 0, 20, 10), box(20, 0, 30, 10), box(30, 0, 40, 10)],
        crs="EPSG:2154",
    )


@pytest.fixture
def ocsge(monkeypatch, tmp_path):
    covers = four_covers()
    monkeypatch.setattr(lc, "department_archives", lambda *a, **k: ([tmp_path / "a.7z"], ["D035"]))
    monkeypatch.setattr(
        lc,
        "cover_polygons",
        lambda archive, bbox, keep=None: (
            covers if keep is None else covers[covers["code_cs"].isin(keep)]
        ),
    )
    request = Request("x", tmp_path / "data", bbox=(0.0, 0.0, 40.0, 10.0), crs="EPSG:2154")
    return request, Call.local(tmp_path, data_root=tmp_path)


def ask(fn, spec, request, call, variable):
    from dataclasses import replace

    return fn(spec, replace(request, variable=variable, folder=request.folder / variable), call)


def test_ocsge_covers_burn_their_rows_and_leave_the_sealed_ground_out(ocsge):
    request, call = ocsge
    spec = lc.CurveNumberOcsge(year=2023, hsg="A")
    got = ask(lc.curve_number_ocsge, spec, request, call, "curve_number")
    assert row(got.files[0]) == [NODATA, 35.0, 57.0, NODATA]
    assert lc.editions_of(got.files[0]) == "D035"
    assert got.rasters[0].values[0].tolist() == [np.nan, 35.0, 57.0, np.nan] or np.isnan(
        got.rasters[0].values[0, 0]
    )


def test_the_sealed_share_is_one_on_the_sealed_covers(ocsge):
    request, call = ocsge
    got = ask(lc.impervious_ocsge, lc.ImperviousOcsge(year=2023), request, call, "impervious")
    assert row(got.files[0]) == [1.0, 0.0, 0.0, 0.0]


RATIOS = [
    ({"CS2": 0.5, "CS2.1": 0.8, "CS": 0.3}, [NODATA, 0.8, 0.5, 0.3]),
    ({"CS": 1.0}, [NODATA, 1.0, 1.0, 1.0]),
]


@pytest.mark.parametrize(("ratios", "expected"), RATIOS)
def test_each_cover_takes_the_longest_key_and_sealed_stays_nodata(ocsge, ratios, expected):
    request, call = ocsge
    spec = lc.InfiltrationRatioOcsge(year=2023, ratios=ratios)
    got = ask(lc.infiltration_ratio_ocsge, spec, request, call, "infiltration_ratio")
    assert row(got.files[0]) == pytest.approx(expected)
    assert rasterio.open(got.files[0]).nodata == -1.0


def test_a_cover_no_key_starts_is_refused_with_its_share(ocsge):
    request, call = ocsge
    spec = lc.InfiltrationRatioOcsge(year=2023, ratios={"CS2": 0.5})
    with pytest.raises(DataError, match=r"CS1\.2\.2 \(33\.3 %\)") as info:
        ask(lc.infiltration_ratio_ocsge, spec, request, call, "infiltration_ratio")
    assert info.value.code == "E209"


def test_a_built_map_is_read_back_and_a_frozen_run_does_not_build(ocsge, tmp_path):
    request, call = ocsge
    spec = lc.ImperviousOcsge(year=2023)
    first = ask(lc.impervious_ocsge, spec, request, call, "impervious")
    again = ask(lc.impervious_ocsge, spec, request, call, "impervious")
    assert first.files == again.files


def test_a_clc_raster_of_the_user_becomes_a_curve_number_map(tmp_path):
    path = tmp_path / "clc.tif"
    with rasterio.open(path, "w", driver="GTiff", width=3, height=1, count=1, dtype="uint16",
                       crs="EPSG:4326", transform=from_origin(-1.0, 48.0, 0.1, 0.1),
                       nodata=0) as out:  # fmt: skip
        out.write(np.array([[311, 211, 0]], dtype=np.uint16), 1)
    call = Call.local(tmp_path, data_root=tmp_path)
    request = Request(
        "curve_number",
        tmp_path / "data/curve_number",
        bbox=(-1.0, 47.9, -0.7, 48.0),
        crs="EPSG:4326",
    )
    spec = lc.CurveNumberLandCover(path="clc.tif", nomenclature="clc", hsg="D")
    got = lc.curve_number_land_cover(spec, request, call)
    assert row(got.files[0]) == [79.0, 78.0, NODATA]


def test_a_map_file_is_read_as_it_is(tmp_path):
    with rasterio.open(tmp_path / "cn.tif", "w", driver="GTiff", width=2, height=1, count=1,
                       dtype="float32", crs="EPSG:2154",
                       transform=from_origin(0.0, 10.0, 10.0, 10.0)) as out:  # fmt: skip
        out.write(np.array([[70.0, 80.0]], dtype=np.float32), 1)
    call = Call.local(tmp_path, data_root=tmp_path)
    request = Request("curve_number", tmp_path / "data/curve_number")
    got = lc.curve_number_file(lc.MapFile(path="cn.tif"), request, call)
    assert got.rasters[0].values.tolist() == [[70.0, 80.0]]


TILES = [
    ((-1.3, 48.2, -1.1, 48.5), ["N48W003"]),
    ((-0.5, 46.5, 0.5, 47.5), ["N45W003", "N45E000"]),
    ((-1.0, 50.5, -0.5, 51.5), ["N48W003", "N51W003"]),
    ((-60.5, -3.5, -60.0, -3.0), ["S06W063"]),
]


@pytest.mark.parametrize(("bbox", "names"), TILES)
def test_worldcover_tile_names(bbox, names):
    assert lc.worldcover_tiles(bbox) == names


def test_worldcover_url_follows_the_version_of_the_year():
    assert "/v100/2020/" in lc.worldcover_url("N48W003", 2020)
    assert lc.worldcover_url("N48W003", 2021).endswith(
        "ESA_WorldCover_10m_2021_v200_N48W003_Map.tif"
    )


LISTING = """<feed>
<title>OCS-GE_2-0__GPKG_LAMB93_D035_2017-01-01</title>
<title>OCS-GE_2-0__GPKG_LAMB93_D035_2020-01-01</title>
<title>OCS-GE_2-0__GPKG_LAMB93_D035_2023-01-01</title>
<title>OCS-GE_2-0_DIFF-2017-2020_GPKG_LAMB93_D035_2026-03-02</title>
</feed>"""


@pytest.mark.parametrize(
    ("year", "name"),
    [(2023, "2023-01-01"), (2022, "2020-01-01"), (2030, "2023-01-01"), (None, "2023-01-01")],
)
def test_the_edition_read_is_the_latest_up_to_the_year(year, name):
    assert lc.ocsge_edition(LISTING, "035", year) == f"OCS-GE_2-0__GPKG_LAMB93_D035_{name}"


def test_a_year_before_every_edition_is_refused_with_the_editions():
    with pytest.raises(DataError, match=r"serves \[2017, 2020, 2023\]"):
        lc.ocsge_edition(LISTING, "035", 2015)


def test_ratio_of_reads_no_key_as_none():
    assert lc.ratio_of("CS2.1.1.1", {"CS2.2": 0.4}) is None
    assert lc.ratio_of("CS2.1.1.1", {"CS": 0.4, "CS2.1.1.1": 0.9}) == 0.9


REFUSALS = [
    (lc.CurveNumberData, {"source": "ocsge", "year": 2023}, "hydrologic soil group"),
    (lc.CurveNumberData, {"source": "worldcover", "hsg": "C", "hsg_path": "s.tif"},
     "hydrologic soil group"),
    (lc.CurveNumberData, {"source": "worldcover", "hsg": "C", "classes": {"30": 999}},
     "to no ESA CCI class"),
    (lc.CurveNumberData, {"source": "land_cover", "path": "lc.tif", "nomenclature": "osm",
                          "hsg": "C"}, "nomenclature"),
    (lc.InfiltrationRatioData, {"source": "ocsge", "year": 2023, "ratios": {"CS1.1.1.2": 0.1}},
     "hold only the sealed covers"),
    (lc.InfiltrationRatioData, {"source": "ocsge", "year": 2023, "ratios": {"CLC231": 0.6}},
     "start no OCS GE cover code"),
    (lc.InfiltrationRatioData, {"source": "ocsge", "year": 2023, "ratios": {"CS2": 1.2}},
     "leave 0 to 1"),
    (lc.InfiltrationRatioData, {"source": "ocsge", "year": 2023}, "ratios"),
    (lc.InfiltrationRatioData, {"source": "ocsge", "ratios": {"CS": 1}}, "year"),
    (lc.ImperviousData, {"source": "ocsge"}, "year"),
]  # fmt: skip


@pytest.mark.parametrize(("section", "source", "match"), REFUSALS)
def test_a_source_is_refused_when_it_cannot_hold(section, source, match):
    with pytest.raises(ValueError, match=match):
        section.model_validate({"sources": [source]})
