"""Steady 1D Dupuit fixed-head unconfined aquifer (400 x 50 m strip).

Exact solution (Dupuit 1863; Forchheimer 1914) for steady 1D unconfined flow with zero
recharge over a flat impermeable base z = 0 m and held heads h_w = 10 m, h_e = 5 m at
the boundary cell abscissae x_w and x_e:

    h(x) = sqrt(h_w^2 + (h_e^2 - h_w^2) * (x - x_w) / (x_e - x_w))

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
WEST_HEAD_M, EAST_HEAD_M, INIT_HEAD_M = 10.0, 5.0, 7.5


def exact(x: np.ndarray, t: np.ndarray, west_x: float, east_x: float) -> np.ndarray:
    """Return exact Dupuit head (m) at abscissae ``x`` (m) and times ``t`` (s)."""
    fraction = (np.asarray(x, dtype=float) - west_x) / (east_x - west_x)
    head = np.sqrt(WEST_HEAD_M**2 + (EAST_HEAD_M**2 - WEST_HEAD_M**2) * fraction)
    return np.tile(head, (np.size(t), 1))


def build(h: float, engine: str):
    """Build the 1D strip ``Model`` at cell size ``h`` (m) on mesh ``engine``."""
    grid = box_grid(engine, LX_M, LY_M, h)
    sides = boundary_sides(grid)
    boundaries = (
        fixed_head_bc("west", "west", sides["west"], WEST_HEAD_M),
        fixed_head_bc("east", "east", sides["east"], EAST_HEAD_M),
    )
    return one_layer_model(
        grid,
        ground=TOP_M,
        bottom=BOTTOM_M,
        K=K_M_S,
        time=steady_time(),
        initial=HeadRule("custom", INIT_HEAD_M),
        boundaries=boundaries,
    )


def errors(grid, h: float, times: np.ndarray, heads: np.ndarray) -> dict[str, float]:
    """Return profile RMS, max and cross-row spread errors (m) against ``exact``."""
    return strip_errors(grid, h, times, heads, exact, LX_M, LY_M)


CASE = Case(
    id="dupuit_fixed_head_1d",
    needs=frozenset({"west_side", "east_side", "head_rule", "steady_start"}),
    h=H_M,
    primary="rms_error",
    build=build,
    errors=errors,
)
