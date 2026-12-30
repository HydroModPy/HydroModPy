"""`hmp check` says what a calibration compares, and where its recharge comes from."""

from __future__ import annotations

import pytest

from hydromodpy.api.verbs import check
from tests.small_project import TEXT, small_file

DATA = """
[data]
discharge = { path = "gauges/q.csv", unit = "m3/s" }
hydrography = "bdtopage"
"""
SOIL = """
[model.soil]
capacity = "150 mm"
"""
WEATHER = 'precipitation = "sim2"\npet = "sim2"\n'
CALIBRATION = """
[calibration]
[calibration.parameters.K]
bounds = ["1e-6 m/s", "1e-3 m/s"]
[calibration.targets.balance]
metric = "mean_gap"
[calibration.targets.streams]
observed = "data.hydrography"
metric = "distance_gap"
[calibration.targets.level]
observed = [1.0]
variable = "head"
cell = [0, 5, 8]
metric = "rmse"
[calibration.targets.unused]
observed = "data.discharge"
metric = "nse"
"""
PHASE = """
[[calibration.phases]]
name = "all"
parameters = ["K"]
targets = ["balance", "streams", "level"]
"""
NO_RECHARGE = TEXT.partition("[model.recharge]")[0].replace("[run]", '[run]\nmode = "calibration"')
DAILY = NO_RECHARGE.replace('first_period = "steady"', 'first_period = "transient"').replace(
    "[model]", '[model]\ninitial = "steady"'
)
WRITTEN = TEXT.replace("[run]", '[run]\nmode = "calibration"')


def test_each_target_played_names_its_record(scratch):
    said = check(small_file(scratch, DAILY + SOIL + DATA + WEATHER + CALIBRATION + PHASE))
    assert said["targets"] == {
        "balance": "mean_gap of the mean recharge and runoff against the mean of data.discharge "
        "(q.csv), over the calendar years gauged at 90 %",
        "streams": "distance_gap of the simulated streams against data.hydrography (bdtopage)",
        "level": "rmse of the simulated head against the values written in the target",
    }


SOIL_SAID = "computed by model.soil from data.precipitation (sim2) and data.pet ({pet})"


@pytest.mark.parametrize(
    ("text", "recharge"),
    [
        (DAILY + SOIL + DATA + WEATHER, SOIL_SAID.format(pet="sim2")),
        (
            DAILY
            + SOIL
            + DATA
            + 'precipitation = "sim2"\npet = { formula = "oudin" }\ntemperature = "sim2"\n',
            SOIL_SAID.format(pet="formula oudin"),
        ),
        (WRITTEN + DATA, "written in model.recharge"),
        (
            NO_RECHARGE + DATA + 'recharge = "sim2"\nrunoff = "sim2"\n',
            "data.recharge (sim2) and data.runoff (sim2)",
        ),
    ],
    ids=["soil", "formula", "written", "loaded"],
)
def test_the_recharge_names_its_source(scratch, text, recharge):
    assert check(small_file(scratch, text + CALIBRATION + PHASE))["recharge"] == recharge


def test_a_phase_that_changes_a_source_is_heard(scratch):
    changed = PHASE + 'set = { "data.recharge" = { path = "r.csv", unit = "mm/day" } }\n'
    changed = PHASE.replace('"all"', '"first"') + changed
    text = NO_RECHARGE + DATA + 'recharge = "sim2"\n' + CALIBRATION + changed
    said = check(small_file(scratch, text))
    assert said["recharge"] == "data.recharge (sim2) or data.recharge (r.csv)"
