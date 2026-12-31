"""Finite-volume balance of the 2D Boussinesq equation on triangles, and its Newton solver.

The water table h of an unconfined aquifer of bottom z_bot obeys (Boussinesq, 1904)

    S_y dh/dt = div(K (h - z_bot) grad h) + R - q_ex - q_drain

with h the head (m), S_y the specific yield (-), K the hydraulic conductivity (m/s), R the
recharge (m/s), q_ex the seepage that leaves at the ground (m/s) and q_drain the flow of the
surface drain (m/s). The Dupuit assumptions hold: hydrostatic pressure on the vertical and
horizontal flow. All quantities are SI.

Each triangle i carries one unknown h_i, and its balance (m3/s) reads

    A_i S_y,i (V(h_i) - V(h_i_prev)) / dt + sum_e Q_e + C_i max(h_i - z_top,i, 0)
        + A_i q_ex,i - A_i R_i - W_i = 0

with V(h) = max(h - z_bot, 0) over a backward-Euler step (no storage term at steady state),
C_i the drain conductance (m2/s) and W_i the well rate (m3/s, negative when it pumps). The
flux from cell a to cell c across their edge is the two-point flux (Eymard, Gallouet and
Herbin, 2000, Handbook of Numerical Analysis 7)

    Q_e = -K_e (b_a + b_c) / 2 (L_e / d_e) (h_c - h_a)

with K_e the harmonic mean of K, b = clip(h - z_bot, 0, z_top - z_bot) the saturated
thickness, L_e the edge length and d_e the distance between the two centroids. The outer
edges carry no flux. On a fixed-head cell the balance is replaced by h = h_D, and the
balance it would have had is the flux that leaves the model there.

The seepage face is an obstacle problem, h <= z_top with q_ex >= 0 where h = z_top. The
regularised closure smooths it as q_ex = exp(-(z_top - h) / r) max(B, 0), with B the net
inflow rate of the cell and r a release depth. Nothing in that closure keeps h above z_bot:
the head of a dry cell has no meaning.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from typing import Annotated

import numpy as np
from pydantic import Field, field_validator

from hydromodpy.options import Numbers, dev, expert
from hydromodpy.units import Length


# %% options
class NewtonSolve(Numbers):
    """How the Newton solver of the Boussinesq equation moves, and what it tries when it stalls."""

    dense_iterations: int = expert(
        20,
        ge=1,
        description="Newton iterations of a step with the dense engines (local, scipy).",
    )
    sparse_iterations: int = expert(
        60,
        ge=1,
        description="Newton iterations of a step with the sparse engines (scipy_sparse, petsc). A "
        "large mesh takes more of them to move its seepage front.",
    )
    release_ladder: tuple[Annotated[float, Field(gt=0)], ...] = expert(
        (16.0, 8.0, 4.0, 2.0, 1.0),
        min_length=1,
        unit="-",
        description="When a step stalls, it is solved again with `release_depth` times each of these "
        "numbers, and each solve starts the next. A wide depth is easy. The last number is 1, since "
        "only the asked depth is a solution.",
    )
    damping_cut: float = dev(
        0.5,
        gt=0,
        lt=1,
        unit="-",
        description="Factor that shortens a Newton step until the residual falls.",
    )
    least_damping: float = dev(
        1.0e-4,
        gt=0,
        le=1,
        unit="-",
        description="Shortest share of a Newton step that is tried, before the step counts as stalled.",
    )
    kink_gap: Length = dev(
        1.0e-9,
        ge=0,
        description="Distance to the ground or to the bottom under which a first guess is on a kink of "
        "the equation. It is then moved to mid thickness.",
    )
    least_shift: float = dev(
        1.0e-8,
        gt=0,
        unit="m2/s",
        description="Least number added to the diagonal of a singular matrix, as among dry cells.",
    )
    shift_share: float = dev(
        0.2,
        ge=0,
        unit="-",
        description="Number added to the diagonal of a singular matrix, as a share of its median. It "
        "fades as the residual falls.",
    )
    shift_growth: float = dev(
        10.0,
        gt=1,
        unit="-",
        description="Factor of that number when the matrix is still singular.",
    )
    shift_tries: int = dev(
        6, ge=0, description="Times a singular sparse matrix is solved again with a larger number."
    )
    hybrid_evaluations: int = dev(
        4,
        ge=1,
        description="Evaluations of the balance the scipy engine may take, for each iteration and "
        "each cell.",
    )

    @field_validator("release_ladder")
    @classmethod
    def _ends_at_the_asked_depth(cls, value: tuple[float, ...]) -> tuple[float, ...]:
        """The last number of release_ladder is 1, the depth that was asked."""
        if value[-1] != 1.0:
            raise ValueError("end release_ladder with 1, only the asked depth is a solution")
        return value


# %% the arrays of a solve
@dataclass(frozen=True)
class Mesh:
    """Triangle cells and their interior edges.

    Parameters
    ----------
    area : np.ndarray
        Area of each cell, (n,), in m2.
    z_top : np.ndarray
        Ground elevation of each cell, (n,), in m.
    z_bot : np.ndarray
        Elevation of the aquifer bottom of each cell, (n,), in m.
    K : np.ndarray
        Hydraulic conductivity of each cell, (n,), in m/s.
    Sy : np.ndarray
        Specific yield of each cell, (n,), without unit, zero when the run is steady.
    ea : np.ndarray
        First cell of each interior edge, (E,), integers.
    eb : np.ndarray
        Second cell of each interior edge, (E,), integers.
    length : np.ndarray
        Length of each edge, (E,), in m.
    dist : np.ndarray
        Distance between the two centroids of each edge, (E,), in m.
    """

    area: np.ndarray  # (n,) m2
    z_top: np.ndarray  # (n,) m, ground
    z_bot: np.ndarray  # (n,) m, aquifer bottom
    K: np.ndarray  # (n,) m/s
    Sy: np.ndarray  # (n,) -, zero when the run is steady
    ea: np.ndarray  # (E,) int, first cell of each edge
    eb: np.ndarray  # (E,) int, second cell of each edge
    length: np.ndarray  # (E,) m, edge length
    dist: np.ndarray  # (E,) m, distance between the two centroids

    @property
    def n(self) -> int:
        """Number of cells."""
        return int(self.area.size)


@dataclass(frozen=True)
class Step:
    """Forcing of one steady period or one backward-Euler step.

    Parameters
    ----------
    recharge : np.ndarray
        Recharge of each cell, (n,), in m/s.
    wells : np.ndarray
        Well rate of each cell, (n,), in m3/s, negative when pumping.
    prescribed : np.ndarray
        Fixed head of each cell, (n,), in m, NaN on free cells.
    drain : np.ndarray
        Conductance of the surface drain of each cell, (n,), in m2/s.
    dt : float | None
        Length of the step, in s, None at steady state.
    head_prev : np.ndarray
        Head at the start of the step, (n,), in m.
    radius : float
        Release depth of the regularised seepage, in m.
    open_top : bool, optional
        True when the drain conductance is set by the user, which lifts the upper bound of the PETSc
        closures.
    """

    recharge: np.ndarray  # (n,) m/s
    wells: np.ndarray  # (n,) m3/s, negative when pumping
    prescribed: np.ndarray  # (n,) m, fixed head, NaN on free cells
    drain: np.ndarray  # (n,) m2/s, conductance of the surface drain
    dt: float | None  # s, None at steady state
    head_prev: np.ndarray  # (n,) m, head at the start of the step
    radius: float  # m, release depth of the regularised seepage
    open_top: bool = False  # the drain conductance is set by the user, see the PETSc bounds


@dataclass(frozen=True)
class Assembly:
    """Balance and fluxes of every cell at one head.

    Parameters
    ----------
    solver_residual : np.ndarray
        Balance of each cell, (n,), in m3/s, with h - h_D on fixed-head cells.
    flow_residual : np.ndarray
        Balance of every cell, (n,), in m3/s.
    prescribed_flux : np.ndarray
        Outflow through the fixed-head cells, (n,), in m3/s.
    internal_flux : np.ndarray
        Flux of each edge from cell `ea` to cell `eb`, (E,), in m3/s.
    drain_flux : np.ndarray
        Outflow of the drain, (n,), in m3/s.
    excess_rate : np.ndarray
        Seepage outflow of each cell, (n,), in m/s.
    recharge : np.ndarray
        Recharge of each cell, (n,), in m/s, zero on fixed-head cells.
    wells : np.ndarray
        Well rate of each cell, (n,), in m3/s, zero on fixed-head cells.
    dry_deficit : np.ndarray
        Water a dry cell lacks, (n,), in m/s, zero but under the PETSc bounds.
    """

    solver_residual: np.ndarray  # (n,) m3/s, with h - h_D on fixed-head cells
    flow_residual: np.ndarray  # (n,) m3/s, the balance of every cell
    prescribed_flux: np.ndarray  # (n,) m3/s, outflow through fixed-head cells
    internal_flux: np.ndarray  # (E,) m3/s, from cell ea to cell eb
    drain_flux: np.ndarray  # (n,) m3/s, outflow of the drain
    excess_rate: np.ndarray  # (n,) m/s, seepage outflow
    recharge: np.ndarray  # (n,) m/s, zero on fixed-head cells
    wells: np.ndarray  # (n,) m3/s, zero on fixed-head cells
    dry_deficit: np.ndarray  # (n,) m/s, water a dry cell lacks, zero but under the PETSc bounds


@dataclass(frozen=True)
class SolveResult:
    """Outcome of one nonlinear solve.

    Parameters
    ----------
    head : np.ndarray
        Head of each cell, (n,), in m.
    assembly : Assembly
        Balance and fluxes at this head.
    converged : bool
        True when the solve converged.
    iterations : int
        Number of iterations.
    residual_norm : float
        Maximum norm of the solver residual, in m3/s.
    reason : str
        Why the solve stopped.
    """

    head: np.ndarray  # (n,) m
    assembly: Assembly
    converged: bool
    iterations: int
    residual_norm: float  # max |solver_residual|, m3/s
    reason: str


def mean_assembly(assemblies: list[Assembly], weights: list[float] | None = None) -> Assembly:
    """Time average of the fluxes of the sub-steps of one period.

    Parameters
    ----------
    assemblies : list[Assembly]
        Balance and fluxes of each sub-step of one period.
    weights : list[float] | None, optional
        Weight of each sub-step, such as its length, None for equal weights. Set in
        `solvers.boussinesq.petsc.solve_ts_vi_obstacle_step`.

    Returns
    -------
    Assembly
        Time average of every array of the sub-steps.
    """
    return Assembly(
        **{
            field.name: np.average(
                [getattr(a, field.name) for a in assemblies], axis=0, weights=weights
            )
            for field in dataclasses.fields(Assembly)
        }
    )


# %% storage and fluxes
def fixed_cells(step: Step) -> np.ndarray:
    """True on the fixed-head cells.

    Parameters
    ----------
    step : Step
        Forcing of the step.

    Returns
    -------
    np.ndarray
        True on the fixed-head cells, (n,).
    """
    return np.isfinite(step.prescribed)


def saturated_thickness(mesh: Mesh, head: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Saturated thickness b (m) between bottom and ground, and db/dh (-).

    Parameters
    ----------
    mesh : Mesh
        Cells and edges of the aquifer.
    head : np.ndarray
        Head of each cell, (n,), in m. Set in `solvers.boussinesq.balance.assemble` or
        `solvers.boussinesq.balance.jacobian`.

    Returns
    -------
    b : np.ndarray
        Saturated thickness between the bottom and the ground, (n,), in m.
    db_dh : np.ndarray
        Derivative of `b` with the head, (n,), without unit.
    """
    full = np.maximum(mesh.z_top - mesh.z_bot, 0.0)
    wet = head - mesh.z_bot
    return np.clip(wet, 0.0, full), ((wet > 0.0) & (wet < full)).astype(float)


def storage_volume(mesh: Mesh, head: np.ndarray) -> np.ndarray:
    """Water (m3) a cell stores above its bottom, A S_y max(h - z_bot, 0).

    Parameters
    ----------
    mesh : Mesh
        Cells and edges of the aquifer.
    head : np.ndarray
        Head of each cell, in m, the last axis over the cells.

    Returns
    -------
    np.ndarray
        Water each cell stores above its bottom, A S_y max(h - z_bot, 0), in m3.
    """
    return mesh.area * mesh.Sy * np.maximum(head - mesh.z_bot, 0.0)


def lateral_outflow(
    mesh: Mesh, head: np.ndarray
) -> tuple[np.ndarray, np.ndarray, tuple[np.ndarray, np.ndarray, np.ndarray]]:
    """Net outflow to the neighbours per cell (m3/s), edge fluxes, and their derivatives.

    Parameters
    ----------
    mesh : Mesh
        Cells and edges of the aquifer.
    head : np.ndarray
        Head of each cell, (n,), in m. Set in `solvers.boussinesq.balance.assemble` or
        `solvers.boussinesq.balance.jacobian`.

    Returns
    -------
    outflow : np.ndarray
        Net outflow of each cell to its neighbours, (n,), in m3/s.
    flux : np.ndarray
        Flux of each edge from cell `ea` to cell `eb`, (E,), in m3/s.
    triplets : tuple[np.ndarray, np.ndarray, np.ndarray]
        Derivatives of the outflow with the heads, as (data, rows, cols).
    """
    a, c = mesh.ea, mesh.eb
    b, db = saturated_thickness(mesh, head)
    with np.errstate(divide="ignore"):
        k_edge = np.where(
            (mesh.K[a] > 0.0) & (mesh.K[c] > 0.0), 2.0 / (1.0 / mesh.K[a] + 1.0 / mesh.K[c]), 0.0
        )
    half = 0.5 * k_edge * mesh.length / mesh.dist
    conductance = half * (b[a] + b[c])
    rise = head[c] - head[a]
    flux = -conductance * rise
    outflow = np.bincount(a, weights=flux, minlength=mesh.n) - np.bincount(
        c, weights=flux, minlength=mesh.n
    )
    by_head_a = conductance - half * db[a] * rise
    by_head_c = -conductance - half * db[c] * rise
    triplets = (
        np.concatenate([by_head_a, by_head_c, -by_head_a, -by_head_c]),
        np.concatenate([a, a, c, c]),
        np.concatenate([a, c, a, c]),
    )
    return outflow, flux, triplets


def seepage_share(mesh: Mesh, head: np.ndarray, radius: float) -> tuple[np.ndarray, np.ndarray]:
    """Share exp(-(z_top - h) / r) of the net inflow that seeps out, and its derivative (1/m).

    Parameters
    ----------
    mesh : Mesh
        Cells and edges of the aquifer.
    head : np.ndarray
        Head of each cell, (n,), in m. Set in `solvers.boussinesq.balance.assemble` or
        `solvers.boussinesq.balance.jacobian`.
    radius : float
        Release depth r of the regularised seepage, in m.

    Returns
    -------
    share : np.ndarray
        Share exp(-(z_top - h) / r) of the net inflow that seeps out, (n,).
    derivative : np.ndarray
        Derivative of the share with the head, (n,), in 1/m.
    """
    full = np.maximum(mesh.z_top - mesh.z_bot, 0.0)
    wet = head - mesh.z_bot
    share = np.exp(-(full - np.clip(wet, 0.0, full)) / radius)
    return share, np.where((wet > 0.0) & (wet < full), share / radius, 0.0)


# %% balance and Jacobian
def assemble(mesh: Mesh, step: Step, head: np.ndarray, seepage: bool = True) -> Assembly:
    """Balance of every cell (m3/s) at `head`; `seepage=False` leaves the ground to the caller.

    Parameters
    ----------
    mesh : Mesh
        Cells and edges of the aquifer.
    step : Step
        Forcing of the step.
    head : np.ndarray
        Head of each cell, (n,), in m.
    seepage : bool, optional
        False to leave the ground to the caller.

    Returns
    -------
    Assembly
        Balance and fluxes of every cell at this head.
    """
    head = np.asarray(head, dtype=float)
    fixed = fixed_cells(step)
    imposed = np.where(fixed, step.prescribed, head)
    lateral, edge_flux, _ = lateral_outflow(mesh, imposed)
    recharge = np.where(fixed, 0.0, step.recharge)
    wells = np.where(fixed, 0.0, step.wells)
    excess = np.zeros(mesh.n)
    if seepage:
        share, _ = seepage_share(mesh, imposed, step.radius)
        inflow = recharge + (wells - lateral) / mesh.area
        excess = np.where(fixed, 0.0, share * np.maximum(inflow, 0.0))
    drain = np.where(fixed, 0.0, step.drain * np.maximum(imposed - mesh.z_top, 0.0))
    storage = 0.0
    if step.dt is not None:
        storage = (storage_volume(mesh, imposed) - storage_volume(mesh, step.head_prev)) / step.dt
        storage = np.where(fixed, 0.0, storage)  # a held cell gives what crosses its faces
    balance = storage + lateral + drain + mesh.area * (excess - recharge) - wells
    return Assembly(
        solver_residual=np.where(fixed, head - step.prescribed, balance),
        flow_residual=balance,
        prescribed_flux=np.where(fixed, -balance, 0.0),
        internal_flux=edge_flux,
        drain_flux=drain,
        excess_rate=excess,
        recharge=recharge,
        wells=wells,
        dry_deficit=np.zeros(mesh.n),
    )


def residual(mesh: Mesh, step: Step, head: np.ndarray) -> np.ndarray:
    """The residual the solvers drive to zero (m3/s, m on fixed-head rows).

    Parameters
    ----------
    mesh : Mesh
        Cells and edges of the aquifer.
    step : Step
        Forcing of the step.
    head : np.ndarray
        Head of each cell, (n,), in m.

    Returns
    -------
    np.ndarray
        Residual the solvers drive to zero, (n,), in m3/s, in m on fixed-head rows.
    """
    return assemble(mesh, step, head).solver_residual


def jacobian(
    mesh: Mesh, step: Step, head: np.ndarray, seepage: bool = True
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Analytical Jacobian (m2/s) of `residual` as (data, rows, cols), duplicates to be summed.

    Every cell has a diagonal entry, so a sparse LU finds one on each row. On a kink the
    derivative of the wet side is taken for the drain and of the dry side for the storage.

    Parameters
    ----------
    mesh : Mesh
        Cells and edges of the aquifer.
    step : Step
        Forcing of the step.
    head : np.ndarray
        Head of each cell, (n,), in m.
    seepage : bool, optional
        False to leave the seepage derivative out.

    Returns
    -------
    data : np.ndarray
        Values of the Jacobian, in m2/s, duplicates to be summed.
    rows : np.ndarray
        Row of each value.
    cols : np.ndarray
        Column of each value.
    """
    head = np.asarray(head, dtype=float)
    fixed = fixed_cells(step)
    imposed = np.where(fixed, step.prescribed, head)
    lateral, _, (data, rows, cols) = lateral_outflow(mesh, imposed)
    diagonal = np.where(imposed >= mesh.z_top, step.drain, 0.0)
    if step.dt is not None:
        diagonal += np.where(imposed > mesh.z_bot, mesh.area * mesh.Sy / step.dt, 0.0)
    if seepage:
        share, dshare = seepage_share(mesh, imposed, step.radius)
        inflow = step.recharge + (step.wells - lateral) / mesh.area
        seeping = inflow > 0.0
        diagonal += np.where(seeping, mesh.area * inflow * dshare, 0.0)
        through_inflow = data * np.where(seeping, -share, 0.0)[rows]
        data = np.concatenate([data, through_inflow])
        rows, cols = np.tile(rows, 2), np.tile(cols, 2)
    cells = np.arange(mesh.n)
    data = np.concatenate([data, diagonal])
    rows, cols = np.concatenate([rows, cells]), np.concatenate([cols, cells])
    # A fixed-head row is h - h_D, and no free balance depends on the unknown of such a cell.
    free = ~(fixed[rows] | fixed[cols])
    held = np.flatnonzero(fixed)
    return (
        np.concatenate([data[free], np.ones(held.size)]),
        np.concatenate([rows[free], held]),
        np.concatenate([cols[free], held]),
    )


# %% Newton
def interiorize_initial_guess(mesh: Mesh, head: np.ndarray, gap: float) -> np.ndarray:
    """Move a guess within `gap` (m) of the ground or of the bottom to mid thickness.

    Parameters
    ----------
    mesh : Mesh
        Cells and edges of the aquifer.
    head : np.ndarray
        First guess of the head, (n,), in m.
    gap : float
        Distance to the ground or to the bottom under which a guess is moved, in m, from
        `[solver.newton_solve]`.

    Returns
    -------
    np.ndarray
        Guess with those cells at mid thickness, (n,), in m.
    """
    head = np.asarray(head, dtype=float)
    on_kink = (head >= mesh.z_top - gap) | (head <= mesh.z_bot + gap)
    return np.where(on_kink, 0.5 * (mesh.z_top + mesh.z_bot), head)


def diagonal_shift(diagonal: np.ndarray, relative_residual: float, numbers: NewtonSolve) -> float:
    """Shift (m2/s) for a singular Jacobian, which fades as the residual falls.

    Parameters
    ----------
    diagonal : np.ndarray
        Diagonal of the Jacobian. Set in `solvers.boussinesq.flow._solve_sparse` or
        `solvers.boussinesq.petsc.solve_partition_step.jacobian_of`.
    relative_residual : float
        Residual over the first one, which fades the shift as it falls.
    numbers : NewtonSolve
        Numbers of the Newton solver, from `[solver.newton_solve]`.

    Returns
    -------
    float
        Number to add to the diagonal of a singular Jacobian, in m2/s.
    """
    magnitude = np.abs(diagonal[diagonal != 0.0])
    if magnitude.size == 0:
        return numbers.least_shift
    scale = min(relative_residual, 1.0)
    return max(numbers.least_shift, numbers.shift_share * float(np.median(magnitude)) * scale)


def newton(
    mesh: Mesh,
    step: Step,
    head0: np.ndarray,
    *,
    tol: float,
    max_iterations: int,
    linear_solve,
    numbers: NewtonSolve = NewtonSolve(),
    merit_order: float = np.inf,
    on_iteration=None,
) -> SolveResult:
    """Damped Newton: solve J d = -F, then shorten d until the residual falls.

    Converged when max |F_i| <= `tol` (m3/s). `linear_solve(triplets, rhs, relative_residual)`
    raises `np.linalg.LinAlgError` on a Jacobian it cannot solve. `merit_order` is the order of
    the residual norm the line search must reduce.

    Parameters
    ----------
    mesh : Mesh
        Cells and edges of the aquifer.
    step : Step
        Forcing of the step.
    head0 : np.ndarray
        First guess of the head, (n,), in m.
    tol : float
        Largest absolute residual of a converged solve, in m3/s.
    max_iterations : int
        Most Newton iterations.
    linear_solve : Callable
        Function `(triplets, rhs, relative_residual)` that raises `np.linalg.LinAlgError` on a
        Jacobian it cannot solve.
    numbers : NewtonSolve, optional
        Numbers of the Newton solver, from `[solver.newton_solve]`.
    merit_order : float, optional
        Order of the residual norm the line search must reduce.
    on_iteration : Callable | None, optional
        Function `(iteration, head, residual)` called after each iteration.

    Returns
    -------
    SolveResult
        Last head, converged or not, with the reason it stopped.
    """
    head = np.array(head0, dtype=float)
    asm = assemble(mesh, step, head)
    norm = initial = float(np.abs(asm.solver_residual).max())
    if norm <= tol:
        return SolveResult(head, asm, True, 0, norm, "the initial head already balances")
    reason = "Newton reached max_iterations"
    for iteration in range(1, max_iterations + 1):
        try:
            delta = linear_solve(jacobian(mesh, step, head), -asm.solver_residual, norm / initial)
        except np.linalg.LinAlgError:
            reason = "Newton could not solve its Jacobian"
            break
        merit = np.linalg.norm(asm.solver_residual, merit_order)
        damping = 1.0
        while damping >= numbers.least_damping:
            trial = assemble(mesh, step, head + damping * delta)
            if np.linalg.norm(trial.solver_residual, merit_order) < merit:
                break
            damping *= numbers.damping_cut
        else:
            reason = "Newton line search could not reduce the residual"
            break
        head, asm = head + damping * delta, trial
        norm = float(np.abs(asm.solver_residual).max())
        if on_iteration is not None:
            on_iteration(iteration, head, asm.solver_residual)
        if norm <= tol:
            return SolveResult(head, asm, True, iteration, norm, "Newton converged")
    return SolveResult(head, asm, False, iteration, norm, reason)


def solve_with_continuation(
    solve,
    mesh: Mesh,
    step: Step,
    head0: np.ndarray,
    direct: SolveResult,
    ladder: tuple[float, ...],
) -> SolveResult:
    """Retry a stalled solve from a wide release depth down to the requested one.

    `ladder` holds the multiples of the requested depth. A wide depth rounds the seepage kink. Each solve starts the next, and only the last one,
    at the requested depth, is a solution. `direct` is returned when it does not converge.

    Parameters
    ----------
    solve : Callable
        Function `(mesh, step, guess)` that solves one step and returns a `SolveResult`.
    mesh : Mesh
        Cells and edges of the aquifer.
    step : Step
        Forcing of the step, with the requested release depth.
    head0 : np.ndarray
        First guess of the head, (n,), in m.
    direct : SolveResult
        Result of the solve that stalled. From `solvers.boussinesq.flow._engine_local.dense_newton`
        or `solvers.boussinesq.flow._engine_scipy_sparse.sparse_newton`.
    ladder : tuple[float, ...]
        Multiples of the requested release depth, from `[solver.newton_solve]`.

    Returns
    -------
    SolveResult
        Result at the requested depth when it converges, else `direct`.
    """
    guess = head0
    for factor in ladder:
        result = solve(mesh, dataclasses.replace(step, radius=step.radius * factor), guess)
        if result.converged:
            guess = result.head
    return result if result.converged else direct
