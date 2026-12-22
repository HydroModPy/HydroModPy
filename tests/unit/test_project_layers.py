"""How the files of a project are laid over one another: base, overlays, `--set` and `unset`."""

from __future__ import annotations

import pytest

from hydromodpy.config.explain import explain
from hydromodpy.config.load import from_dict, load, read, read_assignments
from hydromodpy.errors import ConfigError

BASE = """
[model]
K = "1e-5 m/s"
Sy = 0.05

[data.runoff]
start = 2001-01-01

[data.dem]
sources = [{ source = "file", path = "dem.tif" }]

[[export]]
name = "maps"
fields = ["head"]

[[export]]
name = "series"
fields = ["water_table_depth"]
"""


def laid(folder, above: str, *assignments: str):
    """The document of a study file in a folder of its own, over the base of the folder above."""
    (folder / "common.toml").write_text(BASE)
    study = folder / "study"
    study.mkdir()
    (study / "project.toml").write_text('base = "../common.toml"\n' + above)
    return read(study / "project.toml", set=read_assignments(assignments))


@pytest.mark.parametrize(
    ("above", "assignments", "key", "expected"),
    [
        ("", (), "model.Sy", {"value": 0.05}),
        ("[model]\nSy = 0.1", (), "model.Sy", {"value": 0.1}),
        ("[model]\nSy = 0.1", ("model.Sy=0.2",), "model.Sy", {"value": 0.2}),
        # another way of the table drops the former one
        ('[model]\nK = { map = "k" }', (), "model.K", {"map": "k"}),
        # a text with its unit replaces the unit that was written for the other numbers
        ('[model.recharge]\nvalues = [1.0, 2.0]\nunit = "mm/day"',
         ("model.recharge='0.8 mm/day'",), "model.recharge", {"value": "0.8 mm/day"}),
        # a relative path is read from the folder of the file that writes it
        ("", (), "data.dem.sources", [{"source": "file", "path": "../dem.tif"}]),
        ('[data.dem]\nsources = [{ source = "file", path = "own.tif" }]', (), "data.dem.sources",
         [{"source": "file", "path": "own.tif"}]),
        # `unset` acts on the layers below, before the file is laid
        ('unset = ["data.runoff"]', (), "data", {"dem"}),
        ('unset = "data.runoff.start"\n[data.runoff]\nend = 2002-01-01', (), "data.runoff", {"end"}),
    ],
)  # fmt: skip
def test_the_value_of_a_key_once_laid(scratch, above, assignments, key, expected):
    value = laid(scratch, above, *assignments).values
    for part in key.split("."):
        value = value[part]
    assert (set(value) if isinstance(expected, set) else value) == expected


def test_a_named_entry_merges_by_name_and_is_taken_away_by_name(scratch):
    document = laid(
        scratch, 'unset = ["export.series"]\n[[export]]\nname = "maps"\nfields = ["seepage"]'
    )
    assert document.values["export"] == [{"name": "maps", "fields": ["seepage"]}]


def test_every_key_keeps_the_layer_that_wrote_it(scratch):
    origins = laid(scratch, "[model]\nSy = 0.1", "model.K=2e-5").origins
    assert origins["model", "Sy"] == "project.toml"
    assert origins["model", "K"] == "--set model.K"
    assert origins["data", "runoff", "start"] == "../common.toml"


@pytest.mark.parametrize("name", ["data.recharge", "nowhere.at.all", "export.other"])
def test_unset_refuses_a_key_no_file_below_writes(scratch, name):
    with pytest.raises(ConfigError, match=f"unset names {name}, which no file below writes"):
        laid(scratch, f'unset = ["{name}"]')


def test_a_value_over_a_map_with_its_unit(scratch):
    file = scratch / "project.toml"
    file.write_text('[model]\nK = { map = "k", unit = "m/day" }\n')
    assert read(file, set={"model.K": 1e-4}).values["model"]["K"] == {"value": 1e-4}


def test_a_word_is_no_path_of_the_folder_that_writes_it(scratch):
    (scratch / "shared").mkdir()
    base = scratch / "shared" / "base.toml"
    file = scratch / "project.toml"
    file.write_text('base = "shared/base.toml"\n')
    for word, read_as in (("seepage_clip", "seepage_clip"), ("cells.tif", "shared/cells.tif")):
        base.write_text(f'[transport.p]\nsolver = "modpath"\nrelease = "{word}"\n')
        assert read(file).values["transport"]["p"]["release"] == read_as


def test_tables_written_in_python_make_the_project_of_the_same_file(scratch):
    tables = {"site": {"name": "one"}, "model": {"K": "1e-5 m/s", "thickness": "20 m"}}
    path = scratch / "project.toml"
    path.write_text('[site]\nname = "one"\n[model]\nK = "1e-5 m/s"\nthickness = "20 m"\n')
    written, read = from_dict(tables, scratch), load(path)
    assert written.model_dump() == read.model_dump()
    assert written.root == read.root
    with pytest.raises(ConfigError, match="model.thicknes: no such key"):
        from_dict({"site": {"name": "one"}, "model": {"thicknes": "20 m"}}, scratch)


def test_a_default_that_depends_on_the_class_is_told_for_each(scratch):
    assert explain("solver.complexity")["default"] == "complex (modflow6), moderate (modflow_nwt)"
    path = scratch / "project.toml"
    path.write_text('[site]\nname = "one"\n[solver]\nname = "modflow_nwt"\n')
    assert explain("solver.complexity", load(path))["default"] == "moderate"


def test_a_project_keeps_its_tables_when_the_script_changes_its_own(scratch):
    tables = {"site": {"name": "one"}, "model": {"K": 1e-5}}
    project = from_dict(tables, scratch)
    tables["model"]["K"] = 1e-3
    assert project.document.values["model"]["K"] == 1e-5
