"""Lake geometry, bathymetry, abacus and the four observed series, against the v2 files."""

from __future__ import annotations

import shutil
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from hydromodpy.call import Call
from hydromodpy.data import lakes, rasters
from hydromodpy.data.source import Request
from hydromodpy.errors import DataError, NotFoundError

REF = Path.home() / ".cache/hmp-frozen/74654eb1d"
RUNS = Path.home() / ".cache/hmp-cible-oracle/runs/projects"
CHEZE = REF / "tests/data/sfr_cheze"
ISLAND = RUNS / "lake_island/projects/case/inputs"
needs_ref = pytest.mark.skipif(not CHEZE.exists(), reason="v2 fixtures are missing")
needs_island = pytest.mark.skipif(not ISLAND.exists(), reason="oracle run folders are missing")


def setup(tmp_path: Path, *files: Path) -> tuple[Path, Call]:
    root = tmp_path / "root"
    root.mkdir()
    for f in files:
        shutil.copy(f, root / f.name)
    return root, Call.local(root, data_root=root)


def ask(fn, spec, root: Path, call: Call, variable: str):
    return fn(spec, Request(variable=variable, folder=root / "data" / variable), call)


def blob(case: str, variable: str, pattern: str) -> Path:
    return next((RUNS / case / "data/blobs" / variable).rglob(pattern))


def test_the_source_keys_of_the_three_families_and_the_series():
    assert sorted(lakes.SOURCES) == [
        "lake_abacus_file",
        "lake_abacus_url",
        "lake_bathymetry_file",
        "lake_bathymetry_url",
        "lake_geometry_file",
        "lake_geometry_url",
        "lake_inflow_file",
        "lake_levels_file",
        "lake_outflow_file",
        "lake_withdrawal_file",
    ]
    assert sorted(rasters.SOURCES) == [
        "layer_base_file",
        "layer_base_url",
        "property_map_file",
        "soil_capacity_file",
        "soil_capacity_url",
        "substratum_file",
        "substratum_url",
    ]


@needs_island
def test_island_files_read_like_the_v2_blobs(tmp_path):
    import geopandas as gpd
    import rasterio

    root, call = setup(
        tmp_path, ISLAND / "lake_polygon.geojson", ISLAND / "lake_abacus.csv",
        ISLAND / "lake_bathymetry.tif",
    )  # fmt: skip
    geo = ask(lakes.lake_geometry_file, lakes.LakeGeometryFile(path="lake_polygon.geojson"),
              root, call, "lake_geometry")  # fmt: skip
    assert geo.features.equals(gpd.read_parquet(blob("lake_island", "lake_geometry", "*.parquet")))
    aba = ask(lakes.lake_abacus_file, lakes.LakeAbacusFile(path="lake_abacus.csv", lake_id="reservoir"),
              root, call, "lake_abacus")  # fmt: skip
    pd.testing.assert_frame_equal(
        aba.features, pd.read_parquet(blob("lake_island", "lake_abacus", "*.parquet"))
    )
    bat = ask(lakes.lake_bathymetry_file, lakes.LakeBathymetryFile(path="lake_bathymetry.tif"),
              root, call, "lake_bathymetry")  # fmt: skip
    with rasterio.open(blob("lake_island", "lake_bathymetry", "*.tif")) as src:
        assert np.array_equal(bat.rasters[0].values, src.read(1))
        assert bat.rasters[0].crs == src.crs.to_string()
    assert lakes.lake_bathymetry([bat], ["reservoir"])["reservoir"] is bat.rasters[0]


@needs_ref
def test_cheze_files_read_like_the_v2_blobs(tmp_path):
    import geopandas as gpd

    root, call = setup(tmp_path, CHEZE / "lake_geometry.gpkg", CHEZE / "lake_abacus.csv")
    geo = ask(lakes.lake_geometry_file, lakes.LakeGeometryFile(path="lake_geometry.gpkg"),
              root, call, "lake_geometry")  # fmt: skip
    assert geo.features.equals(gpd.read_parquet(blob("cheze_valley", "lake_geometry", "*.parquet")))
    assert geo.features.total_bounds.tolist() == [300075.0, 6701162.5, 300275.0, 6701362.5]
    aba = ask(lakes.lake_abacus_file, lakes.LakeAbacusFile(path="lake_abacus.csv", lake_id="res0"),
              root, call, "lake_abacus")  # fmt: skip
    pd.testing.assert_frame_equal(
        aba.features, pd.read_parquet(blob("cheze_valley", "lake_abacus", "*.parquet"))
    )
    got = lakes.lake_abacus([aba])["res0"]
    assert [sum(got[c]) for c in ("stage", "volume", "sarea")] == [475.0, 800000.0, 200000.0]
    assert lakes.lake_polygons([geo], ["res0"])["res0"].area == 40000.0


def test_polygons_are_matched_by_lake_id_or_to_the_one_lake():
    import geopandas as gpd
    from shapely.geometry import box

    from hydromodpy.data.source import Loaded

    a, b = box(0, 0, 10, 10), box(20, 20, 30, 30)
    two = Loaded(
        "lake_geometry", features=gpd.GeoDataFrame({"lake_id": ["a", "b"]}, geometry=[a, b])
    )
    assert lakes.lake_polygons([two], ["a", "b"])["b"].equals(b)
    one = Loaded("lake_geometry", features=gpd.GeoDataFrame(geometry=[a]))
    assert lakes.lake_polygons([one], ["res"])["res"].equals(a)
    assert lakes.lake_polygons([], ["res"]) == {}


def test_bathymetry_is_matched_by_the_id_in_the_file_name():
    from hydromodpy.data.source import Loaded
    from hydromodpy.terrain.dem import Raster

    def item(name):
        r = Raster(np.zeros((1, 1)), (1.0, 0.0, 0.0, 0.0, -1.0, 0.0), "EPSG:2154", None)
        return Loaded("lake_bathymetry", rasters=(r,), files=(Path(name),))

    items = [item("bathy_lac0.tif"), item("bathy_lac1.tif")]
    got = lakes.lake_bathymetry(items, ["lac0", "lac1"])
    assert got["lac0"] is items[0].rasters[0] and got["lac1"] is items[1].rasters[0]


ABACUS_REFUSALS = [
    ("stage,volume,sarea\n1,0,0\n", "at least two rows"),
    ("stage,volume,sarea\n2,0,0\n1,5,1\n", "strictly increasing"),
    ("stage,volume,sarea\n1,5,0\n2,1,1\n", "must not decrease"),
    ("stage,volume,sarea\n1,-5,0\n2,1,1\n", "at least 0"),
    ("stage,volume\n1,5\n2,6\n", "missing columns"),
]


@pytest.mark.parametrize(("text", "match"), ABACUS_REFUSALS)
def test_a_bad_abacus_is_refused(tmp_path, text, match):
    (tmp_path / "a.csv").write_text(text)
    call = Call.local(tmp_path, data_root=tmp_path)
    with pytest.raises(DataError, match=match) as info:
        ask(
            lakes.lake_abacus_file,
            lakes.LakeAbacusFile(path="a.csv"),
            tmp_path,
            call,
            "lake_abacus",
        )
    assert info.value.code == "E201"


def test_a_missing_file_and_a_raster_without_crs_are_refused(tmp_path):
    import rasterio
    from rasterio.transform import from_origin

    call = Call.local(tmp_path, data_root=tmp_path)
    with pytest.raises(NotFoundError, match="not found"):
        ask(rasters.soil_capacity_file, rasters.SoilCapacityFile(path="none.tif"), tmp_path, call,
            "soil_capacity")  # fmt: skip
    with rasterio.open(tmp_path / "r.tif", "w", driver="GTiff", width=4, height=3, count=1,
                       dtype="float32", transform=from_origin(0, 75, 25, 25)) as dst:  # fmt: skip
        dst.write(np.full((3, 4), 42.0, dtype="float32"), 1)
    with pytest.raises(DataError, match="declares no CRS") as info:
        ask(
            rasters.substratum_file,
            rasters.SubstratumFile(path="r.tif"),
            tmp_path,
            call,
            "substratum",
        )
    assert info.value.code == "E201"
    # the class default is never applied, a written default_crs is
    spec = rasters.SubstratumFile(path="r.tif", default_crs="EPSG:4326")
    got = ask(rasters.substratum_file, spec, tmp_path, call, "substratum")
    assert got.rasters[0].crs == "EPSG:4326" and float(got.rasters[0].values[0, 0]) == 42.0


SECTION_REFUSALS = [
    (lakes.LakeGeometryData, {"id": "x", "sources": [{"path": "a.gpkg"}]}, "lake_id of its table"),
    (lakes.LakeBathymetryData, {"id": "x", "sources": [{"path": "a.tif"}]}, "lake_id of its table"),
    (lakes.LakeAbacusData, {"id": "x", "sources": [{"path": "a.csv"}]}, "names the lake its table"),
    (rasters.LayerBaseData, {"sources": [{"source": "file", "name": "b", "path": "a"}, {"source": "file", "name": "b", "path": "c"}]},
     "names a base twice"),
    (rasters.PropertyMapData, {"sources": [{"name": "k", "path": "a"}, {"name": "k", "path": "c"}]},
     "names a map twice"),
    (rasters.SoilCapacityData, {"sources": [{"path": "a"}, {"path": "b"}]}, "at most 1"),
    (rasters.SubstratumData, {"sources": []}, "at least 1"),
]  # fmt: skip


@pytest.mark.parametrize(("section", "data", "match"), SECTION_REFUSALS)
def test_section_refusals(section, data, match):
    with pytest.raises(ValueError, match=match):
        section.model_validate(data)


@pytest.mark.parametrize(
    ("variable", "record", "unit", "values"),
    [
        ("lake_inflow", "lake_inflow", "m3/s", [3.0] * 5),
        ("lake_outflow", "lake_outflow", "m3/s", [3.0] * 5),
        ("lake_withdrawal", "lake_withdrawal", "m3/s", [3.0] * 5),
        ("lake_levels", "lake_level", "m", [85.0, 85.5, 86.0, 86.5, 87.0]),
    ],
)
def test_series_read_one_chronicle_per_lake(tmp_path, variable, record, unit, values):
    folder = tmp_path / variable
    folder.mkdir()
    pd.DataFrame(
        {"id": ["LAC01", "LAC02"], "x": [-1.5, -1.4], "y": [48.1, 48.2], "crs": ["EPSG:4326"] * 2,
         "unit": [unit] * 2}
    ).to_csv(folder / f"{variable}_custom_LOC.csv", index=False)  # fmt: skip
    dates = pd.date_range("2020-01-01", periods=5, freq="D")
    for lake in ("LAC01", "LAC02"):
        pd.DataFrame({"datetime": dates, "value": values}).to_csv(
            folder / f"{variable}_custom_{lake}_20200101_20200105_D.csv", index=False
        )
    call = Call.local(tmp_path, data_root=tmp_path)
    spec = lakes.StationFile(source="file", path=folder)
    got = lakes.SOURCES[f"{variable}_file"](
        spec, Request(variable=variable, folder=tmp_path / "data" / variable), call
    )
    assert sorted(r.station_id for r in got.records) == ["LAC01", "LAC02"]
    for r in got.records:
        assert (r.variable, r.unit, r.source) == (record, unit, "file")
        assert r.values.tolist() == values
        assert r.stamps[0] == np.datetime64("2020-01-01T00:00:00")
