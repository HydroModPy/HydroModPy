"""Steady 1D Dupuit seepage limit on a plane hillslope and its K/R invariance (400 x 25 m).

A plane land surface z_top(d) = s * d sits over a flat impermeable base z_b = 0 m, where
d = L - x is the distance upslope from the toe (L = 400 m, width W = 25 m, slope s = 0.02).
Both ends are no-flow boundaries (the divide at d = L and zero saturated thickness at d = 0).
Uniform recharge R enters at the top, and every cell drains at the ground with conductance
C = K * area / b (b = 1 m) in MODFLOW or through the surface obstacle h <= z_top in
Boussinesq.

Under Dupuit horizontal flow, the aquifer carries at most q_max(d) = K * s^2 * d past d,
while cumulated recharge upslope of d is R * (L - d). Equating the two gives the seepage
limit x_e (measured upslope from the toe):

    x_e = L / (1 + s^2 * K / R).

Below x_e the water table follows the ground h(d) = s * d. Above x_e it leaves the ground
tangentially and follows the free Dupuit profile:

    h(d)^2 = (s * x_e)^2 + (2 * R / K) * (L * (d - x_e) - (d^2 - x_e^2) / 2).

Both x_e and h(d) depend on K and R only through the ratio K / R. Four variants test this:
- `dupuit_seepage_limit_1d`: K = 2.5e-4 m/s, R = 8.64 mm/day (1e-7 m/s), x_e = 200 m.
- `dupuit_seepage_limit_1d_scaled_down`: K and R scaled by 0.01, x_e = 200 m.
- `dupuit_seepage_limit_1d_scaled_up`: K and R scaled by 100, x_e = 200 m.
- `dupuit_seepage_limit_1d_k_only`: K doubled (5e-4 m/s), R unchanged, x_e = 400 / 3 m.

Reference: Dupuit (1863); Bear (1972), Dynamics of Fluids in Porous Media, section 8.2.
"""

from __future__ import annotations

from functools import partial

import numpy as np

from hydromodpy.model import Model
from hydromodpy.model.boundaries import Drain
from hydromodpy.model.initial import HeadRule
from validation_cases.grid import Case, Comparison, Played
from validation_cases.measures import largest
from validation_cases.meshes import box_grid
from validation_cases.models import one_layer_model, steady_time

LENGTH_M = 400.0
WIDTH_M = 25.0
CELL_M = 5.0
SLOPE = 0.02
BASE_M = 0.0
TOP_FLOOR_M = 1.0e-6
"""Minimum ground elevation above the flat base so Voronoi toe nodes at x = L have nonzero thickness."""

K_M_S = 2.5e-4
RECHARGE_M_S = 8.64 / 1000.0 / 86400.0
DRAIN_BED_M = 1.0
START_HEAD_M = 4.0
SEEPAGE_BAND_M = 1.0e-6
"""Head depth below ground [m] within which a cell counts as seeping."""


def exact_limit(k_m_s: float = K_M_S, recharge_m_s: float = RECHARGE_M_S) -> float:
    """Analytical seepage limit x_e [m] measured upslope from the toe."""
    return LENGTH_M / (1.0 + (SLOPE**2) * (k_m_s / recharge_m_s))


def exact(d_m: np.ndarray, k_m_s: float = K_M_S, recharge_m_s: float = RECHARGE_M_S) -> np.ndarray:
    """Exact steady Dupuit water table [m] at distance `d_m` [m] upslope from the toe."""
    d = np.asarray(d_m, dtype=float)
    xe = exact_limit(k_m_s, recharge_m_s)
    free_sq = (SLOPE * xe) ** 2 + 2.0 * (recharge_m_s / k_m_s) * (
        LENGTH_M * (d - xe) - 0.5 * (d**2 - xe**2)
    )
    free = np.sqrt(np.maximum(free_sq, 0.0))
    return BASE_M + np.where(d <= xe, SLOPE * d, free)


def build(
    h: float, mesh: str, *, k_m_s: float = K_M_S, recharge_m_s: float = RECHARGE_M_S
) -> Model:
    """Closed sloping strip of cell size `h` [m] with top drainage K * area / 1 m."""
    grid = box_grid(mesh, LENGTH_M, WIDTH_M, h)
    x = np.asarray(grid.centres, dtype=float)[:, 0]
    ground = np.maximum(BASE_M + SLOPE * (LENGTH_M - x), BASE_M + TOP_FLOOR_M)
    drain = Drain(
        layers=np.zeros(grid.n_cells, dtype=np.int64),
        cells=np.arange(grid.n_cells, dtype=np.int64),
        elevation=ground.copy(),
        conductance=k_m_s * np.asarray(grid.area, dtype=float) / DRAIN_BED_M,
    )
    return one_layer_model(
        grid,
        ground=ground,
        bottom=BASE_M,
        K=k_m_s,
        time=steady_time(),
        initial=HeadRule("custom", START_HEAD_M),
        recharge=recharge_m_s,
        boundaries=(drain,),
    )


def seepage_mask_cells(played: Played) -> np.ndarray:
    """Per-cell boolean seepage mask: True where the final head sits within `SEEPAGE_BAND_M` of ground."""
    return played.heads[-1] >= played.model.ground - SEEPAGE_BAND_M


def compare(
    played: Played, *, k_m_s: float = K_M_S, recharge_m_s: float = RECHARGE_M_S
) -> Comparison:
    """Compare column heads and seepage-limit position against the closed-form Dupuit solution."""
    n_col = max(1, round(LENGTH_M / played.h))
    x = np.asarray(played.model.grid.centres, dtype=float)[:, 0]
    area = np.asarray(played.model.grid.area, dtype=float)
    heads = played.heads[-1]
    ground = played.model.ground
    ref_cells = exact(LENGTH_M - x, k_m_s, recharge_m_s)
    x_col = (np.arange(n_col) + 0.5) * (LENGTH_M / n_col)
    d_col = LENGTH_M - x_col

    ux, inv = np.unique(np.round(x, 6), return_inverse=True)
    seep_cells = heads >= ground - SEEPAGE_BAND_M
    share = np.bincount(inv, weights=seep_cells.astype(float), minlength=ux.size)
    counts = np.bincount(inv, minlength=ux.size)
    majority = (share / counts) > 0.5
    row_disagreement = float(np.count_nonzero(seep_cells != majority[inv]))

    if played.model.grid.engine == "voronoi":
        # Voronoi seeds sit on column edges i*h, so each column [i*h, (i+1)*h] is covered
        # half by seed i*h and half by seed (i+1)*h.
        h_ux = np.array([heads[inv == i].mean() for i in range(ux.size)])
        z_ux = np.array([ground[inv == i].mean() for i in range(ux.size)])
        ref_ux = np.array([ref_cells[inv == i].mean() for i in range(ux.size)])
        h_col = np.interp(x_col, ux, h_ux)
        z_col = np.interp(x_col, ux, z_ux)
        ref_col = np.interp(x_col, ux, ref_ux)
        head_max_error = largest(h_ux - ref_ux)
    else:
        col = np.clip((x / (LENGTH_M / n_col)).astype(int), 0, n_col - 1)
        w_col = np.bincount(col, weights=area, minlength=n_col)
        h_col = np.bincount(col, weights=heads * area, minlength=n_col) / w_col
        z_col = np.bincount(col, weights=ground * area, minlength=n_col) / w_col
        ref_col = np.bincount(col, weights=ref_cells * area, minlength=n_col) / w_col
        head_max_error = largest(h_col - ref_col)

    seep_col = h_col >= z_col - SEEPAGE_BAND_M
    seeping = np.flatnonzero(seep_col)
    contiguous = (
        seeping.size > 0
        and int(seeping[-1]) == n_col - 1
        and int(seeping[-1]) - int(seeping[0]) + 1 == seeping.size
    )
    if contiguous:
        num_limit = float(d_col[int(seeping[0])]) + 0.5 * (LENGTH_M / n_col)
        limit_error = abs(num_limit - exact_limit(k_m_s, recharge_m_s))
    else:
        limit_error = float("inf")

    errors = {
        "head_profile_max_error_m": head_max_error,
        "seepage_limit_error_m": limit_error,
        "mask_row_disagreement": row_disagreement,
    }
    return Comparison(
        errors,
        d_col[::-1],
        ref_col[::-1],
        h_col[::-1],
        ("distance from toe (m)", "head (m)"),
    )


def _options(r_scale: float) -> dict[str, dict[str, object]]:
    """Solver closures: uniform MF6 ILUT + tight dvclose/rclose, recharge-scaled Boussinesq stop."""
    return {
        "modflow6": {
            "complexity": "complex",
            "preconditioner_levels": 40,
            "preconditioner_drop_tolerance": 0.0,
            "outer_dvclose": 1e-10,
            "inner_dvclose": 1e-11,
            "inner_rclose": 1e-11,
            "outer_maximum": 1500,
        },
        "boussinesq": {
            "max_iterations": 300,
            "tolerance_flux": 1e-10 * r_scale,
        },
    }


# Smaller of the tolerance of HydroModPy 2 and twice the error measured at
# h = 5 m, rounded up to two digits. Quantized zero position errors keep a half-cell (2.5 m) floor;
# exact machine-precision head errors keep a 1e-8 m floor.
LIMITS = {
    "modflow6": {
        "head_profile_max_error_m": 0.017,
        "seepage_limit_error_m": 2.5,
        "mask_row_disagreement": 0.0,
    },
    "modflow6_irregular_tri": {
        "head_profile_max_error_m": 0.0089,
        "seepage_limit_error_m": 2.5,
        "mask_row_disagreement": 0.0,
    },
    "modflow6_voronoi": {
        "head_profile_max_error_m": 0.017,
        "seepage_limit_error_m": 2.5,
        "mask_row_disagreement": 0.0,
    },
    "modflow_nwt": {
        "head_profile_max_error_m": 0.017,
        "seepage_limit_error_m": 2.5,
        "mask_row_disagreement": 0.0,
    },
    "boussinesq_local": {
        "head_profile_max_error_m": 0.00055,
        "seepage_limit_error_m": 2.5,
        "mask_row_disagreement": 0.0,
    },
    "boussinesq": {
        "head_profile_max_error_m": 0.00042,
        "seepage_limit_error_m": 2.5,
        "mask_row_disagreement": 0.0,
    },
}

# Doubled-K negative control (x_e = 400 / 3 m, falling 1.67 m from the 135 m column edge).
# On triangles x_e coincides with a centroid (266.67 m), so Boussinesq is nearly exact.
LIMITS_K_ONLY = {
    "modflow6": {
        "head_profile_max_error_m": 0.02,
        "seepage_limit_error_m": 3.4,
        "mask_row_disagreement": 0.0,
    },
    "modflow6_irregular_tri": {
        "head_profile_max_error_m": 0.012,
        "seepage_limit_error_m": 3.4,
        "mask_row_disagreement": 0.0,
    },
    "modflow6_voronoi": {
        "head_profile_max_error_m": 0.023,
        "seepage_limit_error_m": 3.34,
        "mask_row_disagreement": 0.0,
    },
    "modflow_nwt": {
        "head_profile_max_error_m": 0.024,
        "seepage_limit_error_m": 3.4,
        "mask_row_disagreement": 0.0,
    },
    "boussinesq_local": {
        "head_profile_max_error_m": 1e-6,
        "seepage_limit_error_m": 3.4,
        "mask_row_disagreement": 0.0,
    },
    "boussinesq": {
        "head_profile_max_error_m": 1e-8,
        "seepage_limit_error_m": 3.4,
        "mask_row_disagreement": 0.0,
    },
}


def _variant(
    case_id: str,
    title: str,
    *,
    k_scale: float = 1.0,
    r_scale: float = 1.0,
    limits: dict[str, dict[str, float]] = LIMITS,
) -> Case:
    k_val = K_M_S * k_scale
    r_val = RECHARGE_M_S * r_scale
    return Case(
        id=case_id,
        title=title,
        source="Dupuit (1863)",
        needs=frozenset({"drain", "recharge", "head_rule"}),
        h=CELL_M,
        primary="head_profile_max_error_m",
        build=partial(build, k_m_s=k_val, recharge_m_s=r_val),
        compare=partial(compare, k_m_s=k_val, recharge_m_s=r_val),
        limits=limits,
        options=_options(r_scale),
        slow=True,
    )


CASES = {
    "dupuit_seepage_limit_1d": _variant("dupuit_seepage_limit_1d", "Dupuit seepage limit"),
    "dupuit_seepage_limit_1d_scaled_down": _variant(
        "dupuit_seepage_limit_1d_scaled_down",
        "Dupuit seepage limit (K, R x 0.01)",
        k_scale=0.01,
        r_scale=0.01,
    ),
    "dupuit_seepage_limit_1d_scaled_up": _variant(
        "dupuit_seepage_limit_1d_scaled_up",
        "Dupuit seepage limit (K, R x 100)",
        k_scale=100.0,
        r_scale=100.0,
    ),
    "dupuit_seepage_limit_1d_k_only": _variant(
        "dupuit_seepage_limit_1d_k_only",
        "Dupuit seepage limit (K x 2 control)",
        k_scale=2.0,
        r_scale=1.0,
        limits=LIMITS_K_ONLY,
    ),
}
