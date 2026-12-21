"""Steady 2D radial Dupuit circular island surrounded by an ocean (Fetter 1972).

Exact radial Dupuit-Boussinesq head (Fetter 1972, WRR 8(5), single-density form) for
uniform recharge R = 1 mm/day over flat base z_b = -5 m, K = 5e-6 m/s, shoreline radius
a = 200 m and sea level h_sea = 0 m:

    h(r) = z_b + sqrt((h_sea - z_b)^2 + (R / (2 K)) * (a^2 - r^2))   for r <= a,
    h(r) = h_sea                                                     for r > a.

Units: m, s, m/s. Reference cell size: h = 10 m. Errors on annular bins up to 190 m.
"""

from __future__ import annotations

import flow_helpers as fh
import numpy as np
from grid import Case

from hydromodpy.model.initial import HeadRule

SIDE_M, H_M, ISLAND_R_M, RMAX_M = 610.0, 10.0, 200.0, 190.0
X0_M, Y0_M, CX_M, CY_M = 265400.0, 6784100.0, 265705.0, 6784405.0
SEA_M, SUBSTRATUM_M, CREST_M, OCEAN_FLOOR_M, INIT_HEAD_M = 0.0, -5.0, 12.0, -1.0, 1.0
K_M_S, OCEAN_K_M_S = 5.0e-6, 1.0  # high ocean-ring K puts Dirichlet h = h_sea on r = a
RECHARGE_M_S = 1.0e-3 / 86400.0  # 1 mm/day in m/s


def exact_radius(r: np.ndarray) -> np.ndarray:
    """Return exact radial head (m) at distances ``r`` (m) from the island centre."""
    r_arr = np.asarray(r, dtype=float)
    land = r_arr <= ISLAND_R_M
    arg = (SEA_M - SUBSTRATUM_M) ** 2 + (RECHARGE_M_S / (2.0 * K_M_S)) * (ISLAND_R_M**2 - r_arr**2)
    return np.where(land, SUBSTRATUM_M + np.sqrt(np.maximum(arg, 0.0)), SEA_M)


def build(h: float, engine: str):
    """Build the circular island ``Model`` at cell size ``h`` (m) on mesh ``engine``."""
    is_tri = engine == "triangle"
    grid = (
        fh.box_grid(engine, SIDE_M, SIDE_M, h, X0_M, Y0_M)
        if engine == "regular"
        else fh.disc_grid(engine, ISLAND_R_M, h, CX_M, CY_M)
    )
    centres = np.asarray(grid.centres, dtype=float)
    radius = np.round(np.hypot(centres[:, 0] - CX_M, centres[:, 1] - CY_M), 3)
    if is_tri:
        vert_r = np.hypot(grid.vertices[:, 0] - CX_M, grid.vertices[:, 1] - CY_M)
        is_ocean = vert_r[grid.cells].max(axis=1) > ISLAND_R_M + 1.0e-9
    else:
        is_ocean = radius >= ISLAND_R_M  # shoreline relief vanishes at r = a
    land, ocean = ~is_ocean, np.flatnonzero(is_ocean)
    relief = np.sqrt(np.maximum(0.0, 1.0 - np.minimum(radius / ISLAND_R_M, 1.0) ** 2))
    return fh.one_layer_model(
        grid,
        ground=np.where(land, CREST_M * relief, SEA_M if is_tri else OCEAN_FLOOR_M),
        bottom=SUBSTRATUM_M,
        K=np.where(land, K_M_S, OCEAN_K_M_S if is_tri else K_M_S),
        recharge=np.where(land, RECHARGE_M_S, 0.0)[None, :],
        time=fh.steady_time(),
        initial=HeadRule("custom", INIT_HEAD_M),
        boundaries=(fh.fixed_head_bc("ocean", "top", ocean, SEA_M),),
    )


def errors(grid, h: float, times: np.ndarray, heads: np.ndarray) -> dict[str, float]:
    """Return annular RMS, max and azimuthal spread errors (m) up to ``RMAX_M``."""
    return fh.annular_errors(grid, h, heads, exact_radius, CX_M, CY_M, ISLAND_R_M, RMAX_M)


CASE = Case(
    "dupuit_circular_island_ocean_2d",
    frozenset({"ocean", "recharge", "head_rule", "steady_start"}),
    H_M,
    "rms_error",
    build,
    errors,
    slow=True,
)
