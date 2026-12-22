"""Refusals of an export request, one input per row, with its class, its code and a part of
the sentence. The first table is refused by `check` alone, before any run; the second one
needs the run of `tests.unit.run_folders`, and is refused by `export`.
"""

from __future__ import annotations

import pytest

from hydromodpy.errors import ConfigError, NotFoundError
from hydromodpy.runs.export import check, export
from tests.unit.run_folders import make_run

BEFORE_ANY_RUN = [
    ({"variable": "hed"}, ConfigError, "E101", "did you mean 'head'"),
    ({"variable": "head", "format": "json"}, ConfigError, "E101", "unknown format 'json'"),
    ({"variable": "head", "format": "rocrate"}, ConfigError, "E101", "publish"),
    ({"variable": "head", "file": "out.xyz"}, ConfigError, "E101", "no format writes a .xyz"),
    ({"variable": "budgets", "format": "geotiff"}, ConfigError, "E101", "not a table"),
    ({"variable": "head", "format": "csv"}, ConfigError, "E101", "not a field"),
    ({"variable": "mesh", "format": "netcdf"}, ConfigError, "E101", "holds"),
    ({"variable": ["head", "budgets"]}, ConfigError, "E101", "same kind"),
    (
        {"variable": "head", "space": "catchment", "statistic": "sum"},
        ConfigError,
        "E101",
        "not a total",
    ),
    ({"variable": "head", "statistic": "sum"}, ConfigError, "E101", "not a volume"),
    ({"variable": "concentration", "statistic": "sum"}, ConfigError, "E101", "not a volume"),
    (
        {"variable": "connection_flow", "space": "catchment"},
        ConfigError,
        "E101",
        "neither space nor time",
    ),
    ({"variable": "groundwater_level", "statistic": "sum"}, ConfigError, "E101", "not a volume"),
    (
        {"variable": "discharge", "deliver_to": ["ftp://bob:hunter2@localhost"]},
        ConfigError,
        "E108",
        "holds a password for localhost",
    ),
    ({"variable": "head", "statistic": "average"}, ConfigError, "E101", "statistic"),
    ({"variable": "head", "statistic": "p150"}, ConfigError, "E101", "quantile"),
    (
        {"variable": "head", "space": {"path": "nope.gpkg", "zone_id": "name"}},
        ConfigError,
        "E101",
        "no zone file",
    ),
    (
        {"variable": "head", "time": "2002-01-01", "period": ("2002-01-01", "2002-12-31")},
        ConfigError,
        "E101",
        "time and period",
    ),
    (
        {"variable": "discharge", "format": "csv", "crs": "EPSG:4326"},
        ConfigError,
        "E101",
        "does not reproject",
    ),
    (
        {"variable": "discharge", "format": "csv", "resolution": 10.0},
        ConfigError,
        "E101",
        "no pixel",
    ),
    ({"variable": "discharge", "format": "csv", "nodata": -1.0}, ConfigError, "E101", "nodata"),
    ({"variable": "water_table_altitude", "layer": 0}, ConfigError, "E101", "no layer"),
    ({"variable": "discharge", "space": "catchment"}, ConfigError, "E101", "no cells"),
    ({"variable": "budgets", "every": "month"}, ConfigError, "E101", "as it is"),
    (
        {"variable": "discharge", "deliver_to": ["https://example.org/"]},
        ConfigError,
        "E101",
        "deliver_to",
    ),
    ({"variable": "head", "what": 1}, ConfigError, "E101", "does not read"),
    (
        {"variable": ["discharge", "stage"], "file": "both.csv"},
        ConfigError,
        "E101",
        "one variable per file",
    ),
    ({"variable": "catchment", "time": "first"}, ConfigError, "E101", "drop time"),
    ({"variable": "catchment", "format": "csv"}, ConfigError, "E101", "not a layer"),
    (
        {"variable": "terrain/watershed_dem", "resolution": 5.0},
        ConfigError,
        "E101",
        "drop resolution",
    ),
    ({"variable": "terrain/slope"}, ConfigError, "E101", "terrain/watershed_dem"),
    ({"variable": "budgets", "solute": "nitrate"}, ConfigError, "E101", "no solute"),
    ({"variable": "discharge", "layer": 0}, ConfigError, "E101", "drop layer"),
    ({"variable": "mesh", "time": "first"}, ConfigError, "E101", "drop time"),
]


@pytest.mark.parametrize(("ask", "error", "code", "part"), BEFORE_ANY_RUN)
def test_a_request_is_refused_before_any_solve(ask, error, code, part):
    with pytest.raises(error) as caught:
        check(ask)
    assert caught.value.code == code
    assert str(caught.value).startswith(f"HMPY.{code}: ")
    assert part in str(caught.value)


WITH_A_RUN = [
    ({"variable": "head", "time": "1999-01-01"}, ConfigError, "E101", "outside the record"),
    (
        {"variable": "head", "period": ("1999-01-01", "1999-12-31")},
        ConfigError,
        "E101",
        "overlaps no period",
    ),
    ({"variable": "head", "layer": 5}, ConfigError, "E101", "out of range"),
    ({"variable": "concentration"}, NotFoundError, "E002", "did not compute"),
    (
        {"variable": "head", "folder": "../elsewhere"},
        ConfigError,
        "E101",
        "read from <run>/exports/",
    ),
    ({"variable": "head", "file": "/tmp/x.nc"}, ConfigError, "E101", "read from <run>/exports/"),
    (
        {"variable": "discharge", "format": "csv", "file": "x.tif"},
        ConfigError,
        "E101",
        "names a .tif file",
    ),
    (
        {"variable": "water_table_altitude", "format": "geotiff", "file": "one.tif"},
        ConfigError,
        "E101",
        "names one file",
    ),
    ({"variable": "mesh", "format": "msh"}, ConfigError, "E101", "triangulation"),
    ({"variable": "terrain/watershed_fill"}, ConfigError, "E101", "is: terrain/watershed_dem"),
    ({"variable": "stations", "time": "first"}, ConfigError, "E101", "has no dates"),
    ({"variable": "catchment_box"}, NotFoundError, "E002", "no table"),
    (
        {"variable": "head", "layer": 0, "format": "geotiff", "resolution": 0.001},
        ConfigError,
        "E101",
        "pixels",
    ),
]


@pytest.fixture
def run(tmp_path):
    return make_run(tmp_path)


@pytest.mark.parametrize(("ask", "error", "code", "part"), WITH_A_RUN)
def test_a_request_is_refused_by_export(run, ask, error, code, part):
    with pytest.raises(error) as caught:
        export(run, ask)
    assert caught.value.code == code
    assert part in str(caught.value)


def test_two_solutes_ask_which_one(tmp_path):
    run = make_run(tmp_path, solutes=("nitrate", "chloride"))
    with pytest.raises(NotFoundError, match="which solute.*chloride.*nitrate|nitrate.*chloride"):
        export(run, {"variable": "concentration", "layer": 0})


def test_nothing_is_written_when_the_request_is_refused(run):
    with pytest.raises(ConfigError):
        export(run, {"variable": "hed"})
    assert not (run.path / "exports").exists() or not any((run.path / "exports").iterdir())
