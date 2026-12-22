"""Steady Boussinesq flow in a strip (400 x 50 m) with piecewise-constant K(x) in three zones.

With U = h^2 the steady equation reads

    d/dx (K(x) dU/dx) + 2 R = 0

with K = 2e-4 m/s on [0, 120) m, 5e-5 m/s on [120, 280) m and 1e-4 m/s on [280, 400] m, the base
at 0 m and the top at 20 m. The zone breaks sit on column faces, so a cell takes the K of its
centre. With A(x) = integral of ds/K(s) and B(x) = integral of (s - x0) ds/K(s) from x0, the three
cases of this file are

- boussinesq_fixed_head_piecewise_k_1d (R = 0, heads h_w = 10 m and h_e = 5 m at `west`/`east`):

      U(x) = h_w^2 + (h_e^2 - h_w^2) A(x) / A(east),   x0 = west

- boussinesq_divide_fixed_head_piecewise_k_1d (no-flow divide on the west face x = 0, river head
  h_e = 5 m at `east`, R = 1 mm/d):

      U(x) = h_e^2 + 2 R (B(east) - B(x)),   x0 = 0

- boussinesq_uniform_recharge_piecewise_k_1d (h_w = h_e = 5 m at `west`/`east`, R = 3 mm/d):

      U(x) = h_w^2 + C A(x) - 2 R B(x),   C = (h_e^2 - h_w^2 + 2 R B(east)) / A(east),   x0 = west

K is piecewise constant, so A and B are exact sums over the zones, nothing is truncated.
Reference: Dupuit (1863); Bear (1972), Dynamics of Fluids in Porous Media, section 8.2.
"""

from __future__ import annotations

import numpy as np

from hydromodpy.grid import Grid
from hydromodpy.model import Model
from hydromodpy.model.initial import HeadRule
from validation_cases.grid import Case, Comparison, Played
from validation_cases.measures import along_a_strip
from validation_cases.meshes import boundary_sides, box_grid, voronoi_of
from validation_cases.models import fixed_head, one_layer_model, steady_time

LENGTH_M, WIDTH_M, CELL_M = 400.0, 50.0, 10.0
TOP_M, BASE_M = 20.0, 0.0
DIVIDE_X_M = 0.0  # the west face, where the no-flow divide sits
ZONE_BREAKS_M = (120.0, 280.0)
ZONE_K_M_S = (2.0e-4, 5.0e-5, 1.0e-4)
WEST_HEAD_M, EAST_HEAD_M = 10.0, 5.0  # the fixed-head case
RIVER_HEAD_M = 5.0
RECHARGE_WEST_HEAD_M, RECHARGE_EAST_HEAD_M = 5.0, 5.0  # the uniform-recharge case
DIVIDE_RECHARGE_M_S = 1.0e-3 / 86400.0  # 1 mm/d
RECHARGE_M_S = 3.0e-3 / 86400.0  # 3 mm/d
START_HEAD_M = 7.5

ZONE_EDGES_M = np.concatenate(([0.0], ZONE_BREAKS_M, [LENGTH_M]))
"""Zone edges [m]: [0, 120, 280, 400], one K per segment."""


def _integral(x: np.ndarray, first_moment: bool) -> np.ndarray:
    """The integral from 0 to each x of ds/K(s), or of s ds/K(s) when `first_moment` [s, m s]."""
    points = np.asarray(x, dtype=float)
    out = np.zeros_like(points)
    for left, right, k in zip(ZONE_EDGES_M[:-1], ZONE_EDGES_M[1:], ZONE_K_M_S, strict=True):
        capped = np.clip(points, left, right)
        out += (capped**2 - left**2) / (2.0 * k) if first_moment else (capped - left) / k
    return out


def _resistance(x: np.ndarray, start: float) -> np.ndarray:
    """A(x) = integral of ds / K(s) from `start` to each x [s], exact zone by zone."""
    return _integral(x, False) - float(_integral(np.asarray([start]), False)[0])


def _weighted(x: np.ndarray, start: float) -> np.ndarray:
    """B(x) = integral of (s - start) ds / K(s) from `start` to each x [m s], exact per zone."""
    first = _integral(x, True) - float(_integral(np.asarray([start]), True)[0])
    return first - start * _resistance(x, start)


def exact_fixed_head(x: np.ndarray, t: np.ndarray, west: float, east: float) -> np.ndarray:
    """The head [m] between the heads at `west` and `east` [m], no recharge, piecewise K."""
    resistance = _resistance(x, west)
    total = _resistance(np.asarray([east]), west)[0]
    head_squared = WEST_HEAD_M**2 + (EAST_HEAD_M**2 - WEST_HEAD_M**2) * (resistance / total)
    return np.tile(np.sqrt(head_squared), (np.size(t), 1))


def exact_divide_river(x: np.ndarray, t: np.ndarray, west: float, east: float) -> np.ndarray:
    """The head [m] with the divide on the west face and the river head at `east` [m]."""
    weighted = _weighted(x, DIVIDE_X_M)
    total = _weighted(np.asarray([east]), DIVIDE_X_M)[0]
    head_squared = RIVER_HEAD_M**2 + 2.0 * DIVIDE_RECHARGE_M_S * (total - weighted)
    return np.tile(np.sqrt(head_squared), (np.size(t), 1))


def exact_uniform_recharge(x: np.ndarray, t: np.ndarray, west: float, east: float) -> np.ndarray:
    """The head [m] between equal heads at `west` and `east` [m], uniform recharge, piecewise K."""
    resistance = _resistance(x, west)
    weighted = _weighted(x, west)
    total_resistance = _resistance(np.asarray([east]), west)[0]
    total_weighted = _weighted(np.asarray([east]), west)[0]
    constant = (
        RECHARGE_EAST_HEAD_M**2 - RECHARGE_WEST_HEAD_M**2 + 2.0 * RECHARGE_M_S * total_weighted
    ) / total_resistance
    head_squared = RECHARGE_WEST_HEAD_M**2 + constant * resistance - 2.0 * RECHARGE_M_S * weighted
    return np.tile(np.sqrt(head_squared), (np.size(t), 1))


def k_on_cells(grid: Grid) -> np.ndarray:
    """The K [m/s] of each cell: the zone of its centre, the breaks sit on cell faces."""
    x = np.asarray(grid.centres, dtype=float)[:, 0]
    return np.asarray(ZONE_K_M_S, dtype=float)[np.digitize(x, ZONE_BREAKS_M)]


def strip_grid(h: float, mesh: str) -> Grid:
    """The strip of cell size h [m] on one mesh engine.

    The Voronoi dual is seeded at the centres of the h-cells and not on the faces of the box:
    a seed then never sits on a zone break, so each break is the face between two cells, as on
    the structured grid. The dual of `box_grid` seeds the faces too, and a seed on a break
    puts half of a cell in the wrong zone, which the MODFLOW upstream weighting reads as a
    6 cm interface shift (measured on modflow6_voronoi at h = 10 m).
    """
    if mesh != "voronoi":
        return box_grid(mesh, LENGTH_M, WIDTH_M, h)
    from shapely.geometry import Polygon

    n_col, n_row = round(LENGTH_M / h), round(WIDTH_M / h)
    seeds = np.asarray(
        [
            ((i + 0.5) * LENGTH_M / n_col, (j + 0.5) * WIDTH_M / n_row)
            for j in range(n_row)
            for i in range(n_col)
        ],
        dtype=float,
    )
    domain = Polygon([(0.0, 0.0), (LENGTH_M, 0.0), (LENGTH_M, WIDTH_M), (0.0, WIDTH_M)])
    return voronoi_of(seeds, domain)


def build_fixed_head(h: float, mesh: str) -> Model:
    """The strip cut in cells of h [m], heads on the west and east cells, piecewise K."""
    grid = strip_grid(h, mesh)
    sides = boundary_sides(grid)
    return one_layer_model(
        grid,
        ground=TOP_M,
        bottom=BASE_M,
        K=k_on_cells(grid),
        time=steady_time(),
        initial=HeadRule("custom", START_HEAD_M),
        boundaries=(
            fixed_head("west", sides["west"], WEST_HEAD_M),
            fixed_head("east", sides["east"], EAST_HEAD_M),
        ),
    )


def build_divide_river(h: float, mesh: str) -> Model:
    """The strip cut in cells of h [m], no-flow west face, river head east, recharge, piecewise K."""
    grid = strip_grid(h, mesh)
    sides = boundary_sides(grid)
    return one_layer_model(
        grid,
        ground=TOP_M,
        bottom=BASE_M,
        K=k_on_cells(grid),
        time=steady_time(),
        initial=HeadRule("custom", START_HEAD_M),
        recharge=DIVIDE_RECHARGE_M_S,
        boundaries=(fixed_head("east", sides["east"], RIVER_HEAD_M),),
    )


def build_uniform_recharge(h: float, mesh: str) -> Model:
    """The strip cut in cells of h [m], equal heads west and east, recharge, piecewise K."""
    grid = strip_grid(h, mesh)
    sides = boundary_sides(grid)
    return one_layer_model(
        grid,
        ground=TOP_M,
        bottom=BASE_M,
        K=k_on_cells(grid),
        time=steady_time(),
        initial=HeadRule("custom", START_HEAD_M),
        recharge=RECHARGE_M_S,
        boundaries=(
            fixed_head("west", sides["west"], RECHARGE_WEST_HEAD_M),
            fixed_head("east", sides["east"], RECHARGE_EAST_HEAD_M),
        ),
    )


def compare_fixed_head(played: Played) -> Comparison:
    """The errors of the head along the strip between the two held heads."""
    return along_a_strip(played, exact_fixed_head, LENGTH_M, WIDTH_M)


def compare_divide_river(played: Played) -> Comparison:
    """The errors of the head along the strip, divide on the west face."""
    return along_a_strip(played, exact_divide_river, LENGTH_M, WIDTH_M)


def compare_uniform_recharge(played: Played) -> Comparison:
    """The errors of the head along the strip between the two equal heads."""
    return along_a_strip(played, exact_uniform_recharge, LENGTH_M, WIDTH_M)


# Each limit is the smaller of the tolerance of HydroModPy 2 for the label and twice the error
# measured at h, rounded up to two digits. The row spread of a MODFLOW label is the closure noise
# of rows solved one by one (measured 1e-7 m at most), bounded at 1e-5 m. HydroModPy 2 asked for
# 1e-9 m on the irregular meshes, where it averaged the profile by abscissa before the measure. The
# Boussinesq limits: the fixed-head case is exact in h^2 on these strips (measured 4.6e-12 m at
# h), so 1e-8 m sits under every tolerance of HydroModPy 2; the divide and recharge cases keep
# its numbers, because the solver leaves 6.8e-5 m / 2.6e-4 m at the K jumps. The flux closure is tightened to 1e-13 m3/s because the sparse engine maps the
# 1e-12 of the grid closure to 1.2e-7 m of head at h / 2, which would fake an order.
LIMITS_FIXED_HEAD = {
    "modflow6": {"rms_error": 0.0071, "max_error": 0.013, "row_spread": 1e-5},
    "modflow6_irregular_tri": {"rms_error": 0.0039, "max_error": 0.0067, "row_spread": 1e-5},
    "modflow6_voronoi": {"rms_error": 0.0071, "max_error": 0.013, "row_spread": 1e-5},
    "modflow_nwt": {"rms_error": 0.0071, "max_error": 0.013, "row_spread": 1e-5},
    "boussinesq_local": {"rms_error": 1e-8, "max_error": 1e-8, "row_spread": 1e-8},
    "boussinesq": {"rms_error": 1e-8, "max_error": 1e-8, "row_spread": 1e-8},
}

LIMITS_DIVIDE_RIVER = {
    "modflow6": {"rms_error": 0.017, "max_error": 0.022, "row_spread": 1e-5},
    "modflow6_irregular_tri": {"rms_error": 0.0094, "max_error": 0.012, "row_spread": 1e-5},
    "modflow6_voronoi": {"rms_error": 0.017, "max_error": 0.022, "row_spread": 1e-5},
    "modflow_nwt": {"rms_error": 0.017, "max_error": 0.022, "row_spread": 1e-5},
    "boussinesq_local": {"rms_error": 1.4e-4, "max_error": 2.2e-4, "row_spread": 1e-8},
    "boussinesq": {"rms_error": 1.4e-4, "max_error": 2.2e-4, "row_spread": 1e-8},
}

LIMITS_UNIFORM_RECHARGE = {
    "modflow6": {"rms_error": 0.0084, "max_error": 0.012, "row_spread": 1e-5},
    "modflow6_irregular_tri": {"rms_error": 0.0048, "max_error": 0.0067, "row_spread": 1e-5},
    "modflow6_voronoi": {"rms_error": 0.0084, "max_error": 0.012, "row_spread": 1e-5},
    "modflow_nwt": {"rms_error": 0.0084, "max_error": 0.012, "row_spread": 1e-5},
    "boussinesq_local": {"rms_error": 5.3e-4, "max_error": 9.8e-4, "row_spread": 1e-8},
    "boussinesq": {"rms_error": 5.3e-4, "max_error": 9.8e-4, "row_spread": 1e-8},
}

BOUSSINESQ_CLOSURE = {"boussinesq": {"tolerance_flux": 1e-13}}
"""The boussinesq options of these cases, replacing the grid closure for this solver."""

CASES = {
    "boussinesq_fixed_head_piecewise_k_1d": Case(
        id="boussinesq_fixed_head_piecewise_k_1d",
        title="Two heads, three K zones",
        source="Dupuit (1863)",
        needs=frozenset({"west", "east", "properties", "head_rule", "steady_start"}),
        h=CELL_M,
        primary="rms_error",
        build=build_fixed_head,
        compare=compare_fixed_head,
        limits=LIMITS_FIXED_HEAD,
        options=BOUSSINESQ_CLOSURE,
    ),
    "boussinesq_divide_fixed_head_piecewise_k_1d": Case(
        id="boussinesq_divide_fixed_head_piecewise_k_1d",
        title="Divide and river, three K zones",
        source="Dupuit (1863)",
        needs=frozenset({"east", "recharge", "properties", "head_rule", "steady_start"}),
        h=CELL_M,
        primary="rms_error",
        build=build_divide_river,
        compare=compare_divide_river,
        limits=LIMITS_DIVIDE_RIVER,
        options=BOUSSINESQ_CLOSURE,
    ),
    "boussinesq_uniform_recharge_piecewise_k_1d": Case(
        id="boussinesq_uniform_recharge_piecewise_k_1d",
        title="Recharge mound, three K zones",
        source="Dupuit (1863)",
        needs=frozenset({"west", "east", "recharge", "properties", "head_rule", "steady_start"}),
        h=CELL_M,
        primary="rms_error",
        build=build_uniform_recharge,
        compare=compare_uniform_recharge,
        limits=LIMITS_UNIFORM_RECHARGE,
        options=BOUSSINESQ_CLOSURE,
    ),
}
