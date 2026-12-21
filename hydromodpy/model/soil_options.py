"""Pydantic options and cross-section refusal rules for ``[flow.sinks_sources.recharge.soil]``.

Bare numeric depths are in mm and bare durations are in days; unit-tagged strings
(``"12 cm"``, ``"1 week"``) are converted into those units at validation.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hydromodpy.model.soil_laws import LAWS
from hydromodpy.units import parse, to_si

SPINUP_MIN_RUN_DAYS = 52 * 7  # 52 weekly periods cover 364 days
READS_ALPHA = frozenset({"fao56"})
_SOIL = "[flow.sinks_sources.recharge.soil]"
_UNIT = {
    "ru": ("length", "mm"),
    "runoff_time": ("time", "day"),
    "runoff_lag": ("time", "day"),
    "transit_time": ("time", "day"),
}


def _in_unit(name: str, text: str) -> float:
    kind, unit = _UNIT[name]
    try:
        number, written = parse(text)
    except ValueError as exc:
        raise ValueError(f"{name} = {text!r} needs a number and unit like '120 {unit}'.") from exc
    if not written:
        raise ValueError(f'{name} = "{text}" has no unit; write a number ({unit}) or add a unit.')
    factor, target = to_si(1.0, written, kind), to_si(1.0, unit, kind)
    return number if factor == target else number * factor / target


class SeasonalKc(BaseModel):
    """Trapezoidal seasonal crop coefficient over the 365-day year (ESPERE, BRGM RP-69538-FR)."""

    model_config = ConfigDict(extra="forbid")
    low: float = Field(ge=0.0, le=2.0, description="Out-of-season kc, -.")
    high: float = Field(ge=0.0, le=2.0, description="Full-cover kc, -.")
    months: tuple[int, int, int, int] = Field(description="Planting, cover, senescence, harvest.")

    @field_validator("months")
    @classmethod
    def _ordered_season(cls, months: tuple[int, ...]) -> tuple[int, ...]:
        if any(not 1 <= m <= 12 for m in months) or len(set(months)) != 4:
            raise ValueError(f"months = {list(months)}: write four distinct months (1-12).")
        if sum(months[i] > months[(i + 1) % 4] for i in range(4)) != 1:
            raise ValueError(f"months = {list(months)} do not follow one season in calendar order.")
        return months


class SnowOptions(BaseModel):
    """Linear snowpack accumulation and melt driven by daily air temperature."""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = Field(description="Whether snowpack is active. Required.")
    melt_start: float = Field(0.0, ge=-10.0, le=10.0, description="Zero-melt temperature, degC.")
    melt_full: float = Field(6.0, ge=-5.0, le=15.0, description="Full-melt temperature, degC.")

    @model_validator(mode="after")
    def _melt_order(self) -> SnowOptions:
        if self.melt_full <= self.melt_start:
            raise ValueError(
                f"melt_full ({self.melt_full:g}) must exceed melt_start ({self.melt_start:g}) degC."
            )
        return self


class SoilOptions(BaseModel):
    """Configuration of the daily soil water balance reservoir."""

    model_config = ConfigDict(extra="forbid")
    method: str = Field("fao56", description="Storage law (LAWS key).")
    ru: float = Field(ge=0.0, le=1000.0, description="Available water capacity, mm.")
    alpha: float = Field(
        0.45,
        gt=0.0,
        le=1.0,
        description="Share of RU above which ETR runs at the full rate (1 - FAO-56 p), -.",
    )
    kc: Annotated[float, Field(ge=0.0, le=2.0)] | SeasonalKc = Field(
        1.0, description="Crop factor, -."
    )
    impervious_fraction: float = Field(0.0, ge=0.0, lt=1.0, description="Sealed surface share, -.")
    bypass_fraction: float = Field(0.0, ge=0.0, lt=1.0, description="Soil bypass share, -.")
    transit_time: float = Field(0.0, ge=0.0, le=30.0, description="Recharge transit time, days.")
    curve_number: float | None = Field(None, ge=30.0, le=98.0, description="SCS CN (AMC II), -.")
    infiltration_ratio: float = Field(
        1.0, ge=0.0, le=1.0, description="Aquifer share of excess, -."
    )
    runoff_time: float = Field(1.0, ge=0.0, le=10.0, description="CN routing time, days.")
    runoff_lag: float = Field(0.0, ge=0.0, le=5.0, description="CN pure lag, days.")
    snow: SnowOptions | None = Field(None, description="Optional snowpack.")
    spinup: Literal["first_year", "none"] = Field("first_year", description="Initial state mode.")

    @field_validator(*_UNIT, mode="before")
    @classmethod
    def _parse_unit_text(cls, value: object, info) -> object:
        return _in_unit(info.field_name, value) if isinstance(value, str) else value

    @field_validator("snow")
    @classmethod
    def _disabled_snow_is_none(cls, snow: SnowOptions | None) -> SnowOptions | None:
        return snow if snow is not None and snow.enabled else None

    @field_validator("method")
    @classmethod
    def _known_method(cls, method: str) -> str:
        if method not in LAWS:
            raise ValueError(f"method = {method!r} is unknown; choose from {', '.join(LAWS)}.")
        return method

    @model_validator(mode="after")
    def _alpha_only_where_read(self) -> SoilOptions:
        if "alpha" in self.model_fields_set and self.method not in READS_ALPHA:
            raise ValueError(
                f'alpha is read by {", ".join(sorted(READS_ALPHA))} only, not "{self.method}".'
            )
        return self


def has_soil(soil: SoilOptions | None) -> bool:
    """Trait ``soil``: true when the run declares a soil reservoir."""
    return soil is not None


def refuse_the_soil_forcing_a_file_doubles_or_leaves_out(
    flow, data, recharge_estimates
) -> str | None:
    """Refuse loaded recharge/runoff beside the soil, or missing precipitation/ETP."""
    if flow.sinks_sources.recharge.soil is None:
        return None
    kinds = set(data.types)
    if recharge_estimates is not None and recharge_estimates.compare_loaded:
        kinds -= {"recharge", "runoff"}
    if "recharge" in kinds:
        return f'{_SOIL} computes recharge; remove "recharge" from data.types or remove soil.'
    if "runoff" in kinds:
        return '[data.runoff] double-counts runoff in soil mode; remove "runoff" from data.types.'
    if data.precipitation is None or not data.precipitation.sources:
        return f"{_SOIL} requires daily precipitation; add [[data.precipitation.sources]]."
    if data.etp is None or not (data.etp.sources or data.etp.formula):
        return (
            f"{_SOIL} requires daily ETP; add [[data.etp.sources]], or [data.etp] formula with "
            "a daily temperature."
        )
    return None


def refuse_a_soil_recharge_that_cannot_reach_the_streams(flow) -> str | None:
    """Refuse disabled recharge or a lake without drainage-routed streams in soil mode."""
    sinks = flow.sinks_sources
    if sinks.recharge.soil is None:
        return None
    if not sinks.recharge.enabled:
        return f"{_SOIL} computes recharge while recharge.enabled = false; enable recharge or remove soil."
    lakes = {k: v for k, v in sinks.lakes.items() if v.enabled}
    networks = {k: v for k, v in sinks.sfr.items() if v.enabled}
    if lakes and not networks:
        return "[flow.sinks_sources.lakes] needs a [flow.sinks_sources.sfr] network in soil mode."
    for name, net in networks.items():
        if lakes and not net.route_drainage:
            return f"[flow.sinks_sources.sfr.{name}] sets route_drainage = false with a lake in soil mode."
    return None


def refuse_soil_precipitation_in_parts(flow, data) -> str | None:
    """Refuse a precipitation that leaves the rain or the snow out of the balance."""
    if flow.sinks_sources.recharge.soil is None or data.precipitation is None:
        return None
    for src in data.precipitation.sources:
        asked = src.components
        if asked is not None and set(asked) not in ({"total"}, {"liquid", "solid"}):
            return (
                f"[data.precipitation] components = {list(asked)!r}: the soil needs the whole "
                'rain, write ["total"].'
            )
    return None


def refuse_a_soil_run_the_time_cannot_carry(flow, simulation) -> str | None:
    """Refuse missing time window, run shorter than spinup year, or steady first period."""
    soil = flow.sinks_sources.recharge.soil
    if soil is None:
        return None
    time = simulation.time
    if time is None:
        return (
            f"{_SOIL} requires [simulation.time] with start_datetime, end_datetime and step_value."
        )
    run_days = (time.end_datetime - time.start_datetime).days + 1
    if soil.spinup == "first_year" and run_days < SPINUP_MIN_RUN_DAYS:
        return (
            f'spinup = "first_year" needs >= {SPINUP_MIN_RUN_DAYS} days (got {run_days}); '
            'set spinup = "none" or extend [simulation.time].'
        )
    if flow.flow_regime == "transient" and flow.first_period_steady:
        return (
            f"{_SOIL} cannot use first_period_steady = true (solves period 0 under one day's recharge); "
            'set first_period_steady = false and [flow.ic] kind = "steady_state".'
        )
    return None


def refuse_a_comparison_the_run_cannot_make(flow, data, recharge_estimates) -> str | None:
    """Refuse inconsistent [recharge_estimates] soil_methods, soil or compare_loaded settings."""
    if recharge_estimates is None:
        return None
    soil = flow.sinks_sources.recharge.soil
    methods = recharge_estimates.soil_methods
    uses_laws = methods == "all" or any(m in LAWS for m in methods)
    if uses_laws and soil is None and recharge_estimates.soil is None:
        return (
            "[recharge_estimates] soil_methods needs a soil section; add [recharge_estimates.soil]."
        )
    if recharge_estimates.soil is not None and soil is not None:
        return f"[recharge_estimates.soil] duplicates {_SOIL}; remove [recharge_estimates.soil]."
    if recharge_estimates.compare_loaded and soil is None:
        return "[recharge_estimates] compare_loaded applies only to a soil run; remove it."
    if recharge_estimates.compare_loaded and "recharge" not in set(data.types):
        return '[recharge_estimates] compare_loaded requires "recharge" in data.types.'
    return None


def refuse_a_soil_raster_without_the_soil(flow, data) -> str | None:
    """Refuse soil rasters declared when the run has no soil section."""
    if flow.sinks_sources.recharge.soil is not None:
        return None
    for family, section in (
        ("soil_capacity", data.soil_capacity),
        ("impervious", data.impervious),
        ("curve_number", data.curve_number),
        ("infiltration_ratio", data.infiltration_ratio),
    ):
        if section is not None:
            return (
                f"[data.{family}] is used only by {_SOIL}; declare soil or remove [data.{family}]."
            )
    return None


def refuse_a_soil_value_its_map_replaces(flow, data) -> str | None:
    """Refuse a scalar soil option written beside the spatial raster that replaces it."""
    soil = flow.sinks_sources.recharge.soil
    if soil is None:
        return None
    for family, field, section in (
        ("impervious", "impervious_fraction", data.impervious),
        ("curve_number", "curve_number", data.curve_number),
        ("infiltration_ratio", "infiltration_ratio", data.infiltration_ratio),
    ):
        if field in soil.model_fields_set and section is not None:
            return f"{_SOIL} sets {field} while [data.{family}] provides it spatially; remove one."
    return None
