"""The label of a run: what it needs to be called calibrated or evaluated, and what is said beside."""

from __future__ import annotations

import dataclasses
import json
from datetime import date

import pandas as pd
import pytest

from hydromodpy.runs.changes import Defect
from hydromodpy.runs.label import label
from hydromodpy.runs.zarr_store import FolderStore
from tests.unit.run_folders import make_run

FIT = {
    "session": "cma_1",
    "status": "completed",
    "windows": [["2000-01-01", "2004-12-31"]],
    "cost": 0.2,
    "at_bounds": [],
}


def score(first: date, last: date) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "station_id": ["NANCON"],
            "variable": ["discharge"],
            "metric": ["nse"],
            "value": [0.8],
            "window_name": ["check"],
            "window_start": [first],
            "window_end": [last],
            "n_samples": [365],
        }
    )


def sealed_with(scratch, calibration=None, scores=None, checks=None):
    """The hand-made run, with the facts of a calibration, its scores and its checks."""
    run = make_run(scratch)
    path = run.path / "manifest.json"
    manifest = json.loads(path.read_text())
    if calibration is not None:
        manifest["facts"]["calibration"] = calibration
    path.write_text(json.dumps(manifest))
    store = FolderStore(run.path, run.run_id, n_cells=20, n_layers=3)
    if scores is not None:
        store.write_table("metrics", scores)
    if checks is not None:
        row = {"solver": "s", "name": "water_budget_percent_discrepancy", "unit": "%"}
        store.write_table("checks", pd.DataFrame([row | {"value": checks}]))
    return run


SEEN = score(date(2004, 6, 1), date(2006, 1, 1))
UNSEEN = score(date(2005, 1, 1), date(2006, 1, 1))

CASES = {
    "no calibration": (None, SEEN, None, "exploratory", "no calibration"),
    "a finished one": (FIT, None, None, "calibrated", "cma_1"),
    "scored on a shared day": (FIT, SEEN, None, "calibrated", "cma_1"),
    "scored on other days": (FIT, UNSEEN, None, "evaluated", "2005-01-01 to 2006-01-01"),
    "stopped by its budget": (FIT | {"status": "partial"}, UNSEEN, None, "exploratory", "partial"),
    "nothing scored": (FIT | {"windows": [], "cost": None}, None, None, "exploratory", "nothing"),
    "steady, scored by its cost": (FIT | {"windows": []}, None, None, "calibrated", "cma_1"),
    "a parameter at its bound": (FIT | {"at_bounds": ["K"]}, None, None, "calibrated", "K ended"),
    "a budget that does not close": (FIT, None, -4.2, "calibrated", "off by 4.2 %"),
    "a budget that closes": (FIT, None, 0.4, "calibrated", "calibration cma_1"),
}


@pytest.mark.parametrize("case", CASES)
def test_label(case, scratch):
    calibration, scores, checks, name, words = CASES[case]
    found = label(sealed_with(scratch, calibration, scores, checks))
    assert found.name == name
    assert words in found.reason
    assert ("off by" in found.reason) == (checks is not None and abs(checks) > 1)


def test_a_known_defect_takes_the_label_back(scratch):
    run = sealed_with(scratch, FIT)
    version = run.provenance()["hydromodpy"]["version"]

    def with_defect(variable: str):
        defect = Defect(version, version, (variable,), "recharge counted twice")
        return dataclasses.replace(run, changes=dataclasses.replace(run.changes, defects=(defect,)))

    declassed = label(with_defect("budget_recharge"))
    assert declassed.name == "exploratory"
    assert "recharge counted twice (budget_recharge)" in declassed.reason
    assert label(with_defect("budget_wells")).name == "calibrated"  # the run holds no such field


def test_a_run_that_never_completed_is_failed(scratch):
    run = make_run(scratch)
    (run.path / "manifest.json").unlink()
    path = run.path / "outcome.json"
    outcome = json.loads(path.read_text()) | {"status": "failed", "error": "HMPY.E401: diverged"}
    path.write_text(json.dumps(outcome))
    assert label(run).name == "failed"
    assert "HMPY.E401: diverged" in label(run).reason
