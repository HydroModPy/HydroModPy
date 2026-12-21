"""Refusals of [flow.sinks_sources.recharge] and [.etp], one input per row."""

from __future__ import annotations

from types import SimpleNamespace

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
    ("body", "pattern"),
    [
        ({"enabled": True, "first_clim": "last"}, "first_clim"),
        ({"enabled": True, "values": [1.0, float("nan")]}, "finite"),
        ({"enabled": True, "values": {}}, "finite"),
        ({"enabled": True, "units": "m"}, "velocity"),
        ({"enabled": True, "values": [-1.0], "negative_to_evt": False}, "non-negative"),
        ({"enabled": True, "first_clim": -1.0, "negative_to_evt": False}, "negative_to_evt"),
        ({"enabled": True, "soil": {"ru": 100.0}, "values": 1.0}, "soil"),
        ({"enabled": True, "soil": {"ru": 100.0}, "scenario": {}}, "scenario"),
        ({"enabled": True, "soil": {"ru": 100.0}, "factor": 2.0}, "factor"),
        ({"enabled": True, "scenario": {"dry_years": [2000]}}, "together"),
        ({"enabled": True, "factor": 0.0}, "factor"),
        ({"enabled": True, "interpolation_method": "spline"}, "nearest"),
        ({"enabled": True, "unknown_key": 1}, "Extra inputs are not permitted"),
    ],
)
def test_recharge_options_refuses(body, pattern):
    with pytest.raises(ValidationError, match=pattern):
        RechargeOptions.model_validate(body)


@pytest.mark.parametrize(
    ("body", "pattern"),
    [
        ({"enabled": True, "values": [-1.0]}, "non-negative"),
        ({"enabled": True, "values": [1.0, float("inf")]}, "finite"),
        ({"enabled": True, "surface_offset": -1.0}, "surface_offset"),
        ({"enabled": True, "extinction_depth": 0.0}, "extinction_depth"),
        ({"enabled": True, "units": "kg"}, "velocity"),
    ],
)
def test_etp_options_refuses(body, pattern):
    with pytest.raises(ValidationError, match=pattern):
        EtpOptions.model_validate(body)


@pytest.mark.parametrize(
    ("options", "pattern"),
    [
        ({"enabled": True, "values": {0: 1.0, 2: 2.0}}, "misses period"),
        ({"enabled": True, "values": {0: 1.0, 1: 2.0, 2: 3.0, 3: 4.0}}, "outside"),
        ({"enabled": True, "values": [1.0, 2.0, 3.0, 4.0, 5.0]}, "5 rates for 3 periods"),
    ],
)
def test_values_shape_refuses_e101(options, pattern):
    with pytest.raises(ConfigError, match=pattern) as caught:
        recharge_rates(RechargeOptions(**options), MONTHS, n=1)
    assert caught.value.code == "E101"


@pytest.mark.parametrize(
    ("options", "record", "exc_type", "code"),
    [
        (
            RechargeOptions(enabled=True, negative_to_evt=False),
            Record(
                stamps=np.array(["2003-01-05", "2003-02-05", "2003-03-05"], dtype="datetime64[s]"),
                values=np.array([-1.0, 2.0, 3.0]),
                unit="mm/day",
                source="f",
            ),
            ConfigError,
            "E101",
        ),
        (
            RechargeOptions(enabled=True),
            Record(
                stamps=np.array(["2003-02-05", "2003-03-05"], dtype="datetime64[s]"),
                values=np.array([1.0, 2.0]),
                unit="mm/day",
                source="f",
            ),
            DataError,
            "E206",
        ),
        (
            RechargeOptions(enabled=True),
            Record(
                stamps=np.array(["2003-01-05", "2003-02-05", "2003-03-05"], dtype="datetime64[s]"),
                values=np.array([2000.0, 2.0, 3.0]),
                unit="mm/day",
                source="f",
            ),
            DataError,
            "E209",
        ),
        (RechargeOptions(enabled=True, soil={"ru": 150.0}), None, ConfigError, "E101"),
    ],
)
def test_recharge_rates_refuses(options, record, exc_type, code):
    with pytest.raises(exc_type) as caught:
        recharge_rates(options, MONTHS, n=1, record=record)
    assert caught.value.code == code


def _flow(recharge, regime="transient"):
    return SimpleNamespace(sinks_sources=SimpleNamespace(recharge=recharge), flow_regime=regime)


def _data(types=(), formula=None, volume_closure=None):
    return SimpleNamespace(
        types=list(types),
        recharge=SimpleNamespace(formula=formula),
        volume_closure=volume_closure,
    )


@pytest.mark.parametrize(
    ("rule_name", "flow_obj", "data_obj", "word"),
    [
        (
            "refuse_a_recharge_the_model_would_not_read",
            _flow(RechargeOptions(enabled=True, values=2000.0)),
            _data(),
            "beyond any daily rainfall",
        ),
        (
            "refuse_a_recharge_the_model_would_not_read",
            _flow(RechargeOptions(enabled=True, values=1.0, scenario={})),
            SimpleNamespace(types=[], recharge=None),
            "rewrites the loaded recharge",
        ),
        (
            "refuse_a_recharge_the_model_would_not_read",
            _flow(RechargeOptions(enabled=True, values=1.0)),
            _data(types=["recharge"]),
            "overwritten",
        ),
        (
            "refuse_a_recharge_the_model_would_not_read",
            _flow(RechargeOptions(enabled=True, values=1.0)),
            _data(),
            None,
        ),
        (
            "refuse_a_recharge_formula_the_run_cannot_take",
            _flow(RechargeOptions(enabled=True), "transient"),
            _data(formula="turc"),
            "steady",
        ),
        (
            "refuse_a_recharge_formula_the_run_cannot_take",
            _flow(RechargeOptions(enabled=True), "steady"),
            _data(formula="turc"),
            None,
        ),
        (
            "refuse_a_recharge_formula_the_run_cannot_take",
            _flow(RechargeOptions(enabled=True, soil={"ru": 100.0}), "steady"),
            _data(formula="turc"),
            "soil",
        ),
        (
            "refuse_a_recharge_formula_the_run_cannot_take",
            _flow(
                RechargeOptions(
                    enabled=True, scenario={"dry_years": [2000], "repeat": 1, "start": 2000}
                ),
                "steady",
            ),
            _data(formula="turc"),
            "scenario",
        ),
        (
            "refuse_a_volume_closure_the_run_cannot_take",
            _flow(RechargeOptions(enabled=True)),
            _data(),
            None,
        ),
        (
            "refuse_a_volume_closure_the_run_cannot_take",
            _flow(RechargeOptions(enabled=True, soil={"ru": 100.0})),
            _data(volume_closure=object()),
            "soil",
        ),
        (
            "refuse_a_volume_closure_the_run_cannot_take",
            _flow(RechargeOptions(enabled=True, factor=2.0)),
            _data(volume_closure=object()),
            "factor",
        ),
        (
            "refuse_a_volume_closure_the_run_cannot_take",
            _flow(RechargeOptions(enabled=True)),
            _data(formula="turc", volume_closure=object()),
            "formula",
        ),
    ],
)
def test_recharge_rules(rule_name, flow_obj, data_obj, word):
    msg = RULES[rule_name][1](flow_obj, data_obj)
    if word is None:
        assert msg is None
    else:
        assert msg is not None and word in msg


def test_recharge_traits():
    assert TRAITS["recharge"][1](RechargeOptions(enabled=True)) is True
    assert TRAITS["recharge"][1](RechargeOptions(enabled=False)) is False
    assert TRAITS["etp"][1](EtpOptions(enabled=True)) is True
    assert TRAITS["recharge"][0] == "flow.sinks_sources.recharge"
    assert TRAITS["etp"][0] == "flow.sinks_sources.etp"
