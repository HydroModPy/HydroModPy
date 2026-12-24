"""Refusals of the soil reservoir: one input per row for options and cross-section rules."""

from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from hydromodpy.data.rasters import MapEntry
from hydromodpy.model.soil import RULES
from hydromodpy.model.soil_options import SoilOptions


def table(**keys) -> dict:
    return {"capacity": "150 mm"} | keys


OPTION_ROWS = [
    pytest.param(table(method="gr4j"), "method", id="unknown_method"),
    pytest.param(table(method="dingman", alpha=0.5), "alpha", id="alpha_without_fao56"),
    pytest.param(table(spinup="cyclic"), "spinup", id="bad_spinup"),
    pytest.param({"capacity": "150"}, "write the unit", id="bare_number_in_string"),
    pytest.param({"capacity": 150}, "write the unit", id="bare_number"),
    pytest.param(table(transit_time=5), "write the unit", id="bare_duration"),
    pytest.param({"capacity": "2000 mm"}, "less than or equal to 1000", id="capacity_above_1000"),
    pytest.param({}, "capacity", id="no_capacity"),
    pytest.param({"capacity": {"value": "1 mm", "map": "ru"}}, "keep one", id="value_and_map"),
    pytest.param({"capacity": {"value": "1 mm", "mean": "1 mm"}}, "mean", id="mean_without_map"),
    pytest.param(table(impervious_fraction=1.0), "less than 1", id="fully_sealed"),
    pytest.param(table(snow={"melt_start": 6.0}), "melt_full", id="melt_order"),
    pytest.param(
        table(kc={"low": 0.6, "high": 1.15, "months": [4, 3, 2, 1]}),
        "one season",
        id="months_out_of_season",
    ),
    pytest.param(
        table(kc={"low": 0.6, "high": 1.15, "months": [1, 1, 2, 3]}),
        "four distinct months",
        id="repeated_month",
    ),
    pytest.param(table(bogus=1), "Extra inputs are not permitted", id="unknown_key"),
]


@pytest.mark.parametrize(("body", "pattern"), OPTION_ROWS)
def test_soil_options_refuses(body, pattern):
    with pytest.raises(ValidationError, match=pattern):
        SoilOptions.model_validate(body)


SOIL = SoilOptions(capacity="150 mm", spinup="none")
RATE = SimpleNamespace(has_series=True, model_fields_set=set())


def model(
    soil=SOIL, recharge=None, etp=None, estimates=None, lakes=None, streams=None
) -> SimpleNamespace:
    return SimpleNamespace(
        soil=soil,
        recharge=recharge,
        evapotranspiration=etp,
        recharge_estimates=estimates,
        lakes=lakes or {},
        streams=streams or {},
    )


def data(
    precipitation=("total",), pet_none=False, pet_formula=None, maps=(), **sections
) -> SimpleNamespace:
    sources = [SimpleNamespace(components=list(c)) for c in precipitation]
    empty = ("recharge", "runoff", "soil_capacity", "impervious", "curve_number")
    base = dict.fromkeys((*empty, "infiltration_ratio"))
    base.update(sections)
    if pet_none:
        pet = None
    elif pet_formula is not None:
        pet = SimpleNamespace(sources=[], formula=pet_formula)
    else:
        pet = SimpleNamespace(sources=[SimpleNamespace(components=None)], formula=None)
    precipitation = SimpleNamespace(sources=sources) if precipitation else None
    return SimpleNamespace(precipitation=precipitation, pet=pet, maps=dict.fromkeys(maps), **base)


def estimates(compare_loaded=False, soil_methods=(), soil=None) -> SimpleNamespace:
    return SimpleNamespace(compare_loaded=compare_loaded, soil_methods=soil_methods, soil=soil)


def run(days=400, start=date(2015, 1, 1), regime="transient", first="transient") -> SimpleNamespace:
    end = None if start is None else start + timedelta(days=days - 1)
    return SimpleNamespace(start=start, end=end, regime=regime, first_period=first)


FORCING = "refuse_the_soil_forcing_a_file_doubles_or_leaves_out"
STREAMS = "refuse_a_soil_recharge_that_cannot_reach_the_streams"
TIME = "refuse_a_soil_run_the_time_cannot_carry"
COMPARE = "refuse_a_comparison_the_run_cannot_make"
LAKES = {"pond": object()}
MAP = SoilOptions(capacity={"map": "ru"})

RULE_ROWS = [
    pytest.param(FORCING, (model(), data()), None, id="valid_soil_forcing"),
    pytest.param(FORCING, (model(soil=None, recharge=RATE), data()), None, id="no_soil"),
    pytest.param(FORCING, (model(recharge=RATE), data()), "sets a value", id="written_recharge"),
    pytest.param(
        FORCING,
        (model(recharge=SimpleNamespace(has_series=False, model_fields_set={"spread"})), data()),
        "spread",
        id="spread_of_a_record",
    ),
    pytest.param(
        FORCING,
        (model(etp=SimpleNamespace(rate=object())), data()),
        "sets rate",
        id="written_potential_rate",
    ),
    pytest.param(FORCING, (model(), data(recharge=object())), "recharge", id="loaded_recharge"),
    pytest.param(FORCING, (model(), data(runoff=object())), "runoff", id="loaded_runoff"),
    pytest.param(
        FORCING,
        (model(estimates=estimates(compare_loaded=True)), data(recharge=object())),
        None,
        id="compare_loaded_allows_loaded_recharge",
    ),
    pytest.param(
        FORCING, (model(), data(precipitation=())), "precipitation", id="missing_precipitation"
    ),
    pytest.param(FORCING, (model(), data(pet_none=True)), "[data.pet]", id="missing_pet"),
    pytest.param(FORCING, (model(), data(pet_formula="oudin")), None, id="pet_by_a_formula"),
    pytest.param(
        FORCING, (model(soil=MAP), data()), "[data.maps.ru]", id="capacity_map_not_declared"
    ),
    pytest.param(
        FORCING,
        (model(soil=MAP), data(maps=("ru",), soil_capacity=object())),
        "both give",
        id="two_capacity_maps",
    ),
    pytest.param(
        FORCING,
        (
            model(soil=MAP),
            SimpleNamespace(**{**vars(data()), "maps": {"ru": MapEntry(path="r.tif", unit="mm")}}),
        ),
        "in mm",
        id="capacity_map_with_a_unit",
    ),
    pytest.param(STREAMS, (model(lakes=LAKES),), "model.streams", id="lake_without_streams"),
    pytest.param(
        STREAMS,
        (model(lakes=LAKES, streams={"main": SimpleNamespace(route_drainage=False)}),),
        "route_drainage",
        id="drainage_not_routed",
    ),
    pytest.param(
        STREAMS,
        (model(lakes=LAKES, streams={"main": SimpleNamespace(route_drainage=True)}),),
        None,
        id="routed_drainage",
    ),
    pytest.param(
        "refuse_soil_precipitation_in_parts",
        (model(), data(precipitation=(["liquid"],))),
        '["total"]',
        id="liquid_only",
    ),
    pytest.param(TIME, (model(), run(start=None)), "[run] start", id="no_time_window"),
    pytest.param(
        TIME,
        (model(soil=SoilOptions(capacity="150 mm")), run(days=100)),
        "spinup",
        id="shorter_than_spinup_year",
    ),
    pytest.param(TIME, (model(), run(first="steady")), "first_period", id="steady_first_period"),
    pytest.param(
        COMPARE,
        (model(soil=None, estimates=estimates(soil_methods="all")), data()),
        "soil_methods",
        id="laws_without_soil",
    ),
    pytest.param(
        COMPARE,
        (model(estimates=estimates(soil=SOIL)), data()),
        "[model.recharge_estimates.soil]",
        id="two_soils",
    ),
    pytest.param(
        COMPARE,
        (model(soil=None, estimates=estimates(compare_loaded=True)), data()),
        "compare_loaded",
        id="compare_loaded_without_soil",
    ),
    pytest.param(
        COMPARE,
        (model(estimates=estimates(compare_loaded=True)), data()),
        "[data.recharge]",
        id="compare_loaded_without_recharge",
    ),
    pytest.param(
        "refuse_a_soil_raster_without_the_soil",
        (model(soil=None), data(soil_capacity=object())),
        "[data.soil_capacity]",
        id="capacity_without_soil",
    ),
    pytest.param(
        "refuse_a_soil_value_its_map_replaces",
        (
            model(soil=SoilOptions(capacity="150 mm", impervious_fraction=0.1)),
            data(impervious=object()),
        ),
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
