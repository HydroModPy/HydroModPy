"""Shared helpers for analytical and MMS flow validation tests.

Provides metric assertions, binary and runtime guards, structured and unstructured
test meshes (Cartesian box, concentric-ring disc, and geometrically graded radial
disc), and workspace snapshot comparison. All coordinates and lengths are in metres.
"""

from __future__ import annotations

import importlib.util
import json
import platform
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.grid import Grid, geometry
from hydromodpy.platform import bin_dir, binary_name
from hydromodpy.solvers import mf6

NOTES = Path("/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21")
ORACLE_PROJECTS = NOTES / "oracle" / "cases" / "projects"

# Documented validation tolerances (units in comments).
THEIS_NSE_MIN = 0.999  # NSE against analytical drawdown, 9 probes
THEIS_MAX_REL_ERROR = 0.01  # max pointwise relative drawdown error
THEIS_VORONOI_LIMITS = (0.9956, 0.0229)  # Voronoi disc (NSE min, max rel error)
SUBSTEP_RMSE_RATIO_MIN = 10.0  # RMSE(nstp=1) / RMSE(nstp=10)
TSMULT_R_RINV_RMSE_DIFF_M = 1.0e-6  # head RMSE difference between TSMULT r and 1/r, m
ATS_RMSE_REL_DIFF = 1.0e-12  # relative RMSE difference, ATS on vs off
ONE_STEP_DRIFT_MIN = 0.10  # monthly discharge drift, 1 step vs 30
BOUSSINESQ_RATIO_FLOOR = 4.8  # Boussinesq RMSE ratio between nstp 1 and 10
ORDER_BAND = 0.2  # |p - expected| convergence order band

HEADS_RTOL = 1.0e-9  # relative head comparison tolerance for MODFLOW workspaces
BOUSSINESQ_HEADS_RTOL = 1.0e-8


# -- Binaries -------------------------------------------------------------------


def solver_binary(stem: str) -> Path:
    """The path of a bundled solver binary, as the target platform names it."""
    return bin_dir() / binary_name(stem)


def require_binaries(*stems: str) -> None:
    """Skip the calling test when a bundled binary is missing (v2 assert_required_executables)."""
    missing = [s for s in stems if not solver_binary(s).is_file()]
    if missing:
        pytest.skip(f"Required executables are missing: {missing}.")


# -- Metric assertions ------------------------------------------------------------


def assert_metric_below(
    metric_name: str, actual: float, threshold: float, *, unit: str = "", inclusive: bool = False
) -> None:
    """Assert that one scalar metric is below the threshold (v2 helpers.assertions)."""
    unit_suffix = f" {unit}".rstrip() if unit else ""
    ok = actual <= threshold if inclusive else actual < threshold
    assert ok, (
        f"{metric_name} too high: {actual:.6g}{unit_suffix} "
        f"(threshold {threshold:.6g}{unit_suffix})"
    )


def assert_metric_above(
    metric_name: str, actual: float, threshold: float, *, unit: str = "", ideal: float | None = None
) -> None:
    """Assert that one scalar metric is above the threshold (v2 helpers.assertions)."""
    del ideal  # recorded only in the v2, for the documentation
    unit_suffix = f" {unit}".rstrip() if unit else ""
    assert actual > threshold, (
        f"{metric_name} too low: {actual:.6g}{unit_suffix} (threshold {threshold:.6g}{unit_suffix})"
    )


def assert_space_time_metrics(comparison) -> None:
    """Assert the space-time RMSE, max abs error and cross-row spread of one comparison."""
    space_time_tol = dict(comparison.tolerances.get("space_time", {}))
    assert_metric_below(
        "Space-time RMSE", comparison.space_time_rmse, float(space_time_tol["rmse"]), unit="m"
    )
    assert_metric_below(
        "Space-time max abs error",
        comparison.space_time_max_error,
        float(space_time_tol["max_abs_error"]),
        unit="m",
    )
    assert_metric_below(
        "Cross-row head spread",
        comparison.row_spread,
        float(space_time_tol["row_spread"]),
        unit="m",
    )


def assert_profile_metrics(comparison) -> None:
    """Assert the final-profile RMSE of one comparison against its own tolerance."""
    final_profile_tol = dict(comparison.tolerances.get("final_profile", {}))
    assert_metric_below(
        "Final-profile RMSE",
        comparison.final_profile_rmse,
        float(final_profile_tol["rmse"]),
        unit="m",
    )


# -- Runtime guards ---------------------------------------------------------------


def require_linux_petsc4py() -> None:
    """Skip the calling test off Linux or without petsc4py (v2 helpers.petsc)."""
    if platform.system().strip().lower() != "linux":
        pytest.skip("Boussinesq PETSc runtime is Linux-only.")
    pytest.importorskip("petsc4py")


def require_validation_runtime() -> None:
    """Skip the calling test while the validation_cases launcher runtime is not ported yet.

    Both modules the launcher-driven tests read must import: the launcher
    runtime itself and the Boussinesq analytical runtime the comparison
    modules pull in. Under hmp_petsc a stray ``hydromodpy.core`` can leak from
    another checkout through its editable finder, so the deeper module is the
    one that tells the port is incomplete.
    """
    for module in (
        "validation_cases.shared.runtime",
        "validation_cases.shared.boussinesq_analytical_runtime",
    ):
        try:
            importlib.import_module(module)
        except ImportError as error:
            pytest.skip(f"{module} not importable yet: {error}")


# -- DISV meshes -------------------------------------------------------------------

KINDS = ("triangle", "voronoi")
DEFAULT_SEED = 20261013


@dataclass(frozen=True)
class DisvMesh:
    """A DISV mesh with its geometry, boundary cells and XT3D decision.

    Built on the target `Grid`; `disv_kwargs` writes the vertices and cell2d
    the way `hydromodpy.solvers.mf6.disv_geometry` does. XT3D follows the
    target rule of `mf6.xt3d_enabled` for an isotropic model without override:
    on for a triangle engine, off otherwise.
    """

    kind: str
    grid: Grid
    top: float
    botm: np.ndarray  # (nlay, ncpl)
    boundary_cells: np.ndarray
    nonorthogonality: dict
    xt3d: bool
    xt3d_reason: str
    polygons: list = field(default_factory=list, repr=False, compare=False)

    @property
    def ncpl(self) -> int:
        return self.grid.n_cells

    @property
    def nlay(self) -> int:
        return int(self.botm.shape[0])

    @property
    def centers(self) -> np.ndarray:
        return np.asarray(self.grid.centres, dtype=float)

    def disv_kwargs(self) -> dict:
        """Keyword arguments of ``flopy.mf6.ModflowGwfdisv``."""
        verts = np.asarray(self.grid.vertices, dtype=float)
        vertices = [[int(i), float(x), float(y)] for i, (x, y) in enumerate(verts)]
        cell2d = []
        voronoi = self.kind == "voronoi"
        for ic, cell in enumerate(self.grid.cells):
            nodes = mf6.oriented(cell, verts)
            if voronoi:
                xc, yc = float(self.grid.centres[ic, 0]), float(self.grid.centres[ic, 1])
            else:
                xy = verts[nodes]
                xc, yc = float(xy[:, 0].mean()), float(xy[:, 1].mean())
            cell2d.append([ic, xc, yc, len(nodes), *nodes])
        return {
            "nlay": self.nlay,
            "nvert": len(vertices),
            "ncpl": self.ncpl,
            "vertices": vertices,
            "cell2d": cell2d,
            "top": np.full(self.ncpl, float(self.top)),
            "botm": self.botm,
        }

    def cell_containing(self, x: float, y: float) -> int:
        """Index of the planar cell that holds the point ``(x, y)``."""
        from shapely.geometry import Point

        point = Point(x, y)
        near = np.argsort(np.hypot(self.centers[:, 0] - x, self.centers[:, 1] - y))[:12]
        for ic in near:
            if self.polygons[int(ic)].buffer(1e-9).covers(point):
                return int(ic)
        raise ValueError(f"no cell holds the point ({x}, {y})")

    def nearest_cell(self, x: float, y: float) -> int:
        """Index of the cell whose center is the closest to ``(x, y)``."""
        return int(np.argmin(np.hypot(self.centers[:, 0] - x, self.centers[:, 1] - y)))


def _voronoi_grid(seeds: np.ndarray, domain) -> tuple[Grid, list]:
    """The Voronoi (PEBI) dual of ``seeds`` clipped to ``domain``, as a target Grid.

    Built through the target engine, the way the v2 helper built it through
    ``voronoi_planar_mesh``: `voronoi_cells` clips one polygon per seed to the
    domain, `cell_topology` gives the shared vertices and one ring per cell in
    seed order (1 mm vertex merge, first occurrence), and `padded` writes the
    connectivity. Cell i is the cell of seed i, so the seeds are the cell
    centres, and the DISV files of a test compare bit for bit with the v2
    oracle snapshots.
    """
    from shapely.geometry import Polygon

    from hydromodpy.mesh.voronoi import cell_topology, padded, voronoi_cells, voronoi_envelope
    from hydromodpy.mesh.voronoi_lines import local_frame

    frame = local_frame(domain)
    local_domain = frame.to_local(domain)
    cells = voronoi_cells(frame.to_local(seeds), local_domain, voronoi_envelope(local_domain, 0.0))
    topology = cell_topology(cells, frame)
    vertices = np.asarray(frame.to_world(topology.vertices), dtype=float)
    grid = Grid(
        vertices=vertices,
        cells=padded(topology.rings),
        centres=np.asarray(seeds, dtype=float),
        engine="voronoi",
    )
    return grid, [Polygon(vertices[r]) for r in topology.rings]


def _boundary_cells(grid: Grid) -> np.ndarray:
    """Cells that own at least one boundary edge (an edge held by a single cell)."""
    geo = geometry(grid)
    edge_cells = geo.edge_cells
    return np.unique(edge_cells[edge_cells[:, 1] < 0, 0]).astype(int)


def _finish(kind: str, grid: Grid, top: float, botm: list[float], polygons: list) -> DisvMesh:
    from hydromodpy.mesh.quality import nonorthogonality_summary

    ncpl = grid.n_cells
    botm_arr = np.tile(np.asarray(botm, dtype=float).reshape(-1, 1), (1, ncpl))
    summary = nonorthogonality_summary(grid, centres=np.asarray(grid.centres, dtype=float))
    xt3d = grid.shape is None and grid.engine == "triangle"
    reason = (
        f"target rule of mf6.xt3d_enabled: XT3D {'on' if xt3d else 'off'} "
        f"(p95 {summary['p95']:.1f} deg, {100 * summary['frac_gt_30']:.1f} % of connections "
        f"above 30 deg, median {summary['median']:.1f} deg)"
    )
    return DisvMesh(
        kind=kind,
        grid=grid,
        top=float(top),
        botm=botm_arr,
        boundary_cells=_boundary_cells(grid),
        nonorthogonality=summary,
        xt3d=xt3d,
        xt3d_reason=reason,
        polygons=polygons,
    )


def radial_seeds(
    *,
    r_fine: float,
    r_max: float,
    growth: float,
    jitter: float,
    seed: int,
    jitter_outer: bool = False,
) -> np.ndarray:
    """Seeds of concentric rings at geometric radii, plus one seed at the origin (v2)."""
    import math

    rng = np.random.RandomState(seed)
    n_ring = max(6, round(2.0 * math.pi * 0.866 / (growth - 1.0)))
    radii = []
    r = r_fine
    while r <= r_max * (1.0 + 1e-9):
        radii.append(r)
        r *= growth
    pts = [np.zeros((1, 2))]
    for k, r in enumerate(radii):
        theta0 = 0.5 * (2.0 * math.pi / n_ring) * (k % 2)
        theta = theta0 + 2.0 * math.pi * np.arange(n_ring) / n_ring
        radial_step = r * (1.0 - 1.0 / growth)
        arc_step = 2.0 * math.pi * r / n_ring
        dr = rng.uniform(-1.0, 1.0, n_ring) * jitter * radial_step
        if k == len(radii) - 1 and not jitter_outer:
            dr = np.zeros(n_ring)
        dt = rng.uniform(-1.0, 1.0, n_ring) * jitter * arc_step / r
        rr, tt = r + dr, theta + dt
        pts.append(np.column_stack([rr * np.cos(tt), rr * np.sin(tt)]))
    return np.vstack(pts)


def radial_mesh(
    kind: str,
    *,
    r_max: float,
    top: float,
    botm: list[float],
    r_fine: float = 1.0,
    growth: float = 1.2,
    jitter: float = 0.4,
    seed: int = DEFAULT_SEED,
) -> DisvMesh:
    """A disc around the origin, fine at the center and coarsening geometrically (v2)."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}, got {kind!r}")
    pts = radial_seeds(r_fine=r_fine, r_max=r_max, growth=growth, jitter=jitter, seed=seed)
    if kind == "triangle":
        from scipy.spatial import Delaunay
        from shapely.geometry import Polygon

        tri = Delaunay(pts)
        used = np.unique(tri.simplices)
        if used.size != len(pts):
            raise ValueError("Delaunay dropped seed points; the jitter produced a degenerate set")
        grid = Grid(
            vertices=pts,
            cells=tri.simplices.astype(np.int64),
            centres=pts[tri.simplices].mean(axis=1),
            engine="triangle",
        )
        polygons = [Polygon(pts[s]) for s in tri.simplices]
        return _finish(kind, grid, top, botm, polygons)
    from shapely.geometry import Point

    r_last = float(np.hypot(pts[:, 0], pts[:, 1]).max())
    clip = Point(0.0, 0.0).buffer(r_last * (1.0 + 0.5 * (growth - 1.0)), quad_segs=64)
    grid, polygons = _voronoi_grid(pts, clip)
    return _finish(kind, grid, top, botm, polygons)


# -- Validation-grid meshes -----------------------------------------------------------


def box_grid(engine: str, lx: float, ly: float, h: float, x0: float = 0.0, y0: float = 0.0) -> Grid:
    """A mesh of cell size ``h`` over the box ``[x0, x0+lx] x [y0, y0+ly]``, one engine.

    ``regular`` is the structured grid of the box, ``triangle`` its split: each square is
    cut into two triangles along a checkerboard diagonal, so a 1D strip case stays uniform
    in y and a side cell centroid sits a third of a cell inside the face. ``voronoi`` is
    the Voronoi dual of a square lattice of pitch h whose seeds sit on the box faces, so a
    boundary cell is centred on the face.
    """
    from hydromodpy.mesh.regular import quad_grid

    ncol = max(1, round(lx / h))
    nrow = max(1, round(ly / h))
    dx, dy = lx / ncol, ly / nrow
    if engine == "regular":
        vertices, cells = quad_grid(nrow, ncol, dx, dy, x0, y0)
        return Grid(
            vertices=vertices,
            cells=cells,
            centres=vertices[cells].mean(axis=1),
            engine="regular",
            shape=(nrow, ncol),
            crs="EPSG:2154",
        )
    vertices, quads = quad_grid(nrow, ncol, dx, dy, x0, y0)
    if engine == "triangle":
        cells = []
        for j, (nw, ne, se, sw) in enumerate(quads):
            if (j + j // ncol) % 2 == 0:  # diagonal west-northEast
                cells.append((sw, se, ne))
                cells.append((sw, ne, nw))
            else:  # diagonal south-north
                cells.append((sw, se, nw))
                cells.append((se, ne, nw))
        cells = np.asarray(cells, dtype=np.int64)
        return Grid(
            vertices=vertices,
            cells=cells,
            centres=vertices[cells].mean(axis=1),
            engine="triangle",
            crs="EPSG:2154",
        )
    if engine == "voronoi":
        from shapely.geometry import Polygon

        seeds = np.asarray(
            [(x0 + i * dx, y0 + j * dy) for j in range(nrow + 1) for i in range(ncol + 1)],
            dtype=float,
        )
        domain = Polygon([(x0, y0), (x0 + lx, y0), (x0 + lx, y0 + ly), (x0, y0 + ly)])
        grid, _ = _voronoi_grid(seeds, domain)
        return Grid(
            vertices=grid.vertices,
            cells=grid.cells,
            centres=grid.centres,
            engine="voronoi",
            crs="EPSG:2154",
        )
    raise ValueError(f"engine must be regular, triangle or voronoi, got {engine!r}")


def disc_grid(engine: str, radius: float, h: float, cx: float = 0.0, cy: float = 0.0) -> Grid:
    """Concentric-ring mesh of cell size ``h`` (m) over a circular island of radius ``radius`` (m).

    Nodes lie on concentric rings spaced by ``h * sqrt(3) / 2`` with one ring on the
    coastline ``r = radius`` and one ocean ring outside it, staggered by half an angular
    step per ring. ``triangle`` returns the near-equilateral Delaunay triangulation (so
    two-point flux lines stay nearly normal to edges); ``voronoi`` returns its Voronoi
    dual clipped outside the ocean ring, so each radial ring sits at one exact radius.
    """
    ring_spacing = h * float(np.sqrt(3.0)) / 2.0
    n_rings = max(1, round(radius / ring_spacing))
    radii = [radius * k / n_rings for k in range(1, n_rings + 1)] + [radius + ring_spacing]
    points = [(cx, cy)]
    for ring_idx, r in enumerate(radii):
        n_nodes = max(6, round(2.0 * np.pi * r / h))
        theta = 2.0 * np.pi * (np.arange(n_nodes) + 0.5 * (ring_idx % 2)) / n_nodes
        points.extend(zip(cx + r * np.cos(theta), cy + r * np.sin(theta)))
    vertices = np.asarray(points, dtype=float)
    if engine == "triangle":
        from scipy.spatial import Delaunay

        cells = Delaunay(vertices).simplices.astype(np.int64)
        return Grid(
            vertices=vertices,
            cells=cells,
            centres=vertices[cells].mean(axis=1),
            engine="triangle",
            crs="EPSG:2154",
        )
    if engine == "voronoi":
        from shapely.geometry import Point

        clip = Point(cx, cy).buffer(radius + 1.5 * ring_spacing, quad_segs=64)
        grid, _ = _voronoi_grid(vertices, clip)
        return Grid(
            vertices=grid.vertices,
            cells=grid.cells,
            centres=grid.centres,
            engine="voronoi",
            crs="EPSG:2154",
        )
    raise ValueError(f"disc_grid engine must be triangle or voronoi, got {engine!r}")


def boundary_sides(grid: Grid) -> dict[str, np.ndarray]:
    """The cells that own a boundary edge on each side of the vertex box, west/east/south/north."""
    geo = geometry(grid)
    edge = geo.edge_cells
    mid = geo.edge_midpoint
    bnd = edge[:, 1] < 0
    verts = np.asarray(grid.vertices, dtype=float)
    xmin, xmax = verts[:, 0].min(), verts[:, 0].max()
    ymin, ymax = verts[:, 1].min(), verts[:, 1].max()
    tol = 1e-9 * max(xmax - xmin, ymax - ymin, 1.0)
    mx, my = mid[bnd, 0], mid[bnd, 1]
    cells = edge[bnd, 0].astype(int)
    return {
        side: cells[mask]
        for side, mask in (
            ("west", np.isclose(mx, xmin, rtol=0.0, atol=tol)),
            ("east", np.isclose(mx, xmax, rtol=0.0, atol=tol)),
            ("south", np.isclose(my, ymin, rtol=0.0, atol=tol)),
            ("north", np.isclose(my, ymax, rtol=0.0, atol=tol)),
        )
        if mask.any()
    }


def one_layer_model(
    grid: Grid,
    *,
    ground: np.ndarray | float,
    bottom: float,
    K: np.ndarray | float,
    Sy: float = 0.1,
    Ss: float = 1e-10,
    recharge: float | np.ndarray = 0.0,
    time,
    initial,
    boundaries: tuple = (),
):
    """Build a single-layer ``Model`` over ``grid`` in SI units (m, s, m/s)."""
    from hydromodpy.model import Model
    from hydromodpy.model.column import Column

    n = grid.n_cells
    ground_arr = np.broadcast_to(np.asarray(ground, dtype=float), (n,)).copy()
    k_arr = np.broadcast_to(np.asarray(K, dtype=float), (1, n)).copy()
    column = Column(
        ground=ground_arr,
        top=ground_arr.copy(),
        botm=np.full((1, n), float(bottom)),
        idomain=np.ones((1, n), dtype=np.int32),
    )
    nper = int(time.ends.size)
    recharge_arr = np.broadcast_to(np.asarray(recharge, dtype=float), (nper, n)).copy()
    return Model(
        grid=grid,
        column=column,
        ground=ground_arr,
        K=k_arr,
        K33=None,
        Sy=np.full((1, n), float(Sy)),
        Ss=np.full((1, n), float(Ss)),
        time=time,
        recharge=recharge_arr,
        initial=initial,
        boundaries=boundaries,
    )


def steady_time(days: float = 1.0):
    """Build a single steady ``TimeAxis`` period of ``days`` days."""
    from hydromodpy.time import TimeAxis

    t0 = np.datetime64("2003-01-01T00:00:00", "s")
    return TimeAxis(
        start=t0,
        ends=np.array([t0 + np.timedelta64(int(round(days * 86400)), "s")], dtype="datetime64[s]"),
        steady=np.array([True]),
        nstp=np.ones(1, dtype=np.int64),
        tsmult=np.ones(1),
    )


def stepped_time(period_s: float, nper: int, nstp: int = 1):
    """Build ``nper`` transient ``TimeAxis`` periods of ``period_s`` s with ``nstp`` steps each."""
    from hydromodpy.time import TimeAxis

    t0 = np.datetime64("2003-01-01T00:00:00", "s")
    ends = t0 + (np.arange(1, nper + 1) * int(round(period_s))).astype("timedelta64[s]")
    return TimeAxis(
        start=t0,
        ends=np.asarray(ends, dtype="datetime64[s]"),
        steady=np.zeros(nper, dtype=bool),
        nstp=np.full(nper, int(nstp), dtype=np.int64),
        tsmult=np.ones(nper),
    )


def fixed_head_bc(name: str, where: str, cells: np.ndarray, head: float, nper: int = 1):
    """Build a single-layer ``FixedHead`` boundary holding ``head`` (m) on ``cells``."""
    from hydromodpy.model.boundaries import FixedHead

    cells_arr = np.asarray(cells, dtype=np.int64)
    return FixedHead(
        name=name,
        where=where,
        layers=np.zeros(cells_arr.size, dtype=np.int64),
        cells=cells_arr,
        head=np.full((nper, cells_arr.size), float(head)),
    )


def strip_errors(
    grid: Grid,
    h: float,
    times: np.ndarray,
    heads: np.ndarray,
    exact,
    lx: float,
    ly: float,
    x0: float = 0.0,
    y0: float = 0.0,
) -> dict[str, float]:
    """Compute head profile errors (m) on a 1D strip of size ``lx x ly`` binned at ``h``.

    Evaluates ``exact(x, times, west_x, east_x)`` at every cell centroid, posed at the mean
    x of the held west and east boundary cells, then bins residuals onto ``(nrow, ncol)``
    cells so the comparison isolates discretization error from column-averaging quadrature.
    """
    ncol, nrow = max(1, round(lx / h)), max(1, round(ly / h))
    dx, dy = lx / ncol, ly / nrow
    centres = np.asarray(grid.centres, dtype=float)
    col = np.clip(((centres[:, 0] - x0) / dx).astype(int), 0, ncol - 1)
    row = np.clip(((centres[:, 1] - y0) / dy).astype(int), 0, nrow - 1)
    idx = row * ncol + col
    counts = np.bincount(idx, minlength=nrow * ncol).reshape(nrow, ncol)
    sides = boundary_sides(grid)
    west_x = float(np.mean(centres[sides["west"], 0])) if "west" in sides else x0
    east_x = float(np.mean(centres[sides["east"], 0])) if "east" in sides else x0 + lx
    exact_cells = np.asarray(
        exact(
            np.clip(centres[:, 0], west_x, east_x), np.asarray(times, dtype=float), west_x, east_x
        ),
        dtype=float,
    )
    nt, denom = heads.shape[0], np.maximum(counts, 1)
    field = np.stack(
        [
            np.bincount(idx, weights=heads[k], minlength=nrow * ncol).reshape(nrow, ncol) / denom
            for k in range(nt)
        ]
    )
    res_field = np.stack(
        [
            np.bincount(idx, weights=heads[k] - exact_cells[k], minlength=nrow * ncol).reshape(
                nrow, ncol
            )
            / denom
            for k in range(nt)
        ]
    )
    for r in range(nrow):  # fill empty bins linearly along the row before computing row spread
        empty = counts[r] == 0
        if empty.any() and (~empty).any():
            good = np.flatnonzero(~empty)
            for k in range(nt):
                field[k, r, empty] = np.interp(np.flatnonzero(empty), good, field[k, r, good])
    residual = res_field.mean(axis=1)
    flat = residual.reshape(-1)
    spread = float(np.max(np.std(field, axis=1)))
    if nt == 1:
        return {
            "rms_error": float(np.sqrt(np.mean(flat**2))),
            "max_error": float(np.max(np.abs(flat))),
            "row_spread": spread,
        }
    return {
        "space_time_rmse": float(np.sqrt(np.mean(flat**2))),
        "space_time_max_error": float(np.max(np.abs(flat))),
        "final_profile_rmse": float(np.sqrt(np.mean(residual[-1] ** 2))),
        "final_profile_max_error": float(np.max(np.abs(residual[-1]))),
        "row_spread": spread,
    }


def annular_errors(
    grid: Grid,
    h: float,
    heads: np.ndarray,
    exact_radius,
    cx: float,
    cy: float,
    island_r: float,
    rmax: float,
) -> dict[str, float]:
    """Compute annular RMS, max and azimuthal spread errors (m) up to ``rmax`` (m)."""
    centres = np.asarray(grid.centres, dtype=float)
    radius = np.round(np.hypot(centres[:, 0] - cx, centres[:, 1] - cy), 3)
    land = radius < island_r
    bin_width = 0.5 * h if grid.engine == "voronoi" else 10.0  # one node ring per Voronoi bin
    edges = np.arange(0.0, rmax + bin_width, bin_width)
    residuals, spreads = [], []
    final = heads[-1]
    for k, (lo, hi) in enumerate(zip(edges[:-1], edges[1:])):
        ring = land & (radius >= lo) & (radius < hi if k < len(edges) - 2 else radius <= hi)
        if not ring.any():
            continue
        if grid.engine == "triangle":
            cell_err = final[ring] - exact_radius(radius[ring])
            residuals.append(float(cell_err.mean()))
            spreads.append(float(cell_err.std()))
        else:
            residuals.append(
                float(final[ring].mean() - exact_radius(np.array([radius[ring].mean()]))[0])
            )
            spreads.append(float(final[ring].std()))
    res = np.asarray(residuals)
    return {
        "rms_error": float(np.sqrt(np.mean(res**2))),
        "max_error": float(np.max(np.abs(res))),
        "azimuthal_spread": float(np.max(spreads)),
    }


# -- Oracle comparison --------------------------------------------------------------


def _harvest():
    """The oracle harvest module, loaded from NOTES by absolute path."""
    path = NOTES / "oracle" / "harvest.py"
    spec = importlib.util.spec_from_file_location("hmp_oracle_harvest", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def oracle_snapshots(case: str) -> list[Path]:
    """The ``ws_*`` snapshot folders of one oracle case that hold ``inputs.npz``."""
    folder = ORACLE_PROJECTS / case
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.glob("ws_*") if (p / "inputs.npz").is_file())


def compare_workspace_to_oracle(case: str, workspace: Path, head_file: Path | None = None) -> str:
    """Compare a MODFLOW 6 workspace with the oracle snapshots of ``case``.

    The flopy-read-back arrays and scalars of the workspace (harvest
    ``solver_inputs``, the ``mf6_inputs`` bit of the oracle) must match one
    snapshot exactly, bit for bit. When ``head_file`` is given, its heads must
    match the snapshot within ``HEADS_RTOL`` relative. Returns the name of the
    matched snapshot; skips when the case has no snapshot. The raw file sha256
    of the snapshot manifest is not compared: its first line is the flopy
    "generated at <time>" header, which moves between runs.
    """
    snapshots = oracle_snapshots(case)
    if not snapshots:
        pytest.skip(f"no oracle workspace snapshot for case {case!r}")
    harvest = _harvest()
    arrays, scalars, _digests = harvest.solver_inputs(Path(workspace))
    arrays = {k.replace("/", "|"): v for k, v in arrays.items()}
    scalars = {k.replace("/", "|"): v for k, v in scalars.items()}
    best: tuple[int, Path, list[str]] | None = None
    for snap in snapshots:
        manifest = json.loads((snap / "manifest.json").read_text(encoding="utf-8"))
        problems: list[str] = []
        ref = dict(np.load(snap / "inputs.npz"))
        for key in sorted(set(ref) - set(arrays)):
            problems.append(f"key {key} missing in target")
        for key in sorted(set(arrays) - set(ref)):
            problems.append(f"key {key} only in target")
        for key in sorted(set(ref) & set(arrays)):
            a, b = ref[key], arrays[key]
            same = (
                a.dtype == b.dtype
                and a.shape == b.shape
                and np.array_equal(a, b, equal_nan=np.issubdtype(a.dtype, np.floating))
            )
            if not same:
                problems.append(f"key {key} differs")
        want_scalars = {
            k.replace("/", "|"): v for k, v in manifest.get("solver_scalars", {}).items()
        }
        for key in sorted(set(want_scalars) - set(scalars)):
            problems.append(f"scalar {key} missing in target")
        for key in sorted(set(scalars) - set(want_scalars)):
            problems.append(f"scalar {key} only in target")
        for key in sorted(set(scalars) & set(want_scalars)):
            if scalars[key] != want_scalars[key]:
                problems.append(f"scalar {key} differs")
        score = len(set(ref) & set(arrays)) - len(problems)
        if best is None or score > best[0]:
            best = (score, snap, problems)
    assert best is not None
    score, snap, problems = best
    assert not problems, (
        f"workspace {workspace} matches no oracle snapshot of {case}: "
        f"best {snap.name} (score {score}) problems: {problems[:20]}"
    )
    if head_file is not None and (snap / "outputs.npz").is_file():
        import flopy

        ref_heads = np.load(snap / "outputs.npz")["hds|head"]
        with flopy.utils.HeadFile(head_file) as hds:
            times = hds.get_times()
            got_heads = (
                np.stack([hds.get_data(totim=t) for t in times])
                if len(times) > 1
                else hds.get_data().reshape(1, *ref_heads.shape[1:])
            )
        got_heads = np.asarray(got_heads, dtype=float).reshape(ref_heads.shape)
        peak = float(np.abs(ref_heads).max())
        max_rel = float(
            np.max(np.abs(got_heads - ref_heads) / np.maximum(np.abs(ref_heads), 1e-30))
        )
        assert max_rel <= HEADS_RTOL or float(np.max(np.abs(got_heads - ref_heads))) <= 1e-12 * max(
            peak, 1.0
        ), f"heads of {head_file} differ from {snap.name}: max relative error {max_rel:.3g}"
    return snap.name
