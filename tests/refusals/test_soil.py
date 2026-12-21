"""Refusals of the soil reservoir: one input per row for options and cross-section rules."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from hydromodpy.model.soil import RULES
from hydromodpy.model.soil_options import SoilOptions

OPTION_ROWS = [
    pytest.param({"ru": 150, "method": "gr4j"}, "method", id="unknown_method"),
    pytest.param({"ru": 150, "method": "dingman", "alpha": 0.5}, "alpha", id="alpha_without_fao56"),
    pytest.param({"ru": 150, "spinup": "cyclic"}, "spinup", id="bad_spinup"),
    pytest.param({"ru": "150"}, "has no unit", id="bare_number_in_string"),
    pytest.param({"ru": 2000}, "less than or equal to 1000", id="ru_above_1000"),
    pytest.param({"ru": 150, "impervious_fraction": 1.0}, "less than 1", id="fully_sealed"),
    pytest.param(
        {"ru": 150, "snow": {"enabled": True, "melt_start": 6.0}}, "melt_full", id="melt_order"
    ),
    pytest.param(
        {"ru": 150, "kc": {"low": 0.6, "high": 1.15, "months": [4, 3, 2, 1]}},
        "one season",
        id="months_out_of_season",
    ),
    pytest.param(
        {"ru": 150, "kc": {"low": 0.6, "high": 1.15, "months": [1, 1, 2, 3]}},
        "four distinct months",
        id="repeated_month",
    ),
    pytest.param({"ru": 150, "bogus": 1}, "Extra inputs are not permitted", id="unknown_key"),
]


@pytest.mark.parametrize(("body", "pattern"), OPTION_ROWS)
def test_soil_options_refuses(body, pattern):
    with pytest.raises(ValidationError, match=pattern):
        SoilOptions.model_validate(body)


SOIL = SoilOptions(ru=150.0, spinup="none")


def flow(soil=SOIL, enabled=True, lakes=None, sfr=None, regime="transient", steady=False):
    recharge = SimpleNamespace(enabled=enabled, soil=soil)
    sinks = SimpleNamespace(recharge=recharge, lakes=lakes or {}, sfr=sfr or {})
    return SimpleNamespace(sinks_sources=sinks, flow_regime=regime, first_period_steady=steady)


def data(
    types=("precipitation", "etp"),
    precipitation=("total",),
    etp_none=False,
    etp_formula=None,
    **sections,
):
    sources = [SimpleNamespace(components=list(c)) for c in precipitation]
    base = dict.fromkeys(("soil_capacity", "impervious", "curve_number", "infiltration_ratio"))
    base.update(sections)
    if etp_none:
        etp = None
    elif etp_formula is not None:
        etp = SimpleNamespace(sources=[], formula=etp_formula)
    else:
        etp = SimpleNamespace(sources=[SimpleNamespace(components=None)], formula=None)
    return SimpleNamespace(
        types=list(types),
        precipitation=SimpleNamespace(sources=sources),
        etp=etp,
        **base,
    )


def estimates(compare_loaded=False, soil_methods=(), soil=None):
    return SimpleNamespace(compare_loaded=compare_loaded, soil_methods=soil_methods, soil=soil)


def simulation(days=400):
    start = datetime(2015, 1, 1)
    return SimpleNamespace(
        time=SimpleNamespace(
            start_datetime=start,
            end_datetime=start + timedelta(days=days - 1),
            step_value=1,
            step_unit="day",
        )
    )


RULE_ROWS = [
    pytest.param(
        "refuse_the_soil_forcing_a_file_doubles_or_leaves_out",
        (flow(), data(types=("precipitation", "etp", "recharge")), estimates()),
        "recharge",
        id="loaded_recharge",
    ),
    pytest.param(
        "refuse_the_soil_forcing_a_file_doubles_or_leaves_out",
        (flow(), data(types=("precipitation", "etp", "runoff")), estimates()),
        "runoff",
        id="loaded_runoff",
    ),
    pytest.param(
        "refuse_the_soil_forcing_a_file_doubles_or_leaves_out",
        (flow(), data(), estimates()),
        None,
        id="valid_soil_forcing",
    ),
    pytest.param(
        "refuse_the_soil_forcing_a_file_doubles_or_leaves_out",
        (flow(), data(types=("precipitation", "etp", "recharge")), estimates(compare_loaded=True)),
        None,
        id="compare_loaded_allows_loaded_recharge",
    ),
    pytest.param(
        "refuse_the_soil_forcing_a_file_doubles_or_leaves_out",
        (flow(), data(precipitation=()), estimates()),
        "precipitation",
        id="missing_precipitation",
    ),
    pytest.param(
        "refuse_the_soil_forcing_a_file_doubles_or_leaves_out",
        (flow(), data(types=("precipitation",), etp_none=True), estimates()),
        "ETP",
        id="missing_etp",
    ),
    pytest.param(
        "refuse_the_soil_forcing_a_file_doubles_or_leaves_out",
        (flow(), data(types=("precipitation",), etp_formula="oudin"), estimates()),
        None,
        id="etp_computed_by_a_formula",
    ),
    pytest.param(
        "refuse_a_soil_recharge_that_cannot_reach_the_streams",
        (flow(enabled=False),),
        "enabled = false",
        id="recharge_disabled",
    ),
    pytest.param(
        "refuse_a_soil_recharge_that_cannot_reach_the_streams",
        (flow(lakes={"pond": SimpleNamespace(enabled=True)}),),
        "sfr",
        id="lake_without_sfr",
    ),
    pytest.param(
        "refuse_a_soil_recharge_that_cannot_reach_the_streams",
        (
            flow(
                lakes={"pond": SimpleNamespace(enabled=True)},
                sfr={"main": SimpleNamespace(enabled=True, route_drainage=False)},
            ),
        ),
        "route_drainage",
        id="drainage_not_routed",
    ),
    pytest.param(
        "refuse_soil_precipitation_in_parts",
        (flow(), data(precipitation=(["liquid"],))),
        '["total"]',
        id="liquid_only",
    ),
    pytest.param(
        "refuse_a_soil_run_the_time_cannot_carry",
        (flow(), SimpleNamespace(time=None)),
        "[simulation.time]",
        id="no_time_window",
    ),
    pytest.param(
        "refuse_a_soil_run_the_time_cannot_carry",
        (flow(soil=SoilOptions(ru=150.0)), simulation(days=100)),
        "spinup",
        id="shorter_than_spinup_year",
    ),
    pytest.param(
        "refuse_a_soil_run_the_time_cannot_carry",
        (flow(steady=True), simulation()),
        "first_period_steady",
        id="steady_first_period",
    ),
    pytest.param(
        "refuse_a_comparison_the_run_cannot_make",
        (flow(soil=None), data(), estimates(soil_methods="all")),
        "soil_methods",
        id="laws_without_soil",
    ),
    pytest.param(
        "refuse_a_comparison_the_run_cannot_make",
        (flow(), data(), estimates(soil=SoilOptions(ru=150.0))),
        "[recharge_estimates.soil]",
        id="two_soils",
    ),
    pytest.param(
        "refuse_a_comparison_the_run_cannot_make",
        (flow(soil=None), data(), estimates(compare_loaded=True)),
        "compare_loaded",
        id="compare_loaded_without_soil",
    ),
    pytest.param(
        "refuse_a_comparison_the_run_cannot_make",
        (flow(), data(types=("precipitation", "etp")), estimates(compare_loaded=True)),
        "recharge",
        id="compare_loaded_without_recharge",
    ),
    pytest.param(
        "refuse_a_soil_raster_without_the_soil",
        (flow(soil=None), data(soil_capacity=object())),
        "[data.soil_capacity]",
        id="capacity_without_soil",
    ),
    pytest.param(
        "refuse_a_soil_value_its_map_replaces",
        (flow(soil=SoilOptions(ru=150.0, impervious_fraction=0.1)), data(impervious=object())),
        "impervious_fraction",
        id="scalar_beside_map",
    ),
]


@pytest.mark.parametrize(("rule", "sections", "word"), RULE_ROWS)
def test_soil_rule(rule, sections, word):
    names, fn = RULES[rule]
    assert len(names) == len(sections)
    found = fn(*sections)
    if word is None:
        assert found is None
    else:
        assert found is not None and word in found


def test_soil_rules_order():
    assert list(RULES) == [
        "refuse_the_soil_forcing_a_file_doubles_or_leaves_out",
        "refuse_a_soil_recharge_that_cannot_reach_the_streams",
        "refuse_soil_precipitation_in_parts",
        "refuse_a_soil_run_the_time_cannot_carry",
        "refuse_a_comparison_the_run_cannot_make",
        "refuse_a_soil_raster_without_the_soil",
        "refuse_a_soil_value_its_map_replaces",
    ]
