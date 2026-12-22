"""Property laws for `hydromodpy/terrain/routing.py`.

Each law tests a structural or physical invariant of the steepest-descent graph, release
accumulation and downslope distances: acyclicity and vertical shift invariance of the receiver
graph, downstream growth and total conservation plus linearity of accumulation, invariance to
cell renumbering, and Euclidean lower bound, scale equivariance and target monotonicity of
downslope distances.
"""

from __future__ import annotations

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from hydromodpy.mesh.regular import quad_grid
from hydromodpy.terrain.routing import (
    accumulate_on_downhill_graph,
    build_downhill_graph,
    build_downslope_metric,
    downslope_distance_to_mask,
    route_release_to_discharge,
    upstream_area,
)

ELEV = st.floats(min_value=-100.0, max_value=2000.0, allow_nan=False, allow_infinity=False)
RELEASE = st.floats(min_value=0.0, max_value=500.0, allow_nan=False, allow_infinity=False)
SCALE = st.floats(min_value=0.1, max_value=50.0, allow_nan=False, allow_infinity=False)


def _quad_arrays(nrow: int, ncol: int, dx: float = 10.0, dy: float = 10.0):
    vertices, cells = quad_grid(nrow, ncol, dx, dy, 0.0, 0.0)
    centres = vertices[cells].mean(axis=1)
    return vertices, cells, centres


@settings(max_examples=40, deadline=None)
@given(
    nrow=st.integers(2, 5),
    ncol=st.integers(2, 5),
    dz=st.floats(min_value=-1.0e4, max_value=1.0e4, allow_nan=False, allow_infinity=False),
    seed=st.integers(0, 10_000),
)
def test_downhill_graph_is_acyclic_monotone_and_shift_invariant(nrow, ncol, dz, seed):
    rng = np.random.default_rng(seed)
    n = nrow * ncol
    _, cells, centres = _quad_arrays(nrow, ncol)
    # Round to 1e-3 m so realistic ties and flats appear alongside strict slopes.
    surface = np.round(rng.uniform(0.0, 100.0, size=n), 3)
    inactive = rng.random(n) < 0.15
    if inactive.all():
        inactive[0] = False

    graph = build_downhill_graph(surface, cells, centroids=centres, inactive_mask=inactive)
    active = graph.active
    assert np.array_equal(active, ~inactive)

    # Every routed edge strictly descends and terminates without a cycle.
    donors = np.flatnonzero(graph.downstream >= 0)
    receivers = graph.downstream[donors]
    assert np.all(active[donors]) and np.all(active[receivers])
    assert np.all(surface[receivers] < surface[donors])

    for start in np.flatnonzero(active).tolist():
        seen = {start}
        cur = int(graph.downstream[start])
        while cur >= 0:
            assert cur not in seen
            seen.add(cur)
            cur = int(graph.downstream[cur])

    # Topological order: every active donor precedes its receiver in graph.order.
    rank = np.full(n, -1, dtype=int)
    rank[graph.order] = np.arange(graph.order.size)
    assert np.all(rank[donors] < rank[receivers])

    # Vertical translation invariance: adding a constant offset leaves receivers unchanged.
    shifted = build_downhill_graph(surface + dz, cells, centroids=centres, inactive_mask=inactive)
    np.testing.assert_array_equal(shifted.downstream, graph.downstream)


@settings(max_examples=40, deadline=None)
@given(
    nrow=st.integers(2, 5),
    ncol=st.integers(2, 5),
    factor=st.floats(min_value=0.0, max_value=25.0, allow_nan=False, allow_infinity=False),
    seed=st.integers(0, 10_000),
)
def test_accumulation_conserves_total_release_grows_downstream_and_is_linear(
    nrow, ncol, factor, seed
):
    rng = np.random.default_rng(seed)
    n = nrow * ncol
    _, cells, centres = _quad_arrays(nrow, ncol)
    surface = rng.uniform(0.0, 100.0, size=n)
    q1 = rng.uniform(0.0, 50.0, size=n)
    q2 = rng.uniform(0.0, 50.0, size=n)

    graph = build_downhill_graph(surface, cells, centroids=centres)
    acc1 = accumulate_on_downhill_graph(graph, q1)
    acc2 = accumulate_on_downhill_graph(graph, q2)
    acc_sum = accumulate_on_downhill_graph(graph, q1 + q2)
    acc_scaled = accumulate_on_downhill_graph(graph, factor * q1)

    # Monotone growth along every directed link.
    donors = np.flatnonzero(graph.downstream >= 0)
    receivers = graph.downstream[donors]
    assert np.all(acc1[receivers] >= acc1[donors] + q1[receivers] - 1e-11)

    # Global mass conservation: sum over all outlets equals total active release.
    outlets = graph.active & (graph.downstream < 0)
    assert outlets.any()
    assert float(acc1[outlets].sum()) == pytest.approx(float(q1[graph.active].sum()), rel=1e-12)

    # Linearity on non-negative sources.
    np.testing.assert_allclose(acc_sum, acc1 + acc2, rtol=1e-12, atol=1e-12)
    np.testing.assert_allclose(acc_scaled, factor * acc1, rtol=1e-12, atol=1e-12)

    # Single-outlet sloped plane: the outlet receives the whole catchment area and share == 1.
    rows, cols = np.divmod(np.arange(n), ncol)
    sloped = 10.0 * rows + 3.0 * cols + rng.uniform(0.0, 0.2, size=n)
    single_graph = build_downhill_graph(sloped, cells, centroids=centres)
    areas = rng.uniform(1.0, 20.0, size=n)
    mask = np.ones(n, dtype=bool)
    up = upstream_area(areas, single_graph, catchment_mask=mask)
    assert up.m2[0] == pytest.approx(float(areas.sum()), rel=1e-12)
    assert up.largest_drainable_share == pytest.approx(1.0, rel=1e-12)

    routed = route_release_to_discharge(q1, single_graph, catchment_mask=mask)
    assert routed[0] == pytest.approx(float(q1.sum()), rel=1e-12)


@settings(max_examples=40, deadline=None)
@given(
    nrow=st.integers(2, 4),
    ncol=st.integers(2, 4),
    seed=st.integers(0, 10_000),
)
def test_accumulation_is_invariant_to_cell_renumbering(nrow, ncol, seed):
    rng = np.random.default_rng(seed)
    n = nrow * ncol
    _, cells, centres = _quad_arrays(nrow, ncol)
    # Distinct elevations avoid tie-breaking dependence on cell id.
    surface = np.arange(n, dtype=float)
    rng.shuffle(surface)
    release = rng.uniform(0.0, 10.0, size=n)

    graph = build_downhill_graph(surface, cells, centroids=centres)
    acc = accumulate_on_downhill_graph(graph, release)

    # Permute cell numbering: new cell i corresponds to old cell perm[i].
    perm = rng.permutation(n)
    inv_perm = np.empty(n, dtype=int)
    inv_perm[perm] = np.arange(n)

    graph_p = build_downhill_graph(surface[perm], cells[perm], centroids=centres[perm])
    acc_p = accumulate_on_downhill_graph(graph_p, release[perm])

    expected_down = np.where(graph.downstream[perm] >= 0, inv_perm[graph.downstream[perm]], -1)
    np.testing.assert_array_equal(graph_p.downstream, expected_down)
    np.testing.assert_allclose(acc_p, acc[perm], rtol=1e-12, atol=1e-12)


@settings(max_examples=40, deadline=None)
@given(
    nrow=st.integers(2, 5),
    ncol=st.integers(2, 5),
    dx=st.floats(min_value=2.0, max_value=100.0, allow_nan=False, allow_infinity=False),
    dy=st.floats(min_value=2.0, max_value=100.0, allow_nan=False, allow_infinity=False),
    scale=SCALE,
    diagonal=st.booleans(),
    seed=st.integers(0, 10_000),
)
def test_downslope_distance_respects_euclidean_bound_scale_and_target_monotonicity(
    nrow, ncol, dx, dy, scale, diagonal, seed
):
    rng = np.random.default_rng(seed)
    n = nrow * ncol
    _, cells, centres = _quad_arrays(nrow, ncol, dx=dx, dy=dy)
    rows, cols = np.divmod(np.arange(n), ncol)
    surface = 10.0 * rows + 3.0 * cols + rng.uniform(0.0, 0.2, size=n)

    metric = build_downslope_metric(surface, cells, centroids=centres, diagonal_neighbors=diagonal)
    graph = metric.graph

    # Single-cell target at the global outlet (cell 0).
    t1 = np.zeros(n, dtype=bool)
    t1[0] = True
    d1 = downslope_distance_to_mask(metric, t1)

    assert d1[0] == 0.0
    assert np.all(np.isfinite(d1)) and np.all(d1 >= 0.0)
    # Path length is at least the straight-line Euclidean distance to the target cell.
    euclid = np.hypot(*(centres - centres[0]).T)
    assert np.all(d1 >= euclid - 1e-11)
    # Exact Bellman recursion along every non-target routed edge.
    non_target = np.flatnonzero(~t1 & (graph.downstream >= 0))
    np.testing.assert_allclose(
        d1[non_target],
        metric.edge_length[non_target] + d1[graph.downstream[non_target]],
        rtol=1e-12,
        atol=1e-12,
    )

    # Enlarging the target mask can only shorten or preserve every downslope distance.
    extra = rng.random(n) < 0.3
    t2 = t1 | extra
    d2 = downslope_distance_to_mask(metric, t2)
    assert np.all(d2[t2] == 0.0)
    assert np.all(d2 <= d1 + 1e-12)

    # Scaling coordinates by `scale` scales every downslope distance by `scale`.
    scaled_metric = build_downslope_metric(
        surface, cells, centroids=centres * scale, diagonal_neighbors=diagonal
    )
    d1_scaled = downslope_distance_to_mask(scaled_metric, t1)
    np.testing.assert_allclose(d1_scaled, scale * d1, rtol=1e-11, atol=1e-11)
