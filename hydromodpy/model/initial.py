"""Initial hydraulic state of a run: head rules, steady/cyclic spin-up, and restarts.

A run starts from one of five states:
- `HeadRule`: initial head derived directly from the column (`top`, `top_offset`, `bottom`,
  or a constant `custom` elevation in m);
- `SteadyStart`: auxiliary steady solve forced by duration-weighted mean forcings over the
  run (or a prescribed equilibrium recharge rate), built by `steady_forcing(model)`;
- `CyclicStart`: repeated cycles of the run's stress periods until head and lake-stage
  changes between consecutive cycles fall within `tol_head_m`;
- `PriorState`: final state loaded from a previous run;
- `SolvedState`: final state returned by an auxiliary solve.

All heads and elevations are in metres; rates are in SI (m/s or m3/s).
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.model.boundaries import Drain, FixedHead
from hydromodpy.time import TimeAxis, lengths
from hydromodpy.units import Length, read_si

if TYPE_CHECKING:
    from hydromodpy.model.model import Model

HEAD_RULE_KINDS: tuple[str, ...] = ("top", "top_offset", "bottom", "custom")
_VALUE_KINDS = ("top_offset", "custom")


# -- state dataclasses -------------------------------------------------------------------


@dataclass(frozen=True)
class SteadyStateStrategy:
    """The forcing of a `SteadyStart` auxiliary solve.

    The recharge is its mean over the run, or `rate_m_s` (m/s) when prescribed. The fixed heads
    and the drains take their mean too, or their first period under `first_period`.
    """

    rate_m_s: float | None = None
    boundary_condition_policy: str = "time_mean"


@dataclass(frozen=True)
class CyclicSpinupStrategy:
    """Convergence policy for a `CyclicStart` spin-up loop (`tol_head_m` in m)."""

    max_cycles: int = 4
    tol_head_m: float = 0.01
    first_cycle_from: str = "top"


@dataclass(frozen=True)
class HeadRule:
    """Start head computed directly from column geometry (`value_m` in m for custom/top_offset)."""

    kind: str = "top"
    value_m: float | None = None

    def __post_init__(self) -> None:
        if self.kind not in HEAD_RULE_KINDS:
            raise ValueError(
                f"HeadRule kind must be one of {', '.join(HEAD_RULE_KINDS)}; got {self.kind!r}."
            )
        if self.kind in _VALUE_KINDS and self.value_m is None:
            raise ValueError(f"flow.ic.value is required when kind={self.kind!r}.")
        if self.kind not in _VALUE_KINDS and self.value_m is not None:
            raise ValueError("flow.ic.value is only allowed when kind is 'custom' or 'top_offset'.")


@dataclass(frozen=True)
class SteadyStart:
    """Start from an auxiliary steady-state solve under `strategy`."""

    strategy: SteadyStateStrategy = field(default_factory=SteadyStateStrategy)


@dataclass(frozen=True)
class CyclicStart:
    """Start from repeated transient spin-up cycles under `strategy`."""

    strategy: CyclicSpinupStrategy = field(default_factory=CyclicSpinupStrategy)


@dataclass(frozen=True)
class PriorState:
    """Final state loaded from a prior run: read-only `(nlay, n)` head (m) and surface stages."""

    head: np.ndarray
    lake_stages: dict[str, float] = field(default_factory=dict)
    path: str = ""
    sim_id: str | None = None
    sfr_stages: dict[int, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        head = np.array(self.head, dtype=np.float64, copy=True)
        if head.ndim != 2:
            raise ValueError(f"PriorState head must be 2D (nlay, ncpl); got {head.ndim}D.")
        head.setflags(write=False)
        object.__setattr__(self, "head", head)


@dataclass(frozen=True)
class SolvedState:
    """Head (m, read-only) and lake stages (m) returned by an auxiliary solve."""

    head: np.ndarray
    solver: str
    lake_stages: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        head = np.array(self.head, dtype=np.float64, copy=True)
        head.setflags(write=False)
        object.__setattr__(self, "head", head)


# -- head construction, spin-up convergence, and steady forcing --------------------------


def start_heads(
    rule: HeadRule | SteadyStart | CyclicStart, top: np.ndarray, botm: np.ndarray
) -> np.ndarray:
    """Build `(nlay, n)` initial heads (m) on the column; auxiliary starts begin at `top`."""
    shape = np.asarray(botm).shape
    if isinstance(rule, SteadyStart | CyclicStart):
        rule = HeadRule("top")
    if rule.kind == "custom":
        return np.full(shape, float(rule.value_m), dtype=float)
    base = (
        np.asarray(top, dtype=float)
        if rule.kind == "top"
        else np.asarray(top, dtype=float) - float(rule.value_m)
        if rule.kind == "top_offset"
        else np.asarray(botm, dtype=float)[-1]
    )
    try:
        return np.broadcast_to(base, shape).astype(float, copy=True)
    except ValueError as exc:
        raise ValueError(
            f"flow.ic surface shape {np.shape(base)} cannot broadcast to {shape}."
        ) from exc


def restart_heads(head: np.ndarray, *, top: np.ndarray, shape: tuple[int, int]) -> np.ndarray:
    """Build `(nlay, n)` restart heads (m) from a prior head array, filling NaN cells with `top`."""
    start = np.array(head, dtype=float, copy=True)
    if start.shape != tuple(shape):
        raise ConfigError(
            f"restart_from: prior head shape {start.shape} does not match mesh shape "
            f"{tuple(shape)}, restart from a run on the same mesh",
            code="E101",
        )
    top_flat = np.asarray(top, dtype=float).reshape(-1)
    for ilay in range(start.shape[0]):
        missing = ~np.isfinite(start[ilay])
        start[ilay][missing] = top_flat[missing]
    return start


def cycles_settled(
    previous,
    current,
    *,
    tol_head_m: float,
    previous_stages: dict[str, float] | None = None,
    current_stages: dict[str, float] | None = None,
) -> bool:
    """True when max head and lake-stage differences between two cycles are <= `tol_head_m` (m)."""
    if previous is None or current is None:
        return False
    prev_s, curr_s = dict(previous_stages or {}), dict(current_stages or {})
    if set(prev_s) != set(curr_s):
        raise ValueError(f"Cycles returned different lakes: {sorted(prev_s)} vs {sorted(curr_s)}.")
    if any(abs(float(curr_s[k]) - float(prev_s[k])) > float(tol_head_m) for k in curr_s):
        return False
    before = np.asarray(previous, dtype=float).ravel()
    after = np.asarray(current, dtype=float).ravel()
    if before.shape != after.shape:
        raise ValueError(
            f"Cycles returned {before.size} and {after.size} heads; meshes must match."
        )
    both_finite = np.isfinite(before) & np.isfinite(after)
    if not both_finite.any() or np.any(np.isfinite(before) != np.isfinite(after)):
        return False
    return bool(np.max(np.abs(after[both_finite] - before[both_finite])) <= float(tol_head_m))


def _steady_axis(time: TimeAxis) -> TimeAxis:
    return TimeAxis(
        start=time.start,
        ends=np.asarray([time.ends[-1]], dtype="datetime64[s]"),
        steady=np.ones(1, dtype=bool),
        nstp=np.ones(1, dtype=np.int64),
        tsmult=np.ones(1, dtype=np.float64),
        dated=time.dated,
    )


def _weighted_mean(values: np.ndarray, weights: np.ndarray) -> np.ndarray:
    rows = np.asarray(values, dtype=float)
    n = rows.shape[0]
    mean = rows[0].copy() if n == 1 else np.average(rows, axis=0, weights=weights[:n])
    out = np.asarray(mean, dtype=float).reshape(1, *rows.shape[1:])
    out.setflags(write=False)
    return out


def _drain_mean_conductance(drain: Drain, weights: np.ndarray) -> np.ndarray:
    cond = np.asarray(drain.conductance, dtype=float)
    if cond.ndim == 1:
        out = cond.copy()
    elif drain.periods is None:
        out = (
            cond[0].copy()
            if cond.shape[0] == 1
            else np.average(cond, axis=0, weights=weights[: cond.shape[0]])
        )
    else:
        starts = np.asarray(drain.periods, dtype=np.int64)
        ends = np.append(starts[1:], weights.size)
        row_weights = np.array(
            [float(np.sum(weights[s:e])) for s, e in zip(starts, ends, strict=True)], dtype=float
        )
        out = np.average(cond, axis=0, weights=row_weights)
    out = np.asarray(out, dtype=float)
    out.setflags(write=False)
    return out


def steady_forcing(model: Model) -> Model:
    """Return a single-period steady `Model` whose time-varying forcings are period-length means.

    Every forcing f(t) over periods p = 0..nper-1 with durations dt_p becomes
    f_bar = sum(dt_p * f_p) / sum(dt_p), conserving the volume of every flux over the run:
    recharge, recharge deficit, evaporation, ETP, wells, drains with time-varying conductance,
    fixed heads (including sea level), lakes, and stream networks. If `model.initial` is a
    `SteadyStart` with a prescribed `rate_m_s`, that rate overrides recharge and clears
    `recharge_deficit`; with the `first_period` policy, fixed heads and drains keep the values
    of the first period instead of their mean. The returned model starts from `HeadRule("top")`.
    """
    if model.time is None:
        raise SolverError(
            "steady_forcing needs model.time to weight each forcing by its period length; "
            "the model carries no time axis.",
            code="E405",
        )
    w = lengths(model.time)
    axis = _steady_axis(model.time)
    n = np.asarray(model.column.botm).shape[1]
    start = model.initial
    strategy = start.strategy if isinstance(start, SteadyStart) else SteadyStateStrategy()
    prescribed = strategy.rate_m_s
    if prescribed is not None:
        recharge = np.full((1, n), float(prescribed), dtype=float)
        recharge.setflags(write=False)
        recharge_deficit = None
    else:
        recharge = None if model.recharge is None else _weighted_mean(model.recharge, w)
        recharge_deficit = (
            None if model.recharge_deficit is None else _weighted_mean(model.recharge_deficit, w)
        )
    evaporation = (
        None
        if model.evaporation is None
        else dataclasses.replace(model.evaporation, rate=_weighted_mean(model.evaporation.rate, w))
    )
    etp = None if model.etp is None else _weighted_mean(model.etp, w)
    wells = tuple(
        dataclasses.replace(well, rate=_weighted_mean(well.rate, w)) for well in model.wells
    )
    held = w.copy()  # the weight of each period in the mean of the boundaries
    if strategy.boundary_condition_policy == "first_period":
        held[1:] = 0.0
    boundaries = tuple(
        dataclasses.replace(b, head=_weighted_mean(b.head, held))
        if isinstance(b, FixedHead)
        else dataclasses.replace(b, conductance=_drain_mean_conductance(b, held), periods=None)
        if isinstance(b, Drain)
        else b
        for b in model.boundaries
    )
    lakes = tuple(
        dataclasses.replace(
            lake,
            forcings={k: _weighted_mean(v, w) for k, v in lake.forcings.items()},
            band_runoff_rate=None
            if lake.band_runoff_rate is None
            else _weighted_mean(lake.band_runoff_rate, w),
        )
        for lake in model.lakes
    )
    rivers = tuple(
        dataclasses.replace(
            net,
            inflow=None if net.inflow is None else _weighted_mean(net.inflow, w),
            runoff=None if net.runoff is None else _weighted_mean(net.runoff, w),
            rainfall=None if net.rainfall is None else _weighted_mean(net.rainfall, w),
            evaporation=None if net.evaporation is None else _weighted_mean(net.evaporation, w),
            diversion_flow=None
            if net.diversion_flow is None
            else _weighted_mean(net.diversion_flow, w),
        )
        for net in model.rivers
    )
    return dataclasses.replace(
        model,
        time=axis,
        recharge=recharge,
        recharge_deficit=recharge_deficit,
        evaporation=evaporation,
        recharge_native=None,
        etp=etp,
        initial=HeadRule("top"),
        boundaries=boundaries,
        wells=wells,
        lakes=lakes,
        rivers=rivers,
    )


# -- options, builders, traits and rules -------------------------------------------------


class InitialOptions(BaseModel):
    """[flow.ic.<name>] initial hydraulic head configuration."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["top", "top_offset", "bottom", "custom", "steady_state", "spinup_cyclic"] = "top"
    value: float | str | None = Field(None, description="Head or depth below top, m.")
    units: str = ""
    description: str = ""
    source: Literal["recharge", "mean_recharge", "prescribed"] | None = None
    recharge_statistic: Literal["time_mean"] | None = None
    boundary_condition_policy: Literal["time_mean", "first_period"] | None = Field(
        None,
        description="Fixed heads and drains of the steady start: their mean over the run "
        "(default) or their first period.",
    )
    rate: float | str | None = Field(None, description="Prescribed equilibrium rate, m/s.")
    max_cycles: int = Field(4, ge=1, le=50)
    tol_head: Length = Field(0.01, gt=0, description="Head convergence tolerance, m.")
    first_cycle_from: Literal["top", "steady_state"] = "top"

    @model_validator(mode="after")
    def _kind_and_keys_agree(self) -> InitialOptions:
        if self.kind in _VALUE_KINDS and self.value is None:
            raise ValueError(f"flow.ic.value is required when kind={self.kind!r}.")
        if self.kind not in _VALUE_KINDS and self.value is not None:
            raise ValueError(f"flow.ic.value is not supported when kind={self.kind!r}.")
        if self.kind != "steady_state":
            for key, val in (
                ("source", self.source),
                ("recharge_statistic", self.recharge_statistic),
                ("boundary_condition_policy", self.boundary_condition_policy),
                ("rate", self.rate),
            ):
                if val is not None:
                    raise ValueError(f"flow.ic.{key} is only supported when kind='steady_state'.")
            return self
        source = self.source or "mean_recharge"
        if source == "prescribed" and self.rate is None:
            raise ValueError("flow.ic.rate is required when source='prescribed'.")
        if self.rate is not None and self.source != "prescribed":
            raise ValueError(f"flow.ic.rate requires source='prescribed', got {self.source!r}.")
        if source == "prescribed" and self.recharge_statistic is not None:
            raise ValueError("flow.ic.recharge_statistic cannot be set with source='prescribed'.")
        return self


class RestartOptions(BaseModel):
    """[flow.restart_from] prior run id or field-store path seeding initial heads."""

    model_config = ConfigDict(extra="forbid")
    sim_id: str | None = None
    path: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _a_bare_text_names_a_run(cls, value):
        if isinstance(value, str):
            text = value.strip()
            if not text:
                raise ValueError("flow.restart_from is empty; name a run id or field store path.")
            return {"path": text} if (Path(text).is_absolute() or "/" in text) else {"sim_id": text}
        return value

    @model_validator(mode="after")
    def _names_something(self) -> RestartOptions:
        if not self.sim_id and not self.path:
            raise ValueError("flow.restart_from must set sim_id, path, or both.")
        return self


class SpinupOptions(BaseModel):
    """[spinup] cyclic spin-up loop settings."""

    model_config = ConfigDict(extra="forbid")
    max_cycles: int = Field(10, ge=1)
    tol_head: Length = Field(0.01, gt=0, description="Head tolerance, m.")
    tol_stage: Length = Field(0.01, gt=0, description="Lake stage tolerance, m.")
    window_start: str | None = None
    window_end: str | None = None


def _contamination(kind: str) -> str:
    return (
        f"flow.restart_from conflicts with flow.ic.kind={kind!r}, which overwrites initial heads; "
        "use a head rule (e.g. kind='top') or drop flow.restart_from."
    )


def initial_of(
    ic: dict[str, InitialOptions], restart: PriorState | None = None
) -> HeadRule | SteadyStart | CyclicStart | PriorState:
    """Resolve `[flow.ic]` and optional `restart` into an initial state object."""
    if not ic:
        state: HeadRule | SteadyStart | CyclicStart = HeadRule("top")
        kind = "top"
    else:
        if len(ic) > 1:
            raise ConfigError(
                f"[flow.ic] defines {len(ic)} entries; keep only one initial condition.",
                code="E101",
            )
        o = next(iter(ic.values()))
        kind = o.kind
        if kind == "steady_state":
            rate = read_si(o.rate, "velocity") if o.source == "prescribed" else None
            policy = o.boundary_condition_policy or "time_mean"
            state = SteadyStart(SteadyStateStrategy(rate, policy))
        elif kind == "spinup_cyclic":
            state = CyclicStart(
                CyclicSpinupStrategy(o.max_cycles, float(o.tol_head), o.first_cycle_from)
            )
        elif kind in _VALUE_KINDS:
            val = (
                read_si(o.value, "length")
                if isinstance(o.value, str) or not o.units
                else read_si(f"{o.value} {o.units}", "length")
            )
            state = HeadRule(kind, val)
        else:
            state = HeadRule(kind)
    if restart is None:
        return state
    if isinstance(state, SteadyStart | CyclicStart):
        raise ConfigError(_contamination(kind), code="E101")
    return restart


def _kind_of(ic: dict[str, InitialOptions]) -> str:
    return next(iter(ic.values())).kind if ic else "top"


def refuse_the_contaminations(flow) -> str | None:
    """Refuse `flow.restart_from` combined with `steady_state` or `spinup_cyclic`."""
    if flow.restart_from is None:
        return None
    kind = _kind_of(flow.ic)
    return _contamination(kind) if kind in ("steady_state", "spinup_cyclic") else None


INITIALS = {
    "top": HeadRule,
    "top_offset": HeadRule,
    "bottom": HeadRule,
    "custom": HeadRule,
    "steady_state": SteadyStart,
    "spinup_cyclic": CyclicStart,
}

TRAITS = {
    "head_rule": ("flow.ic", lambda ic: _kind_of(ic) in HEAD_RULE_KINDS),
    "steady_start": ("flow.ic", lambda ic: _kind_of(ic) == "steady_state"),
    "cyclic_start": ("flow.ic", lambda ic: _kind_of(ic) == "spinup_cyclic"),
    "prior_state": ("flow.restart_from", lambda restart: restart is not None),
}

RULES = {
    "refuse_the_contaminations": (("flow",), refuse_the_contaminations),
}
