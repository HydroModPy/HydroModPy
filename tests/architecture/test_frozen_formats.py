"""A run or a project file of any published format still reads, with the names and units of today."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.runs.changes import changes
from hydromodpy.runs.folder import seal_problems
from hydromodpy.runs.run import open
from hydromodpy.store import FORMAT
from tests.frozen.make import HERE, names_of_today, names_written, seen

DOCUMENTS = {"series": "field"}  # a series is converted as a field is
RUNS = sorted(HERE.glob("format_*.zip"))


def test_no_name_goes_away_without_its_line_in_changes():
    today = names_of_today()
    moved = {(c.document, c.old) for c in changes().conversions}
    lost = [
        f"{kind} {name} [{unit}]"
        for (kind, name), unit in names_written().items()
        if today.get((kind, name)) != unit and (DOCUMENTS.get(kind, kind), name) not in moved
    ]
    assert not lost, (
        f"{len(lost)} names went away or changed unit: {lost[:10]}. Raise FORMAT and write one "
        "[[conversion]] per name in hydromodpy/changes.toml, or older runs do not read any more"
    )


def test_every_new_name_is_frozen():
    new = sorted(names_of_today().keys() - names_written().keys())
    assert not new, f"{new[:10]}: run `python -m tests.frozen.make` and commit names.tsv"


def test_the_format_of_today_has_its_frozen_run():
    assert HERE / f"format_{FORMAT}.zip" in RUNS


@pytest.mark.parametrize("archive", RUNS, ids=lambda p: p.stem)
def test_a_frozen_run_reads_exports_and_keeps_its_numbers(archive: Path, scratch: Path):
    with zipfile.ZipFile(archive) as files:
        files.extractall(scratch / "runs")
    run = open(next((scratch / "runs").iterdir()))
    assert seal_problems(run.path) == []
    expected = json.loads(archive.with_suffix(".json").read_text())
    found = seen(run)
    assert found["cells"] == expected["cells"]
    for name, numbers in expected["fields"].items():
        np.testing.assert_allclose(found["fields"][name], numbers, rtol=1e-12, err_msg=name)
    for series in ("recharge_m3_s", "discharge_m3_s"):
        np.testing.assert_allclose(found[series], expected[series], rtol=1e-12)
    assert run.export("discharge", file="q.csv")[0].is_file()
    assert run.export("water_table_depth", time="last")[0].is_file()
