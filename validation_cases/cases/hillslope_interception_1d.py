"""Steady and transient 1D hillslope interception with a seepage face (400 x 30 m).

A sloping unconfined aquifer of length L = 400 m and width W = 30 m sits over a flat
impermeable base z_b = 0 m. The land surface descends linearly from west (divide, x = 0)
to east (toe, x = L) with slope S = 0.0125 and toe elevation z_toe = 5 m:

    z_top(x) = z_toe + S * (L - x).

Hydraulic conductivity is K = 1e-4 m/s, uniform recharge is R = 2 mm/day, specific yield
is Sy = 0.1 and specific storage is Ss = 1e-10 1/m. The west boundary is a no-flow divide,
the east boundary holds the head at the ground elevation, and every cell drains at the
ground with conductance C = K * area / b (b = 1 m) in MODFLOW or through the surface
obstacle h <= z_top in Boussinesq.

Steady case (`boussinesq_hillslope_interception_1d`):
Under Dupuit horizontal flow, the water table meets the ground tangentially at the
emergence point x_e where aquifer flux equals cumulated recharge,

    R * x_e = K * S * (z_top(x_e) - z_b),
    x_e = K * S * (z_toe - z_b + S * L) / (R + K * S^2).

For x >= x_e the water table follows the ground h(x) = z_top(x). For x < x_e it follows

    (h(x) - z_b)^2 = (z_top(x_e) - z_b)^2 + (R / K) * (x_e^2 - x^2).

Reference: Dupuit (1863); Boussinesq (1904); Bear (1972), Dynamics of Fluids in Porous
Media, section 8.2.

Transient case (`boussinesq_hillslope_recharge_step_interception_1d`):
Starting from a flat water table h = z_toe = 5 m at t = 0, a constant recharge R = 2 mm/day
is applied over 12 stress periods of 10 days (120 days). The ground sits at z_toe = 5 m at
the east boundary cell centre x_e and rises inland with slope S. The reference for onset
time and early interception trajectory is the linearized unconfined response around
H_0 = 5 m (T_0 = K * H_0, D = T_0 / Sy) on [0, x_e]:

    h(x, t) = H_0 + (R / (2 * T_0)) * (x_e^2 - x^2)
              - (2 * R * x_e^2) / (T_0 * pi^3) * sum_{n=0}^{N-1}
                  (-1)^n / (n + 1/2)^3 * cos(k_n * x) * exp(-D * k_n^2 * t),

with k_n = (n + 1/2) * pi / x_e. The series is truncated at N = 400 terms: for t >= 1 day
the 20th term is already below 1e-20 m, and even at t = 0 the alternating tail is below
1e-8 m. This linearized profile is an approximation for interception onset and early front
tracking, not an exact post-interception free-boundary solution.

Reference: Bear (1972), Dynamics of Fluids in Porous Media, section 8.4; Carslaw and
Jaeger (1959), Conduction of Heat in Solids, ch. 3.
"""

from __future__ import annotations

import numpy as np

from hydromodpy.grid import Grid
from hydromodpy.model import Model
from hydromodpy.model.boundaries import Drain
from hydromodpy.model.initial import HeadRule
from validation_cases.grid import Case, Comparison, Played
from validation_cases.measures import largest, rms
from validation_cases.meshes import boundary_sides, box_grid
from validation_cases.models import fixed_head, one_layer_model, steady_time, stepped_time

LENGTH_M = 400.0
WIDTH_M = 30.0
CELL_M = 10.0
BASE_M = 0.0
TOE_ELEVATION_M = 5.0
SLOPE = 0.0125
K_M_S = 1.0e-4
RECHARGE_M_S = 2.0 / 1000.0 / 86400.0
SY = 0.1
SS_1_M = 1.0e-10
DRAIN_BED_M = 1.0

STEADY_CONTACT_TOL_M = 0.05
STEADY_SEARCH_SAMPLES = 20001

SECONDS_PER_DAY = 86400.0
PERIOD_DAYS = 10.0
PERIOD_S = PERIOD_DAYS * SECONDS_PER_DAY
N_PERIODS = 12
TRANSIENT_CONTACT_TOL_M = 0.075
INLAND_CONTACT_THRESHOLD_X_M = 385.0
SERIES_TERMS = 400


def surface_drain(grid: Grid, ground: np.ndarray) -> Drain:
    """Top drain on every cell with leakance K / b (b = 1 m)."""
    return Drain(
        layers=np.zeros(grid.n_cells, dtype=np.int64),
        cells=np.arange(grid.n_cells, dtype=np.int64),
        elevation=np.asarray(ground, dtype=float).copy(),
        conductance=K_M_S * np.asarray(grid.area, dtype=float) / DRAIN_BED_M,
    )


def topography(x: np.ndarray, outlet_x: float = LENGTH_M) -> np.ndarray:
    """Linear hillslope surface [m] descending to `TOE_ELEVATION_M` at `outlet_x` [m]."""
    return TOE_ELEVATION_M + SLOPE * np.maximum(outlet_x - np.asarray(x, dtype=float), 0.0)


def emergence_x() -> float:
    """Steady emergence point x_e [m] where the water table meets the surface tangentially."""
    thickness_divide = TOE_ELEVATION_M - BASE_M + SLOPE * LENGTH_M
    return (K_M_S * SLOPE * thickness_divide) / (RECHARGE_M_S + K_M_S * SLOPE**2)


def exact_steady(x: np.ndarray) -> np.ndarray:
    """Exact steady Dupuit water table [m] with a seepage face downstream of `emergence_x()`."""
    x = np.asarray(x, dtype=float)
    xe = emergence_x()
    z_top = topography(x, LENGTH_M)
    thickness_e = TOE_ELEVATION_M + SLOPE * (LENGTH_M - xe) - BASE_M
    squared = thickness_e**2 + (RECHARGE_M_S / K_M_S) * (xe**2 - x**2)
    dry = BASE_M + np.sqrt(np.maximum(squared, 0.0))
    return np.where(x < xe, dry, z_top)


def exact_transient(x: np.ndarray, times_s: np.ndarray, outlet_x: float) -> np.ndarray:
    """Linearized recharge-step response [m], shape `(nt, nx)`, around `H_0 = 5 m`."""
    x = np.asarray(x, dtype=float).reshape(-1)
    times = np.asarray(times_s, dtype=float).reshape(-1)
    transmissivity = K_M_S * TOE_ELEVATION_M
    diffusivity = transmissivity / SY
    eta_steady = (RECHARGE_M_S / (2.0 * transmissivity)) * (outlet_x**2 - x**2)
    n = np.arange(SERIES_TERMS, dtype=float)
    wave = (n + 0.5) * np.pi / outlet_x
    coeff = (
        -2.0
        * RECHARGE_M_S
        * outlet_x**2
        * ((-1.0) ** n)
        / (transmissivity * ((n + 0.5) ** 3) * (np.pi**3))
    )
    decay = np.exp(-diffusivity * np.outer(times, wave**2))
    transient = decay @ (coeff[:, None] * np.cos(np.outer(wave, x)))
    return TOE_ELEVATION_M + eta_steady[None, :] + transient


def toe_contact_x(x_col: np.ndarray, clearance: np.ndarray, tol_m: float) -> float:
    """Inland start [m] of the toe-side block where `head - ground >= -tol_m`."""
    saturated = np.asarray(clearance, dtype=float) >= -tol_m
    start = saturated.size
    for idx in range(saturated.size - 1, -1, -1):
        if saturated[idx]:
            start = idx
        elif start < saturated.size:
            break
    if start >= saturated.size:
        return float("nan")
    return float(x_col[start])


def _bin_strip(
    played: Played, values: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray, float]:
    """Column means `(nt, n_col)` at `(i + 0.5) * h`, abscissae `x_col`, `z_col`, and `row_spread`.

    On regular and triangle grids each column `[i*h, (i+1)*h]` holds cells centred at `(i+0.5)*h`.
    On Voronoi the seeds sit on the column edges `i*h`, so each column is covered half by seed `i*h`
    and half by seed `(i+1)*h`, whose exact overlap average is the linear interpolation at `(i+0.5)*h`.
    `row_spread` is the largest standard deviation across cells that share one abscissa `x`.
    """
    n_col = max(1, round(LENGTH_M / played.h))
    x = np.asarray(played.model.grid.centres, dtype=float)[:, 0]
    area = np.asarray(played.model.grid.area, dtype=float)
    stack = np.atleast_2d(np.asarray(values, dtype=float))
    x_col = (np.arange(n_col) + 0.5) * (LENGTH_M / n_col)

    ux, inv = np.unique(np.round(x, 6), return_inverse=True)
    spread = max(float(np.std(stack[:, inv == i], axis=1).max()) for i in range(ux.size))

    if played.model.grid.engine == "voronoi":
        z_ux = np.array([played.model.ground[inv == i].mean() for i in range(ux.size)])
        z_col = np.interp(x_col, ux, z_ux)
        col_means = np.stack(
            [
                np.interp(x_col, ux, [frame[inv == i].mean() for i in range(ux.size)])
                for frame in stack
            ]
        )
        return col_means, x_col, z_col, spread

    col = np.clip((x / (LENGTH_M / n_col)).astype(int), 0, n_col - 1)
    w_col = np.bincount(col, weights=area, minlength=n_col)
    z_col = np.bincount(col, weights=played.model.ground * area, minlength=n_col) / w_col
    col_means = np.stack(
        [np.bincount(col, weights=frame * area, minlength=n_col) / w_col for frame in stack]
    )
    return col_means, x_col, z_col, spread


def build_steady(h: float, mesh: str) -> Model:
    """Steady sloping hillslope of cell size `h` [m], east head held at its ground elevation."""
    grid = box_grid(mesh, LENGTH_M, WIDTH_M, h)
    sides = boundary_sides(grid)
    x = np.asarray(grid.centres, dtype=float)[:, 0]
    ground = topography(x, LENGTH_M)
    east_cells = sides["east"]
    east_head = ground[east_cells]
    return one_layer_model(
        grid,
        ground=ground,
        bottom=BASE_M,
        K=K_M_S,
        time=steady_time(),
        initial=HeadRule("custom", float(east_head.mean())),
        recharge=RECHARGE_M_S,
        boundaries=(fixed_head("east", east_cells, east_head), surface_drain(grid, ground)),
    )


def compare_steady(played: Played) -> Comparison:
    """Compare the steady head profile and contact position against the exact seepage solution."""
    x = np.asarray(played.model.grid.centres, dtype=float)[:, 0]
    h_col, x_col, z_col, spread = _bin_strip(played, played.heads)
    ref_col, _, _, _ = _bin_strip(played, exact_steady(x))
    num_prof, ref_prof = h_col[-1], ref_col[-1]
    residual = num_prof - ref_prof

    xs = np.linspace(0.0, LENGTH_M, STEADY_SEARCH_SAMPLES)
    hs = exact_steady(xs)
    zs = topography(xs, LENGTH_M)
    ref_contact = float(xs[int(np.flatnonzero(zs - hs <= STEADY_CONTACT_TOL_M)[0])])
    num_contact = toe_contact_x(x_col, num_prof - z_col, STEADY_CONTACT_TOL_M)
    clearance = float(np.max(np.maximum(num_prof - z_col, 0.0)))

    errors = {
        "profile_rmse": rms(residual),
        "profile_max_error": largest(residual),
        "interception_x_error_m": abs(num_contact - ref_contact),
        "max_positive_clearance_m": clearance,
        "row_spread": spread,
    }
    return Comparison(errors, x_col, ref_prof, num_prof, ("x (m)", "head (m)"))


def build_transient(h: float, mesh: str) -> Model:
    """Transient sloping hillslope of cell size `h` [m] with a recharge step from flat 5 m."""
    grid = box_grid(mesh, LENGTH_M, WIDTH_M, h)
    sides = boundary_sides(grid)
    x = np.asarray(grid.centres, dtype=float)[:, 0]
    east_cells = sides["east"]
    outlet_x = float(x[east_cells].mean())
    ground = topography(x, outlet_x)
    nstp = max(1, round(CELL_M / h))
    return one_layer_model(
        grid,
        ground=ground,
        bottom=BASE_M,
        K=K_M_S,
        Sy=SY,
        Ss=SS_1_M,
        time=stepped_time(PERIOD_S, N_PERIODS, nstp=nstp),
        initial=HeadRule("custom", TOE_ELEVATION_M),
        recharge=RECHARGE_M_S,
        boundaries=(
            fixed_head("east", east_cells, TOE_ELEVATION_M, nper=N_PERIODS),
            surface_drain(grid, ground),
        ),
    )


def compare_transient(played: Played) -> Comparison:
    """Compare the transient interception onset and trajectory against the linearized solution."""
    sides = boundary_sides(played.model.grid)
    x = np.asarray(played.model.grid.centres, dtype=float)[:, 0]
    outlet_x = float(x[sides["east"]].mean())
    h_col, x_col, z_col, spread = _bin_strip(played, played.heads)
    ref_cells = exact_transient(np.minimum(x, outlet_x), played.times, outlet_x)
    ref_col, _, _, _ = _bin_strip(played, ref_cells)

    num_traj = np.array(
        [toe_contact_x(x_col, prof - z_col, TRANSIENT_CONTACT_TOL_M) for prof in h_col]
    )
    ref_traj = np.array(
        [toe_contact_x(x_col, prof - z_col, TRANSIENT_CONTACT_TOL_M) for prof in ref_col]
    )
    days = played.times / SECONDS_PER_DAY
    num_inland = np.flatnonzero(np.isfinite(num_traj) & (num_traj <= INLAND_CONTACT_THRESHOLD_X_M))
    ref_inland = np.flatnonzero(np.isfinite(ref_traj) & (ref_traj <= INLAND_CONTACT_THRESHOLD_X_M))
    num_onset = float(days[num_inland[0]]) if num_inland.size else float("nan")
    ref_onset = float(days[ref_inland[0]]) if ref_inland.size else float("nan")

    overlap = np.isfinite(num_traj) & np.isfinite(ref_traj)
    diff = num_traj[overlap] - ref_traj[overlap]
    steps = np.diff(num_traj[overlap])
    reversal = float(np.max(np.maximum(steps, 0.0))) if steps.size else 0.0
    clearance = float(np.max(np.maximum(h_col - z_col[None, :], 0.0)))

    errors = {
        "onset_time_error_days": abs(num_onset - ref_onset),
        "trajectory_rmse_m": rms(diff) if diff.size else float("nan"),
        "trajectory_max_error_m": largest(diff) if diff.size else float("nan"),
        "trajectory_reversal_m": reversal,
        "max_positive_clearance_m": clearance,
        "row_spread": spread,
    }
    return Comparison(errors, days, ref_traj, num_traj, ("time (d)", "interception x (m)"))


# Exact-fill ILUT + tight IMS closures keep the quasi-1D row spread below 1e-10 m on all meshes.
MF6_OPTIONS = {
    "modflow6": {
        "complexity": "complex",
        "preconditioner_levels": 40,
        "preconditioner_drop_tolerance": 0.0,
        "outer_dvclose": 1e-10,
        "inner_dvclose": 1e-11,
        "inner_rclose": 1e-11,
        "outer_maximum": 1500,
    }
}

# Smaller of the tolerance of HydroModPy 2 and twice the
# error measured at h = 10 m, rounded up to two digits. Closure-level metrics keep a 1e-9 to 1e-6 m
# floor. MODFLOW is first order (~1.02); Boussinesq is second order on h^2 so its 2.2e-5 m error is
# governed by the offset of x_e = 322.39 m to the nearest triangle centroid (order 0.78 -> limit 0.7).
STEADY_LIMITS = {
    "modflow6": {
        "profile_rmse": 0.013,
        "profile_max_error": 0.017,
        "interception_x_error_m": 6.8,
        "max_positive_clearance_m": 0.00078,
        "row_spread": 1e-9,
    },
    "modflow6_irregular_tri": {
        "profile_rmse": 0.0041,
        "profile_max_error": 0.006,
        "interception_x_error_m": 6.8,
        "max_positive_clearance_m": 0.00078,
        "row_spread": 1e-9,
    },
    "modflow6_voronoi": {
        "profile_rmse": 0.00806,
        "profile_max_error": 0.0105,
        "interception_x_error_m": 6.8,
        "max_positive_clearance_m": 0.00078,
        "row_spread": 1e-9,
    },
    "modflow_nwt": {
        "profile_rmse": 0.013,
        "profile_max_error": 0.017,
        "interception_x_error_m": 6.8,
        "max_positive_clearance_m": 0.00078,
        "row_spread": 1e-9,
    },
    "boussinesq_local": {
        "profile_rmse": 4.4e-5,
        "profile_max_error": 5.8e-5,
        "interception_x_error_m": 6.8,
        "max_positive_clearance_m": 1e-6,
        "row_spread": 1e-8,
    },
    "boussinesq": {
        "profile_rmse": 4.4e-5,
        "profile_max_error": 5.8e-5,
        "interception_x_error_m": 6.8,
        "max_positive_clearance_m": 1e-6,
        "row_spread": 1e-8,
    },
}

# Smaller of the tolerance of HydroModPy 2 and
# twice the error measured at h = 10 m, with half-step (5 d, 5 m) and closure floors where measured 0.
TRANSIENT_LIMITS = {
    "modflow6": {
        "onset_time_error_days": 5.0,
        "trajectory_rmse_m": 1.0,
        "trajectory_max_error_m": 5.0,
        "trajectory_reversal_m": 1e-6,
        "max_positive_clearance_m": 1e-6,
        "row_spread": 1e-9,
    },
    "modflow6_irregular_tri": {
        "onset_time_error_days": 5.0,
        "trajectory_rmse_m": 5.8,
        "trajectory_max_error_m": 15.0,
        "trajectory_reversal_m": 1e-6,
        "max_positive_clearance_m": 1e-6,
        "row_spread": 1e-9,
    },
    "modflow6_voronoi": {
        "onset_time_error_days": 5.0,
        "trajectory_rmse_m": 1.0,
        "trajectory_max_error_m": 5.0,
        "trajectory_reversal_m": 1e-6,
        "max_positive_clearance_m": 1e-6,
        "row_spread": 1e-9,
    },
    "modflow_nwt": {
        "onset_time_error_days": 5.0,
        "trajectory_rmse_m": 1.0,
        "trajectory_max_error_m": 5.0,
        "trajectory_reversal_m": 1e-6,
        "max_positive_clearance_m": 1e-6,
        "row_spread": 1e-9,
    },
    "boussinesq_local": {
        "onset_time_error_days": 5.0,
        "trajectory_rmse_m": 5.8,
        "trajectory_max_error_m": 15.0,
        "trajectory_reversal_m": 1e-6,
        "max_positive_clearance_m": 1e-6,
        "row_spread": 1e-8,
    },
    "boussinesq": {
        "onset_time_error_days": 5.0,
        "trajectory_rmse_m": 5.8,
        "trajectory_max_error_m": 15.0,
        "trajectory_reversal_m": 1e-6,
        "max_positive_clearance_m": 1e-6,
        "row_spread": 1e-8,
    },
}

CASES = {
    "boussinesq_hillslope_interception_1d": Case(
        id="boussinesq_hillslope_interception_1d",
        title="Steady hillslope interception",
        source="Dupuit (1863); Boussinesq (1904)",
        needs=frozenset({"east", "drain", "recharge", "head_rule"}),
        h=CELL_M,
        primary="profile_rmse",
        build=build_steady,
        compare=compare_steady,
        limits=STEADY_LIMITS,
        order=0.7,
        options=MF6_OPTIONS,
        slow=True,
    ),
    "boussinesq_hillslope_recharge_step_interception_1d": Case(
        id="boussinesq_hillslope_recharge_step_interception_1d",
        title="Transient hillslope interception",
        source="Bear (1972), sec. 8.4",
        needs=frozenset({"east", "drain", "recharge", "head_rule", "properties"}),
        h=CELL_M,
        primary="trajectory_rmse_m",
        build=build_transient,
        compare=compare_transient,
        limits=TRANSIENT_LIMITS,
        order=None,
        why=(
            "the reference is a linearized approximation around H_0 = 5 m and the front "
            "position is quantized to 10 m columns and 10 day periods (0 m on regular/Voronoi, "
            "2.89 m on triangles)"
        ),
        options=MF6_OPTIONS,
        slow=True,
    ),
}
