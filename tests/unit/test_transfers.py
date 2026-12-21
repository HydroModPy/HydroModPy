"""Transfers: drainage routing on the descent, stream-to-lake snapping, outlet rows, checks.

Expected rows come from the v2 (`build_drainage_mover_records`, `build_sfr_mover_records` of
the frozen tree, run once on the same 4 x 4 inputs).
"""

from __future__ import annotations

import numpy as np
import pytest

from hydromodpy.errors import ConfigError
from hydromodpy.model.transfers import (
    Transfer,
    check_transfers,
    drainage_transfers,
    outlet_transfers,
    sfr_to_lake_transfers,
)

N = 16
RECEIVER = np.array([c + 1 if c % 4 != 3 else -1 for c in range(N)], dtype=np.int64)
CONSTANT_HEAD = np.zeros(N, bool)
BASIN = np.ones(N, bool)
TOP = 100.0 - np.arange(N) * 0.5
CENTRES = np.array([[(c % 4) + 0.5, 3.5 - (c // 4)] for c in range(N)], dtype=float)
FACE_ADJACENCY = []
for c in range(N):
    r, col = divmod(c, 4)
    FACE_ADJACENCY.append(
        {
            rr * 4 + cc
            for dr, dc in ((0, 1), (0, -1), (1, 0), (-1, 0))
            if 0 <= (rr := r + dr) < 4 and 0 <= (cc := col + dc) < 4
        }
    )


def _rows(transfers):
    return [(t.from_kind, t.from_id, t.to_kind, t.to_id, t.rule, t.value) for t in transfers]


def test_drainage_cells_follow_the_descent_to_the_first_reach():
    # Drain rows for cells 0, 1, 4, 8, 5, 6 (row order = source id). Cells 0, 1 and 8 walk
    # to the outlet without meeting a reach and keep a plain drain; 4 and 5 meet reach 0,
    # 6 meets reach 1. v2: [(2, 'SFR', 0), (4, 'SFR', 0), (5, 'SFR', 1)].
    drn_cells = np.array([0, 1, 4, 8, 5, 6], dtype=np.int64)
    rows = drainage_transfers(
        drn_cells,
        RECEIVER,
        CONSTANT_HEAD,
        BASIN,
        FACE_ADJACENCY,
        TOP,
        {5: 0, 6: 1},
        {},
    )
    assert _rows(rows) == [
        ("drain", 2, "reach", 0, "FACTOR", 1.0),
        ("drain", 4, "reach", 0, "FACTOR", 1.0),
        ("drain", 5, "reach", 1, "FACTOR", 1.0),
    ]


def test_a_diagonal_descent_step_ends_on_the_lower_flanking_reach():
    # Cell 0 steps diagonally to cell 5 (not a reach); cells 1 and 4 flank the step and both
    # are reaches, the lower one on the mesh top (cell 1, top 90) wins. v2: [(0, 'SFR', 10)].
    receiver = RECEIVER.copy()
    receiver[0] = 5
    top = TOP.copy()
    top[1] = 90.0
    top[4] = 95.0
    rows = drainage_transfers(
        np.array([0]),
        receiver,
        CONSTANT_HEAD,
        BASIN,
        FACE_ADJACENCY,
        top,
        {1: 10, 4: 11, 6: 1},
        {},
    )
    assert _rows(rows) == [("drain", 0, "reach", 10, "FACTOR", 1.0)]


def test_a_drain_chain_that_leaves_the_model_keeps_a_plain_drain():
    rows = drainage_transfers(
        np.array([0, 1]), RECEIVER, CONSTANT_HEAD, BASIN, FACE_ADJACENCY, TOP, {5: 0, 6: 1}, {}
    )
    assert rows == []


def _sfr_to_lake(outlet_xy, keepout, snap=1.5):
    return sfr_to_lake_transfers(
        reach_cell=np.array([5, 6, 12], dtype=np.int64),
        terminal=np.array([True, False, False]),
        terminal_lake=np.array([1, -1, -1], dtype=np.int64),
        has_downstream=np.array([True, False, False]),
        centroids=CENTRES,
        lake_cells_by_number={0: [10, 11]},
        outlet_xy=outlet_xy,
        outflow_to_lake=1,
        rule="FACTOR",
        value=1.0,
        feeder_snap_m=snap,
        keepout_m=keepout,
        location="flow.sinks_sources.sfr.net0",
    )


def test_terminal_and_snapped_bare_outlets_feed_the_lake():
    # Reach 0 is terminal to lake 1; bare reach 1 sits 1.0 m from the shore (within the 1.5 m
    # snap) and snaps to the nearest lake cell; bare reach 2 sits 2.0 m away and stays out.
    # v2 order: bare snapped outlets first, then the terminals.
    rows = _sfr_to_lake((0.5, -1000.0), keepout=1000.0)
    assert _rows(rows) == [
        ("reach", 1, "lake", 0, "FACTOR", 1.0),
        ("reach", 0, "lake", 0, "FACTOR", 1.0),
    ]


def test_a_terminal_next_to_the_outlet_is_the_discharge_reach():
    # The outlet sits on cell 5 (the terminal's cell) with a 0.5 m keepout: the terminal is
    # skipped, the bare reach 1 (1.0 m away) still snaps.
    rows = _sfr_to_lake((1.5, 2.5), keepout=0.5)
    assert _rows(rows) == [("reach", 1, "lake", 0, "FACTOR", 1.0)]


def test_a_standalone_network_without_lake_emits_nothing():
    rows = sfr_to_lake_transfers(
        reach_cell=np.array([5], dtype=np.int64),
        terminal=np.array([False]),
        terminal_lake=np.array([-1], dtype=np.int64),
        has_downstream=np.array([False]),
        centroids=CENTRES,
        lake_cells_by_number={},
        outlet_xy=None,
        outflow_to_lake=None,
        rule="FACTOR",
        value=1.0,
        feeder_snap_m=300.0,
        keepout_m=1000.0,
        location="flow.sinks_sources.sfr.net0",
    )
    assert rows == []


def test_outlet_transfers_wrap_the_lake_outlet_tuples():
    rows = outlet_transfers([(0, "reach", 7, "factor", 0.5), (2, "lake", 1, "UPTO", 3.0)])
    assert _rows(rows) == [
        ("lake", 0, "reach", 7, "FACTOR", 0.5),
        ("lake", 2, "lake", 1, "UPTO", 3.0),
    ]


def test_a_bad_rule_or_value_is_refused():
    with pytest.raises(ConfigError, match="rule must be one of"):
        outlet_transfers([(0, "reach", 1, "HALF", 0.5)])
    with pytest.raises(ConfigError, match="value must be >= 0"):
        outlet_transfers([(0, "reach", 1, "FACTOR", -1.0)])


def test_check_transfers_refuses_a_receiver_outside_the_model():
    ok = [Transfer("drain", 0, "reach", 3), Transfer("reach", 1, "lake", 0)]
    check_transfers(ok, n_reaches=4, n_lakes=1)
    with pytest.raises(ConfigError, match="names no reach"):
        check_transfers([Transfer("drain", 0, "reach", 4)], n_reaches=4, n_lakes=1)
    with pytest.raises(ConfigError, match="names no lake"):
        check_transfers([Transfer("reach", 0, "lake", 1)], n_reaches=4, n_lakes=1)
