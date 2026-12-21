"""Refusals of [flow.sinks_sources.recharge] and [.etp], one input per row.

Section rows raise pydantic ValidationError with the v2 message (model/sinks_sources/recharge.py
and etp.py, forcing/validation.py, forcing/recharge_scenario.py). Build rows raise the target
error with its code when the Model is built (forcing/steady_periods.py, solver builders).
"""

from __future__ import annotations

import numpy as np
import pytest
from pydantic import ValidationError

from hydromodpy.data.source import Record
from hydromodpy.errors import ConfigError, DataError
from hydromodpy.model.recharge import (
    RULES,
    TRAITS,
    EtpOptions,
    RechargeOptions,
    recharge_rates,
)
from hydromodpy.time import axis

MONTHS = axis("2003-01-01", "2003-03-31", 1, "month", first_period_steady=True)


@pytest.mark.parametrize(
    ("body", "words"),
    [
        ({"enabled": True, "first_clim": "last"}, "first_clim must be 'mean', 'first'"),
        ({"enabled": True, "values": [1.0, float("nan")]}, "only finite numeric values"),
        ({"enabled": True, "values": {}}, "only finite numeric values"),
        ({"enabled": True, "units": "m"}, "a length unit, not velocity"),
        ({"enabled": True, "values": [-1.0], "negative_to_evt": False}, "must be non-negative"),
        (
            {"enabled": True, "first_clim": -1.0, "negative_to_evt": False},
            "is a negative rate, and negative_to_evt is false",
        ),
        ({"enabled": True, "soil": {"ru": 100.0}, "values": 1.0}, "is ignored when"),
        ({"enabled": True, "soil": {"ru": 100.0}, "scenario": {}}, "remove one of them"),
        ({"enabled": True, "soil": {"ru": 100.0}, "factor": 2.0}, "has no rate to multiply"),
        ({"enabled": True, "scenario": {"dry_years": [2000]}}, "go together"),
        ({"enabled": True, "factor": 0.0}, "factor"),
        ({"enabled": True, "interpolation_method": "spline"}, "Input should be 'nearest'"),
        ({"enabled": True, "unknown_key": 1}, "Extra inputs are not permitted"),
    ],
)
def test_the_recharge_section_refuses(body, words):
    with pytest.raises(ValidationError, match=words):
        RechargeOptions.model_validate(body)


@pytest.mark.parametrize(
    ("body", "words"),
    [
        ({"enabled": True, "values": [-1.0]}, "must be non-negative"),
        ({"enabled": True, "values": [1.0, float("inf")]}, "only finite numeric values"),
        ({"enabled": True, "surface_offset": -1.0}, "surface_offset"),
        ({"enabled": True, "extinction_depth": 0.0}, "extinction_depth"),
        ({"enabled": True, "units": "kg"}, "velocity"),
    ],
)
def test_the_etp_section_refuses(body, words):
    with pytest.raises(ValidationError, match=words):
        EtpOptions.model_validate(body)


@pytest.mark.parametrize(
    ("options", "words"),
    [
        ({"enabled": True, "values": {0: 1.0, 2: 2.0}}, "gives no rate for period"),
        (
            {"enabled": True, "values": {0: 1.0, 1: 2.0, 2: 3.0, 3: 4.0}},
            "outside the 3 periods of this run",
        ),
        ({"enabled": True, "values": [1.0, 2.0, 3.0, 4.0, 5.0]}, "holds 5 rates for 3 periods"),
    ],
)
def test_the_values_table_refuses_at_build(options, words):
    with pytest.raises(ConfigError, match=words) as caught:
        recharge_rates(RechargeOptions(**options), MONTHS, n=1)
    assert caught.value.code == "E101"


def test_a_negative_record_is_refused_without_evt():
    rec = Record(
        stamps=np.array(["2003-01-05", "2003-02-05", "2003-03-05"], dtype="datetime64[s]"),
        values=np.array([-1.0, 2.0, 3.0]),
        unit="mm/day",
        source="f",
    )
    with pytest.raises(ConfigError, match="gives a negative rate") as caught:
        recharge_rates(
            RechargeOptions(enabled=True, negative_to_evt=False), MONTHS, n=1, record=rec
        )
    assert caught.value.code == "E101"


def test_a_record_that_does_not_cover_the_run_is_refused():
    rec = Record(
        stamps=np.array(["2003-02-05", "2003-03-05"], dtype="datetime64[s]"),
        values=np.array([1.0, 2.0]),
        unit="mm/day",
        source="f",
    )
    with pytest.raises(DataError, match="does not cover every period") as caught:
        recharge_rates(RechargeOptions(enabled=True), MONTHS, n=1, record=rec)
    assert caught.value.code == "E206"


def test_an_impossible_record_rate_is_refused():
    rec = Record(
        stamps=np.array(["2003-01-05", "2003-02-05", "2003-03-05"], dtype="datetime64[s]"),
        values=np.array([2000.0, 2.0, 3.0]),
        unit="mm/day",
        source="f",
    )
    with pytest.raises(DataError, match="beyond any daily rainfall") as caught:
        recharge_rates(RechargeOptions(enabled=True), MONTHS, n=1, record=rec)
    assert caught.value.code == "E209"


def test_the_soil_rates_come_as_cells():
    with pytest.raises(ConfigError, match="pass the soil rates as `cells`") as caught:
        recharge_rates(RechargeOptions(enabled=True, soil={"ru": 150.0}), MONTHS, n=1)
    assert caught.value.code == "E101"


class _Flow:
    def __init__(self, recharge, regime="transient"):
        self.sinks_sources = type("SS", (), {"recharge": recharge})()
        self.flow_regime = regime


class _Data:
    def __init__(self, types=(), formula=None, volume_closure=None):
        self.types = list(types)
        self.recharge = type("R", (), {"formula": formula})()
        self.volume_closure = volume_closure


def test_the_rules():
    rule = RULES["refuse_a_recharge_the_model_would_not_read"][1]
    msg = rule(_Flow(RechargeOptions(enabled=True, values=2000.0)), _Data())
    assert msg.startswith("flow.sinks_sources.recharge.values reaches")
    msg = rule(_Flow(RechargeOptions(enabled=True, values=1.0)), _Data(types=["recharge"]))
    assert msg.startswith("flow.sinks_sources.recharge.values = 1.0 would be replaced")
    assert rule(_Flow(RechargeOptions(enabled=True, values=1.0)), _Data()) is None

    rule = RULES["refuse_a_recharge_formula_the_run_cannot_take"][1]
    msg = rule(_Flow(RechargeOptions(enabled=True), "transient"), _Data(formula="turc"))
    assert msg.startswith('[data.recharge] formula = "turc" gives one value a year')
    assert rule(_Flow(RechargeOptions(enabled=True), "steady"), _Data(formula="turc")) is None
    msg = rule(
        _Flow(RechargeOptions(enabled=True, soil={"ru": 100.0}), "steady"), _Data(formula="turc")
    )
    assert "both give the recharge" in msg
    msg = rule(
        _Flow(
            RechargeOptions(
                enabled=True, scenario={"dry_years": [2000], "repeat": 1, "start": 2000}
            ),
            "steady",
        ),
        _Data(formula="turc"),
    )
    assert "remove the scenario" in msg

    rule = RULES["refuse_a_volume_closure_the_run_cannot_take"][1]
    assert rule(_Flow(RechargeOptions(enabled=True)), _Data()) is None
    msg = rule(
        _Flow(RechargeOptions(enabled=True, soil={"ru": 100.0})),
        _Data(volume_closure={"factor": "gauge"}),
    )
    assert "already closes the budget through ru" in msg
    msg = rule(
        _Flow(RechargeOptions(enabled=True, factor=2.0)), _Data(volume_closure={"factor": "gauge"})
    )
    assert "both multiply the recharge" in msg
    msg = rule(
        _Flow(RechargeOptions(enabled=True)),
        _Data(formula="turc", volume_closure={"factor": "gauge"}),
    )
    assert "formula replaces it after the load" in msg


def test_the_traits():
    assert TRAITS["recharge"][1](RechargeOptions(enabled=True)) is True
    assert TRAITS["recharge"][1](RechargeOptions(enabled=False)) is False
    assert TRAITS["etp"][1](EtpOptions(enabled=True)) is True
    assert TRAITS["recharge"][0] == "flow.sinks_sources.recharge"
    assert TRAITS["etp"][0] == "flow.sinks_sources.etp"
