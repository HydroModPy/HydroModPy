"""Recharge and groundwater evaporation per period and cell, in m/s and m.

A positive rate enters the aquifer. With `negative = "evapotranspiration"`, a rate `r` is
split into a recharge `max(r, 0)` and a deficit `max(-r, 0)` the water table gives up as
evapotranspiration. A steady period takes `steady_rate`: the mean of all periods weighted
by their lengths, the first period, or a written rate, applied to each part of the split.

The evapotranspiration of the water table falls linearly from the full rate, when the head
reaches the extraction surface, to zero at the extinction depth under it. The surface and
the depth also serve the routed deficit and the demand a soil left unmet. A record can also
be cut on its own steps for a solver finer than the periods.

    What is taken                    surface                              depth when unset
    a potential rate (and deficit)   ground - surface_offset (2 m)        2 m
    a negative recharge alone        top active layer - offset (0 m)      1 m
    the demand a soil left           level of the drains - offset (0 m)   2 m

These defaults do not depend on `[model.evapotranspiration]` being written, see
`EtpOptions.extraction`.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np

from hydromodpy.errors import ConfigError, DataError
from hydromodpy.model import climate
from hydromodpy.model.climate import WeatherLimits
from hydromodpy.model.column import Column, top_active_layer
from hydromodpy.model.dated import Series, period_values
from hydromodpy.model.recharge_options import (
    EtpOptions,
    RechargeOptions,
    refuse_a_correction_without_a_record,
    refuse_a_point_method_under_a_lumped_mesh,
    refuse_a_rate_written_twice,
    refuse_a_recharge_formula_the_run_cannot_take,
    refuse_a_volume_closure_the_run_cannot_take,
)
from hydromodpy.time import TimeAxis, lengths
from hydromodpy.units import to_si


@dataclass(frozen=True)
class Native:
    """Recharge chronicle on its native steps: ``n + 1`` edges (datetime64[s]) and ``n`` rates (m/s).

    `periods` is the recharge per period and cell built from the same record. A Model whose
    recharge differs from it has been changed, and the chronicle does not speak for it.
    """

    edges: np.ndarray
    rates: np.ndarray
    periods: np.ndarray | None = None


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


# -- period rates and sign split ----------------------------------------------------------


def steady_rows(rows, steady, durations, steady_rate, sign: float | None = None) -> np.ndarray:
    """`rows` `(nper,)` or `(nper, n)` with the steady periods filled by `steady_rate`.

    `sign` picks the part of a written rate a split row holds: 1 the recharge, -1 the deficit.
    """
    out = np.array(rows, dtype=float)
    steady = np.asarray(steady, dtype=bool)
    if not steady.any():
        return out
    if steady_rate == "mean":
        out[steady] = np.average(out, axis=0, weights=durations)
    elif steady_rate == "first":
        out[steady] = out[0].copy()
    else:
        out[steady] = steady_rate if sign is None else max(sign * steady_rate, 0.0)
    return out


def own_rates(
    series: Series | None,
    time: TimeAxis,
    record,
    cells,
    folder: Path,
    policy: str,
    label: str,
) -> np.ndarray:
    """Rate of each period in m/s, `(nper,)` or `(nper, n)`, before the steady rule.

    The rates on the cells come first, then the station records, then the written series.
    """
    if cells is not None:
        return np.asarray(cells, dtype=float)
    stations = _records(record)
    if stations:
        stamps, values = climate.station_mean(stations)
        values = values * to_si(1.0, stations[0].unit, "velocity")
        return climate.on_periods(time, stamps, values, policy, f"the {label} record")
    if series is None:
        return np.zeros(time.ends.size)
    return period_values(series, time, "velocity", folder, coverage_policy=policy, label=label)


def recharge_rates(
    options: RechargeOptions,
    time: TimeAxis,
    n: int,
    record=None,
    cells=None,
    no_recharge=None,
    folder: Path = Path("."),
    policy: str = "refuse",
    limits: WeatherLimits = WeatherLimits(),
) -> Rates:
    """Recharge `(nper, n)` and deficit in m/s; the cells of `no_recharge` receive nothing."""
    stations = _records(record)
    if stations:
        peak = max(float(np.max(np.abs(r.values))) for r in stations)
        peak *= to_si(1.0, stations[0].unit, "velocity") / to_si(1.0, "mm/day", "velocity")
        if peak > limits.max_rain:
            raise DataError(
                f"[data.recharge] reaches {peak:g} mm/day, beyond any daily rainfall; check unit",
                code="E209",
            )
    series = options if options.has_series else None
    alone = series is None and cells is None and not stations
    if alone and isinstance(options.steady_rate, float) and not np.all(time.steady):
        raise ConfigError(
            "[model.recharge] writes steady_rate alone, so the transient periods receive nothing: "
            "write their rate beside it, or load [data.recharge]",
            code="E101",
        )
    own = own_rates(series, time, record, cells, folder, policy, "model.recharge")
    if not np.all(np.isfinite(own)):
        raise DataError("the recharge holds a rate that is not a number", code="E209")
    rate, steady, days = options.steady_rate, time.steady, lengths(time)
    deficit = None
    if options.negative == "evapotranspiration":
        steady_deficit = isinstance(rate, float) and rate < 0.0 and bool(np.any(steady))
        if np.any(own < 0.0) or steady_deficit:
            deficit = _spread(steady_rows(np.maximum(-own, 0.0), steady, days, rate, -1.0), n)
        own = np.maximum(own, 0.0)
    elif np.any(own < 0.0):
        raise ConfigError(
            f"the recharge reaches {float(np.min(own)):g} m/s: write [model] recharge "
            'negative = "evapotranspiration", or correct the record',
            code="E101",
        )
    recharge = _spread(steady_rows(own, steady, days, rate, 1.0), n)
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
    folder: Path = Path("."),
    policy: str = "refuse",
) -> np.ndarray:
    """Potential rate `(nper, n)` in m/s, never negative, steady periods filled."""
    label = "model.evapotranspiration.rate"
    own = np.maximum(own_rates(options.rate, time, record, cells, folder, policy, label), 0.0)
    return _spread(steady_rows(own, time.steady, lengths(time), options.steady_rate), n)


# -- groundwater evaporation --------------------------------------------------------------


def evaporation_surface(column: Column, keep: np.ndarray) -> np.ndarray:
    """Top (m) of the highest active layer where `keep` holds, else the top of the column."""
    layer = top_active_layer(column.idomain)
    tops = np.vstack([column.top[None, :], column.botm[:-1]])
    cell_top = np.where(layer < 0, np.nan, tops[np.maximum(layer, 0), np.arange(layer.size)])
    return np.where(np.asarray(keep, dtype=bool) & (layer >= 0), cell_top, column.top)


def soil_evaporation(
    unmet: np.ndarray,
    column: Column,
    skip: np.ndarray,
    options: EtpOptions,
    band_depth: float = 0.0,
) -> Evaporation:
    """The demand a soil left unmet, taken from the drain level less `surface_offset`.

    A drain with a band of depth `d` sits at `top - d / 2`. `skip` marks open water.
    """
    skip = np.asarray(skip, dtype=bool)
    offset, depth = options.extraction("soil")
    drop = 0.5 * band_depth + offset
    rate = np.array(unmet, dtype=float)
    rate[:, skip] = 0.0
    return Evaporation(rate, evaporation_surface(column, ~skip) - drop, depth)


def etp_evaporation(
    etp: np.ndarray | None,
    deficit: np.ndarray | None,
    column: Column,
    options: EtpOptions | None,
    skip: np.ndarray,
) -> Evaporation | None:
    """The potential rate `etp` and the recharge deficit as one uptake, None without any.

    Without a potential rate the deficit alone leaves from the top of each cell. `options` is
    None without `[model.evapotranspiration]`, which reads as a table that writes nothing.
    """
    options = options or EtpOptions()
    skip = np.asarray(skip, dtype=bool)
    if etp is None:
        if deficit is None:
            return None
        keep = ~skip & (top_active_layer(column.idomain) >= 0)
        rate = np.where(keep[None, :] & (deficit > 0.0), deficit, 0.0)
        if not rate.any():
            return None
        offset, depth = options.extraction("deficit")
        return Evaporation(rate, evaporation_surface(column, keep) - offset, depth)
    rate = np.array(etp if deficit is None else etp + deficit, dtype=float)
    rate[:, skip] = 0.0
    offset, depth = options.extraction("rate")
    return Evaporation(rate, column.top - offset, depth)


# -- native chronicle slicing ---------------------------------------------------------------


def native_rates(record, time: TimeAxis) -> Native | None:
    """Clip a station record to the run window on its native timestamps, returning SI m/s."""
    stations = _records(record)
    if not stations:
        return None
    stamps, values = climate.station_mean(stations)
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


# -- registries -----------------------------------------------------------------------------

TRAITS = {
    "recharge": ("model.recharge", lambda section: section is not None),
    "etp": ("model.evapotranspiration", lambda section: section is not None),
}

RULES = {
    "refuse_a_point_method_under_a_lumped_mesh": (
        ("model", "mesh"),
        refuse_a_point_method_under_a_lumped_mesh,
    ),
    "refuse_a_rate_written_twice": (("model", "data"), refuse_a_rate_written_twice),
    "refuse_a_correction_without_a_record": (("data",), refuse_a_correction_without_a_record),
    "refuse_a_recharge_formula_the_run_cannot_take": (
        ("data", "run"),
        refuse_a_recharge_formula_the_run_cannot_take,
    ),
    "refuse_a_volume_closure_the_run_cannot_take": (
        ("model", "data"),
        refuse_a_volume_closure_the_run_cannot_take,
    ),
}
