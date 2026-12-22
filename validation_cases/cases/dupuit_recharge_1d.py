"""Steady Dupuit flow with uniform recharge in an unconfined strip (400 x 50 m).

The Dupuit assumption takes the flow as horizontal. With U = h^2 the steady equation reads

    d/dx (K dU/dx) + 2 R = 0

with K = 1e-4 m/s the hydraulic conductivity, R the recharge [m/s] and the base at 0 m. Two
boundary sets give the two cases of this file:

- dupuit_divide_river_1d: a no-flow divide on the west face x = 0 and a river head h_r held on
  the east cells, where the solver holds it at the abscissa `east`:

      U(x) = h_r^2 + (R / K) (L^2 - x^2),   L = east - 0,   dU/dx(0) = 0

- dupuit_uniform_recharge_1d: heads h_w and h_e held on the west and east cells, at the
  abscissae `west` and `east`:

      U(x) = h_w^2 + (h_e^2 - h_w^2) (x - west)/L + (R / K) (x - west) (L - (x - west))

Values: h_r = 5 m with R = 1 mm/d, h_w = h_e = 5 m with R = 3 mm/d, K = 1e-4 m/s, base 0 m,
top 20 m. Both solutions are closed forms, nothing is truncated.
Reference: Dupuit (1863); Bear (1972), Dynamics of Fluids in Porous Media, section 8.2.
"""

from __future__ import annotations

import numpy as np

from hydromodpy.model import Model
from hydromodpy.model.initial import HeadRule
from validation_cases.grid import Case, Comparison, Played
from validation_cases.measures import along_a_strip
from validation_cases.meshes import boundary_sides, box_grid
from validation_cases.models import fixed_head, one_layer_model, steady_time

LENGTH_M, WIDTH_M, CELL_M = 400.0, 50.0, 10.0
TOP_M, BASE_M, K_M_S = 20.0, 0.0, 1.0e-4
DIVIDE_X_M = 0.0  # the west face, where the no-flow divide sits
RIVER_HEAD_M = 5.0
DIVIDE_RECHARGE_M_S = 1.0e-3 / 86400.0  # 1 mm/d
WEST_HEAD_M, EAST_HEAD_M = 5.0, 5.0
RECHARGE_M_S = 3.0e-3 / 86400.0  # 3 mm/d
START_HEAD_M = 5.0


def exact_divide_river(x: np.ndarray, t: np.ndarray, west: float, east: float) -> np.ndarray:
    """The head [m] with the divide on the west face and the river head held at `east` [m]."""
    length = east - DIVIDE_X_M
    local = np.asarray(x, dtype=float) - DIVIDE_X_M
    head_squared = RIVER_HEAD_M**2 + (DIVIDE_RECHARGE_M_S / K_M_S) * (length**2 - local**2)
    return np.tile(np.sqrt(head_squared), (np.size(t), 1))


def exact_uniform_recharge(x: np.ndarray, t: np.ndarray, west: float, east: float) -> np.ndarray:
    """The head [m] between the heads held at `west` and `east` [m], with uniform recharge."""
    length = east - west
    local = np.asarray(x, dtype=float) - west
    head_squared = (
        WEST_HEAD_M**2
        + (EAST_HEAD_M**2 - WEST_HEAD_M**2) * (local / length)
        + (RECHARGE_M_S / K_M_S) * local * (length - local)
    )
    return np.tile(np.sqrt(head_squared), (np.size(t), 1))


def build_divide_river(h: float, mesh: str) -> Model:
    """The strip cut in cells of h [m], no-flow west face, river head on the east cells."""
    grid = box_grid(mesh, LENGTH_M, WIDTH_M, h)
    sides = boundary_sides(grid)
    return one_layer_model(
        grid,
        ground=TOP_M,
        bottom=BASE_M,
        K=K_M_S,
        time=steady_time(),
        initial=HeadRule("custom", START_HEAD_M),
        recharge=DIVIDE_RECHARGE_M_S,
        boundaries=(fixed_head("east", sides["east"], RIVER_HEAD_M),),
    )


def build_uniform_recharge(h: float, mesh: str) -> Model:
    """The strip cut in cells of h [m], heads on the west and east cells, uniform recharge."""
    grid = box_grid(mesh, LENGTH_M, WIDTH_M, h)
    sides = boundary_sides(grid)
    return one_layer_model(
        grid,
        ground=TOP_M,
        bottom=BASE_M,
        K=K_M_S,
        time=steady_time(),
        initial=HeadRule("custom", START_HEAD_M),
        recharge=RECHARGE_M_S,
        boundaries=(
            fixed_head("west", sides["west"], WEST_HEAD_M),
            fixed_head("east", sides["east"], EAST_HEAD_M),
        ),
    )


def compare_divide_river(played: Played) -> Comparison:
    """The errors of the head along the strip, divide on the west face."""
    return along_a_strip(played, exact_divide_river, LENGTH_M, WIDTH_M)


def compare_uniform_recharge(played: Played) -> Comparison:
    """The errors of the head along the strip between the two held heads."""
    return along_a_strip(played, exact_uniform_recharge, LENGTH_M, WIDTH_M)


# Each limit is the smaller of the tolerance of HydroModPy 2 for the label and twice the error
# measured at h, rounded up to two digits. The row spread of a MODFLOW label is the closure noise
# of rows solved one by one (measured 1e-7 m at most), bounded at 1e-5 m. HydroModPy 2 asked for
# 1e-9 m on the irregular meshes, where it averaged the profile by abscissa before the measure. The
# Boussinesq solver is exact in h^2 on these strips (measured 1e-13 m at h), so its limits sit
# at 1e-8 m, under every tolerance of HydroModPy 2. The flux closure is tightened to 1e-13 m3/s
# because the sparse engine maps the 1e-12 of the grid closure to 1.2e-7 m of head at h / 2,
# which would fake an order.
LIMITS_DIVIDE_RIVER = {
    "modflow6": {"rms_error": 0.012, "max_error": 0.014, "row_spread": 1e-5},
    "modflow6_irregular_tri": {"rms_error": 0.0063, "max_error": 0.0074, "row_spread": 1e-5},
    "modflow6_voronoi": {"rms_error": 0.00713, "max_error": 0.0136, "row_spread": 1e-5},
    "modflow_nwt": {"rms_error": 0.012, "max_error": 0.014, "row_spread": 1e-5},
    "boussinesq_local": {"rms_error": 1e-8, "max_error": 1e-8, "row_spread": 1e-8},
    "boussinesq": {"rms_error": 1e-8, "max_error": 1e-8, "row_spread": 1e-8},
}

LIMITS_UNIFORM_RECHARGE = {
    "modflow6": {"rms_error": 0.014, "max_error": 0.016, "row_spread": 1e-5},
    "modflow6_irregular_tri": {"rms_error": 0.0075, "max_error": 0.009, "row_spread": 1e-5},
    "modflow6_voronoi": {"rms_error": 0.00896, "max_error": 0.017, "row_spread": 1e-5},
    "modflow_nwt": {"rms_error": 0.014, "max_error": 0.016, "row_spread": 1e-5},
    "boussinesq_local": {"rms_error": 1e-8, "max_error": 1e-8, "row_spread": 1e-8},
    "boussinesq": {"rms_error": 1e-8, "max_error": 1e-8, "row_spread": 1e-8},
}

BOUSSINESQ_CLOSURE = {"boussinesq": {"tolerance_flux": 1e-13}}
"""The boussinesq options of these cases, replacing the grid closure for this solver."""

CASES = {
    "dupuit_divide_river_1d": Case(
        id="dupuit_divide_river_1d",
        title="Divide and river with recharge",
        source="Dupuit (1863)",
        needs=frozenset({"east", "recharge", "head_rule", "steady_start"}),
        h=CELL_M,
        primary="rms_error",
        build=build_divide_river,
        compare=compare_divide_river,
        limits=LIMITS_DIVIDE_RIVER,
        options=BOUSSINESQ_CLOSURE,
    ),
    "dupuit_uniform_recharge_1d": Case(
        id="dupuit_uniform_recharge_1d",
        title="Two equal heads with recharge",
        source="Dupuit (1863)",
        needs=frozenset({"west", "east", "recharge", "head_rule", "steady_start"}),
        h=CELL_M,
        primary="rms_error",
        build=build_uniform_recharge,
        compare=compare_uniform_recharge,
        limits=LIMITS_UNIFORM_RECHARGE,
        options=BOUSSINESQ_CLOSURE,
    ),
}
