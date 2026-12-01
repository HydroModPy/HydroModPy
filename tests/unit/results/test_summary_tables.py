"""The sites of a summary table are written in one CRS."""

from __future__ import annotations

import pandas as pd
import pytest

from hydromodpy.results.export.summary_tables import in_one_crs


def test_sites_in_several_crs_are_all_written_in_wgs84() -> None:
    by_site = pd.DataFrame(
        {
            "crs": ["EPSG:2154", "EPSG:4326", None],
            "x_outlet": [389285.9, -1.7, None],
            "y_outlet": [6816518.7, 48.1, None],
        }
    )

    out = in_one_crs(by_site)

    assert set(out["crs"]) == {"EPSG:4326"}
    assert out["x_outlet"][0] == pytest.approx(-1.2, abs=0.1)
    assert out["y_outlet"][0] == pytest.approx(48.2, abs=0.5)
    assert out["x_outlet"][1] == -1.7
    assert pd.isna(out["x_outlet"][2])


def _watershed_run(root, rel_dir: str, crs: str, x0: float) -> None:
    import geopandas as gpd
    from shapely.geometry import box

    from hydromodpy.core.io.geoparquet import write_geoparquet_atomic
    from hydromodpy.results.storage.contract import TABLES_DIRNAME

    tables = root / rel_dir / TABLES_DIRNAME
    tables.mkdir(parents=True)
    layer = gpd.GeoDataFrame(
        geometry=[
            box(x0, 6800000.0, x0 + 1000.0, 6801000.0),
            box(x0 + 1000.0, 6800000.0, x0 + 2000.0, 6801000.0),
        ],
        crs=crs,
    )
    write_geoparquet_atomic(layer, tables / "geographic_watershed.parquet")


def test_with_catchments_unions_the_watershed_layer_in_the_crs_of_the_frame(tmp_path) -> None:
    import geopandas as gpd

    from hydromodpy.results.export.summary_tables import CATCHMENT_COLUMN, with_catchments

    _watershed_run(tmp_path, "runs/a-base", "EPSG:2154", 350000.0)
    _watershed_run(tmp_path, "runs/c-base", "EPSG:2154", 360000.0)
    frame = pd.DataFrame(
        {
            "site": ["a", "b", "c", "d"],
            "rel_dir": ["runs/a-base", None, "runs/missing", float("nan")],
            "crs": ["EPSG:4326", "EPSG:4326", "EPSG:2154", None],
        }
    )

    out = with_catchments(tmp_path, frame)

    assert CATCHMENT_COLUMN not in frame.columns
    shapes = list(out[CATCHMENT_COLUMN])
    assert shapes[1] is None and shapes[2] is None and shapes[3] is None
    # The two squares are one polygon, moved to degrees.
    lon, lat = shapes[0].centroid.x, shapes[0].centroid.y
    assert -5.0 < lon < 0.0 and 47.0 < lat < 50.0
    assert gpd.GeoSeries([shapes[0]], crs="EPSG:4326").to_crs(2154).area.iloc[0] == pytest.approx(
        2e6, rel=0.05
    )


def test_with_catchments_keeps_the_crs_of_a_layer_without_a_frame_crs(tmp_path) -> None:
    from hydromodpy.results.export.summary_tables import CATCHMENT_COLUMN, with_catchments

    _watershed_run(tmp_path, "runs/a-base", "EPSG:2154", 350000.0)
    frame = pd.DataFrame({"site": ["a"], "rel_dir": ["runs/a-base"]})

    shape = with_catchments(tmp_path, frame)[CATCHMENT_COLUMN][0]

    assert shape.area == pytest.approx(2e6)


def test_with_catchments_returns_a_frame_without_rel_dir_unchanged(tmp_path) -> None:
    from hydromodpy.results.export.summary_tables import with_catchments

    frame = pd.DataFrame({"site": ["a"]})

    assert with_catchments(tmp_path, frame) is frame
