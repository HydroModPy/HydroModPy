"""The laws of the daily soil balance: ETP partition, SCS-CN runoff, reservoir routing, pure lag.

Every storage law has the same signature
``(soil, inflow, demand, ru, alpha) -> (etr, soil_end, excess)``, all terms in mm and rates in
mm/day, and closes ``soil + inflow = etr + soil_end + excess``. A law that does not read
``alpha`` says so in its docstring. ``LAWS`` keys the laws by the ``method`` name of
``[model.soil]``.

The runoff laws: the SCS curve number turns rain into runoff (SCS 1972, with the antecedent
moisture conversion of Chow et al. 1988), a linear reservoir routes it over ``runoff_time``
days, and a pure delay of ``runoff_lag`` days holds the rest in transit.

Units: mm, mm/day, days.
References: Allen et al. (1998) FAO-56; Thornthwaite (1948); Dingman (2008); Edijatno and
Michel (1989); SCS (1972); Chow, Maidment and Mays (1988).
"""

from __future__ import annotations

import numpy as np

# SCS (1972) tabulates the potential retention S = 1000 / CN - 10 in inches, i.e. 25400 / CN - 254 mm.
TEN_INCH_MM = 254.0
# Chow, Maidment and Mays (1988), Table 10.1, AMC conversions of the tabulated AMC-II CN:
# CN-I = 4.2 CN / (10 - 0.058 CN) and CN-III = 23 CN / (10 + 0.13 CN).
CN_I_NUMERATOR = 4.2
CN_I_SLOPE = 0.058
CN_III_NUMERATOR = 23.0
CN_III_SLOPE = 0.13


# -- storage laws (all terms in mm; close soil + inflow = etr + soil_end + excess) ----------


def fao56(
    soil: np.ndarray, inflow: np.ndarray, demand: np.ndarray, ru: np.ndarray, alpha: float
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """FAO-56 dual-slope stress law (Allen et al. 1998, eq. 84; HBV LP).

    ``wet = soil + inflow``; ``etr = min(wet, demand * min(1, wet / (alpha * ru)))`` for
    ``ru > 0`` (else ``min(wet, demand)``); excess overflows above ``ru``.
    ``alpha`` is the share of RU above which ETR runs at the full rate, i.e.
    ``alpha = 1 - p`` with ``p`` the FAO-56 readily available share of Allen et al. (1998).
    """
    wet = soil + inflow
    has_store = ru > 0
    stress = np.ones_like(wet)
    stress[has_store] = np.minimum(1.0, wet[has_store] / (alpha * ru[has_store]))
    etr = np.minimum(wet, demand * stress)
    remaining = wet - etr
    excess = np.maximum(0.0, remaining - ru)
    return etr, remaining - excess, excess


def thornthwaite(
    soil: np.ndarray, inflow: np.ndarray, demand: np.ndarray, ru: np.ndarray, alpha: float
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Thornthwaite (1948) bucket law (ESPERE, BRGM RP-69538-FR): zero soil resistance.

    ``etr = min(soil + inflow, demand)``; water above ``ru`` overflows as ``excess``.
    ``alpha`` is not read by this law.
    """
    del alpha
    wet = soil + inflow
    etr = np.minimum(wet, demand)
    remaining = wet - etr
    excess = np.maximum(0.0, remaining - ru)
    return etr, remaining - excess, excess


def dingman(
    soil: np.ndarray, inflow: np.ndarray, demand: np.ndarray, ru: np.ndarray, alpha: float
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Dingman (2008) exponential drying bucket (ESPERE, BRGM RP-69538-FR).

    Wet day (``inflow >= demand``): ``soil_end = min(soil + inflow - demand, ru)`` with overflow.
    Dry day: ``soil_end = soil * exp((inflow - demand) / ru)`` (0 if ``ru = 0``), ``excess = 0``.
    ``alpha`` is not read by this law.
    """
    del alpha
    wet_day = inflow >= demand
    safe_ru = np.where(ru > 0, ru, 1.0)
    dry_soil = np.where(ru > 0, soil * np.exp(np.minimum(inflow - demand, 0.0) / safe_ru), 0.0)
    filled = soil + inflow - demand
    wet_end = np.minimum(filled, ru)
    soil_end = np.where(wet_day, wet_end, dry_soil)
    excess = np.where(wet_day, filled - wet_end, 0.0)
    return soil + inflow - soil_end - excess, soil_end, excess


def edijatno_michel(
    soil: np.ndarray, inflow: np.ndarray, demand: np.ndarray, ru: np.ndarray, alpha: float
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """GR production store of Edijatno and Michel (1989) without deep percolation.

    With ``level = soil / ru``, wet days fill by ``ru * (level + tanh(P_n / ru)) / (1 + level * tanh(P_n / ru))``
    and dry days empty by ``ru * level * (1 - tanh(E_n / ru)) / (1 + (1 - level) * tanh(E_n / ru))``.
    ``alpha`` is not read by this law.
    """
    del alpha
    has_store = ru > 0
    safe_ru = np.where(has_store, ru, 1.0)
    level = soil / safe_ru
    net_rain = np.maximum(inflow - demand, 0.0)
    t_rain = np.tanh(net_rain / safe_ru)
    filled = safe_ru * (level + t_rain) / (1.0 + level * t_rain)
    t_dry = np.tanh(np.maximum(demand - inflow, 0.0) / safe_ru)
    emptied = safe_ru * level * (1.0 - t_dry) / (1.0 + (1.0 - level) * t_dry)
    wet_day = inflow >= demand
    soil_end = np.where(has_store, np.where(wet_day, filled, emptied), 0.0)
    excess = np.where(has_store, np.where(wet_day, net_rain - (soil_end - soil), 0.0), net_rain)
    return soil + inflow - soil_end - excess, soil_end, excess


# -- SCS curve number runoff ------------------------------------------------------------------


def _retention_of_cn(cn: float | np.ndarray) -> np.ndarray:
    """SCS potential retention ``S = 25400 / CN - 254`` mm (``1000 / CN - 10`` inches, SCS 1972)."""
    return TEN_INCH_MM * (100.0 / cn - 1.0)


def retention_mm(cn: float | np.ndarray, wetness: np.ndarray) -> np.ndarray:
    """SCS retention ``S`` (mm) interpolated linearly from AMC I (``wetness = 0``) to AMC III (``wetness = 1``).

    The dry and wet curve numbers are the AMC conversions of Chow, Maidment and Mays (1988),
    Table 10.1, of the tabulated AMC-II ``cn``: ``CN-I = 4.2 CN / (10 - 0.058 CN)`` and
    ``CN-III = 23 CN / (10 + 0.13 CN)``, each with ``S = 25400 / CN - 254`` mm.
    """
    cn_dry = CN_I_NUMERATOR * cn / (10.0 - CN_I_SLOPE * cn)
    cn_wet = CN_III_NUMERATOR * cn / (10.0 + CN_III_SLOPE * cn)
    s_dry = _retention_of_cn(cn_dry)
    s_wet = _retention_of_cn(cn_wet)
    return s_dry + (s_wet - s_dry) * wetness


def curve_number_runoff(
    precipitation: np.ndarray, retention: np.ndarray, initial_abstraction: float
) -> np.ndarray:
    """SCS-CN runoff (mm/day): ``(P - a S)^2 / (P + (1 - a) S)`` above ``a S``, else 0.

    ``a`` is the initial abstraction, a share of the retention ``S``: 0.2 in SCS (1972).
    """
    excess = precipitation - initial_abstraction * retention
    return np.where(excess > 0.0, excess * excess / (excess + retention), 0.0)


# -- routing: linear reservoir and pure lag --------------------------------------------------


def route_linear_reservoir(
    inflow: np.ndarray, storage_mm: np.ndarray, time_constant_days: float
) -> tuple[np.ndarray, np.ndarray]:
    """Exact 1-day integration of ``dS/dt = I - S / k`` under constant daily ``inflow`` (mm/day)."""
    k = time_constant_days
    new_storage = inflow * k + (storage_mm - inflow * k) * np.exp(-1.0 / k)
    return inflow - (new_storage - storage_mm), new_storage


def apply_runoff_lag(
    series_mm: np.ndarray, lag_days: float, history_mm: np.ndarray | None = None
) -> np.ndarray:
    """Pure travel-time delay of ``lag_days`` on ``(T, N)`` runoff, linearly interpolated.

    ``history_mm`` holds the ``(T_h, N)`` runoff preceding day 0 (a spin-up cycle), so the
    delayed series starts on the water already in transit instead of zeros.
    """
    if lag_days == 0.0:
        return series_mm
    n_days, n_cols = series_mm.shape
    whole, frac = int(np.floor(lag_days)), lag_days - np.floor(lag_days)

    def shifted(k: int) -> np.ndarray:
        if k == 0:
            return series_mm
        avail = 0 if history_mm is None else history_mm.shape[0]
        tail = history_mm[-min(k, avail) :] if avail > 0 else np.zeros((0, n_cols))
        before = np.concatenate([np.zeros((k - tail.shape[0], n_cols)), tail], axis=0)
        return np.concatenate([before, series_mm], axis=0)[:n_days]

    return (
        shifted(whole) if frac == 0.0 else (1.0 - frac) * shifted(whole) + frac * shifted(whole + 1)
    )


def transit_in_history(history_mm: np.ndarray, lag_days: float) -> np.ndarray:
    """Water still in transit at the end of a spin-up history (mm per column, shape ``(N,)``).

    The pure delay holds the part of the history runoff that has not left yet; running the store
    recurrence ``S(t) = S(t-1) + inflow - outflow`` over the history gives exactly that store.
    """
    lagged = apply_runoff_lag(history_mm, lag_days)
    return np.cumsum(history_mm - lagged, axis=0)[-1]


LAWS = {
    "fao56": fao56,
    "thornthwaite": thornthwaite,
    "dingman": dingman,
    "edijatno_michel": edijatno_michel,
}
"""Storage laws of the soil reservoir, keyed by the ``method`` option."""
