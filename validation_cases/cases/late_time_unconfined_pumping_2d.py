"""Late-time radial drawdown around a pumping well in an unconfined aquifer (2000 x 2000 m).

A constant pumping well Q = 1000 m3/day extracts from the centre of a square unconfined
aquifer of initial head 30 m, base at 0 m, top at 40 m, K = 1e-4 m/s, Sy = 0.15, and
Ss = 1e-5 1/m. All four outer sides are held at 30 m, 1000 m from the well.

After early delayed-yield effects dissipate (from day 4 to day 15), drawdown s(r, t) at
distance r from the well follows the confined-equivalent Theis (1935) solution with
transmissivity T = K h_ref and storage S = Sy:

    s(r, t) = Q / (4 pi T) E_1(u),      u = r^2 S / (4 T t),

where h_ref = 30 m is the initial saturated thickness and E_1 is the exponential integral,
evaluated to machine precision by scipy.special.exp1.
Reference: Theis (1935), Trans. AGU, 16(2), 519-524; Neuman (1972), Water Resour. Res.,
8(4), 1031-1045 (late-time asymptote).
"""

from __future__ import annotations

import numpy as np

from hydromodpy.grid import Grid
from hydromodpy.model import Model
from hydromodpy.model.initial import HeadRule
from hydromodpy.model.wells import Well
from validation_cases.grid import Case, Comparison, Played
from validation_cases.measures import largest, rms
from validation_cases.meshes import boundary_sides, box_grid, voronoi_of
from validation_cases.models import fixed_head, one_layer_model, stepped_time

DOMAIN_M, N_GRID = 2000.0, 101
CELL_M = DOMAIN_M / N_GRID
CENTRE_M = 1000.0
TOP_M, BASE_M, INITIAL_HEAD_M = 40.0, 0.0, 30.0
REF_THICKNESS_M = 30.0
K_M_S, SY, SS_1_M = 1.0e-4, 0.15, 1.0e-5
PUMPING_M3_S = 1000.0 / 86400.0
PERIOD_S, N_PERIODS = 43200.0, 30
COMPARE_START_S = 4.0 * 86400.0
MONITOR_RADII_M = tuple(offset * CELL_M for offset in (3, 5, 8, 12))
AZIMUTHS = ((1.0, 0.0), (-1.0, 0.0), (0.0, 1.0), (0.0, -1.0))
RING_LIMIT_M = 700.0
GROWTH_DISTANCE_M = 900.0


def exact(radii_m: np.ndarray, times_s: np.ndarray) -> np.ndarray:
    """Late-time drawdown [m] at radii_m [m] and times_s [s], shape (nt, nr)."""
    from scipy.special import exp1

    r = np.asarray(radii_m, dtype=float).reshape(-1)
    t = np.asarray(times_s, dtype=float).reshape(-1)
    transmissivity = K_M_S * REF_THICKNESS_M
    u = (r[None, :] ** 2) * SY / (4.0 * transmissivity * t[:, None])
    return PUMPING_M3_S * np.asarray(exp1(u), dtype=float) / (4.0 * np.pi * transmissivity)


def _square_ring(half_width: float, step: float) -> np.ndarray:
    """Nodes spaced by about `step` [m] around the square centred at (CENTRE_M, CENTRE_M)."""
    n = max(2, round(2.0 * half_width / step))
    lo, hi = CENTRE_M - half_width, CENTRE_M + half_width
    coords = np.linspace(lo, hi, n + 1)
    return np.vstack(
        [
            np.column_stack([coords[:-1], np.full(n, lo)]),
            np.column_stack([np.full(n, hi), coords[:-1]]),
            np.column_stack([coords[:0:-1], np.full(n, hi)]),
            np.column_stack([np.full(n, lo), coords[:0:-1]]),
        ]
    )


def _pumping_grid(mesh: str, h: float) -> Grid:
    """Mesh of pitch `h` [m] centred on the well at (1000, 1000) m.

    `regular` keeps an odd count of squares so the centre cell sits on the well. `triangle`
    splits an odd checkerboard of squares of side h * sqrt(2) into equal-area right triangles
    (same cell area as `regular`, symmetric across azimuths for two-point Boussinesq fluxes).
    `voronoi` uses concentric circular rings around the well node out to 700 m and nested
    square frames to the 2000 m box.
    """
    if mesh in ("regular", "triangle"):
        pitch = h if mesh == "regular" else h * float(np.sqrt(2.0))
        n_side = 2 * max(1, round(DOMAIN_M / (2.0 * pitch))) + 1
        return box_grid(mesh, DOMAIN_M, DOMAIN_M, DOMAIN_M / n_side)
    h_near, h_far = 0.5 * h, 4.0 * h
    points = [np.array([[CENTRE_M, CENTRE_M]])]
    r, ring = 0.0, 0
    while True:
        step = h_near + (h_far - h_near) * min(r / GROWTH_DISTANCE_M, 1.0)
        r_next = r + step * float(np.sqrt(3.0)) / 2.0
        if r_next > RING_LIMIT_M:
            break
        r = r_next
        ring += 1
        n_nodes = max(6, round(2.0 * np.pi * r / step))
        theta = 2.0 * np.pi * (np.arange(n_nodes) + 0.5 * (ring % 2)) / n_nodes
        points.append(np.column_stack([CENTRE_M + r * np.cos(theta), CENTRE_M + r * np.sin(theta)]))
    # Transition from the circular rings to the outer square boundary.
    half = RING_LIMIT_M + 0.75 * h_far
    while half < CENTRE_M - 0.5 * h_far:
        step = h_near + (h_far - h_near) * min(half / GROWTH_DISTANCE_M, 1.0)
        points.append(_square_ring(half, step))
        half += step * float(np.sqrt(3.0)) / 2.0
    points.append(_square_ring(CENTRE_M, h_far))
    vertices = np.vstack(points)
    if mesh == "voronoi":
        from shapely.geometry import Polygon

        domain = Polygon([(0.0, 0.0), (DOMAIN_M, 0.0), (DOMAIN_M, DOMAIN_M), (0.0, DOMAIN_M)])
        return voronoi_of(vertices, domain)
    raise ValueError(f"unsupported mesh {mesh!r}")


def build(h: float, mesh: str) -> Model:
    """Square aquifer with one central pumping well and fixed outer heads."""
    grid = _pumping_grid(mesh, h)
    sides = boundary_sides(grid)
    centres = np.asarray(grid.centres, dtype=float)
    well_cell = int(np.argmin(np.hypot(centres[:, 0] - CENTRE_M, centres[:, 1] - CENTRE_M)))
    nstp = max(1, round(CELL_M / h))
    return one_layer_model(
        grid,
        ground=TOP_M,
        bottom=BASE_M,
        K=K_M_S,
        Sy=SY,
        Ss=SS_1_M,
        time=stepped_time(PERIOD_S, N_PERIODS, nstp=nstp),
        initial=HeadRule("custom", INITIAL_HEAD_M),
        boundaries=tuple(
            fixed_head(side, sides[side], INITIAL_HEAD_M, nper=N_PERIODS)
            for side in ("west", "east", "north", "south")
        ),
        wells=(Well(name="P1", layer=0, cell=well_cell, rate=np.full(N_PERIODS, -PUMPING_M3_S)),),
    )


def compare(played: Played) -> Comparison:
    """Late-time (day 4 to 15) radial drawdown errors and azimuthal spread at 4 monitor rings."""
    from scipy.spatial import cKDTree

    late = played.times >= COMPARE_START_S - 1.0
    times = played.times[late]
    heads = played.heads[late]
    centres = np.asarray(played.model.grid.centres, dtype=float)
    well_xy = centres[played.model.wells[0].cell]

    targets = np.array(
        [[CENTRE_M + r * ux, CENTRE_M + r * uy] for r in MONITOR_RADII_M for ux, uy in AZIMUTHS],
        dtype=float,
    )
    _, cells = cKDTree(centres).query(targets)
    held_xy = centres[cells]
    held_radii = np.hypot(held_xy[:, 0] - well_xy[0], held_xy[:, 1] - well_xy[1])

    shape = (times.size, len(MONITOR_RADII_M), len(AZIMUTHS))
    computed_by_az = (INITIAL_HEAD_M - heads[:, cells]).reshape(shape)
    expected_by_az = exact(held_radii, times).reshape(shape)

    computed_mean = computed_by_az.mean(axis=2)
    expected_mean = expected_by_az.mean(axis=2)
    residual = computed_mean - expected_mean
    errors = {
        "space_time_rmse": rms(residual),
        "space_time_max_error": largest(residual),
        "final_time_rmse": rms(residual[-1]),
        "final_time_max_error": largest(residual[-1]),
        "azimuthal_spread": float(np.max(np.std(computed_by_az - expected_by_az, axis=2))),
    }
    return Comparison(
        errors,
        np.asarray(MONITOR_RADII_M, dtype=float),
        expected_mean[-1],
        computed_mean[-1],
        ("r (m)", "drawdown (m)"),
    )


# Smaller of the tolerance of HydroModPy 2 and twice the error measured at h = 2000/101 m (rounded up to two digits).
LIMITS = {
    "modflow6": {
        "space_time_rmse": 0.0089,
        "space_time_max_error": 0.02,
        "final_time_rmse": 0.011,
        "final_time_max_error": 0.02,
        "azimuthal_spread": 1.0e-8,
    },
    "modflow6_irregular_tri": {
        "space_time_rmse": 0.0089,
        "space_time_max_error": 0.029,
        "final_time_rmse": 0.0068,
        "final_time_max_error": 0.0087,
        "azimuthal_spread": 0.0027,
    },
    "modflow6_voronoi": {
        "space_time_rmse": 0.014,
        "space_time_max_error": 0.035,
        "final_time_rmse": 0.008,
        "final_time_max_error": 0.011,
        "azimuthal_spread": 0.0019,
    },
    "modflow_nwt": {
        "space_time_rmse": 0.0089,
        "space_time_max_error": 0.02,
        "final_time_rmse": 0.011,
        "final_time_max_error": 0.02,
        "azimuthal_spread": 1.0e-8,
    },
    "boussinesq_local": {
        "space_time_rmse": 0.0086,
        "space_time_max_error": 0.026,
        "final_time_rmse": 0.0072,
        "final_time_max_error": 0.009,
        "azimuthal_spread": 0.0026,
    },
    "boussinesq": {
        "space_time_rmse": 0.0057,
        "space_time_max_error": 0.017,
        "final_time_rmse": 0.0086,
        "final_time_max_error": 0.017,
        "azimuthal_spread": 0.0026,
    },
}

CASES = {
    "late_time_unconfined_pumping_2d": Case(
        id="late_time_unconfined_pumping_2d",
        title="Late-time unconfined pumping",
        source="Theis (1935); Neuman (1972)",
        needs=frozenset({"west", "east", "north", "south", "head_rule", "wells"}),
        h=CELL_M,
        primary="space_time_rmse",
        build=build,
        compare=compare,
        limits=LIMITS,
        order=None,
        why=(
            "The unconfined drawdown reaches 0.86 m (2.9 % of the 30 m thickness), so the "
            "fixed-transmissivity Theis reference has an O(s^2 / (2 h_ref)) linearisation floor "
            "near 3.0e-3 m RMSE at h / 2 (apparent order 0.56 on MODFLOW 6, 0.70 on Boussinesq)."
        ),
        slow=True,
    )
}
