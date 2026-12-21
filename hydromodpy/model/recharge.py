"""Aquifer recharge and groundwater evaporation rates per stress period and cell (SI: m/s, m).

Sign convention: a positive recharge rate enters the aquifer; a negative net rate is a net
loss. When ``negative_to_evt`` is true, each rate ``r`` is split into non-negative
recharge ``max(r, 0)`` and evaporation deficit ``max(-r, 0)`` routed to the EVT package.
Steady stress periods receive the ``first_clim`` rule (length-weighted mean, first period,
or explicit constant) evaluated after the split.

Also builds the ``Evaporation`` surface and extinction depth (from direct ETP, routed
deficit, or soil residual ETP) and slices native forcing chronicles onto stress periods for
sub-period solvers.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

import numpy as np

from hydromodpy.errors import ConfigError, DataError
from hydromodpy.model import climate
from hydromodpy.model.climate import MAX_PLAUSIBLE_MM_DAY
from hydromodpy.model.column import Column, top_active_layer
from hydromodpy.model.recharge_options import (
    _ETP,
    _RECHARGE,
    EtpOptions,
    RechargeOptions,
    refuse_a_point_method_under_a_lumped_mesh,
    refuse_a_recharge_formula_the_run_cannot_take,
    refuse_a_recharge_the_model_would_not_read,
    refuse_a_volume_closure_the_run_cannot_take,
)
from hydromodpy.time import TimeAxis, lengths
from hydromodpy.units import to_si

# A routed deficit alone gets the classic 1 m EVT extinction depth (MODFLOW EVT default).
DEFAULT_DEFICIT_EXTINCTION_DEPTH_M = 1.0
# EVT divides by the extinction depth, so it must stay strictly positive.
MIN_EXTINCTION_DEPTH_M = 1e-6


@dataclass(frozen=True)
class Native:
    """Recharge chronicle on its native steps: ``n + 1`` edges (datetime64[s]) and ``n`` rates (m/s)."""

    edges: np.ndarray
    rates: np.ndarray


@dataclass(frozen=True)
class Rates:
    """Per-period aquifer recharge ``(nper, n)`` in m/s and optional routed deficit (m/s)."""

    recharge: np.ndarray
    deficit: np.ndarray | None


@dataclass(frozen=True)
class Evaporation:
    """Groundwater evaporation: rate ``(nper, n)`` m/s, reference surface ``(n,)`` m, extinction depth m."""

    rate: np.ndarray
    surface: np.ndarray
    depth: float


# -- period rates and sign split ------------------------------------------------------------


def one_period_rate(values, steady: bool, first_clim, durations=None) -> float:
    """Collapse a multi-step rate sequence to one period (first value if steady+'first', else mean)."""
    arr = np.asarray(values, dtype=float).reshape(-1)
    if steady and first_clim == "first":
        return float(arr[0])
    if durations is None:
        return float(np.mean(arr))
    weights = np.asarray(durations, dtype=float).reshape(-1)
    if weights.size != arr.size or not np.all(np.isfinite(weights) & (weights > 0.0)):
        raise ConfigError(
            f"{arr.size} rates require {arr.size} positive period lengths, got {weights.tolist()}",
            code="E101",
        )
    return float(np.average(arr, weights=weights))


def clim_si(options: RechargeOptions | EtpOptions) -> str | float:
    """Return ``first_clim`` in m/s (scaled by ``factor`` for recharge) or keyword unchanged."""
    if isinstance(options.first_clim, str):
        return options.first_clim
    factor = options.factor if isinstance(options, RechargeOptions) else 1.0
    return float(to_si(options.first_clim, options.units, "velocity")) * factor


def first_clim_rows(rows, steady, durations, first_clim, sign: float | None = 1.0) -> np.ndarray:
    """Fill steady periods according to ``first_clim`` (``'mean'``, ``'first'``, or signed constant)."""
    out = np.array(rows, dtype=float)
    steady = np.asarray(steady, dtype=bool)
    if not steady.any():
        return out
    if first_clim == "mean":
        out[steady] = np.average(out, axis=0, weights=durations)
    elif first_clim == "first":
        out[steady] = out[0].copy()
    else:
        out[steady] = float(first_clim) if sign is None else max(sign * float(first_clim), 0.0)
    return out


def own_rates(
    options: RechargeOptions | EtpOptions,
    time: TimeAxis,
    n: int,
    record=None,
    cells=None,
    record_lengths=None,
    policy: str = "fail",
) -> np.ndarray:
    """Per-period rates before ``first_clim`` in m/s, shape ``(nper,)`` or ``(nper, n)``."""
    is_recharge = isinstance(options, RechargeOptions)
    label = _RECHARGE if is_recharge else _ETP
    if cells is not None:
        return np.asarray(cells, dtype=float)
    stations = _records(record)
    if stations:
        factor = options.factor if is_recharge else 1.0
        scaled = [replace(r, values=np.asarray(r.values, dtype=float) * factor) for r in stations]
        stamps, values = climate.station_mean(scaled)
        if is_recharge:
            to_mm_day = to_si(1.0, stations[0].unit, "velocity") / to_si(1.0, "mm/day", "velocity")
            peak = max(float(np.max(np.abs(r.values))) for r in scaled) * to_mm_day
            if peak > MAX_PLAUSIBLE_MM_DAY:
                raise DataError(
                    f"[data.recharge] reaches {peak:g} mm/day, beyond any daily rainfall; check unit",
                    code="E209",
                )
        values = values * to_si(1.0, stations[0].unit, "velocity")
        return climate.on_periods(time, stamps, values, policy, f"the {label} record")
    return _from_values(options, time, n, record_lengths, label)


def recharge_rates(
    options: RechargeOptions,
    time: TimeAxis,
    n: int,
    record=None,
    cells=None,
    no_recharge=None,
    record_lengths=None,
    policy: str = "fail",
) -> Rates:
    """Compute ``(nper, n)`` recharge and optional routed deficit in m/s (zero on ``no_recharge``)."""
    nper = time.ends.size
    if not options.enabled:
        return Rates(np.zeros((nper, n)), None)
    if options.soil is not None and cells is None and not _records(record):
        raise ConfigError(
            f"[{_RECHARGE}.soil] computes recharge; pass soil rates via `cells`", code="E101"
        )
    own = own_rates(options, time, n, record, cells, record_lengths, policy)
    if not np.all(np.isfinite(own)):
        raise DataError(f"recharge contains non-finite rates over {nper} periods", code="E209")
    clim, steady, lens = clim_si(options), time.steady, lengths(time)
    has_negative = bool(np.any(own < 0.0))
    deficit = None
    if options.negative_to_evt:
        if has_negative or (isinstance(clim, float) and clim < 0.0 and bool(np.any(steady))):
            deficit = _spread(first_clim_rows(np.maximum(-own, 0.0), steady, lens, clim, -1.0), n)
        own = np.maximum(own, 0.0)
    elif has_negative:
        raise ConfigError(
            f"{_RECHARGE} has negative rate ({float(np.min(own)):g} m/s) with negative_to_evt = false; "
            "enable negative_to_evt or clip the record",
            code="E101",
        )
    recharge = _spread(first_clim_rows(own, steady, lens, clim), n)
    if no_recharge is not None and np.any(no_recharge):
        recharge = recharge.copy()
        recharge[:, np.asarray(no_recharge, dtype=bool)] = 0.0
    return Rates(recharge, deficit)


def etp_rates(
    options: EtpOptions,
    time: TimeAxis,
    n: int,
    record=None,
    cells=None,
    record_lengths=None,
    policy: str = "fail",
) -> np.ndarray:
    """Return non-negative ``(nper, n)`` ETP rates in m/s with ``first_clim`` applied to steady periods."""
    if not options.enabled:
        return np.zeros((time.ends.size, n))
    own = np.maximum(own_rates(options, time, n, record, cells, record_lengths, policy), 0.0)
    return _spread(first_clim_rows(own, time.steady, lengths(time), clim_si(options), None), n)


# -- groundwater evaporation ----------------------------------------------------------------


def evaporation_surface(column: Column, keep: np.ndarray) -> np.ndarray:
    """Top elevation (m) of the highest active layer where ``keep`` holds, else ``column.top``."""
    layer = top_active_layer(column.idomain)
    tops = np.vstack([column.top[None, :], column.botm[:-1]])
    cell_top = np.where(layer < 0, np.nan, tops[np.maximum(layer, 0), np.arange(layer.size)])
    return np.where(np.asarray(keep, dtype=bool) & (layer >= 0), cell_top, column.top)


def routed_evaporation(
    deficit: np.ndarray | None, column: Column, skip: np.ndarray, depth: float
) -> Evaporation | None:
    """Build ``Evaporation`` from a routed recharge deficit, masked on ``skip`` (ocean/stream/lake)."""
    if deficit is None:
        return None
    keep = ~np.asarray(skip, dtype=bool) & (top_active_layer(column.idomain) >= 0)
    rate = np.where(keep[None, :] & (deficit > 0.0), deficit, 0.0)
    if not rate.any():
        return None
    return Evaporation(
        rate, evaporation_surface(column, keep), max(float(depth), MIN_EXTINCTION_DEPTH_M)
    )


def soil_evaporation(
    rate: np.ndarray,
    column: Column,
    skip: np.ndarray,
    options: EtpOptions,
    band_depth: float = 0.0,
    drain_active: bool = False,
) -> Evaporation:
    """Residual soil ETP placed at the drain level minus any explicit ``surface_offset`` (m)."""
    skip = np.asarray(skip, dtype=bool)
    offset = options.surface_offset if "surface_offset" in options.model_fields_set else 0.0
    band = 0.5 * band_depth if drain_active and band_depth > 0.0 else 0.0
    out = np.array(rate, dtype=float)
    out[:, skip] = 0.0
    return Evaporation(
        out, evaporation_surface(column, ~skip) - band - offset, float(options.extinction_depth)
    )


def etp_evaporation(
    etp: np.ndarray | None,
    deficit: np.ndarray | None,
    column: Column,
    options: EtpOptions | None,
    skip: np.ndarray,
) -> Evaporation | None:
    """Combine direct ETP and routed deficit into ``Evaporation`` (or deficit alone at 1 m depth)."""
    if etp is None:
        return routed_evaporation(deficit, column, skip, DEFAULT_DEFICIT_EXTINCTION_DEPTH_M)
    rate = np.asarray(etp if deficit is None else etp + deficit, dtype=float)
    skip = np.asarray(skip, dtype=bool)
    if skip.any():
        rate = rate.copy()
        rate[:, skip] = 0.0
    return Evaporation(rate, column.top - options.surface_offset, float(options.extinction_depth))


# -- native chronicle slicing ---------------------------------------------------------------


def native_rates(record, time: TimeAxis, factor: float = 1.0) -> Native | None:
    """Clip a station record to the run window on its native timestamps, returning SI m/s."""
    stations = _records(record)
    if not stations:
        return None
    scaled = [replace(r, values=np.asarray(r.values, dtype=float) * factor) for r in stations]
    stamps, values = climate.station_mean(scaled)
    stamps = np.asarray(stamps, dtype="datetime64[s]")
    values = np.asarray(to_si(np.asarray(values, dtype=float), stations[0].unit, "velocity"))
    start, end = np.datetime64(time.start, "s"), np.datetime64(time.ends[-1], "s")
    keep = (stamps >= start) & (stamps < end)
    before = np.flatnonzero(stamps < start)
    if not np.any(stamps == start) and before.size:
        keep[before[-1]] = True
        stamps = stamps.copy()
        stamps[before[-1]] = start
    if not keep.any():
        return None
    return Native(edges=np.concatenate([stamps[keep], [end]]), rates=values[keep])


def native_pieces(
    edges, values, period_lengths, start
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Split native steps at stress-period boundaries, returning ``(rates, durations_s, period_idx)``."""
    edges = np.asarray(edges, dtype="datetime64[s]")
    values = np.asarray(values, dtype=float)
    if not len(period_lengths):
        return values, np.diff(edges.astype(np.int64)).astype(float), np.arange(values.size)
    t = (edges - np.datetime64(start, "s")).astype(np.int64).astype(float)
    bounds = np.cumsum(np.asarray(period_lengths, dtype=float))
    cuts = np.unique(np.concatenate(([0.0], bounds)))
    rate, dur, per = [], [], []
    for a, b, r in zip(t[:-1], t[1:], values, strict=True):
        x = np.concatenate(([a], cuts[(cuts > a) & (cuts < b)], [b]))
        rate += [float(r)] * (len(x) - 1)
        dur += list(np.diff(x))
        per += list(np.minimum(np.searchsorted(bounds, x[1:], side="left"), len(bounds) - 1))
    return np.array(rate), np.array(dur), np.array(per, dtype=np.int64)


# -- internals ------------------------------------------------------------------------------


def _records(record) -> tuple:
    return () if record is None else (record,) if hasattr(record, "stamps") else tuple(record)


def _spread(rows: np.ndarray, n: int) -> np.ndarray:
    return np.repeat(rows[:, None], n, axis=1) if rows.ndim == 1 else rows


def _from_values(
    options: RechargeOptions | EtpOptions, time: TimeAxis, n: int, record_lengths, label: str
) -> np.ndarray:
    nper = time.ends.size
    factor = options.factor if isinstance(options, RechargeOptions) else 1.0
    scale = float(to_si(1.0, options.units, "velocity")) * factor
    values = options.values
    if isinstance(values, dict):
        missing = sorted(set(range(nper)) - set(values))
        if missing:
            raise ConfigError(
                f"{label}.values misses period(s) {missing} of {nper}; state every period or use a scalar/list",
                code="E101",
            )
        outside = sorted(set(values) - set(range(nper)))
        if outside:
            raise ConfigError(
                f"{label}.values names period(s) {outside} outside 0..{nper - 1}", code="E101"
            )
        return np.array([values[k] for k in range(nper)], dtype=float) * scale
    array = np.atleast_1d(np.asarray(values, dtype=float))
    if array.size == 1:
        return np.full(nper, array[0] * scale)
    if array.size == n:
        return np.repeat((array * scale)[None, :], nper, axis=0)
    if array.size == nper:
        return array * scale
    if nper == 1:
        return np.array(
            [
                one_period_rate(
                    array * scale, bool(time.steady[0]), options.first_clim, record_lengths
                )
            ]
        )
    raise ConfigError(
        f"{label}.values has {array.size} rates for {nper} periods; give 1, {nper}, or {n} (per cell)",
        code="E101",
    )


# -- registries -----------------------------------------------------------------------------

TRAITS = {
    "recharge": (_RECHARGE, lambda s: s is not None and s.enabled),
    "etp": (_ETP, lambda s: s is not None and s.enabled),
}

RULES = {
    "refuse_a_point_method_under_a_lumped_mesh": (
        ("flow", "mesh"),
        refuse_a_point_method_under_a_lumped_mesh,
    ),
    "refuse_a_recharge_the_model_would_not_read": (
        ("flow", "data"),
        refuse_a_recharge_the_model_would_not_read,
    ),
    "refuse_a_recharge_formula_the_run_cannot_take": (
        ("flow", "data"),
        refuse_a_recharge_formula_the_run_cannot_take,
    ),
    "refuse_a_volume_closure_the_run_cannot_take": (
        ("flow", "data"),
        refuse_a_volume_closure_the_run_cannot_take,
    ),
}
