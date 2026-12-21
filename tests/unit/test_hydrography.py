"""Hydrography laws: a network cut to a polygon stays inside it, a rasterized network burns
the cells its lines cross, the permanence is read off the BD Topage column, refusals.

All files are written by the test itself. The WFS paging is exercised through a fake
transport, so no connection is opened.
"""

from __future__ import annotations

from pathlib import Path

import geopandas as gpd
import numpy as np
import pytest
from pydantic import ValidationError
from shapely.geometry import LineString, box

from hydromodpy.call import Call
from hydromodpy.data import hydrography as hy
from hydromodpy.data.masks import read_mask
from hydromodpy.data.source import Request
from hydromodpy.errors import DataError, NotFoundError
from hydromodpy.terrain.dem import Raster

MASK = box(0, 0, 5, 6)


def write_network(path: Path) -> None:
    net = gpd.GeoDataFrame(
        {"FID": [7, 8, 9]},
        geometry=[
            LineString([(1, 1), (4, 1)]),  # inside the mask
            LineString([(1, 5), (8, 5)]),  # crosses the mask edge at x = 5
            LineString([(20, 20), (25, 25)]),  # outside the mask
        ],
        crs="EPSG:2154",
    )
    net.to_file(path, driver="GeoJSON")


def ask(scratch: Path, spec, request):
    return hy.SOURCES["hydrography_file"](spec, request, Call.local(scratch, data_root=scratch))


def test_a_network_cut_to_a_polygon_has_no_point_outside_it(scratch):
    write_network(scratch / "net.geojson")
    request = Request(variable="hydrography", folder=scratch / "d", crs="EPSG:2154", mask=MASK)
    loaded = ask(scratch, hy.HydrographyFile(path="net.geojson"), request)
    net = loaded.features
    assert len(net) == 2  # the reach fully outside is gone
    for line in net.geometry:
        assert MASK.buffer(1e-9).covers(line)
    clipped = net[net["FID"] == 8].geometry.iloc[0]
    assert clipped.bounds == (1.0, 5.0, 5.0, 5.0)  # cut at the mask edge, not beyond
    assert loaded.features.crs == "EPSG:2154"


LINES = [
    LineString([(0.5, 0.5), (9.5, 9.5)]),  # the diagonal
    LineString([(1.5, 1.5), (4.5, 1.5)]),  # horizontal
    LineString([(5.5, 1.5), (5.5, 8.5)]),  # vertical
    LineString([(0.5, 5.5), (9.5, 6.5)]),  # one cell up over the width
]


@pytest.mark.parametrize("line", LINES, ids=["diagonal", "horizontal", "vertical", "shallow"])
def test_a_rasterized_network_burns_the_cells_its_lines_cross(line):
    net = gpd.GeoDataFrame({"FID": [7]}, geometry=[line], crs="EPSG:2154")
    grid = Raster(np.zeros((10, 10)), (1.0, 0.0, 0.0, 0.0, -1.0, 10.0), "EPSG:2154", None)
    burned = hy.rasterize_network(net, grid, "FID")
    is_burned = np.isfinite(burned.values)
    crossed = np.zeros((10, 10), dtype=bool)
    touched = np.zeros((10, 10), dtype=bool)
    for row in range(10):
        for col in range(10):
            cell = box(col, 10 - row - 1, col + 1, 10 - row)
            touched[row, col] = line.intersects(cell)
            crossed[row, col] = line.intersects(cell) and not line.touches(cell)
    assert crossed.sum() > 0
    # every cell the line goes through is burned, and no cell away from the line is
    assert (crossed & ~is_burned).sum() == 0
    assert (is_burned & ~touched).sum() == 0
    assert set(burned.values[is_burned].tolist()) == {7.0}  # the FID is the burned value


def test_a_missing_rasterize_field_burns_the_feature_number(scratch):

    net = gpd.GeoDataFrame(
        {"name": ["a", "b"]},
        geometry=[LineString([(1.5, 1.5), (3.5, 1.5)]), LineString([(6.5, 6.5), (8.5, 6.5)])],
        crs="EPSG:2154",
    )
    grid = Raster(np.zeros((10, 10)), (1.0, 0.0, 0.0, 0.0, -1.0, 10.0), "EPSG:2154", None)
    burned = hy.rasterize_network(net, grid, "FID")
    assert sorted(set(burned.values[np.isfinite(burned.values)].tolist())) == [1.0, 2.0]


@pytest.mark.parametrize(
    ("column", "expected"),
    [
        ("num", [10.0, 20.0, 30.0]),  # a numeric column is kept as it is
        ("txt", [1, 2, 3]),  # text becomes the feature number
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
def test_permanence_is_read_off_the_bd_topage_column(values, mapped, warned):
    from shapely.geometry import Point

    frame = gpd.GeoDataFrame(
        {"PersistanceTH": values}, geometry=[Point(0, 0)] * len(values), crs="EPSG:2154"
    )
    out, notes = hy.with_permanence(frame)
    if mapped is None:
        mapped = ["permanent", "intermittent", "ephemeral", "dry", "unknown"]
    assert out["permanence"].tolist() == mapped
    assert bool(notes) is warned


def test_merged_networks_are_cut_once_and_an_unknown_permanence_is_unknown():

    a = gpd.GeoDataFrame(
        {"permanence": ["permanent"]}, geometry=[LineString([(0, 0), (10, 0)])], crs="EPSG:2154"
    )
    b = gpd.GeoDataFrame(geometry=[LineString([(2, 1), (8, 1)])], crs="EPSG:2154")
    out = hy.merge_networks([a, b], box(0, -1, 5, 2), "EPSG:2154")
    assert out["permanence"].tolist() == ["permanent", "unknown"]
    assert [round(g.length, 6) for g in out.geometry] == [5.0, 3.0]


def test_the_request_box_is_the_mask_bounds_in_the_asked_crs():
    request = Request(variable="h", folder=Path("d"), crs="EPSG:2154", mask=MASK)
    assert hy.box_in(request, "EPSG:2154") == MASK.bounds
    request = Request(variable="h", folder=Path("d"), bbox=(-1.0, 47.0, 0.0, 48.0), crs="EPSG:4326")
    assert hy.box_in(request, "EPSG:4326") == (-1.0, 47.0, 0.0, 48.0)
    box_2154 = hy.box_in(request, "EPSG:2154")
    from pyproj import Transformer

    corners = Transformer.from_crs("EPSG:4326", "EPSG:2154", always_xy=True).transform
    for x, y in [(-1.0, 47.0), (-1.0, 48.0), (0.0, 47.0), (0.0, 48.0)]:
        px, py = corners(x, y)
        assert box_2154[0] <= px <= box_2154[2] and box_2154[1] <= py <= box_2154[3]


def test_a_request_without_a_mask_or_a_box_is_refused():
    with pytest.raises(DataError) as error:
        hy.shape_of(Request(variable="hydrography", folder=Path("d")))
    assert error.value.code == "E207"


def test_a_missing_file_is_refused(scratch):
    request = Request(variable="hydrography", folder=scratch / "d", crs="EPSG:2154", mask=MASK)
    with pytest.raises(NotFoundError) as error:
        ask(scratch, hy.HydrographyFile(path="nothing.gpkg"), request)
    assert error.value.code == "E211"


def test_a_folder_without_a_vector_is_refused(scratch):
    (scratch / "net").mkdir()
    request = Request(variable="hydrography", folder=scratch / "d", crs="EPSG:2154", mask=MASK)
    with pytest.raises(DataError) as error:
        ask(scratch, hy.HydrographyFile(path="net"), request)
    assert error.value.code == "E201"


def test_a_file_without_a_crs_is_refused(scratch):

    gpd.GeoDataFrame(geometry=[LineString([(0, 0), (1, 1)])]).to_file(scratch / "n.gpkg")
    request = Request(variable="hydrography", folder=scratch / "d", crs="EPSG:2154", mask=MASK)
    with pytest.raises(DataError, match="no CRS") as error:
        ask(scratch, hy.HydrographyFile(path="n.gpkg"), request)
    assert error.value.code == "E201"


def test_a_network_with_no_reach_at_all_is_refused(scratch):

    gpd.GeoDataFrame(geometry=[], crs="EPSG:2154").to_file(
        scratch / "empty.geojson", driver="GeoJSON"
    )
    request = Request(variable="hydrography", folder=scratch / "d", crs="EPSG:2154", mask=MASK)
    with pytest.raises(DataError, match="no reach") as error:
        ask(scratch, hy.HydrographyFile(path="empty.geojson"), request)
    assert error.value.code == "E201"


OPTION_ROWS = [
    {"source": "bdtopage", "page_size": 0},
    {"source": "euhydro", "euhydro_page_size": 0},
    {"source": "osm", "waterway_types": []},
    {"source": "osm", "waterway_types": [" "]},
    {"source": "file"},
    {"source": "file", "path": "a", "page_size": 5},
    {"source": "nowhere"},
]


@pytest.mark.parametrize("entry", OPTION_ROWS)
def test_an_option_outside_its_bounds_is_refused(entry):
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
    spec = hy.HydrographyData(sources=[{"source": "osm"}]).sources[0]
    assert spec.waterway_types == ["river", "stream"]


# -- a raster file as the network --------------------------------------------------------------------


def write_stream_raster(path: Path) -> None:
    import rasterio
    from rasterio.transform import from_origin

    # a 6x6 grid at 1 m: stream value 7 on the two central columns, no-data elsewhere
    values = np.full((6, 6), -32768.0, dtype="float32")
    values[:, 2:4] = 7.0
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=6,
        height=6,
        count=1,
        dtype="float32",
        crs="EPSG:2154",
        transform=from_origin(0.0, 6.0, 1.0, 1.0),
        nodata=-32768.0,
    ) as dst:
        dst.write(values, 1)


def test_a_raster_file_is_the_network_cut_to_the_mask(scratch):
    write_stream_raster(scratch / "streams.tif")
    request = Request(
        variable="hydrography", folder=scratch / "d", crs="EPSG:2154", mask=box(0, 0, 3, 6)
    )
    loaded = ask(scratch, hy.HydrographyFile(path="streams.tif"), request)
    assert loaded.features is None  # a pre-rasterized network has no linework
    raster = loaded.rasters[0]
    assert raster.shape == (6, 3)  # cut to the left half of the grid
    assert raster.transform == (1.0, 0.0, 0.0, 0.0, -1.0, 6.0)
    assert raster.crs == "EPSG:2154"
    assert np.isnan(raster.values[:, :2]).all()  # no-data outside the streams
    assert (raster.values[:, 2] == 7.0).all()  # the stream column survives the cut
    assert loaded.files == ((scratch / "streams.tif").resolve(),)


def test_a_folder_prefers_its_raster_over_its_vector(scratch):
    folder = scratch / "nets"
    folder.mkdir()
    write_stream_raster(folder / "a.tif")
    write_network(folder / "z.geojson")
    request = Request(
        variable="hydrography", folder=scratch / "d", crs="EPSG:2154", mask=box(0, 0, 3, 6)
    )
    loaded = ask(scratch, hy.HydrographyFile(path="nets"), request)
    assert loaded.features is None and loaded.rasters[0].shape == (6, 3)


def test_a_raster_without_a_crs_is_refused(scratch):
    import rasterio
    from rasterio.transform import from_origin

    with rasterio.open(
        scratch / "nocrs.tif",
        "w",
        driver="GTiff",
        width=2,
        height=2,
        count=1,
        dtype="float32",
        transform=from_origin(0.0, 2.0, 1.0, 1.0),
    ) as dst:
        dst.write(np.ones((2, 2), dtype="float32"), 1)
    request = Request(variable="hydrography", folder=scratch / "d", crs="EPSG:2154", mask=MASK)
    with pytest.raises(DataError, match="no CRS") as error:
        ask(scratch, hy.HydrographyFile(path="nocrs.tif"), request)
    assert error.value.code == "E201"


# -- a raster as the mask ----------------------------------------------------------------------------


def test_a_raster_mask_with_no_valid_cell_is_refused(scratch):
    import rasterio
    from rasterio.transform import from_origin

    path = scratch / "empty.tif"
    with rasterio.open(
        path, "w", driver="GTiff", width=4, height=4, count=1, dtype="uint8",
        crs="EPSG:2154", transform=from_origin(0.0, 4.0, 1.0, 1.0), nodata=0,
    ) as dst:  # fmt: skip
        dst.write(np.zeros((4, 4), dtype="uint8"), 1)
    with pytest.raises(DataError, match="no valid cell") as error:
        read_mask(path)
    assert error.value.code == "E201"


def test_a_mask_of_an_unsupported_format_is_refused(scratch):
    (scratch / "m.txt").write_text("x")
    with pytest.raises(DataError, match="not a vector") as error:
        read_mask(scratch / "m.txt")
    assert error.value.code == "E201"


# -- the permanent reaches ----------------------------------------------------------------------------


def test_permanent_reaches_keeps_only_the_permanent_ones():
    frame = gpd.GeoDataFrame(
        {"permanence": ["permanent", "intermittent", "permanent"]},
        geometry=[
            LineString([(0, 0), (1, 0)]),
            LineString([(0, 1), (1, 1)]),
            LineString([(0, 2), (1, 2)]),
        ],
        crs="EPSG:2154",
    )
    got = hy.permanent_reaches(frame)
    assert len(got) == 2 and (got["permanence"] == hy.PERMANENT).all()
    # a network that does not say which reaches are permanent has no permanent part
    plain = gpd.GeoDataFrame(geometry=[LineString([(0, 0), (1, 0)])], crs="EPSG:2154")
    assert hy.permanent_reaches(plain) is None


# -- the EU-Hydro Strahler fallback ----------------------------------------------------------------------


def test_the_euhydro_layers_fall_back_on_any_layer_named_after_strahler():
    renamed = {
        "layers": [
            {"id": 0, "type": "Group Layer", "name": "Something_else"},
            {"id": 1, "type": "Feature Layer", "parentLayerId": -1, "name": "RN_Strahler_4"},
            {"id": 2, "type": "Feature Layer", "parentLayerId": -1, "name": "Coastal_lines"},
        ]
    }
    assert hy._euhydro_layers(renamed, "River_Net_lines") == [1]
    grouped = {
        "layers": [
            {"id": 0, "type": "Group Layer", "name": "River_Net_lines"},
            {"id": 1, "type": "Feature Layer", "parentLayerId": 0, "name": "a"},
            {"id": 2, "type": "Feature Layer", "parentLayerId": 0, "name": "b"},
        ]
    }
    assert hy._euhydro_layers(grouped, "River_Net_lines") == [1, 2]


# -- the frozen refusal of a stale pinned network -----------------------------------------------------------


def test_a_stale_pinned_network_is_refused_in_frozen_mode(scratch):
    from hydromodpy.data import cache, lock

    project = scratch / "project"
    root = project / "data"
    box = (0.0, 0.0, 10.0, 10.0)
    folder = root / "hydrography"
    folder.mkdir(parents=True)
    gpkg = folder / f"hydrography_bdtopage_{cache.bbox_hash(box)}.gpkg"
    gpd.GeoDataFrame(
        {"gid": [1]}, geometry=[LineString([(1, 1), (2, 2)])], crs="EPSG:2154"
    ).to_file(gpkg)
    cache.record(
        root,
        gpkg,
        variable="hydrography",
        source="bdtopage",
        bbox=box,
        crs="EPSG:2154",
        fetch_metadata={"typename": hy.TOPAGE_LAYER},
    )
    pin = lock.lock_project(lock.lockfile_path(project), root)
    gpkg.write_bytes(b"changed after the pin")
    call = Call(**{**Call.local(project, data_root=root).__dict__, "lock": pin})
    request = Request(variable="hydrography", folder=folder, bbox=box, crs="EPSG:2154")
    with pytest.raises(DataError, match="SHA-256 mismatch") as error:
        hy.hydrography_bdtopage(hy.HydrographyBdtopage(), request, call)
    assert error.value.code == "E210"


@pytest.mark.parametrize("nodata", [np.nan, -9999.0, 0.0])
def test_a_raster_mask_is_the_hull_of_its_valid_cells(scratch, nodata):
    import rasterio
    from rasterio.transform import from_origin

    values = np.full((10, 10), nodata, dtype="float32")
    values[3:7, 3:7] = 1.0
    with rasterio.open(
        scratch / "mask.tif", "w", driver="GTiff", width=10, height=10, count=1,
        dtype="float32", crs="EPSG:2154", transform=from_origin(0.0, 100.0, 10.0, 10.0),
        nodata=nodata,
    ) as dst:  # fmt: skip
        dst.write(values, 1)
    shape, _ = read_mask(scratch / "mask.tif")
    assert shape.bounds == (30.0, 30.0, 70.0, 70.0)
