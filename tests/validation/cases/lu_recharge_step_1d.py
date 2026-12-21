"""Transient 1D linearized unconfined aquifer under a recharge step (100 x 10 m strip).

Exact Fourier sine series (Marino & Luthin, Groundwater Hydrology, ch. 5) for
``Sy dh/dt = T d2h/dx2 + R`` with T = K * b_ref, D = T / Sy, fixed heads h_0 = 10 m at
x_w and x_e (L = x_e - x_w), and recharge step R = 10 mm/day from t = 0:

    h(x, t) = h_0 + R [ x'(L - x') / (2 T) - (4 L^2 / (T pi^3))
              * sum_{n>=0} exp(-D lam_n^2 t) sin(lam_n x') / (2n + 1)^3 ]

with x' = x - x_w and lam_n = (2n + 1) pi / L. Refining h halves dt jointly via nstp.
"""

from __future__ import annotations

import flow_helpers as fh
import numpy as np
from grid import Case

from hydromodpy.model.initial import HeadRule

LX_M, LY_M, H_M = 100.0, 10.0, 2.0
TOP_M, BOTTOM_M, K_M_S, SY = 20.0, 0.0, 1.0e-4, 0.10
BASE_HEAD_M, B_REF_M = 10.0, 10.0
RECHARGE_M_S = 10.0e-3 / 86400.0  # 10 mm/day in m/s
PERIOD_S, NPER, N_TERMS = 43200.0, 60, 400


def exact(x: np.ndarray, t: np.ndarray, west_x: float, east_x: float) -> np.ndarray:
    """Return linearized transient head (m) at abscissae ``x`` (m) and times ``t`` (s)."""
    x_loc = np.asarray(x, dtype=float) - west_x
    t_arr = np.asarray(t, dtype=float)
    length = east_x - west_x
    transmissivity = K_M_S * B_REF_M
    diffusivity = transmissivity / SY
    odd = 2.0 * np.arange(N_TERMS) + 1.0
    lam = odd * np.pi / length
    decay = np.exp(-diffusivity * np.outer(t_arr, lam**2))
    sine = np.sin(np.outer(x_loc, lam)) / odd**3
    steady = x_loc * (length - x_loc) / (2.0 * transmissivity)
    transient = (4.0 * length**2 / (transmissivity * np.pi**3)) * (decay @ sine.T)
    return BASE_HEAD_M + RECHARGE_M_S * (steady[None, :] - transient)


def build(h: float, engine: str):
    """Build the transient 1D strip ``Model`` at cell size ``h`` (m) on mesh ``engine``."""
    grid = fh.box_grid(engine, LX_M, LY_M, h)
    sides = fh.boundary_sides(grid)
    nstp = max(1, round(H_M / h))  # refine dt alongside h for backward Euler convergence
    boundaries = (
        fh.fixed_head_bc("west", "west", sides["west"], BASE_HEAD_M, NPER),
        fh.fixed_head_bc("east", "east", sides["east"], BASE_HEAD_M, NPER),
    )
    return fh.one_layer_model(
        grid,
        ground=TOP_M,
        bottom=BOTTOM_M,
        K=K_M_S,
        Sy=SY,
        recharge=RECHARGE_M_S,
        time=fh.stepped_time(PERIOD_S, NPER, nstp=nstp),
        initial=HeadRule("custom", BASE_HEAD_M),
        boundaries=boundaries,
    )


def errors(grid, h: float, times: np.ndarray, heads: np.ndarray) -> dict[str, float]:
    """Return space-time and final-profile head errors (m) against ``exact``."""
    return fh.strip_errors(grid, h, times, heads, exact, LX_M, LY_M)


CASE = Case(
    id="linearized_unconfined_recharge_step_1d",
    needs=frozenset({"west_side", "east_side", "recharge", "head_rule"}),
    h=H_M,
    primary="space_time_rmse",
    build=build,
    errors=errors,
    slow=True,
)
