"""The cyclic spin-up: the run played again and again until its first head stops moving.

`[run.spinup]` repeats the forcing of the run, or of a window of it, cycle after cycle. Each cycle
after the first starts from the last state of the one before. The first period must be transient.
The loop ends when the head and the lake
stages move by less than `tol_head` and `tol_stage` between two cycles, or at `max_cycles`. The run
to do next starts from the last cycle: `[model] initial = { run = "spinup_3" }`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import numpy as np

from hydromodpy.call import Call
from hydromodpy.config.figures import FiguresOptions
from hydromodpy.config.schema import ProjectBase
from hydromodpy.errors import ConfigError
from hydromodpy.model.initial import InitialOptions, PriorState, SpinupOptions
from hydromodpy.pipeline.run import run
from hydromodpy.runs.restart import state_of
from hydromodpy.runs.run import Run

SPINUP_PREFIX = "spinup"
"""The prefix of the run name of each cycle."""


@dataclass(frozen=True)
class SpinupCycle:
    """The run of one cycle and its change from the cycle before, m.

    Parameters
    ----------
    run : Run
        Run of the cycle.
    d_head : float | None
        Largest head change from the cycle before, in m, None for the first cycle.
    d_stage : float | None
        Largest lake stage change from the cycle before, in m, None for the first cycle or without a
        shared lake.
    """

    run: Run
    d_head: float | None
    d_stage: float | None


@dataclass(frozen=True)
class SpinupResult:
    """The cycles of a loop, and whether the last one settled.

    Parameters
    ----------
    converged : bool
        True when the last cycle settled.
    cycles : tuple[SpinupCycle, ...]
        Cycles in their order.
    """

    converged: bool
    cycles: tuple[SpinupCycle, ...]


def cycle_delta(previous_head, head, previous_stages, stages) -> tuple[float, float | None]:
    """The (d_head, d_stage) changes between two cycles, both as a max absolute difference in m.

    `d_stage` is None when the cycles share no lake, so the loop cannot conclude on it.

    Parameters
    ----------
    previous_head : array
        Last head of the cycle before, in m. Set in `pipeline.spinup.spinup`.
    head : array
        Last head of this cycle, in m, of the same shape. From `PriorState.head`.
    previous_stages : dict
        Stage of each lake of the cycle before, by id, in m. Set in `pipeline.spinup.spinup`.
    stages : dict
        Stage of each lake of this cycle, by id, in m. From `PriorState.lake_stages`.

    Returns
    -------
    d_head : float
        Largest absolute head change, in m.
    d_stage : float | None
        Largest absolute stage change of the shared lakes, in m, 0 without lakes, None when the
        cycles share none.

    Raises
    ------
    ConfigError
        When the shape of the head changed.
    """
    before, after = np.asarray(previous_head, float), np.asarray(head, float)
    if before.shape != after.shape:
        raise ConfigError(
            f"spin-up: head shape changed between cycles ({before.shape} -> {after.shape}); "
            "the mesh is not stable across cycles."
        )
    diff = np.abs(after - before)
    d_head = float(np.nanmax(diff)) if np.isfinite(diff).any() else 0.0
    if not previous_stages and not stages:
        return d_head, 0.0
    shared = set(previous_stages) & set(stages)
    if not shared:
        return d_head, None
    return d_head, max(abs(float(stages[k]) - float(previous_stages[k])) for k in shared)


def cycle_converged(
    d_head: float | None, d_stage: float | None, *, tol_head: float, tol_stage: float
) -> bool:
    """Whether a cycle changed the state by strictly less than both tolerances.

    `d_stage` None, when the two cycles shared no lake, never converges; neither does a
    first cycle, whose deltas are None.

    Parameters
    ----------
    d_head : float | None
        Head change of the cycle, in m, None for a first cycle. Set in `pipeline.spinup.spinup`.
    d_stage : float | None
        Stage change of the cycle, in m, None when it cannot be told. Set in
        `pipeline.spinup.spinup`.
    tol_head : float
        Tolerance on the head change, in m, from `[run.spinup]`.
    tol_stage : float
        Tolerance on the stage change, in m, from `[run.spinup]`.

    Returns
    -------
    bool
        True when both changes are strictly below their tolerances.
    """
    if d_head is None or d_stage is None:
        return False
    return d_head < tol_head and d_stage < tol_stage


def changes_of(project: ProjectBase) -> dict:
    """What a cycle changes in [run], or the refusal of a project that cannot be played in cycles.

    Parameters
    ----------
    project : ProjectBase
        Project whose run is repeated.

    Returns
    -------
    dict
        Keys of [run] with their values in a cycle, without its name.

    Raises
    ------
    ConfigError
        When the first period is steady, or a bound of [run.spinup] has no dated run or is no date.
    """
    settings = project.run.spinup or SpinupOptions()
    # a steady period forgets the head it starts from, so every cycle would repeat the first
    if project.run.regime == "steady" or project.run.first_period == "steady":
        asked = 'first_period = "transient"'
        if project.run.regime == "steady":
            asked = 'regime = "transient" with start and end'
        raise ConfigError(
            f"spin-up needs a transient first period to carry the head on: write [run] {asked}",
            code="E101",
        )
    # the head of a cycle is what the next one starts from, so it is stored unrounded; the
    # loop looks at the last state only, so a cycle is one run, without windows nor exports
    changes: dict = {"mode": "simulation", "precision": "exact", "chunk": None}
    for bound in ("start", "end"):
        given = getattr(settings, bound)
        if given is not None:
            if project.run.start is None:
                raise ConfigError(f"[run.spinup] {bound} needs a run with dates", code="E102")
            try:
                changes[bound] = datetime.fromisoformat(given)
            except ValueError:
                raise ConfigError(
                    f"[run.spinup] {bound} = {given!r} is not a date, write it as YYYY-MM-DD",
                    code="E101",
                ) from None
    return changes


def spinup(project: ProjectBase, call: Call | None = None) -> SpinupResult:
    """Play the cycles of `[run.spinup]`. Each one is a run, `spinup_0`, `spinup_1`...

    Parameters
    ----------
    project : ProjectBase
        Project whose run is repeated.
    call : Call | None, optional
        Bounds of the runs, completed by the project.

    Returns
    -------
    SpinupResult
        Cycles of the loop and whether the last one settled.

    Raises
    ------
    ConfigError
        When the first period is steady, or a bound of [run.spinup] has no dated run or is no date.
    """
    settings, changes = project.run.spinup or SpinupOptions(), changes_of(project)
    call = project.call(call)
    lakes = list(project.model.lakes)
    cycles: list[SpinupCycle] = []
    before: PriorState | None = None
    for index in range(settings.max_cycles):
        model = project.model
        if index >= 1:
            # a steady start would overwrite the head the cycle restarts from
            initial = InitialOptions(run=f"runs/{cycles[-1].run.name}")
            model = model.model_copy(update={"initial": initial})
        named = project.run.model_copy(update=changes | {"name": f"{SPINUP_PREFIX}_{index}"})
        # the transports wait for the real run, a cycle only brings the head to its regime
        one = project.model_copy(
            update={
                "run": named,
                "model": model,
                "transport": {},
                "export": [],
                "figures": FiguresOptions(),
            }
        )
        done = run(one, call)
        after = state_of(done, lakes)
        d_head = d_stage = None
        if before is not None:
            d_head, d_stage = cycle_delta(
                before.head, after.head, before.lake_stages, after.lake_stages
            )
        cycles.append(SpinupCycle(done, d_head, d_stage))
        before = after
        if cycle_converged(
            d_head, d_stage, tol_head=settings.tol_head, tol_stage=settings.tol_stage
        ):
            return SpinupResult(True, tuple(cycles))
    return SpinupResult(False, tuple(cycles))
