"""Refusals of `campaign/sites.py`, one input per row, with its error class, code and sentence."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest
from pydantic import ValidationError
from shapely.geometry import box

from hydromodpy.campaign.case import CaseFunction
from hydromodpy.campaign.sites import points_of, read, table, values_of, write
from hydromodpy.config.sites import DesignOptions, SitesOptions
from hydromodpy.errors import ConfigError


def _csv_with_coordinates(scratch) -> Path:
    path = scratch / "sites.csv"
    path.write_text("site,x,y\na,1.0,2.0\n", encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("build", "code", "part"),
    [
        (lambda s: read(s / "sites.txt"), "E101", "a sites table is a .csv"),
        (lambda s: read(_csv_with_coordinates(s)), "E101", "no CRS"),  # coordinates, no crs=
        (lambda s: table(pd.DataFrame({"name": ["a"]})), "E101", "needs a 'site' column"),
        (lambda s: table(pd.DataFrame({"site": ["a", "a"]})), "E101", "is on 2 rows"),
        (lambda s: table(pd.DataFrame({"site": ["a/b"]})), "E101", "not a folder name"),
        (lambda s: table(pd.DataFrame({"site": ["a"], "x": [1.0], "y": [2.0]})), "E101", "no CRS"),
        (lambda s: values_of({"site": "a", "model.Kk": 1}), "E101", "did you mean model.K"),
        (lambda s: values_of({"site": "a"}, bind={"site": "model.Kk"}), "E101", "did you mean"),
        (lambda s: values_of({"site": "a", "geometry": box(0, 0, 1, 1)}), "E101", "needs folder="),
        (lambda s: values_of({"site": "a", "outlet": "not a point"}), "E101", "not a point"),
        (
            lambda s: write(pd.DataFrame({"site": ["a"]}), s / "out.csv"),
            "E101",
            ".parquet or .gpkg",
        ),
        (
            lambda s: write(table(pd.DataFrame({"site": ["a"]})), s / "out.gpkg"),
            "E101",
            "holds geometries",
        ),
    ],
)
def test_a_sites_input_is_refused(scratch, build, code, part):
    with pytest.raises(ConfigError) as caught:
        build(scratch)
    assert caught.value.code == code
    assert part in str(caught.value)


def test_a_csv_without_coordinates_needs_no_crs(scratch):
    path = scratch / "sites.csv"
    pd.DataFrame({"site": ["a"], "model.K": ["1e-4 m/s"]}).to_csv(path, index=False)
    found = read(path)  # no coordinates, no CRS to name
    assert list(found.columns) == ["site", "model.K"]


def test_a_design_with_bounds_that_do_not_increase_is_refused():
    design = DesignOptions.model_validate(
        {"n": 4, "parameters": {"model.K": {"bounds": ["1e-3 m/s", "1e-6 m/s"]}}}
    )
    with pytest.raises(ConfigError) as caught:
        points_of(design)
    assert caught.value.code == "E101" and "bounds are not increasing" in str(caught.value)


def test_a_design_without_parameters_is_refused():
    design = DesignOptions.model_validate({"n": 4, "parameters": {}})
    with pytest.raises(ConfigError) as caught:
        points_of(design)
    assert caught.value.code == "E101" and "parameters is empty" in str(caught.value)


def test_a_memory_that_is_no_memory_is_refused():
    with pytest.raises(ValidationError, match='is no memory, write "8 GB"'):
        SitesOptions(table="sites.csv", memory_per_case="a lot")
    assert SitesOptions(table="sites.csv", memory_per_case="8 GB").memory_per_case == 8 * 2**30
    assert SitesOptions(table="sites.csv", memory_per_case=1024).memory_per_case == 1024.0


def test_cases_and_a_design_are_two_ways_to_write_the_cases():
    with pytest.raises(ValidationError, match="cases and design say the same thing, keep one"):
        SitesOptions(table="sites.csv", cases={"low": {}}, design={"n": 2})


def test_a_case_function_written_inside_another_is_refused():
    with pytest.raises(ConfigError) as caught:
        CaseFunction.of(lambda site, call: None)
    assert caught.value.code == "E101" and "at the top of a script" in str(caught.value)


@pytest.mark.parametrize(
    ("bounds", "log", "says"),
    [((0, 1e-3), True, "above zero"), (("1 m/s", "bad"), False, "is not a number")],
)
def test_bounds_that_cannot_be_sampled(bounds, log, says):
    parameters = {"model.K": {"bounds": bounds, "log": log}}
    with pytest.raises(ConfigError, match=says):
        points_of(DesignOptions(n=2, parameters=parameters))


def test_a_site_without_a_name(scratch):
    path = scratch / "sites.csv"
    path.write_text("site,area\na,1\n,2\n")
    with pytest.raises(ConfigError, match="has no site name"):
        read(path)


@pytest.mark.parametrize("column", ["label", "run", "status", "error", "seconds", "catchment_area"])
def test_a_column_the_campaign_writes_over_is_refused(column):
    with pytest.raises(ConfigError, match=f"E101.*column '{column}', which the campaign writes"):
        table(pd.DataFrame({"site": ["a"], column: ["mine"]}))
