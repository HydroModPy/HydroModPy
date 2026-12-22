"""Property laws for root kernels: `grid.py` (geometry, faces, location) and `time.py` (resampling).

Each law tests an invariant that holds across arbitrary valid inputs rather than repeating the
implementation formula: area conservation and translation/winding invariance on deformed grids,
interior point location round-trips and structured/unstructured agreement, face-graph symmetry
and handshaking, and volume-conserving gap-preserving resampling of observed records.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from hydromodpy import time as hmp_time
from hydromodpy.grid import (
    Grid,
    box_side_of_edges,
    edge_between,
    edge_ids,
    geometry,
    locate,
    neighbours,
)
from hydromodpy.mesh.regular import quad_grid

COORD = st.floats(min_value=-1.0e6, max_value=1.0e6, allow_nan=False, allow_infinity=False)
PITCH = st.floats(min_value=1.0, max_value=500.0, allow_nan=False, allow_infinity=False)
SHIFT = st.floats(min_value=-1.0e6, max_value=1.0e6, allow_nan=False, allow_infinity=False)
RATE = st.floats(min_value=-1.0e3, max_value=1.0e3, allow_nan=False, allow_infinity=False)


def _perturbed_quad_grid(
    nrow: int,
    ncol: int,
    dx: float,
    dy: float,
    x0: float,
    y0: float,
    jitter: np.ndarray | None = None,
    *,
    engine: str = "catchment",
) -> Grid:
    """Build a structured quad grid, optionally jittering interior vertices inside a safe radius."""
    vertices, cells = quad_grid(nrow, ncol, dx, dy, x0, y0)
    if jitter is not None and nrow > 1 and ncol > 1:
        vertices = vertices.copy()
        nx = ncol + 1
        k = 0
        for r in range(1, nrow):
            for c in range(1, ncol):
                node = r * nx + c
                vertices[node, 0] += jitter[k, 0] * 0.25 * dx
                vertices[node, 1] += jitter[k, 1] * 0.25 * dy
                k += 1
    centres = vertices[cells].mean(axis=1)
    shape = (nrow, ncol) if engine == "regular" else None
    return Grid(vertices=vertices, cells=cells, centres=centres, engine=engine, shape=shape)


def _triangulated_grid(nrow: int, ncol: int, dx: float, dy: float, x0: float, y0: float) -> Grid:
    """Split each cell of a quad grid along its NW-SE diagonal into two triangles."""
    vertices, quads = quad_grid(nrow, ncol, dx, dy, x0, y0)
    tris = np.empty((2 * quads.shape[0], 3), dtype=np.int64)
    tris[0::2] = quads[:, [0, 1, 2]]
    tris[1::2] = quads[:, [0, 2, 3]]
    return Grid(
        vertices=vertices, cells=tris, centres=vertices[tris].mean(axis=1), engine="triangle"
    )


@settings(max_examples=40, deadline=None)
@given(
    nrow=st.integers(1, 5),
    ncol=st.integers(1, 5),
    dx=PITCH,
    dy=PITCH,
    x0=COORD,
    y0=COORD,
    tx=SHIFT,
    ty=SHIFT,
    seed=st.integers(0, 10_000),
)
def test_grid_areas_sum_to_box_and_ignore_translation_and_winding(
    nrow, ncol, dx, dy, x0, y0, tx, ty, seed
):
    n_inner = max(nrow - 1, 0) * max(ncol - 1, 0)
    jitter = np.random.default_rng(seed).uniform(-1.0, 1.0, size=(n_inner, 2))
    grid = _perturbed_quad_grid(nrow, ncol, dx, dy, x0, y0, jitter=jitter)
    geo = geometry(grid)

    box_area = (ncol * dx) * (nrow * dy)
    assert np.all(geo.areas > 0.0)
    # Storing (x0 + dx) in float64 at 1e6 m loses ~2e-10 m (1 ULP), bounding relative area accuracy.
    assert grid.area.sum() == pytest.approx(box_area, rel=1e-9)
    np.testing.assert_allclose(grid.area, geo.areas, rtol=1e-12)

    shift = np.array([tx, ty], dtype=float)
    shifted = Grid(
        vertices=grid.vertices + shift,
        cells=grid.cells,
        centres=grid.centres + shift,
        engine=grid.engine,
    )
    geo_shifted = geometry(shifted)
    np.testing.assert_allclose(geo_shifted.areas, geo.areas, rtol=1e-9)
    np.testing.assert_allclose(
        geo_shifted.area_centroids,
        geo.area_centroids + shift,
        rtol=1e-9,
        atol=1e-7,
    )

    reversed_cells = grid.cells[:, ::-1]
    flipped = Grid(
        vertices=grid.vertices,
        cells=reversed_cells,
        centres=grid.centres,
        engine=grid.engine,
    )
    geo_flipped = geometry(flipped)
    np.testing.assert_allclose(geo_flipped.areas, geo.areas, rtol=1e-12)
    np.testing.assert_allclose(
        geo_flipped.area_centroids, geo.area_centroids, rtol=1e-12, atol=1e-9
    )


@settings(max_examples=40, deadline=None)
@given(
    nrow=st.integers(1, 5),
    ncol=st.integers(1, 5),
    dx=PITCH,
    dy=PITCH,
    x0=COORD,
    y0=COORD,
    tx=SHIFT,
    ty=SHIFT,
    u=st.floats(min_value=0.05, max_value=0.95),
    v=st.floats(min_value=0.05, max_value=0.95),
    seed=st.integers(0, 10_000),
)
def test_grid_locate_round_trips_interior_points_and_agrees_across_engines(
    nrow, ncol, dx, dy, x0, y0, tx, ty, u, v, seed
):
    reg = _perturbed_quad_grid(nrow, ncol, dx, dy, x0, y0, engine="regular")
    poly = Grid(
        vertices=reg.vertices,
        cells=reg.cells,
        centres=reg.centres,
        engine="catchment",
        shape=None,
    )
    n_cells = reg.n_cells
    rng = np.random.default_rng(seed)
    chosen = rng.integers(0, n_cells, size=min(8, n_cells))
    rows, cols = np.divmod(chosen, ncol)
    # Row 0 is at the north of the grid: y runs from y0 + nrow * dy down to y0.
    px = x0 + (cols + u) * dx
    py = y0 + (nrow - rows - v) * dy
    inside_pts = np.column_stack([px, py])

    outside_pts = np.array(
        [
            [x0 - 0.5 * dx, y0 + 0.5 * dy],
            [x0 + (ncol + 0.5) * dx, y0 + 0.5 * dy],
            [x0 + 0.5 * dx, y0 - 0.5 * dy],
            [x0 + 0.5 * dx, y0 + (nrow + 0.5) * dy],
        ]
    )
    pts = np.vstack([inside_pts, outside_pts])
    expected = np.concatenate([chosen, np.full(4, -1, dtype=np.int64)])

    got_reg = locate(reg, pts)
    got_poly = locate(poly, pts)
    np.testing.assert_array_equal(got_reg, expected)
    np.testing.assert_array_equal(got_poly, expected)

    shift = np.array([tx, ty], dtype=float)
    reg_shifted = Grid(
        vertices=reg.vertices + shift,
        cells=reg.cells,
        centres=reg.centres + shift,
        engine="regular",
        shape=reg.shape,
    )
    np.testing.assert_array_equal(locate(reg_shifted, pts + shift), expected)


@settings(max_examples=40, deadline=None)
@given(
    nrow=st.integers(1, 5),
    ncol=st.integers(1, 5),
    dx=PITCH,
    dy=PITCH,
    triangulate=st.booleans(),
)
def test_grid_faces_and_adjacency_are_symmetric_and_satisfy_handshaking(
    nrow, ncol, dx, dy, triangulate
):
    grid = (
        _triangulated_grid(nrow, ncol, dx, dy, 0.0, 0.0)
        if triangulate
        else _perturbed_quad_grid(nrow, ncol, dx, dy, 0.0, 0.0, engine="regular")
    )
    geo = geometry(grid)
    interior = geo.edge_cells[:, 1] >= 0
    boundary = ~interior
    n_interior = int(interior.sum())
    n_boundary = int(boundary.sum())

    if n_interior:
        a = geo.edge_cells[interior, 0]
        b = geo.edge_cells[interior, 1]
        assert np.all((a >= 0) & (a < b) & (b < grid.n_cells))
        np.testing.assert_array_equal(edge_between(grid, a, b), edge_between(grid, b, a))
        assert np.all(edge_between(grid, a, b) >= 0)

    u, v = geo.edge_nodes[:, 0], geo.edge_nodes[:, 1]
    assert np.all(u < v)
    np.testing.assert_array_equal(edge_ids(grid, u, v), edge_ids(grid, v, u))
    np.testing.assert_array_equal(edge_ids(grid, u, v), np.arange(geo.edge_nodes.shape[0]))

    degree_sum = 0
    for cell in range(grid.n_cells):
        nbrs = neighbours(grid, cell)
        degree_sum += int(nbrs.size)
        for other in nbrs.tolist():
            assert cell in neighbours(grid, other)
    assert degree_sum == 2 * n_interior

    arity_sum = int((geo.padded >= 0).sum())
    assert 2 * n_interior + n_boundary == arity_sum

    sides = box_side_of_edges(grid.vertices, u, v)
    assert np.all(sides[boundary] >= 0)
    assert np.all(sides[interior] == -1)


@settings(max_examples=40, deadline=None)
@given(
    step_days=st.sampled_from([1, 2, 3, 4, 6]),
    values=st.lists(RATE, min_size=12, max_size=12),
    scale=st.floats(min_value=-10.0, max_value=10.0, allow_nan=False, allow_infinity=False),
    gap_period=st.integers(0, 1),
)
def test_observed_on_periods_mean_conserves_volume_and_keeps_gaps(
    step_days, values, scale, gap_period
):
    assume(abs(scale) > 1e-3)
    axis = hmp_time.axis("2020-01-01", "2020-01-12", step_days, "day")
    starts = hmp_time.starts(axis)
    ends = axis.ends
    dt = hmp_time.lengths(axis)
    stamps = pd.date_range("2020-01-01", periods=12, freq="D")
    daily = np.asarray(values, dtype=float)

    resampled = hmp_time.observed_on_periods(starts, ends, stamps, daily, "mean")
    assert np.all(np.isfinite(resampled))
    # Volume conservation: integral over resampled steps equals integral over daily record.
    volume_out = float(np.dot(resampled, dt))
    volume_in = float(np.sum(daily) * 86400.0)
    atol = 1e-9 * max(1.0, float(np.sum(np.abs(daily))) * 86400.0)
    assert volume_out == pytest.approx(volume_in, rel=1e-11, abs=atol)

    # Linearity: scaling the input scales the resampled values identically.
    scaled = hmp_time.observed_on_periods(starts, ends, stamps, scale * daily, "mean")
    np.testing.assert_allclose(scaled, scale * resampled, rtol=1e-11, atol=1e-11)

    # Gap preservation: clearing all daily samples of one period keeps that period NaN
    # without altering any untouched period.
    n_periods = ends.size
    target = gap_period % n_periods
    gapped = daily.copy()
    gapped[target * step_days : (target + 1) * step_days] = np.nan
    out_gapped = hmp_time.observed_on_periods(starts, ends, stamps, gapped, "mean")
    assert np.isnan(out_gapped[target])
    untouched = np.arange(n_periods) != target
    np.testing.assert_allclose(out_gapped[untouched], resampled[untouched], rtol=1e-12, atol=1e-12)
