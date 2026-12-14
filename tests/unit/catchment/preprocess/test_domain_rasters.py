"""The raster bundle of the watershed, through a backend that clips in memory."""

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin

from hydromodpy.catchment.algorithms.geographic_paths import build_geographic_paths
from hydromodpy.catchment.preprocess.domain_rasters import build_domain_rasters


def _write_tif(path: str | Path, values: np.ndarray) -> None:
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
    ) as dst:
        dst.write(values, 1)


def _shape(path: str | Path) -> tuple[int, int]:
    with rasterio.open(path) as src:
        return src.shape


def _crs(path: str | Path) -> str:
    with rasterio.open(path) as src:
        return src.crs.to_string()


def _memory_backend(widths: dict[str, int]) -> SimpleNamespace:
    """A polygon is a width here, and clipping keeps that many rows and columns."""

    def read_raster(path: str) -> np.ndarray:
        with rasterio.open(path) as src:
            return src.read(1)

    def clip(raster: np.ndarray, width: int, *, maintain_dimensions: bool) -> np.ndarray:
        return raster[:width, :width]

    return SimpleNamespace(
        raster=SimpleNamespace(
            read_raster=read_raster,
            read_vector=widths.__getitem__,
            clip_raster_to_polygon_raster=clip,
            modify_no_data_value_raster=lambda raster, new_value: raster,
            write_raster=lambda raster, path: _write_tif(path, raster),
            vector_lines_to_raster_vector=lambda vector, base_raster: np.zeros_like(base_raster),
        )
    )


def _build(tmp_path: Path, *, box: int, buffer: int, watershed: int):
    paths = build_geographic_paths(tmp_path / "out")
    regional = np.arange(64.0, dtype="float32").reshape(8, 8)
    for name in ("dem", "fill", "direc"):
        _write_tif(tmp_path / f"{name}.tif", regional)
    products = build_domain_rasters(
        dem_path=tmp_path / "dem.tif",
        correc_path=tmp_path / "fill.tif",
        direc_path=tmp_path / "direc.tif",
        watershed_shp="watershed.shp",
        watershed_buff_shp="buffer.shp",
        paths=paths,
        crs_project="EPSG:2154",
        backend=_memory_backend(
            {paths.box_buff: box, "buffer.shp": buffer, "watershed.shp": watershed}
        ),
    )
    return paths, products


def test_rasters_of_one_shape(tmp_path: Path) -> None:
    paths, products = _build(tmp_path, box=5, buffer=5, watershed=5)

    assert products.watershed_dem == paths.watershed_dem
    assert products.watershed_contour_tif == paths.watershed_contour_tif
    for field in vars(products).values():
        assert _shape(field) == (5, 5)
        assert _crs(field) == "EPSG:2154"


@pytest.mark.parametrize(
    ("clipped", "box"),
    [
        ("watershed_dem", "watershed_box_buff_dem"),
        ("watershed_buff_fill", "watershed_box_buff_fill"),
        ("watershed_direc", "watershed_box_buff_direc"),
    ],
)
def test_rasters_of_diverging_shapes(tmp_path: Path, clipped: str, box: str) -> None:
    paths, _ = _build(tmp_path, box=6, buffer=5, watershed=4)

    assert _shape(getattr(paths, clipped)) == (6, 6)
    with rasterio.open(getattr(paths, clipped)) as out, rasterio.open(getattr(paths, box)) as ref:
        assert np.array_equal(out.read(1), ref.read(1))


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
