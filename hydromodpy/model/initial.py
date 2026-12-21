"""The initial state of a run: [flow.ic.<name>], [flow.restart_from] and [spinup].

A run starts from one of five states. A `HeadRule` reads the start head off the
column: the top, the top minus an offset, the bottom, or one value. A
`SteadyStart` and a `CyclicStart` begin at the top and ask for an auxiliary
solve whose result replaces the heads once it has run; the solves are the
solvers' work, this file holds the states and the plain arrays they read. A
`PriorState` is the last head of an earlier run, given as an array. A
`SolvedState` is what an auxiliary solve returned.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator

from hydromodpy.errors import ConfigError
from hydromodpy.time import TimeAxis, lengths
from hydromodpy.units import Length, read_si

HEAD_RULE_KINDS: tuple[str, ...] = ("top", "top_offset", "bottom", "custom")
"""The [flow.ic] kinds a solver resolves on its grid without a solve."""

_KINDS_WITH_A_VALUE = ("top_offset", "custom")


class InitialOptions(BaseModel):
    """[flow.ic.<name>] how the first head is set."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["top", "top_offset", "bottom", "custom", "steady_state", "spinup_cyclic"] = "top"
    value: float | str | None = Field(
        None, description="Head (kind 'custom') or depth under the top ('top_offset'), in m."
    )
    units: str = Field("", description="Unit of a numeric `value`, metres when empty.")
    description: str = ""
    source: Literal["recharge", "mean_recharge", "prescribed"] | None = Field(
        None, description="Forcing of a steady start: the recharge chronicle, or a prescribed rate."
    )
    recharge_statistic: Literal["time_mean"] | None = Field(
        None, description="Statistic applied to the recharge chronicle."
    )
    boundary_condition_policy: Literal["first_period"] | None = Field(
        None, description="Policy for the boundary chronicles of the steady solve."
    )
    rate: float | str | None = Field(
        None, description="Equilibrium rate of source='prescribed', a velocity like '500 mm/yr'."
    )
    max_cycles: int = Field(4, ge=1, le=50, description="Most cycles of kind='spinup_cyclic'.")
    tol_head: Length = Field(
        0.01, gt=0, description="Largest head change between two cycles that counts as settled, m."
    )
    first_cycle_from: Literal["top", "steady_state"] = "top"

    @model_validator(mode="after")
    def _kind_and_keys_agree(self) -> InitialOptions:
        if self.kind in _KINDS_WITH_A_VALUE and self.value is None:
            raise ValueError(f"flow.ic.value is required when kind='{self.kind}'")
        if self.kind not in _KINDS_WITH_A_VALUE and self.value is not None:
            if self.kind == "steady_state":
                raise ValueError("flow.ic.value is not supported when kind='steady_state'")
            raise ValueError(
                "flow.ic.value is only supported when kind='custom' or kind='top_offset'"
            )
        if self.kind != "steady_state":
            for key in ("source", "recharge_statistic", "boundary_condition_policy", "rate"):
                if getattr(self, key) is not None:
                    raise ValueError(f"flow.ic.{key} is only supported when kind='steady_state'")
        if self.kind == "steady_state":
            source = self.source or "mean_recharge"
            if source == "prescribed" and self.rate is None:
                raise ValueError(
                    "flow.ic.rate is required when flow.ic.source='prescribed'; "
                    "write the equilibrium rate with its unit, for example rate = '500 mm/yr'"
                )
            if self.rate is not None and self.source != "prescribed":
                raise ValueError(
                    "flow.ic.rate is only read when flow.ic.source='prescribed'; "
                    f"got source={self.source!r}, which reads the recharge chronicle instead"
                )
            if source == "prescribed" and self.recharge_statistic is not None:
                raise ValueError(
                    "flow.ic.recharge_statistic describes the chronicle, which "
                    "flow.ic.source='prescribed' does not read"
                )
        return self


class RestartOptions(BaseModel):
    """[flow.restart_from] the earlier run whose last state seeds this one."""

    model_config = ConfigDict(extra="forbid")
    sim_id: str | None = Field(
        None, description="Id of the sealed run whose last heads seed this one."
    )
    path: str | None = Field(
        None,
        description="Field store or run folder of the prior run, relative to the project root or absolute.",
    )

    @model_validator(mode="before")
    @classmethod
    def _a_bare_text_names_a_run(cls, value):
        """A bare string is a store path when it looks like one, else a run name (sim_id)."""
        if isinstance(value, str):
            text = value.strip()
            if not text:
                raise ValueError("flow.restart_from is empty: name a run or a field store.")
            if Path(text).is_absolute() or "/" in text:
                return {"path": text}
            return {"sim_id": text}
        return value

    @model_validator(mode="after")
    def _names_something(self) -> RestartOptions:
        if not self.sim_id and not self.path:
            raise ValueError("a restart reference names a sim_id, a path, or both")
        return self


class SpinupOptions(BaseModel):
    """[spinup] the settings of the cyclic spin-up loop that repeats the run."""

    model_config = ConfigDict(extra="forbid")
    max_cycles: int = Field(
        10, ge=1, description="Maximum spin-up cycles before the loop stops without converging."
    )
    tol_head: Length = Field(
        0.01, gt=0, description="Head convergence tolerance between two cycles, m."
    )
    tol_stage: Length = Field(
        0.01, gt=0, description="Lake-stage convergence tolerance between two cycles, m."
    )
    window_start: str | None = Field(
        None, description="Cycle window start (ISO date); None reuses [simulation.time]."
    )
    window_end: str | None = Field(
        None, description="Cycle window end (ISO date); None reuses [simulation.time]."
    )


@dataclass(frozen=True)
class SteadyStateStrategy:
    """How the steady solve of kind='steady_state' is forced.

    `source` is 'recharge', 'mean_recharge' or 'prescribed'. The first two read
    the recharge chronicle through `recharge_statistic`. The third holds the
    solve at `rate_m_s`, in m/s, on every period.
    """

    source: str = "mean_recharge"
    recharge_statistic: str | None = "time_mean"
    boundary_condition_policy: str = "first_period"
    rate_m_s: float | None = None


@dataclass(frozen=True)
class CyclicSpinupStrategy:
    """How kind='spinup_cyclic' repeats the run's periods.

    At most `max_cycles` cycles, settled when no head moves by more than
    `tol_head_m` metres between two cycles.
    """

    max_cycles: int = 4
    tol_head_m: float = 0.01
    first_cycle_from: str = "top"


@dataclass(frozen=True)
class HeadRule:
    """A start head read on the column: the top, the top minus an offset, the bottom, or a value.

    `value_m` is in metres: the depth below the top for 'top_offset', the head
    itself for 'custom'. The other kinds take no value.
    """

    kind: str = "top"
    value_m: float | None = None

    def __post_init__(self) -> None:
        if self.kind not in HEAD_RULE_KINDS:
            raise ValueError(
                f"A head rule kind is one of {', '.join(HEAD_RULE_KINDS)}; got {self.kind!r}."
            )
        if self.kind in _KINDS_WITH_A_VALUE and self.value_m is None:
            raise ValueError(f"flow.ic.value is required when flow.ic.kind='{self.kind}'")
        if self.kind not in _KINDS_WITH_A_VALUE and self.value_m is not None:
            raise ValueError(
                "flow.ic.value is only supported when kind='custom' or kind='top_offset'"
            )


@dataclass(frozen=True)
class SteadyStart:
    """Start from the steady solve of the same model under `strategy`."""

    strategy: SteadyStateStrategy = field(default_factory=SteadyStateStrategy)


@dataclass(frozen=True)
class CyclicStart:
    """Start from the last of repeated cycles of the run's own periods under `strategy`."""

    strategy: CyclicSpinupStrategy = field(default_factory=CyclicSpinupStrategy)


@dataclass(frozen=True)
class PriorState:
    """The last state of an earlier run, read before the solve.

    `head` is float64, shaped (nlay, n), NaN on inactive cells, and read-only.
    `lake_stages` maps a lake id to its final stage in metres, `sfr_stages` a
    reach number to its final stage. `path` is the store the state was read
    from and `sim_id` the run it belongs to, when known.
    """

    head: np.ndarray
    lake_stages: dict[str, float] = field(default_factory=dict)
    path: str = ""
    sim_id: str | None = None
    sfr_stages: dict[int, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        head = np.array(self.head, dtype=np.float64, copy=True)
        if head.ndim != 2:
            raise ValueError(
                f"A prior state head is shaped (nlay, ncpl); got {head.ndim} dimension(s)."
            )
        head.setflags(write=False)
        object.__setattr__(self, "head", head)


@dataclass(frozen=True)
class SolvedState:
    """The head and the lake stages an auxiliary solve returned, in metres.

    `head` is float64 and read-only. `lake_stages` maps a lake id to its stage
    at the end of the solve.
    """

    head: np.ndarray
    solver: str
    lake_stages: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        head = np.array(self.head, dtype=np.float64, copy=True)
        head.setflags(write=False)
        object.__setattr__(self, "head", head)


def _value_m(o: InitialOptions) -> float:
    """`value` in metres: a text carries its unit, a number takes `units`."""
    if isinstance(o.value, str) or not o.units:
        return read_si(o.value, "length")
    return read_si(f"{o.value} {o.units}", "length")


def steady_state_strategy_of(o: InitialOptions) -> SteadyStateStrategy:
    """The forcing strategy of a steady start, the rate in m/s (v2 initial_config.py:530).

    The options class already refused the impossible combinations, so this
    only reads the checked fields.
    """
    source = o.source or "mean_recharge"
    if source == "prescribed":
        return SteadyStateStrategy(source, None, "first_period", read_si(o.rate, "velocity"))
    return SteadyStateStrategy(source, o.recharge_statistic or "time_mean", "first_period")


def cyclic_spinup_strategy_of(o: InitialOptions) -> CyclicSpinupStrategy:
    """The loop settings of a cyclic start, the tolerance in m (v2 initial_config.py:573)."""
    return CyclicSpinupStrategy(o.max_cycles, float(o.tol_head), o.first_cycle_from)


def _contamination(second: str) -> str:
    """The refusal of a restart beside a start the model computes itself."""
    return (
        f"flow.restart_from is set and {second} computes its own initial heads, which would "
        "overwrite the restart without a message. Write a flow.ic that sets the heads, "
        "kind 'top' for instance, to start from the restart, or drop flow.restart_from "
        "to keep the computed start."
    )


def initial_of(
    ic: dict[str, InitialOptions], restart: PriorState | None = None
) -> HeadRule | SteadyStart | CyclicStart | PriorState:
    """The start state [flow.ic.<name>] asks for, `top` when the section is empty.

    `restart` is the PriorState the runs layer read from the store
    [flow.restart_from] names (`restart_heads` shapes its array). Beside a
    steady or cyclic start it is refused: the computed start would overwrite it.
    """
    if not ic:
        state: HeadRule | SteadyStart | CyclicStart = HeadRule("top")
        kind = "top"
    else:
        if len(ic) > 1:
            raise ConfigError(
                f"[flow.ic] holds {len(ic)} initial conditions, one is read", code="E101"
            )
        o = next(iter(ic.values()))
        kind = o.kind
        if kind == "steady_state":
            state = SteadyStart(steady_state_strategy_of(o))
        elif kind == "spinup_cyclic":
            state = CyclicStart(cyclic_spinup_strategy_of(o))
        elif kind in _KINDS_WITH_A_VALUE:
            state = HeadRule(kind, _value_m(o))
        else:
            state = HeadRule(kind)
    if restart is None:
        return state
    if isinstance(state, SteadyStart | CyclicStart):
        raise ConfigError(_contamination(f"flow.ic.kind = {kind!r}"), code="E101")
    return restart


def start_heads(
    rule: HeadRule | SteadyStart | CyclicStart, top: np.ndarray, botm: np.ndarray
) -> np.ndarray:
    """The (nlay, n) start heads of a head rule on the column.

    A steady or cyclic start begins at the top: the state its auxiliary solve
    returns is set over this array afterwards. The 'bottom' rule takes the last
    layer bottom, as the solver builders pass `botm`.
    """
    shape = np.asarray(botm).shape
    if isinstance(rule, SteadyStart | CyclicStart):
        rule = HeadRule("top")
    if rule.kind == "custom":
        return np.full(shape, float(rule.value_m), dtype=float)
    if rule.kind == "top":
        base = np.asarray(top, dtype=float)
    elif rule.kind == "top_offset":
        base = np.asarray(top, dtype=float) - float(rule.value_m)
    else:
        base = np.asarray(botm, dtype=float)[-1]
    try:
        return np.broadcast_to(base, shape).astype(float, copy=True)
    except ValueError as exc:
        raise ValueError(
            f"flow.ic resolved shape {np.shape(base)} cannot broadcast to {shape}."
        ) from exc


def restart_heads(head: np.ndarray, *, top: np.ndarray, shape: tuple[int, int]) -> np.ndarray:
    """The (nlay, n) start heads of a restart: the prior head, each NaN at the cell top.

    `head` is the last head of the earlier run with NaN on its inactive cells,
    given as an array, never a run folder. It must have this run's shape, the
    heads are copied cell by cell. A NaN takes the top of its cell, as the
    default start does. `head` is not changed.
    """
    start = np.array(head, dtype=float, copy=True)
    if start.shape != tuple(shape):
        raise ValueError(
            f"restart_from: prior head shape {start.shape} does not match this run "
            f"{tuple(shape)}. Use the same [mesh] settings as the prior run so the "
            "cell count is identical between the two runs."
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
    """Whether two consecutive cycles ended on the same state.

    The measure is the largest change anywhere, not a mean. Cells inactive in
    either cycle are left out; a cell dry in one and wet in the other counts.
    The lake stages count at the same tolerance.
    """
    if previous is None or current is None:
        return False
    if not _stages_settled(previous_stages, current_stages, tol_head_m=tol_head_m):
        return False
    before = np.asarray(previous, dtype=float).ravel()
    after = np.asarray(current, dtype=float).ravel()
    if before.shape != after.shape:
        raise ValueError(
            f"two cycles returned {before.size} and {after.size} head value(s); "
            "they have to be the same mesh."
        )
    both_finite = np.isfinite(before) & np.isfinite(after)
    if not both_finite.any():
        return False
    if np.any(np.isfinite(before) != np.isfinite(after)):
        return False
    return bool(np.max(np.abs(after[both_finite] - before[both_finite])) <= float(tol_head_m))


def _stages_settled(previous, current, *, tol_head_m: float) -> bool:
    """Whether no lake stage moved by more than `tol_head_m` between two cycles."""
    before = dict(previous or {})
    after = dict(current or {})
    if set(before) != set(after):
        raise ValueError(
            f"two cycles returned the stages of lakes {sorted(before)} and {sorted(after)}; "
            "they have to be the same lakes."
        )
    return all(abs(float(after[lake]) - float(before[lake])) <= float(tol_head_m) for lake in after)


def steady_period(
    time: TimeAxis, rates: np.ndarray, start: SteadyStart
) -> tuple[TimeAxis, np.ndarray]:
    """The one steady period of a steady start and its (1, n) recharge in m/s.

    The period spans the whole run, from its start to its last end, solved
    steady. The recharge is the duration-weighted mean of the run's period
    rates, or the prescribed rate of the strategy on every cell.
    """
    rows = np.asarray(rates, dtype=float)
    axis = TimeAxis(
        start=time.start,
        ends=np.asarray([time.ends[-1]], dtype="datetime64[s]"),
        steady=np.ones(1, dtype=bool),
        nstp=np.ones(1, dtype=np.int64),
        tsmult=np.ones(1, dtype=np.float64),
        dated=time.dated,
    )
    if start.strategy.rate_m_s is None:
        row = np.average(rows, axis=0, weights=lengths(time))
    else:
        row = np.full(rows.shape[1:], float(start.strategy.rate_m_s), dtype=float)
    return axis, np.array(row, dtype=float).reshape(1, *rows.shape[1:])


def cycle_axis(time: TimeAxis) -> TimeAxis:
    """The axis of one spin-up cycle: a cycle repeats the run's own periods."""
    return time


def _kind_of(ic) -> str:
    """The [flow.ic] kind of the section, 'top' when it holds none."""
    if not ic:
        return "top"
    return next(iter(ic.values())).kind


def refuse_the_contaminations(flow) -> str | None:
    """A restart beside a start the model computes itself (v2 solver_supports.py:378)."""
    if getattr(flow, "restart_from", None) is None:
        return None
    kind = _kind_of(getattr(flow, "ic", None) or {})
    if kind in ("steady_state", "spinup_cyclic"):
        return _contamination(f"flow.ic.kind = {kind!r}")
    return None


INITIALS = {
    "top": HeadRule,
    "top_offset": HeadRule,
    "bottom": HeadRule,
    "custom": HeadRule,
    "steady_state": SteadyStart,
    "spinup_cyclic": CyclicStart,
}
"""The state class each [flow.ic] kind asks for."""

TRAITS = {
    "head_rule": ("flow.ic", lambda ic: _kind_of(ic) in HEAD_RULE_KINDS),
    "steady_start": ("flow.ic", lambda ic: _kind_of(ic) == "steady_state"),
    "cyclic_start": ("flow.ic", lambda ic: _kind_of(ic) == "spinup_cyclic"),
    "prior_state": ("flow.restart_from", lambda restart: restart is not None),
}


RULES = {
    "refuse_the_contaminations": (("flow",), refuse_the_contaminations),
}
