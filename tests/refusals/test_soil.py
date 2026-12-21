"""Refusals of the soil reservoir: one input per row, its error class and message start.

The options refusals raise `ValidationError` in the validator, which the loader turns into
`ConfigError` E101. The rules return their sentence, which `config.check.problems` turns
into E101; they are called here on stub sections, as the check does, in the order of
`RULES`.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from hydromodpy.model.soil import RULES, SoilOptions

# -- the options, one row per refusal ----------------------------------------------------------

OPTION_ROWS = [
    pytest.param({"ru": 150, "method": "gr4j"}, "is not a soil method", id="unknown_method"),
    pytest.param(
        {"ru": 150, "method": "dingman", "alpha": 0.5},
        'alpha is read by method = "fao56" only',
        id="alpha_without_fao56",
    ),
    pytest.param({"ru": 150, "spinup": "cyclic"}, "spinup = 'cyclic'", id="bad_spinup"),
    pytest.param({"ru": "150"}, 'ru = "150" has no unit', id="bare_number_in_a_string"),
    pytest.param({"ru": 2000}, "Input should be less than or equal to 1000", id="ru_above_1000"),
    pytest.param(
        {"ru": 150, "impervious_fraction": 1.0}, "Input should be less than 1", id="fully_sealed"
    ),
    pytest.param(
        {"ru": 150, "snow": {"enabled": True, "melt_start": 6.0}},
        "is not above melt_start",
        id="melt_full_at_melt_start",
    ),
    pytest.param(
        {"ru": 150, "kc": {"low": 0.6, "high": 1.15, "months": [4, 3, 2, 1]}},
        "do not follow one season",
        id="months_out_of_season",
    ),
    pytest.param(
        {"ru": 150, "kc": {"low": 0.6, "high": 1.15, "months": [1, 1, 2, 3]}},
        "write four different months",
        id="repeated_month",
    ),
    pytest.param({"ru": 150, "bogus": 1}, "Extra inputs are not permitted", id="unknown_key"),
]


@pytest.mark.parametrize(("body", "start"), OPTION_ROWS)
def test_the_soil_section_refuses(body, start):
    with pytest.raises(ValidationError, match=start):
        SoilOptions.model_validate(body)


# -- the rules, one stub per row -----------------------------------------------------------------

SOIL = SoilOptions(ru=150.0, spinup="none")


def flow(soil=SOIL, enabled=True, lakes=None, sfr=None, regime="transient", steady=False):
    recharge = SimpleNamespace(enabled=enabled, soil=soil)
    sinks = SimpleNamespace(recharge=recharge, lakes=lakes or {}, sfr=sfr or {})
    return SimpleNamespace(sinks_sources=sinks, flow_regime=regime, first_period_steady=steady)


def data(types=("precipitation", "etp"), precipitation=("total",), etp_none=False, **sections):
    sources = [SimpleNamespace(components=list(c)) for c in precipitation]
    base = {
        name: None for name in ("soil_capacity", "impervious", "curve_number", "infiltration_ratio")
    }
    base.update(sections)
    etp = None if etp_none else SimpleNamespace(sources=[SimpleNamespace(components=None)])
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
        "[flow.sinks_sources.recharge.soil] computes the recharge from the precipitation and the ETP",
        id="loaded_recharge",
    ),
    pytest.param(
        "refuse_the_soil_forcing_a_file_doubles_or_leaves_out",
        (flow(), data(types=("precipitation", "etp", "runoff")), estimates()),
        "[data.runoff] loads a surface runoff",
        id="loaded_runoff",
    ),
    pytest.param(
        "refuse_the_soil_forcing_a_file_doubles_or_leaves_out",
        (flow(), data(), estimates()),
        None,
        id="nothing_doubled",
    ),
    pytest.param(
        "refuse_the_soil_forcing_a_file_doubles_or_leaves_out",
        (flow(), data(types=("precipitation", "etp", "recharge")), estimates(compare_loaded=True)),
        None,
        id="compare_loaded_sets_the_loaded_aside",
    ),
    pytest.param(
        "refuse_the_soil_forcing_a_file_doubles_or_leaves_out",
        (flow(), data(precipitation=()), estimates()),
        "[flow.sinks_sources.recharge.soil] fills the soil with daily precipitation",
        id="no_precipitation",
    ),
    pytest.param(
        "refuse_the_soil_forcing_a_file_doubles_or_leaves_out",
        (flow(), data(types=("precipitation",), etp_none=True), estimates()),
        "[flow.sinks_sources.recharge.soil] empties the soil with daily ETP",
        id="no_etp",
    ),
    pytest.param(
        "refuse_a_soil_recharge_that_cannot_reach_the_streams",
        (flow(enabled=False),),
        "[flow.sinks_sources.recharge.soil] computes a recharge and its table says enabled = false",
        id="recharge_off",
    ),
    pytest.param(
        "refuse_a_soil_recharge_that_cannot_reach_the_streams",
        (flow(lakes={"pond": {"enabled": True}}),),
        "[flow.sinks_sources.lakes] declares a lake with no stream network",
        id="lake_without_sfr",
    ),
    pytest.param(
        "refuse_a_soil_recharge_that_cannot_reach_the_streams",
        (flow(lakes={"pond": {"enabled": True}}, sfr={"main": {"route_drainage": False}}),),
        "[flow.sinks_sources.sfr.main] sets route_drainage = false with a lake",
        id="drainage_not_routed",
    ),
    pytest.param(
        "refuse_soil_precipitation_in_parts",
        (flow(), data(precipitation=(["liquid"],))),
        "[data.precipitation] loads components = ['liquid']",
        id="liquid_only",
    ),
    pytest.param(
        "refuse_a_soil_run_the_time_cannot_carry",
        (flow(), SimpleNamespace(time=None)),
        "[flow.sinks_sources.recharge.soil] runs day by day over [simulation.time]",
        id="no_window",
    ),
    pytest.param(
        "refuse_a_soil_run_the_time_cannot_carry",
        (flow(soil=SoilOptions(ru=150.0)), simulation(days=100)),
        'spinup = "first_year" repeats the first 52 weeks (364 days)',
        id="run_shorter_than_the_spinup_year",
    ),
    pytest.param(
        "refuse_a_soil_run_the_time_cannot_carry",
        (flow(steady=True), simulation()),
        "[flow.sinks_sources.recharge.soil] sends each day's recharge to the model, and flow.first_period_steady = true solves the first stress period",
        id="steady_first_period",
    ),
    pytest.param(
        "refuse_a_comparison_the_run_cannot_make",
        (flow(soil=None), data(), estimates(soil_methods="all")),
        "[recharge_estimates] soil_methods runs the soil laws with the soil of the run",
        id="laws_without_a_soil",
    ),
    pytest.param(
        "refuse_a_comparison_the_run_cannot_make",
        (flow(), data(), estimates(soil=SoilOptions(ru=150.0))),
        "[recharge_estimates.soil] and [flow.sinks_sources.recharge.soil] both give the soil of the laws",
        id="two_soils",
    ),
    pytest.param(
        "refuse_a_comparison_the_run_cannot_make",
        (flow(soil=None), data(), estimates(compare_loaded=True)),
        "[recharge_estimates] compare_loaded sets the loaded recharge aside from a soil run",
        id="compare_loaded_without_soil",
    ),
    pytest.param(
        "refuse_a_comparison_the_run_cannot_make",
        (flow(), data(types=("precipitation", "etp")), estimates(compare_loaded=True)),
        '[recharge_estimates] compare_loaded compares the loaded recharge, and "recharge" is not in data.types',
        id="compare_loaded_without_a_loaded_recharge",
    ),
    pytest.param(
        "refuse_a_soil_raster_without_the_soil",
        (flow(soil=None), data(soil_capacity=object())),
        "[data.soil_capacity] is read only by the soil reservoir",
        id="capacity_without_soil",
    ),
    pytest.param(
        "refuse_a_soil_value_its_map_replaces",
        (flow(soil=SoilOptions(ru=150.0, impervious_fraction=0.1)), data(impervious=object())),
        "[flow.sinks_sources.recharge.soil] writes impervious_fraction, and [data.impervious] gives it cell by cell",
        id="value_beside_its_map",
    ),
]


@pytest.mark.parametrize(("rule", "sections", "start"), RULE_ROWS)
def test_a_rule_refuses_its_row(rule, sections, start):
    sections_tuple, fn = RULES[rule]
    assert len(sections_tuple) == len(sections)
    found = fn(*sections)
    if start is None:
        assert found is None
    else:
        assert found.startswith(start)


def test_the_rules_run_in_the_order_of_the_brief():
    assert list(RULES) == [
        "refuse_the_soil_forcing_a_file_doubles_or_leaves_out",
        "refuse_a_soil_recharge_that_cannot_reach_the_streams",
        "refuse_soil_precipitation_in_parts",
        "refuse_a_soil_run_the_time_cannot_carry",
        "refuse_a_comparison_the_run_cannot_make",
        "refuse_a_soil_raster_without_the_soil",
        "refuse_a_soil_value_its_map_replaces",
    ]
