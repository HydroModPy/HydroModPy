"""Laws of the heads rule on small synthetic valleys.

Two regular quad-mesh benches of 10 m cells (CRS EPSG:2154):
- a single V-shaped valley sloping south along column 3, where every receiver is known by hand;
- a Y-shaped valley with two tributaries (columns 2 and 6) joining column 4 at row 5.

The tests verify the physical and topological laws of the heads rule: every landed head lies
on the traced network; the network traced from heads is contained in the downslope closure of
all seeping cells; a single seeping cell gives one head; extending or bending a channel
downstream of its head gives the same head and trace; drained area decides upstream ends
regardless of digitization direction; forced cells trace without rescuing an empty map; and
every invalid input raises the expected `TerrainError` code in one line.
"""

from __future__ import annotations

import math

import numpy as np
import pytest
from shapely.geometry import LineString, Polygon, box

from hydromodpy.errors import TerrainError
from hydromodpy.terrain import network as N
from hydromodpy.terrain import network_heads as H
from hydromodpy.terrain.routing import build_downslope_metric

CRS = "EPSG:2154"
CELL = 10.0


def _quad_mesh(n_rows: int, n_cols: int, size: float = CELL):
    per_row = n_cols + 1
    corner = (np.arange(n_rows)[:, None] * per_row + np.arange(n_cols)[None, :]).reshape(-1)
    conn = np.column_stack([corner, corner + 1, corner + per_row + 1, corner + per_row])
    centres = np.column_stack(
        [
            ((np.arange(n_cols) + 0.5) * size)[None, :].repeat(n_rows, 0).ravel(),
            ((np.arange(n_rows) + 0.5) * size)[:, None].repeat(n_cols, 1).ravel(),
        ]
    )
    return conn, centres


def _v_valley(n_rows: int = 9, n_cols: int = 7, axis: int = 3):
    rows = np.arange(n_rows)[:, None]
    cols = np.arange(n_cols)[None, :]
    top = (100.0 - rows + 2.0 * np.abs(cols - axis)).reshape(-1)
    conn, centres = _quad_mesh(n_rows, n_cols)
    metric = build_downslope_metric(top, conn, centroids=centres, diagonal_neighbors=True)
    areas = np.full(top.size, CELL * CELL)
    return top, conn, centres, areas, metric


def _y_valley():
    """11 x 9 converging Y-valley: tributaries from (0, 2) and (0, 6) meet at (5, 4)."""
    n_rows, n_cols = 11, 9
    rows = np.arange(n_rows)[:, None]
    cols = np.arange(n_cols)[None, :]
    west_axis = np.minimum(2.0 + 0.4 * rows, 4.0)
    east_axis = np.maximum(6.0 - 0.4 * rows, 4.0)
    lateral = np.minimum(np.abs(cols - west_axis), np.abs(cols - east_axis))
    top = (120.0 - 2.0 * rows + 3.0 * lateral).reshape(-1)
    conn, centres = _quad_mesh(n_rows, n_cols)
    metric = build_downslope_metric(top, conn, centroids=centres, diagonal_neighbors=True)
    areas = np.full(top.size, CELL * CELL)
    return n_rows, n_cols, centres, areas, metric


def _xy(centres: np.ndarray, n_cols: int, row: int, col: int) -> tuple[float, float]:
    xy = centres[row * n_cols + col]
    return float(xy[0]), float(xy[1])


def _candidates(lines, **kw) -> H.HeadCandidates:
    return H.network_head_candidates(lines, mesh_crs=CRS, geometry_crs=CRS, **kw)


# -- Core physical and topological laws --------------------------------------------


def test_every_landed_head_lies_on_the_traced_network():
    _, _, centres, areas, metric = _v_valley()
    line = LineString([_xy(centres, 7, 2, 3), _xy(centres, 7, 8, 3)])
    candidates = _candidates([line], forced_cells=np.array([4 * 7 + 1]))
    trace = H.trace_from_heads(
        metric,
        candidates,
        cell_area_m2=areas,
        settings=H.HeadsSettings(snap_radius_m=15.0, min_drained_area_m2=0.0),
    )
    landed = trace.head_cell[trace.head_cell >= 0]
    assert landed.size == 1
    assert np.all(trace.traced[landed])
    assert np.all(trace.traced[trace.forced_cell])
    # Downstream closure law: every traced cell's receiver is traced or leaves the grid.
    receiver = metric.graph.downstream
    for cell in np.flatnonzero(trace.traced):
        assert receiver[cell] < 0 or trace.traced[receiver[cell]]


def test_traced_network_is_contained_in_closure_of_seeping_cells():
    _, _, centres, areas, metric = _v_valley()
    # Seeping cells cover the talweg from row 2 downwards plus a hillside seep on row 3 col 1.
    seeping = np.zeros(9 * 7, dtype=bool)
    for row in range(2, 9):
        seeping[row * 7 + 3] = True
    seeping[3 * 7 + 1] = True
    closure = N.downstream_closure(metric, seeping)

    head_line = LineString([_xy(centres, 7, 2, 3), _xy(centres, 7, 7, 3)])
    trace = H.trace_from_heads(
        metric,
        _candidates([head_line]),
        cell_area_m2=areas,
        settings=H.HeadsSettings(snap_radius_m=5.0, min_drained_area_m2=0.0),
    )
    assert trace.traced.any()
    assert np.all(trace.traced <= closure)


def test_one_seeping_cell_alone_gives_one_head():
    _, _, centres, areas, metric = _v_valley()
    cell = 4 * 7 + 3
    cx, cy = _xy(centres, 7, 4, 3)
    # A short reach inside the single seeping cell: both ends read the same drained area.
    short = LineString([(cx, cy - 0.5), (cx, cy + 0.5)])
    candidates = _candidates([short])
    trace = H.trace_from_heads(
        metric,
        candidates,
        cell_area_m2=areas,
        settings=H.HeadsSettings(snap_radius_m=5.0, min_drained_area_m2=0.0),
    )
    # Every kept head lands on the same single seeping cell, and the trace equals its closure.
    assert set(trace.head_cell.tolist()) == {cell}
    single = np.zeros(9 * 7, dtype=bool)
    single[cell] = True
    assert np.array_equal(trace.traced, N.downstream_closure(metric, single))
    # One explicit point head paired with its downstream cell gives exactly one head.
    one = H.HeadCandidates(
        head_xy=np.array([[cx, cy]]),
        reach_end_xy=np.array([_xy(centres, 7, 6, 3)]),
        map_points_xy=np.array([[cx, cy]]),
    )
    one_trace = H.trace_from_heads(
        metric,
        one,
        cell_area_m2=areas,
        settings=H.HeadsSettings(snap_radius_m=5.0, min_drained_area_m2=0.0),
    )
    assert one_trace.head_cell.tolist() == [cell]
    assert np.array_equal(one_trace.traced, N.downstream_closure(metric, single))


def test_longer_channel_downstream_gives_same_head():
    _, _, centres, areas, metric = _v_valley()
    head_xy = _xy(centres, 7, 2, 3)
    short_channel = LineString([head_xy, _xy(centres, 7, 5, 3)])
    long_channel = LineString([head_xy, _xy(centres, 7, 5, 4), _xy(centres, 7, 8, 3)])
    settings = H.HeadsSettings(snap_radius_m=8.0, min_drained_area_m2=0.0)

    short_trace = H.trace_from_heads(
        metric, _candidates([short_channel]), cell_area_m2=areas, settings=settings
    )
    long_trace = H.trace_from_heads(
        metric, _candidates([long_channel]), cell_area_m2=areas, settings=settings
    )
    assert np.allclose(short_trace.head_xy, long_trace.head_xy)
    assert np.array_equal(short_trace.head_cell, long_trace.head_cell)
    assert np.array_equal(short_trace.traced, long_trace.traced)


def test_drained_area_selects_upstream_heads_regardless_of_line_direction():
    _, n_cols, centres, areas, metric = _y_valley()
    confluence = _xy(centres, n_cols, 5, 4)
    west = LineString([_xy(centres, n_cols, 0, 2), confluence])
    east = LineString([_xy(centres, n_cols, 0, 6), confluence])
    stem = LineString([confluence, _xy(centres, n_cols, 10, 4)])
    settings = H.HeadsSettings(snap_radius_m=15.0, min_drained_area_m2=0.0)

    forward = H.trace_from_heads(
        metric, _candidates([west, east, stem]), cell_area_m2=areas, settings=settings
    )
    reversed_lines = [LineString(list(line.coords)[::-1]) for line in (west, east, stem)]
    backward = H.trace_from_heads(
        metric, _candidates(reversed_lines), cell_area_m2=areas, settings=settings
    )
    # Two upstream tributary heads kept; the downstream outlet free end is rejected.
    assert forward.n_candidates == 3
    assert forward.head_cell.size == 2
    assert set(forward.head_cell.tolist()) == {0 * n_cols + 2, 0 * n_cols + 6}
    assert np.array_equal(forward.traced, backward.traced)


def test_snap_radius_boundary_min_area_and_lost_heads():
    _, _, centres, areas, metric = _v_valley()
    # Two candidate heads: one at row 1 col 3 (low drained area), one at row 5 col 3 (high).
    high_head = _xy(centres, 7, 1, 3)
    low_head = _xy(centres, 7, 5, 3)
    candidates = H.HeadCandidates(
        head_xy=np.array([high_head, low_head]),
        reach_end_xy=np.array([_xy(centres, 7, 8, 3), _xy(centres, 7, 8, 3)]),
        map_points_xy=np.array([high_head, low_head]),
    )
    # Require drained area above row 1's window so the upper head is lost while the lower lands.
    trace = H.trace_from_heads(
        metric,
        candidates,
        cell_area_m2=areas,
        settings=H.HeadsSettings(snap_radius_m=10.0, min_drained_area_m2=2000.0),
    )
    assert trace.n_lost == 1
    assert trace.head_cell[0] == -1 and math.isnan(trace.snap_distance_m[0])
    assert trace.head_cell[1] >= 0 and trace.snap_distance_m[1] <= 10.0
    indices = H.head_indices(trace)
    assert indices["n_heads"] == 2.0
    assert indices["n_heads_lost"] == 1.0
    assert math.isfinite(indices["head_snap_p90_m"])

    # Exact radius boundary: point at distance exactly CELL from cell (3, 3) still lands.
    x0, y0 = _xy(centres, 7, 3, 3)
    exact = H.HeadCandidates(
        head_xy=np.array([[x0 + CELL, y0]]),
        reach_end_xy=np.array([_xy(centres, 7, 8, 3)]),
        map_points_xy=np.empty((0, 2)),
    )
    landed = H.trace_from_heads(
        metric,
        exact,
        cell_area_m2=areas,
        settings=H.HeadsSettings(snap_radius_m=CELL, min_drained_area_m2=0.0),
    )
    assert landed.n_lost == 0
    assert math.isnan(landed.near_map_share)


def test_forced_cells_trace_without_counting_as_map_heads():
    _, _, centres, areas, metric = _v_valley()
    line = LineString([_xy(centres, 7, 5, 3), _xy(centres, 7, 8, 3)])
    dam_foot = 2 * 7 + 1
    candidates = _candidates([line], forced_cells=np.array([dam_foot, -5, 999]))
    trace = H.trace_from_heads(
        metric,
        candidates,
        cell_area_m2=areas,
        settings=H.HeadsSettings(snap_radius_m=8.0, min_drained_area_m2=0.0),
    )
    assert trace.forced_cell.tolist() == [dam_foot]
    assert trace.traced[dam_foot]
    indices = H.head_indices(trace)
    assert indices["n_heads"] == 1.0
    assert indices["n_forced_heads"] == 1.0


def test_network_head_candidates_noding_rings_and_cut_outline():
    # T-junction without a shared vertex plus a closed pond ring touching the main stem.
    stem = LineString([(0.0, 0.0), (100.0, 0.0)])
    tributary = LineString([(50.0, 50.0), (50.0, 0.0)])
    ring = LineString([(80.0, 0.0), (90.0, 10.0), (90.0, -10.0), (80.0, 0.0)])
    cand = _candidates([stem, tributary, ring], sample_step_m=25.0)
    # Free ends are (0, 0), (100, 0), (50, 50); the ring adds zero free ends.
    assert cand.n_candidates == 3
    assert cand.map_points_xy.shape[0] > 0

    # Cut outline removes ends on the boundary (0, 0) and (100, 0), leaving (50, 50).
    outline = box(0.0, -20.0, 100.0, 60.0)
    cut = _candidates([stem, tributary], cut_outline=outline, cut_crs=CRS)
    assert cut.n_cut_ends == 2
    assert cut.n_candidates == 1
    assert np.allclose(cut.head_xy[0], [50.0, 50.0])


def test_concat_candidates_deduplicates_heads_and_contains_both_traces():
    _, _, centres, areas, metric = _v_valley()
    p1 = _xy(centres, 7, 2, 3)
    p2 = _xy(centres, 7, 4, 1)
    end = _xy(centres, 7, 8, 3)
    a = H.HeadCandidates(
        head_xy=np.array([p1]),
        reach_end_xy=np.array([end]),
        map_points_xy=np.array([p1]),
        forced_cells=np.array([3 * 7 + 3]),
        n_cut_ends=1,
    )
    # Duplicate p1 within 1 mm plus a second distinct head p2.
    b = H.HeadCandidates(
        head_xy=np.array([[p1[0] + 0.001, p1[1]], p2]),
        reach_end_xy=np.array([end, end]),
        map_points_xy=np.array([p2]),
        forced_cells=np.array([3 * 7 + 3, 5 * 7 + 3]),
        n_cut_ends=2,
    )
    both = H.concat_candidates(a, b)
    assert both.n_candidates == 2
    assert both.n_cut_ends == 3
    assert both.forced_cells.tolist() == [3 * 7 + 3, 5 * 7 + 3]

    settings = H.HeadsSettings(snap_radius_m=8.0, min_drained_area_m2=0.0)
    ta = H.trace_from_heads(metric, a, cell_area_m2=areas, settings=settings)
    tb = H.trace_from_heads(metric, b, cell_area_m2=areas, settings=settings)
    tab = H.trace_from_heads(metric, both, cell_area_m2=areas, settings=settings)
    assert np.all(ta.traced <= tab.traced)
    assert np.all(tb.traced <= tab.traced)

    # Empty candidates concatenate cleanly.
    empty = _candidates([])
    assert H.concat_candidates(empty, empty).n_candidates == 0


def test_build_network_geometry_with_heads_scores_zero_on_exact_match():
    top, conn, centres, areas, _ = _v_valley()
    line = LineString([_xy(centres, 7, 2, 3), _xy(centres, 7, 8, 3)])
    settings = H.HeadsSettings(snap_radius_m=10.0, min_drained_area_m2=0.0)
    geometry = N.build_network_geometry(
        topography=top,
        face_node_connectivity=conn,
        cell_centroids=centres,
        cell_area_m2=areas,
        mean_recharge_m_s=1e-9,
        tau_specific_ratio=1.0,
        heads=(_candidates([line]), settings),
        delineated_outlet_xy=_xy(centres, 7, 8, 3),
    )
    assert geometry.heads is not None
    assert np.array_equal(geometry.observed, geometry.heads.traced & geometry.metric.graph.active)
    simulated = N.SimulatedNetwork(
        seepage=geometry.observed.copy(),
        network=geometry.observed.copy(),
        threshold_m3_s=geometry.threshold_m3_s,
    )
    scored = N.score_on_geometry(simulated, geometry)
    assert scored.signed_gap == pytest.approx(0.0)


# -- Refusals: one input per row ---------------------------------------------------


def _valley_metric():
    return _v_valley()[4]


def _valley_areas():
    return _v_valley()[3]


def _valley_centres():
    return _v_valley()[2]


REFUSALS = [
    (
        "bad head_xy shape",
        lambda: H.HeadCandidates(
            head_xy=np.zeros((2, 3)),
            reach_end_xy=np.zeros((2, 2)),
            map_points_xy=np.empty((0, 2)),
        ),
        "E1003",
    ),
    (
        "mismatched head_xy and reach_end_xy rows",
        lambda: H.HeadCandidates(
            head_xy=np.zeros((2, 2)),
            reach_end_xy=np.zeros((1, 2)),
            map_points_xy=np.empty((0, 2)),
        ),
        "E1003",
    ),
    (
        "non-1D forced_cells",
        lambda: H.HeadCandidates(
            head_xy=np.empty((0, 2)),
            reach_end_xy=np.empty((0, 2)),
            map_points_xy=np.empty((0, 2)),
            forced_cells=np.zeros((2, 2), dtype=int),
        ),
        "E1003",
    ),
    ("negative snap radius", lambda: H.HeadsSettings(-1.0, 0.0), "E1003"),
    ("negative min drained area", lambda: H.HeadsSettings(10.0, -5.0), "E1003"),
    (
        "non-positive sample_step_m",
        lambda: H.network_head_candidates([], mesh_crs=CRS, geometry_crs=CRS, sample_step_m=0.0),
        "E1003",
    ),
    (
        "non-line geometry",
        lambda: H.network_head_candidates(
            [Polygon([(0, 0), (1, 0), (1, 1), (0, 0)])], mesh_crs=CRS, geometry_crs=CRS
        ),
        "E1003",
    ),
    (
        "missing CRS",
        lambda: H.network_head_candidates(
            [LineString([(0, 0), (1, 1)])], mesh_crs="", geometry_crs=CRS
        ),
        "E1003",
    ),
    (
        "area size mismatch",
        lambda: H.trace_from_heads(
            _valley_metric(),
            _candidates([]),
            cell_area_m2=np.ones(3),
            settings=H.HeadsSettings(10.0, 0.0),
        ),
        "E1003",
    ),
    (
        "no candidates even with forced cell",
        lambda: H.trace_from_heads(
            _valley_metric(),
            H.HeadCandidates(
                np.empty((0, 2)), np.empty((0, 2)), np.empty((0, 2)), forced_cells=np.array([3])
            ),
            cell_area_m2=_valley_areas(),
            settings=H.HeadsSettings(10.0, 0.0),
        ),
        "E1002",
    ),
    (
        "all free ends drain more than reach ends",
        lambda: H.trace_from_heads(
            _valley_metric(),
            H.HeadCandidates(
                head_xy=np.array([_xy(_valley_centres(), 7, 8, 3)]),
                reach_end_xy=np.array([_xy(_valley_centres(), 7, 1, 3)]),
                map_points_xy=np.empty((0, 2)),
            ),
            cell_area_m2=_valley_areas(),
            settings=H.HeadsSettings(5.0, 0.0),
        ),
        "E1002",
    ),
    (
        "all heads lost",
        lambda: H.trace_from_heads(
            _valley_metric(),
            H.HeadCandidates(
                head_xy=np.array([_xy(_valley_centres(), 7, 2, 3)]),
                reach_end_xy=np.array([_xy(_valley_centres(), 7, 8, 3)]),
                map_points_xy=np.empty((0, 2)),
            ),
            cell_area_m2=_valley_areas(),
            settings=H.HeadsSettings(5.0, 1e9),
        ),
        "E1002",
    ),
    (
        "neither observed nor heads in build_network_geometry",
        lambda: N.build_network_geometry(
            topography=_v_valley()[0],
            face_node_connectivity=_v_valley()[1],
            cell_centroids=_valley_centres(),
            cell_area_m2=_valley_areas(),
            mean_recharge_m_s=1e-9,
            tau_specific_ratio=1.0,
        ),
        "E1003",
    ),
    (
        "both observed and heads in build_network_geometry",
        lambda: N.build_network_geometry(
            topography=_v_valley()[0],
            face_node_connectivity=_v_valley()[1],
            cell_centroids=_valley_centres(),
            cell_area_m2=_valley_areas(),
            mean_recharge_m_s=1e-9,
            tau_specific_ratio=1.0,
            observed=np.ones(9 * 7, dtype=bool),
            heads=(_candidates([]), H.HeadsSettings(10.0, 0.0)),
        ),
        "E1003",
    ),
]


@pytest.mark.parametrize(("label", "call", "code"), REFUSALS, ids=[row[0] for row in REFUSALS])
def test_heads_refusals(label, call, code):
    with pytest.raises(TerrainError) as caught:
        call()
    assert caught.value.code == code
    text = str(caught.value)
    assert text.startswith(f"HMPY.{code}: ")
    assert "\n" not in text
