"""Which rows of the parameters table a calibration found, from the keys it fitted."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from hydromodpy.model import ModelOptions
from hydromodpy.pipeline.record import parameters

VALUES = {"K": {"1": 1e-5, "sand": 1e-4}, "Sy": {"catchment": 0.05}}
MODEL = SimpleNamespace(params=VALUES, thickness=30.0)
OPTIONS = ModelOptions.model_validate(
    {"K": {"zones": "soil", "values": {"1": 1e-5, "sand": 1e-4}}, "Sy": 0.05, "thickness": 30.0}
)


@pytest.mark.parametrize(
    ("fitted", "found"),
    [
        ((), []),
        (["model.Sy"], ["Sy catchment"]),
        (["model.Sy.value"], ["Sy catchment"]),
        (["model.K.factor"], ["K 1", "K sand"]),
        (["model.K.values.sand"], ["K sand"]),
        (['model.K.values."1"', "model.thickness"], ["K 1", "thickness catchment"]),
        (["model.K.profile.decay", "model.drain.conductance"], []),
    ],
)
def test_a_row_is_calibrated_when_a_fitted_key_writes_its_value(fitted, found):
    table = parameters(MODEL, OPTIONS, fitted)
    rows = table[table["calibrated"]]
    assert list(rows["param_name"] + " " + rows["zone_id"]) == found
    assert set(rows["origin"]) <= {"calibrated"}
    assert set(table.loc[~table["calibrated"], "origin"]) <= {"declared"}
