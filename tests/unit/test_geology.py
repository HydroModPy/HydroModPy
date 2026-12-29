"""Geology laws: a vector map keeps one code per polygon, the box crops it, csv points become
Voronoi cells that each carry their own code, a raster reads back, the values table covers
the map, refusals.

All files are written by the test itself. No network: the BRGM sources are not called.
"""

from __future__ import annotations

import zipfile
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from pydantic import ValidationError
from rasterio.transform import from_origin
from shapely.geometry import Point, box

from hydromodpy.call import Call
from hydromodpy.data import geology
from hydromodpy.data.source import Request
from hydromodpy.errors import DataError
from hydromodpy.model.supports import geology_zones
from hydromodpy.terrain.dem import Raster

BOX = (0.0, 0.0, 25.0, 15.0)


def write_map(path: Path) -> None:
    import geopandas as gpd

    gpd.GeoDataFrame(
        {"CODE_LEG": ["A1", "B2", "C3"]},
        geometry=[box(0, 0, 10, 10), box(10, 0, 20, 10), box(100, 100, 110, 110)],
        crs="EPSG:2154",
    ).to_file(path)


def ask(scratch: Path, spec, request=None):
    call = Call.local(scratch, data_root=scratch)
    request = request or Request(variable="geology", folder=scratch / "geology")
    return geology.geology_file(spec, request, call)


def test_a_vector_map_keeps_one_class_per_polygon(scratch):
    write_map(scratch / "geo.gpkg")
    got = ask(scratch, geology.GeologyFile(path="geo.gpkg", code_column="CODE_LEG"))
    assert got.code_field == "CODE_LEG"
    assert len(got.features) == 3
    # each polygon carries exactly one code, in the column the section names
    assert got.features["CODE_LEG"].tolist() == ["A1", "B2", "C3"]
    # and under `zone_key`, the name the model reads for the zone of each polygon
    assert got.features["zone_key"].tolist() == ["A1", "B2", "C3"]
    assert got.features.geometry.geom_type.unique().tolist() == ["Polygon"]
    assert got.files == ((scratch / "geo.gpkg").resolve(),)


def test_the_box_crops_the_polygons_and_nothing_outside_is_kept(scratch):
    write_map(scratch / "geo.gpkg")
    request = Request(variable="geology", folder=scratch / "g", bbox=BOX, crs="EPSG:2154")
    got = ask(scratch, geology.GeologyFile(path="geo.gpkg", code_column="CODE_LEG"), request)
    assert got.features["CODE_LEG"].tolist() == ["A1", "B2"]  # C3 is outside the box
    assert got.features.total_bounds[0] >= BOX[0]
    assert got.features.total_bounds[2] <= BOX[2]


def test_a_map_in_another_crs_comes_back_in_the_one_of_the_project(scratch):
    """A polygon and a class raster saved in degrees still cover the same point in metres."""
    import geopandas as gpd
    import rasterio
    from rasterio.transform import from_bounds

    square = box(350_000, 6_800_000, 352_000, 6_802_000)
    frame = gpd.GeoDataFrame({"CODE_LEG": ["A1"]}, geometry=[square], crs="EPSG:2154")
    degrees = frame.to_crs("EPSG:4326")
    degrees.to_file(scratch / "geo.gpkg")
    west, south, east, north = degrees.total_bounds
    with rasterio.open(
        scratch / "geo.tif",
        "w",
        driver="GTiff",
        width=20,
        height=20,
        count=1,
        dtype="int32",
        nodata=0,
        crs="EPSG:4326",
        transform=from_bounds(west, south, east, north, 20, 20),
    ) as out:
        out.write(np.full((1, 20, 20), 7, dtype="int32"))
    request = Request(variable="geology", folder=scratch / "geology", crs="EPSG:2154")
    vector = ask(scratch, geology.GeologyFile(path="geo.gpkg", code_column="CODE_LEG"), request)
    centre = Point(351_000, 6_801_000)
    assert vector.features.geometry.iloc[0].contains(centre)
    (raster,) = ask(scratch, geology.GeologyFile(path="geo.tif"), request).rasters
    col = int((centre.x - raster.transform[2]) / raster.transform[0])
    row = int((centre.y - raster.transform[5]) / raster.transform[4])
    assert raster.crs == "EPSG:2154" and raster.values[row, col] == 7


def test_csv_points_become_voronoi_cells_that_each_carry_their_own_code(scratch):
    (scratch / "pts.csv").write_text("x,y,geology_code\n0,0,A\n100,0,B\n50,100,C\n")
    got = ask(scratch, geology.GeologyFile(path="pts.csv"))
    assert got.code_field == "geology_code"
    cells = got.features
    assert len(cells) == 3
    assert sorted(cells["geology_code"].tolist()) == ["A", "B", "C"]
    points = {"A": Point(0, 0), "B": Point(100, 0), "C": Point(50, 100)}
    for code, cell in zip(cells["geology_code"], cells.geometry, strict=True):
        assert cell.contains(points[code])  # a Voronoi cell contains its point
    assert sorted(cells["zone_key"].tolist()) == ["A", "B", "C"]  # the normalized key of its code
    # the cells tile their envelope without overlap
    union = cells.geometry.union_all()
    assert union.area == pytest.approx(sum(c.area for c in cells.geometry))
    cut = ask(
        scratch,
        geology.GeologyFile(path="pts.csv"),
        Request(
            variable="geology",
            folder=scratch / "g2",
            bbox=(0.0, 0.0, 120.0, 120.0),
            crs="EPSG:2154",
        ),  # fmt: skip
    )
    assert cut.features.total_bounds[2] <= 120.0 and cut.features.total_bounds[3] <= 120.0


def test_a_raster_map_reads_back_its_grid_and_codes(scratch):
    import rasterio

    codes = np.array([[1, 1, -9999], [5, 0, 1]], dtype="int32")
    with rasterio.open(
        scratch / "geo.tif",
        "w",
        driver="GTiff",
        height=2,
        width=3,
        count=1,
        dtype="int32",
        crs="EPSG:2154",
        transform=from_origin(0, 2, 1, 1),
        nodata=-9999,
    ) as dst:
        dst.write(codes, 1)
    got = ask(scratch, geology.GeologyFile(path="geo.tif"))
    raster = got.rasters[0]
    np.testing.assert_array_equal(raster.values, codes)  # an int raster keeps its no-data
    assert raster.transform == (1.0, 0.0, 0.0, 0.0, -1.0, 2.0)
    assert raster.crs == "EPSG:2154"
    assert raster.nodata == -9999
    assert got.code_field == geology.BRGM_CODE_FIELD  # the BRGM legend column by default


def test_the_values_table_covers_the_codes_of_the_map(scratch):
    write_map(scratch / "geo.gpkg")
    (scratch / "vals.csv").write_text("geology_code,description\nA1,sand\nB2,clay\nC3,granite\n")
    got = ask(
        scratch,
        geology.GeologyFile(path="geo.gpkg", code_column="CODE_LEG", labels="vals.csv"),
    )
    assert got.values == {"A1": "sand", "B2": "clay", "C3": "granite"}
    assert set(got.features["CODE_LEG"]) <= set(got.values)


REFUSALS = [
    ({"path": "missing.shp", "code_column": "CODE_LEG"}, "E200", "path not found"),
    ({"path": "geo.gpkg"}, "E200", "'code_column' is required"),
    ({"path": "geo.gpkg", "code_column": "NOPE"}, "E201", "column 'NOPE' not found"),
    ({"path": "notes.md"}, "E201", "unsupported geology format"),
    ({"path": "empty.gpkg", "code_column": "CODE_LEG"}, "E201", "is empty"),
    ({"path": "nocrs.gpkg", "code_column": "CODE_LEG"}, "E201", "declares no CRS"),
    ({"path": "pts.csv", "code_column": "NOPE"}, "E201", "column 'NOPE' not found"),
    (
        {"path": "geo.gpkg", "code_column": "CODE_LEG", "labels": "vals.csv"},
        "E201",
        "column 'geology_code' not found",
    ),
]


@pytest.mark.parametrize(("spec", "code", "fragment"), REFUSALS)
def test_a_bad_input_is_refused(scratch, spec, code, fragment):
    import geopandas as gpd

    write_map(scratch / "geo.gpkg")
    (scratch / "notes.md").write_text("x")
    gpd.GeoDataFrame(geometry=[], crs="EPSG:2154").to_file(scratch / "empty.gpkg")
    gpd.GeoDataFrame({"CODE_LEG": ["A1"]}, geometry=[box(0, 0, 1, 1)]).to_file(
        scratch / "nocrs.gpkg"
    )
    (scratch / "pts.csv").write_text("x,y,code\n0,0,A\n")
    (scratch / "vals.csv").write_text("code,desc\nA,sand\n")
    with pytest.raises(DataError, match=fragment) as error:
        ask(scratch, geology.GeologyFile(**spec))
    assert error.value.code == code


def test_a_box_no_feature_meets_is_refused(scratch):
    write_map(scratch / "geo.gpkg")
    request = Request(
        variable="geology",
        folder=scratch / "g",
        bbox=(500.0, 500.0, 510.0, 510.0),
        crs="EPSG:2154",  # fmt: skip
    )
    with pytest.raises(DataError, match="intersects the box") as error:
        ask(scratch, geology.GeologyFile(path="geo.gpkg", code_column="CODE_LEG"), request)
    assert error.value.code == "E201"


def test_the_options():
    assert [s.source for s in geology.GeologyData().sources] == ["brgm_1m"]
    for bad in ({"cell_samples_per_axis": 8}, {"samples": 1}, {"id": "Field"}, {"sources": []}):
        with pytest.raises(ValidationError):
            geology.GeologyData(**bad)
    with pytest.raises(ValidationError):
        geology.GeologyData.model_validate({"sources": [{"source": "brgm_1m", "path": "x"}]})


def test_the_samples_of_the_section_reach_the_raster_zones():
    raster = Raster(np.array([[1.0, 2.0]]), (1.0, 0.0, 0.0, 0.0, -1.0, 1.0), "EPSG:2154", None)
    loaded = geology.GeologyLoaded("geology", rasters=(raster,), samples=3)
    assert geology_zones(loaded).samples == 3


def test_sources_and_sections():
    assert sorted(geology.SOURCES) == [
        "geology_brgm_1m", "geology_brgm_50k", "geology_file", "geology_url",
    ]  # fmt: skip
    assert geology.SECTIONS == {"geology": geology.GeologyData}


# -- the classes of a raster geology and the zone keys ----------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "key"),
    [(12, "12"), (12.0, "12"), (12.5, "12.5"), ("A31", "A31"), (" a ", "a"), (np.int64(7), "7")],
)
def test_zone_key_normalizes_a_code(raw, key):
    assert geology.zone_key(raw) == key


def test_the_classes_of_a_raster_geology_are_its_valid_positive_codes(scratch):
    import rasterio

    codes = np.array([[1, 1, -9999], [5, 0, 2.0]], dtype="float64")  # -9999 no-data, 0 no zone
    with rasterio.open(
        scratch / "geo.tif",
        "w",
        driver="GTiff",
        height=2,
        width=3,
        count=1,
        dtype="float64",
        crs="EPSG:2154",
        transform=from_origin(0, 2, 1, 1),
        nodata=-9999,
    ) as dst:
        dst.write(codes, 1)
    got = ask(scratch, geology.GeologyFile(path="geo.tif"))
    # each valid positive code names one zone, an integral float without its decimals
    assert geology.classes_of(got.rasters[0]) == {1: "1", 2: "2", 5: "5"}


def test_a_stale_pinned_brgm_map_is_refused_in_frozen_mode(scratch):
    import geopandas as gpd

    from hydromodpy.data import cache, lock

    project = scratch / "project"
    root = project / "data"
    bbox = (650_000.0, 6_790_000.0, 660_000.0, 6_800_000.0)
    folder = root / "geology"
    folder.mkdir(parents=True)
    gpkg = folder / "geology_brgm_1m_x.gpkg"
    gpd.GeoDataFrame(
        {"CODE_LEG": ["A1"]},
        geometry=[box(650_000, 6_790_000, 651_000, 6_791_000)],
        crs="EPSG:2154",
    ).to_file(gpkg)
    cache.record(root, gpkg, variable="geology", source="brgm_1m", bbox=bbox, crs="EPSG:2154")
    pin = lock.lock_project(lock.lockfile_path(project), root)
    gpkg.write_bytes(b"changed after the pin")
    call = Call(**{**Call.local(project, data_root=root).__dict__, "lock": pin})
    request = Request(variable="geology", folder=folder, bbox=bbox, crs="EPSG:2154")
    with pytest.raises(DataError, match="changed after hydromodpy.lock pinned it") as error:
        geology.geology_brgm_1m(geology.GeologyBrgm1m(), request, call)
    assert error.value.code == "E210"


def test_an_empty_csv_code_gives_no_zone_and_the_others_no_decimals(scratch):
    # pandas reads a numeric column with a gap as floats: 1.0, 2.0, NaN
    (scratch / "points.csv").write_text("x,y,geology_code\n0,0,1\n10,0,2\n20,0,\n")
    got = ask(scratch, geology.GeologyFile(path="points.csv"))
    assert sorted(got.features["zone_key"]) == ["1", "2"]


@pytest.mark.parametrize(
    ("answer", "code"), [("unreachable", "E205"), ("a broken zip", "E204"), ("no layer", "E204")]
)
def test_a_50k_map_missing_a_department_is_refused_and_not_cached(
    scratch, monkeypatch, answer, code
):
    def download(call, url, path, *a, **k):
        if answer == "unreachable":
            raise DataError("HTTP GET failed: status 500", code="E205")
        if answer == "a broken zip":
            path.write_text("<p>Site under maintenance</p>")
            return SimpleNamespace(content_type="text/html")
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("readme.txt", "empty")
        return SimpleNamespace(content_type="application/zip")

    monkeypatch.setattr(geology.http, "download", download)
    monkeypatch.setattr(geology.france, "departments_in_bbox", lambda box: ["035"])
    with pytest.raises(DataError, match="department 035") as info:
        geology.fetch_brgm_50k(scratch, BOX, Call.local(scratch))
    assert info.value.code == code
    assert not list(scratch.glob("geology_brgm_50k_*.gpkg"))


@pytest.mark.parametrize("answer", ["a page", "a zip cut in its middle"])
def test_a_bad_answer_in_place_of_the_national_archive_is_not_kept(scratch, monkeypatch, answer):
    """The BRGM answered 200 with a page of maintenance, which was then read as the archive."""

    def download(call, url, path, *a, **k):
        if answer == "a page":
            path.write_text("<html><p>Site under maintenance</p></html>")
            return SimpleNamespace(content_type="text/html")
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("map.shp", np.random.default_rng(0).bytes(4000))
        whole = path.read_bytes()
        path.write_bytes(whole[:1000] + bytes(1000) + whole[2000:])  # its last record is there
        return SimpleNamespace(content_type="application/zip")

    monkeypatch.setattr(geology.http, "download", download)
    archive = scratch / geology.BRGM_1M_ARCHIVE
    archive.write_text("the page an older version kept")
    says = "It says: Site under maintenance" if answer == "a page" else "gave no whole zip file"
    with pytest.raises(DataError, match=says) as info:
        geology.fetch_brgm_1m(scratch, BOX, Call.local(scratch))
    assert info.value.code == "E204"
    assert not archive.exists()
    assert ("It says" in info.value.message) == (answer == "a page")
