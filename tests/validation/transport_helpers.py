"""Shared machinery for the transport validation tests: exact solutions, column and strip builders, runners.

The transports of this tree take the solute in with the recharge, so the inlet of a
validation column is a flux (third-type boundary), not a fixed concentration: the exact
resident concentration is the Lapidus and Amundson (1952) solution, tabulated by van
Genuchten and Alves (1982) as solution A2. Ogata and Banks (1961) is the fixed
concentration inlet of the same advection-dispersion equation and is kept here to check
the formula numerically. All quantities are SI (m, s, m/s, kg/m3); the column constants
are the ones of the case: 50 m long, 0.1 m cells, pore velocity 0.1 m/day, porosity 0.3,
dispersion 0.01 m2/day, 200 steps in 100 days.
"""

from __future__ import annotations

import numpy as np
from flow_helpers import boundary_sides, box_grid, one_layer_model

from hydromodpy.call import Call
from hydromodpy.grid import Grid, geometry
from hydromodpy.model.boundaries import FixedHead
from hydromodpy.model.initial import HeadRule
from hydromodpy.solvers import mf6, read, solve
from hydromodpy.store import MemoryStore
from hydromodpy.time import TimeAxis

SECONDS_PER_DAY = 86400.0

# --- the column of the advection-dispersion case ---------------------------------------------

COLUMN_LENGTH_M = 50.0
CELL_M = 0.1
PORE_VELOCITY_M_PER_DAY = 0.1
POROSITY = 0.3
DISPERSION_M2_PER_DAY = 0.01
INLET_CONCENTRATION = 1.0
AQUIFER_TOP_M = 10.0
AQUIFER_BOTTOM_M = 0.0
HYDRAULIC_CONDUCTIVITY_M_PER_DAY = 10.0
OUTLET_HEAD_M = 20.0
RUN_DAYS = 100.0
TRANSPORT_STEPS = 200
PROBE_X_M = (1.0, 5.0, 10.0, 20.0)
PROBE_TIMES_D = (20.0, 60.0, 100.0)

# Rows of cells across the strip: one for the quads, three for the unstructured meshes.
COLUMN_ROWS = {"regular": 1, "triangle": 3, "voronoi": 3}

# The heads of the column stay above its top, so every cell is confined and its saturated
# thickness is exactly the aquifer thickness: the pore velocity is uniform at v = q / n.
# The residual error of v is the closure of the flow solve, read from the heads in the test.
MF6_RUNTIME = {
    "mf6_ims_complexity": "MODERATE",
    "mf6_newton": False,
    "mf6_backtracking_number": 10,
    "mf6_outer_dvclose": 1e-8,
    "mf6_inner_dvclose": 1e-9,
    "mf6_inner_rclose": 1e-9,
    "mf6_outer_maximum": 500,
    "mf6_inner_maximum": 5000,
    "mf6_linear_acceleration": "BICGSTAB",
    "mf6_preconditioner_levels": 10,
    "mf6_preconditioner_drop_tolerance": 1e-10,
    "output_level": "step",
}
"""The linear settings the long thin strips need: without the deep ILUT the XT3D matrix of a
1500-cell strip stalls above a 1e-6 m closure."""


# --- the exact solutions of the 1D advection-dispersion equation ------------------------------


def flux_inlet_concentration(x, t, v, d, c0):
    """Resident concentration c(x, t) for a continuous flux inlet at x = 0.

    Van Genuchten and Alves (1982) solution A2 (Lapidus and Amundson 1952), for
    dc/dt = d cxx - v cx with the third-type boundary v c - d cx = v c0 at x = 0 and
    c = 0 at t = 0. The last term is evaluated through its log, because exp(v x / d)
    overflows float64 where erfc of the matching argument vanishes.
    """
    from scipy.special import erfc, log_ndtr

    x = np.asarray(x, dtype=float)
    t = float(t)
    if t <= 0.0:
        return np.zeros_like(x)
    root = 2.0 * np.sqrt(d * t)
    front = x - v * t
    term1 = 0.5 * erfc(front / root)
    term2 = np.sqrt(v * v * t / (np.pi * d)) * np.exp(-(front**2) / (4.0 * d * t))
    log_product = v * x / d + np.log(2.0) + log_ndtr(-(x + v * t) / root * np.sqrt(2.0))
    with np.errstate(over="ignore"):
        term3 = -0.5 * (1.0 + v * x / d + v * v * t / d) * np.exp(log_product)
    term3 = np.where(np.isfinite(term3), term3, 0.0)
    return c0 * (term1 + term2 + term3)


def ogata_banks_concentration(x, t, v, d, c0):
    """Resident concentration c(x, t) for a fixed concentration c0 at x = 0 (Ogata and Banks 1961)."""
    from scipy.special import erfc, log_ndtr

    x = np.asarray(x, dtype=float)
    t = float(t)
    if t <= 0.0:
        return np.where(x <= 0.0, c0, 0.0)
    root = 2.0 * np.sqrt(d * t)
    log_product = v * x / d + np.log(2.0) + log_ndtr(-(x + v * t) / root * np.sqrt(2.0))
    with np.errstate(over="ignore"):
        term2 = np.exp(log_product)
    term2 = np.where(np.isfinite(term2), term2, 0.0)
    return c0 * 0.5 * (erfc((x - v * t) / root) + term2)


def check_exact_solution(exact, v, d, c0):
    """Check an exact solution by numerical derivatives: the residual of the equation and the inlet.

    Returns ``(max relative residual of dc/dt = d cxx - v cx, max relative error of the
    inlet condition)`` on a fine grid. For the flux inlet the inlet condition is
    ``v c - d cx = v c0`` at x = 0; for Ogata and Banks it is ``c(0, t) = c0``.
    """
    x = np.linspace(0.02, 30.0, 2401)
    times = np.linspace(2.0 * SECONDS_PER_DAY, RUN_DAYS * SECONDS_PER_DAY, 400)
    dx = x[1] - x[0]
    dt = times[1] - times[0]
    max_residual = 0.0
    for t in times[1:-1]:
        c = exact(x, t, v, d, c0)
        dcdt = (exact(x, t + dt, v, d, c0) - exact(x, t - dt, v, d, c0)) / (2.0 * dt)
        cxx = (exact(x + dx, t, v, d, c0) - 2.0 * c + exact(x - dx, t, v, d, c0)) / dx**2
        cx = (exact(x + dx, t, v, d, c0) - exact(x - dx, t, v, d, c0)) / (2.0 * dx)
        residual = dcdt - d * cxx + v * cx
        # only where the solute is, the finite differences of the sharp leading edge are
        # the error there, not the formula; the scale keeps a floor at c0 * v / length
        scale = np.abs(dcdt) + np.abs(d * cxx) + np.abs(v * cx)
        floor = c0 * v / 50.0
        where = c > 1.0e-2 * c0
        max_residual = max(
            max_residual, float(np.max(np.abs(residual[where]) / np.maximum(scale[where], floor)))
        )
    max_inlet = 0.0
    for t in times:
        c0x = float(exact(np.array([0.0]), t, v, d, c0)[0])
        cx0 = (float(exact(np.array([dx]), t, v, d, c0)[0]) - c0x) / dx
        if exact is ogata_banks_concentration:
            max_inlet = max(max_inlet, abs(c0x - c0) / c0)
        else:
            max_inlet = max(max_inlet, abs(v * c0x - d * cx0 - v * c0) / (v * c0))
    return max_residual, max_inlet


# --- the models ---------------------------------------------------------------------------------


def time_axis(nper: int, perlen_s: float, nstp: int, steady: bool) -> TimeAxis:
    """A time axis of ``nper`` periods of ``perlen_s`` seconds with ``nstp`` steps each."""
    start = np.datetime64("2003-01-01T00:00:00", "s")
    ends = start + (np.arange(1, nper + 1) * int(round(perlen_s))).astype("timedelta64[s]")
    return TimeAxis(
        start=start,
        ends=np.asarray(ends, dtype="datetime64[s]"),
        steady=np.full(nper, steady, dtype=bool),
        nstp=np.full(nper, nstp, dtype=np.int64),
        tsmult=np.ones(nper),
    )


def column_model(
    engine: str, nper: int, perlen_s: float, nstp: int, h: float = CELL_M, steady: bool = True
):
    """The recharge-driven column on a strip mesh: recharge on the west cells, one CHD at the outlet.

    The recharge of each west cell carries the whole flow of the column at the inlet
    concentration, so the solute flux at the inlet is exactly v c0 and the column is a
    flux inlet. Returns ``(model, grid, west_cells, east_cells)``.
    """
    rows = COLUMN_ROWS[engine]
    grid = box_grid(engine, COLUMN_LENGTH_M, h * rows, h)
    n = grid.n_cells
    centres = np.asarray(grid.centres)
    areas = geometry(grid).areas
    sides = boundary_sides(grid)
    west, east = sides["west"], sides["east"]
    thickness = AQUIFER_TOP_M - AQUIFER_BOTTOM_M
    darcy = PORE_VELOCITY_M_PER_DAY / SECONDS_PER_DAY * POROSITY  # m/s
    total_flow = darcy * thickness * h * rows  # m3/s through the whole strip
    recharge = np.zeros((nper, n))
    for cell in west:
        recharge[:, cell] = total_flow / (west.size * areas[cell])
    outlet = FixedHead(
        "east",
        "east",
        np.zeros(east.size, dtype=np.int64),
        np.asarray(east, dtype=np.int64),
        np.full((nper, east.size), OUTLET_HEAD_M),
    )
    model = one_layer_model(
        grid,
        ground=AQUIFER_TOP_M,
        bottom=AQUIFER_BOTTOM_M,
        K=HYDRAULIC_CONDUCTIVITY_M_PER_DAY / SECONDS_PER_DAY,
        Sy=0.1,
        Ss=1e-5,
        recharge=recharge,
        time=time_axis(nper, perlen_s, nstp, steady),
        initial=HeadRule("custom", OUTLET_HEAD_M),
        boundaries=(outlet,),
    )
    return model, grid, west, east


def jittered_triangle_strip(length: float, width: float, spacing: float, jitter: float, seed: int):
    """A Delaunay triangle strip on a jittered lattice, the mesh the particle tracking needs.

    Interior lattice points move by up to ``jitter * spacing``; the points on the sides move
    along their side only. The lattice of right triangles without jitter is left out: when the
    flow is exactly along its edges (0, 45 or 90 degrees), the PRT of MODFLOW 6.6.3 moves some
    particles several times too fast although the heads are exact, and a model written by hand
    with flopy does the same. A jitter of 1 % or a flow turned by 0.01 degree removes it, so a
    real mesh does not meet this case.
    """
    from scipy.spatial import Delaunay

    rng = np.random.RandomState(seed)
    nx, ny = round(length / spacing), round(width / spacing)
    hx, hy = length / nx, width / ny
    amp = jitter * min(hx, hy)
    xs = np.arange(nx + 1) * hx
    ys = np.arange(ny + 1) * hy
    gx, gy = np.meshgrid(xs, ys, indexing="ij")
    pts = np.column_stack([gx.ravel(), gy.ravel()])
    ix = np.repeat(np.arange(nx + 1), ny + 1)
    iy = np.tile(np.arange(ny + 1), nx + 1)
    pts[:, 0] += rng.uniform(-amp, amp, len(pts)) * ((ix > 0) & (ix < nx))
    pts[:, 1] += rng.uniform(-amp, amp, len(pts)) * ((iy > 0) & (iy < ny))
    tri = Delaunay(pts)
    return Grid(
        vertices=pts,
        cells=tri.simplices.astype(np.int64),
        centres=pts[tri.simplices].mean(axis=1),
        engine="triangle",
    )


def uniform_flow_strip(
    grid,
    nper: int,
    perlen_s: float,
    nstp: int,
    k_m_per_s: float,
    west_head: float,
    east_head: float,
    top: float,
):
    """A strip held at both ends at the linear head, so the flow is uniform at v = K i / n.

    The head of each boundary cell is the exact linear head at its centre, which both the
    two-point flux and XT3D reproduce exactly. Returns ``(model, west_cells, east_cells)``.
    """
    length = float(np.asarray(grid.vertices)[:, 0].max() - np.asarray(grid.vertices)[:, 0].min())
    n = grid.n_cells
    centres = np.asarray(grid.centres)
    sides = boundary_sides(grid)
    west, east = sides["west"], sides["east"]

    def linear_head(x):
        return east_head + (west_head - east_head) * (length - x) / length

    chd_west = FixedHead(
        "west",
        "west",
        np.zeros(west.size, dtype=np.int64),
        np.asarray(west, dtype=np.int64),
        np.tile(np.array([[linear_head(x) for x in centres[west, 0]]]), (nper, 1)),
    )
    chd_east = FixedHead(
        "east",
        "east",
        np.zeros(east.size, dtype=np.int64),
        np.asarray(east, dtype=np.int64),
        np.tile(np.array([[linear_head(x) for x in centres[east, 0]]]), (nper, 1)),
    )
    model = one_layer_model(
        grid,
        ground=top,
        bottom=0.0,
        K=k_m_per_s,
        Sy=0.1,
        Ss=1e-5,
        recharge=np.zeros((nper, n)),
        time=time_axis(nper, perlen_s, nstp, steady=True),
        initial=HeadRule("custom", 0.5 * (west_head + east_head)),
        boundaries=(chd_west, chd_east),
    )
    return model, west, east


# --- the runners --------------------------------------------------------------------------------


def run_flow(model, call: Call, name: str = "col", **runtime_over):
    """Solve the MODFLOW 6 flow of ``model`` with the strip runtime, return its Sim."""
    runtime = mf6.Runtime(**{**MF6_RUNTIME, **runtime_over})
    return solve(model, "modflow6", mf6.Options(name=name, runtime=runtime), call)


def read_results(flow, sim) -> MemoryStore:
    """Read the flow (heads and time axis only) and the transport into one exact store."""
    store = MemoryStore(precision="exact")
    read(flow, store, keep=frozenset({"head"}))
    read(sim, store)
    return store


# --- the comparison -----------------------------------------------------------------------------


def probe_concentrations(grid, h, conc_slice, times_s, t_s, exact) -> tuple[np.ndarray, np.ndarray]:
    """Numerical and exact concentrations at the probe abscissae, averaged over the probe cells.

    A probe takes the cells whose centre lies within half a cell of the abscissa, and the
    exact solution is averaged over the same centres, so the comparison is cell for cell.
    """
    centres = np.asarray(grid.centres)
    x = centres[:, 0]
    exact_at_cells = exact(
        x,
        t_s,
        PORE_VELOCITY_M_PER_DAY / SECONDS_PER_DAY,
        DISPERSION_M2_PER_DAY / SECONDS_PER_DAY,
        INLET_CONCENTRATION,
    )
    num, ana = [], []
    for probe_x in PROBE_X_M:
        cells = np.flatnonzero(np.abs(x - probe_x) <= 0.5 * h)
        num.append(float(np.mean(conc_slice[cells])))
        ana.append(float(np.mean(exact_at_cells[cells])))
    return np.asarray(num), np.asarray(ana)


def score(numerical: np.ndarray, analytical: np.ndarray) -> tuple[float, float]:
    """NSE over all probes and the largest relative error where the exact concentration exceeds 1e-3 c0."""
    num = np.asarray(numerical, dtype=float)
    ana = np.asarray(analytical, dtype=float)
    nse = 1.0 - float(np.sum((num - ana) ** 2)) / float(np.sum((ana - ana.mean()) ** 2))
    mask = ana > 1.0e-3 * INLET_CONCENTRATION
    max_rel = float(np.max(np.abs(num[mask] - ana[mask]) / ana[mask])) if mask.any() else 0.0
    return nse, max_rel


def column_scores(store, grid, h, times_s) -> tuple[float, float]:
    """Score the stored concentration of the column against the flux-inlet solution at the probe times."""
    conc = store.fields["concentration/NO3"]
    nums, anas = [], []
    for probe_t in PROBE_TIMES_D:
        k = int(np.argmin(np.abs(np.asarray(times_s) - probe_t * SECONDS_PER_DAY)))
        num, ana = probe_concentrations(
            grid, h, conc[k, 0], times_s, times_s[k], flux_inlet_concentration
        )
        nums.extend(num)
        anas.extend(ana)
    return score(np.asarray(nums), np.asarray(anas))
