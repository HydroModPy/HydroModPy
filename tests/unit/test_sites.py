"""The kernels of `campaign/sites.py`, one row per case: reading, writing, `values_of`, the design."""

from __future__ import annotations

import json
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
from shapely.geometry import Point, box

from hydromodpy.campaign import sites as sites_module
from hydromodpy.campaign.sites import (
    CAMPAIGN_COLUMNS,
    MISSING_COLUMN,
    points_of,
    read,
    table,
    values_of,
    with_calibrated,
    write,
)
from hydromodpy.config.sites import DesignOptions, DesignParameter, SitesOptions


def frame_of(rows: list[dict], geometry=None, crs="EPSG:2154") -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame(rows, geometry=geometry, crs=crs)


# -- read and table -----------------------------------------------------------------------------


def test_read_a_csv_builds_the_points_and_takes_the_crs(scratch):
    path = scratch / "sites.csv"
    pd.DataFrame({"site": ["a", "b"], "x": [1.0, 2.0], "y": [3.0, 4.0]}).to_csv(path, index=False)
    found = read(path, crs="EPSG:2154")
    assert isinstance(found, gpd.GeoDataFrame)
    assert found.crs == "EPSG:2154"
    assert found.geometry.iloc[0] == Point(1.0, 3.0)
    assert list(found.columns) == ["site", "geometry"]


def test_read_a_csv_with_outlet_columns_and_a_wkt_geometry(scratch):
    path = scratch / "sites.csv"
    pd.DataFrame(
        {"site": ["a"], "x_outlet": [5.0], "y_outlet": [6.0], "geometry": ["POINT (7 8)"]}
    ).to_csv(path, index=False)
    found = read(path, crs="EPSG:2154")
    assert found.geometry.iloc[0] == Point(7.0, 8.0)  # the WKT geometry wins over the pair
    assert values_of(found.iloc[0])["site.outlet"] == [7.0, 8.0]


def test_read_a_geopackage_and_a_geoparquet_round_trip(scratch):
    sites = frame_of([{"site": "a", "gauge": "GA"}], [Point(0, 0)])
    gpkg = scratch / "sites.gpkg"
    sites.to_file(gpkg, driver="GPKG")
    assert read(gpkg).geometry.iloc[0] == Point(0, 0)
    parquet = write(sites, scratch / "sites.parquet")
    back = read(parquet)
    assert isinstance(back, gpd.GeoDataFrame)
    assert back.crs == sites.crs and back.geometry.iloc[0] == Point(0, 0)
    assert back["gauge"].iloc[0] == "GA"


def test_table_takes_a_frame_made_in_python(scratch):
    sites = table(pd.DataFrame({"site": ["a"], "x": [1.0], "y": [2.0]}), crs="EPSG:2154")
    assert isinstance(sites, gpd.GeoDataFrame) and sites.crs == "EPSG:2154"
    plain = table(pd.DataFrame({"site": ["a"], "model.K": ["1e-4 m/s"]}))
    assert list(plain.columns) == ["site", "model.K"]  # no coordinates, no CRS needed


def test_write_puts_the_units_and_the_study_in_the_metadata(scratch):
    from hydromodpy.runs.zarr_store import Study

    sites = frame_of([{"site": "a", "area": 12.0}], [Point(0, 0)])
    path = write(
        sites, scratch / "out.parquet", study=Study(title="Many catchments", license="CC-BY")
    )
    import pyarrow.parquet as pq

    metadata = pq.read_schema(path).metadata
    assert metadata[b"hmp.schema"] == b"hydromodpy.sites.v1"
    assert metadata[b"hmp.unit.area"] == b"m2"
    assert metadata[b"hmp.study.title"] == b"Many catchments"
    assert metadata[b"hmp.study.license"] == b"CC-BY"
    gpkg = write(sites, scratch / "out.gpkg", study=Study(title="Many catchments"))
    info = __import__("pyogrio").read_info(gpkg, layer="site")
    assert info["layer_metadata"]["hmp.schema"] == "hydromodpy.sites.v1"
    assert json.loads(info["layer_metadata"]["hmp.units"])["area"] == "m2"


# -- values_of ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ({"site": "a"}, {"site.name": "a"}),
        ({"site": "a", "gauge": "GA"}, {"site.name": "a", "site.gauge": "GA"}),
        (
            {"site": "a", "outlet": "389285.9, 6816518.7"},
            {"site.name": "a", "site.outlet": [389285.9, 6816518.7]},
        ),
        ({"site": "a", "outlet": [1.0, 2.0]}, {"site.name": "a", "site.outlet": [1.0, 2.0]}),
        ({"site": "a", "outlet": Point(3.0, 4.0)}, {"site.name": "a", "site.outlet": [3.0, 4.0]}),
        (
            {"site": "a", "x_outlet": 5.0, "y_outlet": 6.0},
            {"site.name": "a", "site.outlet": [5.0, 6.0]},
        ),
        ({"site": "a", "model.K": "2e-4 m/s"}, {"site.name": "a", "model.K": "2e-4 m/s"}),
        (
            {"site": "a", "data.recharge.factor": 1.1},
            {"site.name": "a", "data.recharge.factor": 1.1},
        ),
        ({"site": "a", "gauge": None, "model.K": "", "area": np.nan}, {"site.name": "a"}),
        (
            {"site": "a", "geology": "granite"},
            {"site.name": "a"},
        ),  # a covariate is carried along, not set
    ],
)
def test_values_of_binds_the_columns(row, expected):
    assert values_of(row) == expected


def test_values_of_binds_a_polygon_geometry_to_a_file(scratch):
    polygon = box(0.0, 0.0, 10.0, 10.0)
    row = {"site": "a", "geometry": polygon}
    values = values_of(row, folder=scratch / "polys")
    path = Path(values["site.polygon"])
    assert path == scratch / "polys" / "a.gpkg" and path.is_file()
    assert gpd.read_file(path).geometry.iloc[0].equals(polygon)
    again = values_of(row, folder=scratch / "polys")
    assert (
        again == values
        and path.stat().st_mtime_ns == Path(again["site.polygon"]).stat().st_mtime_ns
    )


def test_values_of_honours_bind_to_rename_a_column():
    row = {"site": "a", "conductivity": "2e-4 m/s"}
    assert values_of(row, bind={"conductivity": "model.K"}) == {
        "site.name": "a",
        "model.K": "2e-4 m/s",
    }


def test_values_of_reads_the_geometry_column_of_a_row():
    sites = frame_of([{"site": "a"}], [Point(1.0, 2.0)])
    assert values_of(sites.iloc[0]) == {"site.name": "a", "site.outlet": [1.0, 2.0]}


# -- with_calibrated -------------------------------------------------------------------------------


def test_with_calibrated_puts_the_parameters_of_a_former_run_in_the_next_table():
    sites = frame_of([{"site": "a"}, {"site": "b"}], [Point(0, 0), Point(1, 1)])
    results = pd.DataFrame(
        {
            "site": ["a", "b"],
            "K": [1e-4, 2e-4],  # a bare [model] key becomes model.K
            "model.Sy": [0.1, 0.2],  # a dotted key is copied as it is
            "discharge_NSE": [0.9, 0.8],  # a score is not a parameter
        }
    )
    out = with_calibrated(sites, results)
    assert out["model.K"].tolist() == [1e-4, 2e-4]
    assert out["model.Sy"].tolist() == [0.1, 0.2]
    assert "discharge_NSE" not in out.columns
    assert values_of(out.iloc[1])["model.K"] == 2e-4


def test_the_results_of_a_campaign_carry_their_si_unit_into_the_next_table():
    sites = frame_of([{"site": "a"}], [Point(0, 0)])
    written = {name: ["x"] for name in (*CAMPAIGN_COLUMNS, MISSING_COLUMN)}
    results = pd.DataFrame({"site": ["a"], "model.K": [1e-4], "model.Sy": [0.1], **written})
    for out in (with_calibrated(sites, results), table(results)):
        assert out["model.K"].tolist() == [
            "0.0001 m/s"
        ]  # a table in m/day refuses it, not misreads
        assert out["model.Sy"].tolist() == [0.1]
        assert MISSING_COLUMN not in out.columns


# -- the options and the design ---------------------------------------------------------------------


def test_sites_options_read_the_shorthand_and_the_cases():
    options = SitesOptions.model_validate(
        {
            "table": "sites.gpkg",
            "include": ["a"],
            "bind": {"conductivity": "model.K"},
            "cases": {"low": {"base": ["base.toml"], "set": {"model.K": "1e-6 m/s"}}},
            "parallel": 4,
            "memory_per_case": "8 GB",
        }
    )
    assert options.table == Path("sites.gpkg")
    assert options.cases["low"].base == [Path("base.toml")]
    assert options.cases["low"].set == {"model.K": "1e-6 m/s"}
    assert SitesOptions.model_validate("sites.csv").table == Path("sites.csv")  # the shorthand


def test_points_of_draws_n_points_in_the_bounds(scratch):
    design = DesignOptions.model_validate(
        {
            "n": 8,
            "method": "lhs",
            "seed": 7,
            "parameters": {
                "model.K": {"bounds": ["1e-6 m/s", "1e-3 m/s"], "log": True},
                "model.Sy": {"bounds": [0.01, 0.3]},
            },
        }
    )
    points = points_of(design)
    assert len(points) == 8
    for point in points:
        assert 1e-6 <= point["model.K"] <= 1e-3
        assert 0.01 <= point["model.Sy"] <= 0.3
    assert points == points_of(design)  # the seed makes the draw reproducible
    other = points_of(design.model_copy(update={"seed": 8}))
    assert other != points
    logs = [point["model.K"] for point in points]
    assert min(logs) > 0 and max(logs) / min(logs) > 1  # the log design spreads the ratios


def test_points_of_refuses_bounds_that_do_not_increase():
    design = DesignOptions.model_validate(
        {"n": 4, "parameters": {"model.K": {"bounds": ["1e-3 m/s", "1e-6 m/s"]}}}
    )
    with pytest.raises(Exception) as caught:
        points_of(design)
    assert "bounds are not increasing" in str(caught.value)


def test_a_csv_of_a_project_reads_its_names_and_its_coordinates(scratch):
    path = scratch / "sites.csv"
    path.write_text("site,x,y\n001,350000,6789000\n")
    sites = read(path, project_crs="EPSG:2154")
    assert list(sites["site"]) == ["001"] and sites.crs.to_epsg() == 2154
    path.write_text("site,longitude,latitude\nrennes,-1.68,48.11\n")
    point = read(path, project_crs="EPSG:2154").geometry.iloc[0]
    assert (point.x, point.y) == pytest.approx((351500, 6789500), abs=5e3), "degrees are projected"
