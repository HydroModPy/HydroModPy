"""A run asked by a server: a JSON document in, a bounded run under one folder, a progress out.

`job(document, folder)` writes the document as `<folder>/project.toml`, refuses the hostile
values before anything runs, and plays the project under a `Call.bounded` with no host.
`progress(folder)` reads the outcome of its last run.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

from hydromodpy.api.job import job, progress
from hydromodpy.config.schema import json_schema
from hydromodpy.errors import ConfigError, HmpError, NotFoundError
from tests.small_project import TEXT


def _jsonable(value):
    """A TOML value as JSON carries it: dates become their ISO text."""
    if isinstance(value, dict):
        return {key: _jsonable(inner) for key, inner in value.items()}
    if isinstance(value, list):
        return [_jsonable(inner) for inner in value]
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


DOCUMENT = _jsonable(tomllib.loads(TEXT))


def _undescribed(node: dict, path: str) -> list[str]:
    """The keys of a JSON schema that have neither a title nor a description."""
    out = []
    for key, value in node.get("properties", {}).items():
        if not {"title", "description", "$ref"} & set(value):
            out.append(f"{path}.{key}")
    return out


def test_the_schema_a_form_is_built_from_says_what_every_key_means():
    schema = json_schema()
    nodes = {"project": schema, **schema["$defs"]}
    assert [key for name, node in nodes.items() for key in _undescribed(node, name)] == []


def test_a_job_runs_under_its_folder(scratch):
    folder = scratch / "job"
    out = job(DOCUMENT, folder, hosts=(), seconds=600)
    assert out["status"] == "completed"
    assert out["run"].startswith(str(folder / "runs"))
    assert (folder / "project.toml").is_file()
    assert (folder / "runs" / "small" / "manifest.json").is_file()


def test_the_progress_reads_the_outcome_of_the_last_run(scratch):
    folder = scratch / "job"
    with pytest.raises(NotFoundError, match="E002"):
        progress(folder)
    run = job(DOCUMENT, folder, seconds=600)
    seen = progress(folder)
    assert (seen["run"], seen["run_id"]) == (run["run"], run["run_id"])
    assert seen["status"] == "completed" and seen["error"] is None


HOSTILE = [
    ("dotdot", {"data": {"dem": "../outside.tif"}}),
    ("absolute", {"data": {"dem": "/etc/passwd"}}),
    ("home", {"data": {"dem": "~/secret.tif"}}),
    ("nobody", {"data": {"dem": "~nobody_here/secret.tif"}}),
    ("null_character", {"data": {"dem": "a\0b.tif"}}),
    ("base", {"base": ["other.toml"]}),
    ("sites", {"sites": {"table": "sites.csv"}}),
    ("data_escape", {"data": {"dem": "data:../../secret.tif"}}),
    ("nan", {"model": {"K": float("nan")}}),
    ("infinite", {"model": {"Sy": float("inf")}}),
    ("long_text", {"run": {"name": "x" * 1_100_000}}),
]


@pytest.mark.parametrize(("case", "document"), HOSTILE, ids=[case for case, _ in HOSTILE])
def test_a_hostile_document_is_refused_before_anything_runs(scratch, case, document):
    folder = scratch / case
    with pytest.raises(ConfigError):
        job(document, folder, hosts=(), seconds=600)
    assert not (folder / "project.toml").exists()
    assert not (folder / "runs").exists()


def test_a_symlink_out_of_the_folder_is_refused(scratch):
    folder = scratch / "job"
    folder.mkdir()
    (folder / "link").symlink_to("/etc")
    with pytest.raises(ConfigError, match="E107"):
        job({"data": {"dem": "link/passwd"}}, folder, hosts=())
    assert not (folder / "runs").exists()


def test_a_value_the_schema_refuses_starts_no_run(scratch):
    for document in ({"run": {"name": {"nested": "table"}}}, {"solver": {"name": "os"}}):
        with pytest.raises(ConfigError, match="E101"):
            job({**DOCUMENT, **document}, scratch / "job")
    assert not (scratch / "job" / "runs").exists()


def test_a_host_the_server_did_not_name_is_refused(scratch):
    box = {"bbox": [350000, 6790000, 351000, 6791000], "crs": "EPSG:2154"}
    document = {**DOCUMENT, "site": box, "data": {"dem": "https://example.com/dem.tif"}}
    with pytest.raises(HmpError, match="E107"):
        job(document, scratch / "job")


def test_a_document_too_deep_is_refused(scratch):
    deep: dict = {}
    for _ in range(3000):
        deep = {"a": deep}
    with pytest.raises(ConfigError, match="no plain JSON"):
        job({"figures": deep}, scratch)
