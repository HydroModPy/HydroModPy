"""Geology sources: files read as the v2 read them, the BRGM 1:1M replay and the class grid.

Reference numbers come from the v2 (`load_geology_encoded_grid_on_raster_support` on the
example maps, `fetch_brgm_1m` on the example archive, `_load_custom_csv`): the sum and a
digest of the class grid, its class table, the cropped file name and the polygon areas.
The Call allows no host, so a network call would be refused.
"""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

import numpy as np
import pytest
from pydantic import ValidationError

from hydromodpy.call import Call
from hydromodpy.data import geology
from hydromodpy.data.source import Request
from hydromodpy.errors import DataError
from hydromodpy.terrain.dem import Raster

EXAMPLES = Path("/home/bb/.cache/hmp-frozen/74654eb1d/examples/data/geology")

pytestmark = pytest.mark.skipif(
    not EXAMPLES.is_dir(), reason="the v2 examples are not on this machine"
)

SUPPORT = Raster(
    np.zeros((100, 100)), (100.0, 0.0, 350000.0, 0.0, -100.0, 6720000.0), "EPSG:2154", None
)
BOX = (350000.0, 6710000.0, 360000.0, 6720000.0)


def _call(root: Path) -> Call:
    return Call.bounded(root, hosts=(), roots=(EXAMPLES,))


def _digest(encoded: np.ndarray) -> str:
    assert encoded.dtype == np.int32
    return hashlib.sha256(encoded.tobytes()).hexdigest()[:16]


def _load(scratch: Path, **spec) -> geology.GeologyLoaded:
    request = Request(variable="geology", folder=scratch / "geology")
    return geology.geology_file(geology.GeologyFile(**spec), request, _call(scratch))


@pytest.mark.parametrize(
    ("name", "code_field", "total", "digest", "first_zones"),
    [
        ("GEO1M_brittany", "CODE_LEG", 76046, "4e74e863956d2845", ["2221", "1901", "1981", "2201"]),
        (
            "GEO1M_brittany",
            "LITHOLOGIE",
            81864,
            "a6314fda77b09a1d",
            [
                "micaschistes, quartzites, paragneiss",
                "paragneiss, amphibolites, leptynites, orthogneiss",
            ],
        ),
        ("GEO1M_4x", "CODE_LEG", 0, "e7e2dcff542de953", ["301", "2061", "1961", "2021"]),
    ],
)
def test_vector_file_encodes_as_the_v2(scratch, name, code_field, total, digest, first_zones):
    loaded = _load(scratch, path=EXAMPLES / f"{name}.shp", code_field=code_field)
    grid = geology.geology_grid(loaded, SUPPORT)
    assert grid.encoded.shape == (100, 100)
    assert int(grid.encoded.sum()) == total
    assert _digest(grid.encoded) == digest
    assert list(grid.encoded_to_zone.values())[: len(first_zones)] == first_zones
    assert list(grid.encoded_to_zone) == list(range(1, len(grid.encoded_to_zone) + 1))
    assert grid.crs == "EPSG:2154"
    assert grid.transform == SUPPORT.transform


def test_the_box_crops_the_polygons(scratch):
    request = Request(variable="geology", folder=scratch, bbox=BOX, crs="EPSG:2154")
    spec = geology.GeologyFile(path=EXAMPLES / "GEO1M_brittany.shp", code_field="CODE_LEG")
    got = geology.geology_file(spec, request, _call(scratch))
    assert len(got.features) == 23
    assert got.features.total_bounds.tolist() == list(BOX)


def test_raster_keeps_its_grid_and_codes_by_increasing_value(scratch):
    import rasterio
    from rasterio.transform import from_origin

    path = scratch / "geo.tif"
    codes = np.array([[1, 1, 5], [5, 0, -9999]], dtype="float32")
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=2,
        width=3,
        count=1,
        dtype="float32",
        crs="EPSG:2154",
        transform=from_origin(0, 2, 1, 1),
        nodata=-9999,
    ) as dst:
        dst.write(codes, 1)
    grid = geology.geology_grid(_load(scratch, path=path))
    np.testing.assert_array_equal(grid.encoded, [[2, 2, 3], [3, 1, 0]])
    assert grid.encoded_to_zone == {1: "0", 2: "1", 3: "5"}
    assert grid.source_kind == "raster"
    assert grid.transform == (1.0, 0.0, 0.0, 0.0, -1.0, 2.0)


@pytest.mark.parametrize(
    ("raw", "key"),
    [
        (12, "12"),
        (12.0, "12"),
        (12.5, "12.5"),
        ("A31", "A31"),
        (" A31 ", "A31"),
        (np.int32(7), "7"),
    ],
)
def test_zone_key(raw, key):
    assert geology.zone_key(raw) == key


def test_csv_points_make_voronoi_cells(scratch):
    path = scratch / "pts.csv"
    path.write_text("x,y,geology_code\n0,0,A\n100,0,B\n50,100,C\n")
    got = _load(scratch, path=path)
    assert got.code_field == "geology_code"
    assert got.features.geology_code.tolist() == ["A", "C", "B"]
    np.testing.assert_allclose(got.features.geometry.area, [26250.0, 37500.0, 26250.0])
    cut = geology.geology_file(
        geology.GeologyFile(path=path),
        Request(variable="geology", folder=scratch, bbox=(0.0, 0.0, 120.0, 120.0), crs="EPSG:2154"),
        _call(scratch),
    )
    assert cut.features.geology_code.tolist() == ["A", "B", "C"]
    np.testing.assert_allclose(cut.features.geometry.area, [2500.0, 3850.0, 8050.0])


def test_values_table_is_read(scratch):
    table = scratch / "values.csv"
    table.write_text("geology_code,description\n1,sand\n301,clay\n")
    got = _load(
        scratch,
        path=EXAMPLES / "GEO1M_4x.shp",
        code_field="CODE_LEG",
        values_table_path=table,
    )
    assert got.values == {"1": "sand", "301": "clay"}


@pytest.mark.parametrize(
    ("spec", "code", "fragment"),
    [
        ({"path": "missing.shp", "code_field": "CODE_LEG"}, "E200", "geology path not found"),
        ({"path": EXAMPLES / "GEO1M_4x.shp"}, "E200", "'code_field' is required"),
        ({"path": EXAMPLES / "GEO1M_4x.shp", "code_field": "NOPE"}, "E201", "column 'NOPE'"),
        (
            {"path": EXAMPLES / "geology_K_dummy_demo_sources.md"},
            "E201",
            "unsupported geology format",
        ),
    ],
)
def test_file_refusals(scratch, spec, code, fragment):
    with pytest.raises(DataError, match=fragment) as error:
        _load(scratch, **spec)
    assert error.value.code == code


def test_a_vector_map_needs_the_dem_grid(scratch):
    loaded = _load(scratch, path=EXAMPLES / "GEO1M_4x.shp", code_field="CODE_LEG")
    with pytest.raises(DataError, match="rasterised on the DEM grid") as error:
        geology.geology_grid(loaded)
    assert error.value.code == "E201"


def test_options():
    assert [s.source for s in geology.GeologyData().sources] == ["brgm_1m"]
    assert geology.GeologyData().cell_samples_per_axis == 8
    for bad in ({"cell_samples_per_axis": 1}, {"id": "Field"}, {"sources": []}):
        with pytest.raises(ValidationError):
            geology.GeologyData(**bad)
    with pytest.raises(ValidationError):
        geology.GeologyData.model_validate({"sources": [{"source": "brgm_1m", "path": "x"}]})


ARCHIVE = EXAMPLES / "FR_vecteur.zip"


@pytest.mark.skipif(not ARCHIVE.is_file(), reason="the 1:1M archive is not on this machine")
def test_brgm_1m_replays_offline_from_the_archive(scratch):
    folder = scratch / "data" / "geology"
    folder.mkdir(parents=True)
    shutil.copy(ARCHIVE, folder / "FR_vecteur.zip")
    root = scratch / "data"
    request = Request(variable="geology", folder=folder, bbox=BOX, crs="EPSG:2154")
    got = geology.geology_brgm_1m(geology.GeologyBrgm1m(), request, Call.bounded(root, hosts=()))
    assert got.files[0].name == "geology_brgm_1m_722a96a4.gpkg"
    assert len(got.features) == 23
    assert got.features["CODE_LEG"].tolist()[:5] == [2221, 1901, 1981, 1, 301]
    grid = geology.geology_grid(got, SUPPORT)
    assert int(grid.encoded.sum()) == 86017
    assert _digest(grid.encoded) == "c24d7a6e3b9c4999"
    assert list(grid.encoded_to_zone.values()) == [
        "2221", "1901", "1981", "1", "301", "2201", "1501", "2141", "2381", "1241", "401", "161", "1741"
    ]  # fmt: skip
    assert (folder / "geology_brgm_1m_722a96a4.gpkg.json").is_file()
    # a second request inside the box is answered by the cache row, not by the archive
    (folder / "FR_vecteur.zip").unlink()
    (folder / "geology_brgm_1m_france.gpkg").unlink()
    inner = Request(
        variable="geology",
        folder=folder,
        bbox=(352000.0, 712000.0 + 6e6, 358000.0, 718000.0 + 6e6),
        crs="EPSG:2154",
    )
    again = geology.geology_brgm_1m(geology.GeologyBrgm1m(), inner, Call.bounded(root, hosts=()))
    assert again.files == got.files
