"""Steady linearized unconfined drainage on a 1D strip of 100 x 10 m.

A drain sits on the ground of every cell and takes Q = C (h - z_d) with C = K A / b_bed, so the
leakance per unit area lambda = K / b_bed is the same on every mesh. The boundary heads stand
above the ground, so every cell is full and the transmissivity is T0 = K b0 with b0 the cell
thickness. With u = h - z_d, the steady balance is the linear equation

    T0 u'' - lambda u = 0,   u(x) = u_w sinh(beta (L - x)) / sinh(beta L)
                                     + u_e sinh(beta x) / sinh(beta L),
    beta = sqrt(lambda / T0),   L = east - west,

a linear z_d leaves u'' = h'', so the same sinh profile holds on the hillslope. The flat case has
z_d = 0 m, b0 = 20 m, b_bed = 4000 m (lambda = 2.5e-8 1/s) and heads 6.2 / 5.8 m; the hillslope
case has a linear ground from 7 m to 5 m taken at `west` and `east`, the mean abscissae of the
boundary cells where the solver holds the side heads, b0 = 30 m, b_bed = 40 m (lambda = 2.5e-6
1/s) and heads 7.25 / 5.25 m. K = 1e-4 m/s throughout.

The local Boussinesq engine is left out: its regularized partition releases at the
ground all the water a cell receives once its head reaches it, so it cannot hold a head above the
drain elevation this reference needs; only the PETSc obstacle engine with an explicit drain
conductance can.

Reference: Boussinesq (1904), J. Math. Pures Appl., 10, 5-78, linearized; Bear (1972), Dynamics
of Fluids in Porous Media, section 9.3.
"""

from __future__ import annotations

import dataclasses

import numpy as np

from hydromodpy.model import Model
from hydromodpy.model.boundaries import Drain
from hydromodpy.model.initial import HeadRule
from validation_cases.grid import Case, Comparison, Played
from validation_cases.measures import along_a_strip
from validation_cases.meshes import boundary_sides, box_grid
from validation_cases.models import fixed_head, one_layer_model, steady_time

LENGTH_M, WIDTH_M, CELL_M = 100.0, 10.0, 2.0
K_M_S = 1.0e-4

# Flat case: ground 0 m, thickness 20 m, heads 6.2 / 5.8 m, bed 4000 m.
FLAT_GROUND_M, FLAT_THICKNESS_M = 0.0, 20.0
FLAT_WEST_HEAD_M, FLAT_EAST_HEAD_M, FLAT_START_M = 6.2, 5.8, 6.0
FLAT_BED_M = 4000.0
# Hillslope case: linear ground 7 m to 5 m, thickness 30 m, heads 7.25 / 5.25 m, bed 40 m.
HILL_GROUND_WEST_M, HILL_GROUND_EAST_M, HILL_THICKNESS_M = 7.0, 5.0, 30.0
HILL_WEST_HEAD_M, HILL_EAST_HEAD_M, HILL_START_M = 7.25, 5.25, 6.25
HILL_BED_M = 40.0

FLAT_LAMBDA_1_S = K_M_S / FLAT_BED_M  # 2.5e-8 1/s
FLAT_T0_M2_S = K_M_S * FLAT_THICKNESS_M  # 2e-3 m2/s
HILL_LAMBDA_1_S = K_M_S / HILL_BED_M  # 2.5e-6 1/s
HILL_T0_M2_S = K_M_S * HILL_THICKNESS_M  # 3e-3 m2/s


def exact_flat(x: np.ndarray, t: np.ndarray, west: float, east: float) -> np.ndarray:
    """H(x) = z_d + u(x) with z_d = 0 m and the sinh profile of the two held heads."""
    x = np.asarray(x, dtype=float)
    length = east - west
    beta = np.sqrt(FLAT_LAMBDA_1_S / FLAT_T0_M2_S)
    u_w = FLAT_WEST_HEAD_M - FLAT_GROUND_M
    u_e = FLAT_EAST_HEAD_M - FLAT_GROUND_M
    local = x - west
    u = u_w * np.sinh(beta * (length - local)) / np.sinh(beta * length)
    u += u_e * np.sinh(beta * local) / np.sinh(beta * length)
    return np.tile(FLAT_GROUND_M + u, (np.size(t), 1))


def exact_hillslope(x: np.ndarray, t: np.ndarray, west: float, east: float) -> np.ndarray:
    """H(x) = z_top(x) + u(x), the drains sitting on the linear ground z_top(x)."""
    x = np.asarray(x, dtype=float)
    length = east - west
    beta = np.sqrt(HILL_LAMBDA_1_S / HILL_T0_M2_S)
    ground = HILL_GROUND_WEST_M + (HILL_GROUND_EAST_M - HILL_GROUND_WEST_M) * (x - west) / length
    u_w = HILL_WEST_HEAD_M - HILL_GROUND_WEST_M
    u_e = HILL_EAST_HEAD_M - HILL_GROUND_EAST_M
    local = x - west
    u = u_w * np.sinh(beta * (length - local)) / np.sinh(beta * length)
    u += u_e * np.sinh(beta * local) / np.sinh(beta * length)
    return np.tile(ground + u, (np.size(t), 1))


def drained_strip(
    h: float,
    mesh: str,
    ground_west: float,
    ground_east: float,
    thickness: float,
    west_head: float,
    east_head: float,
    start_head: float,
    bed: float,
) -> Model:
    """The strip at cell size h [m], drained on every cell at its ground with C = K A / bed."""
    grid = box_grid(mesh, LENGTH_M, WIDTH_M, h)
    sides = boundary_sides(grid)
    x = np.asarray(grid.centres, dtype=float)[:, 0]
    west = float(x[sides["west"]].mean())
    east = float(x[sides["east"]].mean())
    ground = ground_west + (ground_east - ground_west) * (x - west) / (east - west)
    n = grid.n_cells
    drain = Drain(
        layers=np.zeros(n, dtype=np.int64),
        cells=np.arange(n, dtype=np.int64),
        elevation=ground,
        conductance=K_M_S * np.asarray(grid.area, dtype=float) / bed,
    )
    return one_layer_model(
        grid,
        ground=ground,
        bottom=ground - thickness,
        K=K_M_S,
        time=steady_time(),
        initial=HeadRule("custom", start_head),
        boundaries=(
            fixed_head("west", sides["west"], west_head),
            fixed_head("east", sides["east"], east_head),
            drain,
        ),
    )


def build_flat(h: float, mesh: str) -> Model:
    return drained_strip(
        h,
        mesh,
        FLAT_GROUND_M,
        FLAT_GROUND_M,
        FLAT_THICKNESS_M,
        FLAT_WEST_HEAD_M,
        FLAT_EAST_HEAD_M,
        FLAT_START_M,
        FLAT_BED_M,
    )


def build_hillslope(h: float, mesh: str) -> Model:
    return drained_strip(
        h,
        mesh,
        HILL_GROUND_WEST_M,
        HILL_GROUND_EAST_M,
        HILL_THICKNESS_M,
        HILL_WEST_HEAD_M,
        HILL_EAST_HEAD_M,
        HILL_START_M,
        HILL_BED_M,
    )


def compare_flat(played: Played) -> Comparison:
    return along_a_strip(played, exact_flat, LENGTH_M, WIDTH_M)


def compare_hillslope(played: Played) -> Comparison:
    return along_a_strip(played, exact_hillslope, LENGTH_M, WIDTH_M)


NEEDS = frozenset({"west", "east", "drain", "head_rule", "steady_start"})

# One notch tighter than the grid closure: at 1e-8 the MODFLOW 6 head noise (~1e-6 m on these
# small drain fluxes) masks the scheme on the triangle strip (order 0.65 instead of 1.7).
OPTIONS = {"modflow6": {"outer_dvclose": 1e-9, "inner_dvclose": 1e-10, "inner_rclose": 1e-10}}

# rms_error and max_error limits are twice the error measured at h, rounded up to two digits and capped at the tolerance of
# HydroModPy 2. row_spread is 1e-5 m on the irregular meshes, above the 1e-9 m of HydroModPy 2:
# there the profile was averaged by abscissa before the measure and the spread was zero, while the grid measures the real cross-row standard deviation, whose
# floor on an irregular mesh is the MODFLOW 6 solver noise. No boussinesq_local
# here: the local engine cannot hold a head above the drain elevation.
LIMITS_FLAT = {
    "modflow6": {"rms_error": 1e-6, "max_error": 1e-6, "row_spread": 5e-6},
    "modflow6_irregular_tri": {"rms_error": 1e-6, "max_error": 1e-6, "row_spread": 1e-5},
    "modflow6_voronoi": {"rms_error": 1.5e-6, "max_error": 2e-6, "row_spread": 1e-5},
    "modflow_nwt": {"rms_error": 7e-7, "max_error": 1.2e-6, "row_spread": 1e-5},
    "boussinesq": {"rms_error": 1e-6, "max_error": 1e-6, "row_spread": 1e-8},
}
LIMITS_HILLSLOPE = {
    "modflow6": {"rms_error": 3.1e-5, "max_error": 4.1e-5, "row_spread": 1e-5},
    "modflow6_irregular_tri": {"rms_error": 1.1e-5, "max_error": 1.4e-5, "row_spread": 1e-5},
    "modflow6_voronoi": {"rms_error": 3.2e-5, "max_error": 4.1e-5, "row_spread": 1e-5},
    "modflow_nwt": {"rms_error": 3.1e-5, "max_error": 4.1e-5, "row_spread": 1e-5},
    "boussinesq": {"rms_error": 1.1e-5, "max_error": 1.4e-5, "row_spread": 1e-8},
}

WHY_FLAT = (
    "The residual is solver noise, not a scheme error. The case is linear (the heads stand "
    "above the ground, so the cells are full) and the centered scheme truncates at "
    "(beta dx)^2 u / 12, under 1e-9 m at h, while the measured errors stay above 2e-7 m whatever "
    "h: modflow6 reads 2.4e-7 m at h and 2.4e-6 m at h/2 (order -3.3), modflow_nwt 2.6e-7 m and "
    "2.3e-7 m (order 0.20), and the residual profile is unstructured, +-2e-7 m, also when the "
    "NWT closure is tightened to 1e-12. No order is measured."
)

_FLAT = Case(
    id="linearized_unconfined_drainage_1d",
    title="Flat strip, top drainage",
    source="Boussinesq (1904), linearized",
    needs=NEEDS,
    h=CELL_M,
    primary="rms_error",
    build=build_flat,
    compare=compare_flat,
    limits=LIMITS_FLAT,
    order=None,
    why=WHY_FLAT,
    options=OPTIONS,
)

CASES = {
    "linearized_unconfined_drainage_1d": _FLAT,
    "linearized_unconfined_hillslope_drainage_1d": dataclasses.replace(
        _FLAT,
        id="linearized_unconfined_hillslope_drainage_1d",
        title="Hillslope, drainage at the ground",
        build=build_hillslope,
        compare=compare_hillslope,
        limits=LIMITS_HILLSLOPE,
        order=0.8,
        why="",
    ),
}
