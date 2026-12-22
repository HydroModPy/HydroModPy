"""Stream depletion and image-well drawdown beside a straight stream (800 x 1610 m).

A well at (105, 805) m pumps Q = 300 m3/day from a homogeneous unconfined aquifer of
initial head 30 m, base at 0 m, top at 40 m, K = 1e-4 m/s, Sy = 0.1, and Ss = 1e-7 1/m.
The west side (x = 0) represents a fully penetrating straight stream held at 30 m; the
other three sides are closed, at least 6.6 well-to-stream distances away.

Replacing the stream by an image recharge well mirrored across the stream line x = x_s
gives the linearised drawdown s(x, y, t) with T = K b and S = Sy (Theis 1941):

    s(x, y, t) = Q / (4 pi T) [E_1(r_1^2 S / (4 T t)) - E_1(r_2^2 S / (4 T t))],

where r_1 is the distance to the well (x_w, y_w) and r_2 to its image (2 x_s - x_w, y_w).
With well-to-stream distance a = x_w - x_s, the instantaneous stream depletion fraction
is Q_s(t) / Q = erfc(c / sqrt(t)), c = sqrt(S a^2 / (4 T)) (Glover and Balmer 1954).
Because every solver stores the mean flux over each stress period [t_0, t_1], the
reference depletion is the exact period mean (I(t_1) - I(t_0)) / (t_1 - t_0) with

    I(t) = (t + 2 c^2) erfc(c / sqrt(t)) - 2 c sqrt(t / pi) exp(-c^2 / t).

Reference: Theis (1941), Trans. AGU, 22(3), 734-738; Glover and Balmer (1954), Trans.
AGU, 35(3), 468-470.
"""

from __future__ import annotations

import math

import numpy as np

from hydromodpy.grid import Grid, geometry
from hydromodpy.model import Model
from hydromodpy.model.initial import HeadRule
from hydromodpy.model.wells import Well
from validation_cases.grid import Case, Comparison, Played
from validation_cases.measures import largest, rms
from validation_cases.meshes import boundary_sides, box_grid, triangles_of, voronoi_of
from validation_cases.models import fixed_head, one_layer_model, stepped_time

LENGTH_X_M, LENGTH_Y_M, CELL_M = 800.0, 1610.0, 10.0
WELL_X_M, WELL_Y_M = 105.0, 805.0
TOP_M, BASE_M, INITIAL_HEAD_M = 40.0, 0.0, 30.0
REF_THICKNESS_M = 30.0
K_M_S, SY, SS_1_M = 1.0e-4, 0.1, 1.0e-7
PUMPING_M3_S = 300.0 / 86400.0
PERIOD_S, N_PERIODS, BASE_NSTP = 43200.0, 40, 4
RING_RADIUS_M = 92.0
STREAM_GRADED_M = 600.0
MONITOR_POINTS_M = (
    (35.0, 805.0),
    (55.0, 805.0),
    (75.0, 805.0),
    (155.0, 805.0),
    (205.0, 805.0),
    (105.0, 905.0),
)


def exact_drawdown(
    x_m: np.ndarray,
    y_m: np.ndarray,
    times_s: np.ndarray,
    well_xy: tuple[float, float],
    stream_x: float,
) -> np.ndarray:
    """Image-well drawdown [m] at (x_m, y_m) [m] and times_s [s], shape (nt, npts)."""
    from scipy.special import exp1

    x = np.asarray(x_m, dtype=float).reshape(-1)
    y = np.asarray(y_m, dtype=float).reshape(-1)
    t = np.asarray(times_s, dtype=float).reshape(-1)
    wx, wy = well_xy
    image_x = 2.0 * stream_x - wx
    r1_sq = (x - wx) ** 2 + (y - wy) ** 2
    r2_sq = (x - image_x) ** 2 + (y - wy) ** 2
    transmissivity = K_M_S * REF_THICKNESS_M
    scale = SY / (4.0 * transmissivity * t[:, None])
    w = np.asarray(exp1(r1_sq[None, :] * scale) - exp1(r2_sq[None, :] * scale), dtype=float)
    return PUMPING_M3_S * w / (4.0 * math.pi * transmissivity)


def exact_depletion(t0_s: np.ndarray, t1_s: np.ndarray, distance_m: float) -> np.ndarray:
    """Exact mean stream depletion fraction Q_s / Q over each period [t0_s, t1_s] [s]."""
    from scipy.special import erfc

    t0 = np.asarray(t0_s, dtype=float).reshape(-1)
    t1 = np.asarray(t1_s, dtype=float).reshape(-1)
    transmissivity = K_M_S * REF_THICKNESS_M
    c_sq = SY * distance_m**2 / (4.0 * transmissivity)
    c = math.sqrt(c_sq)

    def antiderivative(t: np.ndarray) -> np.ndarray:
        out = np.zeros_like(t)
        pos = t > 0.0
        tp = t[pos]
        out[pos] = (tp + 2.0 * c_sq) * erfc(c / np.sqrt(tp)) - 2.0 * c * np.sqrt(
            tp / math.pi
        ) * np.exp(-c_sq / tp)
        return out

    return (antiderivative(t1) - antiderivative(t0)) / (t1 - t0)


def _stream_grid(mesh: str, h: float) -> Grid:
    """Mesh of pitch `h` [m] refined near the well (0.4 h) and the west stream (h)."""
    if mesh == "regular":
        return box_grid("regular", LENGTH_X_M, LENGTH_Y_M, h)
    h_well, h_stream, h_far = 0.4 * h, h, 6.0 * h
    rings = [np.array([[WELL_X_M, WELL_Y_M]])]
    r, idx = 0.0, 0
    while True:
        step = h_well + (h_stream - h_well) * min(r / 90.0, 1.0)
        r_next = r + step * float(np.sqrt(3.0)) / 2.0
        if r_next > RING_RADIUS_M:
            break
        r = r_next
        idx += 1
        n_nodes = max(6, round(2.0 * math.pi * r / step))
        theta = 2.0 * math.pi * (np.arange(n_nodes) + 0.5 * (idx % 2)) / n_nodes
        rings.append(np.column_stack([WELL_X_M + r * np.cos(theta), WELL_Y_M + r * np.sin(theta)]))
    well_pts = np.vstack(rings)

    columns: list[np.ndarray] = []
    x, col = 0.0, 0
    while True:
        step = h_stream + (h_far - h_stream) * min(x / STREAM_GRADED_M, 1.0)
        ny = max(2, round(LENGTH_Y_M / step))
        ys = np.linspace(0.0, LENGTH_Y_M, ny + 1)
        if col % 2 == 1 and ys.size > 2:
            ys = np.concatenate(([0.0], 0.5 * (ys[:-1] + ys[1:]), [LENGTH_Y_M]))
        pts = np.column_stack([np.full(ys.size, x), ys])
        on_edge = (x == 0.0) | (x == LENGTH_X_M) | (ys == 0.0) | (ys == LENGTH_Y_M)
        far_from_well = np.hypot(pts[:, 0] - WELL_X_M, pts[:, 1] - WELL_Y_M) > (
            RING_RADIUS_M + 0.5 * h_stream
        )
        columns.append(pts[on_edge | far_from_well])
        if x >= LENGTH_X_M:
            break
        x_next = x + step * float(np.sqrt(3.0)) / 2.0
        x = LENGTH_X_M if x_next >= LENGTH_X_M - 0.4 * step else x_next
        col += 1

    vertices = np.vstack([well_pts, *columns])
    if mesh == "triangle":
        from scipy.spatial import Delaunay

        # Smooth interior nodes to keep near-equilateral triangles for two-point Boussinesq fluxes.
        fixed = (
            (vertices[:, 0] <= 1.0e-6)
            | (vertices[:, 0] >= LENGTH_X_M - 1.0e-6)
            | (vertices[:, 1] <= 1.0e-6)
            | (vertices[:, 1] >= LENGTH_Y_M - 1.0e-6)
            | (np.hypot(vertices[:, 0] - WELL_X_M, vertices[:, 1] - WELL_Y_M) < 1.0e-6)
        )
        pts = vertices.copy()
        for _ in range(15):
            tri = Delaunay(pts).simplices
            edges = np.vstack([tri[:, [0, 1]], tri[:, [1, 2]], tri[:, [2, 0]]])
            edges = np.vstack([edges, edges[:, ::-1]])
            deg = np.bincount(edges[:, 0], minlength=len(pts))
            sx = np.bincount(edges[:, 0], weights=pts[edges[:, 1], 0], minlength=len(pts))
            sy = np.bincount(edges[:, 0], weights=pts[edges[:, 1], 1], minlength=len(pts))
            move = (~fixed) & (deg > 0)
            pts[move, 0] = 0.5 * pts[move, 0] + 0.5 * sx[move] / deg[move]
            pts[move, 1] = 0.5 * pts[move, 1] + 0.5 * sy[move] / deg[move]
        return triangles_of(pts)
    if mesh == "voronoi":
        from shapely.geometry import Polygon

        domain = Polygon(
            [(0.0, 0.0), (LENGTH_X_M, 0.0), (LENGTH_X_M, LENGTH_Y_M), (0.0, LENGTH_Y_M)]
        )
        return voronoi_of(vertices, domain)
    raise ValueError(f"unsupported mesh {mesh!r}")


def build(h: float, mesh: str) -> Model:
    """Aquifer with a fixed-head stream on the west side and one pumping well at (105, 805) m."""
    grid = _stream_grid(mesh, h)
    sides = boundary_sides(grid)
    centres = np.asarray(grid.centres, dtype=float)
    well_cell = int(np.argmin(np.hypot(centres[:, 0] - WELL_X_M, centres[:, 1] - WELL_Y_M)))
    nstp = max(1, round(BASE_NSTP * CELL_M / h))
    return one_layer_model(
        grid,
        ground=TOP_M,
        bottom=BASE_M,
        K=K_M_S,
        Sy=SY,
        Ss=SS_1_M,
        time=stepped_time(PERIOD_S, N_PERIODS, nstp=nstp),
        initial=HeadRule("custom", INITIAL_HEAD_M),
        boundaries=(fixed_head("west", sides["west"], INITIAL_HEAD_M, nper=N_PERIODS),),
        wells=(Well(name="P1", layer=0, cell=well_cell, rate=np.full(N_PERIODS, -PUMPING_M3_S)),),
    )


def _effective_stream_x(grid: Grid, well_y: float) -> tuple[np.ndarray, float]:
    """West stream cell ids and their steady flux-weighted mean x abscissa [m]."""
    geo = geometry(grid)
    bnd = geo.edge_cells[:, 1] < 0
    west_edges = np.flatnonzero(bnd & np.isclose(geo.edge_midpoint[:, 0], 0.0, atol=1.0e-6))
    cells = geo.edge_cells[west_edges, 0].astype(np.int64)
    nodes = geo.edge_nodes[west_edges]
    ys = np.asarray(grid.vertices, dtype=float)[nodes, 1]
    y_lo, y_hi = np.minimum(ys[:, 0], ys[:, 1]), np.maximum(ys[:, 0], ys[:, 1])
    # Weight each boundary edge by its share of the steady-state depletion flux a / (a^2 + y^2).
    weights = np.arctan((y_hi - well_y) / WELL_X_M) - np.arctan((y_lo - well_y) / WELL_X_M)
    x_cells = np.asarray(grid.centres, dtype=float)[cells, 0]
    return np.unique(cells), float(np.average(x_cells, weights=weights))


def compare(played: Played) -> Comparison:
    """Stream depletion fraction and monitor-point drawdown errors against Glover-Balmer."""
    from scipy.spatial import cKDTree

    grid = played.model.grid
    centres = np.asarray(grid.centres, dtype=float)
    well_cell = played.model.wells[0].cell
    well_xy = (float(centres[well_cell, 0]), float(centres[well_cell, 1]))
    stream_cells, stream_x = _effective_stream_x(grid, well_xy[1])
    distance = well_xy[0] - stream_x

    chd_flux = np.asarray(played.fields["budget_constant_head"], dtype=float)[:, 0, :]
    computed_depletion = chd_flux[:, stream_cells].sum(axis=1) / PUMPING_M3_S
    t1 = played.times
    t0 = np.concatenate(([0.0], t1[:-1]))
    expected_depletion = exact_depletion(t0, t1, distance)

    points = np.asarray(MONITOR_POINTS_M, dtype=float)
    _, monitor_cells = cKDTree(centres).query(points)
    monitor_xy = centres[monitor_cells]
    heads = played.heads
    computed_drawdown = INITIAL_HEAD_M - heads[:, monitor_cells]
    expected_drawdown = exact_drawdown(monitor_xy[:, 0], monitor_xy[:, 1], t1, well_xy, stream_x)

    residual_dd = computed_drawdown - expected_drawdown
    residual_dep = computed_depletion - expected_depletion
    errors = {
        "depletion_max_error": largest(residual_dep),
        "depletion_final_error": float(abs(residual_dep[-1])),
        "space_time_rmse": rms(residual_dd),
        "space_time_max_error": largest(residual_dd),
        "final_time_rmse": rms(residual_dd[-1]),
        "final_time_max_error": largest(residual_dd[-1]),
        "well_drawdown_fraction": float(
            np.max(INITIAL_HEAD_M - heads[:, well_cell]) / REF_THICKNESS_M
        ),
    }
    return Comparison(
        errors,
        t1 / 86400.0,
        expected_depletion,
        computed_depletion,
        ("time (d)", "Qs / Q (-)"),
    )


# Smaller of the tolerance of HydroModPy 2 and twice the error measured at h = 10 m (rounded up to two digits).
# well_drawdown_fraction keeps the 5 % physical linearisation bound of HydroModPy 2.
LIMITS = {
    "modflow6": {
        "depletion_max_error": 0.029,
        "depletion_final_error": 0.00069,
        "space_time_rmse": 0.0031,
        "space_time_max_error": 0.013,
        "final_time_rmse": 0.0034,
        "final_time_max_error": 0.0071,
        "well_drawdown_fraction": 0.05,
    },
    "modflow6_irregular_tri": {
        "depletion_max_error": 0.025,
        "depletion_final_error": 0.0006,
        "space_time_rmse": 0.0024,
        "space_time_max_error": 0.012,
        "final_time_rmse": 0.0015,
        "final_time_max_error": 0.003,
        "well_drawdown_fraction": 0.05,
    },
    "modflow6_voronoi": {
        "depletion_max_error": 0.0248,
        "depletion_final_error": 0.000991,
        "space_time_rmse": 0.00239,
        "space_time_max_error": 0.016,
        "final_time_rmse": 0.000992,
        "final_time_max_error": 0.0019,
        "well_drawdown_fraction": 0.05,
    },
    "modflow_nwt": {
        "depletion_max_error": 0.029,
        "depletion_final_error": 0.00069,
        "space_time_rmse": 0.0031,
        "space_time_max_error": 0.013,
        "final_time_rmse": 0.0034,
        "final_time_max_error": 0.0071,
        "well_drawdown_fraction": 0.05,
    },
    "boussinesq_local": {
        "depletion_max_error": 0.028,
        "depletion_final_error": 0.00084,
        "space_time_rmse": 0.0056,
        "space_time_max_error": 0.013,
        "final_time_rmse": 0.0063,
        "final_time_max_error": 0.013,
        "well_drawdown_fraction": 0.05,
    },
    "boussinesq": {
        "depletion_max_error": 0.028,
        "depletion_final_error": 0.00084,
        "space_time_rmse": 0.0056,
        "space_time_max_error": 0.013,
        "final_time_rmse": 0.0063,
        "final_time_max_error": 0.013,
        "well_drawdown_fraction": 0.05,
    },
}

CASES = {
    "stream_depletion_glover_balmer_2d": Case(
        id="stream_depletion_glover_balmer_2d",
        title="Stream depletion by a well",
        source="Glover and Balmer (1954); Theis (1941)",
        needs=frozenset({"west", "head_rule", "wells"}),
        h=CELL_M,
        primary="depletion_max_error",
        build=build,
        compare=compare,
        limits=LIMITS,
        # One TS step per sub-step so PETSc takes the same 4 steps per period as MODFLOW.
        options={"boussinesq": {"ts_steps": 1}},
        slow=True,
    )
}
