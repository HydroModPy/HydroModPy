"""Steady 1D unconfined flow on a sloping substratum, on a strip of 400 x 50 m.

The impermeable bottom drops linearly from 5 m at the west head to 0 m at the east head and the
ground from 25 m to 20 m, so the aquifer keeps a constant thickness of 20 m; K = 1e-4 m/s. Both
linear surfaces take their west and east values at `west` and `east`, the mean abscissae of the
boundary cells where the solver holds the side heads (half a cell inside on the structured grid,
a third on the triangle strip, on the face on the Voronoi dual), so the thickness at the two held
heads is the same on every mesh.

With the Dupuit assumption, the discharge per unit width q = K b (S0 - db/dx) of the saturated
thickness b = h - z_b over a substratum of downward east slope S0 = -dz_b/dx obeys, at steady
state, dq/dx = R and db/dx = S0 - q / (K b). Without recharge (R = 0) q is constant and

    x - west = F(b(x)) - F(b_w),   F(b) = (K S0 b - q + q ln|K S0 b - q|) / (K S0^2),

with b_w = h_w - z_b(west); the heads 13 m / 8 m give b_w = b_e = 8 m, the singular branch of
uniform flow q = K S0 b* at constant thickness b* = 8 m, and H(x) = z_b(x) + 8. With a uniform
recharge R the profile is the solution of db/dx = S0 - (q_w + R (x - west)) / (K b) from b_w, with
q_w solved by Brent so that b(east) = b_e; the ODE is integrated with an adaptive DOP853
(rtol 1e-11, atol 1e-12), whose truncation error stays below 1e-9 m, under the limits of the case, checked against a 4096-step RK4 march.

Reference: Boussinesq (1904), J. Math. Pures Appl., 10, 5-78; Bear (1972), Dynamics of Fluids
in Porous Media, section 8.2.
"""

from __future__ import annotations

import dataclasses

import numpy as np
from scipy.integrate import solve_ivp
from scipy.optimize import brentq

from hydromodpy.model import Model
from hydromodpy.model.initial import HeadRule
from validation_cases.grid import Case, Comparison, Played
from validation_cases.measures import along_a_strip
from validation_cases.meshes import boundary_sides, box_grid
from validation_cases.models import fixed_head, one_layer_model, steady_time

LENGTH_M, WIDTH_M, CELL_M = 400.0, 50.0, 10.0
GROUND_WEST_M, GROUND_EAST_M = 25.0, 20.0
BOTTOM_WEST_M, BOTTOM_EAST_M = 5.0, 0.0
K_M_S = 1.0e-4
WEST_HEAD_CONST_M, EAST_HEAD_CONST_M, START_CONST_M = 13.0, 8.0, 10.5
WEST_HEAD_M, EAST_HEAD_M, START_M = 15.0, 5.0, 10.0
RECHARGE_MM_DAY = 1.0
RECHARGE_M_S = RECHARGE_MM_DAY * 1.0e-3 / 86400.0  # 1 mm/day in m/s
THICKNESS_STAR_M = WEST_HEAD_CONST_M - BOTTOM_WEST_M  # 8 m, also EAST_HEAD_CONST_M - BOTTOM_EAST_M


def substratum(x: np.ndarray, west: float, east: float) -> np.ndarray:
    """The linear bottom z_b(x) [m], BOTTOM_WEST_M at west and BOTTOM_EAST_M at east."""
    return BOTTOM_WEST_M + (BOTTOM_EAST_M - BOTTOM_WEST_M) * (x - west) / (east - west)


def slope(west: float, east: float) -> float:
    """S0 = -dz_b/dx, the downward east slope of the substratum."""
    return (BOTTOM_WEST_M - BOTTOM_EAST_M) / (east - west)


def _discharge(west: float, east: float, b_w: float, b_e: float) -> float:
    """The constant q [m2/s] of the steady no-recharge profile between the two held thicknesses.

    The heads of these cases thin eastward (b_w > b_e), so q > K S0 b all along the profile and
    F decreases with b: the root of F(b_e) - F(b_w) = east - west sits above K S0 b_w.
    """
    s0 = slope(west, east)
    alpha = K_M_S * s0
    if np.isclose(b_w, b_e):
        return alpha * b_w

    def primitive(b: float, q: float) -> float:
        term = alpha * b - q
        return (term + q * np.log(abs(term))) / (K_M_S * s0**2)

    def residual(q: float) -> float:
        return primitive(b_e, q) - primitive(b_w, q) - (east - west)

    lo = alpha * b_w * (1.0 + 1.0e-9)
    hi = 2.0 * lo
    while residual(lo) * residual(hi) > 0.0:
        hi = lo + 2.0 * (hi - lo)
    return float(brentq(residual, lo, hi, xtol=1e-15, rtol=1e-14))


def exact_constant_thickness(x: np.ndarray, t: np.ndarray, west: float, east: float) -> np.ndarray:
    """H(x) = z_b(x) + b*, the uniform flow at the constant thickness b* = 8 m."""
    head = substratum(np.asarray(x, dtype=float), west, east) + THICKNESS_STAR_M
    return np.tile(head, (np.size(t), 1))


def exact_fixed_head(x: np.ndarray, t: np.ndarray, west: float, east: float) -> np.ndarray:
    """H(x) = z_b(x) + b(x), b from the implicit law F(b(x)) - F(b_w) = x - west."""
    x = np.asarray(x, dtype=float)
    b_w = WEST_HEAD_M - float(substratum(west, west, east))
    b_e = EAST_HEAD_M - float(substratum(east, west, east))
    q = _discharge(west, east, b_w, b_e)
    s0 = slope(west, east)
    alpha = K_M_S * s0

    def primitive(b: float) -> float:
        term = alpha * b - q
        return (term + q * np.log(abs(term))) / (K_M_S * s0**2)

    base = primitive(b_w)
    margin = 1e-6 * (b_w - b_e)  # keeps a strict sign at the ends when x lands on west or east
    thickness = np.array(
        [
            brentq(
                lambda b, xi=xi: primitive(b) - base - (xi - west),
                b_e - margin,
                b_w + margin,
                xtol=1e-15,
                rtol=1e-14,
            )
            for xi in x
        ]
    )
    head = substratum(x, west, east) + thickness
    return np.tile(head, (np.size(t), 1))


def exact_uniform_recharge(x: np.ndarray, t: np.ndarray, west: float, east: float) -> np.ndarray:
    """H(x) = z_b(x) + b(x), b the solution of db/dx = S0 - (q_w + R (x - west)) / (K b)."""
    x = np.asarray(x, dtype=float)
    length = east - west
    b_w = WEST_HEAD_M - float(substratum(west, west, east))
    b_e = EAST_HEAD_M - float(substratum(east, west, east))
    s0 = slope(west, east)

    def march(q_w: float, dense: bool = False):
        def rhs(x_local: float, b: np.ndarray) -> np.ndarray:
            q = q_w + RECHARGE_M_S * x_local
            return s0 - q / (K_M_S * b[0])

        def dry(x_local: float, b: np.ndarray) -> float:
            return b[0] - 1e-9  # the profile thins out: stop there, the gap is very negative

        dry.terminal = True
        return solve_ivp(
            rhs,
            (0.0, length),
            [b_w],
            method="DOP853",
            rtol=1e-11,
            atol=1e-12,
            dense_output=dense,
            events=dry,
        )

    q_no_recharge = _discharge(west, east, b_w, b_e)

    def end_gap(q_w: float) -> float:
        return float(march(q_w).y[0, -1]) - b_e

    # recharge thickens the profile, so the root lies below the no-recharge discharge
    hi = q_no_recharge
    lo = q_no_recharge - max(RECHARGE_M_S * length, 0.5 * q_no_recharge)
    while end_gap(lo) * end_gap(hi) > 0.0:
        lo = hi - 2.0 * (hi - lo)
    q_w = float(brentq(end_gap, lo, hi, xtol=1e-16, rtol=1e-14))
    thickness = march(q_w, dense=True).sol(x - west)[0]
    head = substratum(x, west, east) + thickness
    return np.tile(head, (np.size(t), 1))


def strip(
    h: float,
    mesh: str,
    west_head: float,
    east_head: float,
    start_head: float,
    recharge: float = 0.0,
) -> Model:
    """The strip at cell size h [m], its linear surfaces anchored at the two held heads."""
    grid = box_grid(mesh, LENGTH_M, WIDTH_M, h)
    sides = boundary_sides(grid)
    x = np.asarray(grid.centres, dtype=float)[:, 0]
    west = float(x[sides["west"]].mean())
    east = float(x[sides["east"]].mean())
    fraction = (x - west) / (east - west)
    ground = GROUND_WEST_M + (GROUND_EAST_M - GROUND_WEST_M) * fraction
    bottom = BOTTOM_WEST_M + (BOTTOM_EAST_M - BOTTOM_WEST_M) * fraction
    return one_layer_model(
        grid,
        ground=ground,
        bottom=bottom,
        K=K_M_S,
        time=steady_time(),
        initial=HeadRule("custom", start_head),
        recharge=recharge,
        boundaries=(
            fixed_head("west", sides["west"], west_head),
            fixed_head("east", sides["east"], east_head),
        ),
    )


def build_constant_thickness(h: float, mesh: str) -> Model:
    return strip(h, mesh, WEST_HEAD_CONST_M, EAST_HEAD_CONST_M, START_CONST_M)


def build_fixed_head(h: float, mesh: str) -> Model:
    return strip(h, mesh, WEST_HEAD_M, EAST_HEAD_M, START_M)


def build_uniform_recharge(h: float, mesh: str) -> Model:
    return strip(h, mesh, WEST_HEAD_M, EAST_HEAD_M, START_M, RECHARGE_M_S)


def compare_constant_thickness(played: Played) -> Comparison:
    return along_a_strip(played, exact_constant_thickness, LENGTH_M, WIDTH_M)


def compare_fixed_head(played: Played) -> Comparison:
    return along_a_strip(played, exact_fixed_head, LENGTH_M, WIDTH_M)


def compare_uniform_recharge(played: Played) -> Comparison:
    return along_a_strip(played, exact_uniform_recharge, LENGTH_M, WIDTH_M)


NEEDS = frozenset({"west", "east", "head_rule", "steady_start"})
NEEDS_RECHARGE = NEEDS | {"recharge"}

# rms_error and max_error limits are twice the error measured at h, rounded up to two digits and capped at the tolerance of
# HydroModPy 2. row_spread is 1e-5 m on the irregular meshes, above the 1e-9 m of HydroModPy 2:
# there the profile was averaged by abscissa before the measure and the spread was zero, while the grid measures the real cross-row standard deviation, whose
# floor on an irregular mesh is the MODFLOW 6 solver noise.
LIMITS_CONSTANT_THICKNESS = {
    "modflow6": {"rms_error": 1e-6, "max_error": 1e-6, "row_spread": 1e-5},
    "modflow6_irregular_tri": {"rms_error": 1e-6, "max_error": 1.3e-6, "row_spread": 1e-5},
    "modflow6_voronoi": {"rms_error": 1e-6, "max_error": 1.2e-6, "row_spread": 1e-5},
    "modflow_nwt": {"rms_error": 6e-7, "max_error": 1e-6, "row_spread": 1e-5},
    "boussinesq_local": {"rms_error": 9e-7, "max_error": 1e-6, "row_spread": 1e-7},
    "boussinesq": {"rms_error": 9e-7, "max_error": 1e-6, "row_spread": 1e-8},
}
LIMITS_FIXED_HEAD = {
    "modflow6": {"rms_error": 0.03, "max_error": 0.043, "row_spread": 1e-5},
    "modflow6_irregular_tri": {"rms_error": 0.017, "max_error": 0.024, "row_spread": 1e-5},
    "modflow6_voronoi": {"rms_error": 0.029, "max_error": 0.042, "row_spread": 1e-5},
    "modflow_nwt": {"rms_error": 0.03, "max_error": 0.043, "row_spread": 1e-5},
    "boussinesq_local": {"rms_error": 4e-5, "max_error": 6e-5, "row_spread": 1e-7},
    "boussinesq": {"rms_error": 4e-5, "max_error": 6e-5, "row_spread": 1e-8},
}
LIMITS_UNIFORM_RECHARGE = {
    "modflow6": {"rms_error": 0.039, "max_error": 0.05, "row_spread": 1e-5},
    "modflow6_irregular_tri": {"rms_error": 0.022, "max_error": 0.032, "row_spread": 1e-5},
    "modflow6_voronoi": {"rms_error": 0.0368, "max_error": 0.057, "row_spread": 1e-5},
    "modflow_nwt": {"rms_error": 0.039, "max_error": 0.05, "row_spread": 1e-5},
    "boussinesq_local": {"rms_error": 5.3e-5, "max_error": 7.9e-5, "row_spread": 1e-7},
    "boussinesq": {"rms_error": 5.3e-5, "max_error": 7.9e-5, "row_spread": 1e-8},
}

WHY_CONSTANT_THICKNESS = (
    "The scheme is exact on this case: the uniform flow q = K S0 b* at constant thickness, "
    "which every solver reproduces up to its closure. The errors are that floor and do not "
    "converge: modflow6 reads 2.8e-7 m at h and 4.8e-6 m at h/2 (order -4.1), modflow_nwt "
    "2.7e-7 m at both cell sizes (order -0.02), boussinesq 2.9e-12 m, under the exact-scheme "
    "threshold of the grid. No order is measured."
)

_FIXED_HEAD = Case(
    id="boussinesq_sloping_substratum_fixed_head_1d",
    title="Sloping substratum, two fixed heads",
    source="Boussinesq (1904)",
    needs=NEEDS,
    h=CELL_M,
    primary="rms_error",
    build=build_fixed_head,
    compare=compare_fixed_head,
    limits=LIMITS_FIXED_HEAD,
    slow=True,  # 39 s on boussinesq_local, h and h/2
)

CASES = {
    "boussinesq_sloping_substratum_constant_thickness_1d": dataclasses.replace(
        _FIXED_HEAD,
        id="boussinesq_sloping_substratum_constant_thickness_1d",
        title="Sloping substratum, constant thickness",
        build=build_constant_thickness,
        compare=compare_constant_thickness,
        limits=LIMITS_CONSTANT_THICKNESS,
        order=None,
        why=WHY_CONSTANT_THICKNESS,
        slow=False,  # 20 s on boussinesq_local, and order=None skips the h/2 run
    ),
    "boussinesq_sloping_substratum_fixed_head_1d": _FIXED_HEAD,
    "boussinesq_sloping_substratum_uniform_recharge_1d": dataclasses.replace(
        _FIXED_HEAD,
        id="boussinesq_sloping_substratum_uniform_recharge_1d",
        title="Sloping substratum, uniform recharge",
        needs=NEEDS_RECHARGE,
        build=build_uniform_recharge,
        compare=compare_uniform_recharge,
        limits=LIMITS_UNIFORM_RECHARGE,
    ),
}
