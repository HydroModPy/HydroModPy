"""Daily vertical soil water balance per column: precipitation and ETP into recharge and runoff.

Each column closes the daily mass balance (mm or mm/day per unit column area):

    P = E_a + R + Q + dS_snow + dS_soil + dS_transit + dS_cn + dS_lag

Processes run in physical order:
1. Optional snowpack with linear temperature melt (ESPERE, BRGM RP-69538-FR).
2. Sealed share ``f_imp`` runs off immediately; on ``1 - f_imp``, optional SCS Curve Number
   runoff (HELP, Schroeder et al. 1994) routes through a linear reservoir (``runoff_time``)
   and pure delay (``runoff_lag``).
3. Bypass share ``f_byp`` skips the soil; the remainder enters the soil store of capacity
   ``RU`` (mm), where one of four laws (``fao56``, ``thornthwaite``, ``dingman``,
   ``edijatno_michel``) partitions ``S + I`` into ``E_a``, ``S_end`` and excess ``X``.
4. Outflow ``X + bypass`` splits by ``infiltration_ratio`` into quick runoff and aquifer
   inflow, optionally delayed by a linear reservoir (``transit_time``).

The storage and runoff laws live in ``soil_laws.py``. Units: mm, days, mm/day, degC.
"""

from __future__ import annotations

from dataclasses import dataclass, fields, replace

import numpy as np

from hydromodpy.data.source import Loaded
from hydromodpy.errors import ConfigError, DataError
from hydromodpy.model.climate import Gridded, WeatherLimits, grids_of, refuse_other_crs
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
from hydromodpy.model.soil_laws import (
    LAWS,
    apply_runoff_lag,
    curve_number_runoff,
    retention_mm,
    route_linear_reservoir,
    transit_in_history,
)
from hydromodpy.model.soil_options import (
    SeasonalKc,
    SoilOptions,
    SoilSettling,
    has_soil,
    refuse_a_comparison_the_run_cannot_make,
    refuse_a_soil_raster_without_the_soil,
    refuse_a_soil_recharge_that_cannot_reach_the_streams,
    refuse_a_soil_run_the_time_cannot_carry,
    refuse_a_soil_value_its_map_replaces,
    refuse_soil_precipitation_in_parts,
    refuse_the_soil_forcing_a_file_doubles_or_leaves_out,
)
from hydromodpy.terrain.dem import Raster, Site
from hydromodpy.time import TimeAxis

RU_TOLERANCE_MM = 1e-9
YEAR_DAYS = 365
_MONTH_START_DAY = (0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334)


# -- state and flux dataclasses -------------------------------------------------------------


@dataclass(frozen=True)
class SoilParameters:
    """Column-level soil kernel parameters in mm, days and degC.

    Parameters
    ----------
    ru_mm : np.ndarray
        Capacity of the soil store of each column, in mm.
    alpha : float
        Share of the capacity above which ETR runs at the full rate, read by `fao56`.
    kc : float
        Crop coefficient, 1.0 when a seasonal one is given by day.
    impervious_fraction : float | np.ndarray
        Sealed share of each column.
    bypass_fraction : float
        Share of the infiltrating water that skips the soil store.
    transit_time_days : float
        Time constant of the reservoir from the soil to the aquifer, in days.
    curve_number : float | np.ndarray | None, optional
        SCS curve number (AMC II), None for no curve number runoff.
    runoff_time_days : float, optional
        Time constant of the runoff reservoir, in days.
    runoff_lag_days : float, optional
        Pure delay of the curve number runoff, in days.
    method : str, optional
        Name of the storage law, a key of `LAWS`.
    snow_melt_start_c : float | None, optional
        Temperature in degC under which nothing melts, None without snow.
    snow_melt_full_c : float | None, optional
        Temperature in degC over which the whole pack melts, None without snow.
    infiltration_ratio : float | np.ndarray, optional
        Share of the water leaving the soil that reaches the aquifer.
    initial_abstraction : float, optional
        Share of the retention kept before any runoff, SCS (1972).
    """

    ru_mm: np.ndarray
    alpha: float
    kc: float
    impervious_fraction: float | np.ndarray
    bypass_fraction: float
    transit_time_days: float
    curve_number: float | np.ndarray | None = None
    runoff_time_days: float = 1.0
    runoff_lag_days: float = 0.0
    method: str = "fao56"
    snow_melt_start_c: float | None = None
    snow_melt_full_c: float | None = None
    infiltration_ratio: float | np.ndarray = 1.0
    initial_abstraction: float = 0.2  # share of the retention, SCS (1972)


@dataclass(frozen=True)
class SoilState:
    """End-of-day reservoirs: soil/transit/CN in mm per unsealed area, snow per column area.

    Parameters
    ----------
    soil_mm : np.ndarray
        Water in the soil store in mm per unsealed area.
    transit_mm : np.ndarray
        Water in the transit reservoir in mm per unsealed area.
    cn_storage_mm : np.ndarray | None, optional
        Water in the runoff reservoir in mm per unsealed area, None for empty.
    snow_mm : np.ndarray | None, optional
        Snowpack in mm per column area, None for empty.
    """

    soil_mm: np.ndarray
    transit_mm: np.ndarray
    cn_storage_mm: np.ndarray | None = None
    snow_mm: np.ndarray | None = None


@dataclass(frozen=True)
class SoilDay:
    """One day of column-area fluxes in mm/day.

    Parameters
    ----------
    etr : np.ndarray
        Actual evapotranspiration in mm/day.
    residual_etp : np.ndarray
        Demand left unmet in mm/day.
    recharge : np.ndarray
        Water reaching the aquifer in mm/day.
    runoff : np.ndarray
        Total runoff in mm/day.
    runoff_cn : np.ndarray
        Routed curve number runoff in mm/day.
    runoff_quick : np.ndarray
        Quick runoff, the share of the soil outflow that does not reach the aquifer, in mm/day.
    """

    etr: np.ndarray
    residual_etp: np.ndarray
    recharge: np.ndarray
    runoff: np.ndarray
    runoff_cn: np.ndarray
    runoff_quick: np.ndarray


@dataclass(frozen=True)
class SoilFluxes:
    """Daily fluxes (mm/day) and end-of-day storages (mm) per unit column area, shape ``(T, N)``.

    Parameters
    ----------
    etr : np.ndarray
        Actual evapotranspiration in mm/day, (T, N).
    residual_etp : np.ndarray
        Demand left unmet in mm/day, (T, N).
    recharge : np.ndarray
        Water reaching the aquifer in mm/day, (T, N).
    runoff : np.ndarray
        Total runoff in mm/day, (T, N).
    runoff_cn : np.ndarray
        Curve number runoff after routing and delay in mm/day, (T, N).
    soil_storage : np.ndarray
        Soil store at the end of each day in mm, (T, N).
    transit_storage : np.ndarray
        Transit reservoir at the end of each day in mm, (T, N).
    cn_storage : np.ndarray
        Runoff reservoir at the end of each day in mm, (T, N).
    lag_storage : np.ndarray
        Runoff in transit in the delay at the end of each day in mm, (T, N).
    snow_storage : np.ndarray
        Snowpack at the end of each day in mm, (T, N).
    soil_storage_start : np.ndarray
        Soil store before the first day in mm, (N,).
    transit_storage_start : np.ndarray
        Transit reservoir before the first day in mm, (N,).
    cn_storage_start : np.ndarray
        Runoff reservoir before the first day in mm, (N,).
    lag_storage_start : np.ndarray
        Runoff in transit before the first day in mm, (N,).
    snow_storage_start : np.ndarray
        Snowpack before the first day in mm, (N,).
    end : SoilState
        State at the end of the last day.
    runoff_quick : np.ndarray | None, optional
        Quick runoff in mm/day, (T, N).
    """

    etr: np.ndarray
    residual_etp: np.ndarray
    recharge: np.ndarray
    runoff: np.ndarray
    runoff_cn: np.ndarray
    soil_storage: np.ndarray
    transit_storage: np.ndarray
    cn_storage: np.ndarray
    lag_storage: np.ndarray
    snow_storage: np.ndarray
    soil_storage_start: np.ndarray
    transit_storage_start: np.ndarray
    cn_storage_start: np.ndarray
    lag_storage_start: np.ndarray
    snow_storage_start: np.ndarray
    end: SoilState
    runoff_quick: np.ndarray | None = None


@dataclass(frozen=True)
class Spinup:
    """Result of cycling the first year until end-of-year storages settle.

    Parameters
    ----------
    state : SoilState
        State at the end of the last cycle.
    cycles : int
        Number of cycles run.
    settled : np.ndarray
        True for each column whose stores have settled.
    last_change_mm : float
        Largest change of a store over the last cycle, in mm.
    never_full : np.ndarray
        True for each column with a capacity whose soil stayed below it in the last cycle.
    last_cycle_runoff_cn : np.ndarray
        Curve number runoff of the last cycle in mm/day, (T_cycle, N).
    """

    state: SoilState
    cycles: int
    settled: np.ndarray  # bool, one per column
    last_change_mm: float
    never_full: np.ndarray
    last_cycle_runoff_cn: np.ndarray


@dataclass(frozen=True)
class SoilProduct:
    """Gridded outputs (mm/day) and column-level diagnostics of a soil balance run.

    Parameters
    ----------
    recharge : np.ndarray
        Recharge in mm/day, (T, ny, nx).
    residual_etp : np.ndarray
        Demand left unmet in mm/day, (T, ny, nx).
    runoff : np.ndarray
        Runoff in mm/day, (T, ny, nx).
    days : np.ndarray
        Days of the run, datetime64.
    x : np.ndarray
        Easting of the forcing cell centres, in `crs`.
    y : np.ndarray
        Northing of the forcing cell centres, in `crs`.
    precipitation : np.ndarray
        Precipitation of each column in mm/day, (T, N).
    etp : np.ndarray
        Potential evapotranspiration of each column in mm/day, (T, N).
    fluxes : SoilFluxes
        Daily fluxes and storages of the columns.
    columns : SoilColumns
        Soil columns of the forcing grid.
    options : SoilOptions
        Options of `[model.soil]`.
    parameters : SoilParameters
        Kernel parameters of the columns.
    spinup_cycles : int
        Number of spin-up cycles, 0 without spin-up.
    never_full_columns : int
        Number of columns whose soil never filled in the spin-up.
    crs : str
        CRS of the forcing grid.
    temperature : np.ndarray | None, optional
        Temperature of each column in degC, (T, N), None without snow.
    kc_by_day : np.ndarray | None, optional
        Seasonal crop coefficient, (T,), None for a constant one.
    """

    recharge: np.ndarray
    residual_etp: np.ndarray
    runoff: np.ndarray
    days: np.ndarray
    x: np.ndarray
    y: np.ndarray
    precipitation: np.ndarray
    etp: np.ndarray
    fluxes: SoilFluxes
    columns: SoilColumns
    options: SoilOptions
    parameters: SoilParameters
    spinup_cycles: int
    never_full_columns: int
    crs: str
    temperature: np.ndarray | None = None
    kc_by_day: np.ndarray | None = None


# -- daily step, balance loop and spinup ----------------------------------------------------


def snow_step(
    snow_mm: np.ndarray, precipitation: np.ndarray, temperature: np.ndarray, params: SoilParameters
) -> tuple[np.ndarray, np.ndarray]:
    """ESPERE linear snow melt: ``f = clip((T - T_start) / (T_full - T_start), 0, 1)``, mm.

    Parameters
    ----------
    snow_mm : np.ndarray
        Snowpack at the start of the day in mm. Set in `model.soil.soil_step`.
    precipitation : np.ndarray
        Precipitation of the day in mm. Set in `model.soil.soil_step`.
    temperature : np.ndarray
        Mean temperature of the day in degC.
    params : SoilParameters
        Kernel parameters with the two melt temperatures. From `model.soil.soil_parameters`.

    Returns
    -------
    water : np.ndarray
        Rain and melt reaching the ground, in mm.
    pack : np.ndarray
        Snowpack at the end of the day, in mm.
    """
    start, full = params.snow_melt_start_c, params.snow_melt_full_c
    f = np.clip((temperature - start) / (full - start), 0.0, 1.0)
    pack = snow_mm + (1.0 - f) * precipitation
    melt = f * pack
    return f * precipitation + melt, pack - melt


def seasonal_kc(
    days: np.ndarray, low: float, high: float, months: tuple[int, int, int, int]
) -> np.ndarray:
    """Daily crop coefficient (dimensionless, ``(T,)``) on a 365-day seasonal trapezoid.

    Parameters
    ----------
    days : np.ndarray
        Days of the run, datetime64[D]. Set in `model.soil.compute_soil`.
    low : float
        Crop coefficient out of the season. From `SoilOptions.kc`.
    high : float
        Crop coefficient at full cover. From `SoilOptions.kc`.
    months : tuple[int, int, int, int]
        Months of planting, full cover, start of drying and harvest, from `[model.soil.kc]`.

    Returns
    -------
    np.ndarray
        Crop coefficient of each day, (T,).
    """
    days = np.asarray(days, dtype="datetime64[D]")
    y0 = days.astype("datetime64[Y]").astype("datetime64[D]")
    y1 = (days.astype("datetime64[Y]") + np.timedelta64(1, "Y")).astype("datetime64[D]")
    pos = (days - y0).astype(np.float64) * YEAR_DAYS / (y1 - y0).astype(np.float64)
    return np.interp(
        pos,
        [_MONTH_START_DAY[m - 1] for m in months],
        [low, high, high, low],
        period=float(YEAR_DAYS),
    )


def full_soil(params: SoilParameters) -> SoilState:
    """Wet-winter start: soil store at ``ru_mm``, all other stores empty.

    Parameters
    ----------
    params : SoilParameters
        Kernel parameters of the columns. From `model.soil.soil_parameters`.

    Returns
    -------
    SoilState
        State with a full soil and the other stores empty.
    """
    zeros = np.zeros_like(params.ru_mm)
    return SoilState(params.ru_mm.copy(), zeros.copy(), zeros.copy(), zeros.copy())


def soil_step(
    state: SoilState,
    precipitation: np.ndarray,
    etp: np.ndarray,
    params: SoilParameters,
    *,
    kc: float | None = None,
    temperature: np.ndarray | None = None,
) -> tuple[SoilState, SoilDay]:
    """Advance snow, soil, transit and CN stores by one day across all columns (mm, mm/day).

    Parameters
    ----------
    state : SoilState
        Stores at the start of the day.
    precipitation : np.ndarray
        Precipitation of the day in mm. Set in `model.soil.compute_soil` or
        `model.soil_budget.basin_water`.
    etp : np.ndarray
        Potential evapotranspiration of the day in mm. Set in `model.soil.compute_soil` or
        `model.soil_budget.basin_water`.
    params : SoilParameters
        Kernel parameters of the columns. From `model.soil.soil_parameters`.
    kc : float | None, optional
        Crop coefficient of the day, None for the one of `params`.
    temperature : np.ndarray | None, optional
        Mean temperature of the day in degC, None without snow.

    Returns
    -------
    state : SoilState
        Stores at the end of the day.
    day : SoilDay
        Fluxes of the day per column area.

    Raises
    ------
    DataError
        When snow is enabled and no temperature is given (E206).
    """
    snow_mm = state.snow_mm if state.snow_mm is not None else np.zeros_like(state.soil_mm)
    if params.snow_melt_start_c is not None:
        if temperature is None:
            raise DataError(
                "snow is enabled but no daily temperature was supplied to soil_step", code="E206"
            )
        precipitation, snow_mm = snow_step(snow_mm, precipitation, temperature, params)

    ru_mm = params.ru_mm
    unsealed = 1.0 - params.impervious_fraction
    if params.curve_number is None:
        q_cn = np.zeros_like(precipitation)
    else:
        wetness = np.ones_like(precipitation)
        has_store = ru_mm > 0
        wetness[has_store] = np.clip(state.soil_mm[has_store] / ru_mm[has_store], 0.0, 1.0)
        retention = retention_mm(params.curve_number, wetness)
        q_cn = curve_number_runoff(precipitation, retention, params.initial_abstraction)

    infiltrating = precipitation - q_cn
    demand = (params.kc if kc is None else kc) * etp
    etr_soil, soil_mm, soil_excess = LAWS[params.method](
        state.soil_mm, (1.0 - params.bypass_fraction) * infiltrating, demand, ru_mm, params.alpha
    )
    soil_out = soil_excess + params.bypass_fraction * infiltrating
    inflow_transit = params.infiltration_ratio * soil_out
    quick = (1.0 - params.infiltration_ratio) * soil_out

    if params.transit_time_days == 0.0:
        outflow, transit_mm = inflow_transit, state.transit_mm
    else:
        outflow, transit_mm = route_linear_reservoir(
            inflow_transit, state.transit_mm, params.transit_time_days
        )
    cn_in = state.cn_storage_mm if state.cn_storage_mm is not None else np.zeros_like(q_cn)
    if params.runoff_time_days == 0.0:
        routed_q_cn, cn_storage_mm = q_cn, cn_in
    else:
        routed_q_cn, cn_storage_mm = route_linear_reservoir(q_cn, cn_in, params.runoff_time_days)

    runoff_cn, runoff_quick = unsealed * routed_q_cn, unsealed * quick
    day = SoilDay(
        etr=unsealed * etr_soil,
        residual_etp=unsealed * (demand - etr_soil),
        recharge=unsealed * outflow,
        runoff=params.impervious_fraction * precipitation + runoff_cn + runoff_quick,
        runoff_cn=runoff_cn,
        runoff_quick=runoff_quick,
    )
    return SoilState(soil_mm, transit_mm, cn_storage_mm=cn_storage_mm, snow_mm=snow_mm), day


def run_soil_balance(
    precipitation: np.ndarray,
    etp: np.ndarray,
    params: SoilParameters,
    initial: SoilState,
    *,
    runoff_cn_history_mm: np.ndarray | None = None,
    kc_by_day: np.ndarray | None = None,
    temperature: np.ndarray | None = None,
) -> SoilFluxes:
    """Integrate the daily soil water balance over ``(T, N)`` precipitation and ETP (mm/day).

    Parameters
    ----------
    precipitation : np.ndarray
        Precipitation of each day and column in mm/day, (T, N). Set in `model.soil.compute_soil`.
    etp : np.ndarray
        Potential evapotranspiration of each day and column in mm/day, (T, N). Set in
        `model.soil.compute_soil`.
    params : SoilParameters
        Kernel parameters of the columns. From `model.soil.soil_parameters`.
    initial : SoilState
        Stores before the first day. Set in `model.soil.column_balance`.
    runoff_cn_history_mm : np.ndarray | None, optional
        Runoff before the first day in mm, (T_h, N), None without any. Set in
        `model.soil.column_balance`.
    kc_by_day : np.ndarray | None, optional
        Crop coefficient of each day, (T,), None for a constant one. Set in
        `model.soil.compute_soil`.
    temperature : np.ndarray | None, optional
        Temperature in degC, (T, N), None without snow. Set in `model.soil.compute_soil`.

    Returns
    -------
    SoilFluxes
        Daily fluxes and storages.
    """
    shape = precipitation.shape
    buf = {
        f.name: np.empty(shape, dtype=np.float64)
        for f in fields(SoilFluxes)
        if f.name != "end" and not f.name.endswith("_start")
    }
    buf["lag_storage"].fill(0.0)
    unsealed = 1.0 - params.impervious_fraction
    zeros = np.zeros_like(initial.soil_mm)
    initial_cn = initial.cn_storage_mm if initial.cn_storage_mm is not None else zeros
    initial_snow = initial.snow_mm if initial.snow_mm is not None else zeros

    state = initial
    for t in range(shape[0]):
        state, day = soil_step(
            state,
            precipitation[t],
            etp[t],
            params,
            kc=None if kc_by_day is None else float(kc_by_day[t]),
            temperature=None if temperature is None else temperature[t],
        )
        buf["etr"][t], buf["residual_etp"][t], buf["recharge"][t] = (
            day.etr,
            day.residual_etp,
            day.recharge,
        )
        buf["runoff"][t], buf["runoff_cn"][t], buf["runoff_quick"][t] = (
            day.runoff,
            day.runoff_cn,
            day.runoff_quick,
        )
        buf["soil_storage"][t] = unsealed * state.soil_mm
        buf["transit_storage"][t] = unsealed * state.transit_mm
        buf["cn_storage"][t] = unsealed * state.cn_storage_mm
        buf["snow_storage"][t] = state.snow_mm

    lag_start = np.zeros(shape[1], dtype=np.float64)
    if params.runoff_lag_days != 0.0:
        unlagged = buf["runoff_cn"]
        lagged = apply_runoff_lag(unlagged, params.runoff_lag_days, runoff_cn_history_mm)
        buf["runoff_cn"] = lagged
        buf["runoff"] = buf["runoff"] - unlagged + lagged
        # The lag store opens with the water still in transit in the spin-up history, so it
        # never goes negative and the budget closes on absolute values, not only differences.
        if runoff_cn_history_mm is not None:
            lag_start = transit_in_history(runoff_cn_history_mm, params.runoff_lag_days)
        buf["lag_storage"] = lag_start + np.cumsum(unlagged - lagged, axis=0)

    return SoilFluxes(
        **buf,
        soil_storage_start=unsealed * initial.soil_mm,
        transit_storage_start=unsealed * initial.transit_mm,
        cn_storage_start=unsealed * initial_cn,
        lag_storage_start=lag_start,
        snow_storage_start=initial_snow,
        end=state,
    )


def spinup_state(
    precipitation: np.ndarray,
    etp: np.ndarray,
    params: SoilParameters,
    *,
    settling: SoilSettling = SoilSettling(),
    kc_by_day: np.ndarray | None = None,
    temperature: np.ndarray | None = None,
) -> Spinup:
    """Repeat the weather of one cycle from a full soil until no store moves by `tolerance`.

    Parameters
    ----------
    precipitation : np.ndarray
        Precipitation of one cycle in mm/day, (T, N). Set in `model.soil.compute_soil` or
        `model.soil_budget.basin_water`.
    etp : np.ndarray
        Potential evapotranspiration of one cycle in mm/day, (T, N). Set in
        `model.soil.compute_soil` or `model.soil_budget.basin_water`.
    params : SoilParameters
        Kernel parameters of the columns. From `model.soil.soil_parameters`.
    settling : SoilSettling, optional
        Tolerance and most cycles, from `[model.soil.settling]`.
    kc_by_day : np.ndarray | None, optional
        Crop coefficient of each day of the cycle, None for a constant one. Set in
        `model.soil.column_balance` or `model.soil_budget.basin_water`.
    temperature : np.ndarray | None, optional
        Temperature of the cycle in degC, None without snow. Set in `model.soil.column_balance` or
        `model.soil_budget.basin_water`.

    Returns
    -------
    Spinup
        State after the last cycle with its settling diagnostics.
    """
    state = full_soil(params)
    previous = (state.soil_mm, state.transit_mm, state.cn_storage_mm, state.snow_mm)
    settled, change, cycles_run = np.zeros(params.ru_mm.shape, bool), float("inf"), 0
    last_soil, last_cn = np.empty_like(precipitation), np.empty_like(precipitation)
    for cycle in range(1, settling.max_cycles + 1):
        cycles_run = cycle
        for t in range(precipitation.shape[0]):
            state, day = soil_step(
                state,
                precipitation[t],
                etp[t],
                params,
                kc=None if kc_by_day is None else float(kc_by_day[t]),
                temperature=None if temperature is None else temperature[t],
            )
            last_soil[t], last_cn[t] = state.soil_mm, day.runoff_cn
        current = (state.soil_mm, state.transit_mm, state.cn_storage_mm, state.snow_mm)
        moved = np.max([np.abs(c - p) for c, p in zip(current, previous, strict=True)], axis=0)
        settled, change = moved < settling.tolerance, float(moved.max())
        if settled.all():
            break
        previous = current
    never_full = (params.ru_mm > 0) & np.all(last_soil < params.ru_mm - RU_TOLERANCE_MM, axis=0)
    return Spinup(state, cycles_run, settled, change, never_full, last_cn)


# -- gridded driver and forcing guards ------------------------------------------------------


def guard_forcing(
    values: np.ndarray, family: str, days: np.ndarray, limits: WeatherLimits = WeatherLimits()
) -> None:
    """Refuse missing, negative or physically implausible ``(T, N)`` daily climate arrays.

    Parameters
    ----------
    values : np.ndarray
        Daily values of the columns, (T, N), in mm/day or degC. Set in `model.etp.etp_on_grid` or
        `model.soil.compute_soil`.
    family : str
        Data family, a section name of `[data]` such as "precipitation", "pet" or "temperature".
    days : np.ndarray
        Day of each row, named in the refusals. Set in `model.soil.compute_soil` or
        `pipeline.data.computed_pet`.
    limits : WeatherLimits, optional
        Bounds on the weather.

    Raises
    ------
    DataError
        When values are missing, negative or implausible (E201).
    """
    sec = f"[data.{family}]"

    def first(m: np.ndarray) -> str:
        """Name the first day where the mask is true.

        Parameters
        ----------
        m : np.ndarray
            Boolean mask, (T, N). Set in `model.soil.guard_forcing`.

        Returns
        -------
        str
            Date as YYYY-MM-DD.
        """
        return str(np.datetime_as_string(np.asarray(days)[int(np.argwhere(m)[0][0])], unit="D"))

    if np.isnan(values).any():
        m = np.isnan(values)
        raise DataError(
            f"{sec} has {int(m.sum())} missing values (first {first(m)}); fill gaps", code="E201"
        )
    if family == "temperature":
        lo, hi = float(values.min()), float(values.max())
        if lo < limits.min_temperature or hi > limits.max_temperature:
            raise DataError(
                f"{sec} spans {lo:g} to {hi:g} degC (likely kelvin); convert to degC", code="E201"
            )
        return
    if (values < 0).any():
        m = values < 0
        raise DataError(
            f"{sec} has {int(m.sum())} negative values (first {first(m)}); check unit", code="E201"
        )
    peak = float(values.max())
    if family == "precipitation" and len(values) >= YEAR_DAYS and peak < limits.min_peak_rain:
        raise DataError(
            f"{sec} never exceeds {peak:g} mm/day over {len(values)} days; check unit", code="E201"
        )
    limit = limits.max_rain if family == "precipitation" else limits.max_pet
    if family in ("precipitation", "pet") and peak > limit:
        raise DataError(
            f"{sec} peaks at {peak:g} mm/day on {first(values == peak)}, above {limit:g}; check unit",
            code="E201",
        )


def soil_parameters(
    options: SoilOptions, ru_mm: np.ndarray, columns: SoilColumns | None = None
) -> SoilParameters:
    """Assemble ``SoilParameters`` from ``options``, overriding scalars with any column rasters.

    Parameters
    ----------
    options : SoilOptions
        Options of `[model.soil]`.
    ru_mm : np.ndarray
        Capacity of each column in mm. Set in `model.soil.column_balance` or
        `model.soil_budget.basin_water`.
    columns : SoilColumns | None, optional
        Columns whose map values replace the scalar options, None to use the options. From
        `SoilProduct.columns` or set in `model.soil.compute_soil`.

    Returns
    -------
    SoilParameters
        Kernel parameters.
    """
    col_imp = None if columns is None else columns.impervious
    col_cn = None if columns is None else columns.curve_number
    col_ir = None if columns is None else columns.infiltration_ratio
    snow = options.snow
    return SoilParameters(
        ru_mm=np.asarray(ru_mm, dtype=np.float64),
        alpha=options.alpha,
        kc=1.0 if isinstance(options.kc, SeasonalKc) else options.kc,
        impervious_fraction=options.impervious_fraction if col_imp is None else col_imp,
        bypass_fraction=options.bypass_fraction,
        transit_time_days=options.transit_time,
        curve_number=options.curve_number if col_cn is None else col_cn,
        initial_abstraction=options.initial_abstraction,
        infiltration_ratio=options.infiltration_ratio if col_ir is None else col_ir,
        runoff_time_days=options.runoff_time,
        runoff_lag_days=options.runoff_lag,
        method=options.method,
        snow_melt_start_c=None if snow is None else snow.melt_start,
        snow_melt_full_c=None if snow is None else snow.melt_full,
    )


def mean_capacity_mm(options: SoilOptions, columns: SoilColumns) -> float:
    """Basin mean available water capacity (mm): the written one, else the mean of the map.

    Parameters
    ----------
    options : SoilOptions
        Options of `[model.soil]`.
    columns : SoilColumns
        Soil columns, whose raster mean is read when no depth is written. From `SoilProduct.columns`
        or set in `model.soil.compute_soil`.

    Returns
    -------
    float
        Basin mean capacity in mm.
    """
    return columns.raster_mean_mm if options.capacity_mm is None else options.capacity_mm


def column_balance(
    options: SoilOptions,
    columns: SoilColumns,
    precipitation: np.ndarray,
    etp: np.ndarray,
    *,
    kc_by_day: np.ndarray | None,
    temperature: np.ndarray | None,
) -> tuple[SoilParameters, Spinup | None, SoilFluxes | None]:
    """Spin up and integrate the ``(T, N)`` columns; no fluxes when the spin-up does not settle.

    Parameters
    ----------
    options : SoilOptions
        Options of `[model.soil]`.
    columns : SoilColumns
        Soil columns of the forcing grid. Set in `model.soil.compute_soil`.
    precipitation : np.ndarray
        Precipitation of each day and column in mm/day, (T, N). Set in `model.soil.compute_soil`.
    etp : np.ndarray
        Potential evapotranspiration of each day and column in mm/day, (T, N). Set in
        `model.soil.compute_soil`.
    kc_by_day : np.ndarray | None
        Crop coefficient of each day, None for a constant one. Set in `model.soil.compute_soil`.
    temperature : np.ndarray | None
        Temperature in degC, (T, N), None without snow. Set in `model.soil.compute_soil`.

    Returns
    -------
    params : SoilParameters
        Kernel parameters.
    spun : Spinup | None
        Spin-up result, None with `spinup = "none"`.
    fluxes : SoilFluxes | None
        Daily fluxes, None when the spin-up does not settle.
    """
    params = soil_parameters(
        options, mean_capacity_mm(options, columns) * columns.ru_shape, columns
    )
    if options.spinup == "none":
        initial, spun = full_soil(params), None
    else:
        cycle = slice(options.settling.cycle_days)
        spun = spinup_state(
            precipitation[cycle],
            etp[cycle],
            params,
            settling=options.settling,
            kc_by_day=None if kc_by_day is None else kc_by_day[cycle],
            temperature=None if temperature is None else temperature[cycle],
        )
        if not spun.settled.all():
            return params, spun, None
        initial = spun.state
    fluxes = run_soil_balance(
        precipitation,
        etp,
        params,
        initial,
        runoff_cn_history_mm=None if spun is None else spun.last_cycle_runoff_cn,
        kc_by_day=kc_by_day,
        temperature=temperature,
    )
    return params, spun, fluxes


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
    limits: WeatherLimits = WeatherLimits(),
) -> SoilProduct:
    """Run the daily soil balance on ``(T, ny, nx)`` grids (mm/day, degC) and return gridded fluxes.

    Parameters
    ----------
    precipitation : np.ndarray
        Precipitation grids in mm/day, (T, ny, nx). From `model.soil.weather_grids`.
    etp : np.ndarray
        Potential evapotranspiration grids in mm/day, (T, ny, nx). From `model.soil.weather_grids`.
    options : SoilOptions
        Options of `[model.soil]`.
    days : np.ndarray
        Day of each grid. Set in `model.soil.soil_of`.
    x : np.ndarray
        Easting of the pixel centres, in `crs`. From `model.soil.weather_grids`.
    y : np.ndarray
        Northing of the pixel centres, in `crs`. From `model.soil.weather_grids`.
    crs : str
        CRS of the forcing grid. From `Site.crs`.
    bbox : tuple[float, float, float, float] | None, optional
        Extent (xmin, ymin, xmax, ymax) that gives the cell size of a 1x1 grid, None otherwise. From
        `Site.bounds`.
    temperature : np.ndarray | None, optional
        Temperature grids in degC, (T, ny, nx), None without any. Set in `model.soil.soil_of`.
    capacity : Raster | None, optional
        Raster of available water capacity in mm, None for a uniform capacity. From
        `model.soil._capacity_raster`.
    outline : object | None, optional
        Catchment polygon (shapely), None for equal cell weights. Set in `model.soil.soil_of`.
    maps : dict[str, Raster] | None, optional
        Soil maps by family name, None for none. Set in `model.soil.soil_of`.
    limits : WeatherLimits, optional
        Bounds on the weather. From `Given.options` or `Prepared.project`.

    Returns
    -------
    SoilProduct
        Gridded fluxes and the column diagnostics.

    Raises
    ------
    ConfigError
        When the spin-up does not settle (E101).
    DataError
        When the shapes differ (E201), the temperature is missing (E206) or the forcing is
        implausible.
    """
    days = np.asarray(days, dtype="datetime64[ns]")
    n_days, ny, nx = precipitation.shape
    if etp.shape != precipitation.shape or len(days) != n_days:
        raise DataError(
            f"precipitation {precipitation.shape}, ETP {etp.shape} and days ({len(days)}) must match",
            code="E201",
        )
    if options.snow is not None and temperature is None:
        raise DataError(
            "[model.soil] enables snow but [data.temperature] is missing",
            code="E206",
        )
    n_cells = ny * nx
    precip = np.asarray(precipitation, dtype=np.float64).reshape(n_days, n_cells)
    etp_cells = np.asarray(etp, dtype=np.float64).reshape(n_days, n_cells)
    temp_cells = None
    if temperature is not None and options.snow is not None:
        temp_cells = np.asarray(temperature, dtype=np.float64).reshape(n_days, n_cells)
        guard_forcing(temp_cells, "temperature", days, limits)
    guard_forcing(precip, "precipitation", days, limits)
    guard_forcing(etp_cells, "pet", days, limits)

    weights = cell_weights(x, y, outline)
    columns = (
        uniform_columns(x, y, weights)
        if capacity is None
        else capacity_classes(capacity, x, y, crs, bbox, weights, outline, options.capacity.classes)
    )
    maps = maps or {}
    columns = with_maps(
        columns,
        {
            n: None if n not in maps else catchment_cell_means(maps[n], n, x, y, crs, bbox, outline)
            for n in SOILMAPS
        },
    )
    precip_cols, etp_cols = precip[:, columns.cell_index], etp_cells[:, columns.cell_index]
    temp_cols = None if temp_cells is None else temp_cells[:, columns.cell_index]
    kc_by_day = (
        seasonal_kc(days, options.kc.low, options.kc.high, options.kc.months)
        if isinstance(options.kc, SeasonalKc)
        else None
    )
    params, spun, fluxes = column_balance(
        options, columns, precip_cols, etp_cols, kc_by_day=kc_by_day, temperature=temp_cols
    )
    if fluxes is None:
        raise ConfigError(
            f"soil spin-up did not settle after {spun.cycles} cycles ({spun.last_change_mm:.2f} mm); "
            "set spinup = 'none', start on a wetter year or raise max_cycles in "
            "[model.soil.settling]",
            code="E101",
        )

    def to_grid(v: np.ndarray) -> np.ndarray:
        """Aggregate column values onto the forcing grid.

        Parameters
        ----------
        v : np.ndarray
            Value per day and column, (T, N). From `model.soil.column_balance`.

        Returns
        -------
        np.ndarray
            Values per day and pixel, (T, ny, nx).
        """
        return aggregate_to_cells(v, columns, n_cells).reshape(n_days, ny, nx)

    return SoilProduct(
        recharge=to_grid(fluxes.recharge),
        residual_etp=to_grid(fluxes.residual_etp),
        runoff=to_grid(fluxes.runoff),
        days=days,
        x=np.asarray(x),
        y=np.asarray(y),
        precipitation=precip_cols,
        etp=etp_cols,
        fluxes=fluxes,
        columns=columns,
        options=options,
        parameters=params,
        spinup_cycles=0 if spun is None else spun.cycles,
        never_full_columns=0 if spun is None else int(np.sum(spun.never_full)),
        crs=crs,
        temperature=temp_cols,
        kc_by_day=kc_by_day,
    )


def _capacity_raster(loaded: dict[str, Loaded], options: SoilOptions) -> Raster | None:
    """Capacity raster from `[data.maps]` when `capacity.map` is named, else `[data.soil_capacity]`.

    Parameters
    ----------
    loaded : dict[str, Loaded]
        Loaded data by section name of `[data]`.
    options : SoilOptions
        Options of `[model.soil]`.

    Returns
    -------
    Raster | None
        Capacity raster, None when there is none.

    Raises
    ------
    ConfigError
        When the map named by `capacity.map` is not declared (E101).
    """
    if options.capacity.map is not None:
        item = loaded.get("maps")
        found = {r.name: r for r in (item.rasters if item is not None else ())}
        if options.capacity.map not in found:
            raise ConfigError(
                f"[model.soil] reads capacity map {options.capacity.map!r}, declare it under [data.maps]",
                code="E101",
            )
        return found[options.capacity.map]
    capacity = loaded.get("soil_capacity")
    return capacity.rasters[0] if capacity is not None and capacity.rasters else None


def soil_of(
    loaded: dict[str, Loaded],
    options: SoilOptions,
    time: TimeAxis,
    site: Site,
    limits: WeatherLimits = WeatherLimits(),
) -> SoilProduct:
    """The daily soil balance of `options` on the loaded weather, over the days of the run.

    Parameters
    ----------
    loaded : dict[str, Loaded]
        Loaded data by section name of `[data]`.
    options : SoilOptions
        Options of `[model.soil]`.
    time : TimeAxis
        Periods of the run. From `Given.time` or `pipeline.prepare.time_of`.
    site : Site
        Site whose CRS, bounds and watershed place the columns, from `pipeline.site.site_of`.
    limits : WeatherLimits, optional
        Bounds on the weather. From `Given.options` or `Prepared.project`.

    Returns
    -------
    SoilProduct
        Daily soil balance over the days of the run.
    """
    first = np.asarray(time.start, dtype="datetime64[D]")
    days = np.arange(first, np.asarray(time.ends[-1], dtype="datetime64[D]"))
    precipitation, etp, temperature = weather_grids(loaded, days, site.crs, options.pixel_tolerance)
    maps = {n: loaded[n].rasters[0] for n in SOILMAPS if n in loaded and loaded[n].rasters}
    return compute_soil(
        precipitation.values,
        etp.values,
        options,
        days,
        precipitation.x,
        precipitation.y,
        site.crs,
        bbox=site.bounds,
        temperature=None if temperature is None else temperature.values,
        capacity=_capacity_raster(loaded, options),
        outline=(site.polygons or {}).get("watershed"),
        maps=maps or None,
        limits=limits,
    )


def weather_grids(
    loaded: dict[str, Loaded], days: np.ndarray, crs: str, pixel_tolerance: float = 1.0
) -> tuple[Gridded, Gridded, Gridded | None]:
    """The rain, the ETP and the temperature on the days of the run, on the same pixels.

    The balance pairs them pixel by pixel and day by day, so another grid, another CRS or a
    missing day is refused. Two pixels are one when their centres agree within
    `pixel_tolerance` (m). The temperature is None when none is loaded.

    Parameters
    ----------
    loaded : dict[str, Loaded]
        Loaded data by section name of `[data]`.
    days : np.ndarray
        Days of the run. Set in `model.soil.soil_of`.
    crs : str
        CRS of the site, which each grid must have. From `Site.crs`.
    pixel_tolerance : float, optional
        Largest gap in m between pixel centres of one grid. From `SoilOptions.pixel_tolerance`.

    Returns
    -------
    rain : Gridded
        Precipitation grids on the days of the run.
    pet : Gridded
        Potential evapotranspiration grids on the same pixels.
    temperature : Gridded | None
        Temperature grids, None when none is loaded.

    Raises
    ------
    DataError
        When a grid is missing or doubled (E206) or the pixels differ (E209).
    """
    found: dict[str, Gridded] = {}
    for name in ("precipitation", "pet", "temperature"):
        grids = grids_of(loaded[name]) if name in loaded else []
        if len(grids) > 1:
            raise DataError(
                f"the soil balance reads one grid of {name} and [data.{name}] loaded "
                f"{len(grids)}, keep one source",
                code="E206",
            )
        if grids:
            refuse_other_crs(name, grids[0].crs, crs, "the grid of")
            found[name] = _on_run_days(name, grids[0], days)
        elif name != "temperature":
            raise DataError(f"the soil balance needs a [data.{name}] grid, load one", code="E206")
    rain = found["precipitation"]
    for name, grid in found.items():
        for axis in ("x", "y"):
            own, other = getattr(rain, axis), getattr(grid, axis)
            if own.shape != other.shape or not np.allclose(
                own, other, rtol=0.0, atol=pixel_tolerance
            ):
                raise DataError(
                    f"the grids of precipitation and {name} differ along {axis}, load both "
                    "from one product",
                    code="E209",
                )
    return rain, found["pet"], found.get("temperature")


def _on_run_days(name: str, grid: Gridded, days: np.ndarray) -> Gridded:
    """The slices of a daily grid on the days of the run.

    Parameters
    ----------
    name : str
        Data family named in the refusal. Set in `model.soil.weather_grids`.
    grid : Gridded
        Daily grid with its time axis. Set in `model.soil.weather_grids`.
    days : np.ndarray
        Days of the run. Set in `model.soil.soil_of`.

    Returns
    -------
    Gridded
        Grid with one slice per day of the run.

    Raises
    ------
    DataError
        When the grid has no time axis or misses days (E206).
    """
    if grid.stamps is None:
        raise DataError(f"the grid of {name} carries no time axis, load a daily one", code="E206")
    have = grid.stamps.astype("datetime64[D]")
    row = np.minimum(np.searchsorted(have, days), have.size - 1)
    missing = days[have[row] != days]
    if missing.size:
        raise DataError(
            f"the grid of {name} covers {have[0]} to {have[-1]} and misses {missing.size} days "
            f"of the run, the first is {missing[0]}: load the whole window",
            code="E206",
        )
    return replace(grid, stamps=days, values=grid.values[row])


# -- registries -----------------------------------------------------------------------------

TRAITS = {"soil": ("model.soil", has_soil)}

RULES = {
    "refuse_the_soil_forcing_a_file_doubles_or_leaves_out": (
        ("model", "data"),
        refuse_the_soil_forcing_a_file_doubles_or_leaves_out,
    ),
    "refuse_a_soil_recharge_that_cannot_reach_the_streams": (
        ("model",),
        refuse_a_soil_recharge_that_cannot_reach_the_streams,
    ),
    "refuse_soil_precipitation_in_parts": (("model", "data"), refuse_soil_precipitation_in_parts),
    "refuse_a_soil_run_the_time_cannot_carry": (
        ("model", "run"),
        refuse_a_soil_run_the_time_cannot_carry,
    ),
    "refuse_a_comparison_the_run_cannot_make": (
        ("model", "data"),
        refuse_a_comparison_the_run_cannot_make,
    ),
    "refuse_a_soil_raster_without_the_soil": (
        ("model", "data"),
        refuse_a_soil_raster_without_the_soil,
    ),
    "refuse_a_soil_value_its_map_replaces": (
        ("model", "data"),
        refuse_a_soil_value_its_map_replaces,
    ),
}
