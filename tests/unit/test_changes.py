"""A run of an older format reads with the names, the units and the signs of today."""

from __future__ import annotations

import json
from dataclasses import replace

import numpy as np
import pytest

from hydromodpy.errors import StoreError
from hydromodpy.runs.changes import Changes, Conversion, Defect, changes, read_changes
from hydromodpy.runs.run import open as open_run
from hydromodpy.store import FORMAT
from tests.unit.run_folders import make_run

# The format after the next one. It renames the head twice, turns the recharge around and gives the
# budgets in litres, so each kind of change is read once.
LATER = Changes(
    format=FORMAT + 2,
    conversions=(
        Conversion(FORMAT + 1, "field", "head", "potential"),
        Conversion(FORMAT + 2, "field", "potential", "water_table_depth", factor=100.0),
        Conversion(FORMAT + 2, "field", "budget_recharge", "budget_well", factor=-1.0),
        Conversion(FORMAT + 1, "table", "timeseries", "mass_balance"),
        Conversion(FORMAT + 2, "column", "mass_balance.source", "mass_balance.quantity"),
        Conversion(FORMAT + 2, "column", "mass_balance.value", "mass_balance.total_in", 1000.0),
        Conversion(FORMAT + 2, "field", "saturated_fraction", None),
    ),
    defects=(Defect("1.0.0", "2.5.0", ("water_table_depth",), "it was 1 cm too high"),),
)


@pytest.mark.parametrize(
    ("document", "name", "written", "stored", "factor"),
    [
        ("field", "water_table_depth", FORMAT, "head", 100.0),  # two changes in a row
        ("field", "water_table_depth", FORMAT + 1, "potential", 100.0),
        ("field", "water_table_depth", FORMAT + 2, "water_table_depth", 1.0),
        ("field", "budget_well", FORMAT, "budget_recharge", -1.0),
        ("field", "cell_area", FORMAT, "cell_area", 1.0),
        ("table", "mass_balance", FORMAT, "timeseries", 1.0),
        ("table", "head", FORMAT, "head", 1.0),  # a table is not a field
    ],
)
def test_a_name_of_today_in_an_older_run(document, name, written, stored, factor):
    found = LATER.stored(document, name, written)
    assert (found.name, found.factor) == (stored, factor)


@pytest.mark.parametrize(
    ("old", "new"),
    [("head", "water_table_depth"), ("potential", "water_table_depth"), ("stage", "stage")],
)
def test_an_old_name_is_understood(old, new):
    assert LATER.current("field", old) == new


def test_an_older_run_reads_with_the_names_and_units_of_today(scratch):
    run = make_run(scratch)
    later = replace(run, changes=LATER)
    written = run.field("head").values
    with pytest.warns(UserWarning, match="1 cm too high"):
        found = later.field("water_table_depth")
    np.testing.assert_array_equal(found.values, 100.0 * written)
    np.testing.assert_array_equal(
        later.field("budget_well").values, -run.field("budget_recharge").values
    )
    table = later.table("mass_balance")
    assert set(table["quantity"]) == set(run.table("timeseries")["source"])
    np.testing.assert_allclose(table["total_in"], 1000.0 * run.table("timeseries")["value"])


def test_a_run_of_a_later_format_is_refused(scratch):
    run = make_run(scratch)
    for name in ("outcome.json", "manifest.json", "provenance.json"):
        file = run.path / name
        document = json.loads(file.read_text())
        document["version"] = str(FORMAT + 1)
        file.write_text(json.dumps(document))
    with pytest.raises(StoreError, match="E824.*install"):
        open_run(run.path)


def test_the_installed_changes_say_what_they_change():
    """Each entry of changes.toml is of a format this version writes, and leads somewhere."""
    installed = changes()
    assert installed.format == FORMAT
    for change in installed.conversions:
        assert 1 < change.format <= FORMAT, change
        assert change.new or change.note, f"{change.old} went away, a note says what to do"


def test_the_changes_file_reads(scratch):
    file = scratch / "changes.toml"
    file.write_text(
        '[[conversion]]\nformat = 2\ndocument = "field"\nold = "a"\nnew = "b"\nfactor = 2.0\n'
        '[[defect]]\nsince = "3.0.0"\nuntil = "3.0.2"\nvariables = ["b"]\nwhat = "wrong sign"\n'
    )
    read = read_changes(file)
    assert read.conversions == (Conversion(2, "field", "a", "b", 2.0),)
    assert read.defects_of("3.0.1", "b") and not read.defects_of("3.0.3")


def test_a_solute_whose_name_ends_another_is_found(scratch):
    run = make_run(scratch, solutes=("b", "a_b"))
    assert np.nanmax(run.field("concentration", solute="b").values) == 1.0
    assert np.nanmax(run.field("concentration", solute="a_b").values) == 2.0
