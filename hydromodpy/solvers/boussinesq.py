"""Boussinesq flow on a triangle mesh: one head unknown per cell, solved in process.

The equation per cell i, in SI units (m, s, m3/s, m/s):

    Sy dV(h)/dt + sum_e Q_e(h) + drain(h) + A q_ex(h) - A rch - wells = 0

with V = A Sy max(h - z_bottom, 0), Q_e = -tau (h_b - h_a) the flux of interior edge e
(harmonic K, arithmetic saturated thickness, tau = K_harm 0.5 (b_a + b_b) L / d), the
one-way drain C max(h - z_top, 0), and the regularized partition release
q_ex = exp(-depth / r) max(lateral inflow + recharge + wells, 0) / A at the land surface.
Dirichlet cells (the sides, the stream and the ocean of [flow.bc]) carry an identity row;
their exchange is exported as the constant-head budget term. Time is backward Euler, one
step per sub-period of a stress period, equal steps (tsmult 1), and a steady period is
one steady solve. The nonlinear solve is the damped Newton of `_boussinesq_jacobian`,
run by one engine of `NEWTON_ENGINES` at the end of this file: `local` and `scipy` build a dense
matrix and run on at most `DENSE_ENGINE_MAX_CELLS` cells, `scipy_sparse` above, and `petsc`
runs `_boussinesq_petsc.solve_step` in the `hmp_petsc` environment.

`sim.native` is a dict: `mesh` (the Mesh of the solver), `forcing` (recharge, wells,
prescribed heads and drain conductance per period), `head0`, `lengths`, `steady`, `nstp`,
then after the run `history` (head per period plus the initial one), `elapsed`, `fluxes`
(one Assembly per period) and `results` (one SolveResult per period).
"""

from __future__ import annotations

import importlib.util
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from hydromodpy.budget import inflow_outflow, outflow_per_cell, percent_error
from hydromodpy.call import Call, check_stop
from hydromodpy.errors import SolverError
from hydromodpy.grid import geometry
from hydromodpy.grid import locate as locate_point
from hydromodpy.model import Model
from hydromodpy.model.boundaries import Drain, FixedHead
from hydromodpy.model.column import centre_column
from hydromodpy.model.initial import HeadRule, SteadyStart, start_heads
from hydromodpy.solvers import Sim, StepView, _boussinesq_petsc
from hydromodpy.solvers._boussinesq_jacobian import (
    Mesh,
    SolveResult,
    Step,
    assemble,
    base_jacobian,
    color_columns_by_row_overlap,
    colored_fd_saturation_triplets,
    coupling_rows_by_column,
    dense_fd_jacobian,
    drop_prescribed_rows,
    interiorize_initial_guess,
    jacobian,
    jacobian_shift,
    newton,
    residual,
    solve_with_continuation,
)
from hydromodpy.time import ends_epoch_s, lengths

KIND = "flow"
REQUIRES = ()
SUPPORTS = frozenset(
    {
        "west_side",
        "east_side",
        "north_side",
        "south_side",
        "stream",
        "ocean",
        "drainage",
        "drain_bed_thickness_m",
        "head_rule",
        "steady_start",
        "recharge",
        "wells",
        "properties",
    }
)
MESHES = frozenset({"triangle"})
COLUMN = centre_column  # one layer, both surfaces sampled at the cell centres, as in the v2
MUTABLE = frozenset()
WRITES = (
    "head",
    "recharge",
    "drain",
    "well",
    "constant_head",
    "storage",
    "surface_excess",
    "watertable_elevation",
    "watertable_depth",
    "release_flux",
    "budgets",
    "mass_balance",
    "metrics",
)

DENSE_ENGINE_MAX_CELLS = 400
"""The dense engines build an n x n Jacobian; above this many cells they are refused."""

STATION = "catchment"
"""The station the discharge and well-pumping series are written at."""


class Options(BaseModel):
    """[solver.boussinesq] how the Boussinesq solve runs, every key of the v2."""

    model_config = ConfigDict(extra="forbid")

    backend: Literal["auto", "local", "scipy", "scipy_sparse", "petsc"] = Field(
        "auto",
        description="Engine of the nonlinear solve: 'local' and 'scipy' build a dense matrix "
        "and run on at most 400 cells, 'scipy_sparse' has no limit, 'petsc' needs hmp_petsc, "
        "'auto' runs 'local' up to 400 cells and 'scipy_sparse' above.",
    )
    surface_interaction_model: Literal[
        "auto", "regularized_partition", "complementarity", "vi_obstacle", "ts_vi_obstacle"
    ] = Field(
        "auto",
        description="Surface closure: 'regularized_partition' on every engine but petsc "
        "('auto' resolves to it), the PETSc ones only on the petsc engine.",
    )
    partition_release_depth_m: float = Field(
        0.05, gt=0, description="Depth scale of the regularized partition, in m."
    )
    max_iterations: int | None = Field(
        None, gt=0, description="Override of the Newton iteration budget."
    )
    tol_residual_inf: float | None = Field(
        None, gt=0, description="Override of the inf-norm residual tolerance, m3/s."
    )
    tol_state_update_inf: float | None = Field(
        None, gt=0, description="Override of the inf-norm state-update tolerance, m."
    )
    vi_substeps_per_period: int = Field(1, gt=0, description="PETSc VI substeps per period.")
    vi_substep_on_failure: bool = False
    vi_max_adaptive_substeps: int | None = Field(None, gt=0)
    ts_vi_steps_per_period: int = Field(4, gt=0, description="PETSc TS VI steps per period.")
    ts_vi_adapt: bool = False
    ts_vi_dt_min_fraction: float = Field(1.0 / 64.0, gt=0)
    ts_vi_dt_max_fraction: float = Field(1.0 / 4.0, gt=0)
    ts_vi_type: str = "beuler"
    ts_vi_snes_type: str = "vinewtonrsls"
    exchange_mesh: Path | None = Field(
        None, description="A mesh bundle to read the cells from; not read in this version."
    )
    wall_clock_limit_s: float | None = Field(
        None, gt=0, description="Calibration wall-clock budget, s."
    )


@dataclass(frozen=True)
class Runtime:
    """The resolved nonlinear settings of one run."""

    engine: str
    tol: float
    tol_state: float
    max_iterations: int
    min_damping: float
    petsc: _boussinesq_petsc.PetscSettings | None = None
    """The PETSc settings, set when the engine is "petsc"; see `_boussinesq_petsc`."""


def mesh_of(model: Model) -> Mesh:
    """The solver arrays of the Model: areas, centres, column, K, Sy and the edge table."""
    grid = model.grid
    geo = geometry(grid)
    col = model.column
    n = grid.n_cells
    k = np.asarray(model.K, dtype=float)
    sy = np.asarray(model.Sy, dtype=float) if model.Sy is not None else np.zeros((1, n))
    centres = np.asarray(grid.centres, dtype=float)[:, :2]
    ea = geo.edge_cells[:, 0].astype(np.int64)
    eb = geo.edge_cells[:, 1].astype(np.int64)
    inner = eb >= 0
    mid = geo.edge_midpoint
    dist_mid_a = np.hypot(mid[:, 0] - centres[ea, 0], mid[:, 1] - centres[ea, 1])
    dist_mid_b = np.where(
        inner, np.hypot(mid[:, 0] - centres[eb, 0], mid[:, 1] - centres[eb, 1]), np.nan
    )
    dist = np.where(
        inner,
        np.hypot(centres[eb, 0] - centres[ea, 0], centres[eb, 1] - centres[ea, 1]),
        dist_mid_a,
    )
    bed = _drain_bed(model, np.asarray(k[0], dtype=float), np.asarray(geo.areas, dtype=float))
    return Mesh(
        area=np.asarray(geo.areas, dtype=float),
        centres=centres,
        z_top=np.asarray(col.top, dtype=float),
        z_bot=np.asarray(col.botm, dtype=float)[0],
        K=np.asarray(k[0], dtype=float),
        Sy=np.asarray(sy[0], dtype=float),
        ea=ea,
        eb=eb,
        length=np.asarray(geo.edge_length, dtype=float),
        dist=dist,
        dist_mid_a=dist_mid_a,
        dist_mid_b=dist_mid_b,
        bed=bed,
    )


def _drain_bed(model: Model, K: np.ndarray, area: np.ndarray) -> float:
    """The bed thickness a derived drain conductance crosses, recovered from the Drain rows."""
    for b in model.boundaries:
        if isinstance(b, Drain) and np.asarray(b.conductance).ndim == 1:
            row = np.asarray(b.conductance, dtype=float)
            if np.all(row == row[0]) or row.size == 0:
                continue
            with np.errstate(divide="ignore", invalid="ignore"):
                beds = K[b.cells] * area[b.cells] / row[b.cells > 0]
            beds = beds[np.isfinite(beds) & (beds > 0)]
            if beds.size:
                return float(np.median(beds))
    return 1.0


def prescribed_by_period(model: Model, nper: int, n: int) -> list[np.ndarray]:
    """The Dirichlet head of each cell per period, NaN on free cells, in the v2 merge order."""
    heads = [b for b in model.boundaries if isinstance(b, FixedHead)]
    out = []
    for kper in range(nper):
        values = np.full(n, np.nan)
        for b in heads:
            for i, cell in enumerate(np.asarray(b.cells, dtype=int)):
                value = float(np.asarray(b.head, dtype=float)[kper, i])
                previous = values[cell]
                if np.isfinite(previous) and not np.isclose(previous, value, rtol=0.0, atol=1e-12):
                    raise SolverError(
                        f"flow.bc.{b.name} overlaps another prescribed-head boundary on cell "
                        f"{cell} with conflicting values ({previous} vs {value})",
                        code="E405",
                    )
                values[cell] = value
        out.append(values)
    return out


def well_flux_by_period(model: Model, nper: int, n: int) -> np.ndarray:
    """The well flux of each cell per period, m3/s, negative pumps, summed per cell."""
    out = np.zeros((nper, n), dtype=float)
    for well in model.wells:
        if int(well.layer) != 0:
            raise SolverError(
                f"Well '{well.name}' targets layer={int(well.layer)} but the boussinesq "
                "backend is 2D and supports only layer 0",
                code="E407",
            )
        rate = np.asarray(well.rate, dtype=float)
        if rate.size != nper:
            raise SolverError(
                f"Well '{well.name}' has {rate.size} rates for {nper} periods", code="E405"
            )
        out[:, int(well.cell)] += rate
    return out


def drain_by_period(model: Model, mesh: Mesh, nper: int) -> list[np.ndarray]:
    """The drain conductance of each cell per period, m2/s, the ocean cells muted.

    A configured conductance applies to every cell but the ocean; a value <= 0 leaves
    each cell its derived conductance K A / bed, as in the v2, where a drain acts at the
    top of every free cell even when [flow.bc.drainage] is disabled.
    """
    n = mesh.n
    derived = mesh.K * mesh.area / float(mesh.bed)
    drains = [b for b in model.boundaries if isinstance(b, Drain)]
    ocean = np.zeros(n, dtype=bool)
    for b in model.boundaries:
        if isinstance(b, FixedHead) and b.name == "ocean":
            ocean[np.asarray(b.cells, dtype=int)] = True
    out = []
    for kper in range(nper):
        if not drains:
            conductance = derived.copy()
        else:
            d = drains[0]
            row = np.asarray(d.conductance, dtype=float)
            if row.ndim == 2:
                periods = np.asarray(d.periods, dtype=int)
                row = row[
                    min(int(np.searchsorted(periods, kper, side="right") - 1), row.shape[0] - 1)
                ]
            if row.size == n and np.all(row == row[0]):
                conductance = np.full(n, float(row[0]))
            else:
                conductance = derived.copy()
                conductance[np.asarray(d.cells, dtype=int)] = row
        conductance[ocean] = 0.0
        out.append(conductance)
    return out


def initial_head(model: Model, mesh: Mesh) -> np.ndarray:
    """The start head of the run, from the head rule; a steady start begins at the top."""
    ic = model.initial
    if isinstance(ic, HeadRule | SteadyStart):
        return start_heads(ic, mesh.z_top, mesh.z_bot[None, :])[0]
    raise SolverError(
        f"boussinesq starts from a head rule or a steady start, not from a "
        f"{type(ic).__name__}: this version reads no restart",
        code="E407",
    )


def _refuse_unsupported(model: Model, options: Options, n: int) -> None:
    """The refusals of the v2 adapter: what this slice of the solver does not build."""
    if options.backend == "petsc" and importlib.util.find_spec("petsc4py") is None:
        raise SolverError(
            "solver.boussinesq.backend = 'petsc' needs the PETSc engines, which run under "
            "hmp_petsc; this build has no petsc4py and runs " + ", ".join(sorted(NEWTON_ENGINES)),
            code="E407",
        )
    surface = str(options.surface_interaction_model or "auto").strip().lower() or "auto"
    if engine_name(options, n) != "petsc" and surface not in ("auto", "regularized_partition"):
        raise SolverError(
            f"solver.boussinesq.surface_interaction_model = "
            f"{options.surface_interaction_model!r} runs only on the petsc engine "
            f"(hmp_petsc); this run uses '{engine_name(options, n)}', which takes 'auto' "
            "or 'regularized_partition'",
            code="E407",
        )
    if options.exchange_mesh is not None:
        raise SolverError(
            "solver.boussinesq.exchange_mesh is not read in this version: build the Model "
            "on the mesh of the project, or in Python",
            code="E407",
        )
    if model.column.botm.shape[0] != 1:
        raise SolverError(
            "solver.backend = 'boussinesq' solves one layer over the whole aquifer, and the "
            f"column builds {model.column.botm.shape[0]} layer(s), which it would ignore. "
            "Remove [domain.layers], or run a flow solver that lists 'layers' in its supports",
            code="E407",
        )
    if model.K is None or not np.all(np.isfinite(model.K)):
        raise SolverError("boussinesq reads K on every cell, set [flow.param.K]", code="E405")
    if model.lakes:
        raise SolverError(
            "boussinesq has no lake package: the run declares lakes, which only a solver "
            "honoring the lake boundary can build. Drop [flow.sinks_sources.lakes], or run "
            "a flow solver that lists 'lake' in its supports",
            code="E407",
        )
    if model.transfers:
        raise SolverError(
            "boussinesq routes no transfer: the run declares transfers, which it would "
            "ignore. Drop the movers, or run a flow solver that honors them",
            code="E407",
        )
    if model.barriers:
        raise SolverError(
            "boussinesq reads no flow barrier: the run declares barriers, which it would "
            "ignore. Drop [flow.sinks_sources.flow_barriers], or run a MODFLOW solver",
            code="E407",
        )
    engine = engine_name(options, n)
    if engine in ("local", "scipy") and n > DENSE_ENGINE_MAX_CELLS:
        raise SolverError(
            f"solver.boussinesq.backend = '{options.backend}' builds a dense Jacobian by "
            f"design and runs on at most {DENSE_ENGINE_MAX_CELLS} cells; this mesh has {n}. "
            "Remove the key, or set it to 'auto', to run 'scipy_sparse' on this mesh",
            code="E407",
        )


def engine_name(options: Options, n: int) -> str:
    """The engine that runs: 'auto' is 'local' up to DENSE_ENGINE_MAX_CELLS, else sparse."""
    name = str(options.backend or "auto").strip().lower() or "auto"
    if name == "auto":
        return "local" if n <= DENSE_ENGINE_MAX_CELLS else "scipy_sparse"
    if name not in NEWTON_ENGINES:
        raise SolverError(
            f"solver.boussinesq.backend = {options.backend!r} is not an engine of this "
            f"build, which runs {sorted(NEWTON_ENGINES)}",
            code="E407",
        )
    return name


def runtime_of(options: Options, engine: str) -> Runtime:
    """The nonlinear settings of the run, the v2 defaults with the overrides applied."""
    max_iterations = 60 if engine == "scipy_sparse" else 20
    if options.max_iterations is not None:
        max_iterations = int(options.max_iterations)
    petsc = (
        _boussinesq_petsc.PetscSettings.from_options(options, engine) if engine == "petsc" else None
    )
    return Runtime(
        engine=engine,
        tol=float(options.tol_residual_inf or 1.0e-9),
        tol_state=float(options.tol_state_update_inf or 1.0e-9),
        max_iterations=max_iterations,
        min_damping=1.0e-4,
        petsc=petsc,
    )


def build(model: Model, options: Options, call: Call, upstream=()) -> Sim:
    """Build the solver arrays, the per-period forcing and the initial head, nothing solved."""
    del upstream
    n = model.grid.n_cells
    _refuse_unsupported(model, options, n)
    transient = not bool(np.all(np.asarray(model.time.steady, dtype=bool)))
    if transient and model.Sy is None:
        raise SolverError(
            "boussinesq solves a transient run with Sy on every cell, set [flow.param.Sy]",
            code="E405",
        )
    mesh = mesh_of(model)
    time = model.time
    nper = int(time.ends.size)
    forcing = {
        "recharge": (
            np.asarray(model.recharge, dtype=float)
            if model.recharge is not None
            else np.zeros((nper, n))
        ),
        "wells": well_flux_by_period(model, nper, n),
        "prescribed": prescribed_by_period(model, nper, n),
        "drain": drain_by_period(model, mesh, nper),
    }
    native = {
        "mesh": mesh,
        "forcing": forcing,
        "head0": initial_head(model, mesh),
        "lengths": lengths(time),
        "steady": np.asarray(time.steady, dtype=bool),
        "nstp": np.asarray(time.nstp, dtype=int),
        "engine": engine_name(options, n),
        "runtime": runtime_of(options, engine_name(options, n)),
        "radius": float(options.partition_release_depth_m),
    }
    return Sim(model=model, options=options, call=call, solver=__name__, native=native)


def _step_of(native: dict, kper: int, dt: float | None, head_prev: np.ndarray) -> Step:
    """The Step of one period (dt None) or one backward-Euler step of it."""
    forcing = native["forcing"]
    return Step(
        recharge=np.asarray(forcing["recharge"][kper], dtype=float),
        wells=np.asarray(forcing["wells"][kper], dtype=float),
        prescribed=np.asarray(forcing["prescribed"][kper], dtype=float),
        drain=np.asarray(forcing["drain"][kper], dtype=float),
        dt=dt,
        head_prev=np.asarray(head_prev, dtype=float),
        radius=float(native["radius"]),
    )


def _observe(on_step, time_end: float, dt: float, iteration: int, head, res) -> None:
    """One StepView: the head as a read-only (1, n) view, the residual when there is one."""
    if on_step is None:
        return
    view = np.asarray(head, dtype=float).reshape(1, -1).view()
    view.setflags(write=False)
    on_step(
        StepView(
            time=float(time_end),
            dt=float(dt),
            iteration=int(iteration),
            head=view,
            residual=None if res is None else np.asarray(res, dtype=float),
            native=None,
        )
    )


def run(sim: Sim, on_step=None) -> Sim:
    """Solve every period, steady ones as one steady balance, transient ones step by step."""
    nat = sim.native
    mesh: Mesh = nat["mesh"]
    rt: Runtime = nat["runtime"]
    engine = NEWTON_ENGINES[rt.engine]
    call = sim.call
    lengths = np.asarray(nat["lengths"], dtype=float)
    steady = np.asarray(nat["steady"], dtype=bool)
    nstp = np.asarray(nat["nstp"], dtype=int)
    nper = lengths.size

    head = np.asarray(nat["head0"], dtype=float)
    if isinstance(sim.model.initial, SteadyStart):
        head = _steady_start(sim, nat, mesh, rt, engine, head)

    transient = not bool(np.all(steady))
    history = [head.copy()]
    elapsed = [0.0]
    fluxes: list = []
    results: list[SolveResult] = []
    iterations: list[int] = []
    if not transient:
        step = _step_of(nat, 0, None, head)
        guess = interiorize_initial_guess(mesh, head) if rt.engine == "scipy_sparse" else head
        with call.clock.span("steady"):
            result = engine(mesh, step, guess, rt, None)
        _check(result)
        _observe(
            on_step,
            float(lengths[0]),
            float(lengths[0]),
            0,
            result.head,
            result.assembly.solver_residual,
        )
        # a steady history holds its solved state only, and its snapshot sits at 0 s
        history = [result.head.copy()]
        elapsed = [0.0]
        fluxes.append(result.assembly)
        results.append(result)
        iterations.append(int(result.iterations))
    else:
        for kper in range(nper):
            check_stop(call)
            period_end = elapsed[-1] + float(lengths[kper])
            if steady[kper]:
                step = _step_of(nat, kper, None, head)
                guess = (
                    interiorize_initial_guess(mesh, head) if rt.engine == "scipy_sparse" else head
                )
                with call.clock.span("period"):
                    result = engine(mesh, step, guess, rt, None)
                _check(result)
                if kper == 0:
                    history[0] = result.head.copy()
                _observe(
                    on_step,
                    period_end,
                    float(lengths[kper]),
                    0,
                    result.head,
                    result.assembly.solver_residual,
                )
                fluxes.append(result.assembly)
                results.append(result)
                iterations.append(int(result.iterations))
            else:
                n_steps = int(nstp[kper])
                dt = float(lengths[kper]) / n_steps
                step_fluxes = []
                step_result = None
                step_iterations = 0
                for _ in range(n_steps):
                    check_stop(call)
                    step = _step_of(nat, kper, dt, head)

                    def on_iteration(k, h, res, _end=period_end, _dt=dt):
                        _observe(on_step, _end, _dt, k, h, res)

                    with call.clock.span("step"):
                        step_result = engine(mesh, step, head, rt, on_iteration)
                    _check(step_result)
                    head = step_result.head
                    step_iterations += int(step_result.iterations)
                    _observe(on_step, period_end, dt, 0, head, step_result.assembly.solver_residual)
                    step_fluxes.append(step_result.assembly)
                fluxes.append(_mean_assembly(step_fluxes))
                results.append(step_result)
                iterations.append(step_iterations)
            head = results[-1].head
            history.append(np.asarray(head, dtype=float).copy())
            elapsed.append(period_end)
    nat["history"] = history
    nat["elapsed"] = np.asarray(elapsed, dtype=float)
    nat["fluxes"] = fluxes
    nat["results"] = results
    nat["iterations"] = iterations
    nat["transient"] = transient
    nat["heads"] = np.vstack(history[1:] if transient else history)
    return sim


def _steady_start(sim: Sim, nat: dict, mesh: Mesh, rt: Runtime, engine) -> np.ndarray:
    """The steady solve a `steady_state` start runs first, on the mean recharge, from the top."""
    recharge = np.asarray(nat["forcing"]["recharge"], dtype=float)
    lens = np.asarray(nat["lengths"], dtype=float)
    if recharge.shape[0] > 1 and float(lens.sum()) > 0.0:
        mean_rate = (recharge * lens[:, None]).sum(axis=0) / float(lens.sum())
    else:
        mean_rate = recharge[0]
    step = Step(
        recharge=mean_rate,
        wells=np.asarray(nat["forcing"]["wells"][0], dtype=float),
        prescribed=np.asarray(nat["forcing"]["prescribed"][0], dtype=float),
        drain=np.asarray(nat["forcing"]["drain"][0], dtype=float),
        dt=None,
        head_prev=np.asarray(mesh.z_top, dtype=float),
        radius=float(nat["radius"]),
    )
    guess = (
        interiorize_initial_guess(mesh, mesh.z_top)
        if rt.engine == "scipy_sparse"
        else np.asarray(mesh.z_top, dtype=float)
    )
    with sim.call.clock.span("steady_start"):
        result = engine(mesh, step, guess, rt, None)
    _check(result)
    return result.head


def _check(result: SolveResult) -> None:
    """Refuse a step that did not converge, with its reason in one line."""
    if not result.converged:
        raise SolverError(
            f"boussinesq did not converge: {result.reason} "
            f"(residual_inf={result.residual_norm:.3e} m3/s)",
            code="E401",
        )


def _mean_assembly(assemblies: list) -> object:
    """The step-length-weighted mean of the fluxes of one period, equal steps here."""
    if len(assemblies) == 1:
        return assemblies[0]
    means = {}
    for name in (
        "drain_flux",
        "excess_rate",
        "recharge",
        "wells",
        "prescribed_flux",
        "flow_residual",
        "solver_residual",
    ):
        means[name] = np.mean(
            [np.asarray(getattr(a, name), dtype=float) for a in assemblies], axis=0
        )
    means["internal_flux"] = np.mean(
        [np.asarray(a.internal_flux, dtype=float) for a in assemblies], axis=0
    )
    from hydromodpy.solvers._boussinesq_jacobian import Assembly

    return Assembly(**means)


def read(sim: Sim, store, keep=None) -> None:
    """Write the heads, the budget terms, the derived fields, the tables and the state."""
    import pandas as pd

    nat = sim.native
    model = sim.model
    mesh: Mesh = nat["mesh"]
    time = model.time
    heads = np.asarray(nat["heads"], dtype=float)  # (nper, n), one row per period end
    nper, n = heads.shape
    fluxes = nat["fluxes"]

    # a steady run stamps its one snapshot at the start (elapsed 0), a transient one at
    # the end of each period, as the v2 extractor reads snapshot_elapsed_seconds
    if bool(np.all(np.asarray(nat["steady"], dtype=bool))):
        stamps_epoch = np.asarray([time.start.astype("datetime64[s]").astype(np.int64)])
    else:
        stamps_epoch = ends_epoch_s(time)[:nper]
    store.write_time(stamps_epoch)
    if keep is None or "head" in keep:
        store.write_field("head", heads[:, None, :])

    recharge = np.stack([np.asarray(f.recharge, dtype=float) for f in fluxes])  # (nper, n) m/s
    wells = np.stack([np.asarray(f.wells, dtype=float) for f in fluxes])
    drain = -np.stack([np.asarray(f.drain_flux, dtype=float) for f in fluxes])
    excess = -np.stack([np.asarray(f.excess_rate, dtype=float) for f in fluxes]) * mesh.area
    constant_head = -np.stack([np.asarray(f.prescribed_flux, dtype=float) for f in fluxes])
    storage = _storage_flux(nat, mesh, nper)

    terms = {
        "recharge": recharge * mesh.area,
        "drain": drain,
        "well": wells,
        "surface_excess": excess,
        "constant_head": constant_head,
    }
    if storage is not None:
        terms["storage"] = storage
    for name, stack in terms.items():
        if keep is not None and name not in keep:
            continue
        values = stack if name == "surface_excess" else stack[:, None, :]
        store.write_field(name, values)

    if keep is None or "watertable_elevation" in keep:
        store.write_field("watertable_elevation", heads)
    if keep is None or "watertable_depth" in keep:
        store.write_field("watertable_depth", np.maximum(mesh.z_top - heads, 0.0))
    if keep is None or "release_flux" in keep:
        release = outflow_per_cell(drain[:, None, :]) + outflow_per_cell(excess)
        store.write_field("release_flux", release)

    order = ("recharge", "drain", "well", "surface_excess", "constant_head", "storage")
    rows = []
    for name in order:
        if name not in terms:
            continue
        stack = terms[name]
        for t in range(nper):
            step = stack[t]
            rows.append(
                {
                    "timestep": t,
                    "zone_id": "domain",
                    "component": name,
                    "flux_in": float(np.maximum(step, 0.0).sum()),
                    "flux_out": abs(float(np.minimum(step, 0.0).sum())),
                    "unit": "m3 s-1",
                }
            )
    rows.sort(key=lambda r: r["timestep"])
    store.write_table("budgets", pd.DataFrame(rows))

    all_terms = np.stack([terms[name][:, None, :] for name in order if name in terms])
    mb_rows = []
    for t in range(nper):
        stack = all_terms[:, t]
        inflow, outflow = inflow_outflow(stack)
        s_in = s_out = 0.0
        if "storage" in terms:
            s = terms["storage"][t]
            s_in = float(np.maximum(s, 0.0).sum())
            s_out = float(np.maximum(-s, 0.0).sum())
        total_in, total_out = float(inflow[0]), float(outflow[0])
        mb_rows.append(
            {
                "timestep": t,
                "quantity": "water_budget",
                "total_in": total_in,
                "total_out": total_out,
                "storage_in": s_in,
                "storage_out": s_out,
                "percent_error": percent_error(
                    total_in + s_in, total_out + s_out, total_in + s_in - total_out - s_out
                ),
                "unit": "m3 s-1",
            }
        )
    store.write_table("mass_balance", pd.DataFrame(mb_rows))

    discharge = np.maximum(-drain, 0.0).sum(axis=1) + np.maximum(-excess, 0.0).sum(axis=1)
    pumping = np.maximum(-wells, 0.0).sum(axis=1)
    stamps = pd.to_datetime(stamps_epoch, unit="s", utc=True)
    series = pd.concat(
        [
            pd.DataFrame(
                {
                    "station_id": STATION,
                    "variable": "discharge",
                    "source": "simulated",
                    "component": None,
                    "timestep": np.arange(nper, dtype=np.int64),
                    "time": stamps,
                    "value": discharge,
                    "unit": "m3 s-1",
                }
            ),
            pd.DataFrame(
                {
                    "station_id": STATION,
                    "variable": "well_pumping",
                    "source": "simulated",
                    "component": None,
                    "timestep": np.arange(nper, dtype=np.int64),
                    "time": stamps,
                    "value": pumping,
                    "unit": "m3 s-1",
                }
            ),
        ],
        ignore_index=True,
    )
    store.write_table("timeseries", series)

    metrics = pd.DataFrame(
        {
            "metric": [
                "boussinesq_converged",
                "boussinesq_nonlinear_iterations",
                "boussinesq_last_residual_norm_inf",
            ],
            "value": [
                1.0,
                float(sum(int(r.iterations) for r in nat["results"])),
                float(nat["results"][-1].residual_norm),
            ],
        }
    )
    store.write_table("metrics", metrics.assign(station_id=None, variable="runtime"))

    at = str(time.ends[-1].astype("datetime64[s]")) if time.dated else None
    store.write_state("head", heads[-1][None, :], {"at": at})
    store.write_state("lake_stage", np.zeros(0), {"at": at})


def _storage_flux(nat: dict, mesh: Mesh, nper: int) -> np.ndarray | None:
    """The storage term of each period, MODFLOW sign, None for a steady run.

    The change of the drainable volume between the two ends of the period, so the steps
    of a period telescope; a first period solved steady changes nothing.
    """
    history = nat["history"]
    if len(history) <= 1:
        return None
    elapsed = np.asarray(nat["elapsed"], dtype=float)
    volume = mesh.area * mesh.Sy * np.maximum(np.vstack(history) - mesh.z_bot, 0.0)
    flux = -np.diff(volume, axis=0) / np.diff(elapsed).reshape(-1, 1)
    prescribed = nat["forcing"]["prescribed"]
    for kper in range(nper):
        free = ~np.isfinite(np.asarray(prescribed[kper], dtype=float))
        flux[kper] = flux[kper] * free
    return flux


def observe(sim: Sim, requests) -> dict:
    """Head at cells and discharge on the domain, one series per request, all periods."""
    nat = sim.native
    heads = np.asarray(nat["heads"], dtype=float)
    mesh: Mesh = nat["mesh"]
    fluxes = nat["fluxes"]
    discharge = np.array(
        [
            float(
                np.maximum(f.drain_flux, 0.0).sum()
                + np.maximum(f.excess_rate * mesh.area, 0.0).sum()
            )
            for f in fluxes
        ]
    )
    out = {}
    for q in requests:
        if q.name == "head" and q.support == "cell":
            k, i, j = (int(v) for v in q.cell)
            if k != 0 or i != 0:
                raise LookupError(f"boussinesq serves head at (0, 0, cell_id), not at {q.cell}")
            series = heads[:, j]
        elif q.name == "discharge" and q.support == "domain":
            series = discharge
        else:
            raise LookupError(
                f"boussinesq does not produce {q.name!r} on support {q.support!r}: it serves "
                "head at cells and discharge on the domain"
            )
        times = q.times
        if times == "last":
            series = series[-1:]
        elif times != "all":
            series = series[np.asarray(list(times), dtype=int)]
        out[q.id] = np.asarray(series, dtype=float)
    return out


def locate(sim: Sim, x: float, y: float) -> tuple[int, int, int] | None:
    """The cell holding (x, y) as (0, 0, cell), the nearest one within one cell size."""
    grid = sim.model.grid
    cell = int(locate_point(grid, [[float(x), float(y)]])[0])
    if cell < 0:
        centres = np.asarray(grid.centres, dtype=float)[:, :2]
        distances = np.hypot(centres[:, 0] - x, centres[:, 1] - y)
        nearest = int(np.argmin(distances))
        if distances[nearest] > float(np.sqrt(np.max(grid.area))):
            return None
        cell = nearest
    return (0, 0, cell)


def top_active_layer(sim: Sim, row: int, col: int) -> int:
    """0: the solver has one layer, so every column starts at layer 0."""
    return 0


# --- the engines ---------------------------------------------------------------------


def _dense_matrix(triplets, n: int) -> np.ndarray:
    """The COO triplets of a Jacobian as a dense matrix."""
    data, rows, cols = triplets
    matrix = np.zeros((n, n), dtype=float)
    np.add.at(matrix, (rows, cols), data)
    return matrix


def _engine_local(
    mesh: Mesh, step: Step, head0: np.ndarray, rt: Runtime, on_iteration=None
) -> SolveResult:
    """The 'local' engine: dense forward-difference Jacobian, np.linalg.solve, inf-norm search.

    A direct solve that stalls on a seepage face (the doubled-K case drives the toe cells
    onto the bottom kink, where no damping of the Newton step lowers the residual) is
    retried down the release-depth ladder of `solve_with_continuation`, as the sparse
    engine does: a wider release depth smooths the seepage kink, and the last rung solves
    at the depth the run asks for.
    """

    def once(m: Mesh, s: Step, guess: np.ndarray) -> SolveResult:
        def jac_fn(mm, ss, h):
            return dense_fd_jacobian(mm, ss, h, residual(mm, ss, h))

        def linear(matrix, rhs, res_norm, initial_norm):
            del res_norm, initial_norm
            try:
                return np.linalg.solve(matrix, rhs)
            except np.linalg.LinAlgError as exc:
                raise RuntimeError("dense Jacobian solve failed") from exc

        return newton(
            m,
            s,
            guess,
            tol=rt.tol,
            max_iterations=rt.max_iterations,
            min_damping=rt.min_damping,
            linear_solve=linear,
            jacobian_fn=jac_fn,
            label="dense",
            on_iteration=on_iteration,
        )

    direct = once(mesh, step, head0)
    if direct.converged:
        return direct
    return solve_with_continuation(once, mesh, step, head0, direct)


def _engine_scipy(
    mesh: Mesh, step: Step, head0: np.ndarray, rt: Runtime, on_iteration=None
) -> SolveResult:
    """The 'scipy' engine: scipy.optimize.root (hybr) with the semi-analytic Jacobian."""
    from scipy import optimize

    head0 = np.asarray(head0, dtype=float).reshape(-1)

    def jac(x):
        return _dense_matrix(jacobian(mesh, step, x), mesh.n)

    result = optimize.root(
        lambda x: residual(mesh, step, x),
        head0,
        jac=jac,
        method="hybr",
        options={
            "xtol": rt.tol_state,
            "maxfev": max(int(rt.max_iterations), 1) * max(int(head0.size), 1) * 4,
        },
    )
    head = np.asarray(result.x, dtype=float)
    asm = assemble(mesh, step, head)
    res_norm = float(np.linalg.norm(asm.solver_residual, ord=np.inf))
    converged = bool(result.success) and res_norm <= rt.tol
    reason = str(getattr(result, "message", "") or "").strip()
    if bool(result.success) and not converged:
        reason = (
            f"{reason}; residual_inf={res_norm:.3e} still exceeds tol_residual_inf={rt.tol:.3e}"
            if reason
            else f"residual_inf={res_norm:.3e} still exceeds tol_residual_inf={rt.tol:.3e}"
        )
    return SolveResult(head, asm, converged, int(getattr(result, "nfev", 0)), res_norm, reason)


def _engine_scipy_sparse(
    mesh: Mesh, step: Step, head0: np.ndarray, rt: Runtime, on_iteration=None
) -> SolveResult:
    """The 'scipy_sparse' engine: sparse Newton, spsolve with a shift, L2 line search."""
    rows_by_col = coupling_rows_by_column(mesh)
    column_groups = color_columns_by_row_overlap(rows_by_col)

    def once(m: Mesh, s: Step, guess: np.ndarray) -> SolveResult:
        from scipy import sparse
        from scipy.sparse import linalg

        def jac_fn(mm, ss, h):
            base = base_jacobian(mm, ss, h)
            sat = drop_prescribed_rows(
                colored_fd_saturation_triplets(mm, ss, h, rows_by_col, column_groups),
                ss.prescribed,
            )
            return (
                np.concatenate([base[0], sat[0]]),
                np.concatenate([base[1], sat[1]]),
                np.concatenate([base[2], sat[2]]),
            )

        def linear(triplets, rhs, res_norm, initial_norm):
            data, rows, cols = triplets
            matrix = sparse.csc_matrix((data, (rows, cols)), shape=(m.n, m.n))
            matrix.sum_duplicates()
            matrix.eliminate_zeros()
            try:
                delta = linalg.spsolve(matrix, rhs)
                singular = delta.size > 0 and bool(np.isnan(delta).all())
            except (RuntimeError, ValueError, TypeError):
                singular = True
            if singular:
                shift = max(jacobian_shift(matrix.diagonal(), res_norm, initial_norm), 0.0)
                identity = sparse.eye(m.n, format="csc")
                for _ in range(6):
                    try:
                        delta = linalg.spsolve(
                            matrix if shift == 0.0 else matrix + shift * identity, rhs
                        )
                        break
                    except (RuntimeError, ValueError, TypeError):
                        shift = max(1.0e-8, shift * 10.0 if shift > 0.0 else 1.0e-8)
                else:
                    raise RuntimeError("sparse Jacobian solve failed")
            delta = np.asarray(delta, dtype=float).reshape(-1)
            if not np.all(np.isfinite(delta)):
                raise RuntimeError("sparse Jacobian solve failed")
            return delta

        return newton(
            m,
            s,
            guess,
            tol=rt.tol,
            max_iterations=rt.max_iterations,
            min_damping=rt.min_damping,
            line_search_norm=lambda r: float(np.linalg.norm(r)),
            linear_solve=linear,
            jacobian_fn=jac_fn,
            label="sparse",
            on_iteration=on_iteration,
        )

    direct = once(mesh, step, head0)
    if direct.converged:
        return direct
    return solve_with_continuation(once, mesh, step, head0, direct)


NEWTON_ENGINES = {
    "local": _engine_local,
    "scipy": _engine_scipy,
    "scipy_sparse": _engine_scipy_sparse,
    "petsc": _boussinesq_petsc.solve_step,
}
"""The engines of the nonlinear solve; "petsc" runs the PETSc engines under hmp_petsc."""
