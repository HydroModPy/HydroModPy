"""DEM laws: a user file reads back as it is, the request box grows to whole pixels, refusals.

All files are written by the test itself. No network: the IGN sources are only asked for
their refusals, which fire before any request leaves.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import numpy as np
import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError
from rasterio.transform import from_origin

from hydromodpy.call import Call
from hydromodpy.data import dem
from hydromodpy.data.source import Request
from hydromodpy.errors import DataError


def write_dem(path: Path, values: np.ndarray, crs: str | None = "EPSG:2154", nodata=-9999.0):
    import rasterio

    rows, cols = values.shape
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=cols,
        height=rows,
        count=1,
        dtype="float32",
        crs=crs,
        transform=from_origin(100.0, 300.0, 25.0, 25.0),
        nodata=nodata,
    ) as dst:
        dst.write(values.astype("float32"), 1)


def ask(scratch: Path, spec, request=None):
    call = Call.local(scratch, data_root=scratch)
    request = request or Request(variable="dem", folder=scratch / "dem")
    return dem.SOURCES[f"dem_{spec.source}"], request, call


def test_a_user_raster_reads_back_its_crs_transform_and_values(scratch):
    values = np.array([[1.0, 2.0, -9999.0, 4.0], [5.0, 6.0, 7.0, 8.0]], dtype="float32")
    write_dem(scratch / "dem.tif", values)
    source, request, call = ask(scratch, dem.DemFile(path="dem.tif"))
    got = source(dem.DemFile(path="dem.tif"), request, call)
    raster = got.rasters[0]
    assert raster.values.dtype == np.float64
    assert raster.transform == (25.0, 0.0, 100.0, 0.0, -25.0, 300.0)
    assert raster.crs == "EPSG:2154"
    assert raster.nodata == -9999.0
    expected = values.astype("float64")
    expected[expected == -9999.0] = np.nan
    np.testing.assert_array_equal(raster.values, expected)  # no-data reads as NaN
    assert got.state == "raw"
    assert len(got.sha256) == 64
    assert got.files == ((scratch / "dem.tif").resolve(),)


def test_a_conditioned_state_is_kept(scratch):
    write_dem(scratch / "dem.tif", np.ones((2, 2), dtype="float32"))
    source, request, call = ask(scratch, dem.DemFile(path="dem.tif", state="conditioned"))
    got = source(dem.DemFile(path="dem.tif", state="conditioned"), request, call)
    assert got.state == "conditioned"


def test_a_folder_gives_its_first_dem_file_and_skips_the_examples(scratch):
    folder = scratch / "dems"
    folder.mkdir()
    write_dem(folder / "b.tif", np.ones((2, 2), dtype="float32"))
    write_dem(folder / "EXAMPLE.tif", np.zeros((2, 2), dtype="float32"))
    source, request, call = ask(scratch, dem.DemFile(path="dems"))
    got = source(dem.DemFile(path="dems"), request, call)
    assert got.files[0].name == "b.tif"


@given(
    box=st.tuples(
        st.floats(1.0, 1e6), st.floats(1.0, 1e7), st.floats(1.0, 1e6), st.floats(1.0, 1e7)
    )
)
def test_the_request_box_grows_outward_to_whole_pixels(box):
    x0, y0, x1, y1 = box
    if x1 <= x0 or y1 <= y0:
        return
    snapped = dem._snap((x0, y0, x1, y1), 25.0)
    assert snapped[0] <= x0 and snapped[1] <= y0  # the asked box is inside
    assert snapped[2] >= x1 and snapped[3] >= y1
    assert snapped[0] % 25.0 == 0 and snapped[3] % 25.0 == 0  # on whole pixels


def test_the_processed_name_is_the_box_and_the_departments():
    a = dem.request_hash((1.0, 2.0, 3.0, 4.0), ["035", "022"])
    assert a == dem.request_hash((1.0, 2.0, 3.0, 4.0), ["022", "035"])  # order does not matter
    assert a != dem.request_hash((1.0, 2.0, 3.0, 5.0), ["035", "022"])
    assert a != dem.request_hash((1.0, 2.0, 3.0, 4.0))  # the departments are part of it


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # land far from the water plateau is kept
        ([[10.0, 10.0, 10.0, 10.0, 10.0]], [[10.0, 10.0, 10.0, 10.0, 10.0]]),
        # the flat water at -5 m and its blend are no-data
        ([[-5.0, -5.0, 3.0, 3.0, 3.0]], [[np.nan, np.nan, 3.0, 3.0, 3.0]]),
        ([[-6.0, -5.0, 10.0, 10.0, 10.0]], [[np.nan, np.nan, 10.0, 10.0, 10.0]]),
    ],
)
def test_the_water_plateau_and_its_blend_are_masked(raw, expected):
    got = dem.mask_rge_alti(np.asarray(raw, dtype="float32"))
    np.testing.assert_array_equal(got, np.asarray(expected, dtype="float32"))


REFUSALS = [
    (lambda s: dem.DemFile(path=s / "missing.tif"), "E200", "path not found"),
    (lambda s: dem.DemFile(path=s / "x.nc"), "E201", "unsupported DEM format '.nc'"),
    (lambda s: dem.DemFile(path=s / "nocrs.tif"), "E201", "declares no CRS"),
]


@pytest.mark.parametrize(("make", "code", "fragment"), REFUSALS)
def test_a_bad_user_file_is_refused(scratch, make, code, fragment):
    (scratch / "x.nc").write_bytes(b"")
    write_dem(scratch / "nocrs.tif", np.ones((2, 2), dtype="float32"), crs=None)
    source, request, call = ask(scratch, dem.DemFile(path="x"))
    with pytest.raises(DataError, match=fragment) as error:
        source(make(scratch), request, call)
    assert error.value.code == code


def test_the_ign_sources_refuse_a_period_and_a_missing_extent(scratch):
    call = Call.local(scratch, data_root=scratch)
    spec = dem.DemRgeAlti()
    with pytest.raises(DataError) as error:
        dem.dem_rgealti(
            spec,
            Request(
                variable="dem",
                folder=scratch / "d",
                bbox=(0, 0, 1, 1),
                start=datetime(2000, 1, 1),
                end=datetime(2000, 2, 1),
            ),
            call,
        )
    assert error.value.code == "E208"
    with pytest.raises(DataError) as error:
        dem.dem_rgealti(spec, Request(variable="dem", folder=scratch / "d"), call)
    assert error.value.code == "E207"


def test_an_rge_alti_box_too_large_or_outside_france_is_refused(scratch):
    call = Call.local(scratch, data_root=scratch)
    big = Request(
        variable="dem", folder=scratch / "d", bbox=(0.0, 6_000_000.0, 30_000.0, 6_030_000.0)
    )
    with pytest.raises(DataError, match='use resolution = "5 m"') as error:
        dem.dem_rgealti(dem.DemRgeAlti(resolution=1), big, call)
    assert error.value.code == "E207"
    sea = Request(variable="dem", folder=scratch / "d", bbox=(-1e6, 5e6, -999_000.0, 5_001_000.0))
    with pytest.raises(DataError, match="no French department") as error:
        dem.dem_rgealti(dem.DemRgeAlti(), sea, call)
    assert error.value.code == "E207"


OPTION_ROWS = [
    ({"source": "rgealti"}, True),
    ({"source": "rgealti", "resolution": 1}, True),
    ({"source": "rgealti", "resolution": 2}, False),
    ({"source": "bdalti", "regions": ["bretagne", "53"]}, True),
    ({"source": "bdalti", "regions": ["Atlantide"]}, False),
    ({"source": "bdalti", "dataset": "x"}, False),
    ({"source": "file"}, False),
    ({"source": "nowhere"}, False),
]


@pytest.mark.parametrize(("row", "ok"), OPTION_ROWS)
def test_the_section_accepts_only_its_own_keys(row, ok):
    if ok:
        got = dem.DemData.model_validate({"sources": [row]}).sources[0]
        assert got.source == row["source"]
    else:
        with pytest.raises(ValidationError):
            dem.DemData.model_validate({"sources": [row]})


def test_the_retired_source_names_what_replaces_it():
    with pytest.raises(ValidationError, match='Write source = "bdalti"'):
        dem.DemData.model_validate({"sources": [{"source": "ign_geoplateforme_dem"}]})


def test_regions_are_canonical():
    got = dem.DemBdAlti(regions=["bretagne", "53", "Pays de la Loire"])
    assert got.regions == ["Bretagne", "Pays-de-la-Loire"]


def test_the_archive_index_names_one_dated_archive_per_department():
    names = dem.bdalti_archives()
    assert len(set(names.values())) == len(names)  # no archive shared by two departments
    for code, name in names.items():
        assert name.startswith("BDALTIV2_2-0_25M_ASC_")
        assert f"_D{code}_" in name  # the archive names its department
        assert name.rsplit("_", 1)[1]  # and carries its edition date
    assert names["035"].startswith("BDALTIV2_2-0_25M_ASC_LAMB93-IGN69_D035_")
    assert names["974"].startswith("BDALTIV2_2-0_25M_ASC_RGR92UTM40S-REUN89_D974_")


def test_sources_and_sections():
    assert sorted(dem.SOURCES) == ["dem_bdalti", "dem_file", "dem_rgealti", "dem_url"]
    assert dem.SECTIONS == {"dem": dem.DemData}


# -- the BD ALTI discovery at the Geoplateforme ------------------------------------------------------

FEED = """<feed xmlns="http://www.w3.org/2005/Atom">
<entry><title>BDALTIV2_2-0_25M_ASC_LAMB93-IGN69_D035_2024-06-01</title></entry>
<entry><title>BDALTIV2_2-0_25M_ASC_LAMB93-IGN69_D022_2023-08-10</title></entry>
</feed>"""


class _Page:
    def __init__(self, text: str, status: int = 200):
        self.text = text
        self.status_code = status


def test_discovery_asks_the_geoplateforme_with_zone_format_and_crs(monkeypatch, scratch):
    asked = []

    def fake_get(call, url, params=None, *, timeout=None, **kw):
        asked.append((url, params))
        return _Page(FEED)

    monkeypatch.setattr(dem.http, "get", fake_get)
    call = Call.local(scratch, data_root=scratch)
    got = dem._discover_archive(call, "035", dem.DemBdAlti(crs="EPSG:2154"))
    assert got == "BDALTIV2_2-0_25M_ASC_LAMB93-IGN69_D035_2024-06-01"
    assert asked[0][0].endswith("/resource/BDALTI")
    assert asked[0][1] == {"zone": "D035", "format": "ASC", "limit": "50", "crs": "EPSG:2154"}


def test_discovery_falls_back_to_none_when_the_service_does_not_answer(monkeypatch, scratch):
    monkeypatch.setattr(dem.http, "get", lambda *a, **k: _Page("", 503))
    call = Call.local(scratch, data_root=scratch)
    assert dem._discover_archive(call, "035", dem.DemBdAlti()) is None
    monkeypatch.setattr(dem.http, "get", lambda *a, **k: _Page("<not xml"))
    assert dem._discover_archive(call, "035", dem.DemBdAlti()) is None


def test_the_static_index_is_the_fallback_and_crs_does_not_filter_it(monkeypatch, scratch):
    monkeypatch.setattr(dem.http, "get", lambda *a, **k: _Page("", 503))
    code = "035"
    name = dem.bdalti_archives()[code]
    raw = scratch / "raw"
    folder = raw / "bd-alti" / "25m" / f"D{code}"
    folder.mkdir(parents=True)
    (folder / f"{name}.7z").write_bytes(b"archive")
    call = Call.local(scratch, data_root=scratch)
    spec = dem.DemBdAlti(departments=[code], crs="EPSG:2154")  # crs is a discovery filter only
    got = dem._archives_of(call, spec, [code], raw)
    assert got == [folder / f"{name}.7z"]


def test_a_discovered_newer_archive_is_used_when_it_is_already_downloaded(monkeypatch, scratch):
    monkeypatch.setattr(dem.http, "get", lambda *a, **k: _Page(FEED))
    code = "035"
    discovered = "BDALTIV2_2-0_25M_ASC_LAMB93-IGN69_D035_2024-06-01"
    raw = scratch / "raw"
    folder = raw / "bd-alti" / "25m" / f"D{code}"
    folder.mkdir(parents=True)
    (folder / f"{discovered}.7z").write_bytes(b"newer archive")
    call = Call.local(scratch, data_root=scratch)
    got = dem._archives_of(call, dem.DemBdAlti(departments=[code]), [code], raw)
    assert got == [folder / f"{discovered}.7z"]


# -- the RGE ALTI warning outside France -------------------------------------------------------------


def test_the_foreign_warning_fires_only_above_one_percent():
    assert dem.foreign_warning((0, 0, 10, 10), 100, 0) is None
    assert dem.foreign_warning((0, 0, 10, 10), 100, 1) is None  # exactly 1 % is not above
    warning = dem.foreign_warning((0, 0, 10, 10), 100, 2)
    assert warning is not None
    assert "2.0 %" in warning and "outside the French department outlines" in warning


def test_mask_by_strips_counts_the_valid_pixels_outside_the_outline(tmp_path):
    import rasterio
    from rasterio.transform import from_origin
    from shapely.geometry import box

    values = np.arange(16, dtype="float32").reshape(4, 4) + 100.0  # no water, no no-data
    profile = dict(
        driver="GTiff", height=4, width=4, count=1, dtype="float32", crs="EPSG:2154",
        transform=from_origin(0.0, 4.0, 1.0, 1.0), nodata=-9999.0,
    )  # fmt: skip
    raw_path = tmp_path / "raw.tif"
    with rasterio.open(raw_path, "w", **profile) as dst:
        dst.write(values, 1)
    out_path = tmp_path / "out.tif"
    outline = box(0.0, 0.0, 2.0, 4.0)  # the left half of the grid is in France
    with rasterio.open(raw_path) as raw, rasterio.open(out_path, "w", **profile) as dst:
        valid_n, foreign_n = dem._mask_by_strips(raw, dst, (0.0, 0.0, 4.0, 4.0), 1.0, outline)
    assert valid_n == 16
    assert foreign_n == 8  # the right half is outside the outline


# -- the extraction of an archive and the frozen refusals ---------------------------------------------


def test_the_tiles_of_an_archive_are_extracted_without_its_folders(scratch):
    import py7zr

    archive = scratch / "D035" / "a.7z"
    archive.parent.mkdir()
    deep = "x" * 300  # no system makes this folder, as Windows refuses the ones of the IGN
    with py7zr.SevenZipFile(archive, "w") as packed:
        packed.writestr("one", f"{deep}/data/one.asc")
        packed.writestr("two", f"{deep}/data/two.asc")
        packed.writestr("sum", f"{deep}/data/tiles.md5")
    first = dem._extract(archive, scratch / "out", False)
    assert [(p.name, p.read_text()) for p in first] == [("one.asc", "one"), ("two.asc", "two")]
    assert {p.parent.parent for p in first} == {scratch / "out"}

    first[0].write_text("kept")
    assert dem._extract(archive, scratch / "out", False)[0].read_text() == "kept"
    assert dem._extract(archive, scratch / "out", True)[0].read_text() == "one"


def test_two_members_of_the_same_name_are_never_written_over_each_other(scratch):
    import py7zr

    from hydromodpy.data.archives import unpack_flat

    with py7zr.SevenZipFile(scratch / "a.7z", "w") as packed:
        packed.writestr("one", "a/tile.asc")
        packed.writestr("two", "b/tile.asc")
    (scratch / "out").mkdir()
    with pytest.raises(FileExistsError):
        unpack_flat(scratch / "a.7z", scratch / "out", ".asc")


def test_a_stale_pinned_processed_raster_is_refused_in_frozen_mode(scratch):
    from hydromodpy.data import cache, france, lock

    project = scratch / "project"
    root = project / "data"
    bbox = (650_000.0, 6_790_000.0, 660_000.0, 6_800_000.0)  # a box in Brittany, EPSG:2154
    codes = france.departments_in_bbox(bbox)
    name = f"dem_ign_geoplateforme_bdalti_25m_{dem.request_hash(bbox, codes)}.tif"
    folder = root / "dem" / "processed"
    folder.mkdir(parents=True)
    tif = folder / name
    write_dem(tif, np.ones((2, 2), dtype="float32"))
    cache.record(root, tif, variable="dem", source="bdalti", bbox=bbox)
    pin = lock.lock_project(lock.lockfile_path(project), root)
    tif.write_bytes(b"changed after the pin")
    call = Call(**{**Call.local(project, data_root=root).__dict__, "lock": pin})
    request = Request(variable="dem", folder=root / "dem", bbox=bbox, crs="EPSG:2154")
    with pytest.raises(DataError, match="SHA-256 mismatch") as error:
        dem.dem_bdalti(dem.DemBdAlti(departments=codes), request, call)
    assert error.value.code == "E210"


# -- the departments of the BD ALTI --------------------------------------------------------------------

BRITTANY_BOX = (650_000.0, 6_790_000.0, 652_000.0, 6_790_500.0)


@pytest.mark.parametrize(
    ("options", "codes"),
    [
        ({"regions": ["Bretagne"]}, ["022", "029", "035", "056"]),
        ({"regions": ["Bretagne"], "departments": ["35"]}, ["035"]),  # the list wins
        ({"regions": ["Bretagne"], "country": "BE"}, None),  # not a French region: the box
        ({}, None),
    ],
)
def test_the_bd_alti_departments_are_the_list_else_the_regions_else_the_box(options, codes):
    from hydromodpy.data import france

    got = dem.bdalti_departments(dem.DemBdAlti(**options), BRITTANY_BOX)
    assert got == (codes or france.departments_in_bbox(BRITTANY_BOX))


# -- the RGE ALTI cache ----------------------------------------------------------------------------------


def test_an_rge_alti_cache_hit_keeps_the_warning_and_another_mask_rule_rebuilds(
    scratch, monkeypatch
):
    from shapely.geometry import box

    from hydromodpy.data import cache

    drawn = []

    def tile(call, tile):
        drawn.append(tile)
        return np.full((tile[3], tile[2]), 50.0, dtype="float32")

    monkeypatch.setattr(dem, "_fetch_tile", tile)
    # France stops at x = 650 km: east of its buffered outline the pixels are foreign
    monkeypatch.setattr(dem.france, "department_geometry", lambda codes: box(0, 0, 650_000, 7e6))
    call = Call.local(scratch, data_root=scratch)
    request = Request(variable="dem", folder=scratch / "dem", bbox=BRITTANY_BOX, crs="EPSG:2154")
    built = dem.dem_rgealti(dem.DemRgeAlti(), request, call)
    hit = dem.dem_rgealti(dem.DemRgeAlti(), request, call)
    assert len(drawn) == 1
    assert "50.0 %" in built.warnings[0]
    assert hit.warnings == built.warnings

    (row,) = cache.scan(scratch).rows
    assert row.product_version == dem.RGE_ALTI_PROCESSING_VERSION
    assert row.fetch_metadata["outside_france_pixels"] == row.fetch_metadata["valid_pixels"] / 2
    older = cache.read_sidecar(row.path).model_copy(update={"product_version": "another"})
    cache.write_sidecar(row.path, older)
    dem.dem_rgealti(dem.DemRgeAlti(), request, call)
    assert len(drawn) == 2
    # other mask numbers build another raster under another name, and both stay cached
    wider = dem.DemRgeAlti(water_mask={"blend_reach": 5})
    other = dem.dem_rgealti(wider, request, call)
    assert len(drawn) == 3 and other.files != built.files
    assert dem.dem_rgealti(wider, request, call).files == other.files
    assert dem.dem_rgealti(dem.DemRgeAlti(), request, call).files == built.files
    assert len(drawn) == 3


def test_a_second_dem_source_is_refused():
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="at most 1"):
        dem.DemData(sources=[{"source": "bdalti"}, {"source": "rgealti"}])
