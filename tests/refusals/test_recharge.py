"""Refusals of [model] recharge and [model.evapotranspiration], one input per row."""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest
from pydantic import ValidationError

from hydromodpy.data.recharge import RechargeData
from hydromodpy.data.source import Record
from hydromodpy.errors import ConfigError, DataError
from hydromodpy.model import ModelOptions
from hydromodpy.model.recharge import RULES, TRAITS, recharge_rates
from hydromodpy.model.recharge_options import EtpOptions, RechargeOptions
from hydromodpy.time import axis

MONTHS = axis("2003-01-01", "2003-03-31", 1, "month", first_period_steady=True)


@pytest.mark.parametrize(
    ("body", "pattern"),
    [
        ({"steady_rate": "last"}, "steady_rate"),
        ({"steady_rate": "-1 mm/day", "negative": "refuse"}, "negative steady_rate"),
        ({"values": [1.0, float("nan")], "unit": "mm/day"}, "finite"),
        ({"values": [], "unit": "mm/day"}, "values"),
        ({"value": 1.0}, "write the unit"),
        ({"path": "r.csv"}, "write the unit"),
        ({"pieces": [{"start": "2001-01-01", "path": "r.csv"}]}, "write the unit"),
        ({"pieces": [{"start": "2001-01-01", "value": 1.0}]}, "write the unit"),
        ({"pieces": [{"start": "2001-01-01", "by_month": [1.0] * 12}]}, "write the unit"),
        (
            {
                "pieces": [
                    {
                        "start": "2001-01-01",
                        "by_season": {"winter": 1, "spring": 1, "summer": 1, "autumn": 1},
                    }
                ]
            },
            "write the unit",
        ),
        ({"unit": "mm/day"}, "remove it"),
        ({"value": 1.0, "unit": "m"}, "m"),
        ({"value": -1.0, "unit": "mm/day", "negative": "refuse"}, ">= 0"),
        ({"value": 1.0, "values": [1.0], "unit": "mm/day"}, "keep one"),
        ({"interpolation": "spline"}, "nearest"),
        ({"spread": "evenly"}, "distributed"),
        ({"idw": {"power": 1.0}}, 'interpolation = "idw"'),
        ({"factor": 2.0}, "Extra inputs are not permitted"),
    ],
)
def test_recharge_options_refuses(body, pattern):
    with pytest.raises(ValidationError, match=pattern):
        RechargeOptions.model_validate(body)


def test_a_recharge_beyond_any_rain_is_refused_under_the_limit_of_the_project():
    body = {"recharge": {"value": 2000.0, "unit": "mm/day"}}
    with pytest.raises(ValidationError, match="beyond any daily rainfall"):
        ModelOptions.model_validate(body)
    ModelOptions.model_validate(body | {"weather_limits": {"max_rain": 3000.0}})


@pytest.mark.parametrize(
    ("body", "pattern"),
    [
        ({"rate": {"value": -1.0, "unit": "mm/day"}}, ">= 0"),
        ({"rate": 1.0}, "write the unit"),
        ({"rate": {"pieces": [{"start": "2001-01-01", "path": "e.csv"}]}}, "write the unit"),
        ({"rate": {"value": 1.0, "unit": "kg"}}, "kg"),
        ({"surface_offset": -1.0}, "surface_offset"),
        ({"extinction_depth": 0.0}, "extinction_depth"),
    ],
)
def test_etp_options_refuses(body, pattern):
    with pytest.raises(ValidationError, match=pattern):
        EtpOptions.model_validate(body)


def test_a_list_of_rates_that_is_not_one_per_period_is_refused():
    options = RechargeOptions(values=[1.0, 2.0], unit="mm/day")
    with pytest.raises(ConfigError, match="2 values for 3 periods") as caught:
        recharge_rates(options, MONTHS, n=1)
    assert caught.value.code == "E101"


def _record(stamps, values) -> Record:
    return Record(
        stamps=np.array(stamps, dtype="datetime64[s]"),
        values=np.array(values),
        unit="mm/day",
        source="f",
    )


DAYS = ["2003-01-05", "2003-02-05", "2003-03-05"]


@pytest.mark.parametrize(
    ("options", "record", "exc_type", "code"),
    [
        (
            RechargeOptions(negative="refuse"),
            _record(DAYS, [-1.0, 2.0, 3.0]),
            ConfigError,
            "E101",
        ),
        (RechargeOptions(), _record(DAYS[1:], [1.0, 2.0]), DataError, "E206"),
        (RechargeOptions(), _record(DAYS, [2000.0, 2.0, 3.0]), DataError, "E209"),
    ],
)
def test_recharge_rates_refuses(options, record, exc_type, code):
    with pytest.raises(exc_type) as caught:
        recharge_rates(options, MONTHS, n=1, record=record)
    assert caught.value.code == code


def _model(recharge=None, evapotranspiration=None, soil=None):
    return SimpleNamespace(recharge=recharge, evapotranspiration=evapotranspiration, soil=soil)


def _data(recharge=None, pet=None, closure=None, formula=None, factor=1.0):
    if formula is not None or factor != 1.0:
        recharge = SimpleNamespace(formula=formula, factor=factor)
    return SimpleNamespace(recharge=recharge, pet=pet, closure=closure)


RATE = RechargeOptions(value=1.0, unit="mm/day")
LOADED = SimpleNamespace(formula=None, factor=1.0)


@pytest.mark.parametrize(
    ("rule_name", "first", "second", "word"),
    [
        ("refuse_a_rate_written_twice", _model(RATE), _data(LOADED), "keep one"),
        ("refuse_a_rate_written_twice", _model(RATE), _data(), None),
        ("refuse_a_rate_written_twice", _model(RechargeOptions()), _data(LOADED), None),
        (
            "refuse_a_rate_written_twice",
            _model(evapotranspiration=EtpOptions(rate={"value": 1.0, "unit": "mm/day"})),
            _data(pet=object()),
            "[data.pet]",
        ),
        (
            "refuse_a_recharge_formula_the_run_cannot_take",
            _data(formula="turc"),
            SimpleNamespace(regime="transient"),
            "steady",
        ),
        (
            "refuse_a_recharge_formula_the_run_cannot_take",
            _data(formula="turc"),
            SimpleNamespace(regime="steady"),
            None,
        ),
        ("refuse_a_volume_closure_the_run_cannot_take", _model(), _data(), None),
        (
            "refuse_a_volume_closure_the_run_cannot_take",
            _model(soil=object()),
            _data(closure=object()),
            "[model.soil]",
        ),
        (
            "refuse_a_volume_closure_the_run_cannot_take",
            _model(),
            _data(closure=object(), factor=2.0),
            "factor",
        ),
        (
            "refuse_a_volume_closure_the_run_cannot_take",
            _model(),
            _data(closure=object(), formula="turc"),
            "formula",
        ),
    ],
)
def test_recharge_rules(rule_name, first, second, word):
    msg = RULES[rule_name][1](first, second)
    if word is None:
        assert msg is None
    else:
        assert msg is not None and word in msg


@pytest.mark.parametrize(
    ("engine", "table", "word"),
    [
        ("catchment", {"interpolation": "idw"}, "area"),
        ("catchment", {"interpolation": "area"}, None),
        ("regular", {"interpolation": "idw"}, None),
    ],
)
def test_a_point_method_under_a_lumped_mesh(engine, table, word):
    rule = RULES["refuse_a_point_method_under_a_lumped_mesh"][1]
    msg = rule(_model(RechargeOptions(**table)), SimpleNamespace(engine=engine))
    assert msg is None if word is None else word in msg


@pytest.mark.parametrize(
    ("body", "word"),
    [
        ({"factor": 0.8}, "none is loaded"),
        ({"scenario": {"repeat": 0}}, "none is loaded"),
        ({"factor": 1.0}, None),
        ({"factor": 0.8, "formula": "turc"}, None),
        ({"factor": 0.8, "sources": [{"source": "synthetic", "values": [1.0]}]}, None),
    ],
)
def test_a_correction_needs_a_record(body, word):
    rule = RULES["refuse_a_correction_without_a_record"][1]
    msg = rule(SimpleNamespace(recharge=RechargeData.model_validate(body)))
    assert msg is None if word is None else word in msg


def test_recharge_traits():
    assert TRAITS["recharge"][1](RechargeOptions()) is True
    assert TRAITS["recharge"][1](None) is False
    assert TRAITS["etp"][1](EtpOptions()) is True
    assert TRAITS["recharge"][0] == "model.recharge"
    assert TRAITS["etp"][0] == "model.evapotranspiration"


def test_a_steady_rate_alone_does_not_leave_the_transient_periods_dry():
    alone = RechargeOptions.model_validate({"steady_rate": "1 mm/day"})
    with pytest.raises(ConfigError, match="transient periods receive nothing"):
        recharge_rates(alone, MONTHS, 2)
    steady = axis("2003-01-01", "2003-01-31", 1, "month", first_period_steady=True)
    assert recharge_rates(alone, steady, 2).recharge[0, 0] == pytest.approx(1e-3 / 86400.0)
