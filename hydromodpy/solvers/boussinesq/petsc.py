"""PETSc engines of the Boussinesq balance F(h) of `balance.py`, four surface closures.

The closures differ in how the ground stops the water table:

- `regularized_partition`: SNES Newton on F(h) = 0 with the smoothed seepage release.
- `complementarity`: SNES Newton on (h, q_ex, q_dry) with 0 <= q_ex _|_ z_top - h >= 0 and
  0 <= q_dry _|_ h - z_bot >= 0, each written phi(a, b) = sqrt(a^2 + b^2) - a - b = 0
  (Fischer, 1992, Optimization 24). q_dry (m/s) is the water a dry cell lacks for its sinks.
- `vi_obstacle`: SNESVI reduced-space active set on F(h) with z_bot <= h <= z_top. The
  residual left on an active bound gives q_ex or q_dry.
- `ts_vi_obstacle`: PETSc TS integrates A S_y dh/dt + F_steady(h) = 0 under the same bounds.

A drain conductance set by the user lifts the upper bound of the two bounded closures,
because the drain law then holds the water table. All quantities are SI.

In every signature `rt` is the `Runtime` that `boussinesq` builds from its options.
"""

from __future__ import annotations

import dataclasses
import threading

import numpy as np

from hydromodpy.errors import SolverError
from hydromodpy.options import Numbers, dev
from hydromodpy.solvers.boussinesq.balance import (
    Assembly,
    Mesh,
    SolveResult,
    Step,
    assemble,
    diagonal_shift,
    fixed_cells,
    interiorize_initial_guess,
    jacobian,
    mean_assembly,
    residual,
)
from hydromodpy.units import Length

# %% constants
NO_UPPER_BOUND_M = 1.0e30
"""Upper bound (m) of a water table that only the drain law holds."""

FB_MIN_RADIUS = 1.0e-12
"""Keeps the derivative of sqrt(a^2 + b^2) finite at a = b = 0."""


# %% options
class PetscSolve(Numbers):
    """The scales and the margins of the PETSc engine."""

    bound_gap: Length = dev(
        1.0e-9,
        ge=0,
        description="Distance under which a head is on the ground or on the bottom of the aquifer.",
    )
    bound_margin: float = dev(
        10.0,
        ge=0,
        unit="-",
        description="The same distance, in times of `tolerance_head`, once the solver stopped. The "
        "larger of the two is taken.",
    )
    pivot_shift: float = dev(
        1.0e-10,
        gt=0,
        unit="-",
        description="Number that replaces a zero pivot when the matrix is factorised.",
    )
    first_seepage: float = dev(
        0.05,
        gt=0,
        unit="-",
        description="Release depth of the first guess of the seepage, as a share of the thickest "
        'column. It is read with surface = "complementarity".',
    )
    least_head_scale: Length = dev(
        1.0,
        gt=0,
        description="Least height the heads are divided by, so that heads and rates are of order one "
        "in the equations. The scale is the thickest column when it is more.",
    )
    least_rate_scale: float = dev(
        1.0e-12,
        gt=0,
        unit="m/s",
        description="Least rate the seepage is divided by, when there is no recharge and no well.",
    )
    evaluations: int = dev(
        10_000,
        ge=1,
        description="Evaluations of the balance a bounded solve may take, at least: the cells on the "
        "ground may change many times before they settle.",
    )
    evaluations_per_iteration: int = dev(
        20, ge=1, description="The same for each Newton iteration. The larger of the two is taken."
    )


# %% regularized_partition
def solve_partition_step(mesh: Mesh, step: Step, head0: np.ndarray, rt) -> SolveResult:
    """regularized_partition: SNES Newton with a backtracking line search on F(h) = 0.

    Parameters
    ----------
    mesh : Mesh
        Cells and edges of the aquifer.
    step : Step
        Forcing of the step.
    head0 : np.ndarray
        First guess of the head, (n,), in m.
    rt : Runtime
        Settings of the run.

    Returns
    -------
    SolveResult
        Result of the step.
    """
    numbers = rt.options.newton_solve
    guess = head0
    if step.dt is None:
        guess = interiorize_initial_guess(mesh, head0, numbers.kink_gap)
    initial = max(float(np.abs(residual(mesh, step, guess)).max()), np.finfo(float).tiny)

    def jacobian_of(head):
        """Give the Jacobian and its diagonal shift at a head.

        Parameters
        ----------
        head : np.ndarray
            Head of each cell, (n,), in m.

        Returns
        -------
        tuple
            Jacobian as (data, rows, cols), and the shift, zero unless a diagonal entry is zero.
        """
        data, rows, cols = jacobian(mesh, step, head)
        diagonal = np.bincount(rows[rows == cols], weights=data[rows == cols], minlength=mesh.n)
        # A dry cell among dry cells has an empty row. Shift only then: on a regular Jacobian
        # a shift acts as a fixed pseudo time step, and Newton stalls.
        shift = 0.0
        if np.any(diagonal == 0.0):
            relative = float(np.abs(residual(mesh, step, head)).max()) / initial
            shift = diagonal_shift(diagonal, relative, numbers)
        return (data, rows, cols), shift

    head, code, label, iterations = _snes(
        "newtonls", guess, lambda h: residual(mesh, step, h), jacobian_of, rt
    )
    asm = assemble(mesh, step, head)
    norm = float(np.abs(asm.solver_residual).max())
    text = f"PETSc SNES {label}, residual {norm:.3e} m3/s"
    return SolveResult(head, asm, code > 0 and norm <= rt.tol, iterations, norm, text)


# %% complementarity
def solve_complementarity_step(mesh: Mesh, step: Step, head0: np.ndarray, rt) -> SolveResult:
    """complementarity: SNES Newton on 3n unknowns (h, q_ex / q_scale, q_dry / q_scale).

    Parameters
    ----------
    mesh : Mesh
        Cells and edges of the aquifer.
    step : Step
        Forcing of the step.
    head0 : np.ndarray
        First guess of the head, (n,), in m.
    rt : Runtime
        Settings of the run.

    Returns
    -------
    SolveResult
        Result of the step.
    """
    n = mesh.n
    head_scale, rate_scale = _complementarity_scales(mesh, step, rt.options.petsc)
    fixed = fixed_cells(step)

    def split(state):
        """Split the unknowns into the head and the two reactions.

        Parameters
        ----------
        state : np.ndarray
            Unknowns (h, q_ex / q_scale, q_dry / q_scale), (3n,).

        Returns
        -------
        tuple
            Head in m, q_ex and q_dry in m/s.
        """
        return state[:n], state[n : 2 * n] * rate_scale, state[2 * n :] * rate_scale

    def evaluate(state):
        """Evaluate the balance and the complementarity rows at a state.

        Parameters
        ----------
        state : np.ndarray
            Unknowns (h, q_ex / q_scale, q_dry / q_scale), (3n,).

        Returns
        -------
        tuple
            Balance and fluxes, and the residual rows, (3n,).
        """
        head, q_ex, q_dry = split(state)
        asm = _with_reactions(mesh, assemble(mesh, step, head, seepage=False), fixed, q_ex, q_dry)
        top = _fischer_burmeister(q_ex / rate_scale, (mesh.z_top - head) / head_scale)[0]
        bottom = _fischer_burmeister(q_dry / rate_scale, (head - mesh.z_bot) / head_scale)[0]
        # A fixed-head cell carries no reaction.
        rows = np.concatenate(
            [
                asm.solver_residual,
                np.where(fixed, state[n : 2 * n], top),
                np.where(fixed, state[2 * n :], bottom),
            ]
        )
        return asm, rows

    def jacobian_of(state):
        """Give the Jacobian of the complementarity rows at a state.

        Parameters
        ----------
        state : np.ndarray
            Unknowns (h, q_ex / q_scale, q_dry / q_scale), (3n,).

        Returns
        -------
        tuple
            Jacobian as (data, rows, cols), and a zero shift.
        """
        head, q_ex, q_dry = split(state)
        _, top_by_q, top_by_gap = _fischer_burmeister(
            q_ex / rate_scale, (mesh.z_top - head) / head_scale
        )
        _, bottom_by_q, bottom_by_gap = _fischer_burmeister(
            q_dry / rate_scale, (head - mesh.z_bot) / head_scale
        )
        data, rows, cols = jacobian(mesh, step, head, seepage=False)
        cells, free = np.arange(n), np.flatnonzero(~fixed)
        reaction = (mesh.area * rate_scale)[free]
        blocks = (
            (data, rows, cols),
            (reaction, free, free + n),
            (-reaction, free, free + 2 * n),
            # the gap z_top - h falls with h, the gap h - z_bot rises
            (-top_by_gap[free] / head_scale, free + n, free),
            (np.where(fixed, 1.0, top_by_q), cells + n, cells + n),
            (bottom_by_gap[free] / head_scale, free + 2 * n, free),
            (np.where(fixed, 1.0, bottom_by_q), cells + 2 * n, cells + 2 * n),
        )
        return tuple(np.concatenate(part) for part in zip(*blocks, strict=True)), 0.0

    state0 = _complementarity_guess(mesh, step, head0, rate_scale, rt.options.petsc)
    state, code, label, iterations = _snes(
        "newtonls", state0, lambda s: evaluate(s)[1], jacobian_of, rt
    )
    head, q_ex, q_dry = split(state)
    head = np.where(fixed, step.prescribed, head)
    q_ex, q_dry = np.where(fixed, 0.0, q_ex), np.where(fixed, 0.0, q_dry)
    asm, rows = evaluate(np.concatenate([head, q_ex / rate_scale, q_dry / rate_scale]))
    norm = float(np.abs(rows).max())
    text = f"PETSc SNES {label}, residual {norm:.3e}"
    return SolveResult(head, asm, code > 0 and norm <= rt.tol, iterations, norm, text)


def _fischer_burmeister(a: np.ndarray, b: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """phi(a, b) = sqrt(a^2 + b^2) - a - b, zero when a, b >= 0 and a b = 0; with d/da, d/db.

    Parameters
    ----------
    a : np.ndarray
        First argument of phi. Set in `solvers.boussinesq.petsc.solve_complementarity_step.evaluate`
        or `solvers.boussinesq.petsc.solve_complementarity_step.jacobian_of`.
    b : np.ndarray
        Second argument of phi. Set in
        `solvers.boussinesq.petsc.solve_complementarity_step.evaluate` or
        `solvers.boussinesq.petsc.solve_complementarity_step.jacobian_of`.

    Returns
    -------
    phi : np.ndarray
        sqrt(a^2 + b^2) - a - b, zero when a, b >= 0 and a b = 0.
    by_a : np.ndarray
        Derivative of phi with `a`.
    by_b : np.ndarray
        Derivative of phi with `b`.
    """
    radius = np.hypot(a, b)
    safe = np.maximum(radius, FB_MIN_RADIUS)
    return radius - a - b, a / safe - 1.0, b / safe - 1.0


def _head_scale(mesh: Mesh, least: float) -> float:
    """The thickest column (m), the head scale of the complementarity rows.

    Parameters
    ----------
    mesh : Mesh
        Cells and edges of the aquifer.
    least : float
        Least value of the scale, in m, from `[solver.petsc]`.

    Returns
    -------
    float
        Thickest column, at least `least`, in m.
    """
    return max(float(np.max(mesh.z_top - mesh.z_bot)), least)


def _complementarity_scales(mesh: Mesh, step: Step, numbers: PetscSolve) -> tuple[float, float]:
    """Head (m) and rate (m/s) that make both arguments of phi of order one.

    Parameters
    ----------
    mesh : Mesh
        Cells and edges of the aquifer.
    step : Step
        Forcing of the step.
    numbers : PetscSolve
        Scales and margins of the PETSc engine, from `[solver.petsc]`.

    Returns
    -------
    head_scale : float
        Head scale, in m.
    rate_scale : float
        Rate scale, in m/s.
    """
    head_scale = _head_scale(mesh, numbers.least_head_scale)
    rates = [
        np.max(np.abs(step.recharge)),
        np.max(np.abs(step.wells) / mesh.area),
        np.max(mesh.K),
        0.0 if step.dt is None else np.max(mesh.Sy) * head_scale / step.dt,
        numbers.least_rate_scale,
    ]
    return head_scale, float(max(rates))


def _complementarity_guess(
    mesh: Mesh, step: Step, head0: np.ndarray, rate_scale: float, numbers: PetscSolve
) -> np.ndarray:
    """First guess: heads within the bounds, seepage of a wide release depth, dry cells on z_bot.

    Parameters
    ----------
    mesh : Mesh
        Cells and edges of the aquifer.
    step : Step
        Forcing of the step.
    head0 : np.ndarray
        Head to start from, (n,), in m.
    rate_scale : float
        Rate the reactions are divided by, in m/s. From
        `solvers.boussinesq.petsc._complementarity_scales`.
    numbers : PetscSolve
        Scales and margins of the PETSc engine, from `[solver.petsc]`.

    Returns
    -------
    np.ndarray
        Unknowns (h, q_ex / q_scale, q_dry / q_scale), (3n,).
    """
    fixed = fixed_cells(step)
    fed = np.any(step.recharge > 0.0) or np.any(step.wells > 0.0)
    q_ex = np.zeros(mesh.n)
    if step.dt is None or fed:
        thickest = _head_scale(mesh, numbers.least_head_scale)
        wide = dataclasses.replace(step, radius=numbers.first_seepage * thickest)
        q_ex = np.where(fixed, 0.0, assemble(mesh, wide, head0).excess_rate)
    head = np.where(
        fixed,
        step.prescribed,
        np.clip(head0, mesh.z_bot, np.maximum(mesh.z_top, mesh.z_bot)),
    )

    def shortfall(trial):
        """Give the balance of every cell at a trial head, with the guessed seepage.

        Parameters
        ----------
        trial : np.ndarray
            Head of each cell, (n,), in m. Set in `solvers.boussinesq.petsc._complementarity_guess`.

        Returns
        -------
        np.ndarray
            Balance, (n,), in m3/s.
        """
        return assemble(mesh, step, trial, seepage=False).flow_residual + mesh.area * q_ex

    # A free cell that would still lose water when dry starts on its bottom.
    drying = ~fixed & (shortfall(np.where(fixed, head, mesh.z_bot)) > 0.0)
    head = np.where(drying, mesh.z_bot, head)
    dry = ~fixed & (head <= mesh.z_bot + numbers.bound_gap)
    q_dry = np.where(dry, np.maximum(shortfall(head), 0.0) / mesh.area, 0.0)
    return np.concatenate([head, q_ex / rate_scale, q_dry / rate_scale])


# %% vi_obstacle
def solve_vi_obstacle_step(mesh: Mesh, step: Step, head0: np.ndarray, rt) -> SolveResult:
    """vi_obstacle: one bounded solve, or equal sub-steps of a transient step.

    With `vi_retry` the number of sub-steps doubles until the step converges.

    Parameters
    ----------
    mesh : Mesh
        Cells and edges of the aquifer.
    step : Step
        Forcing of the step.
    head0 : np.ndarray
        First guess of the head, (n,), in m.
    rt : Runtime
        Settings of the run.

    Returns
    -------
    SolveResult
        Result of the step, the fluxes averaged over the sub-steps.
    """
    if step.dt is None:
        fixed = fixed_cells(step)
        fed = np.any(step.recharge > 0.0) or np.any(step.wells > 0.0)
        above = np.any(step.prescribed[fixed] > mesh.z_bot[fixed] + rt.options.petsc.bound_gap)
        if not (fed or above):
            # Nothing feeds the aquifer: the dry state h = z_bot solves the obstacle problem,
            # and Newton cannot find it on a Jacobian of zeros.
            lower, upper, _ = _bounds(mesh, step)
            head = np.clip(mesh.z_bot, lower, upper)
            return _bounded_result(mesh, step, head, rt, True, 0, "the aquifer is dry")
        return _solve_bounded(mesh, step, head0, rt)

    counts = [rt.options.vi_substeps]
    if rt.options.vi_retry:
        most = rt.options.vi_max_substeps or counts[0]
        while counts[-1] < most:
            counts.append(min(2 * counts[-1], most))
    for count in counts:
        head, substeps = head0, []
        for _ in range(count):
            substep = dataclasses.replace(step, dt=step.dt / count, head_prev=head)
            result = _solve_bounded(mesh, substep, head, rt)
            if not result.converged:
                break
            substeps.append(result)
            head = result.head
        else:
            return dataclasses.replace(
                result,
                assembly=mean_assembly([s.assembly for s in substeps]),
                iterations=sum(s.iterations for s in substeps),
            )
    return dataclasses.replace(result, reason=f"{result.reason}; sub-steps tried {counts}")


def _solve_bounded(mesh: Mesh, step: Step, head0: np.ndarray, rt) -> SolveResult:
    """One SNESVI solve of the balance under z_bot <= h <= upper bound.

    Parameters
    ----------
    mesh : Mesh
        Cells and edges of the aquifer.
    step : Step
        Forcing of the step.
    head0 : np.ndarray
        First guess of the head, (n,), in m.
    rt : Runtime
        Settings of the run.

    Returns
    -------
    SolveResult
        Result of the bounded solve.
    """
    lower, upper, _ = _bounds(mesh, step)
    head, code, label, iterations = _snes(
        "vinewtonrsls",
        np.clip(head0, lower, upper),
        lambda h: assemble(mesh, step, h, seepage=False).solver_residual,
        lambda h: (jacobian(mesh, step, h, seepage=False), 0.0),
        rt,
        bounds=(lower, upper),
    )
    # SNESVI may report a failure while the projected residual and the bounds are met.
    in_bounds = bool(
        np.all(head >= mesh.z_bot - _bound_margin(rt)) and np.all(head <= upper + _bound_margin(rt))
    )
    text = f"PETSc SNESVI {label}"
    return _bounded_result(mesh, step, head, rt, code > 0 or in_bounds, iterations, text)


def _bounds(mesh: Mesh, step: Step) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Lower and upper bound of each head (m), both equal to h_D on fixed cells, and those.

    Parameters
    ----------
    mesh : Mesh
        Cells and edges of the aquifer.
    step : Step
        Forcing of the step.

    Returns
    -------
    lower : np.ndarray
        Lower bound of each head, (n,), in m, the fixed head on fixed cells.
    upper : np.ndarray
        Upper bound of each head, (n,), in m, the fixed head on fixed cells.
    fixed : np.ndarray
        True on the fixed-head cells, (n,).
    """
    fixed = fixed_cells(step)
    top = np.maximum(mesh.z_top, mesh.z_bot)
    if step.open_top:
        top = np.full(mesh.n, NO_UPPER_BOUND_M)
    return (
        np.where(fixed, step.prescribed, mesh.z_bot),
        np.where(fixed, step.prescribed, top),
        fixed,
    )


def _bound_margin(rt) -> float:
    """Head margin (m) under which a cell counts as on its bound.

    Parameters
    ----------
    rt : Runtime
        Settings of the run.

    Returns
    -------
    float
        Margin under which a head is on its bound, in m.
    """
    numbers = rt.options.petsc
    return max(numbers.bound_gap, numbers.bound_margin * rt.tol_state)


def _with_reactions(
    mesh: Mesh, asm: Assembly, fixed: np.ndarray, q_ex: np.ndarray, q_dry: np.ndarray
) -> Assembly:
    """Add the reactions of the bounds: q_ex leaves at the ground, q_dry is missing water.

    Parameters
    ----------
    mesh : Mesh
        Cells and edges of the aquifer.
    asm : Assembly
        Balance and fluxes without the reactions of the bounds. From
        `solvers.boussinesq.balance.assemble` or
        `solvers.boussinesq.petsc.solve_ts_vi_obstacle_step.balance`.
    fixed : np.ndarray
        True on the fixed-head cells, (n,).
    q_ex : np.ndarray
        Water that leaves at the ground, (n,), in m/s. From
        `solvers.boussinesq.petsc.solve_complementarity_step.split` or set in
        `solvers.boussinesq.petsc._close_bounds`.
    q_dry : np.ndarray
        Water a dry cell lacks, (n,), in m/s. From
        `solvers.boussinesq.petsc.solve_complementarity_step.split` or set in
        `solvers.boussinesq.petsc._close_bounds`.

    Returns
    -------
    Assembly
        Balance and fluxes with the reactions added.
    """
    extra = np.where(fixed, 0.0, mesh.area * (q_ex - q_dry))
    return dataclasses.replace(
        asm,
        solver_residual=asm.solver_residual + extra,
        flow_residual=asm.flow_residual + extra,
        excess_rate=np.where(fixed, 0.0, q_ex),
        dry_deficit=np.where(fixed, 0.0, q_dry),
    )


def _close_bounds(
    mesh: Mesh, step: Step, raw: Assembly, head: np.ndarray, rt
) -> tuple[Assembly, float]:
    """Reactions of the active bounds, and the residual the obstacle conditions do not allow.

    On the lower bound the balance may only be positive (water is missing), on the upper
    bound only negative (water seeps out). What remains is the residual of the problem.

    Parameters
    ----------
    mesh : Mesh
        Cells and edges of the aquifer.
    step : Step
        Forcing of the step.
    raw : Assembly
        Balance and fluxes at this head, without seepage. From `solvers.boussinesq.balance.assemble`
        or `solvers.boussinesq.petsc.solve_ts_vi_obstacle_step.balance`.
    head : np.ndarray
        Head of each cell, (n,), in m.
    rt : Runtime
        Settings of the run.

    Returns
    -------
    assembly : Assembly
        Balance and fluxes with the reactions of the active bounds.
    norm : float
        Largest residual the obstacle conditions do not allow, in m3/s.
    """
    lower, upper, fixed = _bounds(mesh, step)
    margin = _bound_margin(rt)
    at_top = ~fixed & (head >= upper - margin)
    at_bottom = ~fixed & (head <= mesh.z_bot + margin)
    q_ex = np.where(at_top, np.maximum(-raw.flow_residual, 0.0), 0.0) / mesh.area
    q_dry = np.where(at_bottom, np.maximum(raw.flow_residual, 0.0), 0.0) / mesh.area

    left = raw.solver_residual.copy()
    on_lower = ~fixed & (head <= lower + margin)
    left[on_lower] = np.minimum(raw.solver_residual[on_lower], 0.0)
    left[at_top] = np.maximum(raw.solver_residual[at_top], 0.0)
    return _with_reactions(mesh, raw, fixed, q_ex, q_dry), float(np.abs(left).max())


def _bounded_result(
    mesh: Mesh,
    step: Step,
    head: np.ndarray,
    rt,
    solved: bool,
    iterations: int,
    text: str,
) -> SolveResult:
    """The result of a bounded head, converged when the solver and the conditions agree.

    Parameters
    ----------
    mesh : Mesh
        Cells and edges of the aquifer.
    step : Step
        Forcing of the step.
    head : np.ndarray
        Head of each cell, (n,), in m. From `solvers.boussinesq.petsc._snes` or set in
        `solvers.boussinesq.petsc.solve_vi_obstacle_step`.
    rt : Runtime
        Settings of the run.
    solved : bool
        True when the PETSc solver reports success or the bounds are met.
    iterations : int
        Number of iterations.
    text : str
        Reason the solver stopped, completed with the projected residual.

    Returns
    -------
    SolveResult
        Result, converged when `solved` and the residual is within the tolerance.
    """
    raw = assemble(mesh, step, head, seepage=False)
    asm, norm = _close_bounds(mesh, step, raw, head, rt)
    text = f"{text}, projected residual {norm:.3e} m3/s"
    return SolveResult(head, asm, solved and norm <= rt.tol, iterations, norm, text)


# %% ts_vi_obstacle
def solve_ts_vi_obstacle_step(mesh: Mesh, step: Step, head0: np.ndarray, rt) -> SolveResult:
    """ts_vi_obstacle: PETSc TS over one transient step, bounded SNESVI at each TS step.

    A steady step has no time to integrate and is solved by `vi_obstacle`. The adaptive TS
    step is not available through petsc4py, `ts_vi_adapt` is refused at build.

    Parameters
    ----------
    mesh : Mesh
        Cells and edges of the aquifer.
    step : Step
        Forcing of the step.
    head0 : np.ndarray
        First guess of the head, (n,), in m.
    rt : Runtime
        Settings of the run.

    Returns
    -------
    SolveResult
        Result of the step, the fluxes averaged over the TS steps.
    """
    if step.dt is None:
        return solve_vi_obstacle_step(mesh, step, head0, rt)
    PETSc = _petsc()
    n = mesh.n
    lower, upper, fixed = _bounds(mesh, step)
    start = np.clip(head0, lower, upper)
    steady = dataclasses.replace(step, dt=None)

    def balance(head, head_rate):
        """Evaluate the balance with the storage as a rate of the head.

        Parameters
        ----------
        head : np.ndarray
            Head of each cell, (n,), in m.
        head_rate : np.ndarray
            Time derivative of the head, (n,), in m/s. Set in
            `solvers.boussinesq.petsc.solve_ts_vi_obstacle_step.ifunction` or
            `solvers.boussinesq.petsc.solve_ts_vi_obstacle_step.record`.

        Returns
        -------
        Assembly
            Balance and fluxes of every cell.
        """
        asm = assemble(mesh, steady, head, seepage=False)
        total = asm.flow_residual + mesh.area * mesh.Sy * head_rate
        return dataclasses.replace(
            asm,
            solver_residual=np.where(fixed, asm.solver_residual, total),
            flow_residual=total,
            prescribed_flux=np.where(fixed, -total, 0.0),
        )

    def ifunction(_ts, _time, state, rate, out):
        """Write the implicit residual of the PETSc TS.

        Parameters
        ----------
        _ts : PETSc.TS
            Not read.
        _time : float
            Not read.
        state : PETSc.Vec
            Head of each cell, in m.
        rate : PETSc.Vec
            Time derivative of the head, in m/s.
        out : PETSc.Vec
            Vector that receives the residual.
        """
        out.getArray()[:] = balance(
            state.getArray(readonly=True), rate.getArray(readonly=True)
        ).solver_residual

    def ijacobian(_ts, _time, state, _rate, shift, matrix, _preconditioner):
        """Write the implicit Jacobian of the PETSc TS.

        Parameters
        ----------
        _ts : PETSc.TS
            Not read.
        _time : float
            Not read.
        state : PETSc.Vec
            Head of each cell, in m.
        _rate : PETSc.Vec
            Not read.
        shift : float
            Derivative of the rate with the head, given by PETSc.
        matrix : PETSc.Mat
            Matrix that receives the Jacobian.
        _preconditioner : PETSc.Mat
            Not read.
        """
        data, rows, cols = jacobian(mesh, steady, state.getArray(readonly=True), seepage=False)
        free = np.flatnonzero(~fixed)
        storage = (shift * mesh.area * mesh.Sy)[free]
        triplets = (
            np.concatenate([data, storage]),
            np.concatenate([rows, free]),
            np.concatenate([cols, free]),
        )
        _fill(matrix, triplets, n)

    times, heads, taken = [0.0], [start], []

    def record(time, head):
        """Keep the fluxes of the TS step that ends at `time`.

        Parameters
        ----------
        time : float
            End of the TS step, in s from the start of the step.
        head : np.ndarray
            Head at this time, (n,), in m. Set in
            `solvers.boussinesq.petsc.solve_ts_vi_obstacle_step` or
            `solvers.boussinesq.petsc.solve_ts_vi_obstacle_step.monitor`.
        """
        length = time - times[-1]
        raw = balance(head, (head - heads[-1]) / length)
        asm, norm = _close_bounds(mesh, step, raw, head, rt)
        taken.append((length, asm, norm))
        times.append(time)
        heads.append(head)

    iterations = []

    def monitor(ts, number, time, state):
        """Record each new TS step and its number of nonlinear iterations.

        Parameters
        ----------
        ts : PETSc.TS
            Time stepper that calls the monitor.
        number : int
            Number of the TS step, 0 at the start.
        time : float
            Time of the TS step, in s.
        state : PETSc.Vec
            Head at this time, in m.
        """
        if number > 0 and time > times[-1]:
            record(float(time), state.getArray(readonly=True).copy())
            iterations.append(ts.getSNES().getIterationNumber())

    solution = _vector(PETSc, start)
    work, low, high = solution.duplicate(), _vector(PETSc, lower), _vector(PETSc, upper)
    matrix = _matrix(PETSc, n)
    ts = PETSc.TS().create(comm=PETSc.COMM_SELF)
    code, failure = -1, ""
    try:
        ts.setType(rt.options.ts_type)
        ts.setProblemType(PETSc.TS.ProblemType.NONLINEAR)
        ts.setTime(0.0)
        ts.setMaxTime(step.dt)
        ts.setTimeStep(step.dt / rt.options.ts_steps)
        ts.setMaxSteps(rt.options.ts_steps)
        ts.setExactFinalTime(PETSc.TS.ExactFinalTime.MATCHSTEP)
        ts.setIFunction(ifunction, work)
        ts.setIJacobian(ijacobian, matrix, matrix)
        ts.setMonitor(monitor)
        snes = ts.getSNES()
        snes.setVariableBounds(low, high)
        _configure(PETSc, snes, rt.options.snes_type, rt)
        try:
            ts.solve(solution)
            code = ts.getConvergedReason()
        except PETSc.Error as error:
            failure = f"; {error}"
        head = solution.getArray(readonly=True).copy()
        label = _reason_name(PETSc.TS.ConvergedReason, code)
    finally:
        for obj in (ts, matrix, solution, work, low, high):
            obj.destroy()

    if not taken:
        record(step.dt, head)
        code = -1
    norm = taken[-1][-1]
    asm = mean_assembly([t[1] for t in taken], [t[0] for t in taken])
    text = f"PETSc TS {label}, projected residual {norm:.3e} m3/s{failure}"
    return SolveResult(head, asm, code > 0 and norm <= rt.tol, sum(iterations), norm, text)


# %% PETSc objects
def _petsc():
    """The PETSc namespace of petsc4py; `build` refuses the backend when it is missing.

    Returns
    -------
    module
        `PETSc` of petsc4py.

    Raises
    ------
    SolverError
        When petsc4py is not installed (E407).
    """
    try:
        from petsc4py import PETSc
    except ImportError as error:
        raise SolverError(
            "backend='petsc' needs petsc4py; run under the hmp_petsc environment", code="E407"
        ) from error
    return PETSc


def _vector(PETSc, values: np.ndarray):
    """A sequential PETSc Vec that holds a copy of `values`.

    Parameters
    ----------
    PETSc : module
        `PETSc` of petsc4py, from `solvers.boussinesq.petsc._petsc`.
    values : np.ndarray
        Values to copy, one dimension.

    Returns
    -------
    PETSc.Vec
        Sequential vector that holds the copy.
    """
    vector = PETSc.Vec().createSeq(values.size, comm=PETSc.COMM_SELF)
    vector.getArray()[:] = values
    return vector


def _matrix(PETSc, n: int):
    """An empty sparse n x n matrix that accepts new entries.

    Parameters
    ----------
    PETSc : module
        `PETSc` of petsc4py, from `solvers.boussinesq.petsc._petsc`.
    n : int
        Number of rows and of columns.

    Returns
    -------
    PETSc.Mat
        Empty sparse matrix that accepts new entries.
    """
    matrix = PETSc.Mat().createAIJ([n, n], nnz=16, comm=PETSc.COMM_SELF)
    matrix.setUp()
    matrix.setOption(PETSc.Mat.Option.NEW_NONZERO_ALLOCATION_ERR, False)
    return matrix


def _fill(matrix, triplets, n: int, shift: float = 0.0) -> None:
    """Write COO triplets into a PETSc matrix, duplicates summed, then shift its diagonal.

    Parameters
    ----------
    matrix : PETSc.Mat
        Matrix to write.
    triplets : tuple
        Values as (data, rows, cols), duplicates summed. Set in
        `solvers.boussinesq.petsc._snes.evaluate_jacobian` or
        `solvers.boussinesq.petsc.solve_ts_vi_obstacle_step.ijacobian`.
    n : int
        Number of rows and of columns.
    shift : float, optional
        Number added to the diagonal, ignored when not positive. Set in
        `solvers.boussinesq.petsc._snes.evaluate_jacobian`.
    """
    from scipy import sparse

    data, rows, cols = triplets
    csr = sparse.csr_array((data, (rows, cols)), shape=(n, n))
    csr.sort_indices()
    matrix.zeroEntries()
    int_type = _petsc().IntType
    matrix.setValuesCSR(csr.indptr.astype(int_type), csr.indices.astype(int_type), csr.data)
    matrix.assemble()
    if shift > 0.0:
        matrix.shift(shift)


def _configure(PETSc, snes, snes_type: str, rt) -> None:
    """Stop on the absolute residual, with a direct LU.

    `setFromOptions` is never called, so PETSC_OPTIONS cannot change a run.

    Parameters
    ----------
    PETSc : module
        `PETSc` of petsc4py, from `solvers.boussinesq.petsc._petsc`.
    snes : PETSc.SNES
        Nonlinear solver to set. Set in `solvers.boussinesq.petsc._snes` or
        `solvers.boussinesq.petsc.solve_ts_vi_obstacle_step`.
    snes_type : str
        PETSc name of the SNES type.
    rt : Runtime
        Settings of the run.
    """
    numbers = rt.options.petsc
    snes.setType(snes_type)
    snes.setTolerances(atol=rt.tol, rtol=0.0, stol=0.0, max_it=rt.max_iterations)
    if snes_type == "newtonls":
        snes.getLineSearch().setType("bt")
    else:
        by_iteration = numbers.evaluations_per_iteration * rt.max_iterations
        snes.setMaxFunctionEvaluations(max(numbers.evaluations, by_iteration))
    ksp = snes.getKSP()
    ksp.setType("preonly")
    pc = ksp.getPC()
    pc.setType("lu")
    pc.setFactorShift(PETSc.Mat.FactorShiftType.NONZERO, numbers.pivot_shift)


def _reason_name(reasons, code: int) -> str:
    """The PETSc name of a converged-reason code.

    Parameters
    ----------
    reasons : type
        PETSc class of the converged reasons. From `solvers.boussinesq.petsc._petsc`.
    code : int
        Converged-reason code. Set in `solvers.boussinesq.petsc._snes` or
        `solvers.boussinesq.petsc.solve_ts_vi_obstacle_step`.

    Returns
    -------
    str
        PETSc name of the code, else `reason <code>`.
    """
    names = {
        value: name
        for name, value in vars(reasons).items()
        if name.startswith(("CONVERGED", "DIVERGED"))
    }
    return names.get(code, f"reason {code}")


def _snes(
    snes_type: str, x0: np.ndarray, function, jacobian_of, rt, bounds=None
) -> tuple[np.ndarray, int, str, int]:
    """Solve function(x) = 0 by PETSc SNES from `x0`: (x, reason code, its name, iterations).

    `jacobian_of(x)` returns the COO triplets and the diagonal shift of the matrix.

    Parameters
    ----------
    snes_type : str
        PETSc name of the SNES type.
    x0 : np.ndarray
        First guess.
    function : Callable
        Residual of an unknown vector.
    jacobian_of : Callable
        Function of x that returns the COO triplets and the diagonal shift.
    rt : Runtime
        Settings of the run.
    bounds : tuple | None, optional
        Lower and upper bound of x, None without bounds. Set in
        `solvers.boussinesq.petsc._solve_bounded`.

    Returns
    -------
    x : np.ndarray
        Solution.
    code : int
        Converged-reason code of PETSc.
    label : str
        PETSc name of the reason.
    iterations : int
        Number of iterations.
    """
    PETSc = _petsc()
    n = x0.size
    solution = _vector(PETSc, x0)
    objects = [solution, solution.duplicate(), _matrix(PETSc, n)]
    work, matrix = objects[1], objects[2]
    snes = PETSc.SNES().create(comm=PETSc.COMM_SELF)
    objects.append(snes)

    def evaluate(_snes, state, out):
        """Write the residual into the PETSc vector.

        Parameters
        ----------
        _snes : PETSc.SNES
            Not read.
        state : PETSc.Vec
            Unknowns.
        out : PETSc.Vec
            Vector that receives the residual.
        """
        out.getArray()[:] = function(state.getArray(readonly=True))

    def evaluate_jacobian(_snes, state, jac, _preconditioner):
        """Write the Jacobian into the PETSc matrix.

        Parameters
        ----------
        _snes : PETSc.SNES
            Not read.
        state : PETSc.Vec
            Unknowns.
        jac : PETSc.Mat
            Matrix that receives the Jacobian.
        _preconditioner : PETSc.Mat
            Not read.
        """
        triplets, shift = jacobian_of(state.getArray(readonly=True))
        _fill(jac, triplets, n, shift)

    try:
        snes.setFunction(evaluate, work)
        snes.setJacobian(evaluate_jacobian, matrix, matrix)
        if bounds is not None:
            objects += [_vector(PETSc, bounds[0]), _vector(PETSc, bounds[1])]
            snes.setVariableBounds(objects[-2], objects[-1])
        _configure(PETSc, snes, snes_type, rt)
        snes.solve(None, solution)
        code = snes.getConvergedReason()
        label = _reason_name(PETSc.SNES.ConvergedReason, code)
        return solution.getArray(readonly=True).copy(), code, label, snes.getIterationNumber()
    finally:
        for obj in reversed(objects):
            obj.destroy()


# %% registry
PETSC_SURFACES = {
    "regularized_partition": solve_partition_step,
    "complementarity": solve_complementarity_step,
    "vi_obstacle": solve_vi_obstacle_step,
    "ts_vi_obstacle": solve_ts_vi_obstacle_step,
}

# A default PETSc build is not thread-safe: two runs in two threads take turns.
_PETSC_LOCK = threading.Lock()


def solve_step(mesh: Mesh, step: Step, head0: np.ndarray, rt) -> SolveResult:
    """The `petsc` engine: the closure named by `rt.surface`.

    Parameters
    ----------
    mesh : Mesh
        Cells and edges of the aquifer.
    step : Step
        Forcing of the step.
    head0 : np.ndarray
        First guess of the head, (n,), in m.
    rt : Runtime
        Settings of the run.

    Returns
    -------
    SolveResult
        Result of the closure.
    """
    with _PETSC_LOCK:
        return PETSC_SURFACES[rt.surface](mesh, step, head0, rt)
