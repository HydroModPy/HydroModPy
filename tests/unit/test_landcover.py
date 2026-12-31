"""Land cover laws: the curve number is a published GCN250 row of the pivot class, the soil
group of a HYSOGs code, the sealed share and the infiltration ratio burn on the 10 m grid.

The OCS GE archive is a small 7z written by the test; only the download of the listing is
stubbed, everything from the archive to the burned map runs. No network is opened.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin

from hydromodpy.call import Call
from hydromodpy.data import landcover as lc
from hydromodpy.data.http import ServiceAddresses
from hydromodpy.data.source import Request
from hydromodpy.errors import ConfigError, DataError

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


def test_each_class_gets_the_gcn250_row_of_its_pivot_and_a_sealed_class_is_no_data():
    classes, labels = lc.coded(np.array([[211, 231, 112, 512]]), None)
    groups = np.full((1, 4), 2, dtype=np.int8)  # soil group C
    grid = lc.curve_number_grid(classes, labels, lc.crosswalk_of("clc", {}), groups, section="s")
    # CLC 211 and 231 are the pivot 11 and 10, CLC 112 and 512 are sealed: no curve number
    assert grid[0].tolist() == [75.0, 75.0, NODATA, NODATA]


def test_a_class_no_table_names_is_refused_with_its_share():
    classes, labels = lc.coded(np.array([[211, 999, 999, 999]]), None)
    groups = np.zeros((1, 4), dtype=np.int8)
    with pytest.raises(DataError, match=r"999 \(75\.0 %\)") as info:
        lc.curve_number_grid(classes, labels, lc.crosswalk_of("clc", {}), groups, section="s")
    assert info.value.code == "E209"


def test_the_section_overrides_a_row_and_a_custom_legend_writes_every_class():
    classes, labels = lc.coded(np.array([[30, 40]]), None)
    groups = np.zeros((1, 2), dtype=np.int8)  # soil group A

    def grid(legend, rows):
        return lc.curve_number_grid(
            classes, labels, lc.crosswalk_of(legend, rows), groups, section="s"
        )[0].tolist()

    assert grid("worldcover", {}) == [54.0, 57.0]  # GCN250 rows of CCI 130 and 10, group A
    assert grid("worldcover", {"30": 11}) == [57.0, 57.0]
    assert grid("custom", {"30": 60, "40": 0}) == [35.0, NODATA]


def test_a_hysogs_raster_gives_its_group_and_a_wet_group_reads_as_d(tmp_path):
    path = tmp_path / "hysogs.tif"
    transform = from_origin(0.0, 10.0, 10.0, 10.0)
    with rasterio.open(path, "w", driver="GTiff", width=6, height=1, count=1, dtype="uint8",
                       crs="EPSG:2154", transform=transform, nodata=255) as out:  # fmt: skip
        out.write(np.array([[1, 2, 3, 4, 13, 255]], dtype=np.uint8), 1)
    groups = lc.soil_groups((1, 6), transform, "EPSG:2154", hsg=None, hsg_path=path)
    assert groups[0].tolist() == [0, 1, 2, 3, 3, -1]  # 1-4 are A-D, 11-14 read as D
    assert lc.soil_groups((1, 2), transform, "EPSG:2154", hsg="B", hsg_path=None).tolist() == [
        [1, 1]
    ]


COVERS = ["CS1.1.1.2", "CS2.1.1.1", "CS2.2.1", "CS1.2.2"]  # sealed, forest, grass, built


def make_archive(tmp_path: Path) -> Path:
    import geopandas as gpd
    import py7zr
    from shapely.geometry import box

    folder = tmp_path / "pkg"
    folder.mkdir()
    covers = gpd.GeoDataFrame(
        {"code_cs": COVERS},
        geometry=[box(i * 10, 0, i * 10 + 10, 10) for i in range(4)],
        crs="EPSG:2154",
    )
    covers.to_file(folder / "OCCUPATION_SOL.gpkg", driver="GPKG")
    archive = tmp_path / "ocs.7z"
    with py7zr.SevenZipFile(archive, "w") as packed:
        packed.write(folder / "OCCUPATION_SOL.gpkg", f"{'x' * 300}/OCCUPATION_SOL.gpkg")
    return archive


def test_an_archive_gives_its_cover_polygons_inside_the_box(tmp_path):
    archive = make_archive(tmp_path)
    frame = lc.cover_polygons(archive, (0.0, 0.0, 40.0, 10.0))
    assert frame["code_cs"].tolist() == COVERS
    assert str(frame.crs) == "EPSG:2154"
    kept = lc.cover_polygons(archive, (0.0, 0.0, 40.0, 10.0), covers=["CS2.1.1.1"])
    assert kept["code_cs"].tolist() == ["CS2.1.1.1"]
    outside = lc.cover_polygons(archive, (1000.0, 1000.0, 1010.0, 1010.0))
    assert outside.empty


def test_the_archives_go_in_the_downloads(monkeypatch, tmp_path):
    name = "OCS-GE_2-0__GPKG_LAMB93_D035_2023"
    monkeypatch.setattr(lc.http, "get", lambda *a, **k: SimpleNamespace(text=name))
    monkeypatch.setattr(lc, "ocsge_edition", lambda *a: name)
    monkeypatch.setattr(lc.http, "download", lambda call, url, path: path.write_bytes(b"7z"))
    call = Call.local(tmp_path, data_root=tmp_path)
    box = (350000.0, 6789000.0, 350100.0, 6789100.0)  # Rennes, one department
    archives, _ = lc.department_archives(call, box, 2023, "impervious", "ocsge")
    assert archives == [tmp_path / "downloads" / "ocsge" / f"{name}.7z"]


@pytest.fixture
def ocsge(monkeypatch, tmp_path):
    archive = make_archive(tmp_path)
    # only the listing download is stubbed: the archive itself is read from disk
    monkeypatch.setattr(
        lc,
        "department_archives",
        lambda *a, **k: ([archive], ["OCS-GE_2-0__GPKG_LAMB93_D035_2023"]),
    )
    call = Call.local(tmp_path, data_root=tmp_path)
    return call


def ask(fn, spec, tmp_path, call, variable):
    request = Request(
        variable, tmp_path / "data" / variable, bbox=(0.0, 0.0, 40.0, 10.0), crs="EPSG:2154"
    )
    return fn(spec, request, call)


def test_ocsge_covers_burn_their_gcn250_row_and_the_sealed_ground_stays_no_data(ocsge, tmp_path):
    call = ocsge
    got = ask(lc.curve_number_ocsge, lc.CurveNumberOcsge(year=2023, hsg="A"), tmp_path, call,
              "curve_number")  # fmt: skip
    assert row(got.files[0]) == [NODATA, 35.0, 57.0, NODATA]
    with rasterio.open(got.files[0]) as src:
        assert src.tags()[lc.EDITIONS_TAG].endswith("2023")
    # the map read back: no-data comes as NaN, the rest as the burned values
    np.testing.assert_array_equal(got.rasters[0].values[0], np.array([np.nan, 35.0, 57.0, np.nan]))


def test_the_sealed_share_is_one_on_the_sealed_covers(ocsge, tmp_path):
    call = ocsge
    got = ask(lc.impervious_ocsge, lc.ImperviousOcsge(year=2023), tmp_path, call, "impervious")
    assert row(got.files[0]) == [1.0, 0.0, 0.0, 0.0]


RATIOS = [
    ({"CS2": 0.5, "CS2.1": 0.8, "CS": 0.3}, [NODATA, 0.8, 0.5, 0.3]),
    ({"CS": 1.0}, [NODATA, 1.0, 1.0, 1.0]),
]


@pytest.mark.parametrize(("ratios", "expected"), RATIOS)
def test_each_cover_takes_its_longest_key_and_the_sealed_stays_no_data(
    ocsge, tmp_path, ratios, expected
):
    call = ocsge
    spec = lc.InfiltrationRatioOcsge(year=2023, ratios=ratios)
    got = ask(lc.infiltration_ratio_ocsge, spec, tmp_path, call, "infiltration_ratio")
    assert row(got.files[0]) == pytest.approx(expected)
    with rasterio.open(got.files[0]) as src:
        assert src.nodata == -1.0


def test_a_cover_no_key_starts_is_refused_with_its_share(ocsge, tmp_path):
    call = ocsge
    spec = lc.InfiltrationRatioOcsge(year=2023, ratios={"CS2": 0.5})
    with pytest.raises(DataError, match=r"CS1\.2\.2 \(33\.3 %\)") as info:
        ask(lc.infiltration_ratio_ocsge, spec, tmp_path, call, "infiltration_ratio")
    assert info.value.code == "E209"


def test_a_built_map_is_read_back_on_the_next_call(ocsge, tmp_path):
    call = ocsge
    spec = lc.ImperviousOcsge(year=2023)
    first = ask(lc.impervious_ocsge, spec, tmp_path, call, "impervious")
    again = ask(lc.impervious_ocsge, spec, tmp_path, call, "impervious")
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
    assert row(got.files[0]) == [79.0, 78.0, NODATA]  # GCN250 of CLC 311 and 211, group D


def test_a_csv_table_replaces_the_curve_numbers_and_dual_soils_may_be_drained(tmp_path):
    with rasterio.open(tmp_path / "clc.tif", "w", driver="GTiff", width=2, height=1, count=1,
                       dtype="uint16", crs="EPSG:4326",
                       transform=from_origin(-1.0, 48.0, 0.1, 0.1), nodata=0) as out:  # fmt: skip
        out.write(np.array([[311, 211]], dtype=np.uint16), 1)
    with rasterio.open(tmp_path / "soil.tif", "w", driver="GTiff", width=2, height=1, count=1,
                       dtype="uint8", crs="EPSG:4326",
                       transform=from_origin(-1.0, 48.0, 0.1, 0.1)) as out:  # fmt: skip
        out.write(np.array([[11, 11]], dtype=np.uint8), 1)  # the dual group A/D
    table = tmp_path / "cn.csv"
    table.write_text("cci,A,B,C,D\n60,11,22,33,44\n10,15,25,35,45\n210,,,,\n")
    call = Call.local(tmp_path, data_root=tmp_path)
    request = Request(
        "curve_number", tmp_path / "data/curve_number",
        bbox=(-1.0, 47.9, -0.8, 48.0), crs="EPSG:4326",
    )  # fmt: skip

    def built(**keys):
        spec = lc.CurveNumberLandCover(
            path="clc.tif", nomenclature="clc", hsg_path=tmp_path / "soil.tif", **keys
        )
        return lc.curve_number_land_cover(spec, request, call)

    usual = built()
    assert row(usual.files[0]) == [79.0, 78.0]  # the built-in table, A/D read as D
    own = built(curve_number_table=table)
    assert row(own.files[0]) == [44.0, 45.0]
    drained = built(curve_number_table=table, dual_soil_groups="drained")
    assert row(drained.files[0]) == [11.0, 15.0]
    assert len({usual.files[0], own.files[0], drained.files[0]}) == 3
    assert built(curve_number_table="cn.csv").files == own.files  # read from the project folder
    outside = tmp_path.parent / f"{tmp_path.name}_cn.csv"
    outside.write_text(table.read_text())
    spec = lc.CurveNumberLandCover(
        path="clc.tif", nomenclature="clc", hsg="D", curve_number_table=outside
    )
    with pytest.raises(ConfigError) as refused:
        lc.curve_number_land_cover(spec, request, Call.bounded(tmp_path))
    assert refused.value.code == "E107"
    table.write_text("cci,A,B,C,D\n60,11,22,33,44\n")
    with pytest.raises(DataError, match=r"CCI classes \[10\]") as raised:
        built(curve_number_table=table)
    assert raised.value.code == "E209"


@pytest.mark.parametrize(
    "text",
    ["cci,A,B,C\n10,1,2,3\n", "cci,A,B,C,D\n10,1,2,3,101\n", "cci,A,B,C,D\n10,1,,3,4\n"],
)
def test_a_curve_number_table_that_cannot_be_read_is_refused(tmp_path, text):
    (tmp_path / "cn.csv").write_text(text)
    with pytest.raises(DataError, match="curve number table") as raised:
        lc.curve_numbers_of(tmp_path / "cn.csv")
    assert raised.value.code == "E201"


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
def test_worldcover_tile_names_cover_the_box(bbox, names):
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


def test_the_edition_of_a_built_map_is_read_back_and_is_its_product_version(ocsge, tmp_path):
    from hydromodpy.data import cache

    call = ocsge
    got = ask(lc.impervious_ocsge, lc.ImperviousOcsge(year=2023), tmp_path, call, "impervious")
    assert lc.editions_of(got.files[0]).endswith("2023")
    rows = cache.scan(call.data_root).rows
    row = next(r for r in rows if r.path == got.files[0])
    assert row.product_version is not None and row.product_version.endswith("2023")
    assert row.license == "etalab-2.0"


def test_a_built_map_names_its_request_and_its_sidecar_is_written_once(ocsge, tmp_path):
    from hydromodpy.data import cache

    spec = lc.ImperviousOcsge(year=2023)
    built = ask(lc.impervious_ocsge, spec, tmp_path, ocsge, "impervious")
    sidecar = cache.sidecar_path_for(built.files[0])
    written = sidecar.stat().st_mtime_ns
    hit = ask(lc.impervious_ocsge, spec, tmp_path, ocsge, "impervious")
    assert built.provenance[0].origin.startswith("impervious_ocsge box=")
    assert hit.provenance[0].origin == str(built.files[0])
    assert sidecar.stat().st_mtime_ns == written


# -- the WorldCover tiles ---------------------------------------------------------------------------------


def test_a_worldcover_tile_that_fails_is_refused_not_skipped(monkeypatch, tmp_path):
    import rasterio
    from rasterio.errors import RasterioIOError

    from hydromodpy.data import http as http_module

    monkeypatch.setattr(lc.http, "resolve", lambda call, url, **kw: http_module.Resolved(url))

    def failing_open(url, *args, **kwargs):
        raise RasterioIOError(f"GDAL: HTTP error 500 while reading {url}")

    monkeypatch.setattr(rasterio, "open", failing_open)
    call = Call.local(tmp_path, data_root=tmp_path)
    with pytest.raises(DataError, match="could not be read") as info:
        lc.worldcover_classes(call, (-1.0, 48.0, -0.5, 48.5), 2021)
    assert info.value.code == "E204"
    assert ServiceAddresses().worldcover in str(info.value)


def test_a_worldcover_404_tile_is_skipped_and_the_answering_one_is_read(monkeypatch, tmp_path):
    import rasterio
    from rasterio.errors import RasterioIOError
    from rasterio.transform import from_origin

    from hydromodpy.data import http as http_module

    tile = tmp_path / "tile.tif"
    with rasterio.open(
        tile, "w", driver="GTiff", width=10, height=10, count=1, dtype="uint8",
        crs="EPSG:4326", transform=from_origin(-1.0, 48.5, 0.05, 0.05), nodata=0,
    ) as dst:  # fmt: skip
        dst.write(np.full((10, 10), 30, dtype="uint8"), 1)

    monkeypatch.setattr(lc.http, "resolve", lambda call, url, **kw: http_module.Resolved(url))
    real_open = rasterio.open

    def fake_open(url, *args, **kwargs):
        if isinstance(url, str) and "N48W003" in url:
            return real_open(tile)
        raise RasterioIOError("GDAL: HTTP error 404 for " + str(url))  # open sea: no tile

    monkeypatch.setattr(rasterio, "open", fake_open)
    call = Call.local(tmp_path, data_root=tmp_path)
    classes, transform = lc.worldcover_classes(call, (-1.0, 48.0, 0.5, 48.5), 2021)
    assert classes.shape == (10, 30)  # the box at 0.05 deg
    assert (classes[:, :10] == 30).all()  # the answering tile covers the western tenth
    assert (classes[:, 10:] == 0).all()  # the 404 tile left no-data, not a hole in the code


def test_every_tile_404_leaves_a_refusal_not_an_empty_map(monkeypatch, tmp_path):
    import rasterio
    from rasterio.errors import RasterioIOError

    from hydromodpy.data import http as http_module

    monkeypatch.setattr(lc.http, "resolve", lambda call, url, **kw: http_module.Resolved(url))
    monkeypatch.setattr(
        rasterio, "open", lambda url, *a, **k: (_ for _ in ()).throw(RasterioIOError("404"))
    )
    call = Call.local(tmp_path, data_root=tmp_path)
    with pytest.raises(DataError, match="no tile over the box") as info:
        lc.worldcover_classes(call, (-1.0, 48.0, 0.5, 48.5), 2021)
    assert info.value.code == "E204"


def test_ratio_of_reads_no_key_as_none():
    assert lc.ratio_of("CS2.1.1.1", {"CS2.2": 0.4}) is None
    assert lc.ratio_of("CS2.1.1.1", {"CS": 0.4, "CS2.1.1.1": 0.9}) == 0.9


REFUSALS = [
    (lc.CurveNumberData, {"source": "ocsge", "year": 2023}, "needs a soil group"),
    (lc.CurveNumberData, {"source": "worldcover", "hsg": "C", "hsg_path": "s.tif"},
     "say the same thing"),
    (lc.CurveNumberData, {"source": "worldcover", "hsg": "C", "classes": {"30": 999}},
     "to no ESA CCI class"),
    (lc.CurveNumberData, {"source": "land_cover", "path": "lc.tif", "nomenclature": "osm",
                          "hsg": "C"}, "nomenclature"),
    (lc.InfiltrationRatioData, {"source": "ocsge", "year": 2023, "ratios": {"CS1.1.1.2": 0.1}},
     "sealed covers"),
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


def test_an_edited_land_cover_raster_gives_a_new_curve_number_map(tmp_path):
    path = tmp_path / "clc.tif"

    def write(code):
        with rasterio.open(path, "w", driver="GTiff", width=1, height=1, count=1, dtype="uint16",
                           crs="EPSG:4326", transform=from_origin(-1.0, 48.0, 0.1, 0.1),
                           nodata=0) as out:  # fmt: skip
            out.write(np.array([[code]], dtype=np.uint16), 1)

    call = Call.local(tmp_path, data_root=tmp_path)
    request = Request(
        "curve_number", tmp_path / "data/curve_number",
        bbox=(-1.0, 47.9, -0.9, 48.0), crs="EPSG:4326",
    )  # fmt: skip
    spec = lc.CurveNumberLandCover(path="clc.tif", nomenclature="clc", hsg="D")
    seen = []
    for code in (311, 111):
        write(code)
        seen.append(float(lc.curve_number_land_cover(spec, request, call).rasters[0].values[0, 0]))
    assert seen[0] != seen[1]
