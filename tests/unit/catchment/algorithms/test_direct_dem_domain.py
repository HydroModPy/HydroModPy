"""A domain taken straight from the DEM: its valid pixels, its frame and a copy of it."""

from pathlib import Path

import geopandas as gpd
import numpy as np
import pytest
import rasterio

from hydromodpy.catchment.algorithms.direct_dem_domain import (
    build_direct_dem_domain,
    crop_dem_to_bbox,
)
from hydromodpy.catchment.algorithms.geographic_paths import build_geographic_paths
from tests._helpers.geotiffs import write_geotiff

NODATA = -9999.0


def _paths(tmp_path: Path):
    paths = build_geographic_paths(tmp_path / "run")
    Path(paths.geographic_path).mkdir(parents=True)
    return paths


def test_domain_footprint(tmp_path) -> None:
    values = np.full((5, 5), 10.0, dtype="float32")
    values[0, :] = NODATA
    values[:, 0] = np.nan
    dem = write_geotiff(tmp_path / "dem.tif", values, cell=100.0, nodata=NODATA)
    paths = _paths(tmp_path)
    products = build_direct_dem_domain(dem_path=dem, paths=paths, crs_project="EPSG:2154")
    # Four by four valid pixels of 100 m.
    assert products.domain_area_km2 == pytest.approx(0.16)
    watershed = gpd.read_file(products.watershed_shp)
    assert watershed.total_bounds.tolist() == [100.0, 0.0, 500.0, 400.0]
    buffered = gpd.read_file(products.watershed_buff_shp).geometry.iloc[0]
    assert buffered.equals(watershed.geometry.iloc[0])
    for frame in (products.watershed_box_shp, products.watershed_box_buff_shp):
        assert gpd.read_file(frame).total_bounds.tolist() == [0.0, 0.0, 500.0, 500.0]
    with rasterio.open(dem) as src, rasterio.open(products.watershed_box_buff_dem) as copy:
        assert copy.transform == src.transform
        assert copy.crs == src.crs
        np.testing.assert_array_equal(copy.read(1), src.read(1))


def test_no_valid_pixel_refused(tmp_path) -> None:
    dem = write_geotiff(tmp_path / "dem.tif", np.full((3, 3), NODATA), nodata=NODATA)
    with pytest.raises(ValueError, match="at least one valid cell"):
        build_direct_dem_domain(dem_path=dem, paths=_paths(tmp_path))


@pytest.mark.xfail(
    strict=True,
    reason="build_direct_dem_domain measures the footprint in the DEM CRS: on a DEM in "
    "degrees the domain area is in square degrees, not km2.",
)
def test_area_of_a_dem_in_degrees(tmp_path) -> None:
    # 0.01 x 0.01 degree pixels near Rennes, about 0.74 x 1.11 km each.
    ones = np.ones((4, 4), "float32")
    dem = write_geotiff(tmp_path / "dem.tif", ones, origin=(-1.7, 48.1), cell=0.01, crs="EPSG:4326")
    products = build_direct_dem_domain(
        dem_path=dem, paths=_paths(tmp_path), crs_project="EPSG:2154"
    )
    assert products.domain_area_km2 == pytest.approx(16 * 0.74 * 1.11, rel=0.05)


def test_a_rectangle_moves_out_to_the_pixel_edges(tmp_path) -> None:
    """The cut keeps whole pixels: each edge goes out to the nearest pixel edge."""
    values = np.arange(100, dtype="float32").reshape(10, 10)
    dem = write_geotiff(tmp_path / "dem.tif", values, cell=100.0)
    out = crop_dem_to_bbox(
        dem, (150.0, 220.0, 420.0, 700.0), tmp_path / "cut.tif", bbox_crs="EPSG:2154"
    )
    with rasterio.open(out) as cut:
        assert tuple(cut.bounds) == (100.0, 200.0, 500.0, 700.0)
        assert cut.res == (100.0, 100.0)
        # The north-west pixel of the cut is row 3, column 1 of the DEM.
        assert cut.read(1)[0, 0] == values[3, 1]


def test_a_rectangle_past_the_dem_is_refused(tmp_path) -> None:
    dem = write_geotiff(tmp_path / "dem.tif", np.ones((10, 10), dtype="float32"), cell=100.0)
    with pytest.raises(ValueError, match="reaches past the DEM dem.tif"):
        crop_dem_to_bbox(
            dem, (500.0, 500.0, 1200.0, 900.0), tmp_path / "cut.tif", bbox_crs="EPSG:2154"
        )


@pytest.mark.parametrize(
    ("box", "bounds"),
    [
        pytest.param((500.0, 500.0, 1200.0, 900.0), (500.0, 500.0, 1000.0, 900.0), id="cut back"),
        pytest.param((-50.0, -50.0, 1050.0, 1050.0), None, id="whole dem"),
    ],
)
def test_a_working_box_is_cut_back_to_the_dem(tmp_path, box, bounds) -> None:
    dem = write_geotiff(tmp_path / "dem.tif", np.ones((10, 10), dtype="float32"), cell=100.0)

    out = crop_dem_to_bbox(dem, box, tmp_path / "cut.tif", bbox_crs=None, within_dem=True)

    if bounds is None:
        assert out == str(dem)
        return
    with rasterio.open(out) as cut:
        assert tuple(cut.bounds) == bounds


def test_a_working_box_off_the_dem_is_refused(tmp_path) -> None:
    dem = write_geotiff(tmp_path / "dem.tif", np.ones((10, 10), dtype="float32"), cell=100.0)
    with pytest.raises(ValueError, match="reaches past the DEM"):
        crop_dem_to_bbox(
            dem,
            (2000.0, 2000.0, 3000.0, 3000.0),
            tmp_path / "cut.tif",
            bbox_crs=None,
            within_dem=True,
        )
