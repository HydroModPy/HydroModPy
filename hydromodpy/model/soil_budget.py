"""Water budget of a soil run: the yearly terms, other capacities, and the ru the gauge closes.

Over several years the water that leaves the soil, recharge plus runoff, matches what the
gauge measures, give or take the storage and the evaporation of the aquifer. It falls when
the capacity ``ru`` grows, so one ``ru`` closes that budget. It is found by a search on the
soil alone, without a groundwater model, so ``ru`` can be fixed before K and Sy are
calibrated. It is an effective capacity: it absorbs the biases of rain and gauge, hence the
spread over resampled years and the answer under a 5 % bias of each.

Depths in mm, rates in mm/day, yearly values in mm/year.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

from hydromodpy.model.climate import DAYS_PER_YEAR
from hydromodpy.model.soil import (
    YEAR_DAYS,
    SoilProduct,
    full_soil,
    mean_capacity_mm,
    soil_parameters,
    soil_step,
    spinup_state,
)
from hydromodpy.model.soil_laws import apply_runoff_lag
from hydromodpy.model.soil_options import SoilOptions

RU_LADDER_MM = (50.0, 100.0, 150.0, 200.0, 250.0)  # common capacities of the French soil maps
RU_RANGE_MM = np.arange(0.0, 1001.0, 10.0)  # searched range, the curve is linear within 10 mm
MIN_GAUGED_YEARS = 2  # one year says nothing about a multi-year budget
GAUGED_SHARE_OF_A_YEAR = 0.9
RESAMPLES = 1000
BIAS = 0.05  # relative bias of rain or gauge the answer is tried against
EVAPORATION_STEP_MM = 10.0  # mm/year of water-table evaporation, to show its weight on ru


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
    """
    default = [mean_capacity_mm(options, soil.columns)] if ru_mm is None else ru_mm
    ru = np.asarray(default, dtype=float)
    scale = np.ones(ru.size) if rain_scale is None else np.asarray(rain_scale, dtype=float)
    columns, weights = soil.columns, soil.columns.basin_weight
    params = soil_parameters(options, ru[:, None] * columns.ru_shape, columns)

    def weather(day: slice | int):
        rain = scale[:, None] * soil.precipitation[day][..., None, :]
        kc = None if soil.kc_by_day is None else soil.kc_by_day[day]
        return rain, soil.etp[day], kc, None if soil.temperature is None else soil.temperature[day]

    state, settled, history = full_soil(params), np.ones(ru.size, bool), None
    if options.spinup != "none":
        rain, etp, kc, temperature = weather(slice(YEAR_DAYS))
        spun = spinup_state(rain, etp, params, kc_by_day=kc, temperature=temperature)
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
    """Mean yearly basin water budget (mm/year) and the July-September recharge (mm/day)."""
    weights = soil.columns.basin_weight
    f = soil.fluxes
    years = soil.precipitation.shape[0] / DAYS_PER_YEAR

    def yearly(daily: np.ndarray) -> float:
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
    summer = np.isin(month, (7, 8, 9))
    if summer.any():
        terms["summer_recharge_mm_per_day"] = float((f.recharge @ weights)[summer].mean())
    return terms


def ru_ladder(soil: SoilProduct) -> list[dict[str, float | None]]:
    """Mean yearly basin recharge (mm/year) for other capacities, other parameters fixed."""
    years = soil.precipitation.shape[0] / DAYS_PER_YEAR
    recharge, _ = basin_water(soil, soil.options, RU_LADDER_MM)
    yearly = recharge.sum(axis=0) / years
    return [
        {"ru_mm": ru, "recharge_mm_per_year": float(value) if np.isfinite(value) else None}
        for ru, value in zip(RU_LADDER_MM, yearly, strict=True)
    ]


@dataclass(frozen=True)
class RuClosure:
    """The capacity that closes the budget against the gauge, its spread, or why none."""

    ru_mm: float | None
    years: int  # calendar years gauged on 90 % of their days
    reason: str | None = None  # why ru_mm is None
    band_mm: tuple[float, float] | None = None  # 5 and 95 % over resampled years
    rain_minus_5_mm: float | None = None
    rain_plus_5_mm: float | None = None
    gauge_minus_5_mm: float | None = None
    gauge_plus_5_mm: float | None = None
    per_10_mm_evaporation_mm: float | None = None  # shift of ru for 10 mm/year evaporated


def _gauged_years(days: np.ndarray, gauged: np.ndarray) -> np.ndarray:
    """Calendar year of each gauged day of the years gauged on 90 %, -1 elsewhere."""
    finite = np.isfinite(gauged)
    years = days.astype("datetime64[Y]")
    kept = np.full(days.size, -1)
    for year in np.unique(years):
        in_year = (years == year) & finite
        length = (
            (year + np.timedelta64(1, "Y")).astype("datetime64[D]") - year.astype("datetime64[D]")
        ).astype(int)
        if in_year.sum() >= GAUGED_SHARE_OF_A_YEAR * length:
            kept[in_year] = year.astype(int) + 1970
    return kept


def _crossing(water_out: np.ndarray, target: float) -> float | None:
    """The ru of `RU_RANGE_MM` whose water out is `target`, linear between two steps.

    The water out falls when ru grows. The curve stops at the first ru whose spin-up does
    not settle (NaN). None when the target lies off the curve.
    """
    unsettled = np.flatnonzero(np.isnan(water_out))
    curve = water_out[: unsettled[0]] if unsettled.size else water_out
    if curve.size < 2 or not curve[-1] <= target <= curve[0]:
        return None
    # np.interp reads an increasing abscissa, so the curve is read backwards
    return float(np.interp(target, curve[::-1], RU_RANGE_MM[: curve.size][::-1]))


def ru_closing_budget(soil: SoilProduct, gauged: np.ndarray) -> RuClosure:
    """The ru that closes recharge + runoff against the gauge, with its spread.

    `gauged` is the discharge over the catchment (mm/day) on the days of `soil`, NaN
    where the gauge has no value. Only the gauged days of the well gauged years count.
    """
    year_of_day = _gauged_years(soil.days.astype("datetime64[D]"), gauged)
    used = year_of_day >= 0
    years = np.unique(year_of_day[used])
    if years.size < MIN_GAUGED_YEARS:
        reason = f"the gauge covers {years.size} year(s), {MIN_GAUGED_YEARS} needed"
        return RuClosure(None, int(years.size), reason)
    target = float(gauged[used].mean())

    # The water of each year at every ru of the range, under the rain, 5 % less and 5 % more.
    n = RU_RANGE_MM.size
    factors = np.repeat((1.0, 1.0 - BIAS, 1.0 + BIAS), n)
    out = np.add(*basin_water(soil, soil.options, np.tile(RU_RANGE_MM, 3), factors))
    yearly_out = np.array([out[year_of_day == y].sum(axis=0) for y in years])
    yearly_gauge = np.array([gauged[year_of_day == y].sum() for y in years])
    yearly_days = np.array([(year_of_day == y).sum() for y in years])
    mean_out, dry_out, wet_out = np.split(yearly_out.sum(axis=0) / yearly_days.sum(), 3)
    ru = _crossing(mean_out, target)
    if ru is None:
        reason = (
            f"no ru up to {RU_RANGE_MM[-1]:g} mm gives the gauged {target * DAYS_PER_YEAR:.0f} "
            "mm/year, check the rain and the catchment area"
        )
        return RuClosure(None, int(years.size), reason)

    rng = np.random.default_rng(0)  # fixed, so a run gives the same band twice
    draws = []
    for _ in range(RESAMPLES):
        pick = rng.integers(0, years.size, years.size)
        drawn = yearly_days[pick].sum()
        value = _crossing(
            yearly_out[pick, :n].sum(axis=0) / drawn, yearly_gauge[pick].sum() / drawn
        )
        if value is not None:
            draws.append(value)
    shifted = _crossing(mean_out, target + EVAPORATION_STEP_MM / DAYS_PER_YEAR)
    return RuClosure(
        ru,
        int(years.size),
        band_mm=tuple(float(v) for v in np.percentile(draws, (5, 95))) if draws else None,
        rain_minus_5_mm=_crossing(dry_out, target),
        rain_plus_5_mm=_crossing(wet_out, target),
        gauge_minus_5_mm=_crossing(mean_out, (1.0 - BIAS) * target),
        gauge_plus_5_mm=_crossing(mean_out, (1.0 + BIAS) * target),
        per_10_mm_evaporation_mm=None if shifted is None else shifted - ru,
    )


def law_water(
    soil: SoilProduct, laws: tuple[str, ...]
) -> tuple[dict[str, tuple[np.ndarray, np.ndarray]], dict[str, str]]:
    """Daily basin recharge and runoff of each storage law on the same weather and ru."""
    water, skipped = {}, {}
    for law in laws:
        # model_copy keeps alpha written for a law that does not read it
        recharge, runoff = basin_water(soil, soil.options.model_copy(update={"method": law}))
        if np.isfinite(recharge).all():
            water[law] = recharge[:, 0], runoff[:, 0]
        else:
            skipped[law] = "its soil does not settle in the spin-up"
    return water, skipped
