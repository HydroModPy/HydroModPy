"""Lake laws: a raster read back has its CRS, transform and values, the abacus obeys the
stage-volume-area law, the polygons and the bed are matched to the lake ids, one row per
refusal.

All files are written by the test itself. No network.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from rasterio.transform import from_origin

from hydromodpy.call import Call
from hydromodpy.data import lakes, rasters
from hydromodpy.data.source import Request
from hydromodpy.errors import DataError, NotFoundError


def ask(fn, spec, root: Path, call: Call, variable: str):
    return fn(spec, Request(variable=variable, folder=root / "data" / variable), call)


def write_raster(path: Path, values: np.ndarray, crs="EPSG:2154", nodata=-9999.0):
    import rasterio

    rows, cols = values.shape
    with rasterio.open(
        path, "w", driver="GTiff", width=cols, height=rows, count=1, dtype="float32",
        crs=crs, transform=from_origin(0.0, float(rows), 1.0, 1.0), nodata=nodata,
    ) as dst:  # fmt: skip
        dst.write(values.astype("float32"), 1)


def test_the_source_keys_of_the_three_families_and_the_series():
    assert sorted(lakes.SOURCES) == [
        "lake_abacus_file", "lake_abacus_url", "lake_bathymetry_file", "lake_bathymetry_url",
        "lake_geometry_file", "lake_geometry_url", "lake_inflow_file", "lake_levels_file",
        "lake_outflow_file", "lake_withdrawal_file",
    ]  # fmt: skip
    assert sorted(rasters.SOURCES) == [
        "layer_base_file", "layer_base_url", "property_map_file", "soil_capacity_file",
        "soil_capacity_url", "substratum_file", "substratum_url",
    ]  # fmt: skip


def test_a_user_raster_reads_back_its_crs_transform_and_values(tmp_path):
    values = np.array([[1.0, 2.0, -9999.0], [4.0, 5.0, 6.0]], dtype="float32")
    write_raster(tmp_path / "ru.tif", values)
    call = Call.local(tmp_path, data_root=tmp_path)
    got = ask(rasters.soil_capacity_file, rasters.SoilCapacityFile(path="ru.tif"), tmp_path, call,
              "soil_capacity")  # fmt: skip
    raster = got.rasters[0]
    assert raster.crs == "EPSG:2154"
    assert raster.transform == (1.0, 0.0, 0.0, 0.0, -1.0, 2.0)
    np.testing.assert_array_equal(raster.values, [[1.0, 2.0, np.nan], [4.0, 5.0, 6.0]])
    assert len(got.sha256) == 64
    assert got.name is None
    named = ask(
        rasters.layer_base_file,
        rasters.LayerBaseFile(path="ru.tif", name="bottom"),
        tmp_path,
        call,
        "layer_base",  # fmt: skip
    )
    assert named.name == "bottom"


def test_a_raster_without_a_crs_is_refused_unless_the_entry_writes_one(tmp_path):
    write_raster(tmp_path / "r.tif", np.full((2, 2), 42.0, dtype="float32"), crs=None)
    call = Call.local(tmp_path, data_root=tmp_path)
    with pytest.raises(DataError, match="declares no CRS") as info:
        ask(rasters.substratum_file, rasters.SubstratumFile(path="r.tif"), tmp_path, call,
            "substratum")  # fmt: skip
    assert info.value.code == "E201"
    # only a default_crs written in the entry is used, never the default of the class
    spec = rasters.SubstratumFile(path="r.tif", default_crs="EPSG:4326")
    got = ask(rasters.substratum_file, spec, tmp_path, call, "substratum")
    assert got.rasters[0].crs == "EPSG:4326"


def test_a_missing_file_is_refused(tmp_path):
    call = Call.local(tmp_path, data_root=tmp_path)
    with pytest.raises(NotFoundError, match="path not found") as info:
        ask(rasters.soil_capacity_file, rasters.SoilCapacityFile(path="none.tif"), tmp_path,
            call, "soil_capacity")  # fmt: skip
    assert info.value.code == "E211"


def test_lake_geometry_reads_its_polygons_and_is_matched_by_lake_id(tmp_path):
    import geopandas as gpd
    from shapely.geometry import box

    call = Call.local(tmp_path, data_root=tmp_path)
    gpd.GeoDataFrame(
        {"lake_id": ["a", "b"]}, geometry=[box(0, 0, 10, 10), box(20, 20, 30, 30)], crs="EPSG:2154"
    ).to_file(tmp_path / "lakes.geojson", driver="GeoJSON")
    got = ask(lakes.lake_geometry_file, lakes.LakeGeometryFile(path="lakes.geojson"), tmp_path,
              call, "lake_geometry")  # fmt: skip
    assert str(got.features.crs) == "EPSG:2154"
    polygons = lakes.lake_polygons([got], ["a", "b"])
    assert polygons["b"].equals(box(20, 20, 30, 30))
    one = ask(lakes.lake_geometry_file, lakes.LakeGeometryFile(path="lakes.geojson"), tmp_path,
              call, "lake_geometry")  # fmt: skip
    # a file with lake_id columns gives every lake it holds, whatever is asked
    assert set(lakes.lake_polygons([one], ["res"])) == {"a", "b"}
    solo = gpd.GeoDataFrame(geometry=[box(0, 0, 5, 5)], crs="EPSG:2154")
    solo.to_file(tmp_path / "one.geojson", driver="GeoJSON")
    one = ask(lakes.lake_geometry_file, lakes.LakeGeometryFile(path="one.geojson"), tmp_path,
              call, "lake_geometry")  # fmt: skip
    assert lakes.lake_polygons([one], ["res"])["res"].equals(box(0, 0, 5, 5))


def test_the_abacus_is_read_and_matched_to_its_lake(tmp_path):
    call = Call.local(tmp_path, data_root=tmp_path)
    pd.DataFrame(
        {
            "lake_id": ["L1", "L1"],
            "stage": [10.0, 11.0],
            "volume": [0.0, 100.0],
            "sarea": [0.0, 50.0],
        }  # fmt: skip
    ).to_csv(tmp_path / "ab.csv", index=False)
    got = ask(lakes.lake_abacus_file, lakes.LakeAbacusFile(path="ab.csv"), tmp_path, call,
              "lake_abacus")  # fmt: skip
    assert lakes.lake_abacus([got])["L1"] == {
        "stage": [10.0, 11.0],
        "volume": [0.0, 100.0],
        "sarea": [0.0, 50.0],
    }


def test_a_lake_id_is_written_when_the_table_has_none(tmp_path):
    call = Call.local(tmp_path, data_root=tmp_path)
    pd.DataFrame({"stage": [1.0, 2.0], "volume": [0.0, 1.0], "sarea": [0.0, 1.0]}).to_csv(
        tmp_path / "ab.csv", index=False
    )
    got = ask(
        lakes.lake_abacus_file,
        lakes.LakeAbacusFile(path="ab.csv", lake_id="res0"),
        tmp_path,
        call,
        "lake_abacus",  # fmt: skip
    )
    assert lakes.lake_abacus([got])["res0"]["stage"] == [1.0, 2.0]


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
        ask(lakes.lake_abacus_file, lakes.LakeAbacusFile(path="a.csv"), tmp_path, call,
            "lake_abacus")  # fmt: skip
    assert info.value.code == "E201"


def test_an_abacus_of_another_format_is_refused(tmp_path):
    (tmp_path / "a.txt").write_text("stage,volume,sarea\n1,0,0\n2,1,1\n")
    call = Call.local(tmp_path, data_root=tmp_path)
    with pytest.raises(DataError, match="unsupported lake-abacus format") as info:
        ask(lakes.lake_abacus_file, lakes.LakeAbacusFile(path="a.txt"), tmp_path, call,
            "lake_abacus")  # fmt: skip
    assert info.value.code == "E201"


def test_the_bathymetry_is_read_and_matched_by_the_id_in_the_file_name(tmp_path):
    from hydromodpy.data.source import Loaded
    from hydromodpy.terrain.dem import Raster

    write_raster(tmp_path / "bathy_lac0.tif", np.ones((2, 2), dtype="float32"))
    write_raster(tmp_path / "bathy_lac1.tif", np.full((2, 2), 2.0, dtype="float32"))
    call = Call.local(tmp_path, data_root=tmp_path)
    items = [
        ask(
            lakes.lake_bathymetry_file,
            lakes.LakeBathymetryFile(path=f"bathy_{lid}.tif"),
            tmp_path,
            call,
            "lake_bathymetry",
        )  # fmt: skip
        for lid in ("lac0", "lac1")
    ]
    got = lakes.lake_bathymetry(items, ["lac0", "lac1"])
    assert got["lac0"].values[0, 0] == 1.0 and got["lac1"].values[0, 0] == 2.0
    assert str(got["lac0"].crs) == "EPSG:2154"

    def item(name):
        r = Raster(np.zeros((1, 1)), (1.0, 0.0, 0.0, 0.0, -1.0, 0.0), "EPSG:2154", None)
        return Loaded("lake_bathymetry", rasters=(r,), files=(Path(name),))

    single = [item("bathy.tif")]
    assert lakes.lake_bathymetry(single, ["only"])["only"] is single[0].rasters[0]


SECTION_REFUSALS = [
    (lakes.LakeGeometryData, {"id": "x", "sources": [{"path": "a.gpkg"}]}, "lake_id of its table"),
    (lakes.LakeBathymetryData, {"id": "x", "sources": [{"path": "a.tif"}]}, "lake_id of its table"),
    (lakes.LakeAbacusData, {"id": "x", "sources": [{"path": "a.csv"}]}, "names the lake its table"),
    (rasters.LayerBaseData, {"sources": [{"source": "file", "name": "b", "path": "a"},
                                          {"source": "file", "name": "b", "path": "c"}]},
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
        {
            "id": ["LAC01", "LAC02"],
            "x": [-1.5, -1.4],
            "y": [48.1, 48.2],
            "crs": ["EPSG:4326"] * 2,
            "unit": [unit] * 2,
        }  # fmt: skip
    ).to_csv(folder / f"{variable}_custom_LOC.csv", index=False)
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
