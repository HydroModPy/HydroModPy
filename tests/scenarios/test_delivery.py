"""A delivery that fails stops nothing else: the other exports and the figures are written, then
the run says which delivery failed."""

from __future__ import annotations

import pytest

from hydromodpy.errors import DataError
from hydromodpy.pipeline.run import run
from hydromodpy.runs.deliver import deliver
from tests.small_project import TEXT, small, small_file

EXPORTS = """
[[export]]
variable = "head"
time = "last"
file = "head.tif"
deliver_to = ["blocked"]

[[export]]
variable = "discharge"
deliver_to = ["~/outbox"]

[figures.draw]
series = { variable = "discharge" }
"""


def test_a_failed_delivery_is_reported_after_the_rest_is_written(scratch, monkeypatch):
    home = scratch / "home"
    monkeypatch.setenv("HOME", str(home))
    project = scratch / "project"
    small_file(project, TEXT + EXPORTS)
    (project / "blocked" / "head.tif").mkdir(parents=True)  # no file can take this name

    with pytest.raises(DataError, match="HMPY.E205.*head.tif"):
        run(small(project))

    done = project / "runs" / "small"
    assert (done / "manifest.json").is_file()
    assert list((done / "exports").glob("*discharge*"))
    assert list((done / "figures").glob("*.png"))
    assert list((home / "outbox").iterdir()), "a ~ in deliver_to is the home folder"
    assert not (project / "~").exists()


def test_deliver_to_a_folder_gives_the_address(scratch):
    file = scratch / "a.csv"
    file.write_text("1")
    assert deliver(file, scratch / "out") == [str(scratch / "out" / "a.csv")]
