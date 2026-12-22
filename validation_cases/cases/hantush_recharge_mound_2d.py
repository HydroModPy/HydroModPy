"""Transient groundwater mound under a rectangle of uniform recharge (2020 x 2020 m).

Uniform recharge w = 20 mm/day falls on a 300 x 180 m rectangle centred in an unconfined
aquifer of initial saturated thickness h_i = 50 m, K = 4e-5 m/s, Sy = 0.15, base at 0 m,
and top at 60 m. All four outer sides are held at 50 m, 860 m from the rectangle (four
spreading lengths sqrt(4 nu t) at 10 days).

Linearised with the mean saturated thickness b(t) = (h_i + h_m(t)) / 2 at the mound centre
h_m(t), the head h(x, y, t) at coordinates (x, y) from the rectangle centre satisfies:

    h^2 - h_i^2 = (w / (2 K)) nu t [
        S*((l + x) n, (a + y) n) + S*((l + x) n, (a - y) n)
      + S*((l - x) n, (a + y) n) + S*((l - x) n, (a - y) n)
    ]

with half-sides l = 150 m and a = 90 m, diffusivity nu = K b / Sy, n = 1 / sqrt(4 nu t), and

    S*(alpha, beta) = int_0^1 erf(alpha / sqrt(tau)) erf(beta / sqrt(tau)) dtau
                    = int_0^1 2 u erf(alpha / u) erf(beta / u) du.

The integral is evaluated on u = sqrt(tau) with scipy.integrate.quad_vec to abs 1e-13,
rel 1e-11, and b(t) is solved by fixed-point iteration to 1e-12 h_i at each time.
Reference: Hantush (1967), Growth and decay of groundwater-mounds in response to uniform
percolation, Water Resources Research, 3(1), 227-234; Carleton (2010), USGS SIR 2010-5102.
"""

from __future__ import annotations

import numpy as np

from hydromodpy.grid import Grid
from hydromodpy.model import Model
from hydromodpy.model.initial import HeadRule
from validation_cases.grid import Case, Comparison, Played
from validation_cases.measures import largest, rms
from validation_cases.meshes import boundary_sides, box_grid, triangles_of, voronoi_of
from validation_cases.models import fixed_head, one_layer_model, stepped_time

DOMAIN_M, CELL_M = 2020.0, 20.0
CENTRE_M = 1010.0
HALF_X_M, HALF_Y_M = 150.0, 90.0
RECT_X0_M, RECT_X1_M = CENTRE_M - HALF_X_M, CENTRE_M + HALF_X_M
RECT_Y0_M, RECT_Y1_M = CENTRE_M - HALF_Y_M, CENTRE_M + HALF_Y_M
TOP_M, BASE_M, INITIAL_HEAD_M = 60.0, 0.0, 50.0
K_M_S, SY, SS_1_M = 4.0e-5, 0.15, 1.0e-10
RECHARGE_M_S = 20.0e-3 / 86400.0
PERIOD_S, N_PERIODS = 21600.0, 40
TRANSECT_HALF_M = 600.0
GROWTH_DISTANCE_M = 800.0


def _s_star(alpha: np.ndarray, beta: np.ndarray) -> np.ndarray:
    """Hantush's S*(alpha, beta) integrated on u = sqrt(tau) over [0, 1]."""
    from scipy.integrate import quad_vec
    from scipy.special import erf

    a, b = np.broadcast_arrays(np.asarray(alpha, dtype=float), np.asarray(beta, dtype=float))
    fa, fb = a.ravel(), b.ravel()

    def integrand(u: float) -> np.ndarray:
        u = max(float(u), 1.0e-300)
        return 2.0 * u * erf(fa / u) * erf(fb / u)

    value, _ = quad_vec(integrand, 0.0, 1.0, epsabs=1.0e-13, epsrel=1.0e-11, norm="max")
    return np.asarray(value, dtype=float).reshape(a.shape)


def _rise_with_thickness(x: np.ndarray, y: np.ndarray, t_s: float, b_m: float) -> np.ndarray:
    """Mound rise h - h_i [m] at (x, y) from the centre for a given mean thickness b_m [m]."""
    nu = K_M_S * b_m / SY
    n = 1.0 / np.sqrt(4.0 * nu * t_s)
    total = (
        _s_star((HALF_X_M + x) * n, (HALF_Y_M + y) * n)
        + _s_star((HALF_X_M + x) * n, (HALF_Y_M - y) * n)
        + _s_star((HALF_X_M - x) * n, (HALF_Y_M + y) * n)
        + _s_star((HALF_X_M - x) * n, (HALF_Y_M - y) * n)
    )
    h_i = INITIAL_HEAD_M - BASE_M
    return np.sqrt(h_i**2 + (RECHARGE_M_S / (2.0 * K_M_S)) * nu * t_s * total) - h_i


def _mean_thickness(t_s: float) -> float:
    """Fixed-point mean saturated thickness b(t) = (h_i + h_m(t)) / 2 [m] at time t_s [s]."""
    h_i = INITIAL_HEAD_M - BASE_M
    zero = np.zeros(1)
    thickness = h_i
    for _ in range(100):
        rise = float(_rise_with_thickness(zero, zero, t_s, thickness)[0])
        updated = h_i + 0.5 * rise
        if abs(updated - thickness) <= 1.0e-12 * h_i:
            return updated
        thickness = updated
    raise RuntimeError("Hantush mean thickness did not converge")


def exact(x: np.ndarray, y: np.ndarray, times_s: np.ndarray) -> np.ndarray:
    """Head [m] at offsets (x, y) [m] from the rectangle centre and times times_s [s], (nt, n)."""
    xa = np.abs(np.asarray(x, dtype=float).reshape(-1))
    ya = np.abs(np.asarray(y, dtype=float).reshape(-1))
    times = np.asarray(times_s, dtype=float).reshape(-1)
    # Use four-quadrant symmetry to evaluate only distinct (|x|, |y|) pairs.
    pairs, inverse = np.unique(np.column_stack([xa, ya]), axis=0, return_inverse=True)
    heads = np.empty((times.size, xa.size), dtype=float)
    for k, t_s in enumerate(times):
        b_m = _mean_thickness(float(t_s))
        rise = _rise_with_thickness(pairs[:, 0], pairs[:, 1], float(t_s), b_m)
        heads[k] = INITIAL_HEAD_M + rise[inverse]
    return heads


def _frame_points(
    x0: float, x1: float, y0: float, y1: float, step: float, *, stagger: bool = False
) -> np.ndarray:
    """Nodes spaced by about `step` [m] around the perimeter of [x0, x1] x [y0, y1]."""
    nx = max(1, round((x1 - x0) / step))
    ny = max(1, round((y1 - y0) / step))
    if stagger and nx > 1 and ny > 1:
        dx, dy = (x1 - x0) / nx, (y1 - y0) / ny
        xm = x0 + (np.arange(nx) + 0.5) * dx
        ym = y0 + (np.arange(ny) + 0.5) * dy
        return np.vstack(
            [
                np.array([[x0, y0], [x1, y0], [x1, y1], [x0, y1]]),
                np.column_stack([xm, np.full(nx, y0)]),
                np.column_stack([np.full(ny, x1), ym]),
                np.column_stack([xm, np.full(nx, y1)]),
                np.column_stack([np.full(ny, x0), ym]),
            ]
        )
    xs = np.linspace(x0, x1, nx + 1)
    ys = np.linspace(y0, y1, ny + 1)
    return np.vstack(
        [
            np.column_stack([xs[:-1], np.full(nx, y0)]),
            np.column_stack([np.full(ny, x1), ys[:-1]]),
            np.column_stack([xs[:0:-1], np.full(nx, y1)]),
            np.column_stack([np.full(ny, x0), ys[:0:-1]]),
        ]
    )


def _outer_frames(
    d_start: float, h_in: float, h_far: float, *, alternate: bool = False
) -> list[np.ndarray]:
    """Nested rectangular rings from the recharge rectangle to the domain border."""
    frames: list[np.ndarray] = []
    d, ring = d_start, 0
    while True:
        step = h_in + (h_far - h_in) * min(d / GROWTH_DISTANCE_M, 1.0)
        d_next = d + step * float(np.sqrt(3.0)) / 2.0
        if d_next >= RECT_X0_M - 0.4 * step:
            frames.append(_frame_points(0.0, DOMAIN_M, 0.0, DOMAIN_M, h_far))
            return frames
        d = d_next
        ring += 1
        s = d / RECT_X0_M
        frames.append(
            _frame_points(
                RECT_X0_M * (1.0 - s),
                RECT_X1_M + (DOMAIN_M - RECT_X1_M) * s,
                RECT_Y0_M * (1.0 - s),
                RECT_Y1_M + (DOMAIN_M - RECT_Y1_M) * s,
                step,
                stagger=alternate and (ring % 2 == 1),
            )
        )


def _mound_grid(mesh: str, h: float) -> Grid:
    """Mesh of pitch `h` [m] conforming to the recharge rectangle.

    `regular` is a uniform square grid. `triangle` uses a near-equilateral staggered
    Delaunay triangulation graded from h / 2 under the rectangle to 4 h at the sides, with
    edges lying on the rectangle border. `voronoi` mirrors seeds across the rectangle edges
    so Voronoi faces lie on the border and every cell takes all or none of the recharge.
    """
    if mesh == "regular":
        return box_grid("regular", DOMAIN_M, DOMAIN_M, h)
    h_in, h_far = 0.5 * h, 4.0 * h
    nx = max(2, round((RECT_X1_M - RECT_X0_M) / h_in))
    ny = max(2, round((RECT_Y1_M - RECT_Y0_M) / h_in))
    if mesh == "triangle":
        ny_tri = max(2, round((RECT_Y1_M - RECT_Y0_M) / (h_in * float(np.sqrt(3.0)) / 2.0)))
        dx = (RECT_X1_M - RECT_X0_M) / nx
        xs_edge = np.linspace(RECT_X0_M, RECT_X1_M, nx + 1)
        ys = np.linspace(RECT_Y0_M, RECT_Y1_M, ny_tri + 1)
        points = [
            np.column_stack([xs_edge, np.full(nx + 1, RECT_Y0_M)]),
            np.column_stack([xs_edge, np.full(nx + 1, RECT_Y1_M)]),
        ]
        for j in range(1, ny_tri):
            xs = (
                np.concatenate(([RECT_X0_M], RECT_X0_M + (np.arange(nx) + 0.5) * dx, [RECT_X1_M]))
                if j % 2 == 1
                else xs_edge
            )
            points.append(np.column_stack([xs, np.full(xs.size, ys[j])]))
        points += _outer_frames(0.0, h_in, h_far, alternate=True)
        vertices = np.vstack(points)
        return triangles_of(vertices)
    if mesh == "voronoi":
        from shapely.geometry import Polygon

        dx, dy = (RECT_X1_M - RECT_X0_M) / nx, (RECT_Y1_M - RECT_Y0_M) / ny
        xs_in = RECT_X0_M + (np.arange(nx) + 0.5) * dx
        ys_in = RECT_Y0_M + (np.arange(ny) + 0.5) * dy
        xx, yy = np.meshgrid(xs_in, ys_in)
        # Mirror a frame of seeds half a cell outside the rectangle so Voronoi edges sit on it.
        mirrors = [
            np.column_stack([xs_in, np.full(nx, RECT_Y0_M - 0.5 * dy)]),
            np.column_stack([xs_in, np.full(nx, RECT_Y1_M + 0.5 * dy)]),
            np.column_stack([np.full(ny, RECT_X0_M - 0.5 * dx), ys_in]),
            np.column_stack([np.full(ny, RECT_X1_M + 0.5 * dx), ys_in]),
            np.array(
                [
                    [RECT_X0_M - 0.5 * dx, RECT_Y0_M - 0.5 * dy],
                    [RECT_X1_M + 0.5 * dx, RECT_Y0_M - 0.5 * dy],
                    [RECT_X1_M + 0.5 * dx, RECT_Y1_M + 0.5 * dy],
                    [RECT_X0_M - 0.5 * dx, RECT_Y1_M + 0.5 * dy],
                ]
            ),
        ]
        seeds = np.vstack(
            [
                np.column_stack([xx.ravel(), yy.ravel()]),
                *mirrors,
                *_outer_frames(0.5 * h_in, h_in, h_far),
            ]
        )
        domain = Polygon([(0.0, 0.0), (DOMAIN_M, 0.0), (DOMAIN_M, DOMAIN_M), (0.0, DOMAIN_M)])
        return voronoi_of(seeds, domain)
    raise ValueError(f"unsupported mesh {mesh!r}")


def build(h: float, mesh: str) -> Model:
    """Square aquifer with uniform recharge on the central rectangle and fixed outer heads."""
    grid = _mound_grid(mesh, h)
    sides = boundary_sides(grid)
    cx, cy = np.asarray(grid.centres, dtype=float).T
    inside = (cx > RECT_X0_M) & (cx < RECT_X1_M) & (cy > RECT_Y0_M) & (cy < RECT_Y1_M)
    recharge = np.where(inside, RECHARGE_M_S, 0.0)
    nstp = max(1, round(CELL_M / h))
    return one_layer_model(
        grid,
        ground=TOP_M,
        bottom=BASE_M,
        K=K_M_S,
        Sy=SY,
        Ss=SS_1_M,
        recharge=recharge,
        time=stepped_time(PERIOD_S, N_PERIODS, nstp=nstp),
        initial=HeadRule("custom", INITIAL_HEAD_M),
        boundaries=tuple(
            fixed_head(side, sides[side], INITIAL_HEAD_M, nper=N_PERIODS)
            for side in ("west", "east", "north", "south")
        ),
    )


def compare(played: Played) -> Comparison:
    """Transect, centre-rise and final-map errors against Hantush (1967) at the cell centres."""
    from scipy.spatial import cKDTree

    centres = np.asarray(played.model.grid.centres, dtype=float)
    tree = cKDTree(centres)
    offsets = np.arange(-TRANSECT_HALF_M, TRANSECT_HALF_M + 0.5 * CELL_M, CELL_M)
    transect_pts = np.column_stack([CENTRE_M + offsets, np.full_like(offsets, CENTRE_M)])
    _, transect_cells = tree.query(transect_pts)
    _, centre_cell = tree.query([CENTRE_M, CENTRE_M])

    heads = played.heads
    tx = centres[transect_cells, 0] - CENTRE_M
    ty = centres[transect_cells, 1] - CENTRE_M
    expected_transect = exact(tx, ty, played.times)
    computed_transect = heads[:, transect_cells]

    cx = centres[int(centre_cell), 0] - CENTRE_M
    cy = centres[int(centre_cell), 1] - CENTRE_M
    expected_centre = exact(np.array([cx]), np.array([cy]), played.times)[:, 0]
    computed_centre = heads[:, int(centre_cell)]

    expected_map = exact(centres[:, 0] - CENTRE_M, centres[:, 1] - CENTRE_M, played.times[-1:])[0]
    errors = {
        "space_time_rmse": rms(computed_transect - expected_transect),
        "space_time_max_error": largest(computed_transect - expected_transect),
        "centre_max_error": largest(computed_centre - expected_centre),
        "final_profile_rmse": rms(computed_transect[-1] - expected_transect[-1]),
        "map_max_error": largest(heads[-1] - expected_map),
    }
    return Comparison(
        errors,
        offsets,
        expected_transect[-1],
        computed_transect[-1],
        ("x - x_c (m)", "head (m)"),
    )


# Smaller of the tolerance of HydroModPy 2 and twice the error measured at h = 20 m (rounded up to two digits).
LIMITS = {
    "modflow6": {
        "space_time_rmse": 0.0032,
        "space_time_max_error": 0.0096,
        "centre_max_error": 0.0096,
        "final_profile_rmse": 0.0026,
        "map_max_error": 0.011,
    },
    "modflow6_irregular_tri": {
        "space_time_rmse": 0.0029,
        "space_time_max_error": 0.0095,
        "centre_max_error": 0.0092,
        "final_profile_rmse": 0.0024,
        "map_max_error": 0.0078,
    },
    "modflow6_voronoi": {
        "space_time_rmse": 0.00399,
        "space_time_max_error": 0.0105,
        "centre_max_error": 0.0105,
        "final_profile_rmse": 0.00404,
        "map_max_error": 0.009,
    },
    "modflow_nwt": {
        "space_time_rmse": 0.0032,
        "space_time_max_error": 0.0096,
        "centre_max_error": 0.0096,
        "final_profile_rmse": 0.0026,
        "map_max_error": 0.011,
    },
    "boussinesq_local": {
        "space_time_rmse": 0.0028,
        "space_time_max_error": 0.0093,
        "centre_max_error": 0.0089,
        "final_profile_rmse": 0.0025,
        "map_max_error": 0.021,
    },
    "boussinesq": {
        "space_time_rmse": 0.0015,
        "space_time_max_error": 0.0059,
        "centre_max_error": 0.0044,
        "final_profile_rmse": 0.0022,
        "map_max_error": 0.018,
    },
}

CASES = {
    "hantush_recharge_mound_2d": Case(
        id="hantush_recharge_mound_2d",
        title="Hantush recharge mound",
        source="Hantush (1967)",
        needs=frozenset({"west", "east", "north", "south", "head_rule", "recharge"}),
        h=CELL_M,
        primary="space_time_rmse",
        build=build,
        compare=compare,
        limits=LIMITS,
        order=None,
        why=(
            "Hantush linearises the nonlinear Boussinesq equation with one mean thickness b(t), "
            "leaving a 3.5e-4 m RMSE linearisation floor (MODFLOW 6 order 0.71, from 1.60e-3 to "
            "9.8e-4 m); two-point Boussinesq flux on graded triangles adds a non-orthogonality "
            "floor (order 0.36, from 1.84e-3 to 1.43e-3 m)."
        ),
    )
}
