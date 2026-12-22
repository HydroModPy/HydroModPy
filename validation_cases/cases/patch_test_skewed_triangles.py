"""Patch test: a uniform flow on a strip of skewed triangles (100 x 40 m).

The minimal consistency check of a finite-volume scheme: a scheme that cannot carry a uniform
flow on a mesh does not converge on it. A strip of 10 m squares is cut along one diagonal and the
inner nodes are shifted by up to 3 m in x and 2.5 m in y, so the line
between two centroids is not normal to the edge they share. Heads of 50.2 m (west) and 50.0 m
(east) are held on the cells of the two sides, no flow on the north and south, no recharge, an
aquifer from -1000 to 1000 m with K = 1e-4 m/s, so the transmissivity is uniform to 2e-4.

With a transmissivity K (h - z_b) the steady head of the uniform flow has (h - z_b)^2 linear
between the abscissae where the heads are held:

    h(x) = z_b + sqrt((h_w - z_b)^2 + ((h_e - z_b)^2 - (h_w - z_b)^2) (x - x_w) / (x_e - x_w))

which is linear in x to 5e-6 m across this thick aquifer. On the triangles the heads sit at the
centroids of the cells that own the side edges (x = 10/3 and 100 - 10/3 m), on the Voronoi dual
on the nodes of the faces (x = 0 and 100 m), on a mesh of the Voronoi engine, whose side
seeds sit on the faces, also at x = 0 and 100 m. Reference: the steady head of a uniform flow, at every cell centre.
"""

from __future__ import annotations

import dataclasses

import numpy as np

from hydromodpy.grid import Grid
from hydromodpy.model.initial import HeadRule
from validation_cases.grid import Case, Comparison, Played
from validation_cases.measures import largest, rms
from validation_cases.meshes import boundary_sides, generated_voronoi, voronoi_of
from validation_cases.models import fixed_head, one_layer_model, steady_time

LENGTH_M, WIDTH_M, CELL_M = 100.0, 40.0, 10.0
WEST_HEAD_M, EAST_HEAD_M, INIT_HEAD_M = 50.2, 50.0, 50.1
TOP_M, BOTTOM_M, K_M_S = 1000.0, -1000.0, 1.0e-4
NX, NY = 10, 4  # squares of the strip before the cut and the shift
SHIFT_X_M, SHIFT_Y_M = 3.0, 2.5  # largest shift of an inner node, m


def _shift(i: int, j: int, a: int, b: int) -> float:
    """A fixed shift in [-1, 1] for the node (i, j)."""
    return float(((a * i + b * j) % 5) - 2) / 2.0


def skewed_nodes() -> np.ndarray:
    """The (NX+1) x (NY+1) nodes of the strip; the columns at x = 0, 10, 90, 100 m stay straight."""
    nodes = np.zeros(((NX + 1) * (NY + 1), 2), dtype=float)
    for j in range(NY + 1):
        for i in range(NX + 1):
            x, y = i * CELL_M, j * WIDTH_M / NY
            if 2 <= i <= NX - 2:
                x += SHIFT_X_M * _shift(i, j, 3, 5)
                if 1 <= j <= NY - 1:
                    y += SHIFT_Y_M * _shift(i, j, 2, 3)
            nodes[j * (NX + 1) + i] = (x, y)
    return nodes


def skewed_grid(engine: str) -> Grid:
    """The skewed triangle strip, or its Voronoi dual (one cell per node)."""
    nodes = skewed_nodes()
    if engine == "triangle":
        triangles = []
        for j in range(NY):
            for i in range(NX):
                n00 = j * (NX + 1) + i
                n10, n01, n11 = n00 + 1, n00 + NX + 1, n00 + NX + 2
                triangles += [(n00, n10, n11), (n00, n11, n01)]
        cells = np.asarray(triangles, dtype=np.int64)
        return Grid(
            vertices=nodes,
            cells=cells,
            centres=nodes[cells].mean(axis=1),
            engine="triangle",
            crs="EPSG:2154",
        )
    if engine == "voronoi":
        from shapely.geometry import Polygon

        domain = Polygon([(0.0, 0.0), (LENGTH_M, 0.0), (LENGTH_M, WIDTH_M), (0.0, WIDTH_M)])
        return voronoi_of(nodes, domain)
    raise ValueError(f"engine must be triangle or voronoi, got {engine!r}")


def exact(x: np.ndarray, west_x: float, east_x: float) -> np.ndarray:
    """The uniform-flow head [m] at the abscissae x [m], held at west_x and east_x."""
    fraction = (np.asarray(x, dtype=float) - west_x) / (east_x - west_x)
    west_sq = (WEST_HEAD_M - BOTTOM_M) ** 2
    east_sq = (EAST_HEAD_M - BOTTOM_M) ** 2
    return BOTTOM_M + np.sqrt(west_sq + (east_sq - west_sq) * fraction)


def patch_build(h: float, mesh: str, generated: bool = False):
    """The strip Model on the skewed triangles, their dual, or a generated Voronoi mesh of size h."""
    if generated:
        grid = generated_voronoi(LENGTH_M, WIDTH_M, h)
    else:
        grid = skewed_grid(mesh)
    sides = boundary_sides(grid)
    return one_layer_model(
        grid,
        ground=TOP_M,
        bottom=BOTTOM_M,
        K=K_M_S,
        time=steady_time(),
        initial=HeadRule("custom", INIT_HEAD_M),
        boundaries=(
            fixed_head("west", sides["west"], WEST_HEAD_M),
            fixed_head("east", sides["east"], EAST_HEAD_M),
        ),
    )


def compare(played: Played) -> Comparison:
    """The head of every cell against the uniform flow, anchored at the held abscissae."""
    grid = played.model.grid
    centres = np.asarray(grid.centres, dtype=float)
    x = centres[:, 0]
    sides = boundary_sides(grid)
    west_x = float(centres[sides["west"], 0].mean())
    east_x = float(centres[sides["east"], 0].mean())
    heads = played.heads[-1]
    residual = heads - exact(x, west_x, east_x)
    order = np.argsort(x)
    return Comparison(
        {"rms_error": rms(residual), "max_error": largest(residual)},
        x[order],
        exact(x[order], west_x, east_x),
        heads[order],
    )


# Limits: the smaller of the tolerance of HydroModPy 2 and twice
# the error measured. XT3D and the Voronoi cells carry a uniform flow exactly, so
# their limits sit at the solver closure; the two-point flux on the skewed triangles does not
# (5.8e-3, 5.6e-3, 5.5e-3 m RMSE on 80, 320, 1280 triangles).
LIMITS = {
    "modflow6_irregular_tri": {"rms_error": 1e-6, "max_error": 1e-6},
    "modflow6_voronoi": {"rms_error": 8e-8, "max_error": 1.5e-7},
    "boussinesq_local": {"rms_error": 0.0064, "max_error": 0.0144},
    "boussinesq": {"rms_error": 0.0064, "max_error": 0.0144},
}
LIMITS_TWO_POINT = {"modflow6_irregular_tri": {"rms_error": 0.0063, "max_error": 0.0132}}
LIMITS_GENERATED = {"modflow6_voronoi": {"rms_error": 5.2e-8, "max_error": 1.3e-7}}

WHY_NO_ORDER = (
    "No order: XT3D and the Voronoi cells reproduce the uniform flow at the solver closure "
    "(2e-8 m measured) whatever h, while the two-point flux between triangle centroids is not "
    "consistent on these skewed cells and its error does not fall with h (5.8e-3, 5.6e-3, "
    "5.5e-3 m RMSE on 80, 320, 1280 triangles). The limits carry each regime."
)


def generated_build(h: float, mesh: str):
    """The strip on a Voronoi mesh the engine generates over the box."""
    return patch_build(h, mesh, generated=True)


BASE = Case(
    id="patch_test_skewed_triangles",
    title="Uniform flow on skewed triangles",
    source="Patch test (consistency of a finite-volume scheme)",
    needs=frozenset({"west", "east", "head_rule", "steady_start"}),
    h=CELL_M,
    primary="rms_error",
    build=patch_build,
    compare=compare,
    limits=LIMITS,
    order=None,
    why=WHY_NO_ORDER,
)

CASES = {
    "patch_test_skewed_triangles": BASE,
    "patch_test_skewed_triangles_two_point_flux": dataclasses.replace(
        BASE,
        id="patch_test_skewed_triangles_two_point_flux",
        title="Uniform flow on skewed triangles, two-point flux (XT3D off)",
        limits=LIMITS_TWO_POINT,
        options={"modflow6": {"xt3d": False}},
    ),
    "patch_test_skewed_triangles_library_voronoi": dataclasses.replace(
        BASE,
        id="patch_test_skewed_triangles_library_voronoi",
        title="Uniform flow on a Voronoi mesh generated by the engine",
        build=generated_build,
        limits=LIMITS_GENERATED,
    ),
}
