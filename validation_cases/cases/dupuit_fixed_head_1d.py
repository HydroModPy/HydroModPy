"""Steady flow between two fixed heads in an unconfined aquifer (400 x 50 m).

The Dupuit assumption takes the flow as horizontal. Without recharge the flow q = -K h dh/dx is the
same at every abscissa, so h^2 is linear between the two heads:

    h(x) = sqrt(h_w^2 + (h_e^2 - h_w^2) (x - x_w) / (x_e - x_w))

with h_w = 10 m, h_e = 5 m, K = 1e-4 m/s, and the base at 0 m.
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
WEST_HEAD_M, EAST_HEAD_M, START_HEAD_M = 10.0, 5.0, 7.5


def exact(x: np.ndarray, t: np.ndarray, west: float, east: float) -> np.ndarray:
    """The head [m] at the abscissae x [m], the same at every time t."""
    fraction = (x - west) / (east - west)
    head = np.sqrt(WEST_HEAD_M**2 + (EAST_HEAD_M**2 - WEST_HEAD_M**2) * fraction)
    return np.tile(head, (np.size(t), 1))


def build(h: float, mesh: str) -> Model:
    """The strip, cut in cells of h [m]."""
    grid = box_grid(mesh, LENGTH_M, WIDTH_M, h)
    sides = boundary_sides(grid)
    return one_layer_model(
        grid,
        ground=TOP_M,
        bottom=BASE_M,
        K=K_M_S,
        time=steady_time(),
        initial=HeadRule("custom", START_HEAD_M),
        boundaries=(
            fixed_head("west", sides["west"], WEST_HEAD_M),
            fixed_head("east", sides["east"], EAST_HEAD_M),
        ),
    )


def compare(played: Played) -> Comparison:
    """The errors of the head along the strip."""
    return along_a_strip(played, exact, LENGTH_M, WIDTH_M)


# Twice the error measured at 10 m. MODFLOW weights the saturated thickness upstream, which is
# first order. The flux of Boussinesq between two centres is linear in h^2, as the exact solution.
# The heads alone are compared, so the case does not see a wrong uniform K.
LIMITS = {
    "modflow6": {"rms_error": 0.011, "max_error": 0.016, "row_spread": 1e-5},
    "modflow6_irregular_tri": {"rms_error": 6e-3, "max_error": 9e-3, "row_spread": 1e-5},
    "modflow6_voronoi": {"rms_error": 0.011, "max_error": 0.016, "row_spread": 1e-5},
    "modflow_nwt": {"rms_error": 0.011, "max_error": 0.016, "row_spread": 1e-5},
    "boussinesq_local": {"rms_error": 1e-8, "max_error": 1e-8, "row_spread": 1e-8},
    "boussinesq": {"rms_error": 1e-8, "max_error": 1e-8, "row_spread": 1e-8},
}

CASES = {
    "dupuit_fixed_head_1d": Case(
        id="dupuit_fixed_head_1d",
        title="Two fixed heads",
        source="Dupuit (1863)",
        needs=frozenset({"west", "east", "head_rule", "steady_start"}),
        h=CELL_M,
        primary="rms_error",
        build=build,
        compare=compare,
        limits=LIMITS,
    )
}
