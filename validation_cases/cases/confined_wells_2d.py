"""Transient pumping in a confined (Theis 1935) and a leaky confined (Hantush-Jacob 1955) aquifer.

A fully penetrating well pumps Q = 100 m3/day from a homogeneous isotropic confined
aquifer of transmissivity T = 100 m2/day (K = 10 m/day, thickness b = 10 m) and
storativity S = 1e-4 (Ss = 1e-5 1/m). Because MODFLOW 6 writes convertible layers
(icelltype = 1, iconvert = 1), the aquifer stays strictly confined by keeping its initial
head (50 m) well above the layer top (10 m for Theis, 11.001 m for Hantush-Jacob) with
Sy = 1e-10, which plays no part.

1. Confined aquifer (Theis 1935), single layer:

    s(r, t) = Q / (4 pi T) E_1(u),      u = r^2 S / (4 T t),

   evaluated to machine precision by scipy.special.exp1.

2. Leaky confined aquifer (Hantush and Jacob 1955), three layers (a thin high-K fixed-head
   source bed of b_s = 1e-3 m and K_s = 1e6 m/day above a storage-free leaky aquitard of
   b' = 1 m and K' = 0.01 m/day above the pumped confined aquifer):

    s(r, t) = Q / (4 pi T) W(u, r / B),      B = sqrt(T b' / K') = 100 m,
    W(u, beta) = int_u^inf (1 / y) exp(-y - beta^2 / (4 y)) dy,

   integrated over [u, inf) with scipy.integrate.quad (limit = 200, default tolerance
   1.5e-8).

Both cases are played on a telescoping quad grid (modflow6) and on geometrically graded
radial triangle and Voronoi discs (modflow6_irregular_tri, modflow6_voronoi). MODFLOW-NWT
is omitted because hydromodpy/solvers/modflow_nwt/flow.py assumes uniform column widths and clamps all
layers of a static FixedHead cell.
Reference: Theis (1935), Trans. AGU, 16(2), 519-524; Hantush and Jacob (1955), Trans.
AGU, 36(1), 95-100.
"""

from __future__ import annotations

import math

import numpy as np

from hydromodpy.grid import Grid, geometry
from hydromodpy.model import Model
from hydromodpy.model.boundaries import FixedHead
from hydromodpy.model.column import Column
from hydromodpy.model.initial import HeadRule
from hydromodpy.model.wells import Well
from hydromodpy.time import TimeAxis
from validation_cases.grid import Case, Comparison, Played
from validation_cases.meshes import triangles_of, voronoi_of
from validation_cases.models import START

SECONDS_PER_DAY = 86400.0
PUMPING_M3_S = 100.0 / SECONDS_PER_DAY
AQUIFER_THICKNESS_M = 10.0
TRANSMISSIVITY_M2_S = 100.0 / SECONDS_PER_DAY
K_AQUIFER_M_S = TRANSMISSIVITY_M2_S / AQUIFER_THICKNESS_M
STORATIVITY = 1.0e-4
SS_AQUIFER_1_M = STORATIVITY / AQUIFER_THICKNESS_M

AQUITARD_THICKNESS_M = 1.0
K_AQUITARD_M_S = 0.01 / SECONDS_PER_DAY
LEAKAGE_FACTOR_B_M = math.sqrt(TRANSMISSIVITY_M2_S * AQUITARD_THICKNESS_M / K_AQUITARD_M_S)
SOURCE_THICKNESS_M = 1.0e-3
K_SOURCE_M_S = 1.0e6 / SECONDS_PER_DAY

INITIAL_HEAD_M = 50.0
CELL_M = 1.0
GROWTH_RATIO = 1.2
UNIFORM_PATCH_M = 10.0
JITTER = 0.4
SEED = 20261013
THEIS_R_MAX_M = 9000.0
HANTUSH_R_MAX_M = 1000.0

N_PERIODS = 10
THEIS_PERIOD_S = SECONDS_PER_DAY
HANTUSH_PERIOD_S = 432.0
"""The leakage settles in S b' / K' = 0.01 day, so later probes would see a steady drawdown."""

THEIS_STEPS = (20, 1.2)
HANTUSH_STEPS = (80, 1.05)
"""Steps of a period and their growth at h = 1 m. The first Hantush probe sees the error in time."""

OBSERVATION_RADII_M = (10.0, 50.0, 100.0)
OBSERVATION_PERIODS = (1, 3, 10)


def exact_theis(radii_m: np.ndarray, times_s: np.ndarray) -> np.ndarray:
    """Confined Theis (1935) drawdown [m] at radii_m [m] and times_s [s], elementwise."""
    from scipy.special import exp1

    r = np.asarray(radii_m, dtype=float)
    t = np.asarray(times_s, dtype=float)
    u = (r * r * STORATIVITY) / (4.0 * TRANSMISSIVITY_M2_S * t)
    return PUMPING_M3_S / (4.0 * math.pi * TRANSMISSIVITY_M2_S) * np.asarray(exp1(u), dtype=float)


def _hantush_well_function(u: float, beta: float) -> float:
    """Leaky well function W(u, beta) = int_u^inf exp(-y - beta^2 / (4 y)) / y dy."""
    from scipy.integrate import quad

    def integrand(y: float) -> float:
        return math.exp(-y - (beta * beta) / (4.0 * y)) / y

    value, _ = quad(integrand, u, np.inf, limit=200)
    return float(value)


def exact_hantush(radii_m: np.ndarray, times_s: np.ndarray) -> np.ndarray:
    """Leaky Hantush-Jacob (1955) drawdown [m] at radii_m [m] and times_s [s], elementwise."""
    r = np.asarray(radii_m, dtype=float)
    t = np.asarray(times_s, dtype=float)
    r, t = np.broadcast_arrays(r, t)
    out = np.empty(r.shape, dtype=float)
    factor = PUMPING_M3_S / (4.0 * math.pi * TRANSMISSIVITY_M2_S)
    for idx in np.ndindex(r.shape):
        ri, ti = float(r[idx]), float(t[idx])
        u = (ri * ri * STORATIVITY) / (4.0 * TRANSMISSIVITY_M2_S * ti)
        out[idx] = factor * _hantush_well_function(u, ri / LEAKAGE_FACTOR_B_M)
    return out


def _telescoping_axis(h: float, r_max: float) -> np.ndarray:
    """Symmetric 1D cell widths [m]: uniform h near the well, then geometric growth to r_max."""
    scale = CELL_M / h
    n_uniform = max(1, round(UNIFORM_PATCH_M / h))
    growth = 1.0 + (GROWTH_RATIO - 1.0) / scale
    side = [h] * n_uniform
    reach = 0.5 * h + n_uniform * h
    width = h
    while reach < r_max:
        width *= growth
        side.append(width)
        reach += width
    return np.asarray(list(reversed(side)) + [h] + side, dtype=float)


def _telescoping_quad_grid(h: float, r_max: float) -> Grid:
    """Orthogonal telescoping quad grid centred on (0, 0), row 0 north."""
    delta = _telescoping_axis(h, r_max)
    n = delta.size
    half = 0.5 * float(delta.sum())
    x_edges = np.concatenate(([0.0], np.cumsum(delta))) - half
    y_edges = half - np.concatenate(([0.0], np.cumsum(delta)))
    xg, yg = np.meshgrid(x_edges, y_edges)
    vertices = np.column_stack([xg.ravel(), yg.ravel()])
    nx = n + 1
    row, col = np.divmod(np.arange(n * n), n)
    nw = row * nx + col
    sw = (row + 1) * nx + col
    cells = np.column_stack([nw, nw + 1, sw + 1, sw]).astype(np.int64)
    return Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine="regular",
        shape=(n, n),
        crs="EPSG:2154",
    )


def _radial_seeds(r_fine: float, r_max: float, growth: float) -> np.ndarray:
    """Concentric geometric rings of seeds around the origin, with deterministic jitter."""
    rng = np.random.RandomState(SEED)
    n_ring = max(6, round(2.0 * math.pi * 0.866 / (growth - 1.0)))
    radii: list[float] = []
    r = r_fine
    while r <= r_max * (1.0 + 1.0e-9):
        radii.append(r)
        r *= growth
    pts = [np.zeros((1, 2))]
    for k, r in enumerate(radii):
        theta0 = 0.5 * (2.0 * math.pi / n_ring) * (k % 2)
        theta = theta0 + 2.0 * math.pi * np.arange(n_ring) / n_ring
        radial_step = r * (1.0 - 1.0 / growth)
        arc_step = 2.0 * math.pi * r / n_ring
        dr = (
            np.zeros(n_ring)
            if k == len(radii) - 1
            else rng.uniform(-1.0, 1.0, n_ring) * JITTER * radial_step
        )
        dt = rng.uniform(-1.0, 1.0, n_ring) * JITTER * arc_step / r
        rr, tt = r + dr, theta + dt
        pts.append(np.column_stack([rr * np.cos(tt), rr * np.sin(tt)]))
    return np.vstack(pts)


def _radial_grid(mesh: str, h: float, r_max: float) -> Grid:
    """Telescoping quad grid (regular) or geometrically graded radial disc (triangle, voronoi)."""
    if mesh == "regular":
        return _telescoping_quad_grid(h, r_max)
    growth = 1.0 + (GROWTH_RATIO - 1.0) * (h / CELL_M)
    pts = _radial_seeds(h, r_max, growth)
    if mesh == "triangle":
        return triangles_of(pts)
    if mesh == "voronoi":
        from shapely.geometry import Point

        r_last = float(np.hypot(pts[:, 0], pts[:, 1]).max())
        clip = Point(0.0, 0.0).buffer(r_last * (1.0 + 0.5 * (growth - 1.0)), quad_segs=64)
        return voronoi_of(pts, clip)
    raise ValueError(f"unsupported mesh {mesh!r}")


def _outer_boundary_cells(grid: Grid) -> np.ndarray:
    """Sorted cell ids that own at least one exterior boundary edge."""
    edge_cells = geometry(grid).edge_cells
    return np.unique(edge_cells[edge_cells[:, 1] < 0, 0]).astype(np.int64)


def _graded_time(h: float, period_s: float, steps: tuple[int, float]) -> TimeAxis:
    """Ten equal transient periods with geometrically growing steps scaled with h."""
    scale = CELL_M / h
    nstp = max(1, round(steps[0] * scale))
    tsmult = steps[1] ** (1.0 / scale)
    ends = START + (np.arange(1, N_PERIODS + 1) * round(period_s)).astype("timedelta64[s]")
    return TimeAxis(
        start=START,
        ends=ends,
        steady=np.zeros(N_PERIODS, dtype=bool),
        nstp=np.full(N_PERIODS, nstp, dtype=np.int64),
        tsmult=np.full(N_PERIODS, tsmult, dtype=float),
    )


def _well_cell(grid: Grid) -> int:
    """Cell containing the origin (0, 0) on an irregular mesh, or the centre cell of a quad grid."""
    if grid.shape is not None:
        nrow, ncol = grid.shape
        return (nrow // 2) * ncol + (ncol // 2)
    centres = np.asarray(grid.centres, dtype=float)
    return int(np.argmin(np.hypot(centres[:, 0], centres[:, 1])))


def build_theis(h: float, mesh: str) -> Model:
    """Single-layer confined aquifer (top 10 m, base 0 m, head 50 m) with a central well."""
    grid = _radial_grid(mesh, h, THEIS_R_MAX_M)
    n = grid.n_cells
    bnd = _outer_boundary_cells(grid)
    column = Column(
        ground=np.full(n, AQUIFER_THICKNESS_M),
        top=np.full(n, AQUIFER_THICKNESS_M),
        botm=np.zeros((1, n)),
        idomain=np.ones((1, n), dtype=np.int32),
    )
    return Model(
        grid=grid,
        column=column,
        ground=np.full(n, AQUIFER_THICKNESS_M),
        K=np.full((1, n), K_AQUIFER_M_S),
        K33=np.full((1, n), K_AQUIFER_M_S),
        # Positive dummy Sy satisfies require_positive_storage; never activates while head > top.
        Sy=np.full((1, n), 1.0e-10),
        Ss=np.full((1, n), SS_AQUIFER_1_M),
        time=_graded_time(h, THEIS_PERIOD_S, THEIS_STEPS),
        recharge=np.zeros((N_PERIODS, n)),
        initial=HeadRule("custom", INITIAL_HEAD_M),
        boundaries=(
            FixedHead(
                name="rim",
                where="top",
                layers=np.zeros(bnd.size, dtype=np.int64),
                cells=bnd,
                head=np.full((N_PERIODS, bnd.size), INITIAL_HEAD_M),
            ),
        ),
        wells=(
            Well(name="P1", layer=0, cell=_well_cell(grid), rate=np.full(N_PERIODS, -PUMPING_M3_S)),
        ),
    )


def build_hantush(h: float, mesh: str) -> Model:
    """Three-layer leaky confined sandwich: fixed-head source / aquitard / pumped aquifer."""
    grid = _radial_grid(mesh, h, HANTUSH_R_MAX_M)
    n = grid.n_cells
    bnd = _outer_boundary_cells(grid)
    top_elev = AQUIFER_THICKNESS_M + AQUITARD_THICKNESS_M + SOURCE_THICKNESS_M
    botm = np.vstack(
        [
            np.full(n, AQUIFER_THICKNESS_M + AQUITARD_THICKNESS_M),
            np.full(n, AQUIFER_THICKNESS_M),
            np.zeros(n),
        ]
    )
    column = Column(
        ground=np.full(n, top_elev),
        top=np.full(n, top_elev),
        botm=botm,
        idomain=np.ones((3, n), dtype=np.int32),
    )
    k = np.vstack(
        [
            np.full(n, K_SOURCE_M_S),
            np.full(n, K_AQUITARD_M_S),
            np.full(n, K_AQUIFER_M_S),
        ]
    )
    ss = np.vstack([np.zeros(n), np.zeros(n), np.full(n, SS_AQUIFER_1_M)])
    return Model(
        grid=grid,
        column=column,
        ground=np.full(n, top_elev),
        K=k,
        K33=k.copy(),
        # Positive dummy Sy satisfies require_positive_storage; never activates while head > top.
        Sy=np.full((3, n), 1.0e-10),
        Ss=ss,
        time=_graded_time(h, HANTUSH_PERIOD_S, HANTUSH_STEPS),
        recharge=np.zeros((N_PERIODS, n)),
        initial=HeadRule("custom", INITIAL_HEAD_M),
        boundaries=(
            FixedHead(
                name="source",
                where="top",
                layers=np.zeros(n, dtype=np.int64),
                cells=np.arange(n, dtype=np.int64),
                head=np.full((N_PERIODS, n), INITIAL_HEAD_M),
            ),
            FixedHead(
                name="rim",
                where="top",
                layers=np.full(bnd.size, 2, dtype=np.int64),
                cells=bnd,
                head=np.full((N_PERIODS, bnd.size), INITIAL_HEAD_M),
            ),
        ),
        wells=(
            Well(name="P1", layer=2, cell=_well_cell(grid), rate=np.full(N_PERIODS, -PUMPING_M3_S)),
        ),
    )


def _compare_probes(played: Played, layer: int, exact_fn) -> Comparison:
    """Compare simulated and exact drawdowns on the 9 (r, t) probes in `layer`."""
    centres = np.asarray(played.model.grid.centres, dtype=float)
    # centred on the cell of the origin, so a well the model puts elsewhere is an error
    wx, wy = centres[_well_cell(played.model.grid)]
    heads = np.asarray(played.fields["head"], dtype=float)[:, layer, :]

    computed: list[float] = []
    expected: list[float] = []
    for radius in OBSERVATION_RADII_M:
        obs = int(np.argmin(np.hypot(centres[:, 0] - (wx + radius), centres[:, 1] - wy)))
        r_cell = float(np.hypot(centres[obs, 0] - wx, centres[obs, 1] - wy))
        for period in OBSERVATION_PERIODS:
            t_idx = int(np.argmin(np.abs(played.times - played.times[-1] * period / N_PERIODS)))
            computed.append(INITIAL_HEAD_M - float(heads[t_idx, obs]))
            expected.append(float(exact_fn(r_cell, float(played.times[t_idx]))))

    comp = np.asarray(computed, dtype=float)
    ref = np.asarray(expected, dtype=float)
    one_minus_nse = float(np.sum((comp - ref) ** 2) / np.sum((ref - ref.mean()) ** 2))
    max_rel = float(np.max(np.abs(comp - ref) / np.maximum(np.abs(ref), 1.0e-12)))

    # Radial drawdown profile at the final time for plotting (at most 80 points).
    radii = np.hypot(centres[:, 0] - wx, centres[:, 1] - wy)
    keep = (radii >= 5.0) & (radii <= 500.0)
    order = np.argsort(radii[keep])
    pick = order[np.unique(np.linspace(0, order.size - 1, min(order.size, 80)).astype(int))]
    r_curve = radii[keep][pick]
    comp_curve = INITIAL_HEAD_M - heads[-1, keep][pick]
    ref_curve = exact_fn(r_curve, float(played.times[-1]))
    return Comparison(
        {"one_minus_nse": one_minus_nse, "max_rel_error": max_rel},
        r_curve,
        ref_curve,
        comp_curve,
        ("r (m)", "drawdown (m)"),
    )


def compare_theis(played: Played) -> Comparison:
    """Theis (1935) probe errors (1 - NSE and max relative drawdown error)."""
    return _compare_probes(played, 0, exact_theis)


def compare_hantush(played: Played) -> Comparison:
    """Hantush-Jacob (1955) probe errors in layer 2 (pumped confined aquifer)."""
    return _compare_probes(played, 2, exact_hantush)


# Smaller of the tolerance of HydroModPy 2 and twice the
# error measured at h = 1 m (rounded up to two digits).
THEIS_LIMITS = {
    "modflow6": {"one_minus_nse": 0.0003, "max_rel_error": 0.0088},
    "modflow6_irregular_tri": {"one_minus_nse": 0.00021, "max_rel_error": 0.01},
    "modflow6_voronoi": {"one_minus_nse": 0.0044, "max_rel_error": 0.0229},
}

HANTUSH_LIMITS = {
    "modflow6": {"one_minus_nse": 0.00012, "max_rel_error": 0.016},
    "modflow6_irregular_tri": {"one_minus_nse": 2.1e-5, "max_rel_error": 0.019},
    # above the 0.02 of HydroModPy 2, whose probes all stood after the leakage had settled
    "modflow6_voronoi": {"one_minus_nse": 0.0012, "max_rel_error": 0.059},
}

# Confined flow is linear (h > top everywhere): keep MODERATE (BCGS + ILU(0), avoiding
# ILUT stagnation on XT3D triangles) with no Newton or DBD under-relaxation damping.
CONFINED_MF6_OPTIONS = {
    "newton": False,
    "under_relaxation": "none",
    "outer_dvclose": 1.0e-6,
    "inner_dvclose": 1.0e-8,
    "inner_rclose": 1.0e-6,
}

CASES = {
    "theis_confined_pumping_2d": Case(
        id="theis_confined_pumping_2d",
        title="Confined pumping (Theis)",
        source="Theis (1935)",
        needs=frozenset({"head_rule", "wells"}),
        h=CELL_M,
        primary="max_rel_error",
        build=build_theis,
        compare=compare_theis,
        limits=THEIS_LIMITS,
        order=None,
        why=(
            "The 9 discrete probes snap to cells of a geometrically graded, jittered mesh; on the "
            "telescoping grid max_rel_error moves from 0.00438 to 0.00310 (order 0.50) due to the "
            "point-well cell discretisation, while Voronoi moves from 0.0208 to 0.0079 (order 1.39)."
        ),
        options={"modflow6": CONFINED_MF6_OPTIONS},
        slow=True,
    ),
    "hantush_jacob_leaky_aquifer_2d": Case(
        id="hantush_jacob_leaky_aquifer_2d",
        title="Leaky confined pumping (Hantush-Jacob)",
        source="Hantush and Jacob (1955)",
        needs=frozenset({"head_rule", "wells", "layers"}),
        h=CELL_M,
        primary="max_rel_error",
        build=build_hantush,
        compare=compare_hantush,
        limits=HANTUSH_LIMITS,
        order=None,
        why=(
            "The 9 discrete probes snap to cells of a jittered radial mesh across three layers; "
            "max_rel_error moves from 0.0080 to 0.0046 on the telescoping grid (order 0.81) and from "
            "0.0295 to 0.0120 on Voronoi (order 1.29)."
        ),
        options={"modflow6": CONFINED_MF6_OPTIONS},
    ),
}
