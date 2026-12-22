"""A value a calibration found goes back into a project in the unit of its key."""

from __future__ import annotations

import pandas as pd
import pytest

from hydromodpy.call import Call
from hydromodpy.campaign.run import campaign_of
from hydromodpy.campaign.sites import table, values_of, with_calibrated
from hydromodpy.config.load import laid_over, load, project_of
from hydromodpy.pipeline.calibrate import calibrate
from hydromodpy.pipeline.trial import si_at
from tests.small_project import TEXT, small_file

RECHARGE = 'values = [1.0, 0.4, 0.9, 1.6, 0.2, 0.0, 0.1, 0.0, 0.5, 1.2, 1.4, 0.7]\nunit = "mm/day"'
CALIBRATION = """
[calibration]
max_trials = 3
[calibration.targets.level]
observed = [15.0]
variable = "head"
cell = [0, 5, 8]
when = "last"
metric = "rmse"
[calibration.parameters.K]
{parameter}
"""
CONDUCTIVITY = 'K = "1e-4 m/s"\n'
ZONED = (
    '[model.zones.halves]\nnames = ["west", "east"]\nx = ["50 %"]\n'
    '[model.K]\nzones = "halves"\nunit = "m/day"\nvalues = { west = 10.0, east = 5.0 }\n'
)
MM_PER_DAY = 'value = 0.8\nunit = "mm/day"\n'
RATE = ("model.recharge.value", '["0.1 mm/day", "3 mm/day"]')
FORMS = {
    "zone in the unit of its table": (CONDUCTIVITY, ZONED, "model.K.values.west", "[1, 100]"),
    "unit of the table": (RECHARGE, MM_PER_DAY, *RATE),
    "unit in the text": (RECHARGE, 'value = "0.8 mm/day"\n', *RATE),
}


@pytest.mark.parametrize("form", FORMS)
def test_a_calibrated_value_comes_back_the_same_through_the_sites_table(tmp_path, form):
    old, new, key, bounds = FORMS[form]
    if old == RECHARGE:
        text = TEXT.replace(old, new)
    else:
        text = TEXT.replace(old, "") + new
    text += CALIBRATION.format(parameter=f'key = "{key}"\nbounds = {bounds}')
    session = calibrate(load(small_file(tmp_path, text)))

    sites = table(pd.DataFrame({"site": ["site"]}))
    values = values_of(with_calibrated(sites, session.table()).iloc[0])
    again = load(tmp_path / "project.toml", set={key: values[key]})

    assert si_at(again, key) == pytest.approx(session.values["K"], rel=1e-9)


def test_the_points_of_a_design_are_written_in_the_unit_of_their_key(tmp_path):
    """A design draws in SI: 1e-8 m/s is 0.864 mm/day in a table that says mm/day."""
    file = small_file(tmp_path, TEXT.replace(RECHARGE, MM_PER_DAY))
    (tmp_path / "sites.csv").write_text("site\na\n")
    design = {"n": 1, "parameters": {"model.recharge.value": {"bounds": [1e-8, 1.0001e-8]}}}
    project = load(file, set={"sites": {"table": "sites.csv", "design": design}})

    job = campaign_of(project, Call.local(tmp_path)).jobs[0]
    case = project_of(laid_over(job.case.project, set=job.values))

    assert si_at(case, "model.recharge.value") == pytest.approx(1e-8, rel=1e-3)
