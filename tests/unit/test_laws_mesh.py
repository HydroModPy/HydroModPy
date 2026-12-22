"""Property laws for `hydromodpy/mesh/`: `cells.py` (area fractions, zonal top, cuts) and `quality.py`.

Each test checks a geometric or conservation invariant: area-weighted conservation and disjoint
additivity of `cell_area_fraction`, shift equivariance and thickness floor of `zonal_top`,
cut symmetry and bipartition of `components_without`, and translation/scale invariance and bounds
of the dimensionless mesh quality measures.
"""

from __future__ import annotations

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from shapely.geometry import box

from hydromodpy.grid import Grid, geometry
from hydromodpy.mesh.cells import cell_area_fraction, components_without, zonal_top
from hydromodpy.mesh.quality import cell_angle_range, edge_nonorthogonality, quality
from hydromodpy.mesh.regular import quad_grid

PITCH = st.floats(min_value=5.0, max_value=200.0, allow_nan=False, allow_infinity=False)
ORIGIN = st.floats(min_value=1.0e5, max_value=9.0e5, allow_nan=False, allow_infinity=False)
SHIFT = st.floats(min_value=-5.0e5, max_value=5.0e5, allow_nan=False, allow_infinity=False)
SCALE = st.floats(min_value=0.1, max_value=100.0, allow_nan=False, allow_infinity=False)


def _regular_grid(
    nrow: int,
    ncol: int,
    dx: float,
    dy: float,
    x0: float = 0.0,
    y0: float = 0.0,
    *,
    crs: str | None = "EPSG:2154",
) -> Grid:
    vertices, cells = quad_grid(nrow, ncol, dx, dy, x0, y0)
    return Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine="regular",
        shape=(nrow, ncol),
        crs=crs,
    )


def _perturbed_grid(nrow: int, ncol: int, dx: float, dy: float, seed: int) -> Grid:
    """Convex quad grid with perturbed interior vertices and slightly offset centres."""
    vertices, cells = quad_grid(nrow, ncol, dx, dy, 0.0, 0.0)
    vertices = vertices.copy()
    rng = np.random.default_rng(seed)
    nx = ncol + 1
    for r in range(1, nrow):
        for c in range(1, ncol):
            node = r * nx + c
            vertices[node, 0] += rng.uniform(-0.2, 0.2) * dx
            vertices[node, 1] += rng.uniform(-0.2, 0.2) * dy
    centres = vertices[cells].mean(axis=1) + rng.uniform(-0.05, 0.05, size=(cells.shape[0], 2)) * [
        dx,
        dy,
    ]
    return Grid(
        vertices=vertices, cells=cells, centres=centres, engine="catchment", crs="EPSG:2154"
    )


@settings(max_examples=30, deadline=None)
@given(
    nrow=st.integers(2, 4),
    ncol=st.integers(2, 4),
    dx=PITCH,
    dy=PITCH,
    x0=ORIGIN,
    y0=ORIGIN,
    rx0=st.floats(min_value=-0.2, max_value=0.6),
    rx1=st.floats(min_value=0.65, max_value=1.2),
    ry0=st.floats(min_value=-0.2, max_value=0.6),
    ry1=st.floats(min_value=0.65, max_value=1.2),
    split=st.floats(min_value=0.15, max_value=0.85),
    vertical=st.booleans(),
)
def test_cell_area_fraction_conserves_area_and_is_additive_on_disjoint_parts(
    nrow, ncol, dx, dy, x0, y0, rx0, rx1, ry0, ry1, split, vertical
):
    grid = _regular_grid(nrow, ncol, dx, dy, x0, y0)
    width, height = ncol * dx, nrow * dy
    grid_box = box(x0, y0, x0 + width, y0 + height)
    ax0, ax1 = x0 + rx0 * width, x0 + rx1 * width
    ay0, ay1 = y0 + ry0 * height, y0 + ry1 * height
    whole = box(ax0, ay0, ax1, ay1)
    if vertical:
        cut = ax0 + split * (ax1 - ax0)
        part_a, part_b = box(ax0, ay0, cut, ay1), box(cut, ay0, ax1, ay1)
    else:
        cut = ay0 + split * (ay1 - ay0)
        part_a, part_b = box(ax0, ay0, ax1, cut), box(ax0, cut, ax1, ay1)

    frac = cell_area_fraction(grid, [whole], geometry_crs="EPSG:2154")
    frac_a = cell_area_fraction(grid, [part_a], geometry_crs="EPSG:2154")
    frac_b = cell_area_fraction(grid, [part_b], geometry_crs="EPSG:2154")

    assert np.all((frac >= 0.0) & (frac <= 1.0))
    covered_area = float(np.dot(frac, grid.area))
    expected_area = float(grid_box.intersection(whole).area)
    assert covered_area == pytest.approx(expected_area, rel=1e-11, abs=1e-9)
    # Disjoint parts that partition `whole` sum to `whole` cell by cell.
    np.testing.assert_allclose(frac_a + frac_b, frac, rtol=1e-11, atol=1e-12)


@settings(max_examples=40, deadline=None)
@given(
    n_cells=st.integers(2, 6),
    dz=st.floats(min_value=-500.0, max_value=500.0, allow_nan=False, allow_infinity=False),
    min_thick=st.floats(min_value=0.05, max_value=5.0, allow_nan=False, allow_infinity=False),
    hill_stat=st.sampled_from(["mean", "median", "min", "max", "p10", "p25"]),
    seed=st.integers(0, 10_000),
)
def test_zonal_top_respects_shift_invariance_bounds_and_thickness_floor(
    n_cells, dz, min_thick, hill_stat, seed
):
    rng = np.random.default_rng(seed)
    # Four pixels per cell so every cell clears min_pixels=3 unless masked out.
    labels = np.repeat(np.arange(n_cells, dtype=np.int32), 4).reshape(n_cells, 4)
    dem = rng.uniform(10.0, 20.0, size=(n_cells, 4))
    centroid_top = dem.mean(axis=1)
    bottom = rng.uniform(5.0, 18.0, size=n_cells)
    channel_mask = np.zeros((n_cells, 4), dtype=bool)
    channel_mask[0, 1] = True
    dem[0, 1] = float(dem[0].min()) - 2.5

    transform = (1.0, 0.0, 0.0, 0.0, -1.0, float(n_cells))
    res = zonal_top(
        labels=labels,
        dem=dem,
        transform=transform,
        out_shape=dem.shape,
        centroid_top=centroid_top,
        channel_mask=channel_mask,
        hillslope_stat=hill_stat,
        channel_stat="min",
        min_pixels=3,
        spike_guard_tol_m=5.0,
        bottom=bottom,
        min_thickness_m=min_thick,
    )
    # Every active cell stays above bottom + min_thickness_m.
    assert np.all(res.top >= bottom + min_thick - 1e-12)
    assert res.is_channel[0] and not res.is_channel[1:].any()

    # Vertical translation equivariance: shifting DEM, centroid_top and bottom by dz shifts top by dz.
    shifted = zonal_top(
        labels=labels,
        dem=dem + dz,
        transform=transform,
        out_shape=dem.shape,
        centroid_top=centroid_top + dz,
        channel_mask=channel_mask,
        hillslope_stat=hill_stat,
        channel_stat="min",
        min_pixels=3,
        spike_guard_tol_m=5.0,
        bottom=bottom + dz,
        min_thickness_m=min_thick,
    )
    np.testing.assert_allclose(shifted.top, res.top + dz, rtol=1e-11, atol=1e-11)
    np.testing.assert_array_equal(shifted.used_zonal, res.used_zonal)

    # Constant DEM above the thickness floor reproduces that exact constant on every cell.
    flat_level = float(bottom.max()) + min_thick + 10.0
    flat = zonal_top(
        labels=labels,
        dem=np.full_like(dem, flat_level),
        transform=transform,
        out_shape=dem.shape,
        centroid_top=np.full(n_cells, flat_level),
        channel_mask=channel_mask,
        hillslope_stat=hill_stat,
        channel_stat="min",
        min_pixels=3,
        bottom=bottom,
        min_thickness_m=min_thick,
    )
    np.testing.assert_allclose(flat.top, flat_level, rtol=1e-12, atol=1e-12)


@settings(max_examples=40, deadline=None)
@given(
    nrow=st.integers(2, 6),
    ncol=st.integers(2, 6),
    cut_col=st.integers(0, 4),
)
def test_components_without_is_symmetric_and_a_full_cut_splits_the_grid(nrow, ncol, cut_col):
    cut_col = cut_col % (ncol - 1)
    grid = _regular_grid(nrow, ncol, 10.0, 10.0)
    geo = geometry(grid)

    whole = components_without(geo, np.empty(0, dtype=np.int64), np.empty(0, dtype=np.int64))
    assert np.unique(whole).size == 1

    rows = np.arange(nrow, dtype=np.int64)
    left = rows * ncol + cut_col
    right = left + 1
    labels_ab = components_without(geo, left, right)
    labels_ba = components_without(geo, right, left)

    assert np.unique(labels_ab).size == 2
    np.testing.assert_array_equal(labels_ab, labels_ba)

    col_of_cell = np.arange(nrow * ncol) % ncol
    west = col_of_cell <= cut_col
    assert np.unique(labels_ab[west]).size == 1
    assert np.unique(labels_ab[~west]).size == 1
    assert labels_ab[west][0] != labels_ab[~west][0]


@settings(max_examples=30, deadline=None)
@given(
    nrow=st.integers(2, 4),
    ncol=st.integers(2, 4),
    dx=PITCH,
    dy=PITCH,
    tx=SHIFT,
    ty=SHIFT,
    scale=SCALE,
    seed=st.integers(0, 10_000),
)
def test_mesh_quality_is_bounded_and_invariant_to_translation_and_scale(
    nrow, ncol, dx, dy, tx, ty, scale, seed
):
    grid = _perturbed_grid(nrow, ncol, dx, dy, seed)
    geo = geometry(grid)

    interior = geo.edge_cells[:, 1] >= 0
    angles = edge_nonorthogonality(grid.centres, grid.vertices, geo, interior)
    valid_angles = angles[~np.isnan(angles)]
    assert np.all((valid_angles >= 0.0) & (valid_angles <= 90.0 + 1e-12))

    min_ang, max_ang = cell_angle_range(geo.padded, grid.vertices)
    assert np.all((min_ang > 0.0) & (min_ang <= max_ang) & (max_ang < 180.0))

    qa = quality(grid)
    assert qa.neighbour_ratio["p50"] >= 1.0 - 1e-12
    assert qa.bisection_offset["max"] >= 0.0
    assert qa.n_concave_cells == 0

    shift = np.array([tx, ty], dtype=float)
    transformed = Grid(
        vertices=grid.vertices * scale + shift,
        cells=grid.cells,
        centres=grid.centres * scale + shift,
        engine=grid.engine,
        crs=grid.crs,
    )
    qa_t = quality(transformed)

    assert qa_t.area_sum_m2 == pytest.approx(qa.area_sum_m2 * scale**2, rel=1e-10)
    for key in ("p5", "p50", "p95"):
        assert qa_t.size_quantiles_m[key] == pytest.approx(
            qa.size_quantiles_m[key] * scale, rel=1e-10
        )
    for key in ("p50", "p95", "max"):
        assert qa_t.neighbour_ratio[key] == pytest.approx(qa.neighbour_ratio[key], rel=1e-10)
        assert qa_t.center_offset[key] == pytest.approx(qa.center_offset[key], rel=1e-9, abs=1e-9)
        assert qa_t.nonorthogonality_deg[key] == pytest.approx(
            qa.nonorthogonality_deg[key], rel=1e-8, abs=1e-7
        )
        assert qa_t.bisection_offset[key] == pytest.approx(
            qa.bisection_offset[key], rel=1e-8, abs=1e-8
        )
        assert qa_t.max_angle_deg[key] == pytest.approx(qa.max_angle_deg[key], rel=1e-8, abs=1e-7)
    for key in ("min", "p50"):
        assert qa_t.min_angle_deg[key] == pytest.approx(qa.min_angle_deg[key], rel=1e-8, abs=1e-7)
    assert qa_t.n_concave_cells == qa.n_concave_cells
