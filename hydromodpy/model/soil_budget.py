"""Water budget of a soil run: the yearly terms, other capacities, and the ru the gauge closes.

Over several years the water that leaves the soil, recharge plus runoff, matches what the
gauge measures, give or take the storage and the evaporation of the aquifer. It falls when
the capacity ``ru`` grows, so one ``ru`` closes that budget. It is found by a search on the
soil alone, without a groundwater model, so ``ru`` can be fixed before K and Sy are
calibrated. It is an effective capacity: it absorbs the biases of rain and gauge, hence the
spread over resampled years and the answer under a bias of each.

The numbers of this comparison are in `[model.soil.budget]`.

Depths in mm, rates in mm/day, yearly values in mm/year.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

from hydromodpy.model.climate import DAYS_PER_YEAR
from hydromodpy.model.soil import (
    SoilProduct,
    full_soil,
    mean_capacity_mm,
    soil_parameters,
    soil_step,
    spinup_state,
)
from hydromodpy.model.soil_laws import apply_runoff_lag
from hydromodpy.model.soil_options import SoilOptions


# %% the water of the basin
def basin_water(
    soil: SoilProduct,
    options: SoilOptions,
    ru_mm: Sequence[float] | None = None,
    rain_scale: Sequence[float] | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Daily basin recharge and runoff (mm/day), (T, K), of K trials on the weather of `soil`.

    A trial is a capacity of `ru_mm` (default: the one of `options`) under the rain times its
    factor of `rain_scale` (default 1). The trials run side by side in one pass. A trial whose
    spin-up does not settle is NaN: a number built on a soil state that never repeated would be
    wrong.

    Parameters
    ----------
    soil : SoilProduct
        Soil balance run that gives the weather and the columns, from `model.soil.soil_of`.
    options : SoilOptions
        Options of `[model.soil]`. From `SoilProduct.options` or set in
        `model.soil_budget.law_water`.
    ru_mm : Sequence[float] | None, optional
        Capacity of each trial in mm, None for the capacity of `options` alone. From
        `SoilBudget.capacities` or set in `model.soil_budget.ru_closing_budget`.
    rain_scale : Sequence[float] | None, optional
        Factor on the rain of each trial, None for 1. Set in `model.soil_budget.ru_closing_budget`.

    Returns
    -------
    recharge : np.ndarray
        Daily basin recharge in mm/day, (T, K), NaN for a trial whose spin-up does not settle.
    runoff : np.ndarray
        Daily basin runoff in mm/day, (T, K), NaN for a trial whose spin-up does not settle.
    """
    default = [mean_capacity_mm(options, soil.columns)] if ru_mm is None else ru_mm
    ru = np.asarray(default, dtype=float)
    scale = np.ones(ru.size) if rain_scale is None else np.asarray(rain_scale, dtype=float)
    columns, weights = soil.columns, soil.columns.basin_weight
    params = soil_parameters(options, ru[:, None] * columns.ru_shape, columns)

    def weather(day: slice | int):
        """Read the weather of a day or a slice of days for all trials.

        Parameters
        ----------
        day : slice | int
            Index of a day or a slice of days. Set in `model.soil_budget.basin_water`.

        Returns
        -------
        tuple
            Scaled rain, ETP, crop coefficient or None and temperature or None.
        """
        rain = scale[:, None] * soil.precipitation[day][..., None, :]
        kc = None if soil.kc_by_day is None else soil.kc_by_day[day]
        return rain, soil.etp[day], kc, None if soil.temperature is None else soil.temperature[day]

    state, settled, history = full_soil(params), np.ones(ru.size, bool), None
    if options.spinup != "none":
        rain, etp, kc, temperature = weather(slice(options.settling.cycle_days))
        spun = spinup_state(
            rain, etp, params, settling=options.settling, kc_by_day=kc, temperature=temperature
        )
        state, settled = spun.state, spun.settled.all(axis=1)
        history = spun.last_cycle_runoff_cn @ weights
    n_days = soil.precipitation.shape[0]
    recharge, runoff, runoff_cn = (np.empty((n_days, ru.size)) for _ in range(3))
    for t in range(n_days):
        rain, etp, kc, temperature = weather(t)
        state, day = soil_step(state, rain, etp, params, kc=kc, temperature=temperature)
        recharge[t], runoff[t] = day.recharge @ weights, day.runoff @ weights
        runoff_cn[t] = day.runoff_cn @ weights
    # the delay is the same for every column, so it applies to their mean
    runoff += apply_runoff_lag(runoff_cn, params.runoff_lag_days, history) - runoff_cn
    recharge[:, ~settled] = runoff[:, ~settled] = np.nan
    return recharge, runoff


def budget_terms(soil: SoilProduct) -> dict[str, float]:
    """Mean yearly basin water budget (mm/year) and the mean recharge of the summer (mm/day).

    Parameters
    ----------
    soil : SoilProduct
        Soil balance run, from `model.soil.soil_of`.

    Returns
    -------
    dict[str, float]
        Terms of the yearly budget in mm/year with `closure`, and `summer_recharge_mm_per_day` when
        the run has summer days.
    """
    weights = soil.columns.basin_weight
    f = soil.fluxes
    years = soil.precipitation.shape[0] / DAYS_PER_YEAR

    def yearly(daily: np.ndarray) -> float:
        """Compute the mean yearly basin total of a daily flux.

        Parameters
        ----------
        daily : np.ndarray
            Flux per day and column in mm/day, (T, N).

        Returns
        -------
        float
            Basin total in mm/year.
        """
        return float((daily @ weights).sum() / years)

    storage = sum(
        (getattr(f, f"{store}_storage")[-1] - getattr(f, f"{store}_storage_start")) @ weights
        for store in ("soil", "transit", "cn", "lag", "snow")
    )
    terms = {
        "precipitation": yearly(soil.precipitation),
        "etp": yearly(soil.etp),
        "etr": yearly(f.etr),
        "recharge": yearly(f.recharge),
        "runoff": yearly(f.runoff),
        "storage_change": float(storage / years),
        "unmet_etp": yearly(f.residual_etp),
    }
    terms["closure"] = (
        terms["precipitation"]
        - terms["etr"]
        - terms["recharge"]
        - terms["runoff"]
        - terms["storage_change"]
    )
    month = soil.days.astype("datetime64[M]").astype(int) % 12 + 1
    summer = np.isin(month, soil.options.budget.summer_months)
    if summer.any():
        terms["summer_recharge_mm_per_day"] = float((f.recharge @ weights)[summer].mean())
    return terms


def ru_ladder(soil: SoilProduct) -> list[dict[str, float | None]]:
    """Mean yearly basin recharge (mm/year) for other capacities, other parameters fixed.

    Parameters
    ----------
    soil : SoilProduct
        Soil balance run, from `model.soil.soil_of`.

    Returns
    -------
    list[dict[str, float | None]]
        One entry per capacity of `[model.soil.budget]` with `ru_mm` and `recharge_mm_per_year`,
        None when the spin-up does not settle.
    """
    years = soil.precipitation.shape[0] / DAYS_PER_YEAR
    capacities = soil.options.budget.capacities
    recharge, _ = basin_water(soil, soil.options, capacities)
    yearly = recharge.sum(axis=0) / years
    return [
        {"ru_mm": ru, "recharge_mm_per_year": float(value) if np.isfinite(value) else None}
        for ru, value in zip(capacities, yearly, strict=True)
    ]


# %% the capacity that closes the budget
@dataclass(frozen=True)
class RuClosure:
    """The capacity that closes the budget against the gauge, its spread, or why none.

    Parameters
    ----------
    ru_mm : float | None
        Capacity that closes the budget, in mm, None when there is none.
    years : int
        Number of calendar years gauged on `gauged_share` of their days.
    reason : str | None, optional
        Why `ru_mm` is None.
    band_mm : tuple[float, float] | None, optional
        `spread` percentiles of the capacity over resampled years, in mm.
    rain_minus_bias_mm : float | None, optional
        Capacity in mm when the rain is less by `bias`.
    rain_plus_bias_mm : float | None, optional
        Capacity in mm when the rain is more by `bias`.
    gauge_minus_bias_mm : float | None, optional
        Capacity in mm when the gauge is less by `bias`.
    gauge_plus_bias_mm : float | None, optional
        Capacity in mm when the gauge is more by `bias`.
    evaporation_shift_mm : float | None, optional
        Shift of the capacity in mm when `evaporation_step` is evaporated.
    """

    ru_mm: float | None
    years: int  # calendar years gauged on `gauged_share` of their days
    reason: str | None = None  # why ru_mm is None
    band_mm: tuple[float, float] | None = None  # `spread` percentiles over resampled years
    rain_minus_bias_mm: float | None = None  # ru when the rain is less by `bias`
    rain_plus_bias_mm: float | None = None
    gauge_minus_bias_mm: float | None = None
    gauge_plus_bias_mm: float | None = None
    evaporation_shift_mm: float | None = None  # shift of ru for `evaporation_step` evaporated


def _gauged_years(days: np.ndarray, gauged: np.ndarray, share: float) -> np.ndarray:
    """Calendar year of each gauged day of the years gauged on `share` of their days, else -1.

    Parameters
    ----------
    days : np.ndarray
        Dates of the run as datetime64[D]. Set in `model.soil_budget.ru_closing_budget`.
    gauged : np.ndarray
        Discharge of each day, NaN where the gauge has no value. Set in
        `pipeline.estimates.soil_report`.
    share : float
        Least share of its days a year must have a value on, `gauged_share` of
        `[model.soil.budget]`. From `SoilOptions.budget`.

    Returns
    -------
    np.ndarray
        Calendar year of each day of a well gauged year, else -1.
    """
    finite = np.isfinite(gauged)
    years = days.astype("datetime64[Y]")
    kept = np.full(days.size, -1)
    for year in np.unique(years):
        in_year = (years == year) & finite
        length = (
            (year + np.timedelta64(1, "Y")).astype("datetime64[D]") - year.astype("datetime64[D]")
        ).astype(int)
        if in_year.sum() >= share * length:
            kept[in_year] = year.astype(int) + 1970
    return kept


def _crossing(ru_mm: np.ndarray, water_out: np.ndarray, target: float) -> float | None:
    """The ru of the range `ru_mm` whose water out is `target`, linear between two steps.

    The water out falls when ru grows. The curve stops at the first ru whose spin-up does
    not settle (NaN). None when the target lies off the curve.

    Parameters
    ----------
    ru_mm : np.ndarray
        Capacities tried, in mm, increasing. Set in `model.soil_budget.ru_closing_budget`.
    water_out : np.ndarray
        Mean recharge plus runoff at each capacity in mm/day, NaN from the first spin-up that does
        not settle. Set in `model.soil_budget.ru_closing_budget`.
    target : float
        Gauged water in mm/day. Set in `model.soil_budget.ru_closing_budget`.

    Returns
    -------
    float | None
        Capacity in mm, linear between two steps, None when the target is off the curve.
    """
    unsettled = np.flatnonzero(np.isnan(water_out))
    curve = water_out[: unsettled[0]] if unsettled.size else water_out
    if curve.size < 2 or not curve[-1] <= target <= curve[0]:
        return None
    # np.interp reads an increasing abscissa, so the curve is read backwards
    return float(np.interp(target, curve[::-1], ru_mm[: curve.size][::-1]))


def ru_closing_budget(soil: SoilProduct, gauged: np.ndarray) -> RuClosure:
    """The ru that closes recharge + runoff against the gauge, with its spread.

    `gauged` is the discharge over the catchment (mm/day) on the days of `soil`, NaN
    where the gauge has no value. Only the gauged days of the well gauged years count.

    Parameters
    ----------
    soil : SoilProduct
        Soil balance run, from `model.soil.soil_of`.
    gauged : np.ndarray
        Discharge over the catchment in mm/day on the days of `soil`, NaN without a value. Set in
        `pipeline.estimates.soil_report`.

    Returns
    -------
    RuClosure
        Capacity with its spread, or the reason there is none.
    """
    numbers = soil.options.budget
    year_of_day = _gauged_years(soil.days.astype("datetime64[D]"), gauged, numbers.gauged_share)
    used = year_of_day >= 0
    years = np.unique(year_of_day[used])
    if years.size < numbers.gauged_years:
        reason = f"the gauge covers {years.size} year(s), {numbers.gauged_years} needed"
        return RuClosure(None, int(years.size), reason)
    target = float(gauged[used].mean())

    # The water of each year at every ru of the range, under the rain, then less and more rain.
    step, bias = numbers.capacity_step, numbers.bias
    ru_mm = np.arange(0.0, numbers.largest_capacity + 0.5 * step, step)
    n = ru_mm.size
    factors = np.repeat((1.0, 1.0 - bias, 1.0 + bias), n)
    out = np.add(*basin_water(soil, soil.options, np.tile(ru_mm, 3), factors))
    yearly_out = np.array([out[year_of_day == y].sum(axis=0) for y in years])
    yearly_gauge = np.array([gauged[year_of_day == y].sum() for y in years])
    yearly_days = np.array([(year_of_day == y).sum() for y in years])
    mean_out, dry_out, wet_out = np.split(yearly_out.sum(axis=0) / yearly_days.sum(), 3)
    ru = _crossing(ru_mm, mean_out, target)
    if ru is None:
        reason = (
            f"no ru up to {ru_mm[-1]:g} mm gives the gauged {target * DAYS_PER_YEAR:.0f} "
            "mm/year, check the rain and the catchment area"
        )
        return RuClosure(None, int(years.size), reason)

    rng = np.random.default_rng(numbers.random_seed)
    draws = []
    for _ in range(numbers.resamples):
        pick = rng.integers(0, years.size, years.size)
        drawn = yearly_days[pick].sum()
        value = _crossing(
            ru_mm, yearly_out[pick, :n].sum(axis=0) / drawn, yearly_gauge[pick].sum() / drawn
        )
        if value is not None:
            draws.append(value)
    shifted = _crossing(ru_mm, mean_out, target + numbers.evaporation_step / DAYS_PER_YEAR)
    return RuClosure(
        ru,
        int(years.size),
        band_mm=tuple(float(v) for v in np.percentile(draws, numbers.spread)) if draws else None,
        rain_minus_bias_mm=_crossing(ru_mm, dry_out, target),
        rain_plus_bias_mm=_crossing(ru_mm, wet_out, target),
        gauge_minus_bias_mm=_crossing(ru_mm, mean_out, (1.0 - bias) * target),
        gauge_plus_bias_mm=_crossing(ru_mm, mean_out, (1.0 + bias) * target),
        evaporation_shift_mm=None if shifted is None else shifted - ru,
    )


# %% the water of each store
def law_water(
    soil: SoilProduct, laws: tuple[str, ...]
) -> tuple[dict[str, tuple[np.ndarray, np.ndarray]], dict[str, str]]:
    """Daily basin recharge and runoff of each storage law on the same weather and ru.

    Parameters
    ----------
    soil : SoilProduct
        Soil balance run, from `model.soil.soil_of`.
    laws : tuple[str, ...]
        Names of the storage laws to run, keys of `LAWS`. From `RechargeEstimatesOptions.laws`.

    Returns
    -------
    water : dict[str, tuple[np.ndarray, np.ndarray]]
        Daily basin recharge and runoff in mm/day of each law that settles.
    skipped : dict[str, str]
        Reason each other law was left out.
    """
    water, skipped = {}, {}
    for law in laws:
        # model_copy keeps alpha written for a law that does not read it
        recharge, runoff = basin_water(soil, soil.options.model_copy(update={"method": law}))
        if np.isfinite(recharge).all():
            water[law] = recharge[:, 0], runoff[:, 0]
        else:
            skipped[law] = "its soil does not settle in the spin-up"
    return water, skipped
