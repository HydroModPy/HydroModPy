"""Numerical core of the Boussinesq solver: residual, Jacobian, damped Newton, continuation.

The equation solved on each cell of a triangle mesh, one unknown per cell, the head h:

    Sy dV(h)/dt + sum_e Q_e(h) + drain(h) + A q_ex(h) - A rch - wells = 0

with V = A Sy max(h - z_bottom, 0) the drainable volume, Q_e = -tau (h_b - h_a) the flux of
interior edge e from cell a to cell b, tau = K_harm 0.5 (b_a + b_b) L / d the edge
conductance with the harmonic K and the arithmetic saturated thickness
b = clip(h - z_bottom, 0, z_top - z_bottom), the drain C max(h - z_top, 0) one-way, and
q_ex = exp(-depth / r) max(lateral inflow + recharge + wells, 0) / A the regularized
partition release at the land surface. Dirichlet cells carry an identity row and their
flux is exported as the constant-head term. All quantities are SI: m, s, m3/s, m/s.

`Mesh` holds the solver arrays and `Step` the forcing of one period or step; both are
frozen dataclasses of plain numpy arrays. The residual is vectorized over the edges (the
v2 loops over ``range(n_edges)`` compute the same sums in the same edge order); the
Jacobian is the semi-analytic one of the v2 (operator_triplets + partition_triplets),
vectorized as COO triplets. The Newton loop is the v2 damped Newton with the halving
line search, and `solve_with_continuation` the v2 release-depth ladder.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass

import numpy as np

MIN_DISTANCE_M = 1.0e-12
"""Least edge distance used in a conductance, as in the v2."""

SURFACE_TOLERANCE_M = 1.0e-9
"""A steady initial head this close to the top or bottom is moved to the midpoint."""

MIN_JACOBIAN_SHIFT = 1.0e-8
JACOBIAN_SHIFT_FACTOR = 0.2
RELEASE_DEPTH_LADDER = (16.0, 8.0, 4.0, 2.0, 1.0)
"""Release-depth factors of the continuation ladder, as in the v2."""


@dataclass(frozen=True)
class Mesh:
    """The solver arrays of one triangle mesh, all read-only plain numpy arrays."""

    area: np.ndarray  # (n,) m2, cell areas
    centres: np.ndarray  # (n, 2) m, cell centres (the vertex mean on a triangle mesh)
    z_top: np.ndarray  # (n,) m, land surface, the top of the aquifer
    z_bot: np.ndarray  # (n,) m, aquifer bottom
    K: np.ndarray  # (n,) m/s, hydraulic conductivity
    Sy: np.ndarray  # (n,) -, storage coefficient, 0 in a steady run
    ea: np.ndarray  # (E,) int64, first cell of each edge
    eb: np.ndarray  # (E,) int64, second cell, -1 on the domain boundary
    length: np.ndarray  # (E,) m, edge length
    dist: np.ndarray  # (E,) m, centre-to-centre inside, midpoint-to-owner outside
    dist_mid_a: np.ndarray  # (E,) m, midpoint to the centre of cell a
    dist_mid_b: np.ndarray  # (E,) m, midpoint to the centre of cell b, NaN on the boundary
    bed: float  # m, bed thickness of a drain conductance derived from K

    @property
    def n(self) -> int:
        return int(self.area.size)

    @property
    def E(self) -> int:
        return int(self.ea.size)

    @property
    def inner(self) -> np.ndarray:
        """The interior edges, the ones with two cells."""
        return self.eb >= 0


@dataclass(frozen=True)
class Step:
    """The forcing of one period (steady) or one backward-Euler step (transient)."""

    recharge: np.ndarray  # (n,) m/s
    wells: np.ndarray  # (n,) m3/s, negative pumps
    prescribed: np.ndarray  # (n,) m, NaN on a free cell, the Dirichlet head else
    drain: np.ndarray  # (n,) m2/s, the conductance each cell takes
    dt: float | None  # s, None in a steady solve
    head_prev: np.ndarray  # (n,) m, the head at the start of the step
    radius: float  # m, the release depth of the regularized partition
    boundary_head: np.ndarray | None = None  # (E,) m, NaN where no edge Dirichlet


@dataclass(frozen=True)
class Assembly:
    """One residual evaluation and the fluxes the run exports."""

    solver_residual: np.ndarray  # (n,) m3/s, identity rows on Dirichlet cells
    flow_residual: np.ndarray  # (n,) m3/s, the raw balance before the Dirichlet rows
    prescribed_flux: np.ndarray  # (n,) m3/s, what the Dirichlet cells exchange, 0 elsewhere
    internal_flux: np.ndarray  # (E,) m3/s, a -> b on interior edges
    drain_flux: np.ndarray  # (n,) m3/s, positive when leaving
    excess_rate: np.ndarray  # (n,) m/s, the surface release
    recharge: np.ndarray  # (n,) m/s, zero on Dirichlet cells
    wells: np.ndarray  # (n,) m3/s, zero on Dirichlet cells


@dataclass(frozen=True)
class SolveResult:
    """What one nonlinear solve returns."""

    head: np.ndarray  # (n,) m
    assembly: Assembly
    converged: bool
    iterations: int
    residual_norm: float  # inf norm of the solver residual, m3/s
    reason: str


def _thickness(mesh: Mesh, head: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """The saturated thickness b(h) and its derivative, both clipped to the column."""
    max_th = np.maximum(mesh.z_top - mesh.z_bot, 0.0)
    raw = head - mesh.z_bot
    return np.clip(raw, 0.0, max_th), ((raw > 0.0) & (raw < max_th)).astype(float)


def _harmonic(ka: np.ndarray, kc: np.ndarray) -> np.ndarray:
    """The harmonic mean of K on the interior edges, 0 where a side is not positive."""
    with np.errstate(divide="ignore", invalid="ignore"):
        both = (ka > 0.0) & (kc > 0.0)
        return np.where(both, 2.0 / (1.0 / ka + 1.0 / kc), 0.0)


def _interior(
    mesh: Mesh, head: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """(a, c, tau, q) of the interior edges, q = -tau (h_c - h_a) from a to c.

    tau keeps the v2 multiplication order, ((K_harm b_edge) L) / d, so the same head
    gives the same bits.
    """
    inner = mesh.inner
    a, c = mesh.ea[inner], mesh.eb[inner]
    b, _ = _thickness(mesh, head)
    kh = _harmonic(mesh.K[a], mesh.K[c])
    tau = (
        (kh * 0.5 * (b[a] + b[c]))
        * mesh.length[inner]
        / np.maximum(mesh.dist[inner], MIN_DISTANCE_M)
    )
    return a, c, tau, -tau * (head[c] - head[a])


def _accumulate(mesh: Mesh, a: np.ndarray, c: np.ndarray, q: np.ndarray) -> np.ndarray:
    """The cell accumulation of the interior fluxes, in the v2 edge order.

    The v2 loops over the edges adding +q to cell a then -q to cell b of each edge; the
    interleaved np.add.at applies the same operations in the same order.
    """
    cells = np.empty(2 * a.size, dtype=np.int64)
    values = np.empty(2 * a.size, dtype=float)
    cells[0::2], cells[1::2] = a, c
    values[0::2], values[1::2] = q, -q
    out = np.zeros(mesh.n, dtype=float)
    np.add.at(out, cells, values)
    return out


def _boundary_edges(mesh: Mesh, head: np.ndarray, boundary_head: np.ndarray | None):
    """The one-sided Dirichlet fluxes of the edges that carry a head.

    Returns (lateral_add, triplet_rows, triplet_data) where lateral_add accumulates into
    the cell residual and the triplets are the diagonal derivatives of the edge fluxes.
    """
    n = mesh.n
    if boundary_head is None or not np.any(np.isfinite(boundary_head)):
        return np.zeros(n), np.zeros(0, dtype=int), np.zeros(0)
    bh = np.asarray(boundary_head, dtype=float)
    on = np.isfinite(bh)
    b, db = _thickness(mesh, head)
    coeff_a = (
        np.maximum(mesh.K[mesh.ea], 0.0) * mesh.length / np.maximum(mesh.dist_mid_a, MIN_DISTANCE_M)
    )
    tau_a = coeff_a * b[mesh.ea]
    flux_a = -tau_a * (bh - head[mesh.ea])
    lateral = np.bincount(mesh.ea[on], weights=flux_a[on], minlength=n)
    rows_a = mesh.ea[on]
    der_a = tau_a - coeff_a * db[mesh.ea] * (bh - head[mesh.ea])
    inner_on = on & mesh.inner
    coeff_b = (
        np.maximum(mesh.K[mesh.eb], 0.0)
        * mesh.length
        / np.maximum(np.where(mesh.inner, mesh.dist_mid_b, MIN_DISTANCE_M), MIN_DISTANCE_M)
    )
    tau_b = coeff_b * b[mesh.eb]
    flux_b = -tau_b * (bh - head[mesh.eb])
    take = inner_on & (tau_b > 0.0)
    lateral = lateral + np.bincount(mesh.eb[take], weights=flux_b[take], minlength=n)
    der_b = tau_b - coeff_b * db[mesh.eb] * (bh - head[mesh.eb])
    rows = np.concatenate([rows_a, mesh.eb[take]])
    data = np.concatenate([der_a[on], der_b[take]])
    return lateral, rows, data


def _lateral(
    mesh: Mesh, head: np.ndarray, boundary_head: np.ndarray | None
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """The lateral inflow residual and the triplets of its Jacobian.

    Returns (lateral, a, c, lat_data, lat_rows, lat_cols): the interior edges contribute
    the four flux derivatives per edge, the Dirichlet edges their diagonal ones.
    """
    a, c, tau, q = _interior(mesh, head)
    lateral = _accumulate(mesh, a, c, q)
    bh_lateral, bh_rows, bh_data = _boundary_edges(mesh, head, boundary_head)
    lateral = lateral + bh_lateral
    b, db = _thickness(mesh, head)
    # the Jacobian tau keeps the v2 operator_triplets order, ((K L) / d) b_edge, which
    # differs from the flux tau in the last ulp
    scale = (
        _harmonic(mesh.K[a], mesh.K[c])
        * mesh.length[mesh.inner]
        / np.maximum(mesh.dist[mesh.inner], MIN_DISTANCE_M)
    )
    tau = scale * 0.5 * (b[a] + b[c])
    dh = head[c] - head[a]
    d_flux_a = tau - 0.5 * scale * db[a] * dh
    d_flux_c = -tau - 0.5 * scale * db[c] * dh
    # per-edge interleaved order, the one the v2 appends edge by edge, so the sparse
    # duplicate summation runs in the same order and the matrix keeps the same bits
    lat_data = np.stack([d_flux_a, d_flux_c, -d_flux_a, -d_flux_c], axis=1).ravel()
    lat_rows = np.stack([a, a, c, c], axis=1).ravel()
    lat_cols = np.stack([a, c, a, c], axis=1).ravel()
    if bh_rows.size:
        lat_data = np.concatenate([lat_data, bh_data])
        lat_rows = np.concatenate([lat_rows, bh_rows])
        lat_cols = np.concatenate([lat_cols, bh_rows])
    return lateral, a, c, lat_data, lat_rows, lat_cols


def _surface_input(mesh: Mesh, step: Step, mask: np.ndarray) -> np.ndarray:
    """The recharge plus the wells per unit area, zero on the Dirichlet cells."""
    recharge = np.where(mask, 0.0, np.asarray(step.recharge, dtype=float))
    wells = np.where(mask, 0.0, np.asarray(step.wells, dtype=float))
    area = mesh.area
    return (
        recharge + np.divide(wells, area, out=np.zeros(mesh.n), where=area > 0.0),
        recharge,
        wells,
    )


def _share(mesh: Mesh, head: np.ndarray, radius: float) -> tuple[np.ndarray, np.ndarray]:
    """The release share exp(-depth / r) and its derivative with head."""
    max_th = np.maximum(mesh.z_top - mesh.z_bot, 0.0)
    raw = head - mesh.z_bot
    depth = max_th - np.clip(raw, 0.0, max_th)
    share = np.exp(-depth / float(radius))
    dshare = np.where((raw > 0.0) & (raw < max_th), share / float(radius), 0.0)
    return share, dshare


def assemble(mesh: Mesh, step: Step, head: np.ndarray) -> Assembly:
    """Evaluate the residual and every flux the run exports at one candidate head."""
    h = np.asarray(head, dtype=float).reshape(-1)
    prescribed = np.asarray(step.prescribed, dtype=float)
    mask = np.isfinite(prescribed)
    he = np.where(mask, prescribed, h)

    lateral, a, c, _, _, _ = _lateral(mesh, he, step.boundary_head)
    internal_flux = np.zeros(mesh.E, dtype=float)
    _, _, _, q = _interior(mesh, he)
    internal_flux[mesh.inner] = q

    surface_input, recharge, wells = _surface_input(mesh, step, mask)
    area = mesh.area
    balance = np.divide(-lateral, area, out=np.zeros(mesh.n), where=area > 0.0) + surface_input
    share, _ = _share(mesh, he, step.radius)
    excess = np.where(mask, 0.0, share * np.maximum(balance, 0.0))

    cond = np.asarray(step.drain, dtype=float)
    derived = mesh.K * area / float(mesh.bed)
    eff = np.where(cond > 0.0, cond, derived)
    drain_flux = np.where(mask, 0.0, eff * np.maximum(he - mesh.z_top, 0.0))

    # the v2 adds the terms one at a time in this order, the temporal one first; keep it
    # so the same head gives the same bits
    if step.dt is not None:
        storage = area * mesh.Sy * np.maximum(he - mesh.z_bot, 0.0)
        storage_prev = (
            area * mesh.Sy * np.maximum(np.asarray(step.head_prev, dtype=float) - mesh.z_bot, 0.0)
        )
        raw_res = (storage - storage_prev) / float(step.dt) + lateral
    else:
        raw_res = lateral
    raw_res = raw_res + drain_flux
    raw_res = raw_res + area * excess
    raw_res = raw_res - area * recharge
    raw_res = raw_res - wells

    solver = raw_res.copy()
    prescribed_flux = np.zeros(mesh.n, dtype=float)
    if np.any(mask):
        prescribed_flux[mask] = -raw_res[mask]
        solver[mask] = h[mask] - prescribed[mask]
    return Assembly(
        solver_residual=solver,
        flow_residual=raw_res,
        prescribed_flux=prescribed_flux,
        internal_flux=internal_flux,
        drain_flux=drain_flux,
        excess_rate=excess,
        recharge=recharge,
        wells=wells,
    )


def residual(mesh: Mesh, step: Step, head: np.ndarray) -> np.ndarray:
    """The solver residual at one head: the balance, identity rows on Dirichlet cells."""
    return assemble(mesh, step, head).solver_residual


def _prescribed_rows_cols(
    data: list[np.ndarray], rows: list[np.ndarray], cols: list[np.ndarray], mask: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Concatenate the triplet lists, zero the Dirichlet rows and columns, add identity."""
    all_data = np.concatenate(data)
    all_rows = np.concatenate(rows).astype(int)
    all_cols = np.concatenate(cols).astype(int)
    if np.any(mask):
        p = np.flatnonzero(mask)
        keep = ~np.isin(all_rows, p) & ~np.isin(all_cols, p)
        all_data = np.concatenate([all_data[keep], np.ones(p.size)])
        all_rows = np.concatenate([all_rows[keep], p])
        all_cols = np.concatenate([all_cols[keep], p])
    return all_data, all_rows, all_cols


def base_jacobian(
    mesh: Mesh, step: Step, head: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """The base Jacobian at one head: storage, interior flux, edge Dirichlet, drain, identity.

    The v2 semi-analytic base triplets (operator_triplets), vectorized, with the
    Dirichlet rows and columns zeroed and replaced by identity.
    """
    h = np.asarray(head, dtype=float).reshape(-1)
    prescribed = np.asarray(step.prescribed, dtype=float)
    mask = np.isfinite(prescribed)
    he = np.where(mask, prescribed, h)
    b, db = _thickness(mesh, he)

    data: list[np.ndarray] = []
    rows: list[np.ndarray] = []
    cols: list[np.ndarray] = []

    def diag(values: np.ndarray) -> None:
        v = np.asarray(values, dtype=float)
        keep = np.flatnonzero(v != 0.0)
        if keep.size:
            data.append(v[keep])
            rows.append(keep)
            cols.append(keep.copy())

    if step.dt is not None:
        diag(mesh.area * mesh.Sy * (he - mesh.z_bot > 0.0).astype(float) / float(step.dt))

    lateral, _, _, lat_data, lat_rows, lat_cols = _lateral(mesh, he, step.boundary_head)
    data.append(lat_data)
    rows.append(lat_rows)
    cols.append(lat_cols)

    cond = np.asarray(step.drain, dtype=float)
    derived = mesh.K * mesh.area / float(mesh.bed)
    eff = np.where(cond > 0.0, cond, derived)
    diag(np.where(he >= mesh.z_top, eff, 0.0))

    return _prescribed_rows_cols(data, rows, cols, mask)


def partition_jacobian(
    mesh: Mesh, step: Step, head: np.ndarray, lateral: np.ndarray, lat_triplets
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """The analytic Jacobian of the regularized-partition release, as COO triplets.

    The v2 partition_triplets, vectorized: the lateral block scaled by -share on the
    ramp rows, plus the local diagonal of the release share.
    """
    h = np.asarray(head, dtype=float).reshape(-1)
    prescribed = np.asarray(step.prescribed, dtype=float)
    mask = np.isfinite(prescribed)
    he = np.where(mask, prescribed, h)
    n = mesh.n
    lat_data, lat_rows, lat_cols = lat_triplets
    surface_input, _, _ = _surface_input(mesh, step, mask)
    area = mesh.area
    balance = np.divide(-lateral, area, out=np.zeros(n), where=area > 0.0) + surface_input
    share, dshare = _share(mesh, he, step.radius)
    active = (balance > 0.0) & ~mask
    ramp = np.where(active, balance, 0.0)
    row_scaling = -np.where(active, share, 0.0)
    data = np.concatenate([lat_data * row_scaling[lat_rows], area * ramp * dshare])
    rows = np.concatenate([lat_rows, np.arange(n)])
    cols = np.concatenate([lat_cols, np.arange(n)])
    if np.any(mask):
        keep = ~np.isin(rows, np.flatnonzero(mask))
        data, rows, cols = data[keep], rows[keep], cols[keep]
    return data, rows.astype(int), cols.astype(int)


def jacobian(mesh: Mesh, step: Step, head: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """The full semi-analytic Jacobian at one head: base plus the partition release block."""
    h = np.asarray(head, dtype=float).reshape(-1)
    prescribed = np.asarray(step.prescribed, dtype=float)
    mask = np.isfinite(prescribed)
    he = np.where(mask, prescribed, h)
    lateral, _, _, lat_data, lat_rows, lat_cols = _lateral(mesh, he, step.boundary_head)
    base = base_jacobian(mesh, step, head)
    part = partition_jacobian(mesh, step, head, lateral, (lat_data, lat_rows, lat_cols))
    data = np.concatenate([base[0], part[0]])
    rows = np.concatenate([base[1], part[1]])
    cols = np.concatenate([base[2], part[2]])
    return data, rows, cols


def newton(
    mesh: Mesh,
    step: Step,
    head0: np.ndarray,
    *,
    tol: float,
    max_iterations: int,
    min_damping: float = 1.0e-4,
    line_search_norm=None,
    linear_solve=None,
    jacobian_fn=None,
    label: str = "Newton",
    on_iteration=None,
) -> SolveResult:
    """The damped Newton of the v2: halving line search on the given norm, inf-norm test.

    `linear_solve(triplets, rhs, residual_norm, initial_norm)` returns the Newton step and
    may raise RuntimeError; `on_iteration(k, head, residual)` observes each iteration.
    """
    norm = line_search_norm or (lambda r: float(np.linalg.norm(r, ord=np.inf)))
    head = np.asarray(head0, dtype=float).reshape(-1).copy()
    asm = assemble(mesh, step, head)
    res = asm.solver_residual
    res_norm = float(np.linalg.norm(res, ord=np.inf))
    initial_norm = res_norm
    if res_norm <= float(tol):
        return SolveResult(
            head, asm, True, 0, res_norm, "initial residual already satisfies the tolerance"
        )
    merit = float(norm(res))
    reason = f"{label} max_iterations reached before the residual tolerance"
    for iteration in range(1, int(max_iterations) + 1):
        triplets = (jacobian_fn or jacobian)(mesh, step, head)
        try:
            delta = np.asarray(
                linear_solve(triplets, -res, res_norm, initial_norm), dtype=float
            ).reshape(-1)
        except RuntimeError:
            reason = f"{label} Jacobian solve failed"
            break
        damping = 1.0
        accepted = False
        while damping >= float(min_damping):
            candidate = head + damping * delta
            cand_asm = assemble(mesh, step, candidate)
            cand_res = cand_asm.solver_residual
            cand_merit = float(norm(cand_res))
            if cand_merit < merit or damping <= float(min_damping):
                head, asm, res = candidate, cand_asm, cand_res
                res_norm = float(np.linalg.norm(res, ord=np.inf))
                merit = cand_merit
                accepted = True
                break
            damping *= 0.5
        if on_iteration is not None:
            on_iteration(iteration, head, res)
        if not accepted:
            reason = f"{label} line search failed to reduce the residual"
            break
        if res_norm <= float(tol):
            return SolveResult(
                head, asm, True, iteration, res_norm, f"{label} residual tolerance reached"
            )
    return SolveResult(head, asm, False, int(max_iterations), res_norm, reason)


def interiorize_initial_guess(mesh: Mesh, head: np.ndarray) -> np.ndarray:
    """Move initial heads sitting exactly on the top or bottom to the cell midpoint."""
    h = np.asarray(head, dtype=float).reshape(-1).copy()
    on_surface = (h >= mesh.z_top - SURFACE_TOLERANCE_M) | (h <= mesh.z_bot + SURFACE_TOLERANCE_M)
    h[on_surface] = 0.5 * (mesh.z_top[on_surface] + mesh.z_bot[on_surface])
    return h


def jacobian_shift(diagonal: np.ndarray, residual_norm: float, initial_norm: float) -> float:
    """One adaptive diagonal shift for a singular sparse Newton system, as in the v2."""
    d = np.abs(np.asarray(diagonal, dtype=float).reshape(-1))
    positive = d[d > 0.0]
    if positive.size == 0:
        return MIN_JACOBIAN_SHIFT
    scale = min(max(residual_norm / max(initial_norm, MIN_JACOBIAN_SHIFT), 0.0), 1.0)
    return max(MIN_JACOBIAN_SHIFT, JACOBIAN_SHIFT_FACTOR * float(np.median(positive)) * scale)


def solve_with_continuation(
    solve, mesh: Mesh, step: Step, head0: np.ndarray, direct: SolveResult
) -> SolveResult:
    """Retry a failed solve down the release-depth ladder, as in the v2.

    Each rung starts from the head of the last rung that converged; only the last rung,
    at the depth the run asks for, can be the answer, so a directly converged solve never
    comes here and the answer does not depend on the ladder.
    """
    guess = np.asarray(head0, dtype=float)
    result = direct
    for factor in RELEASE_DEPTH_LADDER:
        rung = dataclasses.replace(step, radius=float(step.radius) * factor)
        result = solve(mesh, rung, guess)
        if result.converged:
            guess = result.head
    return result if result.converged else direct


FD_REL_STEP = 1.0e-7
"""Relative step of the finite-difference Jacobians, the v2 fd_rel_step."""


def coupling_rows_by_column(mesh: Mesh) -> tuple[np.ndarray, ...]:
    """The residual rows that can depend on each head unknown: the cell and its neighbours."""
    coupling: list[set[int]] = [{i} for i in range(mesh.n)]
    inner = mesh.inner
    for owner, neighbour in zip(mesh.ea[inner].tolist(), mesh.eb[inner].tolist(), strict=True):
        coupling[owner].add(neighbour)
        coupling[neighbour].add(owner)
    return tuple(np.asarray(sorted(rows), dtype=int) for rows in coupling)


def color_columns_by_row_overlap(rows_by_col: tuple[np.ndarray, ...]) -> tuple[np.ndarray, ...]:
    """Group the columns whose row supports do not overlap, the v2 greedy coloring."""
    n_cols = len(rows_by_col)
    row_to_cols: dict[int, list[int]] = {}
    for col, raw_rows in enumerate(rows_by_col):
        for row in np.asarray(raw_rows, dtype=int).tolist():
            row_to_cols.setdefault(row, []).append(col)
    neighbours: list[set[int]] = [set() for _ in range(n_cols)]
    for cols in row_to_cols.values():
        if len(cols) <= 1:
            continue
        for col in cols:
            neighbours[col].update(other for other in cols if other != col)
    order = sorted(range(n_cols), key=lambda col: (-len(neighbours[col]), col))
    color_by_col = [-1] * n_cols
    for col in order:
        forbidden = {color_by_col[other] for other in neighbours[col] if color_by_col[other] >= 0}
        color = 0
        while color in forbidden:
            color += 1
        color_by_col[col] = color
    groups: list[list[int]] = [[] for _ in range(max(color_by_col) + 1)]
    for col, color in enumerate(color_by_col):
        groups[color].append(col)
    return tuple(np.asarray(group, dtype=int) for group in groups)


def fd_step_of(head: np.ndarray, col: int, rel_step: float) -> float:
    """The forward-difference step of one column: rel_step times max(1, |h_col|)."""
    return rel_step * max(1.0, abs(float(head[col])))


def dense_fd_jacobian(
    mesh: Mesh, step: Step, head: np.ndarray, res0: np.ndarray, rel_step: float = FD_REL_STEP
) -> np.ndarray:
    """The dense forward-difference Jacobian of the solver residual, the v2 `local` engine."""
    h = np.asarray(head, dtype=float).reshape(-1)
    n = h.size
    jac = np.zeros((n, n), dtype=float)
    for col in range(n):
        step_h = fd_step_of(h, col, rel_step)
        perturbed = h.copy()
        perturbed[col] += step_h
        jac[:, col] = (residual(mesh, step, perturbed) - res0) / step_h
    return jac


def colored_fd_saturation_triplets(
    mesh: Mesh,
    step: Step,
    head: np.ndarray,
    rows_by_col: tuple[np.ndarray, ...],
    column_groups: tuple[np.ndarray, ...],
    rel_step: float = FD_REL_STEP,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """The graph-colored finite-difference Jacobian of area * q_ex, the v2 sparse engine.

    Each color group is perturbed in one residual evaluation; the rows kept are the
    coupling stencil of each column. The Dirichlet rows are dropped by the caller.
    """
    h = np.asarray(head, dtype=float).reshape(-1)
    base = mesh.area * assemble(mesh, step, h).excess_rate
    data_parts: list[np.ndarray] = []
    row_parts: list[np.ndarray] = []
    col_parts: list[np.ndarray] = []
    for group in column_groups:
        group = np.asarray(group, dtype=int)
        if group.size == 0:
            continue
        perturbed = h.copy()
        steps = {}
        for col in group.tolist():
            step_h = fd_step_of(h, col, rel_step)
            perturbed[col] += step_h
            steps[col] = step_h
        perturbed_res = mesh.area * assemble(mesh, step, perturbed).excess_rate
        for col in group.tolist():
            active_rows = np.asarray(rows_by_col[col], dtype=int)
            values = (perturbed_res[active_rows] - base[active_rows]) / steps[col]
            data_parts.append(values.astype(float))
            row_parts.append(active_rows)
            col_parts.append(np.full(active_rows.size, col, dtype=int))
    if not data_parts:
        return np.zeros(0), np.zeros(0, dtype=int), np.zeros(0, dtype=int)
    return np.concatenate(data_parts), np.concatenate(row_parts), np.concatenate(col_parts)


def drop_prescribed_rows(
    triplets, prescribed: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Remove the triplet rows of the Dirichlet cells from a triplet set."""
    data, rows, cols = triplets
    keep = ~np.isin(rows, np.flatnonzero(np.isfinite(prescribed)))
    return data[keep], rows[keep], cols[keep]
