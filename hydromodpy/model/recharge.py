"""Recharge and ETP, [flow.sinks_sources.recharge] and [flow.sinks_sources.etp].

The own rate of a period comes from a loaded record, from the cells of a grid or of
stations, or from the `values` of the section, converted by one multiplier
`unit factor * factor` (the v2 order). A steady period takes the rule of `first_clim`
after the clip, so its mean is the mean of the clipped rates, and a negative rate is
split: the recharge part keeps `max(rate, 0)`, the deficit `max(-rate, 0)` becomes the
evaporation rate of the cell when `negative_to_evt` holds.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hydromodpy.errors import ConfigError, DataError
from hydromodpy.mesh.plan import LUMPED
from hydromodpy.model import climate
from hydromodpy.model.column import Column, top_active_layer
from hydromodpy.model.soil import SoilOptions
from hydromodpy.time import TimeAxis, lengths
from hydromodpy.units import Length, to_si

MAX_PLAUSIBLE_MM_DAY = 1000.0
Method = Literal["nearest", "linear", "idw", "area"]
Mode = Literal["auto", "homogeneous", "heterogeneous"]
_RECHARGE = "flow.sinks_sources.recharge"
_ETP = "flow.sinks_sources.etp"


def _first_clim(value):
    if isinstance(value, str):
        text = value.strip().lower()
        if text not in ("mean", "first"):
            raise ValueError("first_clim must be 'mean', 'first', or a numeric value.")
        return text
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("first_clim must be 'mean', 'first', or a numeric value.")
    return float(value)


def _flat(values) -> np.ndarray:
    """The numbers of a `values` payload, a table by its entries."""
    items = list(values.values()) if isinstance(values, dict) else values
    return np.atleast_1d(np.asarray(items, dtype=float)).reshape(-1)


def _finite(values, label: str):
    array = _flat(values)
    if array.size == 0 or not np.all(np.isfinite(array)):
        raise ValueError(f"{label} must contain only finite numeric values, and at least one.")
    return values


class ScenarioOptions(BaseModel):
    """[flow.sinks_sources.recharge.scenario] the mean year, with dry years put in a row."""

    model_config = ConfigDict(extra="forbid")
    dry_years: list[int] = Field(default_factory=list, description="Years of the dry year.")
    repeat: int = Field(0, ge=0, le=50, description="Dry years put in a row, in years.")
    start: int | None = Field(None, description="Calendar year of the first dry year.")

    @model_validator(mode="after")
    def _together(self) -> ScenarioOptions:
        if bool(self.dry_years) != (self.repeat > 0) or bool(self.dry_years) != (
            self.start is not None
        ):
            raise ValueError(
                "dry_years, repeat and start go together: write the three to insert dry years, or none of them for the mean year alone."
            )
        return self


class RechargeOptions(BaseModel):
    """[flow.sinks_sources.recharge] `heterogeneous_source` of the v2 is an argument, not a key."""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = Field(description="Whether the model receives this recharge. Required.")
    values: float | list[float] | dict[int, float] = Field(
        0.0, description="Rate in `units`: one, one per period, or per cell."
    )
    factor: float = Field(1.0, gt=0.0, description="Multiplier of the rate in force, no unit.")
    soil: SoilOptions | None = Field(None, description="Soil reservoir that computes the recharge.")
    scenario: ScenarioOptions | None = Field(None, description="Mean year with dry years.")
    first_clim: Literal["mean", "first"] | float = Field(
        "mean", description="Steady period rate: keyword or number."
    )
    units: str = Field("mm/day", description="Unit of `values`, a velocity.")
    negative_to_evt: bool = Field(True, description="Send a negative rate to the evaporation.")
    spatial_mode: Mode = Field("auto", description="How a loaded grid or station set is read.")
    interpolation_method: Method = Field("nearest", description="Grid or stations on the cells.")

    @field_validator("first_clim", mode="before")
    @classmethod
    def _clim(cls, v):
        return _first_clim(v)

    @field_validator("values")
    @classmethod
    def _values(cls, v):
        return _finite(v, f"{_RECHARGE}.values")

    @field_validator("units")
    @classmethod
    def _units(cls, v):
        to_si(1.0, v, "velocity")
        return v

    @model_validator(mode="after")
    def _policy(self) -> RechargeOptions:
        if not self.negative_to_evt:
            if np.any(_flat(self.values) < 0.0):
                raise ValueError(f"{_RECHARGE}.values must be non-negative.")
            if isinstance(self.first_clim, float) and self.first_clim < 0.0:
                raise ValueError(
                    f"{_RECHARGE}.first_clim = {self.first_clim} is a negative rate, and negative_to_evt is false: a steady period cannot take it. Set negative_to_evt = true to route it to EVT, or give a rate of zero or more."
                )
        if self.soil is not None:
            if "values" in self.model_fields_set:
                raise ValueError(
                    f"{_RECHARGE}.values = {self.values!r} is ignored when [{_RECHARGE}.soil] computes the recharge: remove values, or remove the soil section to impose this rate."
                )
            if self.scenario is not None:
                raise ValueError(
                    f"[{_RECHARGE}.scenario] rebuilds the loaded recharge, and [{_RECHARGE}.soil] computes it from the weather: remove one of them."
                )
            if self.factor != 1.0:
                raise ValueError(
                    f"{_RECHARGE}.factor = {self.factor!r} has no rate to multiply beside [{_RECHARGE}.soil]: remove one of them."
                )
        return self


class EtpOptions(BaseModel):
    """[flow.sinks_sources.etp] `heterogeneous_source` of the v2 is an argument, not a key."""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = Field(description="Whether the model takes this evapotranspiration. Required.")
    values: float | list[float] | dict[int, float] = Field(
        0.0, description="Rate in `units`, never negative."
    )
    first_clim: Literal["mean", "first"] | float = Field(
        "mean", description="Steady period rate: keyword or number."
    )
    units: str = Field("mm/day", description="Unit of `values`, a velocity.")
    surface_offset: Length = Field(2.0, ge=0.0, description="Surface below its reference, m.")
    extinction_depth: float = Field(
        2.0, gt=0.0, description="Extinction depth under the surface, m."
    )
    spatial_mode: Mode = Field("auto", description="How a loaded grid or station set is read.")
    interpolation_method: Method = Field("nearest", description="Grid or stations on the cells.")

    @field_validator("first_clim", mode="before")
    @classmethod
    def _clim(cls, v):
        return _first_clim(v)

    @field_validator("values")
    @classmethod
    def _values(cls, v):
        _finite(v, f"{_ETP}.values")
        if np.any(_flat(v) < 0.0):
            raise ValueError(f"{_ETP}.values must be non-negative.")
        return v

    @field_validator("units")
    @classmethod
    def _units(cls, v):
        to_si(1.0, v, "velocity")
        return v


@dataclass(frozen=True)
class Native:
    """A recharge record on its own steps: n + 1 edges (datetime64[s]) and n rates in m/s."""

    edges: np.ndarray
    rates: np.ndarray


@dataclass(frozen=True)
class Rates:
    """Recharge (nper, n) in m/s, and the deficit it routes to evaporation, or None."""

    recharge: np.ndarray
    deficit: np.ndarray | None


@dataclass(frozen=True)
class Evaporation:
    """What takes water out of the aquifer: rate (nper, n) m/s, surface (n,) m, depth m."""

    rate: np.ndarray
    surface: np.ndarray
    depth: float


# -- the own rate of each period -------------------------------------------------------------


def _records(record) -> tuple:
    return () if record is None else (record,) if hasattr(record, "stamps") else tuple(record)


def one_period_rate(values, steady: bool, first_clim, durations=None) -> float:
    """The rate of a one-period run that reads a longer record of `values`."""
    values = np.asarray(values, dtype=float).reshape(-1)
    if steady and first_clim == "first":
        return float(values[0])
    if durations is None:
        return float(np.mean(values))
    weights = np.asarray(durations, dtype=float).reshape(-1)
    if weights.size != values.size or not np.all(np.isfinite(weights) & (weights > 0.0)):
        raise ConfigError(
            f"{values.size} period rates need {values.size} positive period lengths, got {weights.tolist()}: give one length per rate",
            code="E101",
        )
    return float(np.average(values, weights=weights))


def _from_values(options, time: TimeAxis, n: int, first_clim, record_lengths, label: str):
    """The own rates of the `values` of a section, (nper,) or (nper, n), in m/s, by one multiplier."""
    nper = time.ends.size
    scale = float(to_si(1.0, options.units, "velocity")) * getattr(options, "factor", 1.0)
    values = options.values
    if isinstance(values, dict):
        missing = sorted(set(range(nper)) - set(values))
        if missing:
            raise ConfigError(
                f"{label}.values gives no rate for period(s) {missing} of the {nper} periods of this run: state every period, or give one number or one list",
                code="E101",
            )
        outside = sorted(set(values) - set(range(nper)))
        if outside:
            raise ConfigError(
                f"{label}.values names period(s) {outside}, outside the {nper} periods of this run",
                code="E101",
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
            [one_period_rate(array * scale, bool(time.steady[0]), first_clim, record_lengths)]
        )
    raise ConfigError(
        f"{label}.values holds {array.size} rates for {nper} periods, give one rate, one per period or one per cell ({n})",
        code="E101",
    )


def _refuse_impossible(peak_mm_day: float, label: str) -> None:
    """The refusal of a rate beyond any daily rainfall, the mark of a wrong unit."""
    if peak_mm_day > MAX_PLAUSIBLE_MM_DAY:
        raise DataError(
            f"{label} reaches {peak_mm_day:g} mm/day, beyond any daily rainfall: check the unit it is written in (units, or source_unit for a grid).",
            code="E209",
        )


def own_rates(
    options, time: TimeAxis, n: int, record=None, cells=None, record_lengths=None, policy="fail"
):
    """The own rate of every period before `first_clim`: (nper,) or (nper, n), in m/s.

    `cells` is (nper, n) from `climate.grids_on_cells` or `climate.stations_on_cells`, already
    in m/s. `record` is a Record or several stations: the factor of the section on its
    samples, then the unit, then the mean on the periods.
    """
    label = _RECHARGE if hasattr(options, "negative_to_evt") else _ETP
    if cells is not None:
        return np.asarray(cells, dtype=float)
    stations = _records(record)
    if stations:
        factor = getattr(options, "factor", 1.0)
        scaled = [replace(r, values=np.asarray(r.values, dtype=float) * factor) for r in stations]
        stamps, values = climate.station_mean(scaled)
        if hasattr(options, "negative_to_evt"):
            mm_day = to_si(1.0, stations[0].unit, "velocity") / to_si(1.0, "mm/day", "velocity")
            _refuse_impossible(
                max(float(np.max(np.abs(r.values))) for r in scaled) * mm_day, "[data.recharge]"
            )
        values = values * to_si(1.0, stations[0].unit, "velocity")
        return climate.on_periods(time, stamps, values, policy, f"the {label} record")
    return _from_values(options, time, n, options.first_clim, record_lengths, label)


# -- first_clim and the split of a net rate --------------------------------------------------


def clim_si(options) -> str | float:
    """`first_clim` in m/s: a number is converted by the unit of the section, then the factor."""
    if isinstance(options.first_clim, str):
        return options.first_clim
    return float(to_si(options.first_clim, options.units, "velocity")) * getattr(
        options, "factor", 1.0
    )


def first_clim_rows(rows, steady, durations, first_clim, sign: float | None = 1.0) -> np.ndarray:
    """Give every steady period the rate `first_clim` states, from the rates of all periods.

    A number F gives `max(sign * F, 0)` on the recharge part (sign +1) and the deficit part
    (sign -1); `sign` None sets F as it is, the rule of the ETP.
    """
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


def _spread(rows: np.ndarray, n: int) -> np.ndarray:
    return np.repeat(rows[:, None], n, axis=1) if rows.ndim == 1 else rows


def recharge_rates(
    options: RechargeOptions,
    time: TimeAxis,
    n: int,
    record=None,
    cells=None,
    no_recharge=None,
    record_lengths=None,
    policy="fail",
) -> Rates:
    """Recharge (nper, n) in m/s and the deficit of the negative rates.

    `no_recharge` is a bool (n,) of the cells that receive none, the lake cells. Steady
    periods follow `first_clim` after the clip, so a negative number gives a deficit even
    when no rate is negative.
    """
    nper = time.ends.size
    if not options.enabled:
        return Rates(np.zeros((nper, n)), None)
    if options.soil is not None and cells is None and not _records(record):
        raise ConfigError(
            f"[{_RECHARGE}.soil] computes the recharge: pass the soil rates as `cells`", code="E101"
        )
    own = own_rates(options, time, n, record, cells, record_lengths, policy)
    if not np.all(np.isfinite(own)):
        raise DataError(
            f"the recharge holds a rate that is not finite, on {nper} periods", code="E209"
        )
    clim, steady, lens = clim_si(options), time.steady, lengths(time)
    negative = bool(np.any(own < 0.0))
    deficit = None
    if options.negative_to_evt:
        if negative or (isinstance(clim, float) and clim < 0.0 and bool(np.any(steady))):
            deficit = _spread(first_clim_rows(np.maximum(-own, 0.0), steady, lens, clim, -1.0), n)
        own = np.maximum(own, 0.0)
    elif negative:
        raise ConfigError(
            f"{_RECHARGE} gives a negative rate ({float(np.min(own)):g} m/s), and negative_to_evt is false: set negative_to_evt = true to route it to EVT, or clip the record",
            code="E101",
        )
    recharge = _spread(first_clim_rows(own, steady, lens, clim), n)
    if no_recharge is not None and np.any(no_recharge):
        recharge = recharge.copy()
        recharge[:, np.asarray(no_recharge, dtype=bool)] = 0.0
    return Rates(recharge, deficit)


def period_rates(options: RechargeOptions, time: TimeAxis, n: int, record=None) -> np.ndarray:
    """(nper, n) recharge in m/s, the part the recharge package reads. The deficit of a negative rate is `recharge_rates(...).deficit`."""
    return recharge_rates(options, time, n, record).recharge


def etp_rates(
    options: EtpOptions,
    time: TimeAxis,
    n: int,
    record=None,
    cells=None,
    record_lengths=None,
    policy="fail",
) -> np.ndarray:
    """(nper, n) ETP in m/s, clipped at zero, a steady period by `first_clim`."""
    if not options.enabled:
        return np.zeros((time.ends.size, n))
    own = np.maximum(own_rates(options, time, n, record, cells, record_lengths, policy), 0.0)
    return _spread(first_clim_rows(own, time.steady, lengths(time), clim_si(options), None), n)


# -- what takes water out of the aquifer ------------------------------------------------------


def evaporation_surface(column: Column, keep: np.ndarray) -> np.ndarray:
    """Top of the top active cell where `keep`, the model top elsewhere."""
    layer = top_active_layer(column.idomain)
    tops = np.vstack([column.top[None, :], column.botm[:-1]])
    cell_top = np.where(layer < 0, np.nan, tops[np.maximum(layer, 0), np.arange(layer.size)])
    return np.where(np.asarray(keep, dtype=bool) & (layer >= 0), cell_top, column.top)


def routed_evaporation(
    deficit: np.ndarray | None, column: Column, skip: np.ndarray, depth: float
) -> Evaporation | None:
    """The deficit as an evaporation rate, off the ocean, stream and lake cells.

    `skip` is bool (n,). `depth` is floored at 1e-6 m. None when no rate is positive anywhere.
    """
    if deficit is None:
        return None
    keep = ~np.asarray(skip, dtype=bool) & (top_active_layer(column.idomain) >= 0)
    rate = np.where(keep[None, :] & (deficit > 0.0), deficit, 0.0)
    if not rate.any():
        return None
    return Evaporation(rate, evaporation_surface(column, keep), max(float(depth), 1e-6))


def soil_evaporation(
    rate: np.ndarray,
    column: Column,
    skip: np.ndarray,
    options: EtpOptions,
    band_depth: float = 0.0,
    drain_active: bool = False,
) -> Evaporation:
    """The ETP the soil left unmet, on the drain level minus the offset (0 m under it by default)."""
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
    """The evaporation of a run without a soil: the ETP section, or the routed deficit alone.

    With an ETP section the rate is the ETP plus the deficit, on a surface `surface_offset`
    under the top at `extinction_depth`, zero on the `skip` cells. With no ETP section the
    deficit alone is routed: `routed_evaporation` puts it on the top of the top active cell
    at the fixed 1 m extinction depth, as the v2 does (evt_extinction_depth default 1.0).
    """
    if etp is None:
        return routed_evaporation(deficit, column, skip, 1.0)
    rate = np.asarray(etp if deficit is None else etp + deficit)
    offset, depth = options.surface_offset, options.extinction_depth
    skip = np.asarray(skip, dtype=bool)
    if skip.any():
        rate = np.array(rate, dtype=float, copy=True)
        rate[:, skip] = 0.0
    return Evaporation(rate, column.top - offset, float(depth))


# -- the native record -----------------------------------------------------------------------


def native_rates(record, time: TimeAxis, factor: float = 1.0) -> Native | None:
    """The record cut to the run window: its own steps, the last one closed by the run end.

    Several stations give their mean at each stamp. None when no step falls in the window.
    """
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
    """Cut native steps on the period bounds: rate, duration and period of each piece.

    A step crossing a period edge is split; each piece belongs to the period holding its
    end. Without period lengths the steps are kept whole.
    """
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


# -- traits and rules ------------------------------------------------------------------------


def _formula(data) -> str | None:
    return getattr(getattr(data, "recharge", None), "formula", None)


def refuse_a_recharge_the_model_would_not_read(flow, data) -> str | None:
    """An impossible rate, or a `values` that a loaded recharge replaces."""
    recharge = flow.sinks_sources.recharge
    if recharge is None:
        return None
    peak = (
        float(np.max(np.abs(_flat(recharge.values))))
        * recharge.factor
        * (to_si(1.0, recharge.units, "velocity") / to_si(1.0, "mm/day", "velocity"))
    )
    if peak > MAX_PLAUSIBLE_MM_DAY:
        return f"{_RECHARGE}.values reaches {peak:g} mm/day, beyond any daily rainfall: check the unit it is written in (units, or source_unit for a grid)."
    loaded = "recharge" in set(getattr(data, "types", ()) or ()) or _formula(data) is not None
    if recharge.soil is None and loaded and peak != 0.0:
        return f'{_RECHARGE}.values = {recharge.values!r} would be replaced by the series [data.recharge] loads, so the model would not read it: remove values (write values__delete = true if a base file declares it), or remove "recharge" from data.types to impose this rate.'
    return None


def refuse_a_recharge_formula_the_run_cannot_take(flow, data) -> str | None:
    """A yearly recharge formula outside a steady run, or beside what replaces it."""
    formula = _formula(data)
    if formula is None:
        return None
    written = f'[data.recharge] formula = "{formula}"'
    recharge = flow.sinks_sources.recharge
    if flow.flow_regime != "steady":
        return f'{written} gives one value a year, and this run is transient: no share of the year is invented for it. Set [flow] flow_regime = "steady", or load a daily recharge, or compute it with [{_RECHARGE}.soil]. The formula stays a comparison under [recharge_estimates] methods.'
    if recharge is not None and recharge.soil is not None:
        return f"{written} and [{_RECHARGE}.soil] both give the recharge: remove one of them."
    if recharge is not None and recharge.scenario is not None:
        return f"{written} gives one steady rate, and [{_RECHARGE}.scenario] rebuilds a series month by month: remove the scenario."
    return None


def refuse_a_volume_closure_the_run_cannot_take(flow, data) -> str | None:
    """`[data.volume_closure]` beside what already sets or replaces the volume."""
    if getattr(data, "volume_closure", None) is None:
        return None
    written, recharge = "[data.volume_closure]", flow.sinks_sources.recharge
    if recharge is not None and recharge.soil is not None:
        return f"{written} multiplies a loaded recharge, and [{_RECHARGE}.soil] computes the recharge and already closes the budget through ru. Remove {written}, or remove the soil section."
    if recharge is not None and recharge.factor != 1.0:
        return f"{written} and {_RECHARGE}.factor = {recharge.factor!r} both multiply the recharge, and one number must hold it. Remove {_RECHARGE}.factor, or remove {written}."
    if _formula(data) is not None:
        return f"{written} multiplies the loaded recharge, and [data.recharge] formula replaces it after the load, so the factor would not reach the model. Remove {written}, or load the recharge from a source instead of a formula."
    return None


def refuse_a_point_method_under_a_lumped_mesh(flow, mesh) -> str | None:
    """A point method written for the recharge or the ETP of a one-cell mesh (v2 rule).

    The centre of that cell is no point that represents the rain of a catchment. Read on the
    fields set, so the default never refuses.
    """
    if mesh.engine not in LUMPED:
        return None
    for name, path in (("recharge", _RECHARGE), ("etp", _ETP)):
        section = getattr(flow.sinks_sources, name)
        if section is None or "interpolation_method" not in section.model_fields_set:
            continue
        method = section.interpolation_method
        if method != "area":
            return (
                f"{path}.interpolation_method = {method!r}, and the mesh engine {mesh.engine!r} "
                "meshes the catchment as one cell: a point method would read the forcing at its "
                'centre, which is not a point that represents it. Set "area", or name an engine '
                "that meshes cells."
            )
    return None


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
