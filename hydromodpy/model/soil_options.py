"""Options and cross-section refusal rules for `[model.soil]`.

Soil depths (`capacity`) and durations (`transit_time`, `runoff_time`, `runoff_lag`) require
an explicit unit as text (`"100 mm"`, `"5 days"`); bare non-zero numbers are refused.
Fractions accept a dimensionless float in `[0, 1]` or a percentage string (`"10 %"`).
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

import numpy as np
from pydantic import BeforeValidator, Field, field_validator, model_validator

from hydromodpy.model.soil_laws import LAWS
from hydromodpy.options import Numbers, Options, dev, expert, needs, needs_one, rises, user
from hydromodpy.units import Length, parse, read_si, to_si

_SOIL = "[model.soil]"


# %% depths, days and fractions
def _unit_value(value: Any, kind: str, target_unit: str, example: str) -> float:
    """Convert a unit-tagged text (or bare 0) into `target_unit`; refuse bare non-zero numbers.

    Parameters
    ----------
    value : Any
        Text with a unit, or bare 0.
    kind : str
        Kind of quantity, such as "length" or "time".
    target_unit : str
        Unit of the result.
    example : str
        Example written in the refusal.

    Returns
    -------
    float
        Value in `target_unit`.

    Raises
    ------
    ValueError
        When the value is a boolean, lacks a unit, is a non-zero bare number or is not finite.
    """
    if isinstance(value, bool):
        raise ValueError(f'a boolean is not a quantity; write "{example}"')
    if isinstance(value, str):
        number, written = parse(value)
        if not written.strip():
            raise ValueError(f'write the unit, for example "{value.strip()} {target_unit}"')
        factor = to_si(1.0, written, kind)
        target = to_si(1.0, target_unit, kind)
        out = number if factor == target else number * factor / target
    else:
        num = float(value)
        if not np.isfinite(num):
            raise ValueError("value must be finite")
        if num != 0.0:
            raise ValueError(f'write the unit, for example "{num:g} {target_unit}"')
        out = 0.0
    if not np.isfinite(out):
        raise ValueError("value must be finite")
    return float(out)


def as_soil_depth(value: Any) -> float:
    """Soil depth in mm from a text like `"100 mm"` or `"12 cm"`, or bare `0`.

    Parameters
    ----------
    value : Any
        Text with a length unit, or bare 0.

    Returns
    -------
    float
        Depth in mm.
    """
    return _unit_value(value, "length", "mm", "100 mm")


def as_soil_days(value: Any) -> float:
    """Soil routing duration in days from a text like `"5 days"` or `"1 week"`, or bare `0`.

    Parameters
    ----------
    value : Any
        Text with a time unit, or bare 0.

    Returns
    -------
    float
        Duration in days.
    """
    return _unit_value(value, "time", "days", "5 days")


def as_fraction(value: Any) -> float:
    """Dimensionless fraction from a float or a percentage string like `"10 %"`.

    Parameters
    ----------
    value : Any
        Number or percentage string.

    Returns
    -------
    float
        Dimensionless fraction.

    Raises
    ------
    ValueError
        When the value is a boolean or not finite.
    """
    if isinstance(value, bool):
        raise ValueError('a boolean is not a fraction; write a number or "10 %"')
    val = read_si(value, "fraction")
    if not np.isfinite(val):
        raise ValueError("fraction must be finite")
    return val


SoilDepth = Annotated[float, BeforeValidator(as_soil_depth, json_schema_input_type=float | str)]
SoilDays = Annotated[float, BeforeValidator(as_soil_days, json_schema_input_type=float | str)]
Fraction = Annotated[float, BeforeValidator(as_fraction, json_schema_input_type=float | str)]


# %% options
class SoilCapacity(Options):
    """Available water capacity: a depth with unit (`"100 mm"`), or a map of `[data.maps]`."""

    shorthand = "value"
    choices = ({"value": (), "map": ("mean",)},)
    ties = (needs_one(None, "value", "map"),)

    value: SoilDepth | None = user(
        None,
        ge=0.0,
        le=1000.0,
        unit="mm",
        unset="the capacity comes from map",
        examples=["100 mm"],
        description="Water the soil can hold for the plants, one depth for the whole catchment. "
        "A larger capacity gives more evapotranspiration and less recharge.",
    )
    map: str | None = user(
        None,
        unset="the capacity is value, or the raster of [data.soil_capacity]",
        examples=["ru_map"],
        description="Name of a map of [data.maps] that gives the capacity of each pixel, in mm.",
    )
    mean: SoilDepth | None = user(
        None,
        ge=0.0,
        le=1000.0,
        unit="mm",
        unset="the values of the map as they are",
        examples=["120 mm"],
        description="Mean capacity over the catchment. The map is multiplied by one factor to "
        "reach it, so it keeps its pattern.",
        fit="linear",
    )
    classes: int = expert(
        10,
        ge=1,
        le=1000,
        unit="-",
        description="Number of soil columns in one weather cell, each with its share of the pixels "
        "of the capacity map. On a SoilGrids map over 35 years, 10 columns stay within 1 mm/year "
        "of 50. More columns follow the map more closely and take longer.",
    )


class SeasonalKc(Options):
    """Trapezoidal seasonal crop coefficient over the 365-day year (ESPERE, BRGM RP-69538-FR)."""

    low: float = user(
        ge=0.0,
        le=2.0,
        unit="-",
        examples=[0.6],
        description="Crop coefficient out of the season, from the harvest to the planting.",
    )
    high: float = user(
        ge=0.0,
        le=2.0,
        unit="-",
        examples=[1.15],
        description="Crop coefficient while the plants cover the ground.",
    )
    months: tuple[int, int, int, int] = Field(
        examples=[[4, 6, 8, 10]],
        description="Four months: the planting, the full cover, the start of the drying and the "
        "harvest. The coefficient goes in a straight line from one to the next.",
    )

    @field_validator("months")
    @classmethod
    def _ordered_season(cls, months: tuple[int, ...]) -> tuple[int, ...]:
        """months are four different months in the order of one season, which may cross the new year."""
        if any(not 1 <= m <= 12 for m in months) or len(set(months)) != 4:
            raise ValueError(f"months = {list(months)}: write four distinct months (1-12)")
        if sum(months[i] > months[(i + 1) % 4] for i in range(4)) != 1:
            raise ValueError(f"months = {list(months)} do not follow one season in calendar order")
        return months


class SnowOptions(Options):
    """[model.soil.snow] linear snowpack accumulation and melt driven by daily temperature."""

    short_form = {"const": True}
    ties = (rises("melt_start", "melt_full"),)

    melt_start: float = expert(
        0.0,
        ge=-10.0,
        le=10.0,
        unit="degC",
        description="Mean daily temperature under which all the precipitation is snow and nothing "
        "melts.",
    )
    melt_full: float = expert(
        6.0,
        ge=-5.0,
        le=15.0,
        unit="degC",
        description="Mean daily temperature over which the whole snowpack melts in the day. "
        "Between the two, the melted share grows in a straight line.",
    )

    @classmethod
    def expand(cls, value: Any) -> Any:
        """`true` is the default snowpack.

        Parameters
        ----------
        value : Any
            Value written for the snow key.

        Returns
        -------
        Any
            An empty table for `true`, else `value`.
        """
        return {} if value is True else value


class SoilSettling(Numbers):
    """[model.soil.settling] how the first year is repeated until the soil comes back to itself.

    The start of the soil is unknown. The balance starts from a full soil and plays the first
    year again and again, until a year ends with the water it started with.
    """

    tolerance: SoilDepth = expert(
        0.1,
        gt=0.0,
        unit="mm",
        examples=["0.1 mm"],
        description="The soil has settled when no store of any column moves by this much from one "
        "year to the next. A larger value stops sooner, on a start less sure.",
    )
    max_cycles: int = expert(
        20,
        ge=1,
        unit="-",
        description="Most repetitions of the first year. The run is refused when the soil has not "
        "settled by then. A dry climate over a deep soil needs more.",
    )
    cycle_days: int = dev(
        365,
        ge=365,
        unit="days",
        description="Length of the period that is repeated, from the first day of the run. Keep "
        "whole years, so each repetition holds every season once.",
    )


class SoilBudget(Numbers):
    """[model.soil.budget] how the report of a run compares the soil with the gauge.

    The report gives the recharge of other capacities, and the capacity whose recharge and runoff
    add up to the gauged discharge. The flow model reads none of it.
    """

    ties = (rises("capacity_step", "largest_capacity"),)

    capacities: tuple[SoilDepth, ...] = expert(
        (50.0, 100.0, 150.0, 200.0, 250.0),
        unit="mm",
        examples=[["80 mm", "120 mm", "160 mm"]],
        description="Capacities whose yearly recharge the report gives beside the one of the run. "
        "The default ones are common on the French soil maps.",
    )
    largest_capacity: SoilDepth = expert(
        1000.0,
        gt=0.0,
        unit="mm",
        examples=["1000 mm"],
        description="Largest capacity tried to close the budget against the gauge.",
    )
    capacity_step: SoilDepth = dev(
        10.0,
        gt=0.0,
        unit="mm",
        examples=["10 mm"],
        description="Step between two capacities tried. The budget is taken as a straight line "
        "within a step. A smaller step takes longer and more memory.",
    )
    gauged_share: Fraction = expert(
        0.9,
        gt=0.0,
        le=1.0,
        unit="-",
        description="Share of its days a calendar year must have a gauged discharge on, to count.",
    )
    gauged_years: int = expert(
        2,
        ge=1,
        unit="-",
        description="Fewest gauged years to look for a capacity. One year says little, because the "
        "water stored from one year to the next is as large as what is looked for.",
    )
    resamples: int = expert(
        1000,
        ge=1,
        unit="-",
        description="Number of times the gauged years are drawn again, with replacement, to give "
        "the spread of the capacity.",
    )
    random_seed: int = dev(
        0,
        ge=0,
        unit="-",
        description="Seed of these draws. A fixed seed gives the same spread twice.",
    )
    spread: tuple[
        Annotated[float, Field(ge=0.0, le=100.0)], Annotated[float, Field(ge=0.0, le=100.0)]
    ] = expert(
        (5.0, 95.0),
        unit="%",
        examples=[[10.0, 90.0]],
        description="Two percentiles of the capacities drawn, the bounds of the spread.",
    )
    bias: Fraction = expert(
        0.05,
        ge=0.0,
        lt=1.0,
        unit="-",
        description="Relative error of the rain, then of the gauge, the capacity is looked for "
        "again with. It shows how much of an error on the data the capacity takes in.",
    )
    evaporation_step: SoilDepth = expert(
        10.0,
        ge=0.0,
        unit="mm/year",
        examples=["20 mm"],
        description="Water per year the water table is supposed to evaporate, to show how far it "
        "moves the capacity.",
    )
    summer_months: tuple[Annotated[int, Field(ge=1, le=12)], ...] = expert(
        (7, 8, 9),
        min_length=1,
        examples=[[6, 7, 8]],
        description="Months of the mean summer recharge of the report.",
    )

    @model_validator(mode="after")
    def _ordered_spread(self) -> SoilBudget:
        """The first percentile of spread is under the second one."""
        if self.spread[0] >= self.spread[1]:
            raise ValueError(f"spread = {list(self.spread)}: write the lower percentile first")
        return self


class SoilOptions(Options):
    """[model.soil] daily vertical soil water balance reservoir."""

    shorthand = "capacity"
    ties = (
        needs("alpha", ("method", "fao56")),
        needs("settling", ("spinup", "first_year")),
    )

    method: str = Field(
        "fao56",
        description="Law that shares the water of the soil between the evapotranspiration and the "
        "recharge: fao56, thornthwaite, dingman or edijatno_michel.",
    )
    capacity: SoilCapacity = user(
        examples=["100 mm", {"map": "ru_map"}],
        description="Water the soil can hold for the plants: one depth, or a map of [data.maps].",
        fit="linear",
        words="RU AWC réserve reserve utile available water",
    )
    alpha: Fraction = expert(
        0.45,
        gt=0.0,
        le=1.0,
        unit="-",
        description="Share of the capacity above which the plants take all they ask for. Under it "
        "the evapotranspiration falls with the water left. FAO-56 (table 22) gives 0.45 for "
        "cereals. A larger value makes less evapotranspiration and more recharge.",
        fit="linear",
    )
    kc: Annotated[float, Field(ge=0.0, le=2.0)] | SeasonalKc = user(
        1.0,
        unit="-",
        examples=[0.9, {"low": 0.6, "high": 1.15, "months": [4, 6, 8, 10]}],
        description="Crop coefficient, which multiplies the potential evapotranspiration: one "
        "number, or one that follows the season.",
        fit="linear",
    )
    impervious_fraction: Fraction = user(
        0.0,
        ge=0.0,
        lt=1.0,
        unit="-",
        examples=["10 %"],
        description="Share of the ground that is sealed. Its rain runs off the same day.",
        fit="linear",
    )
    bypass_fraction: Fraction = expert(
        0.0,
        ge=0.0,
        lt=1.0,
        unit="-",
        examples=["5 %"],
        description="Share of the rain that crosses the soil by cracks and large pores, and gives "
        "nothing to the plants.",
        fit="linear",
    )
    transit_time: SoilDays = user(
        0.0,
        ge=0.0,
        le=30.0,
        unit="days",
        examples=["5 days"],
        description="Mean time the water takes from the bottom of the soil to the water table. A "
        "longer time smooths the recharge and keeps its volume.",
        fit="linear",
    )
    curve_number: float | None = user(
        None,
        ge=30.0,
        le=98.0,
        unit="-",
        unset="no runoff before the soil is full, or the map of [data.curve_number]",
        examples=[75.0],
        description="SCS curve number of the ground at a mean moisture (AMC II). A larger number "
        "makes more runoff.",
        fit="linear",
    )
    initial_abstraction: Fraction = expert(
        0.2,
        ge=0.0,
        le=1.0,
        unit="-",
        description="Rain the ground keeps before any runoff in the curve number method, as a "
        "share of the retention S. SCS (1972) gives 0.2, later studies often find 0.05. A smaller "
        "value makes more runoff.",
    )
    infiltration_ratio: Fraction = user(
        1.0,
        ge=0.0,
        le=1.0,
        unit="-",
        examples=["60 %"],
        description="Share of the water that leaves the soil and reaches the aquifer. The rest "
        "runs off.",
        fit="linear",
    )
    runoff_time: SoilDays = expert(
        1.0,
        ge=0.0,
        le=10.0,
        unit="days",
        examples=["2 days"],
        description="Mean time the runoff of the curve number takes to leave the ground. A longer "
        "time spreads the floods.",
        fit="linear",
    )
    runoff_lag: SoilDays = expert(
        0.0,
        ge=0.0,
        le=5.0,
        unit="days",
        examples=["1 day"],
        description="Delay of the runoff of the curve number before it reaches the outlet. It "
        "moves the floods and does not spread them.",
        fit="linear",
    )
    snow: SnowOptions | None = user(
        None,
        unset="all the precipitation is rain",
        examples=[True, {"melt_start": -1.0, "melt_full": 4.0}],
        description="Snowpack that holds the precipitation of the cold days. It reads "
        "[data.temperature].",
    )
    spinup: Literal["first_year", "none"] = expert(
        "first_year",
        description="Start of the soil: the first year is repeated until the soil settles, or "
        '"none" starts from a full soil.',
    )
    settling: SoilSettling = expert(
        SoilSettling(), description="How the first year is repeated until the soil settles."
    )
    budget: SoilBudget = expert(
        SoilBudget(), description="How the report of the run compares the soil with the gauge."
    )
    pixel_tolerance: Length = dev(
        1.0,
        ge=0.0,
        unit="m",
        description="The grids of the rain, of the potential evapotranspiration and of the "
        "temperature are one grid when their pixel centres agree within this distance.",
    )

    @field_validator("snow", mode="before")
    @classmethod
    def _false_snow_is_none(cls, value: Any) -> Any:
        return None if value is False else value

    @field_validator("method")
    @classmethod
    def _known_method(cls, method: str) -> str:
        """method is the name of one of the storage laws."""
        if method not in LAWS:
            raise ValueError(f"method = {method!r} is unknown; choose from {', '.join(LAWS)}")
        return method

    @property
    def capacity_mm(self) -> float | None:
        """Configured basin-mean capacity in mm, or None when taken directly from a map."""
        return self.capacity.mean if self.capacity.map is not None else self.capacity.value


# %% rules
def has_soil(soil: SoilOptions | None) -> bool:
    """Trait `soil`: true when the run declares `[model.soil]`.

    Parameters
    ----------
    soil : SoilOptions | None
        `[model.soil]`, None when not written.

    Returns
    -------
    bool
        True when the run declares it.
    """
    return soil is not None


def refuse_the_soil_forcing_a_file_doubles_or_leaves_out(model, data) -> str | None:
    """Refuse doubled forcing or missing weather beside `[model.soil]`.

    Parameters
    ----------
    model : ModelOptions
        The `[model]` table.
    data : DataOptions
        The `[data]` table.

    Returns
    -------
    str | None
        Refusal sentence, None when the forcing is complete and single.
    """
    soil = model.soil
    if soil is None:
        return None
    if model.recharge is not None and model.recharge.has_series:
        return f"{_SOIL} computes recharge while [model] recharge sets a value: remove one"
    if model.recharge is not None and "spread" in model.recharge.model_fields_set:
        return f"[model] recharge spread is not read with {_SOIL}: remove it"
    if model.evapotranspiration is not None and model.evapotranspiration.rate is not None:
        return (
            f"{_SOIL} supplies residual ETP while [model.evapotranspiration] sets rate: remove one"
        )
    compare = model.recharge_estimates is not None and model.recharge_estimates.compare_loaded
    if not compare and data.recharge is not None:
        return f"{_SOIL} computes recharge while [data.recharge] loads it: remove [data.recharge] or {_SOIL}"
    if not compare and data.runoff is not None:
        return (
            f"{_SOIL} computes runoff while [data.runoff] loads it: remove [data.runoff] or {_SOIL}"
        )
    if data.precipitation is None or not data.precipitation.sources:
        return f"{_SOIL} requires daily precipitation: add [data.precipitation] or remove {_SOIL}"
    if data.pet is None or not (data.pet.sources or data.pet.formula):
        return (
            f"{_SOIL} requires daily potential evapotranspiration: add [data.pet] or remove {_SOIL}"
        )
    if soil.snow is not None and data.temperature is None:
        return f"{_SOIL} snow reads the daily temperature: add [data.temperature]"
    if soil.capacity.map is not None:
        if data.soil_capacity is not None:
            return f"{_SOIL} capacity.map and [data.soil_capacity] both give a capacity map: remove one"
        if soil.capacity.map not in data.maps:
            return f"{_SOIL} reads map {soil.capacity.map!r}: add [data.maps.{soil.capacity.map}] or write a depth"
        if getattr(data.maps[soil.capacity.map], "unit", None) is not None:
            return (
                f"{_SOIL} reads map {soil.capacity.map!r} in mm, and its unit would convert it to "
                f"SI: write the raster in mm and remove unit from [data.maps.{soil.capacity.map}]"
            )
    return None


def refuse_a_soil_recharge_that_cannot_reach_the_streams(model) -> str | None:
    """Refuse a lake without drainage-routed streams in soil mode.

    Parameters
    ----------
    model : ModelOptions
        The `[model]` table.

    Returns
    -------
    str | None
        Refusal sentence, None when lakes have their routed streams.
    """
    if model.soil is None:
        return None
    if model.lakes and not model.streams:
        return f"{_SOIL} with [model.lakes] needs a [model.streams] network: add [model.streams] or remove {_SOIL}"
    for name, net in model.streams.items():
        if model.lakes and not net.route_drainage:
            return f"[model.streams.{name}] sets route_drainage = false beside [model.lakes] and {_SOIL}"
    return None


def refuse_soil_precipitation_in_parts(model, data) -> str | None:
    """Refuse precipitation that omits rain or snow in soil mode.

    Parameters
    ----------
    model : ModelOptions
        The `[model]` table.
    data : DataOptions
        The `[data]` table.

    Returns
    -------
    str | None
        Refusal sentence, None when rain and snow are both read.
    """
    if model.soil is None or data.precipitation is None:
        return None
    for src in data.precipitation.sources:
        asked = src.components
        if asked is not None and set(asked) not in ({"total"}, {"liquid", "solid"}):
            return f'[data.precipitation] components = {list(asked)!r} omits part of the rain for {_SOIL}: write ["total"]'
    return None


def refuse_a_soil_run_the_time_cannot_carry(model, run) -> str | None:
    """Refuse missing dates, a run shorter than one year for spinup, or a steady first period.

    Parameters
    ----------
    model : ModelOptions
        The `[model]` table.
    run : RunOptions
        The `[run]` table.

    Returns
    -------
    str | None
        Refusal sentence, None when the period suits the soil balance.
    """
    soil = model.soil
    if soil is None:
        return None
    if run.start is None:
        return f"{_SOIL} runs daily: write [run] start, end and step"
    run_days = (run.end - run.start).days + 1
    shortest = soil.settling.cycle_days - 1  # 52 weekly periods cover 364 days
    if soil.spinup == "first_year" and run_days < shortest:
        return (
            f'{_SOIL} spinup = "first_year" needs >= {shortest} days (got {run_days}): '
            'write [model.soil] spinup = "none" or widen [run] start/end'
        )
    if run.regime == "transient" and run.first_period == "steady":
        return (
            f"{_SOIL} gives period 0 one day of recharge: "
            'write [run] first_period = "transient" and [model] initial = "steady"'
        )
    return None


def refuse_a_comparison_the_run_cannot_make(model, data) -> str | None:
    """Refuse inconsistent `[model.recharge_estimates]` soil_methods, soil or compare_loaded.

    Parameters
    ----------
    model : ModelOptions
        The `[model]` table.
    data : DataOptions
        The `[data]` table.

    Returns
    -------
    str | None
        Refusal sentence, None when the comparison can be made.
    """
    estimates = model.recharge_estimates
    if estimates is None:
        return None
    soil = model.soil
    methods = estimates.soil_methods
    uses_laws = methods == "all" or any(m in LAWS for m in methods)
    if uses_laws and soil is None and estimates.soil is None:
        return "[model.recharge_estimates] soil_methods needs a soil: add [model.recharge_estimates.soil] or [model.soil]"
    if estimates.soil is not None and soil is not None:
        return f"[model.recharge_estimates.soil] duplicates {_SOIL}: remove [model.recharge_estimates.soil]"
    if estimates.compare_loaded and soil is None:
        return f"[model.recharge_estimates] compare_loaded needs {_SOIL}: add {_SOIL} or remove compare_loaded"
    if estimates.compare_loaded and data.recharge is None:
        return "[model.recharge_estimates] compare_loaded needs [data.recharge]: add [data.recharge] or remove compare_loaded"
    return None


def refuse_a_soil_raster_without_the_soil(model, data) -> str | None:
    """Refuse soil rasters declared when the run has no `[model.soil]`.

    Parameters
    ----------
    model : ModelOptions
        The `[model]` table.
    data : DataOptions
        The `[data]` table.

    Returns
    -------
    str | None
        Refusal sentence, None when the soil rasters are read.
    """
    if model.soil is not None:
        return None
    for family, section in (
        ("soil_capacity", data.soil_capacity),
        ("impervious", data.impervious),
        ("curve_number", data.curve_number),
        ("infiltration_ratio", data.infiltration_ratio),
    ):
        if section is not None:
            return f"[data.{family}] is read only by {_SOIL}: add {_SOIL} or remove [data.{family}]"
    return None


def refuse_a_soil_value_its_map_replaces(model, data) -> str | None:
    """Refuse a scalar soil option set beside the spatial raster that replaces it.

    Parameters
    ----------
    model : ModelOptions
        The `[model]` table.
    data : DataOptions
        The `[data]` table.

    Returns
    -------
    str | None
        Refusal sentence, None when no value is given twice.
    """
    soil = model.soil
    if soil is None:
        return None
    for family, field, section in (
        ("impervious", "impervious_fraction", data.impervious),
        ("curve_number", "curve_number", data.curve_number),
        ("infiltration_ratio", "infiltration_ratio", data.infiltration_ratio),
    ):
        if field in soil.model_fields_set and section is not None:
            return f"{_SOIL} sets {field} while [data.{family}] provides it spatially: remove one"
    return None
