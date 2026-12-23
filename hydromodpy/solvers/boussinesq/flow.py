"""Unconfined flow in one layer of triangles: the 2D Boussinesq (1904) equation.

`balance.py` writes the finite-volume balance of a cell and its Newton solver,
`petsc.py` the PETSc closures. This file turns a `Model` into the arrays of that
balance, marches the stress periods and writes the run. All quantities are SI.

Each steady period is solved on its own. A transient period is cut into `nstp` equal
backward-Euler steps (the step multiplier of the time axis is not read). A `SteadyStart`
first solves the equilibrium of the period-mean forcing. Water above the ground leaves
through a drain of conductance C (m2/s): the one of the Drain boundary, else K A / `seepage_bed`.

`sim.native` holds `mesh`, `forcing`, `head0`, `lengths`, `steady`, `nstp` and `runtime`,
then after `run` the head at time zero `start`, the period `heads` (nper, n), their times
`elapsed` (s: zero and each period end, only zero for a single steady period), and per period
the mean `fluxes`, the last `results` and the nonlinear `iterations`.

Reference: Boussinesq, J. (1904), J. Math. Pures Appl., 10, 5-78.
"""

from __future__ import annotations

import dataclasses
import functools
import importlib.util
import time
from dataclasses import dataclass
from typing import Literal

import numpy as np

from hydromodpy.budget import budget_rows, inflow_outflow, outflow_per_cell, percent_error
from hydromodpy.call import Call, check_stop
from hydromodpy.errors import SolverError
from hydromodpy.events import count, warn
from hydromodpy.grid import geometry
from hydromodpy.grid import locate as locate_point
from hydromodpy.model import Model
from hydromodpy.model.boundaries import Drain, FixedHead, merge_fixed_heads
from hydromodpy.model.column import centre_column
from hydromodpy.model.descent import catchment_cells
from hydromodpy.model.initial import HeadRule, SteadyStart, start_heads, steady_forcing
from hydromodpy.options import Options as OptionsBase
from hydromodpy.options import dev, expert, needs
from hydromodpy.solvers import Sim, StepView, time_limit
from hydromodpy.solvers.boussinesq import petsc
from hydromodpy.solvers.boussinesq.balance import (
    Mesh,
    NewtonSolve,
    SolveResult,
    Step,
    assemble,
    diagonal_shift,
    interiorize_initial_guess,
    jacobian,
    mean_assembly,
    newton,
    residual,
    solve_with_continuation,
    storage_volume,
)
from hydromodpy.solvers.boussinesq.petsc import PetscSolve
from hydromodpy.solvers.transport import Duration
from hydromodpy.time import ends_epoch_s, lengths
from hydromodpy.units import Length

KIND = "flow"
REQUIRES = ()
SUPPORTS = frozenset(
    {
        "west",
        "east",
        "north",
        "south",
        "ocean",
        "drain",
        "drain_bed_thickness",
        "head_rule",
        "start_level",
        "steady_start",
        "recharge",
        "wells",
        "properties",
    }
)
BOUNDARY_TYPES = (FixedHead, Drain)
MESHES = frozenset({"triangle"})
COLUMN = centre_column
MUTABLE = frozenset()
WRITES = (
    "head",
    "water_table_altitude",
    "budget_recharge",
    "budget_drain",
    "budget_well",
    "budget_dry_deficit",
    "budget_constant_head",
    "budget_storage",
    "budget_surface_excess",
    "groundwater_release",
    "budgets",
    "mass_balance",
    "checks",
)
BINARIES = ()

# --- the options ------------------------------------------------------------------------------


class Options(OptionsBase):
    """[solver] with name = "boussinesq": the nonlinear engine and the surface closure."""

    name: Literal["boussinesq"] = "boussinesq"
    ties = (
        needs("vi_retry", "vi_max_substeps", why="the most steps the retry may take"),
        needs("vi_max_substeps", "vi_retry"),
    )

    engine: Literal["auto", "local", "scipy", "scipy_sparse", "petsc"] = expert(
        "auto",
        description='Who solves the equation. "local" and "scipy" hold a full matrix, for a small '
        'mesh, "scipy_sparse" a sparse one, and "petsc" needs petsc4py. "auto" is "local" up to '
        '`dense_cells` cells, then "scipy_sparse".',
    )
    dense_cells: int = expert(
        400,
        ge=1,
        description="Most cells a full matrix is taken for. Above it the dense engines are refused.",
    )
    surface: Literal[
        "auto", "regularized_partition", "complementarity", "vi_obstacle", "ts_vi_obstacle"
    ] = expert(
        "auto",
        description="How the ground stops the water table: the seepage is spread over `release_depth` "
        '("regularized_partition"), or the head is held under the ground (the three others, with '
        'engine = "petsc" only). "auto" is "complementarity" with petsc, else '
        '"regularized_partition".',
    )
    release_depth: Length = expert(
        0.05,
        gt=0,
        description="Depth of the water table over which the seepage of the regularized surface "
        "starts. A smaller one is closer to a sharp seepage face and harder to solve.",
    )
    seepage_bed: Length = expert(
        1.0,
        gt=0,
        description="Thickness b of the bed the water that comes out of the ground crosses, so a cell "
        "of area A drains with K A / b. It serves where [model.drain] gives no conductance.",
    )
    max_iterations: int | None = expert(
        None,
        gt=0,
        unset="`dense_iterations` or `sparse_iterations` of [solver.newton_solve]",
        examples=[100],
        description="Newton iterations a step may take, whatever the engine.",
    )
    tolerance_flux: float = expert(
        1.0e-9,
        gt=0,
        unit="m3/s",
        description="Largest flow left without balance in a cell at the end of a step.",
    )
    tolerance_head: float = expert(
        1.0e-9,
        gt=0,
        description="Relative change of the heads under which the scipy engine stops. The petsc "
        "engine reads it in m, as the margin of a head on its bound.",
    )
    vi_substeps: int = expert(
        1, gt=0, description='Steps each time step is cut in, with surface = "vi_obstacle".'
    )
    vi_retry: bool = expert(
        False,
        description="Double `vi_substeps` until the step converges, up to `vi_max_substeps`, "
        "which must be given.",
    )
    vi_max_substeps: int | None = expert(
        None,
        gt=0,
        unset="no retry",
        examples=[16],
        description="Most steps a time step is cut in by the retry of `vi_retry`.",
    )
    ts_steps: int = expert(
        4, gt=0, description='Steps each time step is cut in, with surface = "ts_vi_obstacle".'
    )
    ts_type: Literal["beuler", "cn", "theta", "bdf"] = expert(
        "beuler",
        description="Scheme in time of PETSc: backward Euler, Crank-Nicolson, theta, or backward "
        "differences.",
    )
    snes_type: Literal["vinewtonrsls", "vinewtonssls"] = expert(
        "vinewtonrsls",
        description="Solver of a step under the bounds of the head: reduced space, or semismooth.",
    )
    newton_solve: NewtonSolve = expert(
        NewtonSolve(), description="How the Newton solver moves, and what it tries when it stalls."
    )
    petsc: PetscSolve = dev(
        PetscSolve(), description="The scales and the margins of the petsc engine."
    )
    time_limit: Duration | None = expert(
        None,
        gt=0,
        unset="the seconds of the call",
        examples=["2 h"],
        description="Longest time one solve may take; never above the seconds of the call.",
    )


@dataclass(frozen=True)
class Forcing:
    """Forcing of every stress period, SI, (nper, n) except `open_top` (nper,).

    Parameters
    ----------
    recharge : np.ndarray
        Recharge of each period and cell, (nper, n), in m/s.
    wells : np.ndarray
        Well rate of each period and cell, (nper, n), in m3/s, negative when pumping.
    prescribed : np.ndarray
        Fixed head of each period and cell, (nper, n), in m, NaN on free cells.
    drain : np.ndarray
        Conductance of the surface drain, (nper, n), in m2/s.
    open_top : np.ndarray
        True for the periods whose drain conductance is set by the user, (nper,).
    """

    recharge: np.ndarray  # m/s
    wells: np.ndarray  # m3/s, negative when pumping
    prescribed: np.ndarray  # m, fixed head, NaN on free cells
    drain: np.ndarray  # m2/s, conductance of the surface drain
    open_top: np.ndarray  # bool, the drain conductance is set by the user


@dataclass(frozen=True)
class Runtime:
    """The nonlinear settings of one run, resolved from `Options`.

    Parameters
    ----------
    engine : str
        Name of the nonlinear engine.
    surface : str
        Name of the surface closure.
    tol : float
        Largest flow left without balance in a cell, in m3/s.
    tol_state : float
        Tolerance on the head, a relative change for the scipy engine, a margin in m for petsc.
    max_iterations : int
        Most Newton iterations of a step.
    radius : float
        Release depth of the regularised seepage, in m.
    options : Options
        Options of the solver, from `[solver]`.
    on_iteration : object, optional
        Function `(iteration, head, residual)` called by the Newton engines, None without one.
    """

    engine: str
    surface: str
    tol: float  # m3/s
    tol_state: float  # m
    max_iterations: int
    radius: float  # m, release depth of the regularised seepage
    options: Options
    on_iteration: object = None  # called (iteration, head, residual) by the Newton engines


def mesh_of(model: Model) -> Mesh:
    """Triangle areas, levels, K, S_y and the interior edges of the Model.

    Parameters
    ----------
    model : Model
        Model of the run, on a triangle mesh.

    Returns
    -------
    Mesh
        Triangle areas, levels, K, S_y and the interior edges.
    """
    geo = geometry(model.grid)
    centres = np.asarray(model.grid.centres, dtype=float)[:, :2]
    inner = geo.edge_cells[:, 1] >= 0
    a, b = geo.edge_cells[inner].astype(np.int64).T
    return Mesh(
        area=np.asarray(geo.areas, dtype=float),
        z_top=np.asarray(model.column.top, dtype=float),
        z_bot=np.asarray(model.column.botm, dtype=float)[0],
        K=np.asarray(model.K, dtype=float)[0],
        Sy=np.zeros(model.grid.n_cells) if model.Sy is None else np.asarray(model.Sy, float)[0],
        ea=a,
        eb=b,
        length=np.asarray(geo.edge_length, dtype=float)[inner],
        dist=np.hypot(*(centres[b] - centres[a]).T),
    )


def prescribed_by_period(model: Model, nper: int, n: int) -> np.ndarray:
    """Fixed head (nper, n) in m, NaN on free cells; `merge_fixed_heads` ranks a shared cell.

    Parameters
    ----------
    model : Model
        Model of the run.
    nper : int
        Number of stress periods. From `TimeAxis.ends`.
    n : int
        Number of cells. From `Mesh.n`.

    Returns
    -------
    np.ndarray
        Fixed head, (nper, n), in m, NaN on free cells.
    """
    out = np.full((nper, n), np.nan)
    rows = tuple(b for b in model.boundaries if isinstance(b, FixedHead))
    merged = merge_fixed_heads(rows, nper)
    if merged is not None:
        out[:, merged.cells] = merged.head
    return out


def well_flux_by_period(model: Model, nper: int, n: int) -> np.ndarray:
    """Net well rate (nper, n) in m3/s, negative when pumping.

    Parameters
    ----------
    model : Model
        Model of the run.
    nper : int
        Number of stress periods. From `TimeAxis.ends`.
    n : int
        Number of cells. From `Mesh.n`.

    Returns
    -------
    np.ndarray
        Net well rate, (nper, n), in m3/s, negative when pumping.

    Raises
    ------
    SolverError
        When a well is not in layer 0 or has not one rate per period.
    """
    out = np.zeros((nper, n))
    for well in model.wells:
        if well.layer != 0:
            raise SolverError(
                f"well '{well.name}' is in layer {well.layer}; boussinesq has layer 0 only",
                code="E407",
            )
        rate = np.asarray(well.rate, dtype=float)
        if rate.size != nper:
            raise SolverError(
                f"well '{well.name}' has {rate.size} rates for {nper} periods; align its series",
                code="E405",
            )
        out[:, well.cell] += rate
    return out


def drain_by_period(
    model: Model, mesh: Mesh, nper: int, bed_m: float
) -> tuple[np.ndarray, np.ndarray]:
    """Drain conductance (nper, n) in m2/s, and per period whether the user set it.

    A cell without a row of the Drain boundary (a free stream cell) drains through K A / b,
    with b the bed thickness of the derived rows, `bed_m` when there is none. The ground is an outlet on every cell of
    this equation, so a drain cannot be kept to some cells: [model.drain] cells is refused.

    Parameters
    ----------
    model : Model
        Model of the run.
    mesh : Mesh
        Cells and edges of the aquifer. From `Sim.native` or `solvers.boussinesq.flow.mesh_of`.
    nper : int
        Number of stress periods. From `TimeAxis.ends`.
    bed_m : float
        Thickness of the bed the seepage crosses where no row tells it, in m, from `[solver]`
        `seepage_bed`.

    Returns
    -------
    conductance : np.ndarray
        Drain conductance, (nper, n), in m2/s.
    open_top : np.ndarray
        True for the periods whose conductance the user set, (nper,).
    """
    k_area = mesh.K * mesh.area
    drain = next((b for b in model.boundaries if isinstance(b, Drain)), None)
    if drain is None:
        return np.tile(k_area / bed_m, (nper, 1)), np.zeros(nper, dtype=bool)
    rows = np.atleast_2d(np.asarray(drain.conductance, dtype=float))
    starts = np.zeros(1) if drain.periods is None else np.asarray(drain.periods)
    conductance = np.tile(k_area / _derived_bed(rows, k_area[drain.cells], bed_m), (nper, 1))
    open_top = np.zeros(nper, dtype=bool)
    for kper in range(nper):
        row = rows[np.searchsorted(starts, kper, side="right") - 1]
        conductance[kper, drain.cells] = row
        open_top[kper] = _set_by_user(row, k_area[drain.cells], bed_m)
    return conductance, open_top


def _derived_bed(rows: np.ndarray, k_area: np.ndarray, bed_m: float) -> float:
    """Bed thickness b (m) of the drain rows that hold K A / b, `bed_m` when none tells it.

    A row that varies between cells is derived: a configured conductance is one value.

    Parameters
    ----------
    rows : np.ndarray
        Drain conductance rows, one value per drain cell, in m2/s. Set in
        `solvers.boussinesq.flow.drain_by_period`.
    k_area : np.ndarray
        K A of the drain cells. Set in `solvers.boussinesq.flow.drain_by_period`.
    bed_m : float
        Bed thickness to return when no row tells it, in m.

    Returns
    -------
    float
        Bed thickness b of the rows that hold K A / b, in m.
    """
    for row in rows:
        if np.unique(row).size > 1:
            beds = k_area[row > 0.0] / row[row > 0.0]
            beds = beds[np.isfinite(beds) & (beds > 0.0)]
            if beds.size:
                return float(np.median(beds))
    return bed_m


def _set_by_user(conductance: np.ndarray, k_area: np.ndarray, bed_m: float) -> bool:
    """True when a drain row is a conductance of [model] drain rather than K A / b.

    The Model keeps C only. A derived row has one bed thickness b = K A / C on every cell,
    a configured one has one C for all cells. Where K A is uniform the two only differ when
    C is not K A / `bed_m`.

    Parameters
    ----------
    conductance : np.ndarray
        Drain conductance of one period on the drain cells, in m2/s. Set in
        `solvers.boussinesq.flow.drain_by_period`.
    k_area : np.ndarray
        K A of the drain cells. Set in `solvers.boussinesq.flow.drain_by_period`.
    bed_m : float
        Bed thickness of the derived rows when no row tells it, in m.

    Returns
    -------
    bool
        True when the row is a conductance of `[model.drain]` rather than K A / b.
    """
    drains = conductance > 0.0  # a filled sink keeps a row with C = 0
    derived = k_area / _derived_bed(conductance[None, :], k_area, bed_m)
    return not np.allclose(conductance[drains], derived[drains], rtol=1.0e-9, atol=0.0)


def forcing_of(model: Model, mesh: Mesh, bed_m: float) -> Forcing:
    """The forcing arrays of every period of the Model.

    Parameters
    ----------
    model : Model
        Model of the run.
    mesh : Mesh
        Cells and edges of the aquifer. From `Sim.native` or `solvers.boussinesq.flow.mesh_of`.
    bed_m : float
        Thickness of the bed the seepage crosses, in m, from `[solver]` `seepage_bed`.

    Returns
    -------
    Forcing
        Forcing arrays of every period.
    """
    nper = int(model.time.ends.size)
    recharge = np.zeros((nper, mesh.n)) if model.recharge is None else model.recharge
    drain, open_top = drain_by_period(model, mesh, nper, bed_m)
    return Forcing(
        recharge=np.asarray(recharge, dtype=float),
        wells=well_flux_by_period(model, nper, mesh.n),
        prescribed=prescribed_by_period(model, nper, mesh.n),
        drain=drain,
        open_top=open_top,
    )


def step_of(
    forcing: Forcing, kper: int, dt: float | None, head_prev: np.ndarray, radius: float
) -> Step:
    """The `Step` of period `kper`; `dt` is None at steady state.

    Parameters
    ----------
    forcing : Forcing
        Forcing arrays of every period. From `Sim.native` or `solvers.boussinesq.flow.forcing_of`.
    kper : int
        Index of the stress period.
    dt : float | None
        Length of the step, in s, None at steady state. Set in `solvers.boussinesq.flow.run`.
    head_prev : np.ndarray
        Head at the start of the step, (n,), in m. From `Sim.native` or set in
        `solvers.boussinesq.flow.run`.
    radius : float
        Release depth of the regularised seepage, in m. From `Sim.native`.

    Returns
    -------
    Step
        Forcing of one step.
    """
    return Step(
        recharge=forcing.recharge[kper],
        wells=forcing.wells[kper],
        prescribed=forcing.prescribed[kper],
        drain=forcing.drain[kper],
        dt=dt,
        head_prev=head_prev,
        radius=radius,
        open_top=bool(forcing.open_top[kper]),
    )


def initial_head(model: Model, mesh: Mesh) -> np.ndarray:
    """Head (m) at time zero from a head rule; a steady start guesses from the ground.

    Parameters
    ----------
    model : Model
        Model of the run, with its initial rule.
    mesh : Mesh
        Cells and edges of the aquifer. From `solvers.boussinesq.flow.mesh_of`.

    Returns
    -------
    np.ndarray
        Head at time zero, (n,), in m.

    Raises
    ------
    SolverError
        When the initial state is neither a head rule nor a steady start.
    """
    start = model.initial
    if isinstance(start, HeadRule | SteadyStart):
        return start_heads(start, mesh.z_top, mesh.z_bot[None, :])[0]
    raise SolverError(
        f"boussinesq cannot start from {type(start).__name__}; write head, depth or steady in [model.initial]",
        code="E407",
    )


# -- solver contract -----------------------------------------------------------------------


def build(model: Model, options: Options, call: Call, upstream=()) -> Sim:
    """Refuse what the equation does not cover, then lay out the arrays of the run.

    Parameters
    ----------
    model : Model
        Model of the run, on a triangle mesh.
    options : Options
        Options of the solver, from `[solver]`.
    call : Call
        Bounds and observers of the run.
    upstream : tuple, optional
        Not read, a flow follows no other solve.

    Returns
    -------
    Sim
        Run with its mesh and forcing arrays in `native`, not solved yet.

    Raises
    ------
    SolverError
        When the equation does not cover a feature or a setting, or a transient run has no S_y.
    """
    del upstream
    n = model.grid.n_cells
    _refuse_unsupported(model, options, n)
    if model.Sy is None and not np.all(model.time.steady):
        raise SolverError("a transient run needs S_y; set [model.Sy]", code="E405")
    mesh = mesh_of(model)
    native = {
        "mesh": mesh,
        "forcing": forcing_of(model, mesh, options.seepage_bed),
        "head0": initial_head(model, mesh),
        "lengths": lengths(model.time),
        "steady": np.asarray(model.time.steady, dtype=bool),
        "nstp": np.asarray(model.time.nstp, dtype=int),
        "runtime": runtime_of(options, engine_name(options, n)),
    }
    return Sim(model=model, options=options, call=call, solver=__name__, native=native)


def run(sim: Sim, on_step=None) -> Sim:
    """March the stress periods: one steady solve, or `nstp` backward-Euler steps.

    Parameters
    ----------
    sim : Sim
        Built run, from `solvers.boussinesq.flow.build`.
    on_step : Callable[[StepView], object] | None, optional
        Function called with the head at each Newton iteration and at the end of each step.

    Returns
    -------
    Sim
        Same Sim with the heads and fluxes of each period in `native`.

    Raises
    ------
    SolverError
        When a step does not converge or the run passes its time limit.
    """
    nat = sim.native
    mesh, forcing, rt = nat["mesh"], nat["forcing"], nat["runtime"]
    engine = NEWTON_ENGINES[rt.engine]
    head = nat["head0"]
    if isinstance(sim.model.initial, SteadyStart):
        head = _steady_start(sim, engine)
    nat["start"] = head

    heads, fluxes, results, iterations = [], [], [], []
    started = time.monotonic()
    limit = time_limit(sim.options, sim.call)
    elapsed = 0.0
    for kper, length in enumerate(nat["lengths"]):
        steady = bool(nat["steady"][kper])
        n_steps = 1 if steady else int(nat["nstp"][kper])
        dt = float(length) / n_steps
        substeps = []
        for _ in range(n_steps):
            check_stop(sim.call)
            count(kper, len(nat["lengths"]), f"{kper} of {len(nat['lengths'])} periods")
            if limit is not None and time.monotonic() - started > limit:
                raise SolverError(
                    f"boussinesq ran over its {limit:g} s limit; raise [solver] time_limit or "
                    "the seconds of the call",
                    code="E402",
                )
            elapsed += dt
            step = step_of(forcing, kper, None if steady else dt, head, rt.radius)
            watched = dataclasses.replace(
                rt, on_iteration=functools.partial(_observe, on_step, elapsed, dt)
            )
            with sim.call.clock.span("steady" if steady else "step"):
                result = engine(mesh, step, head, watched)
            _check(result)
            head = result.head
            substeps.append(result)
            _observe(on_step, elapsed, dt, 0, head, result.assembly.solver_residual)
        heads.append(head)
        fluxes.append(mean_assembly([s.assembly for s in substeps]))
        results.append(result)
        iterations.append(sum(s.iterations for s in substeps))

    nat["heads"] = np.vstack(heads)
    nat["elapsed"] = np.concatenate([[0.0], np.cumsum(nat["lengths"])])
    if len(heads) == 1 and nat["steady"][0]:
        nat["elapsed"] = np.zeros(1)
    nat["fluxes"] = fluxes
    nat["results"] = results
    nat["iterations"] = iterations
    _warn_of_dry_cells(nat)
    return sim


def _warn_of_dry_cells(nat: dict) -> None:
    """Warn when dry cells could not give the water the wells or the neighbours ask of them.

    Parameters
    ----------
    nat : dict
        `native` of a solved Sim. From `Sim.native`.
    """
    lacking = _budget_terms(nat).get("budget_dry_deficit")
    if lacking is None:
        return
    per_period = lacking.sum(axis=1)
    worst = int(np.argmax(per_period))
    cells = int(np.count_nonzero(lacking[worst] > nat["runtime"].tol))
    warn(
        f"{cells} dry cells lack {per_period[worst]:.3g} m3/s in period {worst + 1}: the aquifer "
        "does not give this water, so what the wells really pump is budget_well plus "
        "budget_dry_deficit; lower the pumping there",
    )


def _steady_start(sim: Sim, engine) -> np.ndarray:
    """Equilibrium head (m) of the period-mean forcing of the run.

    Parameters
    ----------
    sim : Sim
        Built run.
    engine : Callable
        Nonlinear engine `(mesh, step, head0, rt)`, from `NEWTON_ENGINES`.

    Returns
    -------
    np.ndarray
        Equilibrium head, (n,), in m.
    """
    mesh, rt = sim.native["mesh"], sim.native["runtime"]
    forcing = forcing_of(steady_forcing(sim.model), mesh, sim.options.seepage_bed)
    step = step_of(forcing, 0, None, mesh.z_top, rt.radius)
    with sim.call.clock.span("steady_start"):
        result = engine(mesh, step, mesh.z_top, rt)
    _check(result)
    return result.head


def _observe(on_step, time: float, dt: float, iteration: int, head, balance) -> None:
    """Show `on_step` a read-only head; iteration 0 is the converged step.

    Parameters
    ----------
    on_step : Callable[[StepView], object] | None
        Function that sees each step, None to do nothing.
    time : float
        Time of the end of the step since the start of the run, in s.
    dt : float
        Length of the step, in s.
    iteration : int
        Newton iteration, 0 for the converged step.
    head : np.ndarray
        Head of each cell, (n,), in m.
    balance : np.ndarray
        Residual of the balance of each cell.
    """
    if on_step is None:
        return
    view = np.asarray(head, dtype=float).reshape(1, -1).view()
    view.setflags(write=False)
    on_step(
        StepView(time=time, dt=dt, iteration=iteration, head=view, residual=balance, native=None)
    )


def _check(result: SolveResult) -> None:
    """Refuse a solve that did not converge.

    Parameters
    ----------
    result : SolveResult
        Result of one nonlinear solve. Set in `solvers.boussinesq.flow._steady_start` or
        `solvers.boussinesq.flow.run`.

    Raises
    ------
    SolverError
        When the solve did not converge.
    """
    if not result.converged:
        raise SolverError(
            f"boussinesq did not converge ({result.reason}, residual "
            f"{result.residual_norm:.3e}); raise max_iterations or change engine",
            code="E401",
        )


def _storage_release(nat: dict) -> np.ndarray:
    """Storage term (nper, n) in m3/s, positive when a cell releases water.

    A steady period has none, and a fixed-head cell neither: its flux is what crosses its faces,
    as in MODFLOW 6.

    Parameters
    ----------
    nat : dict
        `native` of a solved Sim. From `Sim.native`.

    Returns
    -------
    np.ndarray
        Storage term, (nper, n), in m3/s, positive when a cell releases water.
    """
    volume = storage_volume(nat["mesh"], np.vstack([nat["start"], nat["heads"]]))
    release = -np.diff(volume, axis=0) / nat["lengths"][:, None]
    held = np.isfinite(nat["forcing"].prescribed)
    return np.where(held | nat["steady"][:, None], 0.0, release)


def _budget_terms(nat: dict) -> dict[str, np.ndarray]:
    """Budget terms (nper, n) in m3/s, positive into the aquifer.

    Parameters
    ----------
    nat : dict
        `native` of a solved Sim. From `Sim.native`.

    Returns
    -------
    dict[str, np.ndarray]
        Budget terms by name, each (nper, n), in m3/s, positive into the aquifer.
    """
    area = nat["mesh"].area
    flux = {
        name: np.stack([getattr(f, name) for f in nat["fluxes"]])
        for name in (
            "recharge",
            "drain_flux",
            "wells",
            "excess_rate",
            "prescribed_flux",
            "dry_deficit",
        )
    }
    terms = {
        "budget_recharge": flux["recharge"] * area,
        "budget_drain": -flux["drain_flux"],
        "budget_well": flux["wells"],
        "budget_surface_excess": -flux["excess_rate"] * area,
        "budget_constant_head": -flux["prescribed_flux"],
    }
    lacking = flux["dry_deficit"] * area
    if lacking.max() > nat["runtime"].tol:  # under the stop of the solver it is round-off
        terms["budget_dry_deficit"] = lacking
    if not np.all(nat["steady"]):
        terms["budget_storage"] = _storage_release(nat)
    return terms


def read(sim: Sim, store, keep=None) -> None:
    """Write heads, water-table altitude, budget fields, tables, and the final head.

    Parameters
    ----------
    sim : Sim
        Solved run.
    store : store.Store
        Store that receives the results.
    keep : frozenset[str] | None, optional
        Names of the fields to write, None for all.
    """
    nat, time = sim.native, sim.model.time
    heads = nat["heads"]
    stamps = ends_epoch_s(time)[: heads.shape[0]]
    start = int(time.start.astype("datetime64[s]").astype(np.int64))
    starts = np.concatenate([[start], stamps[:-1]]) if stamps.size else np.zeros(0, dtype=np.int64)
    bounds = np.column_stack([starts, stamps]) if stamps.size else np.zeros((0, 2), dtype=np.int64)
    steady = np.asarray(time.steady, dtype=np.int8)[: stamps.size]
    store.write_time(stamps, bounds, steady, dated=time.dated)

    terms = _budget_terms(nat)
    fields = {"head": heads[:, None, :]}
    for name, term in terms.items():
        fields[name] = term if name == "budget_surface_excess" else term[:, None, :]
    fields["water_table_altitude"] = heads
    fields["groundwater_release"] = outflow_per_cell(terms["budget_drain"]) + outflow_per_cell(
        terms["budget_surface_excess"]
    )
    for name, values in fields.items():
        if keep is None or name in keep:
            store.write_field(name, values)
    if hasattr(store, "write_budget_policy"):
        kept_terms = sorted(n for n in terms if keep is None or n in keep)
        store.write_budget_policy("all" if keep is None else "subset", kept_terms)

    _write_tables(nat, terms, catchment_cells(sim.model.descent), store)
    at = str(time.ends[-1].astype("datetime64[s]")) if time.dated else None
    store.write_state("head", heads[-1][None, :], {"at": at}, ("layer", "face"))


def _write_tables(nat: dict, terms: dict, catchment, store) -> None:
    """Budgets per term, water balance per period, checks.

    Parameters
    ----------
    nat : dict
        `native` of a solved Sim. From `Sim.native`.
    terms : dict
        Budget terms by name, each (nper, n), in m3/s. From `solvers.boussinesq.flow._budget_terms`.
    catchment : np.ndarray | None
        Cells of the catchment, from `model.descent.catchment_cells`.
    store : store.Store
        Store that receives the tables.
    """
    import pandas as pd

    nper = nat["heads"].shape[0]
    store.write_table("budgets", budget_rows(terms, catchment))

    # (period, term, cell): every cell of every term counts on its own side.
    exchanges = np.stack([v for name, v in terms.items() if name != "budget_storage"], axis=1)
    total_in, total_out = inflow_outflow(exchanges)
    storage = terms.get("budget_storage", np.zeros((nper, 1)))
    released = np.maximum(storage, 0.0).sum(axis=1)
    stored = np.maximum(-storage, 0.0).sum(axis=1)
    balance = [
        {
            "timestep": t,
            "quantity": "water",
            "total_in": float(total_in[t]),
            "total_out": float(total_out[t]),
            "storage_in": float(released[t]),
            "storage_out": float(stored[t]),
            "percent_error": percent_error(
                float(total_in[t] + released[t]),
                float(total_out[t] + stored[t]),
                float(total_in[t] + released[t] - total_out[t] - stored[t]),
            ),
            "unit": "m3 s-1",
        }
        for t in range(nper)
    ]
    store.write_table("mass_balance", pd.DataFrame(balance))

    checks = [
        ("boussinesq_converged", 1.0, "1"),
        ("boussinesq_nonlinear_iterations", float(sum(r.iterations for r in nat["results"])), "1"),
        ("boussinesq_last_residual_norm_inf", float(nat["results"][-1].residual_norm), "m3 s-1"),
    ]
    table = pd.DataFrame(checks, columns=["name", "value", "unit"]).assign(solver="boussinesq")
    store.write_table("checks", table)


def _discharge(nat: dict) -> np.ndarray:
    """Outflow of the drain and of the seepage face of the domain per period, m3/s.

    Parameters
    ----------
    nat : dict
        `native` of a solved Sim. From `Sim.native`.

    Returns
    -------
    np.ndarray
        Outflow of the drain and of the seepage face of the domain per period, in m3/s.
    """
    area = nat["mesh"].area
    return np.array([f.drain_flux.sum() + (f.excess_rate * area).sum() for f in nat["fluxes"]])


def observe(sim: Sim, requests) -> dict[str, np.ndarray]:
    """Head (m) of a cell or discharge (m3/s) of the domain, per period.

    Parameters
    ----------
    sim : Sim
        Solved run.
    requests : Iterable[Request]
        Head of a cell or discharge of the domain.

    Returns
    -------
    dict[str, np.ndarray]
        Values per period by request `id`, head in m, discharge in m3/s.

    Raises
    ------
    LookupError
        When a request is for another quantity or support.
    """
    out: dict[str, np.ndarray] = {}
    for q in requests:
        if q.name == "head" and q.support == "cell":
            k, i, j = (int(v) for v in q.cell)
            if k != 0 or i != 0:
                raise LookupError(f"boussinesq serves head at (0, 0, cell_id), got {q.cell}")
            series = sim.native["heads"][:, j]
        elif q.name == "discharge" and q.support == "domain":
            series = _discharge(sim.native)
        else:
            raise LookupError(
                "boussinesq serves head on cells and discharge on domain, "
                f"not {q.name!r} on {q.support!r}"
            )
        if q.times == "last":
            series = series[-1:]
        elif q.times != "all":
            series = series[np.asarray(list(q.times), dtype=int)]
        out[q.id] = np.asarray(series, dtype=float)
    return out


def locate(sim: Sim, x: float, y: float) -> tuple[int, int, int] | None:
    """(0, 0, cell) under the point, else the nearest centroid within one cell size.

    Parameters
    ----------
    sim : Sim
        Built run.
    x : float
        Abscissa of the point, in the coordinates of the grid.
    y : float
        Ordinate of the point, in the coordinates of the grid.

    Returns
    -------
    tuple[int, int, int] | None
        (0, 0, cell), None when the point is farther than one cell size from every centroid.
    """
    grid = sim.model.grid
    cell = int(locate_point(grid, [[float(x), float(y)]])[0])
    if cell < 0:
        centres = np.asarray(grid.centres, dtype=float)[:, :2]
        distances = np.hypot(centres[:, 0] - x, centres[:, 1] - y)
        cell = int(np.argmin(distances))
        # a gauge just outside the outline still belongs to the catchment
        if distances[cell] > np.sqrt(np.max(grid.area)):
            return None
    return (0, 0, cell)


def top_active_layer(sim: Sim, row: int, col: int) -> int:
    """The model has one layer.

    Parameters
    ----------
    sim : Sim
        Not read.
    row : int
        Not read.
    col : int
        Not read.

    Returns
    -------
    int
        Always 0.
    """
    del sim, row, col
    return 0


# -- nonlinear engines ---------------------------------------------------------------------


def _dense_matrix(triplets: tuple, n: int) -> np.ndarray:
    """Dense (n, n) Jacobian from COO triplets.

    Parameters
    ----------
    triplets : tuple
        Values, rows and columns of a sparse matrix, duplicates summed.
    n : int
        Number of rows and of columns.

    Returns
    -------
    np.ndarray
        Dense (n, n) matrix.
    """
    data, rows, cols = triplets
    matrix = np.zeros((n, n))
    np.add.at(matrix, (rows, cols), data)
    return matrix


def _solve_dense(triplets: tuple, rhs: np.ndarray, relative_residual: float) -> np.ndarray:
    """LU solve of the dense Jacobian.

    Parameters
    ----------
    triplets : tuple
        Jacobian as (data, rows, cols).
    rhs : np.ndarray
        Right-hand side, (n,).
    relative_residual : float
        Not read.

    Returns
    -------
    np.ndarray
        Solution of the system, (n,).
    """
    del relative_residual
    return np.linalg.solve(_dense_matrix(triplets, rhs.size), rhs)


def _solve_sparse(
    triplets: tuple, rhs: np.ndarray, relative_residual: float, numbers: NewtonSolve
) -> np.ndarray:
    """Sparse LU solve, with a fading diagonal shift when the Jacobian is singular.

    Parameters
    ----------
    triplets : tuple
        Jacobian as (data, rows, cols).
    rhs : np.ndarray
        Right-hand side, (n,).
    relative_residual : float
        Residual over the first one, which scales the diagonal shift.
    numbers : NewtonSolve
        Numbers of the Newton solver, from `[solver.newton_solve]`.

    Returns
    -------
    np.ndarray
        Solution of the system, (n,).

    Raises
    ------
    LinAlgError
        When the matrix stays singular after all shifts.
    """
    from scipy import sparse
    from scipy.sparse import linalg

    data, rows, cols = triplets
    matrix = sparse.csc_matrix((data, (rows, cols)), shape=(rhs.size, rhs.size))
    shift = 0.0
    for _ in range(numbers.shift_tries + 1):
        shifted = matrix + shift * sparse.eye(rhs.size, format="csc") if shift else matrix
        try:
            delta = np.asarray(linalg.spsolve(shifted, rhs)).reshape(-1)
        except RuntimeError:  # SuperLU on an exactly singular factor
            delta = np.full(rhs.size, np.nan)
        if np.all(np.isfinite(delta)):
            return delta
        if shift:
            shift *= numbers.shift_growth
        else:
            shift = diagonal_shift(matrix.diagonal(), relative_residual, numbers)
    raise np.linalg.LinAlgError("singular sparse Jacobian")


def _engine_local(mesh: Mesh, step: Step, head0: np.ndarray, rt: Runtime) -> SolveResult:
    """Dense Newton, then Powell's hybrid method, then a continuation on the release depth.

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
        Result of the first method that converges, else of the dense Newton.
    """
    numbers = rt.options.newton_solve

    def dense_newton(mesh: Mesh, step: Step, guess: np.ndarray) -> SolveResult:
        """Solve one step with the dense Newton.

        Parameters
        ----------
        mesh : Mesh
            Cells and edges of the aquifer.
        step : Step
            Forcing of the step.
        guess : np.ndarray
            First guess of the head, (n,), in m.

        Returns
        -------
        SolveResult
            Result of the solve.
        """
        return newton(
            mesh,
            step,
            guess,
            tol=rt.tol,
            max_iterations=rt.max_iterations,
            linear_solve=_solve_dense,
            numbers=numbers,
            on_iteration=rt.on_iteration,
        )

    direct = dense_newton(mesh, step, head0)
    if direct.converged:
        return direct
    # The seepage face kinks the residual: a trust region crosses where backtracking stalls.
    hybrid = _engine_scipy(mesh, step, direct.head, rt)
    if hybrid.converged:
        return hybrid
    return solve_with_continuation(dense_newton, mesh, step, head0, direct, numbers.release_ladder)


def _engine_scipy(mesh: Mesh, step: Step, head0: np.ndarray, rt: Runtime) -> SolveResult:
    """Powell's hybrid trust region (`scipy.optimize.root`) with the analytical Jacobian.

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
        Result, converged when scipy succeeds and the residual is within the tolerance.
    """
    from scipy import optimize

    found = optimize.root(
        lambda h: residual(mesh, step, h),
        head0,
        jac=lambda h: _dense_matrix(jacobian(mesh, step, h), mesh.n),
        method="hybr",
        options={
            "xtol": rt.tol_state,
            "maxfev": rt.options.newton_solve.hybrid_evaluations * rt.max_iterations * mesh.n,
        },
    )
    asm = assemble(mesh, step, found.x)
    norm = float(np.abs(asm.solver_residual).max())
    text = " ".join(found.message.split())
    return SolveResult(found.x, asm, found.success and norm <= rt.tol, int(found.nfev), norm, text)


def _engine_scipy_sparse(mesh: Mesh, step: Step, head0: np.ndarray, rt: Runtime) -> SolveResult:
    """Sparse Newton with a continuation on the release depth.

    The line search reduces the Euclidean norm: on a large mesh the worst cell moves last,
    and the maximum norm would refuse good steps.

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
        Result of the sparse Newton, else of the continuation.
    """
    numbers = rt.options.newton_solve

    def sparse_newton(mesh: Mesh, step: Step, guess: np.ndarray) -> SolveResult:
        """Solve one step with the sparse Newton.

        Parameters
        ----------
        mesh : Mesh
            Cells and edges of the aquifer.
        step : Step
            Forcing of the step.
        guess : np.ndarray
            First guess of the head, (n,), in m.

        Returns
        -------
        SolveResult
            Result of the solve.
        """
        return newton(
            mesh,
            step,
            guess,
            tol=rt.tol,
            max_iterations=rt.max_iterations,
            linear_solve=functools.partial(_solve_sparse, numbers=numbers),
            numbers=numbers,
            merit_order=2,
            on_iteration=rt.on_iteration,
        )

    # No trust region backs this engine, so a steady solve never starts on a kink.
    guess = head0
    if step.dt is None:
        guess = interiorize_initial_guess(mesh, head0, numbers.kink_gap)
    direct = sparse_newton(mesh, step, guess)
    if direct.converged:
        return direct
    return solve_with_continuation(sparse_newton, mesh, step, guess, direct, numbers.release_ladder)


# -- what the options choose, and the refusals ----------------------------------------------


def engine_name(options: Options, n: int) -> str:
    """The engine of a mesh of `n` cells.

    Parameters
    ----------
    options : Options
        Options of the solver, from `[solver]`.
    n : int
        Number of cells. From `Grid.n_cells`.

    Returns
    -------
    str
        Name of the engine, `auto` resolved.
    """
    if options.engine != "auto":
        return options.engine
    return "local" if n <= options.dense_cells else "scipy_sparse"


def surface_name(options: Options, engine: str) -> str:
    """The surface closure of an engine.

    Parameters
    ----------
    options : Options
        Options of the solver, from `[solver]`.
    engine : str
        Name of the engine. From `solvers.boussinesq.flow.engine_name`.

    Returns
    -------
    str
        Name of the closure, `auto` resolved.
    """
    if options.surface != "auto":
        return options.surface
    return "complementarity" if engine == "petsc" else "regularized_partition"


def runtime_of(options: Options, engine: str) -> Runtime:
    """The settings of one run, engine defaults filled in.

    Parameters
    ----------
    options : Options
        Options of the solver, from `[solver]`.
    engine : str
        Name of the engine. From `solvers.boussinesq.flow.engine_name`.

    Returns
    -------
    Runtime
        Settings of the run.
    """
    numbers = options.newton_solve
    sparse = engine in ("scipy_sparse", "petsc")
    iterations = numbers.sparse_iterations if sparse else numbers.dense_iterations
    return Runtime(
        engine=engine,
        surface=surface_name(options, engine),
        tol=options.tolerance_flux,
        tol_state=options.tolerance_head,
        max_iterations=options.max_iterations or iterations,
        radius=options.release_depth,
        options=options,
    )


def _refuse_unsupported(model: Model, options: Options, n: int) -> None:
    """Refuse the features and settings this solver cannot honour.

    Parameters
    ----------
    model : Model
        Model of the run.
    options : Options
        Options of the solver, from `[solver]`.
    n : int
        Number of cells. From `Grid.n_cells`.

    Raises
    ------
    SolverError
        When a setting or a feature is not supported (E407), or K is missing (E405).
    """
    engine = engine_name(options, n)
    surface = surface_name(options, engine)
    refusals = (
        (
            options.engine == "petsc" and importlib.util.find_spec("petsc4py") is None,
            "engine='petsc' needs petsc4py; run under hmp_petsc or choose another engine",
        ),
        (
            engine != "petsc" and surface != "regularized_partition",
            f"surface='{surface}' needs engine='petsc'",
        ),
        (
            model.column.botm.shape[0] != 1,
            "boussinesq has one layer; give [model] layers = 1 or use MODFLOW",
        ),
        (
            bool(np.any(np.asarray(model.time.tsmult) != 1.0)),
            "boussinesq takes equal steps; give every period a tsmult of 1",
        ),
        (
            engine in ("local", "scipy") and n > options.dense_cells,
            f"engine='{engine}' is dense, at most {options.dense_cells} cells (dense_cells) and the mesh "
            f"has {n}; use 'auto' or 'scipy_sparse'",
        ),
    )
    for refused, message in refusals:
        if refused:
            raise SolverError(message, code="E407")
    if model.K is None or not np.all(np.isfinite(model.K)):
        raise SolverError("boussinesq needs K on every cell; set [model.K]", code="E405")


NEWTON_ENGINES = {
    "local": _engine_local,
    "scipy": _engine_scipy,
    "scipy_sparse": _engine_scipy_sparse,
    "petsc": petsc.solve_step,
}
