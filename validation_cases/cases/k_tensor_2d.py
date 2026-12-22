"""Uniform flow along a confined strip whose K tensor axes leave the grid axes.

Two setups share the equation of the strip. The plan-view case turns the horizontal tensor by
ANGLE1 (K22 = 1e-5 m/s beside K = 1e-4 m/s) on a strip 1000 x 50 m, 10 m thick, one layer, heads
of 110 m west and 100 m east. The vertical-section case tilts it out of the horizontal by ANGLE2
(K33 = 1e-5 m/s) on a section 400 x 2 m, 10 m thick in five layers of 2 m, the same end heads on
every layer. No flow crosses the long sides, no recharge, and the heads stand far above the top,
so the problem is linear.

MODFLOW 6 turns the first principal axis by the angle from +s toward +t in the plane of the
strip (Langevin et al. 2017, USGS TM 6-A55, NPF): for s along the strip and t across it, with
a = ANGLE1 in the plane (x, y) and a = ANGLE2 in the plane (x, z),

    K_ss = K1 cos^2 a + K2 sin^2 a,   K_tt = K1 sin^2 a + K2 cos^2 a,   K_st = (K1 - K2) sin a cos a.

Far from the ends no water crosses the sides, so the exact head is a plane,

    h = h_c + g (s + r t),   r = -K_st / K_tt,   Q = (K1 K2 / K_tt) (-g) w b,

with w the width and b the thickness of the strip. The ends hold one head over the whole cross
section, which the turned tensor does not carry, so the head bends there; the end effects decay
over l = w sqrt(det K) / (pi K_tt) (15.5 m in the plan case, 4.9 m in the section) and the window
around the middle sits 22 and 33 decay lengths away. The slope g along the strip has no closed
form and is fitted; the direction r and the flux do not depend on it.
Reference: Bear (1972), Dynamics of Fluids in Porous Media; Langevin et al. (2017), TM 6-A55.
"""

from __future__ import annotations

import dataclasses

import numpy as np

from hydromodpy.model.column import Column
from hydromodpy.model.initial import HeadRule
from validation_cases.grid import Case, Comparison, Played
from validation_cases.meshes import boundary_sides, box_grid
from validation_cases.models import fixed_head, one_layer_model, steady_time

TOP_M, THICKNESS_M = 0.0, 10.0  # flat top at 0 m, aquifer down to -10 m
WEST_HEAD_M, EAST_HEAD_M, INIT_HEAD_M = 110.0, 100.0, 105.0
K_M_S, K22_M_S, K33_M_S = 1.0e-4, 1.0e-5, 1.0e-5

PLAN_LENGTH_M, PLAN_WIDTH_M, PLAN_CELL_M, PLAN_WINDOW_M = 1000.0, 50.0, 5.0, 100.0
SECTION_LENGTH_M, SECTION_WIDTH_M, SECTION_CELL_M, SECTION_WINDOW_M = 400.0, 2.0, 2.0, 25.0
SECTION_LAYERS = 5
ANGLE1_DEG, ANGLE2_DEG = 30.0, 20.0

# The problem is linear: the closure and the linear solver are tightened: this setting
# reaches 1e-9 m on this strip (the default ILU(0) of the grid stops one order earlier).
MF6_OPTIONS = {
    "modflow6": {
        "complexity": "complex",
        "under_relaxation": "none",
        "backtracking_number": 0,
        "linear_acceleration": "bicgstab",
        "preconditioner_levels": 60,
        "preconditioner_drop_tolerance": 0.0,
        "reordering_method": "rcm",
        "outer_dvclose": 1e-9,
        "inner_dvclose": 1e-10,
        "inner_rclose": 1e-10,
    }
}


def strip_tensor(k_first: float, k_second: float, angle_deg: float) -> tuple[float, float, float]:
    """K_ss, K_tt, K_st [m/s] of the strip plane for a first axis turned by angle_deg from +s to +t."""
    a = np.radians(angle_deg)
    c, s = np.cos(a), np.sin(a)
    return (
        k_first * c * c + k_second * s * s,
        k_first * s * s + k_second * c * c,
        (k_first - k_second) * s * c,
    )


def angles_field(nlay: int, n: int, **values: float) -> dict[str, np.ndarray]:
    """The three tensor angles [deg] as (nlay, n) arrays; a missing one is zero."""
    return {
        name: np.full((nlay, n), values.get(name, 0.0)) for name in ("angle1", "angle2", "angle3")
    }


def fixed_head_all_layers(name: str, where: str, cells: np.ndarray, nlay: int, head_m: float):
    """A fixed head [m] on the cells of one side, on every layer."""
    from hydromodpy.model.boundaries import FixedHead

    cells = np.asarray(cells, dtype=np.int64)
    return FixedHead(
        name=name,
        where=where,
        layers=np.tile(np.arange(nlay, dtype=np.int64), cells.size),
        cells=np.repeat(cells, nlay),
        head=np.full((1, cells.size * nlay), head_m),
    )


def plan_build(h: float, mesh: str, angle_deg: float = ANGLE1_DEG):
    """The plan strip at cell size h: one layer, K22 and ANGLE1 on every cell."""
    grid = box_grid("regular", PLAN_LENGTH_M, PLAN_WIDTH_M, h)
    sides = boundary_sides(grid)
    n = grid.n_cells
    return one_layer_model(
        grid,
        ground=TOP_M,
        bottom=TOP_M - THICKNESS_M,
        K=K_M_S,
        K22=np.full((1, n), K22_M_S),
        angles=angles_field(1, n, angle1=angle_deg),
        time=steady_time(),
        initial=HeadRule("custom", INIT_HEAD_M),
        boundaries=(
            fixed_head("west", sides["west"], WEST_HEAD_M),
            fixed_head("east", sides["east"], EAST_HEAD_M),
        ),
    )


def section_build(h: float, mesh: str, angle_deg: float = ANGLE2_DEG):
    """The vertical section at cell size h: five layers, K33 and ANGLE2, heads on every layer."""
    grid = box_grid("regular", SECTION_LENGTH_M, SECTION_WIDTH_M, h)
    n = grid.n_cells
    model = one_layer_model(
        grid,
        ground=TOP_M,
        bottom=TOP_M - THICKNESS_M,
        K=K_M_S,
        time=steady_time(),
        initial=HeadRule("custom", INIT_HEAD_M),
    )
    nlay = SECTION_LAYERS
    depth = THICKNESS_M / nlay
    botm = np.repeat((TOP_M - depth * np.arange(1, nlay + 1))[:, None], n, axis=1)
    column = Column(
        ground=model.column.ground,
        top=model.column.top,
        botm=botm,
        idomain=np.ones((nlay, n), dtype=np.int32),
    )
    sides = boundary_sides(grid)
    return dataclasses.replace(
        model,
        column=column,
        K=np.full((nlay, n), K_M_S),
        K33=np.full((nlay, n), K33_M_S),
        Sy=np.full((nlay, n), 0.1),
        Ss=np.full((nlay, n), 1e-10),
        angles=angles_field(nlay, n, angle2=angle_deg),
        boundaries=(
            fixed_head_all_layers("west", "west", sides["west"], nlay, WEST_HEAD_M),
            fixed_head_all_layers("east", "east", sides["east"], nlay, EAST_HEAD_M),
        ),
    )


def strip_compare(
    played: Played,
    length_m: float,
    across_m: float,
    window_m: float,
    k_first: float,
    k_second: float,
    angle_deg: float,
    across_is_z: bool,
) -> Comparison:
    """The window heads against the exact plane, and the end flows against the exact flux.

    The slope g along the strip is fitted over the window: the end effects set it.
    `across_is_z` reads t as the layer-centre elevation of the section, else as y.
    """
    heads = np.asarray(played.fields["head"], dtype=float)[-1]  # (nlay, n)
    centres = np.asarray(played.model.grid.centres, dtype=float)
    s = np.broadcast_to((centres[:, 0] - 0.5 * length_m)[None, :], heads.shape)
    if across_is_z:
        botm = np.asarray(played.model.column.botm, dtype=float)
        top = np.asarray(played.model.column.top, dtype=float)
        z = 0.5 * (np.vstack([top[None, :], botm[:-1]]) + botm)
        t = z + 0.5 * THICKNESS_M
    else:
        t = np.broadcast_to(centres[:, 1][None, :], heads.shape)
    k_ss, k_tt, k_st = strip_tensor(k_first, k_second, angle_deg)
    ratio = -k_st / k_tt
    window = np.abs(s) <= window_m
    plane = np.column_stack([np.ones(int(window.sum())), s[window], t[window]])
    _, slope_s, slope_t = np.linalg.lstsq(plane, heads[window], rcond=None)[0]
    direction = np.column_stack([np.ones(int(window.sum())), (s + ratio * t)[window]])
    level, gradient = np.linalg.lstsq(direction, heads[window], rcond=None)[0]
    reference = level + gradient * (s + ratio * t)
    flow = np.asarray(played.fields["budget_constant_head"], dtype=float)[-1]  # (nlay, n)
    west = np.isclose(centres[:, 0], centres[:, 0].min())
    east = np.isclose(centres[:, 0], centres[:, 0].max())
    west_in = float(flow[:, west].sum())
    east_out = float(-flow[:, east].sum())
    k_eff = (k_ss * k_tt - k_st**2) / k_tt
    flow_ref = k_eff * (-gradient) * across_m * THICKNESS_M
    errors = {
        "gradient_ratio_error": abs((slope_t / slope_s) / ratio - 1.0),
        "head_max_error": float(np.max(np.abs(heads[window] - reference[window]))),
        "flow_error": max(abs(west_in / flow_ref - 1.0), abs(east_out / flow_ref - 1.0)),
    }
    along = (s + ratio * t)[window]
    order = np.argsort(along)
    return Comparison(errors, along[order], reference[window][order], heads[window][order])


def plan_compare(played: Played, angle_deg: float = ANGLE1_DEG) -> Comparison:
    """The plan strip: window of +/- 100 m around the middle, t = y."""
    return strip_compare(
        played, PLAN_LENGTH_M, PLAN_WIDTH_M, PLAN_WINDOW_M, K_M_S, K22_M_S, angle_deg, False
    )


def section_compare(played: Played, angle_deg: float = ANGLE2_DEG) -> Comparison:
    """The section: window of +/- 25 m around the middle, t = the layer-centre elevation."""
    return strip_compare(
        played, SECTION_LENGTH_M, SECTION_WIDTH_M, SECTION_WINDOW_M, K_M_S, K33_M_S, angle_deg, True
    )


# Limits: the uniform_flow tolerances of HydroModPy 2 (about ten times its largest measured error
# over the four runs, both signs), capped by twice the error measured. XT3D carries
# a linear head exactly, so these limits are the solver closure, closed at 1e-9 m.
LIMITS = {
    "modflow6": {"gradient_ratio_error": 1e-7, "head_max_error": 2e-7, "flow_error": 4e-6},
}

WHY_NO_ORDER = (
    "XT3D carries a linear head exactly, so the window holds no discretization error and the "
    "errors follow the conditioning of the linear solve, not h: HydroModPy 2 measured 3.5e-9 m on 10 m "
    "cells and 2.7e-7 m on 2.5 m cells. The limits are the closure, closed at 1e-9 m."
)


def plan_case(case_id: str, angle_deg: float) -> Case:
    """One ANGLE1 variant of the plan strip."""

    def build(h: float, mesh: str):
        return plan_build(h, mesh, angle_deg)

    def compare(played: Played) -> Comparison:
        return plan_compare(played, angle_deg)

    return Case(
        id=case_id,
        title=f"Rotated K tensor, plan view, ANGLE1 = {angle_deg:+g} deg",
        source="Bear (1972); Langevin et al. (2017)",
        needs=frozenset({"west", "east", "head_rule", "steady_start", "k_tensor"}),
        h=PLAN_CELL_M,
        primary="head_max_error",
        build=build,
        compare=compare,
        limits=LIMITS,
        order=None,
        why=WHY_NO_ORDER,
        options=MF6_OPTIONS,
    )


def section_case(case_id: str, angle_deg: float) -> Case:
    """One ANGLE2 variant of the vertical section."""

    def build(h: float, mesh: str):
        return section_build(h, mesh, angle_deg)

    def compare(played: Played) -> Comparison:
        return section_compare(played, angle_deg)

    return Case(
        id=case_id,
        title=f"Tilted K tensor, vertical section, ANGLE2 = {angle_deg:+g} deg",
        source="Bear (1972); Langevin et al. (2017)",
        needs=frozenset({"west", "east", "head_rule", "steady_start", "k_tensor"}),
        h=SECTION_CELL_M,
        primary="head_max_error",
        build=build,
        compare=compare,
        limits=LIMITS,
        order=None,
        why=WHY_NO_ORDER,
        options=MF6_OPTIONS,
    )


CASES = {
    "k_tensor_rotated_plan_2d": plan_case("k_tensor_rotated_plan_2d", ANGLE1_DEG),
    "k_tensor_rotated_plan_2d_mirrored": plan_case(
        "k_tensor_rotated_plan_2d_mirrored", -ANGLE1_DEG
    ),
    "k_tensor_tilted_section_2d": section_case("k_tensor_tilted_section_2d", ANGLE2_DEG),
    "k_tensor_tilted_section_2d_mirrored": section_case(
        "k_tensor_tilted_section_2d_mirrored", -ANGLE2_DEG
    ),
}
