"""Property laws for `hydromodpy/solvers/`: `modflow6/results.py`, `transport.py`, `modflow6/particles.py`.

Each law tests an algebraic, conservation or ordering invariant without invoking a solver binary:
volume conservation, linearity and unit-scale invariance of `on_saved_times`, canonical undirected
edge pairing and divergence preservation of `connection_pairs`, interleaving invariance and sorted
time tracks of `tracks_of` plus decay-rate unit conversion, and farthest-point translation/scale
invariance and optimality of `spread_over` plus strictly sorted `track_times_s`.
"""

from __future__ import annotations

import numpy as np
import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from hydromodpy.solvers.modflow6.particles import spread_over, track_times_s
from hydromodpy.solvers.modflow6.results import connection_pairs, on_saved_times
from hydromodpy.solvers.transport import SoluteOptions, decay_per_s, tracks_of


@settings(max_examples=40, deadline=None)
@given(
    n_periods=st.integers(1, 6),
    n_cols=st.integers(1, 4),
    scale=st.floats(min_value=-5.0, max_value=5.0, allow_nan=False, allow_infinity=False),
    time_unit=st.floats(min_value=0.01, max_value=1000.0, allow_nan=False, allow_infinity=False),
    const=st.floats(min_value=-100.0, max_value=100.0, allow_nan=False, allow_infinity=False),
    seed=st.integers(0, 10_000),
)
def test_on_saved_times_conserves_volume_is_linear_and_ignores_time_unit(
    n_periods, n_cols, scale, time_unit, const, seed
):
    rng = np.random.default_rng(seed)
    steps_per_period = rng.integers(1, 6, size=n_periods)
    dt_parts = [rng.uniform(10.0, 5000.0, size=int(k)) for k in steps_per_period]
    dt = np.concatenate(dt_parts)
    step_ends = np.cumsum(dt)
    period_ends_idx = np.cumsum(steps_per_period) - 1
    saved_ends = step_ends[period_ends_idx]
    period_lengths = np.diff(saved_ends, prepend=0.0)

    v1 = rng.uniform(-50.0, 50.0, size=(dt.size, n_cols))
    v2 = rng.uniform(-50.0, 50.0, size=(dt.size, n_cols))

    end1, mean1 = on_saved_times(step_ends, v1, saved_ends)
    end2, mean2 = on_saved_times(step_ends, v2, saved_ends)
    end_lin, mean_lin = on_saved_times(step_ends, scale * v1 + v2, saved_ends)

    # Exact total volume conservation across all periods.
    vol_in = dt @ v1
    vol_out = period_lengths @ mean1
    atol = 1e-10 * max(1.0, float(np.abs(dt[:, None] * v1).sum()))
    np.testing.assert_allclose(vol_out, vol_in, rtol=1e-12, atol=atol)

    # Instantaneous state matches the last step of every saved period.
    np.testing.assert_allclose(end1, v1[period_ends_idx], rtol=1e-12, atol=1e-12)

    # Linearity and constant preservation.
    np.testing.assert_allclose(end_lin, scale * end1 + end2, rtol=1e-12, atol=1e-11)
    np.testing.assert_allclose(mean_lin, scale * mean1 + mean2, rtol=1e-12, atol=1e-11)
    c_end, c_mean = on_saved_times(step_ends, np.full_like(v1, const), saved_ends)
    np.testing.assert_allclose(c_end, const, rtol=1e-12, atol=1e-12)
    np.testing.assert_allclose(c_mean, const, rtol=1e-12, atol=1e-12)

    # Time-unit invariance: scaling step_ends and saved_ends together leaves results unchanged.
    end_u, mean_u = on_saved_times(step_ends * time_unit, v1, saved_ends * time_unit)
    np.testing.assert_allclose(end_u, end1, rtol=1e-12, atol=1e-12)
    np.testing.assert_allclose(mean_u, mean1, rtol=1e-12, atol=1e-12)


@settings(max_examples=40, deadline=None)
@given(
    n_cells=st.integers(2, 12),
    edge_prob=st.floats(min_value=0.15, max_value=0.8),
    seed=st.integers(0, 10_000),
)
def test_connection_pairs_are_canonical_sorted_and_preserve_cell_divergence(
    n_cells, edge_prob, seed
):
    rng = np.random.default_rng(seed)
    # Build a random symmetric undirected graph and skew-symmetric MODFLOW 6 face flows.
    adj: list[list[int]] = [[] for _ in range(n_cells)]
    edge_flow: dict[tuple[int, int], float] = {}
    for a in range(n_cells):
        for b in range(a + 1, n_cells):
            if rng.random() < edge_prob:
                q_ab = float(rng.uniform(-10.0, 10.0))
                adj[a].append(b)
                adj[b].append(a)
                # MODFLOW 6 sign convention: positive into the row cell, so row b gets +q_ab.
                edge_flow[(b, a)] = q_ab
                edge_flow[(a, b)] = -q_ab

    ia_list = [0]
    ja_list: list[int] = []
    q_ja_list: list[float] = []
    for row in range(n_cells):
        neighbours = list(adj[row])
        rng.shuffle(neighbours)
        ja_list.append(row)  # self-connection first, as in MODFLOW 6 GRB
        q_ja_list.append(0.0)
        for col in neighbours:
            ja_list.append(col)
            q_ja_list.append(edge_flow[(row, col)])
        ia_list.append(len(ja_list))

    ia = np.asarray(ia_list, dtype=np.int64)
    ja = np.asarray(ja_list, dtype=np.int64)
    q_ja = np.asarray(q_ja_list, dtype=float)

    pairs, slots = connection_pairs(ia, ja)
    n_edges = len(edge_flow) // 2
    assert pairs.shape == (n_edges, 2)
    assert slots.shape == (n_edges,)
    if n_edges == 0:
        return

    # Canonical orientation a < b, strict lexicographic order, and exact edge set.
    assert np.all((pairs[:, 0] >= 0) & (pairs[:, 0] < pairs[:, 1]) & (pairs[:, 1] < n_cells))
    lex_keys = pairs[:, 0] * n_cells + pairs[:, 1]
    assert np.all(np.diff(lex_keys) > 0)

    # Every kept slot carries the flow from a into b, so cell divergence matches raw ia/ja sums.
    q_face = q_ja[slots]
    div_pairs = np.zeros(n_cells, dtype=float)
    np.add.at(div_pairs, pairs[:, 1], q_face)
    np.add.at(div_pairs, pairs[:, 0], -q_face)
    div_raw = np.array([q_ja[ia[r] : ia[r + 1]].sum() for r in range(n_cells)], dtype=float)
    np.testing.assert_allclose(div_pairs, div_raw, rtol=1e-12, atol=1e-12)
    # Global conservation: net divergence over all cells is zero.
    assert float(div_pairs.sum()) == pytest.approx(0.0, abs=1e-11)


@settings(max_examples=40, deadline=None)
@given(
    n_particles=st.integers(1, 8),
    rate_day=st.floats(min_value=1e-6, max_value=10.0, allow_nan=False, allow_infinity=False),
    seed=st.integers(0, 10_000),
)
def test_tracks_of_preserves_sorted_paths_under_interleaving_and_decay_unit_scaling(
    n_particles, rate_day, seed
):
    rng = np.random.default_rng(seed)
    pids = np.sort(rng.choice(np.arange(1, 50), size=n_particles, replace=False))
    lengths = rng.integers(1, 10, size=n_particles)

    per_particle: dict[int, tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = {}
    streams: list[list[tuple[int, float, float, float, float]]] = []
    for pid, length in zip(pids.tolist(), lengths.tolist(), strict=True):
        t = np.cumsum(rng.uniform(1.0, 100.0, size=length))
        x = rng.uniform(0.0, 1000.0, size=length)
        y = rng.uniform(0.0, 1000.0, size=length)
        z = rng.uniform(-50.0, 50.0, size=length)
        per_particle[pid] = (x, y, z, t)
        streams.append([(pid, x[k], y[k], z[k], t[k]) for k in range(length)])

    # Randomly interleave particles while keeping each particle's own steps in order.
    cursors = [0] * n_particles
    rows: list[tuple[int, float, float, float, float]] = []
    active = list(range(n_particles))
    while active:
        pick = int(rng.integers(0, len(active)))
        idx = active[pick]
        rows.append(streams[idx][cursors[idx]])
        cursors[idx] += 1
        if cursors[idx] == len(streams[idx]):
            active.pop(pick)

    p_arr = np.array([r[0] for r in rows], dtype=np.int64)
    cols = {
        "x": np.array([r[1] for r in rows]),
        "y": np.array([r[2] for r in rows]),
        "z": np.array([r[3] for r in rows]),
        "time": np.array([r[4] for r in rows]),
    }
    tracks = tracks_of(p_arr, cols)

    max_len = int(lengths.max())
    assert tracks.time.shape == (n_particles, max_len)
    assert int(np.isfinite(tracks.time).sum()) == len(rows)

    for i, pid in enumerate(pids.tolist()):
        x_exp, y_exp, z_exp, t_exp = per_particle[pid]
        k = t_exp.size
        # Finite prefix matches original trajectory; tail is NaN; times stay strictly increasing.
        np.testing.assert_allclose(tracks.x[i, :k], x_exp, rtol=1e-12)
        np.testing.assert_allclose(tracks.y[i, :k], y_exp, rtol=1e-12)
        np.testing.assert_allclose(tracks.z[i, :k], z_exp, rtol=1e-12)
        np.testing.assert_allclose(tracks.time[i, :k], t_exp, rtol=1e-12)
        assert np.all(np.diff(tracks.time[i, :k]) > 0.0)
        assert np.all(np.isnan(tracks.time[i, k:]))

    # First-order decay rate converts consistently between 1/day and 1/s.
    opt_day = SoluteOptions(react_order=1, decay_rate=f"{rate_day:.12g} 1/day")
    opt_sec = SoluteOptions(react_order=1, decay_rate=f"{rate_day / 86400.0:.12g} 1/s")
    assert decay_per_s(opt_day) == pytest.approx(decay_per_s(opt_sec), rel=1e-10)


@settings(max_examples=40, deadline=None)
@given(
    n_cells=st.integers(5, 25),
    count=st.integers(1, 10),
    tx=st.floats(min_value=-1e5, max_value=1e5, allow_nan=False, allow_infinity=False),
    ty=st.floats(min_value=-1e5, max_value=1e5, allow_nan=False, allow_infinity=False),
    scale=st.floats(min_value=0.1, max_value=100.0, allow_nan=False, allow_infinity=False),
    stop_time=st.floats(min_value=10.0, max_value=1e6, allow_nan=False, allow_infinity=False),
    n_steps=st.integers(2, 20),
    raw_times=st.lists(
        st.floats(min_value=0.0, max_value=1e5, allow_nan=False, allow_infinity=False),
        min_size=1,
        max_size=12,
    ),
    seed=st.integers(0, 10_000),
)
def test_release_spread_over_is_greedy_optimal_and_track_times_stay_sorted(
    n_cells, count, tx, ty, scale, stop_time, n_steps, raw_times, seed
):
    rng = np.random.default_rng(seed)
    centres = rng.uniform(0.0, 1000.0, size=(n_cells, 2))
    cells = np.arange(n_cells, dtype=np.int64)
    chosen = spread_over(cells, centres, count)

    expected_n = min(n_cells, count)
    assert chosen.size == expected_n
    assert np.unique(chosen).size == expected_n
    assert set(chosen.tolist()).issubset(set(cells.tolist()))

    # Similarity invariance: translating and scaling coordinates picks the exact same sequence.
    shift = np.array([tx, ty], dtype=float)
    chosen_transformed = spread_over(cells, scale * centres + shift, count)
    np.testing.assert_array_equal(chosen_transformed, chosen)

    # Greedy farthest-point invariant: each added cell maximizes distance to earlier picks.
    if count < n_cells:
        for k in range(1, expected_n):
            earlier = centres[chosen[:k]]
            d_all = np.min(
                np.hypot(
                    centres[:, 0:1] - earlier[None, :, 0], centres[:, 1:2] - earlier[None, :, 1]
                ),
                axis=1,
            )
            assert d_all[chosen[k]] >= float(d_all.max()) - 1e-9

    # Regular track times start at 0, end at stop_time, stay strictly increasing and bounded.
    step = stop_time / (n_steps - 0.37)
    assume(step > 1e-3)
    reg = track_times_s(None, step, stop_time)
    assert reg[0] == 0.0
    assert reg[-1] == pytest.approx(stop_time, rel=1e-12, abs=1e-12)
    diffs = np.diff(reg)
    assert np.all(diffs > 0.0)
    assert np.all(diffs <= step + 1e-6)

    # Explicit track_times wins over step, deduplicates, and returns strictly sorted floats.
    explicit = track_times_s(raw_times, step, stop_time)
    assert explicit == sorted(set(raw_times))
    assert np.all(np.diff(explicit) > 0.0)
