"""Steady 1D Dupuit unconfined aquifer between a no-flow divide and a river (400 x 50 m).

Exact solution (Dupuit 1863; Forchheimer 1914) for steady 1D unconfined flow under uniform
recharge R = 1 mm/day over a flat impermeable base z = 0 m, with a no-flow divide at
x = 0 and river head h_r = 5 m held at the east boundary cell abscissa x_r:

    h(x) = sqrt(h_r^2 + (R / K) * (x_r^2 - x^2))

Assumptions: horizontal flow, homogeneous K = 1e-4 m/s, top 20 m. Units: m, s, m/s.
"""

from __future__ import annotations

import numpy as np
from flow_helpers import (
    boundary_sides,
    box_grid,
    fixed_head_bc,
    one_layer_model,
    steady_time,
    strip_errors,
)
from grid import Case

from hydromodpy.model.initial import HeadRule

LX_M, LY_M, H_M = 400.0, 50.0, 10.0
TOP_M, BOTTOM_M, K_M_S = 20.0, 0.0, 1.0e-4
RIVER_HEAD_M, INIT_HEAD_M = 5.0, 9.0
RECHARGE_M_S = 1.0e-3 / 86400.0  # 1 mm/day in m/s


def exact(x: np.ndarray, t: np.ndarray, west_x: float, east_x: float) -> np.ndarray:
    """Return exact Dupuit divide-river head (m) at abscissae ``x`` (m) and times ``t`` (s)."""
    del west_x  # no-flow divide sits on the west face x = 0
    x_arr = np.asarray(x, dtype=float)
    head_sq = RIVER_HEAD_M**2 + (RECHARGE_M_S / K_M_S) * (east_x**2 - x_arr**2)
    return np.tile(np.sqrt(head_sq), (np.size(t), 1))


def build(h: float, engine: str):
    """Build the 1D strip ``Model`` at cell size ``h`` (m) on mesh ``engine``."""
    grid = box_grid(engine, LX_M, LY_M, h)
    east = boundary_sides(grid)["east"]
    boundaries = (fixed_head_bc("river", "east", east, RIVER_HEAD_M),)
    return one_layer_model(
        grid,
        ground=TOP_M,
        bottom=BOTTOM_M,
        K=K_M_S,
        recharge=RECHARGE_M_S,
        time=steady_time(),
        initial=HeadRule("custom", INIT_HEAD_M),
        boundaries=boundaries,
    )


def errors(grid, h: float, times: np.ndarray, heads: np.ndarray) -> dict[str, float]:
    """Return profile RMS, max and cross-row spread errors (m) against ``exact``."""
    return strip_errors(grid, h, times, heads, exact, LX_M, LY_M)


CASE = Case(
    id="dupuit_divide_river_1d",
    needs=frozenset({"east_side", "recharge", "head_rule", "steady_start"}),
    h=H_M,
    primary="rms_error",
    build=build,
    errors=errors,
)
