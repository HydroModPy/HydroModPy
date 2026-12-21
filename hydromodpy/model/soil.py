"""The soil reservoir: a daily store per column that turns rain and ETP into recharge.

Snow, when it is on, holds back the precipitation below a melt temperature (the linear melt
of ESPERE, BRGM RP-69538-FR). Each day the rain and the melt reach the soil before it
evaporates, and the law of the method shares them between ETR, the soil store and the
excess. The water above RU leaves the soil: a share `infiltration_ratio` goes on to the
aquifer (the RIPE of ESPERE), the rest runs off the same day, and a linear reservoir of
time constant `transit_time` can delay the share that goes on. The sealed share runs off,
and so does an optional SCS-CN share of the unsealed rain (HELP, Schroeder et al. 1994),
routed through its own reservoir and then a pure delay `runoff_lag`.

Units are mm, days and mm/day, the ones of the v2 file: a bare number of `ru` is in mm and
a bare number of a time is in days, because the kernel never leaves these units. The product
is stored as the v4 layout of the v2 (`soil.npz` and `soil.json`).
"""

from __future__ import annotations

import json
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hydromodpy.errors import ConfigError, DataError
from hydromodpy.model.soil_columns import (
    SOILMAPS,
    SoilColumns,
    aggregate_to_cells,
    capacity_classes,
    catchment_cell_means,
    cell_weights,
    uniform_columns,
    with_maps,
)
from hydromodpy.terrain.dem import Raster
from hydromodpy.units import parse, to_si

RU_TOLERANCE_MM = 1e-9  # a soil within this of RU counts as full
SPINUP_MIN_RUN_DAYS = 52 * 7  # 52 weekly periods cover 364 days
READS_ALPHA = frozenset({"fao56"})  # the laws that read alpha

# -- options --------------------------------------------------------------------------------

_UNIT = {
    "ru": ("length", "mm"),
    "runoff_time": ("time", "day"),
    "runoff_lag": ("time", "day"),
    "transit_time": ("time", "day"),
}
"""The unit a bare number of each field is read in, and its kind."""


def _in_unit(name: str, text: str) -> float:
    """A text such as "12 cm" as a number of the unit of the field."""
    kind, unit = _UNIT[name]
    try:
        number, written = parse(text)
    except ValueError as exc:
        raise ValueError(
            f"{name} = {text!r} is not a number with a unit such as '120 {unit}'."
        ) from exc
    if not written:
        raise ValueError(
            f'{name} = "{text}" has no unit: write {name} = {text} (a bare number is in '
            f'{unit}) or {name} = "{text} {unit}".'
        )
    factor, target = to_si(1.0, written, kind), to_si(1.0, unit, kind)
    return number if factor == target else number * factor / target


class SeasonalKc(BaseModel):
    """A crop coefficient that follows the growing season, as a trapezoid over the year.

    It is `low` before the planting month, rises linearly to `high` at the month of full
    cover, stays there until senescence starts, then falls back to `low` at the harvest
    month. Each change happens on the first day of its month (ESPERE, BRGM RP-69538-FR).
    """

    model_config = ConfigDict(extra="forbid")
    low: float = Field(ge=0.0, le=2.0, description="Crop coefficient out of season, -.")
    high: float = Field(ge=0.0, le=2.0, description="Crop coefficient at full cover, -.")
    months: tuple[int, int, int, int] = Field(
        description="Planting, full cover, start of senescence and harvest, months 1 to 12. "
        "A winter crop wraps over the new year, for instance [10, 3, 6, 7]."
    )

    @field_validator("months")
    @classmethod
    def _months_follow_the_season(cls, months: tuple[int, ...]) -> tuple[int, ...]:
        if any(not 1 <= m <= 12 for m in months) or len(set(months)) != 4:
            raise ValueError(
                f"months = {list(months)}: write four different months between 1 and 12, "
                "planting, full cover, start of senescence and harvest."
            )
        if sum(months[i] > months[(i + 1) % 4] for i in range(4)) != 1:
            raise ValueError(
                f"months = {list(months)} do not follow one season: after planting come full "
                "cover, senescence and harvest, in calendar order, wrapping over the new year "
                "at most once."
            )
        return months


class SnowOptions(BaseModel):
    """Snow on the ground, melted linearly with the daily temperature (loads the temperature)."""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = Field(
        description="false keeps the table in the file and reads it as absent: all the "
        "precipitation reaches the ground as rain the same day. Required, so the table never "
        "switches itself on."
    )
    melt_start: float = Field(
        0.0, ge=-10.0, le=10.0, description="At or below it nothing melts, degC."
    )
    melt_full: float = Field(
        6.0, ge=-5.0, le=15.0, description="At or above it the whole pack melts, degC."
    )

    @model_validator(mode="after")
    def _full_melt_above_start(self) -> SnowOptions:
        if self.melt_full <= self.melt_start:
            raise ValueError(
                f"melt_full = {self.melt_full:g} degC is not above melt_start = "
                f"{self.melt_start:g} degC: the melt grows from the first to the second."
            )
        return self


class SoilOptions(BaseModel):
    """[flow.sinks_sources.recharge.soil] a daily soil reservoir that gives the recharge."""

    model_config = ConfigDict(extra="forbid")
    method: str = Field(
        "fao56",
        description="Storage law, one of LAWS: fao56, thornthwaite, dingman, edijatno_michel.",
    )
    ru: float = Field(
        ge=0.0,
        le=1000.0,
        description='Available water capacity, mm; a bare number is in mm, "12 cm" also reads. '
        "With a capacity raster it is the catchment mean.",
    )
    alpha: float = Field(
        0.45,
        gt=0.0,
        le=1.0,
        description="Share of ru above which the soil evaporates at the full rate, -. "
        "Read by fao56 only.",
    )
    kc: Annotated[float, Field(ge=0.0, le=2.0)] | SeasonalKc = Field(
        1.0, description="Crop coefficient of the ETP, - . A table follows the season."
    )
    impervious_fraction: float = Field(
        0.0, ge=0.0, lt=1.0, description="Sealed share of the area, -. It runs off at once."
    )
    bypass_fraction: float = Field(
        0.0, ge=0.0, lt=1.0, description="Share of the unsealed rain that skips the soil, -."
    )
    transit_time: float = Field(
        0.0,
        ge=0.0,
        le=30.0,
        description="Time constant of the linear reservoir below the soil, days. 0 is none.",
    )
    curve_number: float | None = Field(
        None, ge=30.0, le=98.0, description="SCS curve number (AMC II), -. None turns it off."
    )
    infiltration_ratio: float = Field(
        1.0,
        ge=0.0,
        le=1.0,
        description="Share of the soil excess that goes on to the aquifer, -. The rest runs off.",
    )
    runoff_time: float = Field(
        1.0,
        ge=0.0,
        le=10.0,
        description="Time constant of the curve-number runoff reservoir, days. 0 is none.",
    )
    runoff_lag: float = Field(
        0.0,
        ge=0.0,
        le=5.0,
        description="Pure delay of the routed curve-number runoff, days. 0 adds none.",
    )
    snow: SnowOptions | None = Field(None, description="Snow pack. Absent or disabled is off.")
    spinup: Literal["first_year", "none"] = Field(
        "first_year",
        description='"first_year" repeats the first 365 days of the run until the storage '
        'settles (0.1 mm, 20 times at most). "none" starts from a full soil.',
    )

    @field_validator(*_UNIT, mode="before")
    @classmethod
    def _a_text_states_its_unit(cls, value: object, info) -> object:
        # the bounds live on the fields; only a text with a unit needs reading first
        if isinstance(value, str):
            return _in_unit(info.field_name, value)
        return value

    @field_validator("snow")
    @classmethod
    def _off_is_absent(cls, snow: SnowOptions | None) -> SnowOptions | None:
        return snow if snow is not None and snow.enabled else None

    @field_validator("spinup", mode="before")
    @classmethod
    def _spinup_is_one_of_two_starts(cls, value: object) -> object:
        if value not in ("first_year", "none"):
            raise ValueError(
                f'spinup = {value!r}: write "first_year" to repeat the first year of the run '
                'until the soil storage settles, or "none" to start from a full soil.'
            )
        return value

    @field_validator("method")
    @classmethod
    def _method_is_known(cls, method: str) -> str:
        if method not in LAWS:
            names = ", ".join(f'"{n}"' for n in LAWS)
            raise ValueError(f"method = {method!r} is not a soil method: write one of {names}.")
        return method

    @model_validator(mode="after")
    def _alpha_only_where_read(self) -> SoilOptions:
        if "alpha" in self.model_fields_set and self.method not in READS_ALPHA:
            readers = ", ".join(f'"{n}"' for n in sorted(READS_ALPHA))
            raise ValueError(
                f'alpha is read by method = {readers} only, and method = "{self.method}" never '
                "reads it: remove alpha, or change the method."
            )
        return self


# -- objects --------------------------------------------------------------------------------


@dataclass(frozen=True)
class SoilParameters:
    """Parameters of the kernel, in mm and days; `ru_mm` has one value per column."""

    ru_mm: np.ndarray  # (N,) float64, >= 0
    alpha: float
    kc: float
    impervious_fraction: float | np.ndarray  # a number, or (N,) from a raster
    bypass_fraction: float
    transit_time_days: float
    curve_number: float | np.ndarray | None = None  # AMC II, or (N,); None is off
    runoff_time_days: float = 1.0
    runoff_lag_days: float = 0.0
    method: str = "fao56"
    snow_melt_start_c: float | None = None  # None turns the snow off
    snow_melt_full_c: float | None = None
    infiltration_ratio: float | np.ndarray = 1.0  # a number, or (N,)


@dataclass(frozen=True)
class SoilState:
    """Stores of the unsealed share, in mm per unit of unsealed area."""

    soil_mm: np.ndarray  # (N,)
    transit_mm: np.ndarray  # (N,)
    cn_storage_mm: np.ndarray | None = None  # curve-number routing store; None reads as zero
    snow_mm: np.ndarray | None = None  # snow pack, per unit of column area; None is zero


@dataclass(frozen=True)
class SoilDay:
    """One day of fluxes, in mm per unit of column area."""

    etr: np.ndarray
    residual_etp: np.ndarray
    recharge: np.ndarray  # what goes on to the aquifer
    runoff: np.ndarray  # sealed share, routed curve-number runoff and quick runoff
    runoff_cn: np.ndarray
    runoff_quick: np.ndarray  # the soil excess beyond the infiltration ratio


@dataclass(frozen=True)
class SoilFluxes:
    """A run of days, in mm/day and mm per unit of column area. The (T, N) arrays end the day."""

    etr: np.ndarray
    residual_etp: np.ndarray
    recharge: np.ndarray
    runoff: np.ndarray
    runoff_cn: np.ndarray
    soil_storage: np.ndarray
    transit_storage: np.ndarray
    cn_storage: np.ndarray
    lag_storage: np.ndarray  # mass delayed but not yet released
    snow_storage: np.ndarray
    soil_storage_start: np.ndarray  # (N,) before the first day
    transit_storage_start: np.ndarray
    cn_storage_start: np.ndarray
    lag_storage_start: np.ndarray  # always 0
    snow_storage_start: np.ndarray
    end: SoilState  # after the last day, unsealed units
    runoff_quick: np.ndarray | None = None  # (T, N); None reads as zero


@dataclass(frozen=True)
class Spinup:
    """Where the repeated first year left the soil."""

    state: SoilState
    cycles: int
    settled: bool
    last_change_mm: float  # max over columns of the last change
    never_full: np.ndarray  # (N,) bool, soil below RU on every day of the last cycle
    last_cycle_runoff_cn: np.ndarray  # (n_days, N) routed, pre-lag runoff of the settled cycle


@dataclass(frozen=True)
class SoilProduct:
    """What the soil computed: the grids the recharge reads, and the fluxes of each column."""

    recharge: np.ndarray  # (T, ny, nx) mm/day
    residual_etp: np.ndarray  # (T, ny, nx) mm/day, the ETP the soil left
    runoff: np.ndarray  # (T, ny, nx) mm/day, zeros without sealed area or curve number
    days: np.ndarray  # (T,) datetime64[ns]
    x: np.ndarray  # (nx,)
    y: np.ndarray  # (ny,)
    precipitation: np.ndarray  # (T, N) mm/day fed to the kernel
    etp: np.ndarray  # (T, N) mm/day as loaded
    fluxes: SoilFluxes
    columns: SoilColumns
    options: SoilOptions
    parameters: SoilParameters
    spinup_cycles: int  # 0 with spinup = "none"
    never_full_columns: int
    crs: str
    temperature: np.ndarray | None = None  # (T, N) degC, only when the snow is on
    kc_by_day: np.ndarray | None = None  # (T,) when kc follows the season


# -- laws -----------------------------------------------------------------------------------
# A law reads one day of one set of columns: the soil water at the start of the day, the water
# that enters the soil, the demand kc x ETP, the capacity RU and alpha, all in mm. It returns
# (etr, soil_end, excess) and always closes  soil + inflow = etr + soil_end + excess.
# A column with RU = 0 has no store: it evaporates what it can and passes the rest on.


def fao56(soil, inflow, demand, ru, alpha):
    """Full rate down to alpha x RU, then a straight line to zero (Allen et al. 1998, eq. 84)."""
    wet_soil = soil + inflow
    has_capacity = ru > 0
    ratio = np.ones_like(wet_soil)
    ratio[has_capacity] = np.minimum(1.0, wet_soil[has_capacity] / (alpha * ru[has_capacity]))
    etr = np.minimum(wet_soil, demand * ratio)
    wet_soil = wet_soil - etr
    excess = np.maximum(0.0, wet_soil - ru)
    return etr, wet_soil - excess, excess


def thornthwaite(soil, inflow, demand, ru, alpha):
    """The full demand while water is left, then the store overflows above RU (1948)."""
    del alpha
    wet_soil = soil + inflow
    etr = np.minimum(wet_soil, demand)
    wet_soil = wet_soil - etr
    excess = np.maximum(0.0, wet_soil - ru)
    return etr, wet_soil - excess, excess


def dingman(soil, inflow, demand, ru, alpha):
    """Wet day: full demand and overflow above RU. Dry day: soil x exp(-deficit / RU) (2008)."""
    del alpha
    wet_day = inflow >= demand
    safe_ru = np.where(ru > 0, ru, 1.0)
    dry_soil = np.where(ru > 0, soil * np.exp(np.minimum(inflow - demand, 0.0) / safe_ru), 0.0)
    filled = soil + inflow - demand
    wet_soil_end = np.minimum(filled, ru)
    soil_end = np.where(wet_day, wet_soil_end, dry_soil)
    excess = np.where(wet_day, filled - wet_soil_end, 0.0)
    etr = soil + inflow - soil_end - excess
    return etr, soil_end, excess


def edijatno_michel(soil, inflow, demand, ru, alpha):
    """GR production store, tanh filling on net rain and tanh emptying on net demand (1989).

    ESPERE tests the rainy branch on the ETP without kc, this law tests it on the demand,
    which closes the balance for any kc.
    """
    del alpha
    has_capacity = ru > 0
    safe_ru = np.where(has_capacity, ru, 1.0)
    level = soil / safe_ru
    net_rain = np.maximum(inflow - demand, 0.0)
    t_rain = np.tanh(net_rain / safe_ru)
    filled = safe_ru * (level + t_rain) / (1.0 + level * t_rain)
    net_demand = np.maximum(demand - inflow, 0.0)
    t_dry = np.tanh(net_demand / safe_ru)
    emptied = safe_ru * level * (1.0 - t_dry) / (1.0 + (1.0 - level) * t_dry)
    wet_day = inflow >= demand
    soil_end = np.where(has_capacity, np.where(wet_day, filled, emptied), 0.0)
    excess = np.where(
        has_capacity,
        np.where(wet_day, net_rain - (soil_end - soil), 0.0),
        np.maximum(inflow - demand, 0.0),
    )
    etr = soil + inflow - soil_end - excess
    return etr, soil_end, excess


# -- kernel ---------------------------------------------------------------------------------

_MONTH_START_DAY = (0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334)  # of a 365-day year


def full_soil(params: SoilParameters) -> SoilState:
    """Soil at field capacity, the other stores empty: the wet-winter start."""
    return SoilState(
        soil_mm=params.ru_mm.copy(),
        transit_mm=np.zeros_like(params.ru_mm),
        cn_storage_mm=np.zeros_like(params.ru_mm),
        snow_mm=np.zeros_like(params.ru_mm),
    )


def seasonal_kc(
    days: np.ndarray, low: float, high: float, months: tuple[int, int, int, int]
) -> np.ndarray:
    """Crop coefficient of each day on a trapezoid over the year, shape (T,).

    The year is read as 365 days, so a leap year is squeezed by one day instead of shifting
    the season.
    """
    days = np.asarray(days, dtype="datetime64[D]")
    year_start = days.astype("datetime64[Y]").astype("datetime64[D]")
    next_year = (days.astype("datetime64[Y]") + np.timedelta64(1, "Y")).astype("datetime64[D]")
    year_length = (next_year - year_start).astype(np.float64)
    position = (days - year_start).astype(np.float64) * 365.0 / year_length
    anchors = [_MONTH_START_DAY[m - 1] for m in months]
    return np.interp(position, anchors, [low, high, high, low], period=365.0)


def snow_step(snow_mm, precipitation, temperature, params: SoilParameters):
    """One day of snow: the liquid water that reaches the ground, and the pack left.

    The melt factor f goes linearly from 0 at the start to 1 at the full melt temperature. A
    share 1 - f of the precipitation falls as snow and a share f of the pack plus that snow
    melts. It closes precipitation = liquid + new pack - old pack.
    """
    start, full = params.snow_melt_start_c, params.snow_melt_full_c
    f = np.clip((temperature - start) / (full - start), 0.0, 1.0)
    snowfall = (1.0 - f) * precipitation
    pack = snow_mm + snowfall
    melt = f * pack
    return f * precipitation + melt, pack - melt


def retention_mm(cn: float, w: np.ndarray) -> np.ndarray:
    """SCS retention S, mm, at the soil wetness w (0 to 1): AMC I at 0, AMC III at 1, linear."""
    cn1 = 4.2 * cn / (10.0 - 0.058 * cn)
    cn3 = 23.0 * cn / (10.0 + 0.13 * cn)
    s1 = 25400.0 / cn1 - 254.0
    s3 = 25400.0 / cn3 - 254.0
    return s1 + (s3 - s1) * w


def curve_number_runoff(p: np.ndarray, s: np.ndarray) -> np.ndarray:
    """SCS-CN runoff, mm/day: (P - Ia)^2 / (P - Ia + S) above Ia = 0.2 S, else 0."""
    excess = p - 0.2 * s
    return np.where(excess > 0.0, excess * excess / (excess + s), 0.0)


def route_linear_reservoir(inflow, transit_mm, transit_time_days: float):
    """One day of constant inflow through a linear reservoir of constant k, exact.

    Returns (outflow, new store).
    """
    k = transit_time_days
    decay = np.exp(-1.0 / k)
    new_transit_mm = inflow * k + (transit_mm - inflow * k) * decay
    return inflow - (new_transit_mm - transit_mm), new_transit_mm


def apply_runoff_lag(series_mm: np.ndarray, lag_days: float, history_mm=None) -> np.ndarray:
    """Pure delay of `lag_days` on a routed runoff series, column by column.

    A fractional lag n + f interpolates between the series shifted by n and n + 1 days. A day
    that would read before day 0 takes `history_mm` (its last rows, closest to day 0 last), or
    zero past what it covers.
    """
    if lag_days == 0.0:
        return series_mm
    n_days, n_columns = series_mm.shape
    whole = int(np.floor(lag_days))
    fraction = lag_days - whole

    def shifted(k: int) -> np.ndarray:
        available = 0 if history_mm is None else history_mm.shape[0]
        if k == 0:
            before = np.zeros((0, n_columns), dtype=np.float64)
        else:
            tail = history_mm[-min(k, available) :] if available > 0 else np.zeros((0, n_columns))
            before = np.concatenate([np.zeros((k - tail.shape[0], n_columns)), tail], axis=0)
        return np.concatenate([before, series_mm], axis=0)[:n_days]

    if fraction == 0.0:
        return shifted(whole)
    return (1.0 - fraction) * shifted(whole) + fraction * shifted(whole + 1)


def soil_step(
    state: SoilState, precipitation, etp, params: SoilParameters, *, kc=None, temperature=None
) -> tuple[SoilState, SoilDay]:
    """Advance the snow, soil and transit stores by one day, column by column.

    The rain reaches the soil before it evaporates. `kc` replaces `params.kc` for the day when
    a seasonal curve gives it. Nothing passed in is modified.
    """
    snow_mm = state.snow_mm if state.snow_mm is not None else np.zeros_like(state.soil_mm)
    if params.snow_melt_start_c is not None:
        if temperature is None:
            raise ValueError("the snow is on, and no daily temperature reaches the soil step")
        precipitation, snow_mm = snow_step(snow_mm, precipitation, temperature, params)
    ru_mm = params.ru_mm
    unsealed = 1.0 - params.impervious_fraction

    if params.curve_number is None:
        q_cn = np.zeros_like(precipitation)
    else:
        has_capacity = ru_mm > 0
        w = np.ones_like(precipitation)
        w[has_capacity] = np.clip(state.soil_mm[has_capacity] / ru_mm[has_capacity], 0.0, 1.0)
        q_cn = curve_number_runoff(precipitation, retention_mm(params.curve_number, w))
    infiltrating_rain = precipitation - q_cn
    runoff_impervious = params.impervious_fraction * precipitation
    bypassed = params.bypass_fraction * infiltrating_rain
    demand = (params.kc if kc is None else kc) * etp

    etr_soil, soil_mm, soil_excess = LAWS[params.method](
        state.soil_mm,
        (1.0 - params.bypass_fraction) * infiltrating_rain,
        demand,
        ru_mm,
        params.alpha,
    )
    soil_out = soil_excess + bypassed
    inflow_to_transit = params.infiltration_ratio * soil_out
    quick = (1.0 - params.infiltration_ratio) * soil_out

    if params.transit_time_days == 0.0:
        outflow, transit_mm = inflow_to_transit, state.transit_mm
    else:
        outflow, transit_mm = route_linear_reservoir(
            inflow_to_transit, state.transit_mm, params.transit_time_days
        )
    cn_in = state.cn_storage_mm if state.cn_storage_mm is not None else np.zeros_like(q_cn)
    if params.runoff_time_days == 0.0:
        routed_q_cn, cn_storage_mm = q_cn, cn_in
    else:
        routed_q_cn, cn_storage_mm = route_linear_reservoir(q_cn, cn_in, params.runoff_time_days)
    runoff_cn = unsealed * routed_q_cn
    runoff_quick = unsealed * quick
    day = SoilDay(
        etr=unsealed * etr_soil,
        residual_etp=unsealed * (demand - etr_soil),
        recharge=unsealed * outflow,
        runoff=runoff_impervious + runoff_cn + runoff_quick,
        runoff_cn=runoff_cn,
        runoff_quick=runoff_quick,
    )
    new_state = SoilState(soil_mm, transit_mm, cn_storage_mm=cn_storage_mm, snow_mm=snow_mm)
    return new_state, day


def run_soil_balance(
    precipitation,
    etp,
    params: SoilParameters,
    initial: SoilState,
    *,
    runoff_cn_history_mm=None,
    kc_by_day=None,
    temperature=None,
) -> SoilFluxes:
    """Run the soil day by day over (T, N) arrays.

    The stored soil, transit and curve-number stores are scaled by the unsealed share. The lag
    is applied after the loop, on the whole series, and reads `runoff_cn_history_mm` (days
    before day 0, most recent last) for its first days.
    """
    n_days, n_columns = precipitation.shape
    names = ("etr", "residual_etp", "recharge", "runoff", "runoff_cn", "runoff_quick")
    names += ("soil_storage", "transit_storage", "cn_storage", "snow_storage")
    out = {n: np.empty((n_days, n_columns), dtype=np.float64) for n in names}
    unsealed = 1.0 - params.impervious_fraction
    zeros = np.zeros_like(initial.soil_mm)
    initial_cn = initial.cn_storage_mm if initial.cn_storage_mm is not None else zeros
    initial_snow = initial.snow_mm if initial.snow_mm is not None else zeros
    state = initial
    for t in range(n_days):
        state, day = soil_step(
            state,
            precipitation[t],
            etp[t],
            params,
            kc=None if kc_by_day is None else float(kc_by_day[t]),
            temperature=None if temperature is None else temperature[t],
        )
        for n in ("etr", "residual_etp", "recharge", "runoff", "runoff_cn", "runoff_quick"):
            out[n][t] = getattr(day, n)
        out["soil_storage"][t] = unsealed * state.soil_mm
        out["transit_storage"][t] = unsealed * state.transit_mm
        out["cn_storage"][t] = unsealed * state.cn_storage_mm
        out["snow_storage"][t] = state.snow_mm

    runoff, runoff_cn = out["runoff"], out["runoff_cn"]
    lag_storage = np.zeros((n_days, n_columns), dtype=np.float64)
    if params.runoff_lag_days != 0.0:
        unlagged = runoff_cn
        runoff_cn = apply_runoff_lag(unlagged, params.runoff_lag_days, runoff_cn_history_mm)
        runoff = runoff - unlagged + runoff_cn
        lag_storage = np.cumsum(unlagged - runoff_cn, axis=0)
    return SoilFluxes(
        etr=out["etr"],
        residual_etp=out["residual_etp"],
        recharge=out["recharge"],
        runoff=runoff,
        runoff_cn=runoff_cn,
        soil_storage=out["soil_storage"],
        transit_storage=out["transit_storage"],
        cn_storage=out["cn_storage"],
        lag_storage=lag_storage,
        snow_storage=out["snow_storage"],
        soil_storage_start=unsealed * initial.soil_mm,
        transit_storage_start=unsealed * initial.transit_mm,
        cn_storage_start=unsealed * initial_cn,
        lag_storage_start=np.zeros(n_columns, dtype=np.float64),
        snow_storage_start=initial_snow,
        end=state,
        runoff_quick=out["runoff_quick"],
    )


def spinup_state(
    precipitation,
    etp,
    params: SoilParameters,
    *,
    tol_mm: float = 0.1,
    max_cycles: int = 20,
    kc_by_day=None,
    temperature=None,
) -> Spinup:
    """Repeat the days of `precipitation` and `etp` from a full soil until the stores settle.

    The cycle changes of the soil, transit, curve-number and snow stores must all stay under
    `tol_mm`. The settled cycle keeps its pre-lag curve-number runoff, the days before day 0 of
    `runoff_lag`.
    """
    n_days = precipitation.shape[0]
    state = full_soil(params)
    previous = (state.soil_mm, state.transit_mm, state.cn_storage_mm, state.snow_mm)
    settled, change, cycles_run = False, float("inf"), 0
    last_cycle_soil = np.empty_like(precipitation)
    last_cycle_runoff_cn = np.empty_like(precipitation)
    for cycle in range(1, max_cycles + 1):
        cycles_run = cycle
        for t in range(n_days):
            state, day = soil_step(
                state,
                precipitation[t],
                etp[t],
                params,
                kc=None if kc_by_day is None else float(kc_by_day[t]),
                temperature=None if temperature is None else temperature[t],
            )
            last_cycle_soil[t] = state.soil_mm
            last_cycle_runoff_cn[t] = day.runoff_cn
        current = (state.soil_mm, state.transit_mm, state.cn_storage_mm, state.snow_mm)
        change = float(max(np.max(np.abs(c - q)) for c, q in zip(current, previous, strict=True)))
        if change < tol_mm:
            settled = True
            break
        previous = current
    stayed_below_ru = np.all(last_cycle_soil < params.ru_mm - RU_TOLERANCE_MM, axis=0)
    return Spinup(
        state=state,
        cycles=cycles_run,
        settled=settled,
        last_change_mm=change,
        never_full=(params.ru_mm > 0) & stayed_below_ru,
        last_cycle_runoff_cn=last_cycle_runoff_cn,
    )


def balance_residual(precipitation: np.ndarray, fluxes: SoilFluxes) -> np.ndarray:
    """Mass-balance residual per day and column: stays near machine precision."""

    def change(stored, start):
        return stored - np.concatenate([start[np.newaxis, :], stored[:-1]], axis=0)

    return (
        precipitation
        - fluxes.etr
        - fluxes.recharge
        - fluxes.runoff
        - change(fluxes.soil_storage, fluxes.soil_storage_start)
        - change(fluxes.transit_storage, fluxes.transit_storage_start)
        - change(fluxes.cn_storage, fluxes.cn_storage_start)
        - change(fluxes.lag_storage, fluxes.lag_storage_start)
        - change(fluxes.snow_storage, fluxes.snow_storage_start)
    )


# -- the orchestrator -----------------------------------------------------------------------


def soil_parameters(
    options: SoilOptions, ru_mm: np.ndarray, columns: SoilColumns | None = None
) -> SoilParameters:
    """Kernel parameters for columns of capacity `ru_mm`.

    The sealed share, the curve number and the infiltration ratio come from the maps the
    columns carry, else from the options.
    """
    mapped = {
        field: getattr(columns, name)
        if columns is not None and getattr(columns, name) is not None
        else getattr(options, field)
        for name, (field, *_) in SOILMAPS.items()
    }
    snow = options.snow
    return SoilParameters(
        ru_mm=np.asarray(ru_mm, dtype=np.float64),
        alpha=options.alpha,
        kc=1.0 if isinstance(options.kc, SeasonalKc) else options.kc,
        impervious_fraction=mapped["impervious_fraction"],
        bypass_fraction=options.bypass_fraction,
        transit_time_days=options.transit_time,
        curve_number=mapped["curve_number"],
        infiltration_ratio=mapped["infiltration_ratio"],
        runoff_time_days=options.runoff_time,
        runoff_lag_days=options.runoff_lag,
        method=options.method,
        snow_melt_start_c=None if snow is None else snow.melt_start,
        snow_melt_full_c=None if snow is None else snow.melt_full,
    )


def guard_forcing(values: np.ndarray, family: str, days: np.ndarray) -> None:
    """Refuse a (T, N) forcing grid the soil cannot read: a gap, a negative, a wrong scale."""
    section = f"[data.{family}]"

    def first(mask: np.ndarray) -> str:
        it = int(np.argwhere(mask)[0][0])
        return str(np.datetime_as_string(np.asarray(days)[it], unit="D"))

    gaps = np.isnan(values)
    if gaps.any():
        raise DataError(
            f"{section} has {int(gaps.sum())} missing values, the first on {first(gaps)}: the "
            "soil reservoir needs a value for every day and cell. Fill the gaps, or narrow "
            "[simulation.time] to the covered days.",
            code="E201",
        )
    if family == "temperature":
        low, high = float(values.min()), float(values.max())
        if low < -60 or high > 60:
            raise DataError(
                f"{section} spans {low:g} to {high:g}, beyond any daily air temperature in "
                "degC: the file probably holds kelvin. Convert it to degC, or declare its unit.",
                code="E201",
            )
        return
    negative = values < 0
    if negative.any():
        raise DataError(
            f"{section} has {int(negative.sum())} negative values, the first on "
            f"{first(negative)}: {family} cannot be negative. Check the file and its unit.",
            code="E201",
        )
    peak = float(values.max())
    if family == "precipitation" and len(values) >= 365 and peak < 0.5:
        raise DataError(
            f"{section} never exceeds {peak:g} mm/day over {len(values)} days, far below any "
            "French climate: the file probably holds m/day or kg m-2 s-1 without saying so. "
            "Convert it to mm/day, or declare its unit.",
            code="E201",
        )
    if (family == "precipitation" and peak > 1000) or (family == "etp" and peak > 30):
        raise DataError(
            f"{section} reaches {peak:g} mm/day on {first(values == peak)}, beyond any daily "
            f"{'rainfall' if family == 'precipitation' else 'reference evapotranspiration'}: "
            "check the unit of the file and convert it to mm/day.",
            code="E201",
        )


def _spinup_or_full(
    options: SoilOptions, params, precipitation, etp, kc_by_day=None, temperature=None
):
    """Starting state under `options.spinup` and the `Spinup` that gave it, None for "none".

    The spin-up repeats the first 365 days of the run, not the first calendar year.
    """
    if options.spinup == "none":
        return full_soil(params), None
    result = spinup_state(
        precipitation[:365],
        etp[:365],
        params,
        kc_by_day=None if kc_by_day is None else kc_by_day[:365],
        temperature=None if temperature is None else temperature[:365],
    )
    return result.state, result


def compute_soil(
    precipitation: np.ndarray,
    etp: np.ndarray,
    options: SoilOptions,
    days: np.ndarray,
    x: np.ndarray,
    y: np.ndarray,
    crs: str,
    *,
    bbox: tuple[float, float, float, float] | None = None,
    temperature: np.ndarray | None = None,
    capacity: Raster | None = None,
    outline: object | None = None,
    maps: dict[str, Raster] | None = None,
) -> SoilProduct:
    """Run the soil over the days of a run and grid its outputs back.

    `precipitation`, `etp` and `temperature` are (T, ny, nx) daily grids in mm/day and degC,
    one value per day of `days`. `capacity` and `maps` (a raster per family of `SOILMAPS`) are
    in `crs`, `outline` is the catchment as a shapely geometry in `crs`. `bbox` is the box of
    the forcing grid, read only to give a step to a 1 x 1 grid.
    """
    days = np.asarray(days, dtype="datetime64[ns]")
    n_days, ny, nx = precipitation.shape
    if etp.shape != precipitation.shape or len(days) != n_days:
        raise DataError(
            f"the precipitation {precipitation.shape} and the ETP {etp.shape} come on two grids "
            f"or two series of days ({n_days} days): the soil reservoir pairs them cell by cell.",
            code="E201",
        )
    if options.snow is not None and temperature is None:
        raise DataError(
            "[flow.sinks_sources.recharge.soil] turns the snow on, and [data.temperature] "
            'loaded nothing: declare it, for instance with source = "sim2".',
            code="E206",
        )
    n_cells = ny * nx
    precip = np.asarray(precipitation, dtype=np.float64).reshape(n_days, n_cells)
    etp_cells = np.asarray(etp, dtype=np.float64).reshape(n_days, n_cells)
    temp_cells = None
    if temperature is not None and options.snow is not None:
        temp_cells = np.asarray(temperature, dtype=np.float64).reshape(n_days, n_cells)
        guard_forcing(temp_cells, "temperature", days)
    guard_forcing(precip, "precipitation", days)
    guard_forcing(etp_cells, "etp", days)

    weights = cell_weights(x, y, bbox, outline)
    if capacity is None:
        columns = uniform_columns(x, y, weights)
    else:
        columns = capacity_classes(capacity, x, y, crs, bbox, weights)
    maps = maps or {}
    columns = with_maps(
        columns,
        {
            name: None
            if name not in maps
            else catchment_cell_means(maps[name], name, x, y, crs, bbox, outline)
            for name in SOILMAPS
        },
    )

    precip_columns = precip[:, columns.cell_index]
    etp_columns = etp_cells[:, columns.cell_index]
    temperature_columns = None if temp_cells is None else temp_cells[:, columns.cell_index]
    kc_by_day = None
    if isinstance(options.kc, SeasonalKc):
        kc_by_day = seasonal_kc(days, options.kc.low, options.kc.high, options.kc.months)

    parameters = soil_parameters(options, options.ru * columns.ru_shape, columns)
    initial, spun = _spinup_or_full(
        options, parameters, precip_columns, etp_columns, kc_by_day, temperature_columns
    )
    if spun is not None and not spun.settled:
        first_day = days[0].astype("datetime64[D]")
        raise ConfigError(
            "the soil storage at the end of the first year still moved by "
            f"{spun.last_change_mm:.2f} mm after 20 repetitions of {first_day} to "
            f"{first_day + np.timedelta64(364, 'D')}: the first year does not bring the soil to "
            'a repeating state. Write spinup = "none" under [flow.sinks_sources.recharge.soil], '
            "or start the run on a year that refills the soil.",
            code="E101",
        )
    fluxes = run_soil_balance(
        precip_columns,
        etp_columns,
        parameters,
        initial,
        runoff_cn_history_mm=None if spun is None else spun.last_cycle_runoff_cn,
        kc_by_day=kc_by_day,
        temperature=temperature_columns,
    )

    def grid(values: np.ndarray) -> np.ndarray:
        return aggregate_to_cells(values, columns, n_cells).reshape(n_days, ny, nx)

    return SoilProduct(
        recharge=grid(fluxes.recharge),
        residual_etp=grid(fluxes.residual_etp),
        runoff=grid(fluxes.runoff),
        days=days,
        x=np.asarray(x),
        y=np.asarray(y),
        precipitation=precip_columns,
        etp=etp_columns,
        fluxes=fluxes,
        columns=columns,
        options=options,
        parameters=parameters,
        spinup_cycles=0 if spun is None else spun.cycles,
        never_full_columns=0 if spun is None else int(np.sum(spun.never_full)),
        crs=crs,
        temperature=temperature_columns,
        kc_by_day=kc_by_day,
    )


# -- the stored product, layout v4 ----------------------------------------------------------

SCHEMA_VERSION = "hydromodpy.soil_product.v4"
"""Version of the stored layout. A reader never tests it: a caller puts it in the key of the
folder, so a changed version never reads an old folder."""

_FLUX_ARRAYS = ("etr", "residual_etp", "recharge", "runoff", "runoff_cn", "soil_storage") + (
    "transit_storage",
    "cn_storage",
    "lag_storage",
    "snow_storage",
)
_START_ARRAYS = ("soil_storage_start", "transit_storage_start", "cn_storage_start") + (
    "lag_storage_start",
    "snow_storage_start",
)


def write_soil(product: SoilProduct, directory: Path) -> None:
    """Write the product into `directory` as `soil.npz` (uncompressed) and `soil.json`."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    fluxes, columns = product.fluxes, product.columns
    optional = {}
    if product.temperature is not None:
        optional["temperature"] = product.temperature
    if product.kc_by_day is not None:
        optional["kc_by_day"] = product.kc_by_day
    for name in SOILMAPS:
        if getattr(columns, name) is not None:
            optional[f"columns_{name}"] = getattr(columns, name)
    if fluxes.runoff_quick is not None:
        optional["fluxes_runoff_quick"] = fluxes.runoff_quick
    np.savez(
        directory / "soil.npz",
        days=product.days,
        precipitation=product.precipitation,
        etp=product.etp,
        recharge_grid=product.recharge,
        residual_etp_grid=product.residual_etp,
        runoff_grid=product.runoff,
        x=product.x,
        y=product.y,
        **{f"fluxes_{n}": getattr(fluxes, n) for n in _FLUX_ARRAYS + _START_ARRAYS},
        end_soil_mm=fluxes.end.soil_mm,
        end_transit_mm=fluxes.end.transit_mm,
        end_cn_storage_mm=fluxes.end.cn_storage_mm,
        end_snow_mm=fluxes.end.snow_mm,
        columns_cell_index=columns.cell_index,
        columns_class_index=columns.class_index,
        columns_x=columns.x,
        columns_y=columns.y,
        columns_ru_shape=columns.ru_shape,
        columns_cell_fraction=columns.cell_fraction,
        columns_basin_weight=columns.basin_weight,
        ru_mm=product.parameters.ru_mm,
        **optional,
    )
    meta = {
        "spinup_cycles": product.spinup_cycles,
        "never_full_columns": product.never_full_columns,
        "crs": product.crs,
        "raster_mean_mm": columns.raster_mean_mm,
    }
    (directory / "soil.json").write_text(json.dumps(meta), encoding="utf-8")


def read_soil(directory: Path, options: SoilOptions) -> SoilProduct:
    """Rebuild the stored product, bit for bit, from `directory`.

    `options` are those of the run: the kernel parameters are rebuilt from them and from the
    stored `ru_mm`, as the writer had them.
    """
    directory = Path(directory)
    try:
        with np.load(directory / "soil.npz") as stored:
            a = {name: stored[name] for name in stored.files}
        meta = json.loads((directory / "soil.json").read_text(encoding="utf-8"))
        columns = SoilColumns(
            cell_index=a["columns_cell_index"],
            class_index=a["columns_class_index"],
            x=a["columns_x"],
            y=a["columns_y"],
            ru_shape=a["columns_ru_shape"],
            cell_fraction=a["columns_cell_fraction"],
            basin_weight=a["columns_basin_weight"],
            raster_mean_mm=meta["raster_mean_mm"],
            **{name: a.get(f"columns_{name}") for name in SOILMAPS},
        )
        fluxes = SoilFluxes(
            **{n: a[f"fluxes_{n}"] for n in _FLUX_ARRAYS + _START_ARRAYS},
            end=SoilState(
                soil_mm=a["end_soil_mm"],
                transit_mm=a["end_transit_mm"],
                cn_storage_mm=a["end_cn_storage_mm"],
                snow_mm=a["end_snow_mm"],
            ),
            runoff_quick=a.get("fluxes_runoff_quick"),
        )
        return SoilProduct(
            recharge=a["recharge_grid"],
            residual_etp=a["residual_etp_grid"],
            runoff=a["runoff_grid"],
            days=a["days"],
            x=a["x"],
            y=a["y"],
            precipitation=a["precipitation"],
            etp=a["etp"],
            fluxes=fluxes,
            columns=columns,
            options=options,
            parameters=soil_parameters(options, a["ru_mm"], columns),
            spinup_cycles=meta["spinup_cycles"],
            never_full_columns=meta["never_full_columns"],
            crs=meta["crs"],
            temperature=a.get("temperature"),
            kc_by_day=a.get("kc_by_day"),
        )
    except (OSError, KeyError, EOFError, zipfile.BadZipFile) as exc:
        raise DataError(
            f"the stored soil product in {directory} is unreadable: {exc!r}. Delete it.",
            code="E203",
        ) from exc


# -- traits and rules -----------------------------------------------------------------------


def has_soil(soil: SoilOptions | None) -> bool:
    """The trait `soil`: the file declares the soil section."""
    return soil is not None


def _soil_of(flow) -> SoilOptions | None:
    return flow.sinks_sources.recharge.soil


def _field(entry: object, name: str, default: object) -> object:
    """A key of an entry, mapping or options object."""
    return entry.get(name, default) if isinstance(entry, dict) else getattr(entry, name, default)


def _declared(section: object) -> bool:
    """A data section is declared when it names a source."""
    return section is not None and bool(getattr(section, "sources", True))


def refuse_the_soil_forcing_a_file_doubles_or_leaves_out(flow, data, recharge_estimates):
    # a loaded recharge or runoff beside the soil, or no precipitation or ETP section
    if _soil_of(flow) is None:
        return None
    kinds = set(data.types)
    if recharge_estimates is not None and recharge_estimates.compare_loaded:
        # compare_loaded sets the loaded recharge and runoff aside, the model never gets them
        kinds -= {"recharge", "runoff"}
    where = "[flow.sinks_sources.recharge.soil]"
    if "recharge" in kinds:
        return (
            f"{where} computes the recharge from the precipitation and the ETP, and data.types "
            "also loads one from [data.recharge]: the model would receive one and ignore the "
            'other. Remove "recharge" from data.types to keep the soil reservoir, or remove '
            f"{where} to use the loaded recharge."
        )
    if "runoff" in kinds:
        return (
            "[data.runoff] loads a surface runoff that already takes its share of the rain the "
            "soil reservoir receives (SIM2 RUNC, for instance): the streams, the lakes and the "
            'gauged discharge would count that water twice. Remove "runoff" from data.types: in '
            "soil mode the water that seeps out of saturated ground reaches the streams "
            "through the drains, and sealed ground through impervious_fraction."
        )
    if not _declared(data.precipitation):
        return (
            f"{where} fills the soil with daily precipitation, and no [data.precipitation] "
            "section says where to read it: add a [[data.precipitation.sources]] block, for "
            'example source = "sim2".'
        )
    if not _declared(data.etp):
        return (
            f"{where} empties the soil with daily ETP, and no [data.etp] section says where to "
            'read it: add a [[data.etp.sources]] block, for example source = "sim2".'
        )
    return None


def refuse_a_soil_recharge_that_cannot_reach_the_streams(flow):
    # recharge disabled, or a lake no stream network could feed
    if _soil_of(flow) is None:
        return None
    sinks = flow.sinks_sources
    if not sinks.recharge.enabled:
        return (
            "[flow.sinks_sources.recharge.soil] computes a recharge and its table says "
            "enabled = false, so the model would receive none: remove enabled = false, or "
            "remove the soil section."
        )

    def active(entries: dict) -> dict:
        return {k: v for k, v in entries.items() if _field(v, "enabled", True)}

    lakes, networks = active(sinks.lakes), active(sinks.sfr)
    if lakes and not networks:
        return (
            "[flow.sinks_sources.lakes] declares a lake with no stream network: in soil mode "
            "the water that seeps out of the ground reaches a lake only through the stream "
            "network, so the lake would receive none of it. Declare a "
            "[flow.sinks_sources.sfr] network, or remove [flow.sinks_sources.recharge.soil] "
            "and load [data.runoff] as before."
        )
    if lakes:
        for name, network in networks.items():
            if _field(network, "route_drainage", True) is False:
                return (
                    f"[flow.sinks_sources.sfr.{name}] sets route_drainage = false with a lake "
                    "and [flow.sinks_sources.recharge.soil]: the water of the drains would "
                    "leave the model and the lake would receive only its own rain. Remove "
                    "route_drainage = false (it is on by default)."
                )
    return None


def refuse_soil_precipitation_in_parts(flow, data):
    # precipitation components other than ["total"]
    if _soil_of(flow) is None or data.precipitation is None:
        return None
    for source in data.precipitation.sources:
        components = getattr(source, "components", None)
        if components is not None and list(components) != ["total"]:
            return (
                f"[data.precipitation] loads components = {list(components)!r}, and the soil "
                "reservoir takes one precipitation grid: two grids would be averaged, not "
                'added. Write components = ["total"], which counts the snow as rain.'
            )
    return None


def refuse_a_soil_run_the_time_cannot_carry(flow, simulation):
    # no window, a run shorter than the spin-up year, or a steady first period
    soil = _soil_of(flow)
    if soil is None:
        return None
    time = simulation.time
    if time is None:
        return (
            "[flow.sinks_sources.recharge.soil] runs day by day over [simulation.time], which "
            "this file does not declare: add start_datetime, end_datetime and step_value."
        )
    run_days = (time.end_datetime - time.start_datetime).days + 1
    if soil.spinup == "first_year" and run_days < SPINUP_MIN_RUN_DAYS:
        return (
            'spinup = "first_year" repeats the first 52 weeks (364 days) of the run, and '
            f'[simulation.time] covers {run_days} days: write spinup = "none" under '
            "[flow.sinks_sources.recharge.soil] to start from a full soil, or extend the run "
            "to 52 weeks at least."
        )
    if flow.flow_regime == "transient" and flow.first_period_steady:
        return (
            "[flow.sinks_sources.recharge.soil] sends each day's recharge to the model, and "
            "flow.first_period_steady = true solves the first stress period "
            f"({time.step_value} {time.step_unit or 'day'}) as a steady state under that "
            "period's recharge alone, zero after a dry day: the run would start from a drained "
            "aquifer. Write first_period_steady = false under [flow] and add "
            '[flow.ic] kind = "steady_state", which starts the run from the steady state '
            "under the mean recharge of the whole run."
        )
    return None


def refuse_a_comparison_the_run_cannot_make(flow, data, recharge_estimates):
    # soil laws without a soil, two soils, compare_loaded without one
    if recharge_estimates is None:
        return None
    soil, methods = _soil_of(flow), recharge_estimates.soil_methods
    laws = methods == "all" or any(m in LAWS for m in methods)
    if laws and soil is None and recharge_estimates.soil is None:
        return (
            "[recharge_estimates] soil_methods runs the soil laws with the soil of the run, and "
            "this run has no [flow.sinks_sources.recharge.soil]: add [recharge_estimates.soil] "
            "with its ru, such as ru = 150, for the comparison only."
        )
    if recharge_estimates.soil is not None and soil is not None:
        return (
            "[recharge_estimates.soil] and [flow.sinks_sources.recharge.soil] both give the "
            "soil of the laws: remove [recharge_estimates.soil], the laws read the run's soil."
        )
    if recharge_estimates.compare_loaded and soil is None:
        return (
            "[recharge_estimates] compare_loaded sets the loaded recharge aside from a soil "
            "run, and this run has no soil section: its loaded recharge is the run's own, "
            "written as run. Remove compare_loaded."
        )
    if recharge_estimates.compare_loaded and "recharge" not in set(data.types):
        return (
            '[recharge_estimates] compare_loaded compares the loaded recharge, and "recharge" '
            "is not in data.types: add it, with a [data.recharge] source such as "
            'source = "sim2", and "runoff" with its [data.runoff] if the product has one.'
        )
    return None


def refuse_a_soil_raster_without_the_soil(flow, data):
    # a soil raster with no soil section
    if _soil_of(flow) is not None:
        return None
    for family in ("soil_capacity", *SOILMAPS):
        if getattr(data, family) is not None:
            return (
                f"[data.{family}] is read only by the soil reservoir, and this file declares no "
                f"[flow.sinks_sources.recharge.soil]: declare the soil section, or remove "
                f"[data.{family}]."
            )
    return None


def refuse_a_soil_value_its_map_replaces(flow, data):
    # a soil value written beside its map
    soil = _soil_of(flow)
    if soil is None:
        return None
    for family, (field, *_) in SOILMAPS.items():
        if field in soil.model_fields_set and getattr(data, family) is not None:
            return (
                f"[flow.sinks_sources.recharge.soil] writes {field}, and [data.{family}] gives "
                f"it cell by cell, so the run would not read the value: remove {field}, or "
                f"remove [data.{family}]."
            )
    return None


LAWS = {
    "fao56": fao56,
    "thornthwaite": thornthwaite,
    "dingman": dingman,
    "edijatno_michel": edijatno_michel,
}
"""The soil methods a `[flow.sinks_sources.recharge.soil]` table can name."""

TRAITS = {"soil": ("flow.sinks_sources.recharge.soil", has_soil)}

RULES = {
    "refuse_the_soil_forcing_a_file_doubles_or_leaves_out": (
        ("flow", "data", "recharge_estimates"),
        refuse_the_soil_forcing_a_file_doubles_or_leaves_out,
    ),
    "refuse_a_soil_recharge_that_cannot_reach_the_streams": (
        ("flow",),
        refuse_a_soil_recharge_that_cannot_reach_the_streams,
    ),
    "refuse_soil_precipitation_in_parts": (("flow", "data"), refuse_soil_precipitation_in_parts),
    "refuse_a_soil_run_the_time_cannot_carry": (
        ("flow", "simulation"),
        refuse_a_soil_run_the_time_cannot_carry,
    ),
    "refuse_a_comparison_the_run_cannot_make": (
        ("flow", "data", "recharge_estimates"),
        refuse_a_comparison_the_run_cannot_make,
    ),
    "refuse_a_soil_raster_without_the_soil": (
        ("flow", "data"),
        refuse_a_soil_raster_without_the_soil,
    ),
    "refuse_a_soil_value_its_map_replaces": (
        ("flow", "data"),
        refuse_a_soil_value_its_map_replaces,
    ),
}
