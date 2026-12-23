"""Independent catchment recharge estimates (ESPERE, Lanini et al. 2016, BRGM RP-69538-FR).

Computes reference recharge estimates from meteorology, stream gauging, or piezometry to set
beside the groundwater model:
- Turc (1954): P_eff = P * (1 - 1 / sqrt(0.9 + (P / L)^2)), L = 300 + 25 T + 0.05 T^3 (mm);
- Guttman & Zuckerman (1995): piecewise-linear annual recharge from precipitation (mm);
- Kessler (1967): cubic polynomial of corrected Jan-Apr precipitation share (mm);
- Wallingford (Gustard et al. 1992), Chapman & Maxwell (1996), Eckhardt (2005): baseflow
  separation on daily specific discharge (mm/day);
- Water-table fluctuation (Healy & Cook 2002): R = 1000 * Sy * (dh_rise + dh_recession) (mm);
- Closing factor (Abhervé 2022, eq. 12): mean(Q_gauge) / mean(R + Q_runoff) over their common days.

The coefficients of these laws stay in the code. How much of a record they ask for is in
`[model.recharge_estimates.gaps]`, and how a recession is found is beside each method.

`estimate_recharge` runs the selected methods on the loaded data and returns long rows
(method, station, year, month, quantity, value, unit). These numbers are set beside the run;
the model never reads them.

Depths are in mm, discharge in mm/day, heads in m, and temperatures in degC.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from typing import Literal

import numpy as np
import pandas as pd
from pydantic import field_validator, model_validator

from hydromodpy.data.source import Loaded, Record
from hydromodpy.errors import DataError
from hydromodpy.model.climate import (
    DAYS_PER_YEAR,
    basin_series,
    gauge_mm_per_day,
    on_each_day,
)
from hydromodpy.model.soil_laws import LAWS
from hydromodpy.model.soil_options import SoilOptions
from hydromodpy.options import Numbers, Options, dev, expert, needs, rises, user
from hydromodpy.scoring import wallingford
from hydromodpy.units import Length

KESSLER_MAX_CORRECTION = 15.0  # % correction when |CPR| >= 0.70 (Kessler 1967)
M_TO_MM = 1000.0  # metres to millimetres

KESSLER_STEPS = (
    (0.05, 0.0),
    (0.15, 1.0),
    (0.25, 2.0),
    (0.35, 3.0),
    (0.45, 4.0),
    (0.55, 5.0),
    (0.60, 7.0),
    (0.65, 10.0),
    (0.70, 13.0),
)  # upper |CPR| bounds and Kessler (1967) correction increments (%)


class GapRules(Numbers):
    """[model.recharge_estimates.gaps] how much of a record an estimate asks for."""

    discharge_gap: int = expert(
        3,
        ge=0,
        unit="days",
        description="Longest gap of a discharge record that is filled by a straight line. A longer "
        "one cuts the record in two.",
    )
    head_gap: int = expert(
        5,
        ge=0,
        unit="days",
        description="Longest gap of a groundwater level record that is filled by a straight line. "
        "It is longer than for a discharge, because a water table moves more slowly.",
    )
    shortest_piece: int = expert(
        10,
        ge=5,
        unit="days",
        description="Fewest days between two gaps for the days between them to be read.",
    )
    covered_share: float = expert(
        0.9,
        gt=0,
        le=1,
        unit="-",
        description="Share of its days a year or a month must hold to have a total. The total of a "
        "year is then its mean times its length.",
    )
    common_days: int = expert(
        365,
        ge=1,
        unit="days",
        description="Fewest days the gauge and the run must share for the closing factor. Fewer "
        "than a year would compare one season only.",
    )


class RecessionSearch(Numbers):
    """[model.recharge_estimates.wtf.recession] how the falls of a water table are found.

    Each fall is taken as an exponential, and drawn on to the next rise to give the water the
    table would have lost without the rain.
    """

    head_noise: Length = expert(
        0.01,
        ge=0,
        unit="m",
        description="Rise of the water table from one day to the next that does not end a fall: "
        "the noise of the sensor. A fall under twice this height is not read.",
    )
    shortest_fall: int = expert(
        6, ge=3, unit="days", description="Fewest days of a fall for an exponential to be fitted."
    )
    falling_days: int = dev(
        3,
        ge=2,
        unit="days",
        description="Fewest days on which the water table goes down inside a fall, for the fit.",
    )


# -- time-series preparation -------------------------------------------------------------


def daily_pieces(series: pd.Series, max_gap_days: int, shortest: int) -> list[pd.Series]:
    """Split a daily series at gaps > `max_gap_days`, linearly filling shorter internal gaps.

    A piece with fewer than `shortest` days of record is left out.

    Parameters
    ----------
    series : pd.Series
        Dated record of discharge or groundwater level.
    max_gap_days : int
        Longest gap in days that is filled by a straight line. From `GapRules.discharge_gap` or
        `GapRules.head_gap`.
    shortest : int
        Fewest days of record a piece must hold. From `GapRules.shortest_piece`.

    Returns
    -------
    list[pd.Series]
        Daily pieces in date order.
    """
    import pandas as pd

    series = series.dropna().sort_index()
    if series.empty:
        return []
    series.index = pd.DatetimeIndex(series.index).normalize()
    series = series.groupby(level=0).mean()
    full = series.reindex(pd.date_range(series.index[0], series.index[-1], freq="D"))
    missing = full.isna().to_numpy()
    pieces, start, t = [], 0, 0
    while t < missing.size:
        if not missing[t]:
            t += 1
            continue
        gap_start = t
        while t < missing.size and missing[t]:
            t += 1
        if t - gap_start > max_gap_days:
            pieces.append(full.iloc[start:gap_start])
            start = t
    pieces.append(full.iloc[start:])
    return [
        piece.interpolate(limit_area="inside")
        for piece in pieces
        if piece.notna().sum() >= shortest
    ]


def annual_totals(daily: pd.Series, gaps: GapRules = GapRules()) -> pd.Series:
    """Annual sums (mm) scaled to full years, for the years covered on `covered_share`.

    Parameters
    ----------
    daily : pd.Series
        Daily series in mm.
    gaps : GapRules, optional
        Coverage a year needs to have a total. From `RechargeEstimatesOptions.gaps` or set in
        `pipeline.estimates.soil_report`.

    Returns
    -------
    pd.Series
        Total of each covered year in mm, indexed by year.
    """
    import pandas as pd

    daily = daily.dropna()
    if daily.empty:
        return pd.Series(dtype=np.float64)
    years = daily.index.year
    counts = daily.groupby(years).size()
    length = pd.Series(
        [366 if calendar.isleap(int(y)) else 365 for y in counts.index], counts.index
    )
    kept = counts.index[counts >= gaps.covered_share * length]
    return (daily.groupby(years).mean() * length)[kept]


# -- meteorological estimators -----------------------------------------------------------


def turc(precipitation_mm: np.ndarray, temperature_c: np.ndarray) -> np.ndarray:
    """Annual effective rainfall (mm) from precipitation (mm) and temperature (degC, Turc 1954).

    Parameters
    ----------
    precipitation_mm : np.ndarray
        Annual precipitation, in mm.
    temperature_c : np.ndarray
        Annual mean air temperature, in degC.

    Returns
    -------
    np.ndarray
        Annual effective rainfall in mm, NaN where the capacity L is not positive.
    """
    capacity = 300.0 + 25.0 * temperature_c + 0.05 * temperature_c**3
    safe = np.where(capacity > 0, capacity, np.nan)  # L <= 0 below ~ -10 degC
    return precipitation_mm * (1.0 - 1.0 / np.sqrt(0.9 + (precipitation_mm / safe) ** 2))


def guttman_zuckerman(precipitation_mm: np.ndarray) -> np.ndarray:
    """Annual recharge (mm) by the three-segment relation of Guttman and Zuckerman (1995).

    Parameters
    ----------
    precipitation_mm : np.ndarray
        Annual precipitation, in mm.

    Returns
    -------
    np.ndarray
        Annual recharge in mm, never negative.
    """
    p = np.asarray(precipitation_mm, dtype=np.float64)
    recharge = np.where(
        p < 600.0, 0.45 * (p - 180.0), np.where(p < 1000.0, 0.88 * (p - 410.0), 0.97 * (p - 463.0))
    )
    return np.maximum(recharge, 0.0)


def kessler_correction(cpr: float) -> float:
    """Signed percentage correction to the Jan-Apr rainfall share (Kessler 1967).

    Parameters
    ----------
    cpr : float
        Relative anomaly of the September to December rain of the previous year. Set in
        `model.estimates.kessler`.

    Returns
    -------
    float
        Signed correction in percentage points.
    """
    for bound, step in KESSLER_STEPS:
        if abs(cpr) < bound:
            return float(np.sign(cpr)) * step
    return float(np.sign(cpr)) * KESSLER_MAX_CORRECTION


def kessler(
    precipitation_mm: np.ndarray, january_april_mm: np.ndarray, september_december_mm: np.ndarray
) -> np.ndarray:
    """Annual recharge (mm) from Jan-Apr share corrected by prior Sep-Dec anomaly (Kessler 1967).

    Parameters
    ----------
    precipitation_mm : np.ndarray
        Precipitation of consecutive years, in mm.
    january_april_mm : np.ndarray
        January to April precipitation of each year, in mm.
    september_december_mm : np.ndarray
        September to December precipitation of each year, in mm.

    Returns
    -------
    np.ndarray
        Annual recharge in mm, NaN for the first year.
    """
    autumn_mean = float(np.mean(september_december_mm))
    recharge = np.full(len(precipitation_mm), np.nan)
    for j in range(1, len(precipitation_mm)):
        cpr = (september_december_mm[j - 1] - autumn_mean) / autumn_mean
        mu = 100.0 * january_april_mm[j] / precipitation_mm[j] + kessler_correction(cpr)
        rate = 0.0003 * mu**3 - 0.0339 * mu**2 + 2.2778 * mu - 1.5758
        recharge[j] = rate * precipitation_mm[j] / 100.0
    return recharge


def weather_estimate(
    name: str,
    precipitation: pd.Series | None,
    temperature: pd.Series | None,
    gaps: GapRules = GapRules(),
) -> pd.Series:
    """Annual recharge or effective rainfall (mm) for weather formula `name` on daily series.

    Parameters
    ----------
    name : str
        Weather formula, `turc`, `guttman_zuckerman` or `kessler`.
    precipitation : pd.Series | None
        Daily precipitation in mm, from `model.climate.on_each_day`.
    temperature : pd.Series | None
        Daily air temperature in degC, from `model.climate.on_each_day`, read by `turc` only.
    gaps : GapRules, optional
        Coverage a year needs to have a total. From `RechargeEstimatesOptions.gaps`.

    Returns
    -------
    pd.Series
        Value of each year in mm, indexed by year.

    Raises
    ------
    DataError
        When a series is missing, or Kessler has fewer than two consecutive years (E206).
    ValueError
        When the name is not a weather estimator.
    """
    import pandas as pd

    if name not in WEATHER_ESTIMATORS:
        raise ValueError(
            f"{name!r} is not a weather estimator; expected one of {WEATHER_ESTIMATORS}."
        )
    if precipitation is None:
        raise DataError("No precipitation series loaded.", code="E206")
    rain = annual_totals(precipitation, gaps)
    if name == "guttman_zuckerman":
        return pd.Series(guttman_zuckerman(rain.to_numpy()), index=rain.index)
    if name == "turc":
        if temperature is None:
            raise DataError("No temperature series loaded.", code="E206")
        mean_t = temperature.groupby(temperature.index.year).mean().reindex(rain.index)
        return pd.Series(turc(rain.to_numpy(), mean_t.to_numpy()), index=rain.index).dropna()
    years = rain.index.to_numpy()
    month, by_year = precipitation.index.month, precipitation.index.year
    whole = precipitation.groupby(by_year).sum().reindex(years)
    spring = precipitation[month <= 4].groupby(by_year[month <= 4]).sum().reindex(years)
    autumn = precipitation[month >= 9].groupby(by_year[month >= 9]).sum().reindex(years)
    if years.size < 2 or not np.all(np.diff(years) == 1):
        raise DataError("Kessler requires at least two consecutive complete years.", code="E206")
    vals = kessler(whole.to_numpy(), spring.to_numpy(), autumn.to_numpy())
    return pd.Series(vals, index=rain.index).dropna()


@dataclass(frozen=True)
class SteadyRecharge:
    """Constant recharge `Record` (mm/day) and the annual values (mm) averaged to build it.

    Parameters
    ----------
    record : Record
        Constant recharge in mm/day over the window.
    yearly : pd.Series
        Annual values in mm that were averaged.
    """

    record: Record
    yearly: pd.Series


def computed_recharge(
    formula: str,
    precipitation: pd.Series | None,
    temperature: pd.Series | None,
    window: tuple,
    gaps: GapRules = GapRules(),
) -> SteadyRecharge:
    """Compute steady recharge `Record` (mm/day) over `window` as `mean(yearly) / 365.25`.

    Parameters
    ----------
    formula : str
        Weather formula, from `[data.recharge]`.
    precipitation : pd.Series | None
        Daily precipitation in mm, from `model.climate.on_each_day`.
    temperature : pd.Series | None
        Daily air temperature in degC, from `model.climate.on_each_day`, None if not loaded.
    window : tuple
        Start and end dates of the recharge. Set in `pipeline.data._formula_recharge`.
    gaps : GapRules, optional
        Coverage a year needs to have a total.

    Returns
    -------
    SteadyRecharge
        Constant recharge and its annual values.

    Raises
    ------
    DataError
        When the formula does not read the weather or the window has no complete year (E201), or a
        series is missing (E206).
    """
    import pandas as pd

    start, end = (pd.Timestamp(t) for t in window)

    def cut(series: pd.Series | None) -> pd.Series | None:
        """Cut a series to the window.

        Parameters
        ----------
        series : pd.Series | None
            Daily series, None when not loaded. From `model.climate.on_each_day`.

        Returns
        -------
        pd.Series | None
            Samples inside the window, None for None.
        """
        if series is None:
            return None
        return series[(series.index >= start.normalize()) & (series.index <= end)]

    if formula not in WEATHER_ESTIMATORS:
        raise DataError(
            f"[data.recharge] formula = {formula!r} does not read the weather; pick one of "
            f"{', '.join(WEATHER_ESTIMATORS)}",
            code="E201",
        )
    yearly = weather_estimate(formula, cut(precipitation), cut(temperature), gaps)
    if yearly.empty:
        raise DataError(
            f"[data.recharge] formula={formula!r} yielded no complete year in "
            f"{start.date()}..{end.date()}; widen [run] start and end.",
            code="E201",
        )
    days = pd.date_range(start.normalize(), end.normalize(), freq="D")
    record = Record(
        stamps=days.values.astype("datetime64[s]"),
        values=np.full(days.size, float(yearly.mean()) / DAYS_PER_YEAR),
        unit="mm/day",
        source=formula,
        variable="recharge",
    )
    return SteadyRecharge(record, yearly)


# -- hydrograph baseflow filters and closing factor --------------------------------------


def chapman_maxwell(discharge: np.ndarray, k: float, first_days: int) -> np.ndarray:
    """Baseflow (mm/day) by the one-parameter recursive filter of Chapman and Maxwell (1996).

    It starts from the lowest discharge of the `first_days`.

    Parameters
    ----------
    discharge : np.ndarray
        Daily specific discharge, in mm/day, without gaps.
    k : float
        Daily recession constant.
    first_days : int
        Days whose lowest discharge starts the baseflow.

    Returns
    -------
    np.ndarray
        Daily baseflow in mm/day.
    """
    q = np.asarray(discharge, dtype=np.float64)
    baseflow = np.empty_like(q)
    baseflow[0] = float(np.min(q[:first_days]))
    for t in range(1, q.size):
        baseflow[t] = min(q[t], (k * baseflow[t - 1] + (1.0 - k) * q[t]) / (2.0 - k))
    return baseflow


def eckhardt(discharge: np.ndarray, k: float, bfi_max: float, first_days: int) -> np.ndarray:
    """Baseflow (mm/day) by the two-parameter recursive filter of Eckhardt (2005).

    It starts from the lowest discharge of the `first_days`.

    Parameters
    ----------
    discharge : np.ndarray
        Daily specific discharge, in mm/day, without gaps.
    k : float
        Daily recession constant.
    bfi_max : float
        Largest baseflow index the filter may give.
    first_days : int
        Days whose lowest discharge starts the baseflow.

    Returns
    -------
    np.ndarray
        Daily baseflow in mm/day.
    """
    q = np.asarray(discharge, dtype=np.float64)
    baseflow = np.empty_like(q)
    baseflow[0] = float(np.min(q[:first_days]))
    for t in range(1, q.size):
        baseflow[t] = min(
            q[t],
            ((1.0 - bfi_max) * k * baseflow[t - 1] + (1.0 - k) * bfi_max * q[t])
            / (1.0 - k * bfi_max),
        )
    return baseflow


def recession_constant(discharge: np.ndarray, *, min_days: int, skip_days: int) -> float:
    """Daily recession constant k = exp(mean(d ln Q / dt)) from falling stretches, or NaN.

    Parameters
    ----------
    discharge : np.ndarray
        Daily specific discharge, without gaps. Set in `model.estimates._baseflow_rows`.
    min_days : int
        Fewest days of a fall for it to be read. Set in `model.estimates._baseflow_rows`.
    skip_days : int
        First days of each fall left out. Set in `model.estimates._baseflow_rows`.

    Returns
    -------
    float
        Recession constant, NaN when no fall is long enough.
    """
    q = np.asarray(discharge, dtype=np.float64)
    falling = np.diff(q) < 0
    slopes: list[float] = []
    start = None
    for t, down in enumerate(np.append(falling, False)):
        if down and start is None:
            start = t
        elif not down and start is not None:
            if t - start >= min_days and np.all(q[start : t + 1] > 0):
                segment = np.log(q[start + skip_days : t + 1])
                if segment.size >= 2:
                    slopes.append(float(np.mean(np.diff(segment))))
            start = None
    return float(np.exp(np.mean(slopes))) if slopes else float("nan")


def wallingford_baseflow(
    gauge: pd.Series, gaps: GapRules = GapRules()
) -> tuple[list[pd.Series], pd.Series, pd.Series]:
    """Return `(pieces, baseflow, yearly_bfi)` using the Wallingford filter (Gustard et al. 1992).

    Parameters
    ----------
    gauge : pd.Series
        Daily discharge in mm/day, from `model.climate.gauge_mm_per_day`.
    gaps : GapRules, optional
        Gap and coverage rules of the record. From `RechargeEstimatesOptions.gaps` or set in
        `pipeline.estimates.soil_report`.

    Returns
    -------
    pieces : list[pd.Series]
        Daily pieces of the gauge record.
    baseflow : pd.Series
        Daily baseflow in mm/day.
    yearly_bfi : pd.Series
        Baseflow index of each covered year.

    Raises
    ------
    DataError
        When the gauge has no long enough stretch (E206).
    """
    import pandas as pd

    pieces = daily_pieces(gauge, gaps.discharge_gap, gaps.shortest_piece)
    if not pieces:
        raise DataError(
            f"Gauge series has no contiguous {gaps.shortest_piece}-day stretch.", code="E206"
        )
    wall = pd.concat([pd.Series(wallingford(p.to_numpy()), index=p.index) for p in pieces])
    flow = pd.concat(pieces)
    wall_years = annual_totals(wall, gaps)
    flow_years = flow[wall.notna()].groupby(flow[wall.notna()].index.year).sum()
    base_years = wall.dropna().groupby(wall.dropna().index.year).sum()
    return pieces, wall, (base_years / flow_years).reindex(wall_years.index)


def gauge_infiltration_ratio(
    gauge: pd.Series, gaps: GapRules = GapRules()
) -> tuple[float, pd.Series]:
    """Suggested infiltration ratio (minimum yearly Wallingford BFI, rounded to 0.01) and indices.

    Parameters
    ----------
    gauge : pd.Series
        Daily discharge in mm/day, from `model.climate.gauge_mm_per_day`.
    gaps : GapRules, optional
        Gap and coverage rules of the record. From `RechargeEstimatesOptions.gaps` or set in
        `pipeline.estimates.soil_report`.

    Returns
    -------
    ratio : float
        Smallest yearly baseflow index, rounded to 0.01.
    yearly : pd.Series
        Baseflow index of each covered year.

    Raises
    ------
    DataError
        When no year of the gauge is covered enough or has a long enough stretch (E206).
    """
    yearly = wallingford_baseflow(gauge, gaps)[2].dropna()
    if yearly.empty:
        raise DataError(
            f"No calendar year of the gauge covers {gaps.covered_share:.0%} of its days.",
            code="E206",
        )
    return round(float(yearly.min()), 2), yearly


def closing_factor(gauge: pd.Series, water: pd.Series, common_days: int) -> float:
    """Scale factor `mean(gauge) / mean(water)` over their shared days (Abhervé 2022, eq. 12).

    It is refused under `common_days` of them.

    Parameters
    ----------
    gauge : pd.Series
        Daily discharge in mm/day, from `model.climate.gauge_mm_per_day`.
    water : pd.Series
        Daily recharge plus runoff of the run, in mm/day.
    common_days : int
        Fewest days the two series must share, from `[model.recharge_estimates.gaps]`.

    Returns
    -------
    float
        Scale factor, dimensionless.

    Raises
    ------
    DataError
        When the series share too few days (E206).
    """
    water = water.dropna()
    common = water.index.intersection(gauge.dropna().index)
    if common.size < common_days:
        raise DataError(
            f"Gauge and modelled water share fewer than {common_days} days.", code="E206"
        )
    return float(gauge[common].mean() / water[common].mean())


# -- water-table fluctuation (piezometry) ------------------------------------------------


def _recessions(h: np.ndarray, tolerance: float) -> list[tuple[int, int]]:
    """Find the falls of a daily head series.

    Parameters
    ----------
    h : np.ndarray
        Daily heads in m, without gaps.
    tolerance : float
        Daily rise in m that does not end a fall. From `RecessionSearch.head_noise`.

    Returns
    -------
    list[tuple[int, int]]
        Index of the first and last day of each fall.
    """
    spans: list[tuple[int, int]] = []
    t = 1
    while t < h.size - 1:
        if h[t] >= h[t - 1] and h[t] > h[t + 1]:
            start = t
            t += 1
            while t < h.size and h[t] < h[t - 1] + tolerance:
                if t + 1 < h.size and h[t] >= h[t - 1] and h[t] < h[t + 1]:
                    break
                t += 1
            spans.append((start, t - 1))
        else:
            t += 1
    return spans


def wtf(
    head_m: np.ndarray,
    specific_yield: float,
    *,
    correction: str = "recession",
    recession: RecessionSearch = RecessionSearch(),
) -> np.ndarray:
    """Daily recharge (mm) by water-table fluctuation on a gap-free head series (Healy & Cook 2002).

    `correction='none'` computes RISE (`1000 * Sy * max(dh, 0)`). `correction='recession'`
    fits an exponential decay to daily declines (datum-independent) and adds back the missed
    decline between each recession and the next peak.

    Parameters
    ----------
    head_m : np.ndarray
        Daily groundwater head, in m, without gaps.
    specific_yield : float
        Specific yield at the piezometer.
    correction : str, optional
        `recession` to add back the missed decline, `none` for the rises only.
    recession : RecessionSearch, optional
        How the falls of the water table are found and fitted.

    Returns
    -------
    np.ndarray
        Daily recharge in mm.
    """
    h = np.asarray(head_m, dtype=np.float64)
    rises = np.zeros_like(h)
    rises[1:] = np.maximum(np.diff(h), 0.0)
    if correction == "none":
        return M_TO_MM * specific_yield * rises
    added = np.zeros_like(h)
    recessions = _recessions(h, recession.head_noise)
    for (start, end), (next_start, _) in zip(recessions[:-1], recessions[1:], strict=True):
        if (
            end - start + 1 < recession.shortest_fall
            or h[start] - h[end] <= 2.0 * recession.head_noise
        ):
            continue
        declines = -np.diff(h[start : end + 1])
        days = np.arange(declines.size, dtype=np.float64)
        falling = declines > 0
        if falling.sum() < recession.falling_days:
            continue
        slope, intercept = np.polyfit(days[falling], np.log(declines[falling]), 1)
        if slope >= 0:
            continue  # growing declines are not an exponential recession
        missed_days = np.arange(declines.size, next_start - start, dtype=np.float64)
        added[next_start] += float(np.sum(np.exp(intercept + slope * missed_days)))
    return M_TO_MM * specific_yield * (rises + added)


# -- the comparison of the methods -------------------------------------------------------


def monthly_sums(daily: pd.Series, gaps: GapRules = GapRules()) -> pd.Series:
    """Monthly sums (mm) of the months covered on `covered_share` of their days.

    Parameters
    ----------
    daily : pd.Series
        Daily series in mm. From `model.estimates.estimate_recharge.cut` or set in
        `model.estimates.estimate_recharge`.
    gaps : GapRules, optional
        Coverage a month needs to have a total. From `RechargeEstimatesOptions.gaps`.

    Returns
    -------
    pd.Series
        Total of each covered month in mm.
    """
    daily = daily.dropna()
    if daily.empty:
        return daily
    month = daily.index.to_period("M")
    counts = daily.groupby(month).size()
    sums = daily.groupby(month).sum()
    kept = [c >= gaps.covered_share * p.days_in_month for p, c in counts.items()]
    return sums[np.array(kept, dtype=bool)]


def _row(method, quantity, value, *, year=None, month=None, station=None, unit="mm") -> dict:
    """Build one row of the comparison.

    Parameters
    ----------
    method : str
        Name of the method.
    quantity : str
        Name of the quantity.
    value : float
        Value of the row, in `unit`.
    year : int | None, optional
        Year of the value, None when it has none.
    month : int | None, optional
        Month of the value, None when it has none. Set in `model.estimates._monthly_rows`.
    station : str | None, optional
        Station of the value, None when it has none. Set in `model.estimates._wtf_rows`.
    unit : str, optional
        Unit of the value.

    Returns
    -------
    dict
        Row with method, station, year, month, quantity, value and unit.
    """
    return {
        "method": method,
        "station": station,
        "year": None if year is None else int(year),
        "month": None if month is None else int(month),
        "quantity": quantity,
        "value": float(value),
        "unit": unit,
    }


def _yearly_rows(method: str, quantity: str, yearly: pd.Series, station=None) -> list[dict]:
    """Build one row per year.

    Parameters
    ----------
    method : str
        Name of the method.
    quantity : str
        Name of the quantity.
    yearly : pd.Series
        Values in mm indexed by year. From `model.estimates.annual_totals` or
        `model.estimates.weather_estimate`.
    station : str | None, optional
        Station of the values, None for the basin. Set in `model.estimates._wtf_rows`.

    Returns
    -------
    list[dict]
        One row per year.
    """
    return [_row(method, quantity, v, year=y, station=station) for y, v in yearly.items()]


def _monthly_rows(method: str, quantity: str, daily: pd.Series, gaps: GapRules) -> list[dict]:
    """Build one row per covered month.

    Parameters
    ----------
    method : str
        Name of the method.
    quantity : str
        Name of the quantity.
    daily : pd.Series
        Daily series in mm. From `model.estimates.estimate_recharge.cut` or set in
        `model.estimates.estimate_recharge`.
    gaps : GapRules
        Coverage a month needs, from `[model.recharge_estimates.gaps]`.

    Returns
    -------
    list[dict]
        One row per covered month.
    """
    sums = monthly_sums(daily, gaps)
    return [_row(method, quantity, v, year=m.year, month=m.month) for m, v in sums.items()]


def _baseflow_rows(name: str, options: RechargeEstimatesOptions, gauge: pd.Series) -> list[dict]:
    """Yearly baseflow of the filter `name`, with the parameters it used.

    Parameters
    ----------
    name : str
        Baseflow filter, `wallingford`, `chapman_maxwell` or `eckhardt`. Set in
        `model.estimates.estimate_recharge`.
    options : RechargeEstimatesOptions
        Table `[model.recharge_estimates]`. From `pipeline.data.estimates_of`.
    gauge : pd.Series
        Daily discharge in mm/day, from `model.climate.gauge_mm_per_day`.

    Returns
    -------
    list[dict]
        Rows of the yearly recharge and of the parameters used.

    Raises
    ------
    DataError
        When the record is too short, or `k` or `bfi_max` cannot be read from it (E206).
    """
    import pandas as pd

    gaps = options.gaps
    pieces, wall, bfi = wallingford_baseflow(gauge, gaps)
    if name == "wallingford":
        ratio, _ = gauge_infiltration_ratio(gauge, gaps)
        indices = [
            _row(name, "baseflow_index", v, year=y, unit="-") for y, v in bfi.dropna().items()
        ]
        suggested = _row(name, "infiltration_ratio", ratio, unit="-")
        return _yearly_rows(name, "recharge", annual_totals(wall, gaps)) + indices + [suggested]
    settings = options.eckhardt if name == "eckhardt" else options.chapman_maxwell
    k = settings.k
    if k is None:
        fall, skipped = settings.shortest_fall, settings.skipped_days
        read = [recession_constant(p.to_numpy(), min_days=fall, skip_days=skipped) for p in pieces]
        read = [value for value in read if np.isfinite(value)]
        if not read:
            raise DataError(f"no recession of {fall} days on the gauge, write k", code="E206")
        k = float(np.mean(read))
    rows = [_row(name, "recession_constant", k, unit="-")]
    first = settings.first_days
    if name == "eckhardt":
        bfi_max = settings.bfi_max
        if bfi_max is None:
            if bfi.dropna().empty:
                raise DataError("no yearly baseflow index on the gauge, write bfi_max", code="E206")
            bfi_max = round(float(bfi.max()), 2)
        rows.append(_row(name, "bfi_max", bfi_max, unit="-"))
        parts = [
            pd.Series(eckhardt(p.to_numpy(), k, bfi_max, first), index=p.index) for p in pieces
        ]
    else:
        parts = [pd.Series(chapman_maxwell(p.to_numpy(), k, first), index=p.index) for p in pieces]
    return rows + _yearly_rows(name, "recharge", annual_totals(pd.concat(parts), gaps))


def _wtf_rows(options: WtfOptions, piezometry: Loaded | None, cut, gaps: GapRules) -> list[dict]:
    """Yearly water-table-fluctuation recharge of each piezometer.

    Parameters
    ----------
    options : WtfOptions
        Table `[model.recharge_estimates.wtf]`. From `RechargeEstimatesOptions.wtf`.
    piezometry : Loaded | None
        Loaded `[data.groundwater_level]`, None when not loaded. Set in
        `model.estimates.estimate_recharge`.
    cut : Callable
        Function that cuts a series to the run window.
    gaps : GapRules
        Gap and coverage rules, from `[model.recharge_estimates.gaps]`.

    Returns
    -------
    list[dict]
        One row per year and piezometer.

    Raises
    ------
    DataError
        When no groundwater level is loaded (E206).
    """
    import pandas as pd

    if piezometry is None or not piezometry.records:
        raise DataError("no [data.groundwater_level] loaded, add it", code="E206")
    rows = []
    for record in piezometry.records:
        head = pd.Series(np.asarray(record.values, dtype=float), pd.DatetimeIndex(record.stamps))
        parts = [
            pd.Series(
                wtf(
                    p.to_numpy(),
                    options.specific_yield,
                    correction=options.correction,
                    recession=options.recession,
                ),
                p.index,
            )
            for p in daily_pieces(cut(head), gaps.head_gap, gaps.shortest_piece)
        ]
        if parts:
            yearly = annual_totals(pd.concat(parts), gaps)
            rows += _yearly_rows("wtf", "recharge", yearly, record.station_id)
    return rows


def estimate_recharge(
    options: RechargeEstimatesOptions,
    loaded: dict[str, Loaded],
    *,
    area_km2: float | None,
    outline: object | None,
    window: tuple | None,
    run_water: tuple[pd.Series, pd.Series] | None,
    rain_minus_etr: pd.Series | None = None,
    compared: dict[str, tuple[pd.Series, pd.Series]] | None = None,
) -> tuple[list[dict], dict[str, str]]:
    """The rows of the comparison and, by method, why a method gave none.

    The loaded grids are averaged over the catchment `outline`. Every series is cut to the run `window` so all methods read the same years.
    `run_water` is the daily basin recharge and runoff of the run (mm/day), written as
    method "run" and read by the closing factor. `rain_minus_etr` (a soil run) gives the
    monthly rain minus ETR beside the gauge (Abherve 2022, section 2.2.3). `compared`
    holds the daily water of soil laws and set-aside products, written yearly and monthly.

    Parameters
    ----------
    options : RechargeEstimatesOptions
        Table `[model.recharge_estimates]`. From `pipeline.data.estimates_of`.
    loaded : dict[str, Loaded]
        Loaded data by variable. From `DataStep.loaded`.
    area_km2 : float | None
        Catchment area in km2, None when unknown. From `pipeline.data.area_of`.
    outline : object | None
        Watershed polygon over which gridded data are averaged, from `Site.polygons`.
    window : tuple | None
        Start and end of the run, None to keep the whole series, from `[run]`.
    run_water : tuple[pd.Series, pd.Series] | None
        Daily basin recharge and runoff of the run in mm/day, None when it has none. Set in
        `pipeline.estimates.estimates_report`.
    rain_minus_etr : pd.Series | None, optional
        Daily rain minus ETR of a soil run, in mm, None otherwise. Set in
        `pipeline.estimates.estimates_report`.
    compared : dict[str, tuple[pd.Series, pd.Series]] | None, optional
        Daily recharge and runoff of soil laws and set-aside products, by name. Set in
        `pipeline.estimates.estimates_report`.

    Returns
    -------
    rows : list[dict]
        Long rows of the comparison.
    skipped : dict[str, str]
        Reason why a method gave no row, by method.
    """
    import pandas as pd

    def cut(series):
        """Cut a series to the run window.

        Parameters
        ----------
        series : pd.Series | None
            Dated series.

        Returns
        -------
        pd.Series | None
            Series inside the window, unchanged without a window.
        """
        if series is None or window is None:
            return series
        start, end = (pd.Timestamp(t).normalize() for t in window)
        return series[(series.index >= start) & (series.index <= end)]

    def gauge():
        """Read the outlet gauge in mm/day over the run window.

        Returns
        -------
        pd.Series
            Daily discharge in mm/day.
        """
        return cut(gauge_mm_per_day(loaded.get("discharge"), area_km2))

    def weather(variable, unit="mm/day"):
        """Read one daily basin weather series over the run window.

        Parameters
        ----------
        variable : str
            Name of the loaded variable.
        unit : str | None, optional
            Unit to convert station records to, None to keep their values.

        Returns
        -------
        pd.Series | None
            Daily series of the basin, None when not loaded.
        """
        return cut(on_each_day(basin_series(loaded.get(variable), outline, unit=unit)))

    gaps = options.gaps
    rows: list[dict] = []
    skipped: dict[str, str] = {}
    for name in options.selected():
        try:
            if name in WEATHER_ESTIMATORS:
                temperature = None
                if "temperature" in ESTIMATORS[name][0]:
                    temperature = weather("temperature", None)
                yearly = weather_estimate(name, weather("precipitation"), temperature, gaps)
                found = _yearly_rows(name, ESTIMATORS[name][1], yearly)
            elif name == "wtf":
                found = _wtf_rows(options.wtf, loaded.get("groundwater_level"), cut, gaps)
            elif name == "closing_factor":
                if run_water is None:
                    raise DataError("the run has no daily recharge to scale", code="E206")
                factor = closing_factor(gauge(), cut(run_water[0] + run_water[1]), gaps.common_days)
                found = [_row(name, "factor", factor, unit="-")]
            else:
                found = _baseflow_rows(name, options, gauge())
            if not found:
                raise DataError("no complete year in the window, widen it", code="E206")
            rows += found
        except DataError as error:
            skipped[name] = str(error)  # a comparison never stops the run

    for method, water in (compared or {}).items():
        rows += _yearly_rows(method, "recharge", annual_totals(cut(water[0]), gaps))
    if run_water is not None:
        rows += _yearly_rows("run", "recharge", annual_totals(cut(run_water[0]), gaps))
    if compared:
        everything = dict(compared) | ({} if run_water is None else {"run": run_water})
        for method, water in everything.items():
            for quantity, daily in zip(("recharge", "runoff"), water, strict=True):
                rows += _monthly_rows(method, quantity, cut(daily), gaps)
        for quantity in ("precipitation", "pet"):
            try:
                daily = weather(quantity)
            except DataError as error:
                skipped[f"input {quantity}"] = str(error)
                continue
            if daily is not None:
                rows += _monthly_rows("input", quantity, daily, gaps)
    if rain_minus_etr is not None:
        try:
            measured = gauge().dropna()
        except DataError as error:
            skipped["water_balance"] = str(error)
        else:
            balance = cut(rain_minus_etr)
            common = balance.index.intersection(measured.index)
            rows += _monthly_rows("water_balance", "rain_minus_etr", balance[common], gaps)
            rows += _monthly_rows("water_balance", "gauged_discharge", measured[common], gaps)
    return rows, skipped


# -- options and registries --------------------------------------------------------------


class ChapmanMaxwellOptions(Options):
    """[model.recharge_estimates.chapman_maxwell] daily recession constant k (estimated if unset)."""

    ties = (rises("skipped_days", "shortest_fall"),)

    k: float | None = expert(
        None,
        gt=0.0,
        lt=1.0,
        unit="-",
        unset="read from the falls of the gauged discharge",
        examples=[0.97],
        description="Recession constant: share of its discharge a stream without rain keeps from "
        "one day to the next.",
    )
    shortest_fall: int = expert(
        5,
        ge=2,
        unit="days",
        description="Fewest days of a fall of the discharge for k to be read on it. Read when k is "
        "unset.",
    )
    skipped_days: int = expert(
        2,
        ge=0,
        unit="days",
        description="First days of each fall left out when k is read, because the runoff has not "
        "ended yet.",
    )
    first_days: int = dev(
        5,
        ge=1,
        unit="days",
        description="The baseflow starts from the lowest discharge of these first days.",
    )


class EckhardtOptions(ChapmanMaxwellOptions):
    """[model.recharge_estimates.eckhardt] recession constant k and BFI_max (estimated if unset)."""

    bfi_max: float | None = expert(
        None,
        gt=0.0,
        lt=1.0,
        unit="-",
        unset="the largest yearly baseflow index of the Wallingford method",
        examples=[0.25],
        description="Largest baseflow index the filter may give. Eckhardt (2005) gives 0.80 for "
        "porous aquifers and 0.25 for hard rock.",
    )


class WtfOptions(Options):
    """[model.recharge_estimates.wtf] water-table fluctuation parameters."""

    ties = (needs("recession", ("correction", "recession")),)

    specific_yield: float = user(
        ...,
        gt=0.0,
        le=0.5,
        unit="-",
        examples=[0.02],
        description="Specific yield at the piezometers. The recharge is in proportion to it.",
    )
    correction: Literal["recession", "none"] = expert(
        "recession",
        description="recession adds the fall the water table would have had without the rain, none "
        "counts the rises only.",
    )
    recession: RecessionSearch = expert(
        RecessionSearch(), description="How the falls of the water table are found."
    )


class RechargeEstimatesOptions(Options):
    """[model.recharge_estimates] independent recharge estimation settings."""

    ties = (needs("soil", "soil_methods"),)

    methods: list[str] | Literal["all"] = user(
        "all",
        examples=[["turc", "wallingford"]],
        description="Estimates to make from the records: turc, guttman_zuckerman, kessler, "
        "wallingford, chapman_maxwell, eckhardt, wtf and closing_factor. all leaves wtf out when "
        "its table is not written.",
    )
    chapman_maxwell: ChapmanMaxwellOptions = expert(
        default_factory=ChapmanMaxwellOptions,
        description="Numbers of the baseflow filter of Chapman and Maxwell (1996).",
    )
    eckhardt: EckhardtOptions = expert(
        default_factory=EckhardtOptions,
        description="Numbers of the baseflow filter of Eckhardt (2005).",
    )
    wtf: WtfOptions | None = user(
        None,
        unset="no estimate from the groundwater levels",
        examples=[{"specific_yield": 0.02}],
        description="Estimate from the rises of the water table, which needs a specific yield.",
    )
    gaps: GapRules = expert(
        GapRules(), description="How much of a record an estimate asks for, and the gaps it fills."
    )
    soil_methods: list[str] | Literal["all"] = user(
        default_factory=list,
        examples=[["thornthwaite", "dingman"]],
        description="Storage laws of the soil to compare with the recharge of the run, or all.",
    )
    soil: SoilOptions | None = user(
        None,
        unset="the soil of [model.soil]",
        examples=[{"capacity": "150 mm"}],
        description="Soil that soil_methods read, in a run without [model.soil].",
    )
    compare_loaded: bool = user(
        False,
        description="Load [data.recharge] beside the soil balance of the run, to compare them.",
    )

    @field_validator("methods")
    @classmethod
    def _methods_are_known(cls, methods: list[str] | str) -> list[str] | str:
        """methods holds names of estimates, one at least."""
        if methods == "all":
            return methods
        if not methods or any(name not in ESTIMATORS for name in methods):
            raise ValueError(f"methods={methods!r}; pick from {', '.join(ESTIMATORS)} or 'all'.")
        return list(dict.fromkeys(methods))

    @field_validator("soil_methods")
    @classmethod
    def _soil_methods_are_known(cls, laws: list[str] | str) -> list[str] | str:
        """soil_methods holds names of storage laws of the soil."""
        if laws == "all":
            return laws
        if any(name not in LAWS for name in laws):
            raise ValueError(f"soil_methods={laws!r}; pick from {', '.join(LAWS)} or 'all'.")
        return list(dict.fromkeys(laws))

    def selected(self) -> tuple[str, ...]:
        """The methods to run; "all" leaves wtf out when no specific yield is given.

        Returns
        -------
        tuple[str, ...]
            Names of the methods to run.
        """
        if self.methods == "all":
            return tuple(n for n in ESTIMATORS if n != "wtf" or self.wtf is not None)
        return tuple(n for n in ESTIMATORS if n in self.methods)

    def laws(self) -> tuple[str, ...]:
        """The soil laws to compare with the run.

        Returns
        -------
        tuple[str, ...]
            Names of the soil laws.
        """
        if self.soil_methods == "all":
            return tuple(LAWS)
        return tuple(n for n in LAWS if n in self.soil_methods)

    @model_validator(mode="after")
    def _cross_checks(self) -> RechargeEstimatesOptions:
        """soil writes no method, because soil_methods gives it, and wtf in methods needs its table."""
        if self.soil is not None and "method" in self.soil.model_fields_set:
            raise ValueError(
                "[model.recharge_estimates.soil] method is overridden by soil_methods."
            )
        if isinstance(self.methods, list) and "wtf" in self.methods and self.wtf is None:
            raise ValueError(
                "methods includes 'wtf'; provide [model.recharge_estimates.wtf] specific_yield."
            )
        return self


ESTIMATORS = {
    "turc": (("precipitation", "temperature"), "effective_rainfall", "Turc (1954)", turc),
    "guttman_zuckerman": (
        ("precipitation",),
        "recharge",
        "Guttman and Zuckerman (1995)",
        guttman_zuckerman,
    ),
    "kessler": (("precipitation",), "recharge", "Kessler (1967)", kessler),
    "wallingford": (("discharge",), "recharge", "Gustard et al. (1992)", wallingford),
    "chapman_maxwell": (("discharge",), "recharge", "Chapman and Maxwell (1996)", chapman_maxwell),
    "eckhardt": (("discharge",), "recharge", "Eckhardt (2005)", eckhardt),
    "wtf": (("groundwater_level",), "recharge", "Healy and Cook (2002)", wtf),
    "closing_factor": (("discharge",), "factor", "Abherve (2022), eq. 12", closing_factor),
}

WEATHER_ESTIMATORS = tuple(
    n for n, e in ESTIMATORS.items() if set(e[0]) <= {"precipitation", "temperature"}
)
