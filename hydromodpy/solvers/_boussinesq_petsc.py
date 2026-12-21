"""The PETSc engines of the Boussinesq solver, one per `surface_interaction_model`.

These engines run only where petsc4py is installed (the `hmp_petsc` environment); the
module itself imports nothing from petsc4py at import time, `petsc4py` is imported inside
the functions that need it. `solve_step` is the `"petsc"` entry of `NEWTON_ENGINES` in
`boussinesq.py` and dispatches on the resolved surface model held by the runtime:

- `regularized_partition`: SNES newtonls on the head-only residual of
  `_boussinesq_jacobian.assemble` with its full semi-analytic Jacobian, a direct LU with
  an adaptive diagonal shift (v2 `runtimes/petsc_partition.py`).
- `complementarity` (the `auto` resolution on petsc): SNES newtonls on the mixed
  ``(h, q_ex, q_dry)`` system with Fischer-Burmeister complementarity rows (v2
  `runtimes/petsc_mixed.py`, `petsc_mixed_common.py`).
- `vi_obstacle`: SNESVI `vinewtonrsls` on the head-only residual with zero surface
  release, bounded ``z_bottom <= h <= z_top`` (upper bound relaxed when a positive drain
  conductance is configured), with `vi_substeps_per_period` backward-Euler substeps per
  step; the surface and bottom reactions are rebuilt after convergence (v2
  `runtimes/petsc_vi_obstacle.py`, `petsc_vi/*`, `vi_bounds.py`, `dry_equilibrium.py`).
- `ts_vi_obstacle`: the same bounded head-only problem integrated by a PETSc TS
  (`beuler` by default) over the step, `ts_vi_steps_per_period` steps (v2
  `runtimes/petsc_ts_vi_obstacle.py`); a steady period (dt None) falls back to the VI
  obstacle solve, as the v2 steady driver does.

The residual, the Jacobian and the mesh arrays are the ones of `_boussinesq_jacobian.py`;
SNES takes the same residual and Jacobian, only the sparse matrix is handed to PETSc as
CSR. All quantities are SI: m, s, m3/s, m/s.
"""

from __future__ import annotations

import dataclasses
import threading
from dataclasses import dataclass

import numpy as np

from hydromodpy.errors import SolverError
from hydromodpy.solvers._boussinesq_jacobian import (
    Assembly,
    Mesh,
    SolveResult,
    Step,
    assemble,
    base_jacobian,
    interiorize_initial_guess,
    jacobian,
    jacobian_shift,
    residual,
)

UNBOUNDED_HEAD_UPPER_M = 1.0e30
"""The VI upper bound when a positive drain conductance is configured, as in the v2."""

PC_FACTOR_SHIFT_AMOUNT = 1.0e-10
"""The NONZERO factor shift of the LU preconditioner, as in the v2."""

FB_JACOBIAN_EPS = 1.0e-12
"""The floor of the Fischer-Burmeister radius denominator, as in the v2."""

WARM_START_RELEASE_FRACTION = 0.05
"""The share of the head scale used as the warm-start release depth of q_ex."""

MIN_RATE_SCALE_M_S = 1.0e-12
MIN_HEAD_SCALE_M = 1.0

_SNES_REASONS = {
    2: "SNES_CONVERGED_FNORM_ABS",
    3: "SNES_CONVERGED_FNORM_RELATIVE",
    4: "SNES_CONVERGED_SNORM_RELATIVE",
    5: "SNES_CONVERGED_ITS",
    6: "SNES_BREAKOUT_INNER_ITER",
    7: "SNES_CONVERGED_USER",
    -1: "SNES_DIVERGED_FUNCTION_DOMAIN",
    -2: "SNES_DIVERGED_FUNCTION_COUNT",
    -3: "SNES_DIVERGED_LINEAR_SOLVE",
    -4: "SNES_DIVERGED_FUNCTION_NANORINF",
    -5: "SNES_DIVERGED_MAX_IT",
    -6: "SNES_DIVERGED_LINE_SEARCH",
    -7: "SNES_DIVERGED_INNER",
    -8: "SNES_DIVERGED_LOCAL_MIN",
    -9: "SNES_DIVERGED_DTOL",
    -10: "SNES_DIVERGED_JACOBIAN_DOMAIN",
    -11: "SNES_DIVERGED_TR_DELTA",
    -12: "SNES_DIVERGED_USER",
    0: "SNES_CONVERGED_ITERATING",
}

_TS_REASONS = {
    0: "TS_CONVERGED_ITERATING",
    1: "TS_CONVERGED_TIME",
    2: "TS_CONVERGED_ITS",
    3: "TS_CONVERGED_USER",
    -1: "TS_DIVERGED_NONLINEAR_SOLVE",
    -2: "TS_DIVERGED_STEP_REJECTED",
    -99: "TS_DIVERGED_EXCEPTION",
}


@dataclass(frozen=True)
class PetscSettings:
    """The resolved PETSc settings of one run, read from `[solver.boussinesq]`."""

    surface: str  # regularized_partition | complementarity | vi_obstacle | ts_vi_obstacle
    vi_substeps_per_period: int = 1
    vi_substep_on_failure: bool = False
    vi_max_adaptive_substeps: int = 1
    ts_vi_steps_per_period: int = 4
    ts_vi_adapt: bool = False
    ts_vi_dt_min_fraction: float = 1.0 / 64.0
    ts_vi_dt_max_fraction: float = 1.0 / 4.0
    ts_vi_type: str = "beuler"
    ts_vi_snes_type: str = "vinewtonrsls"

    @classmethod
    def from_options(cls, options: object, engine: str) -> PetscSettings:
        """Resolve the options of one run; on the petsc engine 'auto' is complementarity."""
        surface = str(getattr(options, "surface_interaction_model", "auto") or "auto")
        surface = surface.strip().lower() or "auto"
        if engine == "petsc" and surface == "auto":
            surface = "complementarity"
        substeps = int(getattr(options, "vi_substeps_per_period", 1) or 1)
        adaptive_max = getattr(options, "vi_max_adaptive_substeps", None)
        return cls(
            surface=surface,
            vi_substeps_per_period=substeps,
            vi_substep_on_failure=bool(getattr(options, "vi_substep_on_failure", False)),
            vi_max_adaptive_substeps=int(adaptive_max) if adaptive_max else substeps,
            ts_vi_steps_per_period=int(getattr(options, "ts_vi_steps_per_period", 4) or 4),
            ts_vi_adapt=bool(getattr(options, "ts_vi_adapt", False)),
            ts_vi_dt_min_fraction=float(getattr(options, "ts_vi_dt_min_fraction", 1.0 / 64.0)),
            ts_vi_dt_max_fraction=float(getattr(options, "ts_vi_dt_max_fraction", 1.0 / 4.0)),
            ts_vi_type=str(getattr(options, "ts_vi_type", "beuler") or "beuler"),
            ts_vi_snes_type=str(
                getattr(options, "ts_vi_snes_type", "vinewtonrsls") or "vinewtonrsls"
            ),
        )


@dataclass(frozen=True)
class PetscResult(SolveResult):
    """What one PETSc solve returns; the dry deficit of the lower obstacle, m/s."""

    dry_deficit: np.ndarray | None = None


def _require_petsc():
    """Import petsc4py inside the engines and refuse with the hmp_petsc sentence."""
    try:
        from petsc4py import PETSc
    except Exception as exc:
        raise SolverError(
            "solver.boussinesq.backend = 'petsc' needs the PETSc engines, which run under "
            "hmp_petsc; this environment has no petsc4py",
            code="E407",
        ) from exc
    return PETSc


def _snes_reason_label(reason: int) -> str:
    return _SNES_REASONS.get(int(reason), f"SNES_REASON_{int(reason)}")


def _ts_reason_label(reason: int) -> str:
    return _TS_REASONS.get(int(reason), f"TS_REASON_{int(reason)}")


def _residual_norm_inf(values: np.ndarray) -> float:
    return float(np.linalg.norm(np.asarray(values, dtype=float), ord=np.inf))


def _coo_to_csr(n_rows, n_cols, row_indices, col_indices, data, index_dtype):
    """One COO triplet set as CSR, duplicates summed in the v2 sorted order."""
    rows = np.asarray(row_indices, dtype=index_dtype).reshape(-1)
    cols = np.asarray(col_indices, dtype=index_dtype).reshape(-1)
    values = np.asarray(data, dtype=float).reshape(-1)
    if rows.size == 0:
        return (
            np.zeros(int(n_rows) + 1, dtype=index_dtype),
            np.zeros(0, dtype=index_dtype),
            np.zeros(0, dtype=float),
        )
    order = np.lexsort((cols, rows))
    rows, cols, values = rows[order], cols[order], values[order]
    indptr = np.zeros(int(n_rows) + 1, dtype=index_dtype)
    out_cols: list[int] = []
    out_data: list[float] = []
    cursor = 0
    for row in range(int(n_rows)):
        while cursor < rows.size and rows[cursor] < row:
            cursor += 1
        row_start = cursor
        while cursor < rows.size and rows[cursor] == row:
            cursor += 1
        row_end = cursor
        if row_end > row_start:
            current_col = int(cols[row_start])
            current_value = float(values[row_start])
            for item in range(row_start + 1, row_end):
                item_col = int(cols[item])
                if item_col == current_col:
                    current_value += float(values[item])
                else:
                    out_cols.append(current_col)
                    out_data.append(current_value)
                    current_col = item_col
                    current_value = float(values[item])
            out_cols.append(current_col)
            out_data.append(current_value)
        indptr[row + 1] = len(out_cols)
    return indptr, np.asarray(out_cols, dtype=index_dtype), np.asarray(out_data, dtype=float)


def _csr_diagonal(indptr, indices, values, n_rows) -> np.ndarray:
    """The diagonal of one CSR matrix, summed over its row entries."""
    diagonal = np.zeros(int(n_rows), dtype=float)
    indptr = np.asarray(indptr, dtype=int)
    indices = np.asarray(indices, dtype=int)
    values = np.asarray(values, dtype=float)
    for row in range(int(n_rows)):
        segment = indices[indptr[row] : indptr[row + 1]]
        hit = segment == row
        if np.any(hit):
            diagonal[row] = float(np.sum(values[indptr[row] : indptr[row + 1]][hit]))
    return diagonal


def _configure_snes_direct(PETSc, snes, *, tol: float, max_iterations: int) -> None:
    """newtonls with a bt line search and a shifted direct LU, the v2 default."""
    snes.setType("newtonls")
    snes.setTolerances(atol=float(tol), rtol=0.0, stol=0.0, max_it=int(max_iterations))
    line_search = snes.getLineSearch()
    if line_search is not None:
        line_search.setType("bt")
        line_search.setFromOptions()
    ksp = snes.getKSP()
    if ksp is not None:
        ksp.setType("preonly")
        ksp.setTolerances(rtol=1.0e-12, atol=0.0, max_it=1)
        pc = ksp.getPC()
        if pc is not None:
            pc.setType("lu")
            pc.setFactorShift(PETSc.Mat.FactorShiftType.NONZERO, PC_FACTOR_SHIFT_AMOUNT)
            pc.setFromOptions()
        ksp.setFromOptions()
    snes.setFromOptions()


def _configure_vi_snes(PETSc, snes, *, tol: float, max_iterations: int) -> None:
    """vinewtonrsls with a shifted direct LU, the v2 VI default."""
    snes.setType("vinewtonrsls")
    max_it = int(max_iterations)
    snes.setTolerances(atol=float(tol), rtol=0.0, stol=0.0, max_it=max_it)
    snes.setMaxFunctionEvaluations(max(10000, max_it * 20))
    ksp = snes.getKSP()
    if ksp is not None:
        ksp.setType("preonly")
        ksp.setTolerances(rtol=1.0e-12, atol=0.0, max_it=1)
        pc = ksp.getPC()
        if pc is not None:
            pc.setType("lu")
            pc.setFactorShift(PETSc.Mat.FactorShiftType.NONZERO, PC_FACTOR_SHIFT_AMOUNT)
            pc.setFromOptions()
        ksp.setFromOptions()
    snes.setFromOptions()


def _set_jacobian_csr(matrix_pair, triplets, n, index_dtype):
    """Write one COO triplet set into the PETSc matrices as CSR."""
    data, rows, cols = triplets
    indptr, indices, values = _coo_to_csr(n, n, rows, cols, data, index_dtype)
    jac, preconditioner = matrix_pair
    for matrix in (jac,) if jac is preconditioner else (jac, preconditioner):
        matrix.zeroEntries()
        if values.size != 0:
            matrix.setValuesCSR(indptr, indices, values)
        matrix.assemble()


def _assemble_zero_excess(mesh: Mesh, step: Step, head: np.ndarray) -> Assembly:
    """The head-only balance with no surface release, the residual the VI bounds act on.

    The regularized-partition release of `assemble` is removed from the raw balance, so
    the obstacle reactions rebuilt after the VI solve are the whole surface exchange.
    """
    asm = assemble(mesh, step, head)
    h = np.asarray(head, dtype=float).reshape(-1)
    prescribed = np.asarray(step.prescribed, dtype=float)
    mask = np.isfinite(prescribed)
    flow = np.asarray(asm.flow_residual, dtype=float) - mesh.area * asm.excess_rate
    solver = flow.copy()
    prescribed_flux = np.zeros(mesh.n, dtype=float)
    if np.any(mask):
        solver[mask] = h[mask] - prescribed[mask]
        prescribed_flux[mask] = -flow[mask]
    return Assembly(
        solver_residual=solver,
        flow_residual=flow,
        prescribed_flux=prescribed_flux,
        internal_flux=asm.internal_flux,
        drain_flux=asm.drain_flux,
        excess_rate=np.zeros(mesh.n, dtype=float),
        recharge=asm.recharge,
        wells=asm.wells,
    )


def _has_configured_drainage(mesh: Mesh, step: Step) -> bool:
    """Whether a positive drain conductance is configured, not the derived one.

    The v2 passes the configured drainage value (0 when the boundary is off) to the
    bounds; the solver step carries the effective conductance, where an unconfigured
    cell takes the derived K A / bed. A cell whose conductance differs from the derived
    one is a configured cell.
    """
    derived = mesh.K * mesh.area / float(mesh.bed)
    drain = np.asarray(step.drain, dtype=float)
    return bool(np.any((drain > 0.0) & (drain != derived)))


def _variable_bounds(mesh: Mesh, step: Step):
    """The VI bounds: z_bottom <= h <= z_top, relaxed above with a configured drain."""
    lower = np.asarray(mesh.z_bot, dtype=float).reshape(-1).copy()
    upper = np.maximum(np.asarray(mesh.z_top, dtype=float).reshape(-1), lower)
    if _has_configured_drainage(mesh, step):
        upper = np.full(mesh.n, UNBOUNDED_HEAD_UPPER_M, dtype=float)
    prescribed = np.asarray(step.prescribed, dtype=float)
    mask = np.isfinite(prescribed)
    if np.any(mask):
        lower[mask] = prescribed[mask]
        upper[mask] = prescribed[mask]
    return lower, upper, mask


def _obstacle_tolerance(tol_state_update_inf: float) -> float:
    return max(1.0e-9, 10.0 * float(tol_state_update_inf))


def _projected_vi_residual(residual, head, lower, upper, prescribed_mask, tol_h) -> np.ndarray:
    """The residual left after the bound complementarity signs, as PETSc SNESVI sees it."""
    values = np.asarray(residual, dtype=float).reshape(-1)
    head = np.asarray(head, dtype=float).reshape(-1)
    free = ~np.asarray(prescribed_mask, dtype=bool).reshape(-1)
    lower_active = free & (head <= np.asarray(lower, dtype=float) + tol_h)
    upper_active = free & (head >= np.asarray(upper, dtype=float) - tol_h)
    interior = free & ~(lower_active | upper_active)
    projected = values.copy()
    projected[interior] = values[interior]
    projected[lower_active] = np.minimum(values[lower_active], 0.0)
    projected[upper_active] = np.maximum(values[upper_active], 0.0)
    return projected


def _reconstruct_reactions(
    mesh: Mesh,
    assembly: Assembly,
    head: np.ndarray,
    physical_upper: np.ndarray,
    prescribed_mask: np.ndarray,
    tol_h: float,
):
    """Rebuild the non-negative obstacle reactions from the raw balance residual.

    Returns the assembly carrying them as its surface release, the dry deficit rate and
    the active-cell counts, as the v2 `reconstruct_obstacle_reactions`.
    """
    head = np.asarray(head, dtype=float).reshape(-1)
    raw = np.asarray(assembly.flow_residual, dtype=float).reshape(-1)
    free = ~np.asarray(prescribed_mask, dtype=bool).reshape(-1)
    surface_active = free & (head >= np.asarray(physical_upper, dtype=float) - tol_h)
    bottom_active = free & (head <= np.asarray(mesh.z_bot, dtype=float) + tol_h)
    surface_reaction = np.where(surface_active, np.maximum(-raw, 0.0), 0.0)
    bottom_reaction = np.where(bottom_active, np.maximum(raw, 0.0), 0.0)
    area = mesh.area
    q_ex = np.divide(surface_reaction, area, out=np.zeros(mesh.n), where=area > 0.0)
    q_dry = np.divide(bottom_reaction, area, out=np.zeros(mesh.n), where=area > 0.0)
    correction = surface_reaction - bottom_reaction
    flow = raw + correction
    solver = np.asarray(assembly.solver_residual, dtype=float).reshape(-1).copy()
    solver[free] = solver[free] + correction[free]
    reacted = Assembly(
        solver_residual=solver,
        flow_residual=flow,
        prescribed_flux=assembly.prescribed_flux,
        internal_flux=assembly.internal_flux,
        drain_flux=assembly.drain_flux,
        excess_rate=q_ex,
        recharge=assembly.recharge,
        wells=assembly.wells,
    )
    counts = (
        int(np.count_nonzero(surface_active)),
        int(np.count_nonzero(bottom_active)),
    )
    return reacted, q_dry, counts


def _mean_assembly(assemblies: list[Assembly], weights: list[float]) -> Assembly:
    """The step-length-weighted mean of the fluxes, the last assembly for the state."""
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
        "internal_flux",
    ):
        total = np.zeros_like(np.asarray(getattr(assemblies[0], name), dtype=float))
        for weight, assembly in zip(weights, assemblies, strict=True):
            total = total + float(weight) * np.asarray(getattr(assembly, name), dtype=float)
        means[name] = total
    return Assembly(**means)


def _dry_equilibrium_head(mesh: Mesh, step: Step, tol: float) -> np.ndarray | None:
    """The all-dry head z_bottom when it is a safe lower-obstacle solution, else None."""
    recharge = np.asarray(step.recharge, dtype=float)
    wells = np.asarray(step.wells, dtype=float)
    if np.any(recharge > 0.0) or np.any(wells > 0.0):
        return None
    prescribed = np.asarray(step.prescribed, dtype=float)
    mask = np.isfinite(prescribed)
    if np.any(mask & (prescribed > np.asarray(mesh.z_bot, dtype=float) + tol)):
        return None
    if np.any(np.asarray(step.drain, dtype=float) < 0.0):
        return None
    head = np.asarray(mesh.z_bot, dtype=float).reshape(-1).copy()
    if np.any(head > np.asarray(mesh.z_top, dtype=float) + tol):
        return None
    # at h = z_bottom every transmissive thickness is zero, so no internal or drain flux
    residual = -mesh.area * recharge - wells
    if np.any(residual < -tol):
        return None
    return head


def _solve_vi_obstacle(
    mesh: Mesh, step: Step, head0: np.ndarray, rt, *, tol_h: float
) -> PetscResult:
    """One PETSc SNESVI solve on the bounded head-only residual."""
    PETSc = _require_petsc()
    index_dtype = np.dtype(PETSc.IntType)
    n = mesh.n
    lower, upper, mask = _variable_bounds(mesh, step)
    physical_upper = upper.copy()
    head0 = np.clip(np.asarray(head0, dtype=float).reshape(-1), lower, upper)

    solution = PETSc.Vec().createSeq(n, comm=PETSc.COMM_SELF)
    residual_template = PETSc.Vec().createSeq(n, comm=PETSc.COMM_SELF)
    lower_vec = PETSc.Vec().createSeq(n, comm=PETSc.COMM_SELF)
    upper_vec = PETSc.Vec().createSeq(n, comm=PETSc.COMM_SELF)
    matrix = PETSc.Mat().createAIJ([n, n], nnz=12, comm=PETSc.COMM_SELF)
    matrix.setUp()
    matrix.setOption(PETSc.Mat.Option.NEW_NONZERO_ALLOCATION_ERR, False)
    np.asarray(solution.getArray(), dtype=float)[:] = head0
    np.asarray(lower_vec.getArray(), dtype=float)[:] = lower
    np.asarray(upper_vec.getArray(), dtype=float)[:] = upper

    def _residual(_snes, state_vec, residual_vec) -> None:
        head = np.asarray(state_vec.getArray(readonly=True), dtype=float)
        asm = _assemble_zero_excess(mesh, step, head)
        np.asarray(residual_vec.getArray(), dtype=float)[:] = asm.solver_residual

    def _jacobian(_snes, state_vec, jac, preconditioner) -> None:
        head = np.asarray(state_vec.getArray(readonly=True), dtype=float)
        _set_jacobian_csr(
            (jac, preconditioner),
            base_jacobian(mesh, step, head),
            n,
            index_dtype,
        )

    snes = PETSc.SNES().create(comm=PETSc.COMM_SELF)
    snes.setFunction(_residual, residual_template)
    snes.setJacobian(_jacobian, matrix, matrix)
    snes.setVariableBounds(lower_vec, upper_vec)
    _configure_vi_snes(PETSc, snes, tol=rt.tol, max_iterations=rt.max_iterations)
    snes.solve(None, solution)

    head = np.asarray(solution.getArray(readonly=True), dtype=float).copy()
    raw = _assemble_zero_excess(mesh, step, head)
    reacted, q_dry, _ = _reconstruct_reactions(mesh, raw, head, physical_upper, mask, tol_h)
    projected = _projected_vi_residual(raw.solver_residual, head, lower, upper, mask, tol_h)
    res_norm = _residual_norm_inf(projected)
    reason = int(snes.getConvergedReason())
    label = _snes_reason_label(reason)
    max_lower_violation = float(np.max(np.maximum(mesh.z_bot - head, 0.0)))
    max_upper_violation = float(np.max(np.maximum(head - physical_upper, 0.0)))
    accepted = (
        reason <= 0
        and res_norm <= rt.tol
        and max_lower_violation <= tol_h
        and max_upper_violation <= tol_h
    )
    converged = bool(reason > 0 or accepted) and res_norm <= rt.tol
    text = (
        f"petsc SNESVI converged reason {reason} ({label})"
        if reason > 0
        else f"petsc SNESVI failed reason {reason} ({label})"
    )
    if reason > 0 and not converged:
        text = (
            f"{text}; projected_vi_residual_inf={res_norm:.3e} still exceeds "
            f"tol_residual_inf={rt.tol:.3e}"
        )
    return PetscResult(
        head, reacted, converged, int(snes.getIterationNumber()), res_norm, text, q_dry
    )


def _substep_attempt_counts(settings: PetscSettings) -> tuple[int, ...]:
    """The substep counts to try: the requested one, then doublings when adaptive."""
    requested = int(settings.vi_substeps_per_period)
    if requested <= 0:
        raise SolverError(
            f"solver.boussinesq.vi_substeps_per_period must be a positive integer, got {requested}",
            code="E405",
        )
    if not settings.vi_substep_on_failure:
        return (requested,)
    maximum = max(requested, int(settings.vi_max_adaptive_substeps))
    attempts = [requested]
    while attempts[-1] < maximum:
        nxt = min(2 * attempts[-1], maximum)
        if nxt == attempts[-1]:
            break
        attempts.append(int(nxt))
    return tuple(attempts)


def solve_vi_obstacle_step(
    mesh: Mesh, step: Step, head0: np.ndarray, rt, on_iteration=None
) -> SolveResult:
    """The vi_obstacle engine: SNESVI substeps over the step, or one steady solve."""
    del on_iteration  # the v2 PETSc runtimes observe no Newton iteration
    settings = rt.petsc
    tol_h = _obstacle_tolerance(rt.tol_state)
    head0 = np.asarray(head0, dtype=float).reshape(-1).copy()
    if step.dt is None:
        dry = _dry_equilibrium_head(mesh, step, max(rt.tol, 1.0e-12))
        if dry is not None:
            lower, upper, mask = _variable_bounds(mesh, step)
            head = np.clip(dry, lower, upper)
            raw = _assemble_zero_excess(mesh, step, head)
            reacted, q_dry, _ = _reconstruct_reactions(mesh, raw, head, upper, mask, tol_h)
            projected = _projected_vi_residual(raw.solver_residual, head, lower, upper, mask, tol_h)
            return PetscResult(
                head,
                reacted,
                True,
                0,
                _residual_norm_inf(projected),
                "dry equilibrium detected before PETSc SNESVI",
                q_dry,
            )
        return _solve_vi_obstacle(mesh, step, head0, rt, tol_h=tol_h)

    attempts = _substep_attempt_counts(settings)
    head_start = head0.copy()
    last_failure: PetscResult | None = None
    for attempt_index, n_substeps in enumerate(attempts):
        head_current = head_start.copy()
        dt_sub = float(step.dt) / float(n_substeps)
        results: list[PetscResult] = []
        for substep_index in range(int(n_substeps)):
            guess = head0 if attempt_index == 0 and substep_index == 0 else head_current
            substep = dataclasses.replace(step, dt=dt_sub, head_prev=head_current)
            result = _solve_vi_obstacle(mesh, substep, guess, rt, tol_h=tol_h)
            results.append(result)
            if not result.converged:
                last_failure = result
                break
            head_current = np.asarray(result.head, dtype=float).copy()
        if results and all(r.converged for r in results):
            final = results[-1]
            assembly = _mean_assembly(
                [r.assembly for r in results], [1.0 / len(results)] * len(results)
            )
            reason = final.reason
            if int(n_substeps) != int(settings.vi_substeps_per_period):
                reason = f"{reason}; adaptive_vi_substeps_used={int(n_substeps)}"
            return PetscResult(
                final.head,
                assembly,
                True,
                sum(int(r.iterations) for r in results),
                final.residual_norm,
                reason,
                final.dry_deficit,
            )
    assert last_failure is not None
    fail_step = dataclasses.replace(step, dt=float(step.dt), head_prev=head_start)
    raw = _assemble_zero_excess(mesh, fail_step, head_start)
    _, upper, mask = _variable_bounds(mesh, step)
    reacted, q_dry, _ = _reconstruct_reactions(mesh, raw, head_start, upper, mask, tol_h)
    reason = f"{last_failure.reason}; failed_vi_substep_attempts={[int(a) for a in attempts]}"
    return PetscResult(
        head_start,
        reacted,
        False,
        int(last_failure.iterations),
        float(last_failure.residual_norm),
        reason,
        q_dry,
    )


def _ts_assembly(mesh: Mesh, step: Step, head: np.ndarray, hdot: np.ndarray) -> Assembly:
    """The TS implicit residual: the steady zero-excess balance plus the storage rate."""
    steady = _assemble_zero_excess(mesh, dataclasses.replace(step, dt=None), head)
    storage = mesh.area * mesh.Sy * np.asarray(hdot, dtype=float).reshape(-1)
    flow = np.asarray(steady.flow_residual, dtype=float) + storage
    prescribed = np.asarray(step.prescribed, dtype=float)
    mask = np.isfinite(prescribed)
    solver = np.asarray(steady.solver_residual, dtype=float).copy()
    free = ~mask
    solver[free] = flow[free]
    prescribed_flux = np.asarray(steady.prescribed_flux, dtype=float).copy()
    if np.any(mask):
        prescribed_flux[mask] = -flow[mask]
    return Assembly(
        solver_residual=solver,
        flow_residual=flow,
        prescribed_flux=prescribed_flux,
        internal_flux=steady.internal_flux,
        drain_flux=steady.drain_flux,
        excess_rate=np.zeros(mesh.n, dtype=float),
        recharge=steady.recharge,
        wells=steady.wells,
    )


def solve_ts_vi_obstacle_step(
    mesh: Mesh, step: Step, head0: np.ndarray, rt, on_iteration=None
) -> SolveResult:
    """The ts_vi_obstacle engine: PETSc TS over the step with SNESVI bounds."""
    del on_iteration
    settings = rt.petsc
    if step.dt is None:
        # a steady period of a TS VI run solves the VI obstacle, as the v2 driver does
        return solve_vi_obstacle_step(mesh, step, head0, rt)
    if settings.ts_vi_adapt:
        raise SolverError(
            "petsc_ts_vi_obstacle currently supports fixed PETSc TS steps only; TSAdapt "
            "is not exposed by the petsc4py TS API available in this environment",
            code="E407",
        )
    PETSc = _require_petsc()
    index_dtype = np.dtype(PETSc.IntType)
    n = mesh.n
    ts_steps = int(settings.ts_vi_steps_per_period)
    if ts_steps <= 0:
        raise SolverError(
            f"solver.boussinesq.ts_vi_steps_per_period must be a positive integer, got {ts_steps}",
            code="E405",
        )
    dt_period = float(step.dt)
    dt_initial = dt_period / float(ts_steps)
    lower, upper, mask = _variable_bounds(mesh, step)
    physical_upper = upper.copy()
    tol_h = _obstacle_tolerance(rt.tol_state)
    head_start = np.clip(np.asarray(head0, dtype=float).reshape(-1), lower, upper)

    solution = PETSc.Vec().createSeq(n, comm=PETSc.COMM_SELF)
    residual_template = PETSc.Vec().createSeq(n, comm=PETSc.COMM_SELF)
    lower_vec = PETSc.Vec().createSeq(n, comm=PETSc.COMM_SELF)
    upper_vec = PETSc.Vec().createSeq(n, comm=PETSc.COMM_SELF)
    matrix = PETSc.Mat().createAIJ([n, n], nnz=12, comm=PETSc.COMM_SELF)
    matrix.setUp()
    matrix.setOption(PETSc.Mat.Option.NEW_NONZERO_ALLOCATION_ERR, False)
    np.asarray(solution.getArray(), dtype=float)[:] = head_start
    np.asarray(lower_vec.getArray(), dtype=float)[:] = lower
    np.asarray(upper_vec.getArray(), dtype=float)[:] = upper

    def _ifunction(_ts, _time, state_vec, derivative_vec, residual_vec) -> None:
        head = np.asarray(state_vec.getArray(readonly=True), dtype=float)
        hdot = np.asarray(derivative_vec.getArray(readonly=True), dtype=float)
        asm = _ts_assembly(mesh, step, head, hdot)
        np.asarray(residual_vec.getArray(), dtype=float)[:] = asm.solver_residual

    def _ijacobian(_ts, _time, state_vec, _derivative_vec, shift, jac, preconditioner) -> None:
        head = np.asarray(state_vec.getArray(readonly=True), dtype=float)
        dt_storage = 1.0 / float(shift) if float(shift) > 0.0 else None
        _set_jacobian_csr(
            (jac, preconditioner),
            base_jacobian(mesh, dataclasses.replace(step, dt=dt_storage), head),
            n,
            index_dtype,
        )

    step_assemblies: list[tuple[float, Assembly]] = []
    step_iterations: list[int] = []
    state = {"previous_head": head_start.copy(), "previous_time": 0.0}
    last_raw: Assembly | None = None
    last_reacted: Assembly | None = None
    last_projected_norm = 0.0
    last_q_dry: np.ndarray | None = None

    def _monitor(ts, step_number: int, time_value: float, state_vec) -> None:
        nonlocal last_raw, last_reacted, last_projected_norm, last_q_dry
        snes = ts.getSNES()
        if int(step_number) <= 0:
            state["previous_head"] = np.asarray(
                state_vec.getArray(readonly=True), dtype=float
            ).copy()
            state["previous_time"] = float(time_value)
            return
        head = np.asarray(state_vec.getArray(readonly=True), dtype=float).copy()
        dt_step = max(float(time_value) - state["previous_time"], 0.0)
        hdot = np.zeros_like(head) if dt_step <= 0.0 else (head - state["previous_head"]) / dt_step
        raw = _ts_assembly(mesh, step, head, hdot)
        reacted, q_dry, _ = _reconstruct_reactions(mesh, raw, head, physical_upper, mask, tol_h)
        projected = _projected_vi_residual(raw.solver_residual, head, lower, upper, mask, tol_h)
        last_raw = raw
        last_reacted = reacted
        last_q_dry = q_dry
        last_projected_norm = _residual_norm_inf(projected)
        step_assemblies.append((dt_step, reacted))
        step_iterations.append(int(snes.getIterationNumber()))
        state["previous_head"] = head
        state["previous_time"] = float(time_value)

    ts = PETSc.TS().create(comm=PETSc.COMM_SELF)
    ts.setType(str(settings.ts_vi_type))
    ts.setProblemType(PETSc.TS.ProblemType.NONLINEAR)
    ts.setTime(0.0)
    ts.setMaxTime(dt_period)
    ts.setTimeStep(dt_initial)
    ts.setMaxSteps(ts_steps)
    ts.setExactFinalTime(PETSc.TS.ExactFinalTime.MATCHSTEP)
    ts.setIFunction(_ifunction, residual_template)
    ts.setIJacobian(_ijacobian, matrix, matrix)
    ts.setMonitor(_monitor)
    snes = ts.getSNES()
    snes.setVariableBounds(lower_vec, upper_vec)
    snes.setType(str(settings.ts_vi_snes_type))
    snes.setTolerances(atol=float(rt.tol), rtol=0.0, stol=0.0, max_it=int(rt.max_iterations))
    ksp = snes.getKSP()
    if ksp is not None:
        ksp.setType("preonly")
        ksp.setTolerances(rtol=1.0e-12, atol=0.0, max_it=1)
        pc = ksp.getPC()
        if pc is not None:
            pc.setType("lu")
            pc.setFactorShift(PETSc.Mat.FactorShiftType.NONZERO, PC_FACTOR_SHIFT_AMOUNT)
            pc.setFromOptions()
        ksp.setFromOptions()
    snes.setFromOptions()
    ts.setFromOptions()

    exception: Exception | None = None
    try:
        ts.solve(solution)
    except Exception as exc:  # noqa: BLE001 - the PETSc failure mode varies
        exception = exc

    head = np.asarray(solution.getArray(readonly=True), dtype=float).copy()
    if last_reacted is None or last_raw is None:
        hdot = (head - head_start) / dt_period
        last_raw = _ts_assembly(mesh, step, head, hdot)
        last_reacted, last_q_dry, _ = _reconstruct_reactions(
            mesh, last_raw, head, physical_upper, mask, tol_h
        )
        last_projected_norm = _residual_norm_inf(
            _projected_vi_residual(last_raw.solver_residual, head, lower, upper, mask, tol_h)
        )
    ts_reason = int(ts.getConvergedReason()) if exception is None else -99
    label = _ts_reason_label(ts_reason)
    text = (
        f"petsc TSVI converged reason {ts_reason} ({label})"
        if ts_reason > 0 and exception is None
        else f"petsc TSVI failed reason {ts_reason} ({label})"
    )
    if exception is not None:
        text = f"{text}; {type(exception).__name__}: {exception}"
    converged = bool(ts_reason > 0 and exception is None) and last_projected_norm <= rt.tol
    if ts_reason > 0 and exception is None and not converged:
        text = (
            f"{text}; projected_vi_residual_inf={last_projected_norm:.3e} still exceeds "
            f"tol_residual_inf={rt.tol:.3e}"
        )
    assembly = last_reacted
    if step_assemblies and step_assemblies[-1][1] is last_reacted:
        lengths = np.asarray([length for length, _ in step_assemblies], dtype=float)
        total = float(lengths.sum())
        if len(step_assemblies) > 1 and total > 0.0:
            assembly = _mean_assembly(
                [asm for _, asm in step_assemblies],
                [float(length) / total for length in lengths],
            )
    return PetscResult(
        head,
        assembly,
        converged,
        sum(step_iterations),
        last_projected_norm,
        text,
        last_q_dry,
    )


def _head_scale_m(mesh: Mesh) -> float:
    thickness = np.maximum(mesh.z_top - mesh.z_bot, 0.0)
    largest = float(np.max(thickness)) if thickness.size else 0.0
    return max(largest, MIN_HEAD_SCALE_M)


def _complementarity_scales(mesh: Mesh, step: Step):
    """The head and rate scales that nondimensionalize the NCP residual."""
    head_scale = _head_scale_m(mesh)
    recharge = np.asarray(step.recharge, dtype=float).reshape(-1)
    recharge_scale = float(np.max(np.abs(recharge))) if recharge.size else 0.0
    wells = np.asarray(step.wells, dtype=float).reshape(-1)
    if wells.size == 0:
        well_rate = np.zeros(mesh.n)
    else:
        well_rate = np.divide(np.abs(wells), mesh.area, out=np.zeros(mesh.n), where=mesh.area > 0.0)
    well_scale = float(np.max(well_rate)) if well_rate.size else 0.0
    conductivity_scale = float(np.max(np.abs(mesh.K))) if mesh.K.size else 0.0
    storage_scale = 0.0
    if step.dt is not None and float(step.dt) > 0.0:
        storage_scale = (
            float(np.max(np.abs(mesh.Sy))) * head_scale / float(step.dt) if mesh.Sy.size else 0.0
        )
    rate_scale = max(
        recharge_scale, well_scale, conductivity_scale, storage_scale, MIN_RATE_SCALE_M_S
    )
    return head_scale, rate_scale


def _fischer_burmeister(q_rate, gap, head_scale, rate_scale):
    """The NCP residual and its derivatives in gap and in rate.

    The surface gap is z_top - head (d gap / d head = -1), the bottom gap is
    head - z_bot (d gap / d head = +1); the callers apply that sign.
    """
    a = np.asarray(q_rate, dtype=float) / float(rate_scale)
    b = np.asarray(gap, dtype=float) / float(head_scale)
    radius = np.hypot(a, b)
    denominator = np.maximum(radius, FB_JACOBIAN_EPS)
    phi = radius - a - b
    dphi_dgap = (b / denominator - 1.0) / float(head_scale)
    dphi_dq = (a / denominator - 1.0) / float(rate_scale)
    return phi, dphi_dgap, dphi_dq


def _warm_start_q_ex(mesh: Mesh, step: Step, head0: np.ndarray) -> np.ndarray:
    """The positive q_ex warm start: the partition release at a shallow warm depth."""
    warm_depth = WARM_START_RELEASE_FRACTION * _head_scale_m(mesh)
    guess_step = dataclasses.replace(step, radius=warm_depth)
    if step.dt is not None:
        recharge = np.asarray(step.recharge, dtype=float)
        wells = np.asarray(step.wells, dtype=float)
        if not (np.any(recharge > 0.0) or np.any(wells > 0.0)):
            return np.zeros(mesh.n, dtype=float)
    excess = np.asarray(assemble(mesh, guess_step, head0).excess_rate, dtype=float)
    guess = np.maximum(excess, 0.0)
    mask = np.isfinite(np.asarray(step.prescribed, dtype=float))
    if np.any(mask):
        guess[mask] = 0.0
    return guess


def _clip_free_head_to_obstacles(
    mesh: Mesh, head: np.ndarray, prescribed_mask: np.ndarray
) -> np.ndarray:
    out = np.asarray(head, dtype=float).reshape(-1).copy()
    free = ~np.asarray(prescribed_mask, dtype=bool).reshape(-1)
    lower = np.asarray(mesh.z_bot, dtype=float).reshape(-1)
    upper = np.maximum(np.asarray(mesh.z_top, dtype=float).reshape(-1), lower)
    out[free] = np.clip(out[free], lower[free], upper[free])
    return out


def _activate_lower_obstacle(
    mesh: Mesh, head: np.ndarray, q_ex: np.ndarray, step: Step, prescribed_mask: np.ndarray
) -> np.ndarray:
    """Start on the lower obstacle where the free balance cannot dewater further."""
    out = np.asarray(head, dtype=float).reshape(-1).copy()
    free = ~np.asarray(prescribed_mask, dtype=bool).reshape(-1)
    if not np.any(free):
        return out
    bottom = np.asarray(mesh.z_bot, dtype=float).reshape(-1)
    trial = out.copy()
    trial[free] = bottom[free]
    asm = _assemble_zero_excess(mesh, step, trial)
    # the explicit q_ex enters the mixed balance as +A q_ex, as in the v2 assembly
    balance = np.asarray(asm.flow_residual, dtype=float) + mesh.area * q_ex
    active = free & (balance > 0.0)
    out[active] = bottom[active]
    return out


def _initial_q_dry(mesh: Mesh, step: Step, head: np.ndarray, q_ex: np.ndarray, mask) -> np.ndarray:
    """The warm-start dry deficit where the head sits on the bottom."""
    head = np.asarray(head, dtype=float).reshape(-1)
    dry_active = head <= np.asarray(mesh.z_bot, dtype=float).reshape(-1) + 1.0e-9
    asm = _assemble_zero_excess(mesh, step, head)
    deficit = np.divide(
        np.asarray(asm.flow_residual, dtype=float) + mesh.area * q_ex,
        mesh.area,
        out=np.zeros(mesh.n),
        where=mesh.area > 0.0,
    )
    q_dry = np.where(dry_active, np.maximum(deficit, 0.0), 0.0)
    q_dry[np.asarray(mask, dtype=bool).reshape(-1)] = 0.0
    return q_dry


def solve_complementarity_step(
    mesh: Mesh, step: Step, head0: np.ndarray, rt, on_iteration=None
) -> PetscResult:
    """The complementarity engine: SNES on the mixed (h, q_ex, q_dry) system."""
    del on_iteration
    PETSc = _require_petsc()
    index_dtype = np.dtype(PETSc.IntType)
    n = mesh.n
    n_unknowns = 3 * n
    head_scale, rate_scale = _complementarity_scales(mesh, step)
    prescribed = np.asarray(step.prescribed, dtype=float)
    mask = np.isfinite(prescribed)

    head_initial = np.asarray(head0, dtype=float).reshape(-1).copy()
    q_ex_initial = _warm_start_q_ex(mesh, step, head_initial)
    head_initial[mask] = prescribed[mask]
    q_ex_initial[mask] = 0.0
    head_initial = _clip_free_head_to_obstacles(mesh, head_initial, mask)
    head_initial = _activate_lower_obstacle(mesh, head_initial, q_ex_initial, step, mask)
    q_dry_initial = _initial_q_dry(mesh, step, head_initial, q_ex_initial, mask)
    state0 = np.concatenate((head_initial, q_ex_initial / rate_scale, q_dry_initial / rate_scale))

    def _assembly(head, q_ex, q_dry):
        asm = _assemble_zero_excess(mesh, step, head)
        # the explicit q_ex enters the balance in place of the partition release
        flow = np.asarray(asm.flow_residual, dtype=float) + mesh.area * np.asarray(
            q_ex, dtype=float
        )
        solver = flow.copy()
        flux = np.zeros(n, dtype=float)
        if np.any(mask):
            solver[mask] = head[mask] - prescribed[mask]
            flux[mask] = -flow[mask]
        correction = mesh.area * np.asarray(q_dry, dtype=float)
        correction[mask] = 0.0
        return Assembly(
            solver_residual=solver - correction,
            flow_residual=flow - correction,
            prescribed_flux=flux,
            internal_flux=asm.internal_flux,
            drain_flux=asm.drain_flux,
            excess_rate=np.asarray(q_ex, dtype=float),
            recharge=asm.recharge,
            wells=asm.wells,
        )

    solution = PETSc.Vec().createSeq(n_unknowns, comm=PETSc.COMM_SELF)
    residual_template = PETSc.Vec().createSeq(n_unknowns, comm=PETSc.COMM_SELF)
    matrix = PETSc.Mat().createAIJ([n_unknowns, n_unknowns], nnz=16, comm=PETSc.COMM_SELF)
    matrix.setUp()
    matrix.setOption(PETSc.Mat.Option.NEW_NONZERO_ALLOCATION_ERR, False)
    np.asarray(solution.getArray(), dtype=float)[:] = state0

    def _residual(_snes, state_vec, residual_vec) -> None:
        state = np.asarray(state_vec.getArray(readonly=True), dtype=float)
        head = state[:n]
        q_ex = state[n : 2 * n] * rate_scale
        q_dry = state[2 * n :] * rate_scale
        asm = _assembly(head, q_ex, q_dry)
        surface_gap = mesh.z_top - head
        bottom_gap = head - mesh.z_bot
        surface_phi, _, _ = _fischer_burmeister(q_ex, surface_gap, head_scale, rate_scale)
        bottom_phi, _, _ = _fischer_burmeister(q_dry, bottom_gap, head_scale, rate_scale)
        out = np.asarray(residual_vec.getArray(), dtype=float)
        out[:n] = asm.solver_residual
        out[n : 2 * n] = surface_phi
        out[2 * n :] = bottom_phi
        if np.any(mask):
            out[n : 2 * n][mask] = state[n : 2 * n][mask]
            out[2 * n :][mask] = state[2 * n :][mask]

    def _jacobian(_snes, state_vec, jac, preconditioner) -> None:
        state = np.asarray(state_vec.getArray(readonly=True), dtype=float)
        head = state[:n]
        q_ex = state[n : 2 * n] * rate_scale
        q_dry = state[2 * n :] * rate_scale
        _, dphi_surface_dgap, dphi_surface_dq = _fischer_burmeister(
            q_ex, mesh.z_top - head, head_scale, rate_scale
        )
        _, dphi_bottom_dgap, dphi_bottom_dq = _fischer_burmeister(
            q_dry, head - mesh.z_bot, head_scale, rate_scale
        )
        # surface gap = z_top - head, bottom gap = head - z_bot
        dphi_surface_dh = -dphi_surface_dgap
        dphi_bottom_dh = dphi_bottom_dgap
        base_data, base_rows, base_cols = base_jacobian(mesh, step, head)
        free_rows = np.flatnonzero(~mask).astype(int)
        arange_n = np.arange(n, dtype=int)
        surface_q_data = np.asarray(dphi_surface_dq, dtype=float) * rate_scale
        dry_q_data = np.asarray(dphi_bottom_dq, dtype=float) * rate_scale
        if np.any(mask):
            surface_q_data = surface_q_data.copy()
            surface_q_data[mask] = 1.0
            dry_q_data = dry_q_data.copy()
            dry_q_data[mask] = 1.0
        data = np.concatenate(
            (
                np.asarray(base_data, dtype=float).reshape(-1),
                (mesh.area * rate_scale)[free_rows],
                (-mesh.area * rate_scale)[free_rows],
                np.asarray(dphi_surface_dh, dtype=float)[free_rows],
                surface_q_data,
                np.asarray(dphi_bottom_dh, dtype=float)[free_rows],
                dry_q_data,
            )
        )
        rows = np.concatenate(
            (
                np.asarray(base_rows, dtype=int).reshape(-1),
                free_rows,
                free_rows,
                free_rows + n,
                arange_n + n,
                free_rows + 2 * n,
                arange_n + 2 * n,
            )
        )
        cols = np.concatenate(
            (
                np.asarray(base_cols, dtype=int).reshape(-1),
                free_rows + n,
                free_rows + 2 * n,
                free_rows,
                arange_n + n,
                free_rows,
                arange_n + 2 * n,
            )
        )
        _set_jacobian_csr((jac, preconditioner), (data, rows, cols), n_unknowns, index_dtype)

    snes = PETSc.SNES().create(comm=PETSc.COMM_SELF)
    snes.setFunction(_residual, residual_template)
    snes.setJacobian(_jacobian, matrix, matrix)
    _configure_snes_direct(PETSc, snes, tol=rt.tol, max_iterations=rt.max_iterations)
    snes.solve(None, solution)

    state = np.asarray(solution.getArray(readonly=True), dtype=float).copy()
    head = state[:n].copy()
    q_ex = state[n : 2 * n] * rate_scale
    q_dry = state[2 * n :] * rate_scale
    if np.any(mask):
        head[mask] = prescribed[mask]
        q_ex[mask] = 0.0
        q_dry[mask] = 0.0
    asm = _assembly(head, q_ex, q_dry)
    surface_phi, _, _ = _fischer_burmeister(q_ex, mesh.z_top - head, head_scale, rate_scale)
    bottom_phi, _, _ = _fischer_burmeister(q_dry, head - mesh.z_bot, head_scale, rate_scale)
    if np.any(mask):
        surface_phi = np.asarray(surface_phi, dtype=float).copy()
        bottom_phi = np.asarray(bottom_phi, dtype=float).copy()
        surface_phi[mask] = 0.0
        bottom_phi[mask] = 0.0
    full = np.concatenate((asm.solver_residual, surface_phi, bottom_phi))
    res_norm = _residual_norm_inf(full)
    reason = int(snes.getConvergedReason())
    label = _snes_reason_label(reason)
    text = (
        f"petsc SNES converged reason {reason} ({label})"
        if reason > 0
        else f"petsc SNES failed reason {reason} ({label})"
    )
    converged = bool(reason > 0) and res_norm <= rt.tol
    if reason > 0 and not converged:
        text = (
            f"{text}; full_residual_inf={res_norm:.3e} still exceeds tol_residual_inf={rt.tol:.3e}"
        )
    return PetscResult(head, asm, converged, int(snes.getIterationNumber()), res_norm, text, q_dry)


def solve_partition_step(
    mesh: Mesh, step: Step, head0: np.ndarray, rt, on_iteration=None
) -> SolveResult:
    """The regularized_partition engine: SNES newtonls on the head-only system."""
    del on_iteration
    PETSc = _require_petsc()
    index_dtype = np.dtype(PETSc.IntType)
    n = mesh.n
    if step.dt is None:
        head0 = interiorize_initial_guess(mesh, head0)
    else:
        head0 = np.asarray(head0, dtype=float).reshape(-1).copy()
    initial_norm = _residual_norm_inf(residual(mesh, step, head0))

    solution = PETSc.Vec().createSeq(n, comm=PETSc.COMM_SELF)
    residual_template = PETSc.Vec().createSeq(n, comm=PETSc.COMM_SELF)
    matrix = PETSc.Mat().createAIJ([n, n], nnz=12, comm=PETSc.COMM_SELF)
    matrix.setUp()
    matrix.setOption(PETSc.Mat.Option.NEW_NONZERO_ALLOCATION_ERR, False)
    np.asarray(solution.getArray(), dtype=float)[:] = head0

    def _residual(_snes, state_vec, residual_vec) -> None:
        head = np.asarray(state_vec.getArray(readonly=True), dtype=float)
        np.asarray(residual_vec.getArray(), dtype=float)[:] = residual(mesh, step, head)

    def _jacobian(_snes, state_vec, jac, preconditioner) -> None:
        head = np.asarray(state_vec.getArray(readonly=True), dtype=float)
        data, rows, cols = jacobian(mesh, step, head)
        indptr, indices, values = _coo_to_csr(n, n, rows, cols, data, index_dtype)
        res_norm = _residual_norm_inf(residual(mesh, step, head))
        shift = jacobian_shift(_csr_diagonal(indptr, indices, values, n), res_norm, initial_norm)
        for matrix in (jac,) if jac is preconditioner else (jac, preconditioner):
            matrix.zeroEntries()
            if values.size != 0:
                matrix.setValuesCSR(indptr, indices, values)
            matrix.assemble()
            if shift > 0.0:
                matrix.shift(float(shift))

    snes = PETSc.SNES().create(comm=PETSc.COMM_SELF)
    snes.setFunction(_residual, residual_template)
    snes.setJacobian(_jacobian, matrix, matrix)
    _configure_snes_direct(PETSc, snes, tol=rt.tol, max_iterations=rt.max_iterations)
    snes.solve(None, solution)

    head = np.asarray(solution.getArray(readonly=True), dtype=float).copy()
    asm = assemble(mesh, step, head)
    res_norm = _residual_norm_inf(asm.solver_residual)
    reason = int(snes.getConvergedReason())
    label = _snes_reason_label(reason)
    text = (
        f"petsc SNES converged reason {reason} ({label})"
        if reason > 0
        else f"petsc SNES failed reason {reason} ({label})"
    )
    converged = bool(reason > 0) and res_norm <= rt.tol
    if reason > 0 and not converged:
        text = f"{text}; residual_inf={res_norm:.3e} still exceeds tol_residual_inf={rt.tol:.3e}"
    return SolveResult(head, asm, converged, int(snes.getIterationNumber()), res_norm, text)


# PETSc is not thread safe in a default build: two runs in two threads take turns.
_PETSC_LOCK = threading.Lock()


def solve_step(mesh: Mesh, step: Step, head0: np.ndarray, rt, on_iteration=None) -> SolveResult:
    """The "petsc" engine of `NEWTON_ENGINES`: dispatch on the resolved surface model."""
    settings = getattr(rt, "petsc", None)
    if settings is None:
        raise SolverError(
            "the petsc engine needs its resolved settings on the runtime; build the "
            "solver with solve(model, 'boussinesq', options, call)",
            code="E407",
        )
    with _PETSC_LOCK:
        return _solve_locked(mesh, step, head0, rt, settings, on_iteration)


def _solve_locked(mesh: Mesh, step: Step, head0: np.ndarray, rt, settings, on_iteration):
    """Dispatch on the resolved surface model, under the PETSc lock."""
    if settings.surface == "regularized_partition":
        return solve_partition_step(mesh, step, head0, rt, on_iteration)
    if settings.surface == "complementarity":
        return solve_complementarity_step(mesh, step, head0, rt, on_iteration)
    if settings.surface == "vi_obstacle":
        return solve_vi_obstacle_step(mesh, step, head0, rt, on_iteration)
    if settings.surface == "ts_vi_obstacle":
        return solve_ts_vi_obstacle_step(mesh, step, head0, rt, on_iteration)
    raise SolverError(
        f"solver.boussinesq.surface_interaction_model = {settings.surface!r} is not a "
        "PETSc surface model; expected 'regularized_partition', 'complementarity', "
        "'vi_obstacle' or 'ts_vi_obstacle'",
        code="E407",
    )
