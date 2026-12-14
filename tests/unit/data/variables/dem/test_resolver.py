"""The DEM resolver seals the source with the state its row declares, and refuses a file without a CRS.

A DEM a provider serves is asked over the domain the catchment gives: the
rectangle, the polygon grown by its buffer, or a square around the outlet.
"""

from __future__ import annotations

from types import SimpleNamespace

import geopandas as gpd
import numpy as np
import pytest
from shapely.geometry import box

from hydromodpy.core.exceptions import ConfigError, DataContractViolation
from hydromodpy.data.variables.dem.resolver import (
    _download_extent,
    require_dem_crs,
    resolve_dem,
)
from tests._helpers.geotiffs import write_geotiff


def _cfg(path, *, state: str | None = None) -> dict:
    source = {"source": "file", "path": str(path)}
    if state is not None:
        source["state"] = state
    return {"data": {"dem": {"sources": [source]}}}


def test_a_file_source_reads_its_declared_state(tmp_path) -> None:
    dem = write_geotiff(tmp_path / "dem.tif", np.ones((4, 4)), cell=25.0, crs="EPSG:2154")

    record = resolve_dem(_cfg(dem, state="conditioned"))

    assert record.state == "conditioned"
    assert record.origin == "file"


def test_a_file_source_defaults_to_raw_when_it_says_none(tmp_path) -> None:
    dem = write_geotiff(tmp_path / "dem.tif", np.ones((4, 4)), cell=25.0, crs="EPSG:2154")

    assert resolve_dem(_cfg(dem)).state == "raw"


def test_no_source_resolves_to_none() -> None:
    assert resolve_dem({"data": {"dem": {"sources": []}}}) is None


def test_a_file_dem_without_a_crs_is_refused(tmp_path) -> None:
    path = write_geotiff(tmp_path / "regional.tif", np.ones((4, 4)), cell=25.0, crs=None)
    source = SimpleNamespace(source="file", path=path)
    cfg = SimpleNamespace(data=SimpleNamespace(dem=SimpleNamespace(sources=[source])))

    with pytest.raises(DataContractViolation, match=r"declares no CRS"):
        resolve_dem(cfg, data_dir=tmp_path)


def test_a_dem_rasterio_cannot_open_is_left_to_the_reading_step(tmp_path) -> None:
    (tmp_path / "points.xyz").write_text("0 0 1\n")
    (tmp_path / "broken.tif").write_bytes(b"not a tiff")

    assert require_dem_crs(tmp_path / "points.xyz") is None
    assert require_dem_crs(tmp_path / "broken.tif") is None
    assert require_dem_crs(tmp_path / "absent.tif") is None


def _geo(catchment: dict, crs: str | None = "EPSG:2154") -> dict:
    return {"geographic": {"crs_project": crs, "catchment": catchment}}


def test_a_rectangle_is_asked_with_its_edge_margin() -> None:
    rect = {"kind": "bbox", "xmin": 1000.0, "ymin": 2000.0, "xmax": 3000.0, "ymax": 5000.0}
    extent = _download_extent(_geo(rect), source_kind="bdalti", source_cfg={})
    assert (extent.xmin, extent.ymin, extent.xmax, extent.ymax) == (500.0, 1500.0, 3500.0, 5500.0)
    assert extent.crs == "EPSG:2154"


def test_a_polygon_is_asked_over_its_box_grown_by_its_buffer(tmp_path) -> None:
    path = tmp_path / "contour.gpkg"
    gpd.GeoDataFrame(geometry=[box(0.0, 0.0, 1000.0, 2000.0)], crs="EPSG:2154").to_file(path)
    polygon = {"kind": "from_polyg_shp", "polyg_shp_path": str(path), "buff_area": "200 m"}
    extent = _download_extent(_geo(polygon), source_kind="bdalti", source_cfg={})
    # 200 m of buffer and 500 m of edge margin on each side.
    assert (extent.xmin, extent.ymin, extent.xmax, extent.ymax) == (-700.0, -700.0, 1700.0, 2700.0)


def test_a_polygon_in_another_crs_is_measured_in_the_project_crs(tmp_path) -> None:
    path = tmp_path / "contour.gpkg"
    frame = gpd.GeoDataFrame(geometry=[box(140000.0, 6845000.0, 142000.0, 6847000.0)], crs=2154)
    frame.to_crs(4326).to_file(path)
    polygon = {"kind": "from_polyg_shp", "polyg_shp_path": str(path), "buff_area": "100 m"}
    extent = _download_extent(_geo(polygon), source_kind="bdalti", source_cfg={})
    assert extent.crs == "EPSG:2154"
    assert extent.xmin == pytest.approx(139400.0, abs=1.0)
    assert extent.ymax == pytest.approx(6847600.0, abs=1.0)


def test_an_outlet_keeps_its_square_of_sixty_kilometres() -> None:
    outlet = {"kind": "from_outlet_coord", "x_outlet": 100000.0, "y_outlet": 6800000.0}
    extent = _download_extent(_geo(outlet, crs=None), source_kind="bdalti", source_cfg={})
    assert (extent.xmin, extent.ymax) == (70000.0, 6830000.0)
    assert extent.crs == "EPSG:2154"


def test_a_whole_dem_cannot_be_downloaded() -> None:
    with pytest.raises(ConfigError, match='rectangle \\(kind = "bbox"\\)'):
        _download_extent(_geo({"kind": "dem"}), source_kind="bdalti", source_cfg={})
