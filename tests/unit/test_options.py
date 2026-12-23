"""What the options classes give the rest: the bounds in the JSON schema, the files they name."""

from __future__ import annotations

import tomllib
from datetime import date
from pathlib import Path

import jsonschema
import pandas as pd
import pytest
from pydantic import Field

from hydromodpy.config.schema import json_schema
from hydromodpy.options import Options
from hydromodpy.runs.formats import _short_names
from hydromodpy.runs.identity import files_named
from hydromodpy.solvers.modflow_nwt import particles as modpath
from hydromodpy.units import Length


class Bounded(Options):
    size: Length | None = Field(None, gt=0)
    share: float | None = Field(None, ge=0, le=1)
    count: int = Field(1, ge=1, lt=9)
    name: str = "a"


@pytest.mark.parametrize(
    ("key", "bounds"),
    [
        ("size", {"exclusiveMinimum": 0}),
        ("share", {"minimum": 0, "maximum": 1}),
        ("count", {"minimum": 1, "exclusiveMaximum": 9}),
        ("name", {}),
    ],
)
def test_the_json_schema_shows_the_bounds(key, bounds):
    written = Bounded.model_json_schema()["properties"][key]
    way = written.get("anyOf", [written])[0]
    assert {k: v for k, v in way.items() if "imum" in k} == bounds


def test_the_release_raster_is_an_input_of_the_run(scratch):
    (scratch / "release.tif").write_bytes(b"")
    named = modpath.Options(release="release.tif")
    assert files_named(named, scratch) == [scratch / "release.tif"]
    assert files_named(modpath.Options(release="domain"), Path(scratch)) == []


def test_the_columns_of_a_shapefile_are_short_and_unique():
    hours = [f"2001-01-{day:02d}T{hour:02d}:00:00" for day in (1, 2) for hour in range(0, 24, 2)]
    names = list(_short_names(pd.DataFrame(columns=["zone", *hours])).columns)
    assert len(set(names)) == len(names) == 25
    assert max(map(len, names)) == 10


EXAMPLES = sorted((Path(__file__).parents[2] / "examples" / "projects").glob("*/project.toml"))


def _json(value):
    if isinstance(value, dict):
        return {key: _json(v) for key, v in value.items()}
    if isinstance(value, list):
        return [_json(v) for v in value]
    return value.isoformat() if isinstance(value, date) else value


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda path: path.parent.name[:2])
def test_the_json_schema_accepts_every_example_as_it_is_written(path):
    check = jsonschema.Draft202012Validator(json_schema())
    written = _json(tomllib.loads(path.read_text(encoding="utf-8")))
    assert [error.json_path for error in check.iter_errors(written)] == []


@pytest.mark.parametrize(
    "wrong",
    [
        {"model": {"thickness": True}},
        {"model": {"thickness": -1.0}},
        {"model": {"K": {"valeu": 1e-5}}},
        {"run": {"name": 3}},
    ],
    ids=["a_flag_for_a_length", "a_negative_length", "an_unknown_key", "a_number_for_a_name"],
)
def test_the_json_schema_still_refuses_a_wrong_value(wrong):
    project = {"run": {"name": "a"}, "site": {"crs": "EPSG:2154"}, "model": {}} | wrong
    assert not jsonschema.Draft202012Validator(json_schema()).is_valid(project)
    right = {"run": {"name": "a"}, "site": {"crs": "EPSG:2154"}, "model": {"thickness": "30 m"}}
    assert jsonschema.Draft202012Validator(json_schema()).is_valid(right)
