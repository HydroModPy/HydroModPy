"""The water balance of a gauge fits the soil: every term, on one area, over gauged years."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from hydromodpy.calibration.targets import (
    BalanceTarget,
    Scene,
    prepare_balance,
    score_balance,
)
from hydromodpy.config.load import load, read_assignments
from hydromodpy.errors import CalibrationError
from hydromodpy.pipeline.calibrate import calibrate
from hydromodpy.pipeline.prepare import prepare
from tests.small_project import TEXT, write_record

STREAMS = """
[model.streams.main]
reaches = [
  { length = 100.0, width = 1.0, slope = 0.01, top = 19.0, cell = [5, 1], downstream = [2] },
  { length = 100.0, width = 1.0, slope = 0.01, top = 18.0, cell = [5, 0], upstream = [1] },
]
"""
CALIBRATION = """
[calibration]
max_trials = 30
[calibration.parameters.f]
key = "data.recharge.factor"
bounds = [0.2, 3.0]
[calibration.targets.gauge]
metric = "mean_gap"
"""
DAYS = pd.date_range("2001-01-01", "2001-12-31")
AREA = 1.0e6  # m2, the synthetic square


def balance_project(root: Path, recharge, runoff, gauge_mm, sections: str = ""):
    """A catchment whose gauge reads `gauge_mm` a day, with the loaded recharge and runoff."""
    root.mkdir(parents=True, exist_ok=True)
    head = TEXT.split("[model.recharge]")[0]
    records = {"recharge": recharge, "discharge": gauge_mm * 1.0e-3 * AREA / 86400.0}
    if runoff is not None:
        records["runoff"] = runoff
    sets = [
        write_record(root, kind, "m3/s" if kind == "discharge" else "mm/day", {"R": (50, 500, s)})
        for kind, s in records.items()
    ]
    (root / "project.toml").write_text(head + sections + CALIBRATION)
    return load(root / "project.toml", set=read_assignments(sets))


@pytest.mark.parametrize("sections", ["", STREAMS], ids=["free", "routed_in_streams"])
def test_the_balance_counts_the_land_runoff_whatever_routes_it(tmp_path, sections):
    day = pd.Series(1.0, DAYS)
    project = balance_project(tmp_path, day, 0.5 * day, 1.5 * day, sections)
    assert calibrate(project).values["f"] == pytest.approx(1.0, abs=0.05)


def test_a_steady_first_period_is_left_out_of_the_balance(tmp_path):
    wet_january = pd.Series(np.where(DAYS.month == 1, 10.0, 1.0), DAYS)
    project = balance_project(tmp_path, wet_january, None, wet_january)
    assert calibrate(project).values["f"] == pytest.approx(1.0, abs=0.05)


def test_a_year_is_gauged_by_its_days_and_not_by_its_periods(tmp_path):
    day = pd.Series(1.0, DAYS)
    three_days_a_month = day[DAYS.day <= 3]
    project = balance_project(tmp_path, day, None, three_days_a_month)
    with pytest.raises(CalibrationError, match="no calendar year"):
        calibrate(project)


def test_a_monthly_gauge_covers_its_year(tmp_path):
    day = pd.Series(1.0, DAYS)
    monthly = pd.Series(1.0, pd.date_range("2001-01-01", periods=12, freq="MS"))
    assert calibrate(balance_project(tmp_path, day, None, monthly)).values["f"] == pytest.approx(
        1.0, abs=0.05
    )


def test_a_lone_reading_gauges_one_day(tmp_path):
    """A file of one value is read as a constant, another source may answer a single reading."""
    day = pd.Series(1.0, pd.date_range("2001-01-01", "2002-12-31"))
    balance_project(tmp_path, day, None, day)
    sets = {"run.step": "1 year", "run.end": "2002-12-31"}
    records = [
        write_record(tmp_path, "recharge", "mm/day", {"R": (50, 500, day)}),
        write_record(tmp_path, "discharge", "m3/s", {"R": (50, 500, day)}),
    ]
    prepared = prepare(load(tmp_path / "project.toml", set=read_assignments(records) | sets))
    loaded = prepared.step.loaded
    record = loaded["discharge"].records[0]
    lone = dataclasses.replace(record, stamps=record.stamps[-1:], values=record.values[-1:])
    gauge = dataclasses.replace(loaded["discharge"], records=(lone,))
    scene = Scene(prepared.model, prepared.site, loaded | {"discharge": gauge})
    with pytest.raises(CalibrationError, match="no calendar year"):
        prepare_balance("gauge", BalanceTarget(metric="mean_gap"), scene)


def test_the_balance_is_taken_on_the_delineated_catchment(tmp_path):
    """A site delineated twice as large as the cells that drain gets twice the water."""
    day = pd.Series(1.0, DAYS)
    prepared = prepare(balance_project(tmp_path, day, None, day))
    site = dataclasses.replace(prepared.site, metadata=prepared.site.metadata | {"catch_area": 2.0})
    scene = Scene(prepared.model, site, prepared.step.loaded)
    ready = prepare_balance("gauge", BalanceTarget(metric="mean_gap"), scene)
    found = score_balance(ready, prepared.model, None)
    assert found.simulated[0] == pytest.approx(1.0e-3 / 86400.0 * 2.0e6)
