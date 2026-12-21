"""Recharge, [flow.sinks_sources.recharge]: one rate per period and cell, in m/s.

The rate comes from the recharge record of the data when there is one, else from the
`values` of the section. A steady period takes the rule of `first_clim` (the mean of
every period weighted by its length, the first period, or a number in `units`). A rate
keeps its sign: with `negative_to_evt = false` a negative rate is a negative recharge, as
in the v2. With `negative_to_evt = true` the v2 sends the deficit to EVT, which comes in a
later lot, so that case is refused. The native record is kept too, for a solver that
integrates its own steps.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from hydromodpy.errors import ConfigError
from hydromodpy.time import TimeAxis, lengths, mean_on_periods
from hydromodpy.units import to_si


class RechargeOptions(BaseModel):
    """[flow.sinks_sources.recharge]"""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    values: float | list[float] | None = Field(
        None, description="Recharge rate(s) in `units`, one per period or one for all."
    )
    factor: float = Field(1.0, description="Multiplier applied to the rate.")
    first_clim: Literal["mean", "first"] | float = Field(
        "mean", description="Rate of a steady period."
    )
    units: str = Field("mm/day", description="Unit of `values` and of the data record.")
    negative_to_evt: bool = True
    spatial_mode: Literal["auto"] = "auto"
    interpolation_method: Literal["nearest"] = "nearest"


@dataclass(frozen=True)
class Native:
    """A recharge record on its own steps: n + 1 edges (datetime64[s]) and n rates in m/s."""

    edges: np.ndarray
    rates: np.ndarray


def steady_rate(rates: np.ndarray, durations: np.ndarray, first_clim) -> np.ndarray:
    """The rate of a steady period from the rates of all periods (nper, n)."""
    if first_clim == "mean":
        return np.average(rates, axis=0, weights=durations)
    if first_clim == "first":
        return rates[0]
    return np.full(rates.shape[1], float(first_clim))


def period_rates(options: RechargeOptions, time: TimeAxis, n: int, record=None) -> np.ndarray:
    """(nper, n) signed recharge rates in m/s, steady periods by `first_clim`."""
    nper = time.ends.size
    if not options.enabled:
        return np.zeros((nper, n))
    if record is not None:
        per = mean_on_periods(time, record.stamps, record.values)
        rates = np.asarray(
            to_si(np.asarray(per, dtype=float) * options.factor, record.unit, "velocity")
        )
    elif options.values is None:
        return np.zeros((nper, n))
    else:
        values = np.atleast_1d(np.asarray(options.values, dtype=float))
        if values.size == 1:
            values = np.full(nper, values[0])
        if values.size != nper:
            raise ConfigError(
                f"[flow.sinks_sources.recharge] values holds {values.size} rates for {nper} "
                "periods, give one rate or one per period",
                code="E101",
            )
        rates = np.asarray(to_si(values * options.factor, options.units, "velocity"))
    stack = np.repeat(np.asarray(rates, dtype=float).reshape(nper, 1), n, axis=1)
    steady = np.asarray(time.steady, dtype=bool)
    clim = options.first_clim
    if not isinstance(clim, str):
        clim = float(to_si(float(clim) * options.factor, options.units, "velocity"))
    if steady.any():
        stack[steady] = steady_rate(stack, lengths(time), clim)
    if options.negative_to_evt and np.any(stack < 0):
        raise ConfigError(
            "[flow.sinks_sources.recharge] a negative rate goes to EVT, which this version "
            "does not write yet: set negative_to_evt = false or clip the record",
            code="E101",
        )
    return stack


def native_rates(record, time: TimeAxis, factor: float = 1.0) -> Native:
    """The record cut to the run window: its own steps, the last one closed by the run end."""
    stamps = np.asarray(record.stamps, dtype="datetime64[s]")
    values = np.asarray(
        to_si(np.asarray(record.values, dtype=float) * factor, record.unit, "velocity")
    )
    start, end = np.datetime64(time.start, "s"), np.datetime64(time.ends[-1], "s")
    keep = (stamps >= start) & (stamps < end)
    before = np.flatnonzero(stamps < start)
    if not np.any(stamps == start) and before.size:
        keep[before[-1]] = True
        stamps = stamps.copy()
        stamps[before[-1]] = start
    return Native(edges=np.concatenate([stamps[keep], [end]]), rates=values[keep])
