"""The examples and the starter project: offline listing, install, and the shortest keys.

`HMP_EXAMPLES_SOURCE` points at the checkout of this repository, so the listing and the
install read no network. The starter is loaded with `load`, and every key it writes is
checked against the options class: a table written where the class takes a bare value
is not the shortest form.
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import get_origin

import pytest

import hydromodpy
from hydromodpy.api import examples
from hydromodpy.config.load import load
from hydromodpy.errors import NotFoundError, StoreError
from hydromodpy.options import class_of, entry_annotation

CLONE = Path(hydromodpy.__file__).parent.parent


@pytest.fixture(autouse=True)
def checkout_source(monkeypatch):
    monkeypatch.setenv("HMP_EXAMPLES_SOURCE", str(CLONE))


def test_the_starter_loads(scratch):
    file = examples.starter(scratch)
    assert file == scratch / "project.toml"
    project = load(file)
    assert project.run.name == "demo"
    assert project.site.synthetic is not None
    assert project.model.recharge is not None


def test_the_starter_never_overwrites(scratch):
    examples.starter(scratch)
    with pytest.raises(StoreError, match="E804"):
        examples.starter(scratch)
    assert (scratch / "project.toml").read_text().startswith("# A project to start from")


def _shortest_problems(tables: dict, cls, path: tuple[str, ...] = ()) -> list[str]:
    """Every key written as a table where its class takes a bare value."""
    problems = []
    for key, value in tables.items():
        field = cls.model_fields.get(key)
        if field is None:
            continue
        annotation = field.annotation
        here = ".".join((*path, key))
        if isinstance(value, dict):
            sub = class_of(annotation, value)
            if get_origin(annotation) is dict:
                continue  # names chosen by the user, a table is its only form
            if sub is None:
                problems.append(here)  # the field takes a bare value, not a table
            elif sub.shorthand and list(value) == [sub.shorthand]:
                problems.append(here)  # the shorthand key written in full
            else:
                problems += _shortest_problems(value, sub, (*path, key))
        elif isinstance(value, list) and value and isinstance(value[0], dict):
            entry = entry_annotation(annotation, list)
            sub = class_of(entry, value[0]) if entry is not None else None
            if sub is not None:
                for item in value:
                    problems += _shortest_problems(item, sub, (*path, key))
    return problems


def test_every_key_of_the_starter_is_the_shortest_form():
    from hydromodpy.config.schema import project_class

    tables = tomllib.loads(examples.STARTER.read_text(encoding="utf-8"))
    assert _shortest_problems(tables, project_class()) == []


def test_examples_lists_the_projects_of_the_checkout():
    rows = examples.examples()
    names = [row["name"] for row in rows]
    assert len(names) >= 10
    assert names == sorted(names)
    assert all(row["title"] for row in rows)


def test_describe_one_example():
    row = examples.describe("00_quick_test_of_wide_hydromodpy_capabilities")
    assert "project.toml" in row["files"] and row["bytes"] > 0


def test_describe_an_unknown_example():
    with pytest.raises(NotFoundError, match="E002"):
        examples.describe("99_no_such_example")


def test_install_copies_an_example(scratch):
    target = examples.install("01_simplified_example_presented_in_the_paper", scratch)
    assert (target / "project.toml").is_file()
    assert (target / "README.md").is_file()


def test_the_copy_of_an_example_holds_the_shared_files_it_names(scratch):
    """The project reads `../../data` in the repository, and its own `data` once copied."""
    target = examples.install("04_streamflow_intermittence_in_transient", scratch)
    names = {path.name for path in (target / "data").rglob("*")}
    assert {"DEM_armorican_massif.tif", "runoff_custom_LOC.csv"} <= names
    assert not any("../../data" in f.read_text() for f in target.glob("*.[tp][oy]*"))
    project = load(target / "project.toml")
    paths = [one.path for one in project.data.dem.sources + project.data.runoff.sources]
    assert all((target / path).is_file() for path in paths)


def test_install_never_over_an_existing_folder(scratch):
    examples.install("01_simplified_example_presented_in_the_paper", scratch)
    with pytest.raises(StoreError, match="E804"):
        examples.install("01_simplified_example_presented_in_the_paper", scratch)


def test_install_an_unknown_example(scratch):
    with pytest.raises(NotFoundError, match="E002"):
        examples.install("99_no_such_example", scratch)


def test_the_default_source_is_the_archive_of_this_release(monkeypatch):
    monkeypatch.delenv("HMP_EXAMPLES_SOURCE")
    assert examples.source().endswith(f"/v{hydromodpy.__version__}.tar.gz")
