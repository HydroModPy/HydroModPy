"""DEM sources: file reads, retired names, the IGN cache names and an offline replay.

Reference numbers come from the v2 example files read with rasterio (no-data as NaN):
shape, transform, CRS, no-data, count of NaN and the sum of the finite values. The replay
copies cached IGN files of the v2 examples into a scratch data root and uses a Call that
allows no host, so any network call would be refused.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import numpy as np
import pytest
from pydantic import ValidationError

from hydromodpy.call import Call
from hydromodpy.data import dem, france
from hydromodpy.data.source import Request
from hydromodpy.errors import DataError

EXAMPLES = Path("/home/bb/.cache/hmp-frozen/74654eb1d/examples/data/dem")
PROCESSED = EXAMPLES / "processed"

pytestmark = pytest.mark.skipif(
    not EXAMPLES.is_dir(), reason="the v2 examples are not on this machine"
)


def _call(root: Path) -> Call:
    return Call.bounded(root, hosts=(), roots=(EXAMPLES,))


@pytest.mark.parametrize(
    ("name", "shape", "transform", "nodata", "n_nan", "total"),
    [
        (
            "regional_dem_aber.tif",
            (682, 617),
            (75.0, 0.0, 121537.5, 0.0, -75.0, 6875887.5),
            -99999.0,
            192090,
            13543053.432955533,
        ),
        (
            "DEM_armorican_massif.tif",
            (4964, 4773),
            (75.0, 0.0, 124012.5, 0.0, -75.0, 6969862.5),
            -99999.0,
            12603528,
            1085837857.2486193,
        ),
    ],
)
def test_file_source_reads_as_the_v2(scratch, name, shape, transform, nodata, n_nan, total):
    spec = dem.DemFile(path=EXAMPLES / name)
    request = Request(variable="dem", folder=scratch / "dem")
    got = dem.dem_file(spec, request, _call(scratch))
    raster = got.rasters[0]
    assert raster.values.shape == shape
    assert raster.values.dtype == np.float64
    assert raster.transform == transform
    assert raster.crs == "EPSG:2154"
    assert raster.nodata == nodata
    assert int(np.isnan(raster.values).sum()) == n_nan
    assert float(np.nansum(raster.values)) == total
    assert got.state == "raw"
    assert len(got.sha256) == 64
    assert got.files == ((EXAMPLES / name).resolve(),)


def test_conditioned_state_is_kept(scratch):
    spec = dem.DemFile(path=EXAMPLES / "regional_dem_aber.tif", state="conditioned")
    got = dem.dem_file(spec, Request(variable="dem", folder=scratch / "dem"), _call(scratch))
    assert got.state == "conditioned"


def test_a_folder_gives_its_first_dem(scratch):
    folder = scratch / "dems"
    folder.mkdir()
    shutil.copy(EXAMPLES / "regional_dem_aber.tif", folder / "b.tif")
    shutil.copy(EXAMPLES / "regional_dem_aber.tif", folder / "EXAMPLE.tif")
    got = dem.dem_file(
        dem.DemFile(path=folder), Request(variable="dem", folder=scratch / "d"), _call(scratch)
    )
    assert got.files[0].name == "b.tif"


@pytest.mark.parametrize(
    ("make", "fragment"),
    [
        (lambda s: dem.DemFile(path=s / "missing.tif"), "file source path not found"),
        (lambda s: dem.DemFile(path=s / "x.nc"), "unsupported DEM format"),
        (lambda s: dem.DemFile(path=s / "nocrs.tif"), "declares no CRS"),
    ],
)
def test_file_refusals(scratch, make, fragment):
    import rasterio
    from rasterio.transform import from_origin

    (scratch / "x.nc").write_bytes(b"")
    with rasterio.open(
        scratch / "nocrs.tif",
        "w",
        driver="GTiff",
        height=2,
        width=2,
        count=1,
        dtype="float32",
        transform=from_origin(0, 2, 1, 1),
    ) as dst:
        dst.write(np.ones((2, 2), dtype="float32"), 1)
    with pytest.raises(DataError, match=fragment) as error:
        dem.dem_file(make(scratch), Request(variable="dem", folder=scratch / "d"), _call(scratch))
    assert error.value.code in ("E200", "E201")


def test_retired_source_names_what_replaces_it():
    with pytest.raises(ValidationError, match='Write source = "bdalti"'):
        dem.DemData.model_validate({"sources": [{"source": "ign_geoplateforme_dem"}]})


@pytest.mark.parametrize(
    ("row", "ok"),
    [
        ({"source": "rgealti"}, True),
        ({"source": "rgealti", "resolution_m": 1}, True),
        ({"source": "rgealti", "resolution_m": 2}, False),
        ({"source": "bdalti", "regions": ["bretagne", "53"]}, True),
        ({"source": "bdalti", "regions": ["Atlantide"]}, False),
        ({"source": "bdalti", "dataset": "x"}, False),
        ({"source": "file"}, False),
    ],
)
def test_union_on_source(row, ok):
    if ok:
        got = dem.DemData.model_validate({"sources": [row]}).sources[0]
        assert got.source == row["source"]
    else:
        with pytest.raises(ValidationError):
            dem.DemData.model_validate({"sources": [row]})


def test_regions_are_canonical():
    got = dem.DemBdAlti(regions=["bretagne", "53", "Pays de la Loire"])
    assert got.regions == ["Bretagne", "Pays-de-la-Loire"]


def test_archive_index_and_extract_names():
    names = dem.bdalti_archives()
    assert len(names) == 104
    assert names["035"] == "BDALTIV2_2-0_25M_ASC_LAMB93-IGN69_D035_2022-12-15"
    assert names["974"] == "BDALTIV2_2-0_25M_ASC_RGR92UTM40S-REUN89_D974_2023-09-05"
    archive = Path("raw/bd-alti/25m/D035") / f"{names['035']}.7z"
    assert dem._extract_dir(Path("e"), archive).name == "D035_3ac33147"


def _processed_requests():
    for meta in sorted(PROCESSED.glob("*.json")):
        if meta.name.endswith(".tif.json"):
            continue
        yield json.loads(meta.read_text())["request"], meta.stem


@pytest.mark.parametrize(("request_", "stem"), list(_processed_requests()))
def test_processed_names_follow_the_box_and_departments(request_, stem):
    token = dem.request_hash(request_["bbox"], request_["departments"])
    assert stem.endswith(token)
    assert france.departments_in_bbox(tuple(request_["bbox"])) == request_["departments"]


def _data_root(scratch: Path, token: str) -> Path:
    folder = scratch / "data" / "dem" / "processed"
    folder.mkdir(parents=True)
    stem = f"dem_ign_geoplateforme_bdalti_25m_{token}"
    for suffix in (".tif", ".json"):
        shutil.copy(PROCESSED / f"{stem}{suffix}", folder / f"{stem}{suffix}")
    return scratch / "data"


def _request(root: Path, meta: dict) -> Request:
    return Request(
        variable="dem", folder=root / "dem", bbox=tuple(meta["request"]["bbox"]), crs="EPSG:2154"
    )


def test_bdalti_replays_offline_from_the_processed_cache(scratch):
    token = "15052a8e"
    root = _data_root(scratch, token)
    meta = json.loads((PROCESSED / f"dem_ign_geoplateforme_bdalti_25m_{token}.json").read_text())
    got = dem.dem_bdalti(dem.DemBdAlti(), _request(root, meta), _call(root))
    raster = got.rasters[0]
    assert raster.values.shape == (450, 405)
    assert raster.transform == (25.0, 0.0, 385910.91, 0.0, -25.0, 6826493.749)
    assert raster.nodata == -9999.0
    assert int(np.isnan(raster.values).sum()) == 0
    assert float(np.nansum(raster.values)) == 28680068.818244934
    assert got.state == "raw"
    sidecar = json.loads(Path(f"{got.files[0]}.json").read_text())
    assert sidecar["source"] == "bdalti"
    assert sidecar["variable"] == "dem"
    assert sidecar["source_unit"] == "bd-alti:25m:ASC"
    assert sidecar["bbox"] == meta["request"]["bbox"]


def test_a_changed_request_is_not_the_cache(scratch):
    root = _data_root(scratch, "15052a8e")
    tif = root / "dem/processed/dem_ign_geoplateforme_bdalti_25m_15052a8e.tif"
    request = json.loads(tif.with_suffix(".json").read_text())["request"]
    assert dem._is_cached(tif, request)
    assert not dem._is_cached(tif, {**request, "departments": ["035", "022"]})
    assert not dem._is_cached(tif, {**request, "bbox": [0.0, 0.0, 1.0, 1.0]})


def test_bdalti_rebuilds_the_mosaic_from_archives_on_disk(scratch):
    token = "15052a8e"
    stem = f"dem_ign_geoplateforme_bdalti_25m_{token}"
    if not (EXAMPLES / "extracted_ign" / "D035_3ac33147" / ".extracted").is_file():
        pytest.skip("the extracted department is not on this machine")
    root = scratch / "data"
    folder = root / "dem"
    (folder / "extracted_ign").mkdir(parents=True)
    (folder / "extracted_ign" / "D035_3ac33147").symlink_to(
        EXAMPLES / "extracted_ign/D035_3ac33147"
    )
    archive = Path("raw_ign/bd-alti/25m/D035/BDALTIV2_2-0_25M_ASC_LAMB93-IGN69_D035_2022-12-15.7z")
    (folder / archive).parent.mkdir(parents=True)
    (folder / archive).symlink_to(EXAMPLES / archive)
    meta = json.loads((PROCESSED / f"{stem}.json").read_text())
    got = dem.dem_bdalti(dem.DemBdAlti(), _request(root, meta), _call(root))
    import rasterio

    with rasterio.open(PROCESSED / f"{stem}.tif") as ref:
        expected = ref.read(1)
    with rasterio.open(got.files[0]) as made:
        assert made.profile["nodata"] == -9999
        assert made.transform == ref.transform
        np.testing.assert_array_equal(made.read(1), expected)
    assert (folder / "processed" / f"{stem}.json").is_file()


def test_ign_sources_refuse_a_period_and_a_missing_box(scratch):
    call = _call(scratch)
    spec = dem.DemRgeAlti()
    from datetime import datetime

    with pytest.raises(DataError) as error:
        dem.dem_rgealti(
            spec,
            Request(
                variable="dem",
                folder=scratch,
                bbox=(0, 0, 1, 1),
                start=datetime(2000, 1, 1),
                end=datetime(2000, 2, 1),
            ),
            call,
        )
    assert error.value.code == "E208"
    with pytest.raises(DataError) as error:
        dem.dem_rgealti(spec, Request(variable="dem", folder=scratch), call)
    assert error.value.code == "E207"


def test_rgealti_refuses_a_box_too_large_and_one_outside_france(scratch):
    call = _call(scratch)
    big = Request(variable="dem", folder=scratch, bbox=(0.0, 6_000_000.0, 30_000.0, 6_030_000.0))
    with pytest.raises(DataError, match="use resolution_m = 5"):
        dem.dem_rgealti(dem.DemRgeAlti(resolution_m=1), big, call)
    sea = Request(variable="dem", folder=scratch, bbox=(-1e6, 5e6, -999_000.0, 5_001_000.0))
    with pytest.raises(DataError, match="no department found"):
        dem.dem_rgealti(dem.DemRgeAlti(), sea, call)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # flat water at -5 m and its neighbours are masked, land far from it is kept
        ([[10.0, 10.0, 10.0, 10.0, 10.0]], [[10.0, 10.0, 10.0, 10.0, 10.0]]),
        ([[-5.0, -5.0, 3.0, 3.0, 3.0]], [[np.nan, np.nan, 3.0, 3.0, 3.0]]),
    ],
)
def test_rge_mask(raw, expected):
    got = dem.mask_rge_alti(np.asarray(raw, dtype="float32"))
    np.testing.assert_array_equal(got, np.asarray(expected, dtype="float32"))
