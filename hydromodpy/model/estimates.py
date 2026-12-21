"""[recharge_estimates]: recharge estimated from the weather, the gauge or a piezometer.

None of these numbers enters the model: a range of recharge for the same catchment
(ESPERE, BRGM RP-69538-FR), set beside the run's own. Depths are mm, discharge is
mm/day, heads are m. Kernels take plain arrays, series functions take daily series.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hydromodpy.data.source import Record
from hydromodpy.errors import DataError
from hydromodpy.model.soil import LAWS, SoilOptions
from hydromodpy.scoring import wallingford

if TYPE_CHECKING:
    import pandas as pd

GAP_DAYS_DISCHARGE = 3
GAP_DAYS_HEAD = 5  # longest gap filled by a straight line; a longer one cuts the series
SHARE_OF_A_YEAR = 0.9  # a year counts when its series covers this share of its days


class ChapmanMaxwellOptions(BaseModel):
    """[recharge_estimates.chapman_maxwell] filter parameter, read on the gauge if unset."""

    model_config = ConfigDict(extra="forbid")
    k: float | None = Field(
        None, gt=0.0, lt=1.0, description="Daily recession constant, -, unset reads the gauge."
    )


class EckhardtOptions(ChapmanMaxwellOptions):
    """[recharge_estimates.eckhardt] filter parameters, read on the gauge if unset."""

    bfi_max: float | None = Field(
        None, gt=0.0, lt=1.0, description="Largest baseflow share, -, unset reads Wallingford."
    )


class WtfOptions(BaseModel):
    """[recharge_estimates.wtf] water table fluctuation on each loaded piezometer."""

    model_config = ConfigDict(extra="forbid")
    specific_yield: float = Field(
        ..., gt=0.0, le=0.5, description="Specific yield at the piezometers, -."
    )
    correction: Literal["recession", "none"] = Field(
        "recession",
        description='"recession" adds back the interrupted decline, "none" sums the rises (RISE).',
    )


class RechargeEstimatesOptions(BaseModel):
    """[recharge_estimates] the recharge estimated from the loaded data, set beside the run's."""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = Field(
        description="Whether the run computes the estimates; required, so the table never switches itself on."
    )
    methods: list[str] | Literal["all"] = Field(
        "all", description='Methods to run, or "all", which skips wtf without a specific yield.'
    )
    chapman_maxwell: ChapmanMaxwellOptions = Field(default_factory=ChapmanMaxwellOptions)
    eckhardt: EckhardtOptions = Field(default_factory=EckhardtOptions)
    wtf: WtfOptions | None = Field(None, description="Required when methods names wtf.")
    soil_methods: list[str] | Literal["all"] = Field(
        default_factory=list, description='Soil laws to compare, or "all".'
    )
    soil: SoilOptions | None = Field(
        None, description="Soil the laws run with when the run has none."
    )
    compare_loaded: bool = Field(
        False, description="Comparison-only load of [data.recharge] and [data.runoff]."
    )

    @field_validator("methods")
    @classmethod
    def _methods_are_known(cls, methods: list[str] | str) -> list[str] | str:
        if methods == "all":
            return methods
        if not methods or any(name not in ESTIMATORS for name in methods):
            raise ValueError(
                f'methods = {methods}: write a list taken from {", ".join(ESTIMATORS)}, or "all".'
            )
        return list(dict.fromkeys(methods))

    @field_validator("soil_methods")
    @classmethod
    def _soil_methods_are_known(cls, laws: list[str] | str) -> list[str] | str:
        if laws == "all":
            return laws
        if any(name not in LAWS for name in laws):
            raise ValueError(
                f'soil_methods = {laws}: write a list taken from {", ".join(LAWS)}, or "all".'
            )
        return list(dict.fromkeys(laws))

    @model_validator(mode="after")
    def _cross_checks(self) -> RechargeEstimatesOptions:
        chosen = self.soil_methods == "all" or any(name in LAWS for name in self.soil_methods)
        if self.soil is not None and not chosen:
            raise ValueError(
                '[recharge_estimates.soil] is read by soil_methods only: write soil_methods = "all", or remove the soil table.'
            )
        if self.soil is not None and "method" in self.soil.model_fields_set:
            raise ValueError(
                f"[recharge_estimates.soil] method = {self.soil.method!r} is replaced by each law of soil_methods in turn: remove it."
            )
        if isinstance(self.methods, list) and "wtf" in self.methods and self.wtf is None:
            raise ValueError(
                "methods names wtf, and the water table fluctuation needs the specific yield: "
                "add [recharge_estimates.wtf] with specific_yield = 0.05, for instance."
            )
        return self


def daily_pieces(series: pd.Series, max_gap_days: int) -> list[pd.Series]:
    """Cut a daily series at gaps longer than `max_gap_days`; fill the shorter ones linearly."""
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
    return [piece.interpolate(limit_area="inside") for piece in pieces if piece.notna().sum() >= 10]


def annual_totals(daily: pd.Series) -> pd.Series:
    """Sum per calendar year, for years covered on 90 % of their days, scaled to the full year."""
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


def turc(precipitation_mm: np.ndarray, temperature_c: np.ndarray) -> np.ndarray:
    """Annual effective rainfall, mm, from the annual rain and mean temperature (Turc 1954)."""
    capacity = 300.0 + 25.0 * temperature_c + 0.05 * temperature_c**3
    safe = np.where(capacity > 0, capacity, np.nan)  # under about -10 degC L is not positive
    return precipitation_mm * (1.0 - 1.0 / np.sqrt(0.9 + (precipitation_mm / safe) ** 2))


def guttman_zuckerman(precipitation_mm: np.ndarray) -> np.ndarray:
    """Annual recharge, mm, by the three straight lines of Guttman and Zuckerman (1995)."""
    p = np.asarray(precipitation_mm, dtype=np.float64)
    recharge = np.where(
        p < 600.0, 0.45 * (p - 180.0), np.where(p < 1000.0, 0.88 * (p - 410.0), 0.97 * (p - 463.0))
    )
    return np.maximum(recharge, 0.0)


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
)
"""Upper bound of |CPR| and the correction it gives; 15 above the last bound."""


def kessler_correction(cpr: float) -> float:
    """The correction of the determinative rate, with the sign of `cpr` (Kessler 1967)."""
    for bound, step in KESSLER_STEPS:
        if abs(cpr) < bound:
            return float(np.sign(cpr)) * step
    return float(np.sign(cpr)) * 15.0


def kessler(
    precipitation_mm: np.ndarray, january_april_mm: np.ndarray, september_december_mm: np.ndarray
) -> np.ndarray:
    """Annual recharge, mm, from the share of rain from January to April (Kessler 1967).

    One value per consecutive year; the first has none (NaN), the share being corrected
    by how wet the previous autumn was against the mean autumn.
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
    name: str, precipitation: pd.Series | None, temperature: pd.Series | None
) -> pd.Series:
    """The yearly values, mm, of the weather formula `name` on daily basin series.

    A year counts when covered on 90 % of its days; Kessler also needs the year before.
    """
    import pandas as pd

    if name not in WEATHER_ESTIMATORS:
        raise ValueError(f"{name!r} is not a weather estimator: write one of {WEATHER_ESTIMATORS}.")
    if precipitation is None:
        raise DataError("no precipitation loaded", code="E206")
    rain = annual_totals(precipitation)
    if name == "guttman_zuckerman":
        return pd.Series(guttman_zuckerman(rain.to_numpy()), index=rain.index)
    if name == "turc":
        if temperature is None:
            raise DataError("no temperature loaded", code="E206")
        mean_t = temperature.groupby(temperature.index.year).mean().reindex(rain.index)
        return pd.Series(turc(rain.to_numpy(), mean_t.to_numpy()), index=rain.index).dropna()
    years = rain.index.to_numpy()
    month, by_year = precipitation.index.month, precipitation.index.year
    whole = precipitation.groupby(by_year).sum().reindex(years)
    spring = precipitation[month <= 4].groupby(by_year[month <= 4]).sum().reindex(years)
    autumn = precipitation[month >= 9].groupby(by_year[month >= 9]).sum().reindex(years)
    if years.size < 2 or not np.all(np.diff(years) == 1):
        raise DataError("needs two consecutive complete years of precipitation", code="E206")
    values = kessler(whole.to_numpy(), spring.to_numpy(), autumn.to_numpy())
    return pd.Series(values, index=rain.index).dropna()


@dataclass(frozen=True)
class SteadyRecharge:
    """The recharge record a formula gives a steady run, and the yearly values it averages."""

    record: Record
    yearly: pd.Series


def computed_recharge(
    formula: str,
    precipitation: pd.Series | None,
    temperature: pd.Series | None,
    window: tuple,
) -> SteadyRecharge:
    """The steady recharge of `[data.recharge] formula`, as a record in mm/day over `window`.

    The formula runs on each complete calendar year of the window; the rate is the yearly
    mean over 365.25 days, constant on every day of the window. Laying the record on the
    grid of the precipitation is the caller's.
    """
    import pandas as pd

    start, end = (pd.Timestamp(t) for t in window)

    def cut(series: pd.Series | None) -> pd.Series | None:
        if series is None:
            return None
        return series[(series.index >= start.normalize()) & (series.index <= end)]

    yearly = weather_estimate(formula, cut(precipitation), cut(temperature))
    if yearly.empty:
        raise DataError(
            f'[data.recharge] formula = "{formula}" has no yearly value over {start.date()} to '
            f"{end.date()}: no calendar year is covered on 90 % of its days. Widen [simulation.time] to whole years.",
            code="E201",
        )
    days = pd.date_range(start.normalize(), end.normalize(), freq="D")
    record = Record(
        stamps=days.values.astype("datetime64[s]"),
        values=np.full(days.size, float(yearly.mean()) / 365.25),
        unit="mm/day",
        source=formula,
        variable="recharge",
    )
    return SteadyRecharge(record, yearly)


def chapman_maxwell(discharge: np.ndarray, k: float) -> np.ndarray:
    """Baseflow by the one-parameter filter of Chapman and Maxwell (1996)."""
    q = np.asarray(discharge, dtype=np.float64)
    baseflow = np.empty_like(q)
    baseflow[0] = float(np.min(q[:5]))
    for t in range(1, q.size):
        baseflow[t] = min(q[t], (k * baseflow[t - 1] + (1.0 - k) * q[t]) / (2.0 - k))
    return baseflow


def eckhardt(discharge: np.ndarray, k: float, bfi_max: float) -> np.ndarray:
    """Baseflow by the two-parameter filter of Eckhardt (2005)."""
    q = np.asarray(discharge, dtype=np.float64)
    baseflow = np.empty_like(q)
    baseflow[0] = float(np.min(q[:5]))
    for t in range(1, q.size):
        baseflow[t] = min(
            q[t],
            ((1.0 - bfi_max) * k * baseflow[t - 1] + (1.0 - k) * bfi_max * q[t])
            / (1.0 - k * bfi_max),
        )
    return baseflow


def recession_constant(discharge: np.ndarray, *, min_days: int = 5, skip_days: int = 2) -> float:
    """Daily recession constant k of the gauge, or NaN: mean slope of ln Q over each run
    of `min_days` falling days (first `skip_days` dropped), then k = exp(slope)."""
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
    """The gauge cut at its long gaps, its Wallingford baseflow, and its yearly index."""
    import pandas as pd

    pieces = daily_pieces(gauge, GAP_DAYS_DISCHARGE)
    if not pieces:
        raise DataError("the gauge holds no stretch of 10 days", code="E206")
    wall = pd.concat([pd.Series(wallingford(p.to_numpy()), index=p.index) for p in pieces])
    flow = pd.concat(pieces)
    wall_years = annual_totals(wall)
    flow_years = flow[wall.notna()].groupby(flow[wall.notna()].index.year).sum()
    base_years = wall.dropna().groupby(wall.dropna().index.year).sum()
    return pieces, wall, (base_years / flow_years).reindex(wall_years.index)


def gauge_infiltration_ratio(gauge: pd.Series) -> tuple[float, pd.Series]:
    """The infiltration ratio ESPERE proposes, the lowest yearly Wallingford index, and the
    indices; for the user to copy into `infiltration_ratio`, the gauge never sets it."""
    yearly = wallingford_baseflow(gauge)[2].dropna()
    if yearly.empty:
        raise DataError("no calendar year of the gauge is covered on 90 % of its days", code="E206")
    return round(float(yearly.min()), 2), yearly


def closing_factor(gauge: pd.Series, water: pd.Series) -> float:
    """The number that scales the run's water (recharge plus runoff) onto the gauged volume,
    both in mm/day; 365 days must be common (Abherve 2022, eq. 12)."""
    water = water.dropna()
    common = water.index.intersection(gauge.dropna().index)
    if common.size < 365:
        raise DataError("the gauge and the run share less than a year", code="E206")
    return float(gauge[common].mean() / water[common].mean())


def _recessions(h: np.ndarray, tolerance: float) -> list[tuple[int, int]]:
    """Index of the start (a peak) and the end of each recession of `h`."""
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
    """Daily recharge, mm, by water table fluctuation; the series must have no gap.

    `none` sums the daily rises (RISE). `recession` adds, on each recession of 6 days or
    more falling by more than 2 cm, the decline fitted as an exponential and extended to
    the start of the next recession, where the missed decline is booked. Fitting the
    declines, not the levels, keeps the answer free of the datum.
    """
    h = np.asarray(head_m, dtype=np.float64)
    rises = np.zeros_like(h)
    rises[1:] = np.maximum(np.diff(h), 0.0)
    if correction == "none":
        return 1000.0 * specific_yield * rises
    tolerance = 0.01
    added = np.zeros_like(h)
    recessions = _recessions(h, tolerance)
    for (start, end), (next_start, _) in zip(recessions[:-1], recessions[1:], strict=True):
        if end - start + 1 < 6 or h[start] - h[end] <= 2 * tolerance:
            continue
        declines = -np.diff(h[start : end + 1])
        days = np.arange(declines.size, dtype=np.float64)
        falling = declines > 0
        if falling.sum() < 3:
            continue
        slope, intercept = np.polyfit(days[falling], np.log(declines[falling]), 1)
        if slope >= 0:
            continue  # declines that do not fade are no recession to extend
        missed_days = np.arange(declines.size, next_start - start, dtype=np.float64)
        added[next_start] += float(np.sum(np.exp(intercept + slope * missed_days)))
    return 1000.0 * specific_yield * (rises + added)


ESTIMATORS = {
    "turc": (("precipitation", "temperature"), "effective_rainfall", "Turc (1954)", turc),
    "guttman_zuckerman": (
        ("precipitation",),
        "recharge",
        "Guttman and Zuckerman (1995)",
        guttman_zuckerman,
    ),
    "kessler": (("precipitation",), "recharge", "Kessler (1967)", kessler),
    "wallingford": (("hydrometry",), "recharge", "Gustard et al. (1992)", wallingford),
    "chapman_maxwell": (("hydrometry",), "recharge", "Chapman and Maxwell (1996)", chapman_maxwell),
    "eckhardt": (("hydrometry",), "recharge", "Eckhardt (2005)", eckhardt),
    "wtf": (("piezometry",), "recharge", "Healy and Cook (2002)", wtf),
    "closing_factor": (("hydrometry",), "factor", "Abherve (2022), eq. 12", closing_factor),
}
"""name -> (data families read, quantity given, reference, function). The order is the table's."""

WEATHER_ESTIMATORS = tuple(
    n for n, e in ESTIMATORS.items() if set(e[0]) <= {"precipitation", "temperature"}
)
"""The estimators that read the weather only: a steady run may take one as its recharge."""
