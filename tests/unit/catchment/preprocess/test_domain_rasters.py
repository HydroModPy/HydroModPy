"""The raster bundle of the watershed, cut on the grid of the DEM."""

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin
from shapely.geometry import box

from hydromodpy.catchment.algorithms.geographic_paths import build_geographic_paths
from hydromodpy.catchment.preprocess.domain_rasters import build_domain_rasters


def _write_tif(path: str | Path, values: np.ndarray, *, nodata: float | None = None) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=values.shape[0],
        width=values.shape[1],
        count=1,
        dtype=values.dtype,
        transform=from_origin(0.0, 100.0, 10.0, 10.0),
        crs="EPSG:2154",
        nodata=nodata,
    ) as dst:
        dst.write(values, 1)


def _shape(path: str | Path) -> tuple[int, int]:
    with rasterio.open(path) as src:
        return src.shape


def _crs(path: str | Path) -> str:
    with rasterio.open(path) as src:
        return src.crs.to_string()


def _polygon(path: str | Path, geometry) -> None:
    import geopandas as gpd

    Path(path).parent.mkdir(parents=True, exist_ok=True)
    gpd.GeoDataFrame({"id": [1]}, geometry=[geometry], crs="EPSG:2154").to_file(path)


def _cut(tmp_path: Path, *, box_buff, buffered, watershed):
    """Cut an 8 by 8 DEM of 10 m cells, origin (0, 100), by three polygons."""
    paths = build_geographic_paths(tmp_path / "out")
    dem = np.arange(64.0, dtype="float32").reshape(8, 8)
    dem[5, 5] = -9999.0
    _write_tif(tmp_path / "dem.tif", dem, nodata=-9999.0)
    fill = np.where(dem == -9999.0, -9999.0, dem.astype("float64") + 0.5)
    _write_tif(tmp_path / "fill.tif", fill, nodata=-9999.0)
    _write_tif(tmp_path / "direc.tif", np.full((8, 8), 4, "int16"), nodata=-32768)
    _polygon(paths.box_buff, box_buff)
    _polygon(tmp_path / "buffer.gpkg", buffered)
    _polygon(tmp_path / "watershed.gpkg", watershed)
    products = build_domain_rasters(
        dem_path=tmp_path / "dem.tif",
        correc_path=tmp_path / "fill.tif",
        direc_path=tmp_path / "direc.tif",
        watershed_shp=tmp_path / "watershed.gpkg",
        watershed_buff_shp=tmp_path / "buffer.gpkg",
        paths=paths,
        crs_project="EPSG:2154",
        backend=_contour_backend(),
    )
    return dem, products


def _read(path: str | Path) -> tuple[np.ndarray, object, float]:
    with rasterio.open(path) as src:
        return src.read(1), src.transform, src.nodata


def test_a_domain_inside_the_dem_keeps_the_cells_its_polygons_cover(tmp_path: Path) -> None:
    dem, products = _cut(
        tmp_path,
        box_buff=box(10.0, 20.0, 70.0, 90.0),
        buffered=box(10.0, 20.0, 70.0, 90.0),
        watershed=box(20.0, 30.0, 60.0, 80.0),
    )

    values, transform, nodata = _read(products.watershed_dem)
    assert values.shape == (7, 6)
    assert (transform.c, transform.f) == (10.0, 90.0)
    assert nodata == -9999.0
    assert np.array_equal(
        values[1:6, 1:5], np.where(dem[2:7, 2:6] == -9999.0, -9999.0, dem[2:7, 2:6])
    )
    assert np.all(values[0, :] == -9999.0)
    fill, transform, _ = _read(products.watershed_fill)
    assert fill.shape == (5, 4)
    assert (transform.c, transform.f) == (20.0, 80.0)
    assert fill[3, 3] == -9999.0
    assert fill[0, 0] == dem[2, 2] + 0.5
    for field in vars(products).values():
        assert _crs(field) == "EPSG:2154"


def test_a_box_past_the_dem_keeps_its_last_row_and_column(tmp_path: Path) -> None:
    dem, products = _cut(
        tmp_path,
        box_buff=box(-30.0, -30.0, 130.0, 130.0),
        buffered=box(-20.0, -20.0, 120.0, 120.0),
        watershed=box(30.0, 0.0, 80.0, 50.0),
    )

    for name in ("watershed_box_buff_dem", "watershed_buff_dem", "watershed_dem"):
        assert _shape(getattr(products, name)) == (8, 8)
    values, _, _ = _read(products.watershed_dem)
    assert values[7, 7] == dem[7, 7]
    direc, transform, _ = _read(products.watershed_direc)
    assert direc.shape == (3, 5)
    assert (transform.c, transform.f) == (30.0, 50.0)


def test_a_polygon_off_the_pixel_edges_stays_on_the_grid_of_the_dem(tmp_path: Path) -> None:
    dem, products = _cut(
        tmp_path,
        box_buff=box(13.0, 24.0, 67.0, 86.0),
        buffered=box(13.0, 24.0, 67.0, 86.0),
        watershed=box(23.0, 34.0, 57.0, 76.0),
    )

    for field in ("watershed_box_buff_dem", "watershed_dem", "watershed_fill", "watershed_direc"):
        _, transform, _ = _read(getattr(products, field))
        assert transform.c % 10.0 == 0.0
        assert transform.f % 10.0 == 0.0
    values, transform, _ = _read(products.watershed_dem)
    assert (transform.c, transform.f) == (10.0, 90.0)
    assert values.shape == (7, 6)
    assert values[1, 1] == dem[2, 2]


def test_a_polygon_outside_the_dem_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="holds no cell centre"):
        _cut(
            tmp_path,
            box_buff=box(200.0, 200.0, 300.0, 300.0),
            buffered=box(200.0, 200.0, 300.0, 300.0),
            watershed=box(210.0, 210.0, 290.0, 290.0),
        )


def _contour_backend() -> SimpleNamespace:
    """Only the outline is drawn by the backend when the domain is the DEM."""

    def lines_to_raster(vector: str, output: str, *, base: str) -> None:
        with rasterio.open(base) as src:
            _write_tif(output, np.zeros(src.shape, dtype="int16"))

    return SimpleNamespace(raster=SimpleNamespace(vector_lines_to_raster=lines_to_raster))


def test_a_domain_that_is_the_dem_keeps_every_valid_cell(tmp_path: Path) -> None:
    import geopandas as gpd
    from rasterio.features import shapes
    from shapely.geometry import shape
    from shapely.ops import unary_union

    paths = build_geographic_paths(tmp_path / "out")
    dem = np.arange(64.0, dtype="float32").reshape(8, 8)
    dem[3, 3] = np.nan
    dem[0, :] = np.nan
    for name, values in (
        ("dem", dem),
        ("fill", dem + 1.0),
        ("direc", np.full((8, 8), 4.0, "float32")),
    ):
        _write_tif(tmp_path / f"{name}.tif", values)
    valid = np.isfinite(dem)
    footprint = unary_union(
        [
            shape(geom)
            for geom, value in shapes(
                valid.astype("uint8"), mask=valid, transform=from_origin(0.0, 100.0, 10.0, 10.0)
            )
        ]
    )
    watershed = tmp_path / "watershed.gpkg"
    gpd.GeoDataFrame({"id": [1]}, geometry=[footprint], crs="EPSG:2154").to_file(watershed)

    products = build_domain_rasters(
        dem_path=tmp_path / "dem.tif",
        correc_path=tmp_path / "fill.tif",
        direc_path=tmp_path / "direc.tif",
        watershed_shp=watershed,
        watershed_buff_shp=watershed,
        paths=paths,
        crs_project="EPSG:2154",
        backend=_contour_backend(),
        domain_is_the_dem=True,
    )

    for field in vars(products).values():
        assert _shape(field) == (8, 8)
        assert _crs(field) == "EPSG:2154"
    with rasterio.open(products.watershed_dem) as src:
        cut, nodata = src.read(1), src.nodata
    assert nodata == -9999.0
    assert np.array_equal(cut[valid], dem[valid])
    assert np.all(cut[~valid] == -9999.0)
    with (
        rasterio.open(products.watershed_direc) as src,
        rasterio.open(products.watershed_box_buff_direc) as box,
    ):
        assert np.all(src.read(1)[~valid] == src.nodata)
        assert np.all(box.read(1) == 4.0)
