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
from typing import TYPE_CHECKING, Any, Literal

import numpy as np

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.model.boundaries import Drain
from hydromodpy.model.periods import over_periods, window_of
from hydromodpy.options import Options, expert, needs_one, user
from hydromodpy.time import TimeAxis, lengths
from hydromodpy.units import Length, Rate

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

    Parameters
    ----------
    rate_m_s : float | None, optional
        Recharge of the steady solve in m/s, None for the mean recharge of the run, from
        `[model.initial]`.
    boundary_condition_policy : str, optional
        `time_mean` averages the fixed heads and drains over the run, `first_period` keeps those of
        the first period.
    """

    rate_m_s: float | None = None
    boundary_condition_policy: str = "time_mean"


@dataclass(frozen=True)
class CyclicSpinupStrategy:
    """Convergence policy for a `CyclicStart` spin-up loop (`tol_head_m` in m).

    Parameters
    ----------
    max_cycles : int
        Largest number of spin-up cycles, from `[model.initial]`.
    tol_head_m : float
        Change of head and lake stage between two cycles under which the cycles end, in m.
    first_cycle_from : str, optional
        Start of the first cycle, `top` or `steady_state`.
    """

    max_cycles: int
    tol_head_m: float
    first_cycle_from: str = "top"


@dataclass(frozen=True)
class HeadRule:
    """Start head computed directly from column geometry (`value_m` in m for custom/top_offset).

    Parameters
    ----------
    kind : str, optional
        Rule of `HEAD_RULE_KINDS`: `top`, `top_offset`, `bottom` or `custom`.
    value_m : float | None, optional
        Depth under the top for `top_offset`, head for `custom`, in m, None for the two other rules.
    """

    kind: str = "top"
    value_m: float | None = None

    def __post_init__(self) -> None:
        """Check that the rule is known and has a value only when it takes one.

        Raises
        ------
        ValueError
            When the kind is unknown, or `value_m` is missing or given without use.
        """
        if self.kind not in HEAD_RULE_KINDS:
            raise ValueError(
                f"HeadRule kind must be one of {', '.join(HEAD_RULE_KINDS)}; got {self.kind!r}."
            )
        if self.kind in _VALUE_KINDS and self.value_m is None:
            raise ValueError(f"the start {self.kind!r} needs a value.")
        if self.kind not in _VALUE_KINDS and self.value_m is not None:
            raise ValueError(f"the start {self.kind!r} takes no value")


@dataclass(frozen=True)
class SteadyStart:
    """Start from an auxiliary steady-state solve under `strategy`.

    Parameters
    ----------
    strategy : SteadyStateStrategy, optional
        Forcing of the auxiliary steady solve.
    """

    strategy: SteadyStateStrategy = field(default_factory=SteadyStateStrategy)


@dataclass(frozen=True)
class CyclicStart:
    """Start from repeated transient spin-up cycles under `strategy`.

    Parameters
    ----------
    strategy : CyclicSpinupStrategy
        Convergence settings of the spin-up cycles.
    """

    strategy: CyclicSpinupStrategy


@dataclass(frozen=True)
class PriorState:
    """The end of a prior run: head (m), read-only `(nlay, n)`, stage of each lake and reach (m).

    Parameters
    ----------
    head : np.ndarray
        Last head of the prior run in m, (nlay, n), kept as a read-only copy, from
        `runs.restart.state_of`.
    lake_stages : dict[str, float], optional
        Stage of each lake by id, in m.
    reach_stages : dict[str, float], optional
        Stage of each stream reach by id, in m.
    path : str, optional
        Folder of the prior run.
    run_id : str | None, optional
        Identifier of the prior run.
    """

    head: np.ndarray
    lake_stages: dict[str, float] = field(default_factory=dict)
    reach_stages: dict[str, float] = field(default_factory=dict)
    path: str = ""
    run_id: str | None = None

    def __post_init__(self) -> None:
        """Store a read-only float64 copy of the head and check that it is 2D.

        Raises
        ------
        ValueError
            When the head is not 2D.
        """
        head = np.array(self.head, dtype=np.float64, copy=True)
        if head.ndim != 2:
            raise ValueError(f"PriorState head must be 2D (nlay, ncpl); got {head.ndim}D.")
        head.setflags(write=False)
        object.__setattr__(self, "head", head)


@dataclass(frozen=True)
class SolvedState:
    """The end of an auxiliary solve: head (m, read-only), stage of each lake and reach (m).

    Parameters
    ----------
    head : np.ndarray
        Head of the auxiliary solve in m, kept as a read-only copy.
    solver : str
        Name of the solver that computed it.
    lake_stages : dict[str, float], optional
        Stage of each lake by id, in m.
    reach_stages : dict[str, float], optional
        Stage of each stream reach by id, in m.
    """

    head: np.ndarray
    solver: str
    lake_stages: dict[str, float] = field(default_factory=dict)
    reach_stages: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Store a read-only float64 copy of the head."""
        head = np.array(self.head, dtype=np.float64, copy=True)
        head.setflags(write=False)
        object.__setattr__(self, "head", head)


# -- head construction, spin-up convergence, and steady forcing --------------------------


def start_heads(
    rule: HeadRule | SteadyStart | CyclicStart, top: np.ndarray, botm: np.ndarray
) -> np.ndarray:
    """Build `(nlay, n)` initial heads (m) on the column; auxiliary starts begin at `top`.

    Parameters
    ----------
    rule : HeadRule | SteadyStart | CyclicStart
        Start of the run, where `SteadyStart` and `CyclicStart` begin at the top. From
        `Model.initial`.
    top : np.ndarray
        Top elevation of the column in m. From `Mesh.z_top` or `Model.column`.
    botm : np.ndarray
        Bottom elevation of each layer in m, (nlay, n). From `Mesh.z_bot` or `Model.column`.

    Returns
    -------
    np.ndarray
        Initial head of each cell in m, shaped like `botm`.

    Raises
    ------
    ValueError
        When the surface of the rule cannot be broadcast to the shape of `botm`.
    """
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
            f"model.initial surface shape {np.shape(base)} cannot broadcast to {shape}."
        ) from exc


def restart_heads(head: np.ndarray, *, top: np.ndarray, shape: tuple[int, int]) -> np.ndarray:
    """Build `(nlay, n)` restart heads (m) from a prior head array, filling NaN cells with `top`.

    Parameters
    ----------
    head : np.ndarray
        Head of a prior state in m, (nlay, n), NaN where a cell has none. From `Model.initial` or
        set in `pipeline.prepare.model_of`.
    top : np.ndarray
        Top elevation of the cells in m, used where `head` is not finite, from `Model.column`.
    shape : tuple[int, int]
        Shape (nlay, n) of the mesh of this run.

    Returns
    -------
    np.ndarray
        Start head of each cell in m, (nlay, n).

    Raises
    ------
    ConfigError
        When the shape of `head` differs from `shape` (E101).
    """
    start = np.array(head, dtype=float, copy=True)
    if start.shape != tuple(shape):
        raise ConfigError(
            f"the head of the run to start from has the shape {start.shape} and the "
            f"mesh {tuple(shape)}, start from a run on the same mesh",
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
    """True when max head and lake-stage differences between two cycles are <= `tol_head_m` (m).

    Parameters
    ----------
    previous : np.ndarray | None
        Head at the end of the cycle before, in m, None when there is none. Set in
        `solvers.modflow6.initial_state.cyclic_start`.
    current : np.ndarray | None
        Head at the end of the last cycle, in m. Set in
        `solvers.modflow6.initial_state.cyclic_start`.
    tol_head_m : float
        Largest change of head or lake stage accepted, in m. From `Model.initial`.
    previous_stages : dict[str, float] | None, optional
        Stage of each lake at the end of the cycle before, by id, in m. Set in
        `solvers.modflow6.initial_state.cyclic_start`.
    current_stages : dict[str, float] | None, optional
        Stage of each lake at the end of the last cycle, by id, in m. Set in
        `solvers.modflow6.initial_state.cyclic_start`.

    Returns
    -------
    bool
        True when the cycles have settled, False when a head is missing or the set of finite cells
        changed.

    Raises
    ------
    ValueError
        When the two cycles return different lakes or numbers of heads.
    """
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


def restart_reaches(model: Model) -> None:
    """Refuse a prior run that did not leave the stage of every reach that stores water.

    Parameters
    ----------
    model : Model
        Model of the whole run. From `Sim.model` or `model.model.build`.

    Raises
    ------
    ConfigError
        When a network that stores water misses the stage of its reaches in the prior state (E102).
    """
    prior = model.initial
    if not isinstance(prior, PriorState) or model.time.steady[0]:
        return  # a steady first period sets the stages itself
    for network in model.rivers:
        if network.storage and set(network.ids) != set(prior.reach_stages):
            raise ConfigError(
                f"[model.streams.{network.name}] storage needs the stage of its {network.n} reaches "
                f"at the start, and the run to start from left the stage of "
                f"{len(prior.reach_stages)} reaches: start from a run with this network, or write "
                '[run] first_period = "steady"',
                code="E102",
            )


def _steady_axis(time: TimeAxis) -> TimeAxis:
    """Return the time axis of one steady period that ends with the run.

    Parameters
    ----------
    time : TimeAxis
        Stress periods of the run. From `Model.time`.

    Returns
    -------
    TimeAxis
        Time axis with a single steady period and one time step.
    """
    return TimeAxis(
        start=time.start,
        ends=np.asarray([time.ends[-1]], dtype="datetime64[s]"),
        steady=np.ones(1, dtype=bool),
        nstp=np.ones(1, dtype=np.int64),
        tsmult=np.ones(1, dtype=np.float64),
        dated=time.dated,
    )


def _weighted_mean(values: np.ndarray, weights: np.ndarray) -> np.ndarray:
    """Average the rows of a forcing with one weight per period.

    Parameters
    ----------
    values : np.ndarray
        Forcing with the stress period on its first axis, or one row that stands for every period.
    weights : np.ndarray
        Weight of each stress period, its length in s or 0 when left out. From `time.lengths` or set
        in `model.initial.steady_forcing`.

    Returns
    -------
    np.ndarray
        Read-only mean with a first axis of length 1.
    """
    rows = np.asarray(values, dtype=float)
    n = rows.shape[0]
    mean = rows[0].copy() if n == 1 else np.average(rows, axis=0, weights=weights[:n])
    out = np.asarray(mean, dtype=float).reshape(1, *rows.shape[1:])
    out.setflags(write=False)
    return out


def _drain_mean_conductance(drain: Drain, weights: np.ndarray) -> np.ndarray:
    """Average the conductance of a drain over the stress periods.

    Parameters
    ----------
    drain : Drain
        Drain boundary of the Model.
    weights : np.ndarray
        Weight of each stress period, its length in s or 0 when left out. Set in
        `model.initial.steady_forcing`.

    Returns
    -------
    np.ndarray
        Read-only conductance of each drain row in m2/s, (n,).
    """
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

    Parameters
    ----------
    model : Model
        Model of the whole run. From `Sim.model`.

    Returns
    -------
    Model
        Model with one steady period that starts from the top.

    Raises
    ------
    SolverError
        When the Model carries no time axis (E405).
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
    held = w.copy()  # the weight of each period in the mean of the boundaries
    if strategy.boundary_condition_policy == "first_period":
        held[1:] = 0.0
    mean = over_periods(
        model,
        axis,
        rates=lambda values: _weighted_mean(values, w),
        heads=lambda values: _weighted_mean(values, held),
        drain=lambda one: dataclasses.replace(
            one, conductance=_drain_mean_conductance(one, held), periods=None
        ),
    )
    return dataclasses.replace(
        mean,
        recharge=recharge,
        recharge_deficit=recharge_deficit,
        recharge_native=None,
        initial=HeadRule("top"),
    )


def first_period(model: Model) -> Model:
    """The first period of a `Model` alone, held until nothing moves.

    Parameters
    ----------
    model : Model
        Model of the whole run. From `Sim.model`.

    Returns
    -------
    Model
        Model of the first period only, on a single steady period.
    """
    one = window_of(model, slice(0, 1))
    return dataclasses.replace(one, time=_steady_axis(one.time), recharge_native=None)


# -- options, builders and traits --------------------------------------------------------


class SteadyOptions(Options):
    """`initial.steady`: the steady solve a run starts from."""

    rate: Rate | None = user(
        None,
        unset="the mean recharge of the run",
        examples=["200 mm/year"],
        description="Recharge of the steady solve.",
    )
    boundaries: Literal["mean", "first_period"] = expert(
        "mean",
        description="Fixed heads and drains of the steady solve: their mean over the run (mean), "
        "or the values of its first period (first_period).",
    )


class CyclesOptions(Options):
    """`initial.cycles`: the periods of the run played again until the head stops moving."""

    max: int = expert(
        4,
        ge=1,
        le=50,
        unit="cycles",
        description="Most times the run is played before the run itself. A slow aquifer needs more.",
    )
    tol_head: Length = expert(
        0.01,
        gt=0,
        description="The cycles end when no head and no lake stage moved more than this from one "
        "cycle to the next.",
    )
    start: Literal["top", "steady"] = expert(
        "top",
        description="Head the first cycle starts from: the top of the cells (top), or a steady "
        "solve (steady), which often needs fewer cycles.",
    )


class InitialOptions(Options):
    """[model.initial] the head a run starts from.

    `"top"`, `"bottom"`, `"steady"` and `"cycles"` are the short forms.
    """

    choices = ({"at": (), "head": (), "depth": (), "steady": (), "cycles": (), "run": ()},)
    ties = (needs_one(None, "at", "head", "depth", "steady", "cycles", "run"),)

    at: Literal["top", "bottom"] | None = user(
        None,
        unset="the first head is given another way",
        examples=["top"],
        description="Start with the head at the ground (top), or at the base of the model "
        "(bottom).",
    )
    head: Length | None = user(
        None,
        unset="the first head is given another way",
        examples=[75.0],
        description="Start with this one head everywhere.",
    )
    depth: Length | None = user(
        None,
        unset="the first head is given another way",
        examples=["3 m"],
        description="Start with the water table at this depth under the ground.",
    )
    steady: SteadyOptions | None = user(
        None,
        unset="the first head is given another way",
        examples=[{"rate": "200 mm/year"}],
        description="Start from the head of a steady solve with a mean recharge.",
    )
    cycles: CyclesOptions | None = user(
        None,
        unset="the first head is given another way",
        examples=[{"max": 10}],
        description="Play the run several times and start from the head it settles on.",
    )
    run: str | None = user(
        None,
        min_length=1,
        unset="the first head is given another way",
        examples=["warmup"],
        description="Start from the last head of a finished run, by its name, its id or its "
        "folder.",
    )

    short_form = {"enum": ["top", "bottom", "steady", "cycles"]}

    @classmethod
    def expand(cls, value: Any) -> Any:
        """A word is a rule of its own, with its default options.

        Parameters
        ----------
        value : Any
            Value of `[model] initial` as written, a word or a table.

        Returns
        -------
        Any
            Table of options, or the value unchanged.
        """
        if value in ("top", "bottom"):
            return {"at": value}
        return {value: {}} if value in ("steady", "cycles") else value


class SpinupOptions(Options):
    """[run.spinup] the run played again from its own end until head and lake stage stop moving."""

    max_cycles: int = expert(
        10,
        ge=1,
        unit="cycles",
        description="Most times the window is played. A slow aquifer needs more.",
    )
    tol_head: Length = expert(
        0.01,
        gt=0,
        description="The loop ends when no head moved more than this from one time to the next.",
    )
    tol_stage: Length = expert(
        0.01,
        gt=0,
        description="The loop ends when no lake stage moved more than this from one time to the "
        "next.",
    )
    start: str | None = user(
        None,
        unset="the first day of the run",
        examples=["2010-08-01"],
        description="First day of the window that is played again.",
    )
    end: str | None = user(
        None,
        unset="the last day of the run",
        examples=["2015-07-31"],
        description="Last day of the window that is played again.",
    )


def initial_of(
    options: InitialOptions, restart: PriorState | None = None
) -> HeadRule | SteadyStart | CyclicStart | PriorState:
    """The start the options ask for. `restart` is the state read from the run they name.

    Parameters
    ----------
    options : InitialOptions
        Table `[model.initial]`. From `ModelOptions.initial`.
    restart : PriorState | None, optional
        State of the run named by `run`, from `runs.restart.state_of`.

    Returns
    -------
    HeadRule | SteadyStart | CyclicStart | PriorState
        Start of the run.
    """
    if options.run is not None:
        return restart
    if options.steady is not None:
        steady = options.steady
        policy = "time_mean" if steady.boundaries == "mean" else "first_period"
        return SteadyStart(SteadyStateStrategy(steady.rate, policy))
    if options.cycles is not None:
        cycles = options.cycles
        first = "steady_state" if cycles.start == "steady" else "top"
        return CyclicStart(CyclicSpinupStrategy(cycles.max, cycles.tol_head, first))
    if options.head is not None:
        return HeadRule("custom", options.head)
    if options.depth is not None:
        return HeadRule("top_offset", options.depth)
    return HeadRule(options.at)


INITIALS = {
    "at": HeadRule,
    "head": HeadRule,
    "depth": HeadRule,
    "steady": SteadyStart,
    "cycles": CyclicStart,
    "run": PriorState,
}

TRAITS = {
    "head_rule": ("model.initial", lambda o: any(v is not None for v in (o.at, o.head, o.depth))),
    "start_level": (
        "model.initial",
        lambda o: any(v is not None for v in (o.head, o.depth)) or o.at == "bottom",
    ),
    "steady_start": ("model.initial", lambda o: o.steady is not None),
    "cyclic_start": ("model.initial", lambda o: o.cycles is not None),
    "prior_state": ("model.initial", lambda o: o.run is not None),
}
