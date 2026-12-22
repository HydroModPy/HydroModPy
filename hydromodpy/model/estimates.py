"""Independent catchment recharge estimates (ESPERE, Lanini et al. 2016, BRGM RP-69538-FR).

Computes reference recharge estimates from meteorology, stream gauging, or piezometry to set
beside the groundwater model:
- Turc (1954): P_eff = P * (1 - 1 / sqrt(0.9 + (P / L)^2)), L = 300 + 25 T + 0.05 T^3 (mm);
- Guttman & Zuckerman (1995): piecewise-linear annual recharge from precipitation (mm);
- Kessler (1967): cubic polynomial of corrected Jan-Apr precipitation share (mm);
- Wallingford (Gustard et al. 1992), Chapman & Maxwell (1996), Eckhardt (2005): baseflow
  separation on daily specific discharge (mm/day);
- Water-table fluctuation (Healy & Cook 2002): R = 1000 * Sy * (dh_rise + dh_recession) (mm);
- Closing factor (Abhervé 2022, eq. 12): mean(Q_gauge) / mean(R + Q_runoff) over >= 365 days.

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
from pydantic import Field, field_validator, model_validator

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
from hydromodpy.options import Options
from hydromodpy.scoring import wallingford

GAP_DAYS_DISCHARGE = 3  # max discharge gap filled linearly (days)
GAP_DAYS_HEAD = 5  # max piezometer gap filled linearly (days)
MIN_STRETCH_DAYS = 10  # shortest daily piece retained
SHARE_OF_A_YEAR = 0.9  # min fraction of year days covered for annual totals
MIN_COMMON_DAYS = 365  # min overlapping days for closing_factor
INITIAL_WINDOW_DAYS = 5  # initial window for filter starting baseflow
KESSLER_MAX_CORRECTION = 15.0  # % correction when |CPR| >= 0.70 (Kessler 1967)
WTF_HEAD_TOLERANCE_M = 0.01  # head noise tolerance during recession tracking (m)
WTF_MIN_RECESSION_DAYS = 6  # min recession length for exponential fit (days)
WTF_MIN_FALLING_STEPS = 3  # min positive daily declines to fit log-linear slope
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


# -- time-series preparation -------------------------------------------------------------


def daily_pieces(series: pd.Series, max_gap_days: int) -> list[pd.Series]:
    """Split a daily series at gaps > `max_gap_days`, linearly filling shorter internal gaps."""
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
        if piece.notna().sum() >= MIN_STRETCH_DAYS
    ]


def annual_totals(daily: pd.Series) -> pd.Series:
    """Annual sums (mm) scaled to full years for calendar years covered >= `SHARE_OF_A_YEAR`."""
    import pandas as pd

    daily = daily.dropna()
    if daily.empty:
        return pd.Series(dtype=np.float64)
    years = daily.index.year
    counts = daily.groupby(years).size()
    length = pd.Series(
        [366 if calendar.isleap(int(y)) else 365 for y in counts.index], counts.index
    )
    kept = counts.index[counts >= SHARE_OF_A_YEAR * length]
    return (daily.groupby(years).mean() * length)[kept]


# -- meteorological estimators -----------------------------------------------------------


def turc(precipitation_mm: np.ndarray, temperature_c: np.ndarray) -> np.ndarray:
    """Annual effective rainfall (mm) from precipitation (mm) and temperature (degC, Turc 1954)."""
    capacity = 300.0 + 25.0 * temperature_c + 0.05 * temperature_c**3
    safe = np.where(capacity > 0, capacity, np.nan)  # L <= 0 below ~ -10 degC
    return precipitation_mm * (1.0 - 1.0 / np.sqrt(0.9 + (precipitation_mm / safe) ** 2))


def guttman_zuckerman(precipitation_mm: np.ndarray) -> np.ndarray:
    """Annual recharge (mm) by the three-segment relation of Guttman and Zuckerman (1995)."""
    p = np.asarray(precipitation_mm, dtype=np.float64)
    recharge = np.where(
        p < 600.0, 0.45 * (p - 180.0), np.where(p < 1000.0, 0.88 * (p - 410.0), 0.97 * (p - 463.0))
    )
    return np.maximum(recharge, 0.0)


def kessler_correction(cpr: float) -> float:
    """Signed percentage correction to the Jan-Apr rainfall share (Kessler 1967)."""
    for bound, step in KESSLER_STEPS:
        if abs(cpr) < bound:
            return float(np.sign(cpr)) * step
    return float(np.sign(cpr)) * KESSLER_MAX_CORRECTION


def kessler(
    precipitation_mm: np.ndarray, january_april_mm: np.ndarray, september_december_mm: np.ndarray
) -> np.ndarray:
    """Annual recharge (mm) from Jan-Apr share corrected by prior Sep-Dec anomaly (Kessler 1967)."""
    autumn_mean = float(np.mean(september_december_mm))
    recharge = np.full(len(precipitation_mm), np.nan)
    for j in range(1, len(precipitation_mm)):
        cpr = (september_december_mm[j - 1] - autumn_mean) / autumn_mean
        mu = 100.0 * january_april_mm[j] / precipitation_mm[j] + kessler_correction(cpr)
        rate = 0.0003 * mu**3 - 0.0339 * mu**2 + 2.2778 * mu - 1.5758
        recharge[j] = rate * precipitation_mm[j] / 100.0
    return recharge


def weather_estimate(
    name: str, precipitation: pd.Series | None, temperature: pd.Series | None
) -> pd.Series:
    """Annual recharge or effective rainfall (mm) for weather formula `name` on daily series."""
    import pandas as pd

    if name not in WEATHER_ESTIMATORS:
        raise ValueError(
            f"{name!r} is not a weather estimator; expected one of {WEATHER_ESTIMATORS}."
        )
    if precipitation is None:
        raise DataError("No precipitation series loaded.", code="E206")
    rain = annual_totals(precipitation)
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
    """Constant recharge `Record` (mm/day) and the annual values (mm) averaged to build it."""

    record: Record
    yearly: pd.Series


def computed_recharge(
    formula: str,
    precipitation: pd.Series | None,
    temperature: pd.Series | None,
    window: tuple,
) -> SteadyRecharge:
    """Compute steady recharge `Record` (mm/day) over `window` as `mean(yearly) / 365.25`."""
    import pandas as pd

    start, end = (pd.Timestamp(t) for t in window)

    def cut(series: pd.Series | None) -> pd.Series | None:
        if series is None:
            return None
        return series[(series.index >= start.normalize()) & (series.index <= end)]

    if formula not in WEATHER_ESTIMATORS:
        raise DataError(
            f"[data.recharge] formula = {formula!r} does not read the weather; pick one of "
            f"{', '.join(WEATHER_ESTIMATORS)}",
            code="E201",
        )
    yearly = weather_estimate(formula, cut(precipitation), cut(temperature))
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


def chapman_maxwell(discharge: np.ndarray, k: float) -> np.ndarray:
    """Baseflow (mm/day) by the one-parameter recursive filter of Chapman and Maxwell (1996)."""
    q = np.asarray(discharge, dtype=np.float64)
    baseflow = np.empty_like(q)
    baseflow[0] = float(np.min(q[:INITIAL_WINDOW_DAYS]))
    for t in range(1, q.size):
        baseflow[t] = min(q[t], (k * baseflow[t - 1] + (1.0 - k) * q[t]) / (2.0 - k))
    return baseflow


def eckhardt(discharge: np.ndarray, k: float, bfi_max: float) -> np.ndarray:
    """Baseflow (mm/day) by the two-parameter recursive filter of Eckhardt (2005)."""
    q = np.asarray(discharge, dtype=np.float64)
    baseflow = np.empty_like(q)
    baseflow[0] = float(np.min(q[:INITIAL_WINDOW_DAYS]))
    for t in range(1, q.size):
        baseflow[t] = min(
            q[t],
            ((1.0 - bfi_max) * k * baseflow[t - 1] + (1.0 - k) * bfi_max * q[t])
            / (1.0 - k * bfi_max),
        )
    return baseflow


def recession_constant(discharge: np.ndarray, *, min_days: int = 5, skip_days: int = 2) -> float:
    """Daily recession constant k = exp(mean(d ln Q / dt)) from falling stretches, or NaN."""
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


def wallingford_baseflow(gauge: pd.Series) -> tuple[list[pd.Series], pd.Series, pd.Series]:
    """Return `(pieces, baseflow, yearly_bfi)` using the Wallingford filter (Gustard et al. 1992)."""
    import pandas as pd

    pieces = daily_pieces(gauge, GAP_DAYS_DISCHARGE)
    if not pieces:
        raise DataError("Gauge series has no contiguous 10-day stretch.", code="E206")
    wall = pd.concat([pd.Series(wallingford(p.to_numpy()), index=p.index) for p in pieces])
    flow = pd.concat(pieces)
    wall_years = annual_totals(wall)
    flow_years = flow[wall.notna()].groupby(flow[wall.notna()].index.year).sum()
    base_years = wall.dropna().groupby(wall.dropna().index.year).sum()
    return pieces, wall, (base_years / flow_years).reindex(wall_years.index)


def gauge_infiltration_ratio(gauge: pd.Series) -> tuple[float, pd.Series]:
    """Suggested infiltration ratio (minimum yearly Wallingford BFI, rounded to 0.01) and indices."""
    yearly = wallingford_baseflow(gauge)[2].dropna()
    if yearly.empty:
        raise DataError("No calendar year of the gauge covers 90% of its days.", code="E206")
    return round(float(yearly.min()), 2), yearly


def closing_factor(gauge: pd.Series, water: pd.Series) -> float:
    """Scale factor `mean(gauge) / mean(water)` over >= 365 shared days (Abhervé 2022, eq. 12)."""
    water = water.dropna()
    common = water.index.intersection(gauge.dropna().index)
    if common.size < MIN_COMMON_DAYS:
        raise DataError("Gauge and modelled water share fewer than 365 days.", code="E206")
    return float(gauge[common].mean() / water[common].mean())


# -- water-table fluctuation (piezometry) ------------------------------------------------


def _recessions(h: np.ndarray, tolerance: float) -> list[tuple[int, int]]:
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


def wtf(head_m: np.ndarray, specific_yield: float, *, correction: str = "recession") -> np.ndarray:
    """Daily recharge (mm) by water-table fluctuation on a gap-free head series (Healy & Cook 2002).

    `correction='none'` computes RISE (`1000 * Sy * max(dh, 0)`). `correction='recession'`
    fits an exponential decay to daily declines (datum-independent) and adds back the missed
    decline between each recession and the next peak.
    """
    h = np.asarray(head_m, dtype=np.float64)
    rises = np.zeros_like(h)
    rises[1:] = np.maximum(np.diff(h), 0.0)
    if correction == "none":
        return M_TO_MM * specific_yield * rises
    added = np.zeros_like(h)
    recessions = _recessions(h, WTF_HEAD_TOLERANCE_M)
    for (start, end), (next_start, _) in zip(recessions[:-1], recessions[1:], strict=True):
        if (
            end - start + 1 < WTF_MIN_RECESSION_DAYS
            or h[start] - h[end] <= 2.0 * WTF_HEAD_TOLERANCE_M
        ):
            continue
        declines = -np.diff(h[start : end + 1])
        days = np.arange(declines.size, dtype=np.float64)
        falling = declines > 0
        if falling.sum() < WTF_MIN_FALLING_STEPS:
            continue
        slope, intercept = np.polyfit(days[falling], np.log(declines[falling]), 1)
        if slope >= 0:
            continue  # growing declines are not an exponential recession
        missed_days = np.arange(declines.size, next_start - start, dtype=np.float64)
        added[next_start] += float(np.sum(np.exp(intercept + slope * missed_days)))
    return M_TO_MM * specific_yield * (rises + added)


# -- the comparison of the methods -------------------------------------------------------


def monthly_sums(daily: pd.Series) -> pd.Series:
    """Monthly sums (mm) of the months covered on >= `SHARE_OF_A_YEAR` of their days."""
    daily = daily.dropna()
    if daily.empty:
        return daily
    month = daily.index.to_period("M")
    counts = daily.groupby(month).size()
    sums = daily.groupby(month).sum()
    kept = [c >= SHARE_OF_A_YEAR * p.days_in_month for p, c in counts.items()]
    return sums[np.array(kept, dtype=bool)]


def _row(method, quantity, value, *, year=None, month=None, station=None, unit="mm") -> dict:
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
    return [_row(method, quantity, v, year=y, station=station) for y, v in yearly.items()]


def _monthly_rows(method: str, quantity: str, daily: pd.Series) -> list[dict]:
    sums = monthly_sums(daily)
    return [_row(method, quantity, v, year=m.year, month=m.month) for m, v in sums.items()]


def _baseflow_rows(name: str, options: RechargeEstimatesOptions, gauge: pd.Series) -> list[dict]:
    """Yearly baseflow of the filter `name`, with the parameters it used."""
    import pandas as pd

    pieces, wall, bfi = wallingford_baseflow(gauge)
    if name == "wallingford":
        ratio, _ = gauge_infiltration_ratio(gauge)
        indices = [
            _row(name, "baseflow_index", v, year=y, unit="-") for y, v in bfi.dropna().items()
        ]
        suggested = _row(name, "infiltration_ratio", ratio, unit="-")
        return _yearly_rows(name, "recharge", annual_totals(wall)) + indices + [suggested]
    settings = options.eckhardt if name == "eckhardt" else options.chapman_maxwell
    k = settings.k
    if k is None:
        read = [recession_constant(p.to_numpy()) for p in pieces]
        read = [value for value in read if np.isfinite(value)]
        if not read:
            raise DataError("no recession of 5 days on the gauge, write k", code="E206")
        k = float(np.mean(read))
    rows = [_row(name, "recession_constant", k, unit="-")]
    if name == "eckhardt":
        bfi_max = settings.bfi_max
        if bfi_max is None:
            if bfi.dropna().empty:
                raise DataError("no yearly baseflow index on the gauge, write bfi_max", code="E206")
            bfi_max = round(float(bfi.max()), 2)
        rows.append(_row(name, "bfi_max", bfi_max, unit="-"))
        parts = [pd.Series(eckhardt(p.to_numpy(), k, bfi_max), index=p.index) for p in pieces]
    else:
        parts = [pd.Series(chapman_maxwell(p.to_numpy(), k), index=p.index) for p in pieces]
    return rows + _yearly_rows(name, "recharge", annual_totals(pd.concat(parts)))


def _wtf_rows(options: WtfOptions, piezometry: Loaded | None, cut) -> list[dict]:
    """Yearly water-table-fluctuation recharge of each piezometer."""
    import pandas as pd

    if piezometry is None or not piezometry.records:
        raise DataError("no [data.groundwater_level] loaded, add it", code="E206")
    rows = []
    for record in piezometry.records:
        head = pd.Series(np.asarray(record.values, dtype=float), pd.DatetimeIndex(record.stamps))
        parts = [
            pd.Series(
                wtf(p.to_numpy(), options.specific_yield, correction=options.correction), p.index
            )
            for p in daily_pieces(cut(head), GAP_DAYS_HEAD)
        ]
        if parts:
            yearly = annual_totals(pd.concat(parts))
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
    """
    import pandas as pd

    def cut(series):
        if series is None or window is None:
            return series
        start, end = (pd.Timestamp(t).normalize() for t in window)
        return series[(series.index >= start) & (series.index <= end)]

    def gauge():
        return cut(gauge_mm_per_day(loaded.get("discharge"), area_km2))

    def weather(variable, unit="mm/day"):
        return cut(on_each_day(basin_series(loaded.get(variable), outline, unit=unit)))

    rows: list[dict] = []
    skipped: dict[str, str] = {}
    for name in options.selected():
        try:
            if name in WEATHER_ESTIMATORS:
                temperature = None
                if "temperature" in ESTIMATORS[name][0]:
                    temperature = weather("temperature", None)
                yearly = weather_estimate(name, weather("precipitation"), temperature)
                found = _yearly_rows(name, ESTIMATORS[name][1], yearly)
            elif name == "wtf":
                found = _wtf_rows(options.wtf, loaded.get("groundwater_level"), cut)
            elif name == "closing_factor":
                if run_water is None:
                    raise DataError("the run has no daily recharge to scale", code="E206")
                factor = closing_factor(gauge(), cut(run_water[0] + run_water[1]))
                found = [_row(name, "factor", factor, unit="-")]
            else:
                found = _baseflow_rows(name, options, gauge())
            if not found:
                raise DataError("no complete year in the window, widen it", code="E206")
            rows += found
        except DataError as error:
            skipped[name] = str(error)  # a comparison never stops the run

    for method, water in (compared or {}).items():
        rows += _yearly_rows(method, "recharge", annual_totals(cut(water[0])))
    if run_water is not None:
        rows += _yearly_rows("run", "recharge", annual_totals(cut(run_water[0])))
    if compared:
        everything = dict(compared) | ({} if run_water is None else {"run": run_water})
        for method, water in everything.items():
            for quantity, daily in zip(("recharge", "runoff"), water, strict=True):
                rows += _monthly_rows(method, quantity, cut(daily))
        for quantity in ("precipitation", "pet"):
            try:
                daily = weather(quantity)
            except DataError as error:
                skipped[f"input {quantity}"] = str(error)
                continue
            if daily is not None:
                rows += _monthly_rows("input", quantity, daily)
    if rain_minus_etr is not None:
        try:
            measured = gauge().dropna()
        except DataError as error:
            skipped["water_balance"] = str(error)
        else:
            balance = cut(rain_minus_etr)
            common = balance.index.intersection(measured.index)
            rows += _monthly_rows("water_balance", "rain_minus_etr", balance[common])
            rows += _monthly_rows("water_balance", "gauged_discharge", measured[common])
    return rows, skipped


# -- options and registries --------------------------------------------------------------


class ChapmanMaxwellOptions(Options):
    """[model.recharge_estimates.chapman_maxwell] daily recession constant k (estimated if unset)."""

    k: float | None = Field(None, gt=0.0, lt=1.0, description="Daily recession constant, -.")


class EckhardtOptions(ChapmanMaxwellOptions):
    """[model.recharge_estimates.eckhardt] recession constant k and BFI_max (estimated if unset)."""

    bfi_max: float | None = Field(None, gt=0.0, lt=1.0, description="Maximum baseflow index, -.")


class WtfOptions(Options):
    """[model.recharge_estimates.wtf] water-table fluctuation parameters."""

    specific_yield: float = Field(..., gt=0.0, le=0.5, description="Specific yield, -.")
    correction: Literal["recession", "none"] = Field(
        "recession",
        description="recession adds the fall the water table would have had without rain.",
    )


class RechargeEstimatesOptions(Options):
    """[model.recharge_estimates] independent recharge estimation settings."""

    methods: list[str] | Literal["all"] = Field(
        "all",
        description="Estimates to make from the records. all leaves wtf out without its yield.",
    )
    chapman_maxwell: ChapmanMaxwellOptions = Field(
        default_factory=ChapmanMaxwellOptions, description="Baseflow filter of Chapman and Maxwell."
    )
    eckhardt: EckhardtOptions = Field(
        default_factory=EckhardtOptions, description="Baseflow filter of Eckhardt."
    )
    wtf: WtfOptions | None = Field(None, description="Water table fluctuation, needs a yield.")
    soil_methods: list[str] | Literal["all"] = Field(
        default_factory=list, description="Soil balances to compare with the recharge of the run."
    )
    soil: SoilOptions | None = Field(
        None, description="Soil column of `soil_methods`, the one of [model.soil] when unset."
    )
    compare_loaded: bool = Field(
        False,
        description="Load [data.recharge] beside the soil balance of the run, to compare them.",
    )

    @field_validator("methods")
    @classmethod
    def _methods_are_known(cls, methods: list[str] | str) -> list[str] | str:
        if methods == "all":
            return methods
        if not methods or any(name not in ESTIMATORS for name in methods):
            raise ValueError(f"methods={methods!r}; pick from {', '.join(ESTIMATORS)} or 'all'.")
        return list(dict.fromkeys(methods))

    @field_validator("soil_methods")
    @classmethod
    def _soil_methods_are_known(cls, laws: list[str] | str) -> list[str] | str:
        if laws == "all":
            return laws
        if any(name not in LAWS for name in laws):
            raise ValueError(f"soil_methods={laws!r}; pick from {', '.join(LAWS)} or 'all'.")
        return list(dict.fromkeys(laws))

    def selected(self) -> tuple[str, ...]:
        """The methods to run; "all" leaves wtf out when no specific yield is given."""
        if self.methods == "all":
            return tuple(n for n in ESTIMATORS if n != "wtf" or self.wtf is not None)
        return tuple(n for n in ESTIMATORS if n in self.methods)

    def laws(self) -> tuple[str, ...]:
        """The soil laws to compare with the run."""
        if self.soil_methods == "all":
            return tuple(LAWS)
        return tuple(n for n in LAWS if n in self.soil_methods)

    @model_validator(mode="after")
    def _cross_checks(self) -> RechargeEstimatesOptions:
        chosen = self.soil_methods == "all" or any(name in LAWS for name in self.soil_methods)
        if self.soil is not None and not chosen:
            raise ValueError("[model.recharge_estimates.soil] requires soil_methods.")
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
