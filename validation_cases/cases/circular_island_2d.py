"""Steady radial flow on a circular island under uniform recharge, surrounded by the sea.

The Dupuit assumption takes the flow as horizontal. On a circular island of radius a with a flat
impermeable substratum z_b, uniform recharge R and the sea level h_sea held on the coast, the
squared saturated thickness U = (h - z_b)^2 follows dU/dr = -R r / K(r), so

    h(r) = z_b + sqrt((h_sea - z_b)^2 + R (W(a) - W(r)))   for r <= a,   h(r) = h_sea  offshore,

with W(r) = integral_0^r s / K(s) ds, piecewise for the concentric K rings of the piecewise case.
For one uniform K this is h(r) = z_b + sqrt((h_sea - z_b)^2 + (R / (2 K)) (a^2 - r^2)).

Values: a = 200 m, z_b = -5 m, h_sea = 0 m, crest 12 m, K = 5e-6 m/s (rings 8e-6, 4e-6, 1e-5 m/s
at 70 and 140 m in the piecewise case), R = 1 mm/day. Reference cell size h = 10 m.
Reference: Dupuit (1863); Fetter (1972), Water Resources Research 8(5), 1307-1315; Kurylyk et
al. (2024), Hydrological Processes 38(4), e14935 (single-density form, no salt wedge).
"""

from __future__ import annotations

from functools import partial

import numpy as np

from hydromodpy.grid import Grid
from hydromodpy.model.boundaries import FixedHead
from hydromodpy.model.initial import HeadRule
from validation_cases.grid import Case, Comparison, Played
from validation_cases.measures import around_a_centre
from validation_cases.meshes import box_grid, generated_voronoi, triangles_of, voronoi_of
from validation_cases.models import one_layer_model, steady_time

SIDE_M, CELL_M, ISLAND_R_M, REACH_M = 610.0, 10.0, 200.0, 190.0
X0_M, Y0_M, CX_M, CY_M = 265400.0, 6784100.0, 265705.0, 6784405.0
SEA_M, SUBSTRATUM_M, CREST_M, OCEAN_FLOOR_M, INIT_HEAD_M = 0.0, -5.0, 12.0, -1.0, 1.0
K_M_S, OCEAN_K_M_S = 5.0e-6, 1.0  # the ocean ring is a strong Dirichlet on the triangles
RECHARGE_M_S = 1.0e-3 / 86400.0  # 1 mm/day in m/s
RING_WIDTH_M = 10.0  # m, the width of the rings the profile is read on
K_BREAKS_M = (70.0, 140.0)  # m, the radii where K changes in the piecewise case
K_RINGS_M_S = (8.0e-6, 4.0e-6, 1.0e-5)  # m/s, K of r < 70, 70 <= r < 140, 140 <= r <= 200


def exact(r: np.ndarray, breaks: tuple = (), k_rings: tuple = (K_M_S,)) -> np.ndarray:
    """The exact head [m] at distances r [m] from the island centre.

    W(r) = integral_0^r s / K(s) ds is the sum over the K rings of (clip(r, lo, hi)^2 - lo^2) / (2 K).
    """
    r = np.asarray(r, dtype=float)
    edges = np.concatenate(([0.0], breaks, [ISLAND_R_M]))

    def weighted(x: np.ndarray) -> np.ndarray:
        out = np.zeros_like(x)
        for lo, hi, k in zip(edges[:-1], edges[1:], k_rings, strict=True):
            capped = np.clip(x, lo, hi)
            out += (capped**2 - lo**2) / (2.0 * k)
        return out

    land = r <= ISLAND_R_M
    head = np.full(r.shape, SEA_M)
    coastal_u = (SEA_M - SUBSTRATUM_M) ** 2
    head[land] = SUBSTRATUM_M + np.sqrt(
        coastal_u + RECHARGE_M_S * (weighted(np.array(ISLAND_R_M)) - weighted(r[land]))
    )
    return head


def ring_grid(engine: str, radius: float, h: float, breaks: tuple, cx: float, cy: float) -> Grid:
    """Disc mesh of cell size h with one node ring on each break and on the coast, plus one ocean ring.

    The radii are anchored on the K breaks, so a ring sits on every contact. `triangle` is the Delaunay triangulation, `voronoi` its dual.
    """
    spacing = h * float(np.sqrt(3.0)) / 2.0
    radii, start = [], 0.0
    for anchor in (*sorted(breaks), radius):
        n = max(1, round((anchor - start) / spacing))
        radii += [start + (anchor - start) * k / n for k in range(1, n + 1)]
        start = anchor
    radii.append(radius + spacing)
    points = [(cx, cy)]
    for ring_index, r in enumerate(radii):
        n_nodes = max(6, round(2.0 * np.pi * r / h))
        theta = 2.0 * np.pi * (np.arange(n_nodes) + 0.5 * (ring_index % 2)) / n_nodes
        points += list(zip(cx + r * np.cos(theta), cy + r * np.sin(theta), strict=True))
    vertices = np.asarray(points, dtype=float)
    if engine == "triangle":
        return triangles_of(vertices)
    if engine == "voronoi":
        from shapely.geometry import Point

        clip = Point(cx, cy).buffer(radius + 1.5 * spacing, quad_segs=64)
        return voronoi_of(vertices, clip)
    raise ValueError(f"engine must be triangle or voronoi, got {engine!r}")


def island_build(
    h: float, mesh: str, breaks: tuple = (), k_rings: tuple = (K_M_S,), generated: bool = False
):
    """The island Model at cell size h: box grid on `regular`, ring disc on the other meshes.

    `generated` meshes the whole 610 m square with the Voronoi engine of the library. Ocean cells (r >= a, or a triangle touching
    the ocean ring) hold the sea level; on the triangles their K is OCEAN_K_M_S and their ground
    is the sea, elsewhere their ground is the ocean floor.
    """
    tri = mesh == "triangle" and not generated
    if generated:
        grid = generated_voronoi(SIDE_M, SIDE_M, h, X0_M, Y0_M)
    elif mesh == "regular":
        grid = box_grid("regular", SIDE_M, SIDE_M, h, X0_M, Y0_M)
    else:
        grid = ring_grid(mesh, ISLAND_R_M, h, breaks, CX_M, CY_M)
    centres = np.asarray(grid.centres, dtype=float)
    # rounded: the coast ring sits on r = a up to the rounding of cos/sin, and must read as ocean
    radius = np.round(np.hypot(centres[:, 0] - CX_M, centres[:, 1] - CY_M), 6)
    if tri:
        vertex_r = np.hypot(grid.vertices[:, 0] - CX_M, grid.vertices[:, 1] - CY_M)
        ocean = vertex_r[np.asarray(grid.cells)].max(axis=1) > ISLAND_R_M + 1.0e-9
    else:
        ocean = radius >= ISLAND_R_M
    land = ~ocean
    relief = np.sqrt(np.maximum(0.0, 1.0 - np.minimum(radius / ISLAND_R_M, 1.0) ** 2))
    ground = np.where(land, CREST_M * relief, SEA_M if tri else OCEAN_FLOOR_M)
    edges = np.concatenate(([0.0], breaks, [ISLAND_R_M]))
    k_land = np.full(radius.shape, k_rings[-1])
    for lo, hi, k in zip(edges[:-1], edges[1:], k_rings, strict=True):
        k_land = np.where((radius >= lo) & (radius < hi), k, k_land)
    conductivity = np.where(land, k_land, OCEAN_K_M_S if tri else k_rings[-1])
    cells = np.flatnonzero(ocean)
    ocean_head = FixedHead(
        name="ocean",
        where="top",
        layers=np.zeros(cells.size, dtype=np.int64),
        cells=cells,
        head=np.full((1, cells.size), SEA_M),
    )
    return one_layer_model(
        grid,
        ground=ground,
        bottom=SUBSTRATUM_M,
        K=conductivity,
        time=steady_time(),
        initial=HeadRule("custom", INIT_HEAD_M),
        recharge=np.where(land, RECHARGE_M_S, 0.0)[None, :],
        boundaries=(ocean_head,),
    )


def island_compare(played: Played, breaks: tuple = (), k_rings: tuple = (K_M_S,)) -> Comparison:
    """The radial errors of `around_a_centre`, plus how far the head stands over the ground on land."""
    centres = np.asarray(played.model.grid.centres, dtype=float)
    radius = np.hypot(centres[:, 0] - CX_M, centres[:, 1] - CY_M)
    # On the Voronoi dual of the ring mesh every centre sits on one node ring: 5 m rings hold one
    # ring each, so the spread is azimuthal only.
    ring_width = 5.0 if radius.max() < ISLAND_R_M + 2.0 * played.h else RING_WIDTH_M
    radial = around_a_centre(
        played, partial(exact, breaks=breaks, k_rings=k_rings), (CX_M, CY_M), REACH_M, ring_width
    )
    heads = played.heads[-1]
    ground = np.asarray(played.model.ground, dtype=float)
    land = ground > SEA_M
    over = float(np.max(heads[land] - ground[land]))
    return Comparison(
        radial.errors | {"head_over_ground": max(0.0, over)},
        radial.x,
        radial.exact,
        radial.computed,
        radial.axes,
    )


# Limits: the smaller of the tolerance of HydroModPy 2
# and twice the error measured at h = 10 m, rounded up to two digits. The
# modflow6_voronoi spread sits at the head-closure floor (1.1e-7 m measured, closure 1e-8 m).
# head_over_ground must stay at 0: the analytical solution holds only under the land surface.
LIMITS_UNIFORM = {
    "modflow6": {
        "rms_error": 0.10,
        "max_error": 0.19,
        "azimuthal_spread": 0.054,
        "head_over_ground": 0.0,
    },
    "modflow6_irregular_tri": {
        "rms_error": 0.049,
        "max_error": 0.052,
        "azimuthal_spread": 0.0021,
        "head_over_ground": 0.0,
    },
    "modflow6_voronoi": {
        "rms_error": 0.074,
        "max_error": 0.089,
        "azimuthal_spread": 1e-6,
        "head_over_ground": 0.0,
    },
    "modflow_nwt": {
        "rms_error": 0.10,
        "max_error": 0.2,
        "azimuthal_spread": 0.054,
        "head_over_ground": 0.0,
    },
    "boussinesq_local": {
        "rms_error": 0.048,
        "max_error": 0.066,
        "azimuthal_spread": 0.11,
        "head_over_ground": 0.0,
    },
    "boussinesq": {
        "rms_error": 0.048,
        "max_error": 0.066,
        "azimuthal_spread": 0.11,
        "head_over_ground": 0.0,
    },
}
LIMITS_PIECEWISE = {
    "modflow6": {
        "rms_error": 0.053,
        "max_error": 0.11,
        "azimuthal_spread": 0.056,
        "head_over_ground": 0.0,
    },
    "modflow6_irregular_tri": {
        "rms_error": 0.03,
        "max_error": 0.038,
        "azimuthal_spread": 0.0053,
        "head_over_ground": 0.0,
    },
    "modflow6_voronoi": {
        "rms_error": 0.133,
        "max_error": 0.19,
        "azimuthal_spread": 1e-6,
        "head_over_ground": 0.0,
    },
    "modflow_nwt": {
        "rms_error": 0.053,
        "max_error": 0.12,
        "azimuthal_spread": 0.056,
        "head_over_ground": 0.0,
    },
    "boussinesq_local": {
        "rms_error": 0.047,
        "max_error": 0.063,
        "azimuthal_spread": 0.088,
        "head_over_ground": 0.0,
    },
    "boussinesq": {
        "rms_error": 0.047,
        "max_error": 0.063,
        "azimuthal_spread": 0.088,
        "head_over_ground": 0.0,
    },
}
LIMITS_GENERATED = {
    "modflow6_voronoi": {
        "rms_error": 0.11,
        "max_error": 0.18,
        "azimuthal_spread": 0.04,
        "head_over_ground": 0.0,
    },
}


WHY_NO_ORDER = (
    "The error at h is the quantization of the coastline (the sea level is held on whole cells) "
    "and the upstream saturation under Newton, first order: measured, modflow6 "
    "reads 0.0498 m at h = 10 m and 0.0370 m at h = 5 m (order 0.43) and boussinesq_local 0.0245 m "
    "and 0.0206 m (order 0.25), so no single least order fits every label. The limits hold at h."
)


def island_case(
    case_id: str,
    title: str,
    breaks: tuple,
    k_rings: tuple,
    limits,
    generated: bool = False,
) -> Case:
    """One island case: the uniform-K one, or a K-ring one, on a disc or on a generated Voronoi."""

    def build(h: float, mesh: str):
        return island_build(h, mesh, breaks, k_rings, generated)

    def compare(played: Played) -> Comparison:
        return island_compare(played, breaks, k_rings)

    return Case(
        id=case_id,
        title=title,
        source="Fetter (1972)",
        needs=frozenset({"ocean", "recharge", "head_rule", "steady_start"}),
        h=CELL_M,
        primary="rms_error",
        build=build,
        compare=compare,
        limits=limits,
        order=None,
        why=WHY_NO_ORDER,
    )


CASES = {
    "dupuit_circular_island_ocean_2d": island_case(
        "dupuit_circular_island_ocean_2d",
        "Uniform-K circular island in the ocean",
        (),
        (K_M_S,),
        LIMITS_UNIFORM,
    ),
    "boussinesq_circular_island_piecewise_k_2d": island_case(
        "boussinesq_circular_island_piecewise_k_2d",
        "Circular island with three concentric K rings",
        K_BREAKS_M,
        K_RINGS_M_S,
        LIMITS_PIECEWISE,
    ),
    "boussinesq_circular_island_piecewise_k_2d_library_voronoi": island_case(
        "boussinesq_circular_island_piecewise_k_2d_library_voronoi",
        "K-ring island on a Voronoi mesh generated by the engine over the square",
        K_BREAKS_M,
        K_RINGS_M_S,
        LIMITS_GENERATED,
        generated=True,
    ),
}
