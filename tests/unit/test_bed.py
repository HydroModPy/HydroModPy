"""The bed fit: the isotonic regression on a tree, the pixel tree and the channel fit.

Cases and expected numbers are those of the v2 tests of `bed_regularization`,
`channel_bed_fit` and `ground_bed`. The last test compares the whole chain to the numbers the v2
`regularize_channel_bed` gave on a noisy valley with a weir, a dam, a lake and a notch gap.
"""

from __future__ import annotations

import hashlib

import numpy as np
import pytest
from rasterio.transform import from_origin, xy
from scipy.optimize import lsq_linear
from shapely.geometry import Point, box

from hydromodpy.errors import TerrainError
from hydromodpy.terrain.bed import (
    FLAT_TOL_M,
    WINDOW_MARGIN_M,
    Barrier,
    BedRegularization,
    barriers_of,
    bed_document,
    fit_bed_on_tree,
    pixel_tree,
    regularize_bed,
    window_channel,
)
from hydromodpy.terrain.dem import Raster

LENGTH_M = 25.0
MIN_SLOPE = 1.0e-4
DROP_M = MIN_SLOPE * LENGTH_M


def fit_tree(values, receiver, **kwargs):
    values = np.asarray(values, dtype=float)
    return fit_bed_on_tree(values, np.asarray(receiver), np.full(values.size, LENGTH_M), **kwargs)


def test_single_rise_on_a_chain():
    # Two values in the wrong order pool to their mean, then tilt about it.
    fit = fit_tree([5.0, 4.0, 3.0, 3.6, 2.0], [1, 2, 3, 4, -1], min_slope=MIN_SLOPE)

    np.testing.assert_allclose(
        fit.values, [5.0, 4.0, 3.3 + DROP_M / 2, 3.3 - DROP_M / 2, 2.0], atol=1e-12
    )
    assert (fit.violations_before, fit.violations_after) == (1, 0)
    assert np.all(fit.values[:-1] - fit.values[1:] >= DROP_M - 1e-12)
    assert (fit.raised, fit.lowered) == (1, 1)
    (block,) = fit.blocks
    np.testing.assert_array_equal(block.nodes, [2, 3])
    assert not block.holds_confluence
    np.testing.assert_allclose([block.max_raise_m, block.max_lowering_m], [0.3 + DROP_M / 2] * 2)


def test_long_flat_keeps_its_mean():
    # 400 pixels at 300 m under one pixel at 300.5 m. The 1e-4 m/m minimum drop
    # over 10 km is 1 m. Centered on the mean it lifts the head by half of it.
    n_flat = 400
    values = np.r_[300.5, np.full(n_flat, 300.0)]
    fit = fit_tree(values, np.r_[np.arange(1, values.size), -1], min_slope=MIN_SLOPE)

    flat = fit.values[1:]
    half_tilt = DROP_M * (n_flat - 1) / 2
    np.testing.assert_allclose(flat.mean(), 300.0, atol=1e-9)
    np.testing.assert_allclose([flat[0], flat[-1]], [300.0 + half_tilt, 300.0 - half_tilt])
    np.testing.assert_allclose(fit.min_drop_max_lift_m, half_tilt)
    assert np.all(-np.diff(fit.values) >= DROP_M - 1e-9)
    assert abs(fit.mean_bias_m) < 0.01


# Main stem 0 -> 1 -> 2 (junction) -> 3 (root). Tributary 4 -> 5 -> 2.
CONFLUENCE_RECEIVER = [1, 2, 3, -1, 5, 2]


def test_tributary_end_pooled_with_junction():
    # The tributary end (10) is below the junction (11), the main stem above stays higher.
    fit = fit_tree([13.0, 12.0, 11.0, 8.0, 14.0, 10.0], CONFLUENCE_RECEIVER)

    (block,) = fit.blocks
    np.testing.assert_array_equal(block.nodes, [2, 5])
    assert block.holds_confluence
    np.testing.assert_allclose([block.max_raise_m, block.max_lowering_m], [0.5, 0.5], atol=2e-3)


def test_tributary_below_junction_shares_block():
    # The junction (11) is above both upstream neighbours (10.4 and 10.0): one block of three.
    values = [13.0, 10.4, 11.0, 8.0, 14.0, 10.0]
    fit = fit_tree(values, CONFLUENCE_RECEIVER, min_slope=MIN_SLOPE)

    mean = (10.4 + 11.0 + 10.0) / 3.0
    head, exit_ = mean + DROP_M / 3.0, mean - 2.0 * DROP_M / 3.0
    np.testing.assert_allclose(fit.values[[1, 2, 5]], [head, exit_, head])
    np.testing.assert_allclose(fit.values[[0, 3, 4]], [13.0, 8.0, 14.0])
    (block,) = fit.blocks
    np.testing.assert_array_equal(block.nodes, [1, 2, 5])
    assert block.holds_confluence
    np.testing.assert_allclose(block.max_raise_m, head - 10.0)
    np.testing.assert_allclose(block.max_lowering_m, 11.0 - exit_)
    assert fit.violations_after == 0


def test_weir_cut_on_a_tree():
    # 0 -> 1 -> 2 (weir crest) -> 3 (foot) -> 4 (5 m bump) -> 5 (root).
    # Uncut, the bump pools with the foot above the crest and lifts the reach above.
    values = np.array([12.5, 12.2, 12.0, 10.0, 15.0, 9.0])
    receiver = [1, 2, 3, 4, 5, -1]
    cut = np.arange(6) == 2

    uncut = fit_tree(values, receiver)
    fit = fit_tree(values, receiver, cut=cut)

    assert uncut.values[2] > values[2] + 0.1
    assert uncut.climbs_at_cuts == 0
    np.testing.assert_allclose(fit.values[:3], values[:3])
    np.testing.assert_allclose(fit.values[[3, 4]], [12.5 + DROP_M / 2, 12.5 - DROP_M / 2])
    assert fit.climbs_at_cuts == 1
    assert fit.violations_after == 0


def test_road_embankment_gap():
    # A 3 m embankment on a straight 1 % bed. As a gap it is interpolated.
    n_nodes = 11
    bed = 0.01 * LENGTH_M * np.arange(n_nodes - 1, -1, -1)
    values = bed.copy()
    values[[5, 6]] += 3.0
    receiver = np.r_[np.arange(1, n_nodes), -1]
    gap = np.isin(np.arange(n_nodes), [5, 6])

    as_bump = fit_tree(values, receiver)
    as_gap = fit_tree(values, receiver, gap=gap)

    assert as_bump.values[4] > bed[4] + 1.0
    np.testing.assert_allclose(as_gap.values, bed, atol=1e-9)
    assert (as_gap.raised, as_gap.lowered) == (0, 0)
    assert as_gap.violations_before == 0
    assert as_gap.blocks == ()


def test_forest_is_fitted_tree_by_tree():
    first, second = np.array([6.0, 4.0, 5.0, 1.0]), np.array([3.0, 2.5, 2.9, 2.0, 0.5])
    first_receiver, second_receiver = [1, 2, 3, -1], [1, 2, 3, 4, -1]
    receiver = np.r_[
        first_receiver, np.where(np.array(second_receiver) >= 0, np.array(second_receiver) + 4, -1)
    ]

    forest = fit_tree(np.r_[first, second], receiver)

    alone = [fit_tree(first, first_receiver), fit_tree(second, second_receiver)]
    np.testing.assert_array_equal(forest.values, np.r_[alone[0].values, alone[1].values])
    assert len(forest.blocks) == 2
    for block in forest.blocks:
        assert np.all(block.nodes < 4) or np.all(block.nodes >= 4)
    assert forest.violations_after == 0


def test_random_tree_left_no_short_edge():
    # Seeded noisy bed with gaps and cuts. Without the frontier re-exposure the
    # mean bias is 0.013 m, without pooling 0.24 m.
    n_nodes = 2000
    rng = np.random.default_rng(20261005)
    receiver = np.r_[-1, [rng.integers(max(0, i - 30), i) for i in range(1, n_nodes)]].astype(
        np.int64
    )
    length = rng.choice([25.0, 25.0 * np.sqrt(2.0)], n_nodes)
    distance_to_root = np.zeros(n_nodes)
    for node in range(1, n_nodes):
        distance_to_root[node] = distance_to_root[receiver[node]] + length[node]
    values = 2.0e-3 * distance_to_root + rng.normal(0.0, 0.3, n_nodes)
    gap = rng.random(n_nodes) < 0.02
    values[gap] += 3.0
    cut = rng.random(n_nodes) < 0.01

    fit = fit_bed_on_tree(values, receiver, length, gap=gap, cut=cut, min_slope=MIN_SLOPE)

    edges = np.flatnonzero((receiver >= 0) & ~cut)
    drop = fit.values[edges] - fit.values[receiver[edges]]
    assert fit.violations_before > 100
    assert fit.rises_after_fit == 0
    assert np.all(drop >= MIN_SLOPE * length[edges] - 1e-9)
    assert abs(fit.mean_bias_m) < 0.01
    assert fit.closing_raised >= fit.violations_after > 0


def test_refusals():
    # 4 -> 1 -> 2 -> 3 -> 1 is a cycle, 0 is a separate root.
    with pytest.raises(TerrainError, match=r"cycle through node [123]\b"):
        fit_tree(np.arange(5.0), [-1, 2, 3, 1, 1])


def test_gap_with_no_measured_node_above_or_below():
    # Gaps 0 and 2 sit at the two ends of the main stem, gap 1 is the junction.
    # The only measurement (9 m) is on the tributary 3, so every gap takes it.
    fit = fit_tree(
        [np.nan, np.nan, np.nan, 9.0], [1, 2, -1, 1], gap=[True, True, True, False], min_slope=0.0
    )

    np.testing.assert_allclose(fit.values, [9.0, 9.0, 9.0, 9.0])


def test_isolated_gap_keeps_its_raw_value():
    # A gap with no neighbour has nothing to borrow from.
    fit = fit_tree([7.0], [-1], gap=[True], min_slope=0.0)

    np.testing.assert_allclose(fit.values, [7.0])


def test_empty_tree():
    fit = fit_tree([], np.array([], dtype=int))

    assert fit.values.size == 0
    assert fit.blocks == ()


BED = np.array([5.0, 4.0, 3.0])
CHAIN = np.array([1, 2, -1])
LENGTHS = np.full(3, LENGTH_M)

BAD_INPUTS = [
    pytest.param(
        dict(values=BED.reshape(1, 3), receiver=CHAIN, edge_length=LENGTHS),
        "values must be one-dimensional",
        id="values not one-dimensional",
    ),
    pytest.param(
        dict(values=BED, receiver=CHAIN[:2], edge_length=LENGTHS),
        r"receiver must have shape \(3,\)",
        id="receiver of wrong length",
    ),
    pytest.param(
        dict(values=BED, receiver=CHAIN.astype(float), edge_length=LENGTHS),
        "receiver must hold integer indices",
        id="receiver as floats",
    ),
    pytest.param(
        dict(values=BED, receiver=np.array([1, 3, -1]), edge_length=LENGTHS),
        r"receiver of node 1 is 3, outside \[-1, 2\]",
        id="receiver out of range",
    ),
    pytest.param(
        dict(values=BED, receiver=CHAIN, edge_length=LENGTHS[:2]),
        r"edge_length must have shape \(3,\)",
        id="edge length of wrong length",
    ),
    pytest.param(
        dict(values=BED, receiver=CHAIN, edge_length=np.array([25.0, -1.0, 25.0])),
        "edge length of node 1 must be finite and non-negative",
        id="negative edge length",
    ),
    pytest.param(
        dict(values=np.array([5.0, np.nan, 3.0]), receiver=CHAIN, edge_length=LENGTHS),
        "value of measured node 1 is not finite",
        id="measured value is nan",
    ),
    pytest.param(
        dict(values=BED, receiver=CHAIN, edge_length=LENGTHS, min_slope=-1.0),
        "min_slope must be finite and non-negative",
        id="negative minimum slope",
    ),
    pytest.param(
        dict(values=BED, receiver=CHAIN, edge_length=LENGTHS, gap=np.zeros(2, dtype=bool)),
        r"gap must have shape \(3,\)",
        id="gap mask of wrong length",
    ),
    pytest.param(
        dict(values=BED, receiver=CHAIN, edge_length=LENGTHS, cut=np.zeros(3)),
        "cut must be a boolean mask",
        id="cut mask not boolean",
    ),
    pytest.param(
        dict(
            values=np.array([np.nan]),
            receiver=np.array([-1]),
            edge_length=np.zeros(1),
            gap=np.array([True]),
        ),
        "gap node 0 has no measured node",
        id="isolated gap without raw value",
    ),
]


@pytest.mark.parametrize(("kwargs", "message"), BAD_INPUTS)
def test_bad_inputs_refused(kwargs, message):
    with pytest.raises(TerrainError, match=message):
        fit_bed_on_tree(**kwargs)


def chain_receiver(n_nodes):
    return np.r_[np.arange(1, n_nodes), -1]


def exact_fit(values, receiver, cut):
    # Bounded least squares: a node is its receiver plus a non-negative step,
    # a root (or the node above a cut) is free.
    n = values.size
    down = np.where(cut, -1, receiver)
    # x = path @ t: a node is the sum of the steps from its root down to it.
    path = np.zeros((n, n))
    for node in range(n):
        current = node
        while current >= 0:
            path[node, current] = 1.0
            current = int(down[current])
    lower = np.where(down >= 0, 0.0, -np.inf)
    result = lsq_linear(path, values, bounds=(lower, np.inf), method="bvls", tol=1e-14)
    return path @ result.x


def test_exact_least_squares_on_small_trees():
    # With min_slope = 0 the fit must be the reference, so a pooling without
    # the frontier re-exposure (or none at all) fails here.
    rng = np.random.default_rng(1999)
    worst = 0.0
    for _ in range(300):
        n = int(rng.integers(3, 14))
        # Receivers point to a lower index, so a node's root is node 0 or a cut.
        receiver = np.r_[-1, [rng.integers(0, i) for i in range(1, n)]].astype(np.int64)
        values = rng.normal(0.0, 1.0, n)
        cut = (rng.random(n) < 0.1) & (receiver >= 0)

        fit = fit_bed_on_tree(values, receiver, np.full(n, LENGTH_M), cut=cut, min_slope=0.0)

        worst = max(worst, float(np.abs(fit.values - exact_fit(values, receiver, cut)).max()))
        assert fit.rises_after_fit == 0
        assert fit.closing_raised == 0
    assert worst < 1e-8


def test_two_rises_pool_again_once_they_cross():
    # Chain, head first: 3, 1, 2, 0, 4. The rise 1 -> 2 pools to 1.5 first, the
    # rise 0 -> 4 pools to 2 later and sits above it. The four lower nodes end
    # in one block at 1.75, the least-squares solution.
    values = np.array([3.0, 1.0, 2.0, 0.0, 4.0])

    fit = fit_bed_on_tree(values, chain_receiver(5), np.ones(5), min_slope=0.0)

    np.testing.assert_allclose(fit.values, [3.0, 1.75, 1.75, 1.75, 1.75], atol=1e-12)
    assert (fit.violations_before, fit.violations_after) == (2, 0)
    (block,) = fit.blocks
    np.testing.assert_array_equal(block.nodes, [1, 2, 3, 4])


def test_mean_of_a_symmetric_noise_is_kept():
    # Pooling conserves the sum of the bed. Without a minimum drop only the
    # flat-run pass moves values, by less than FLAT_TOL_M. The minimum drop
    # only raises, by at most min_slope times the longest pooled run (a few
    # millimeters here, against a 0.3 m noise).
    n_nodes = 1000
    rng = np.random.default_rng(7)
    bed = 1.0e-3 * LENGTH_M * np.arange(n_nodes - 1, -1, -1)
    values = bed + rng.uniform(-0.3, 0.3, n_nodes)
    receiver = chain_receiver(n_nodes)
    length = np.full(n_nodes, LENGTH_M)

    flat = fit_bed_on_tree(values, receiver, length, min_slope=0.0)
    fit = fit_bed_on_tree(values, receiver, length, min_slope=MIN_SLOPE)

    assert fit.raised > 100 and fit.lowered > 100
    assert abs(flat.mean_bias_m) < FLAT_TOL_M
    longest_run_m = LENGTH_M * max(block.nodes.size for block in fit.blocks)
    assert 0.0 <= fit.mean_bias_m <= MIN_SLOPE * longest_run_m


def test_entry_of_a_long_flat_run_keeps_the_minimum_drop():
    # The minimum drop tilts a flat run of 10 pixels about its level and lifts
    # its head by half the tilt. The node just above (10.0002) would end below
    # that head, so the closing pass raises it by just enough.
    run = 10
    values = np.r_[11.0, 10.0002, np.full(run, 10.0), 9.0]

    fit = fit_bed_on_tree(
        values, chain_receiver(values.size), np.full(values.size, LENGTH_M), min_slope=MIN_SLOPE
    )

    lift = MIN_SLOPE * LENGTH_M * (run - 1) / 2
    np.testing.assert_allclose(fit.values[2], 10.0 + lift)
    np.testing.assert_allclose(fit.values[run + 1], 10.0 - lift)
    np.testing.assert_allclose(fit.values[1], 10.0 + lift + MIN_SLOPE * LENGTH_M)
    np.testing.assert_allclose(fit.min_drop_max_lift_m, lift)
    assert fit.rises_after_fit == 0
    assert fit.violations_after == 1
    assert fit.closing_raised == 1
    np.testing.assert_allclose(
        fit.closing_max_raise_m, 10.0 + lift + MIN_SLOPE * LENGTH_M - 10.0002
    )


ROWS, COLS, RES, AXIS, JUNCTION, MIN_SLOPE = 40, 21, 25.0, 10, 15, 1.0e-4
TRANSFORM = from_origin(0.0, ROWS * RES, RES, RES)
EAST, SOUTH = 2, 8


def _valley(seed: int = 7, sd: float = 0.4) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    rows, cols = np.arange(ROWS)[:, None], np.arange(COLS)[None, :]
    top = 100.0 - 0.004 * RES * rows + 2.0 * np.abs(cols - AXIS) + 0.5
    channel = np.zeros((ROWS, COLS), dtype=bool)
    channel[:, AXIS] = True
    channel[JUNCTION, 2:AXIS] = True
    d8 = np.where(cols < AXIS, EAST, 32) * np.ones((ROWS, 1), dtype=int)
    d8[:, AXIS] = SOUTH
    d8[ROWS - 1, AXIS] = 0
    bed = np.full((ROWS, COLS), np.nan)
    bed[:, AXIS] = 100.0 - 0.004 * RES * np.arange(ROWS)
    bed[JUNCTION, 2:AXIS] = bed[JUNCTION, AXIS] + 0.01 * RES * (AXIS - np.arange(2, AXIS))
    noise = np.random.default_rng(seed).normal(0.0, sd, size=(ROWS, COLS))
    top = np.where(channel, bed + noise, top).astype("float32")
    return top, channel, d8


def _fit_column(top, channel, d8, transform, *, min_slope=1.0e-4, barriers=(), lakes=(), gap=None):
    dem = Raster(top, tuple(transform)[:6], "EPSG:2154", -9999.0)
    pointer = Raster(d8.astype("int16"), dem.transform, "EPSG:2154", -32768)
    barriers = [Barrier(*row) for row in barriers]
    fitted, report = regularize_bed(
        dem, pointer, channel, BedRegularization(min_slope=min_slope), barriers, lakes, gap
    )
    return fitted.values, report


def test_fit_moves_the_channel_only() -> None:
    top, channel, d8 = _valley()
    out, report = _fit_column(top, channel, d8, TRANSFORM, min_slope=MIN_SLOPE)
    moved = out != top
    assert moved.any()
    assert not (moved & ~channel).any()
    assert out.dtype == top.dtype
    assert report.channel_pixels == int(channel.sum())
    tree = pixel_tree(channel, d8, res_x=RES, res_y=RES)
    edges = np.flatnonzero(tree.receiver >= 0)
    receiver = tree.receiver[edges]
    up, down = (tree.rows[edges], tree.cols[edges]), (tree.rows[receiver], tree.cols[receiver])
    assert (top[up] < top[down]).sum() > 10
    assert report.violations_before > 10
    assert report.rises_after_fit == 0
    # float32 holds a 100 m bed to about 1e-5 m.
    drop = out[up].astype(float) - out[down].astype(float)
    assert (drop >= MIN_SLOPE * tree.edge_length[edges] - 1e-4).all()
    assert report.raised > 0 and report.lowered > 0
    assert abs(report.mean_bias_m) < 0.01


def test_pixel_tree() -> None:
    _, channel, d8 = _valley()
    corner, pointer = np.zeros((3, 3), dtype=bool), np.zeros((3, 3), dtype=int)
    corner[0, 0] = corner[1, 1] = True
    pointer[0, 0] = 4  # south-east
    tree = pixel_tree(channel, d8, res_x=RES, res_y=RES)
    diagonal = pixel_tree(corner, pointer, res_x=RES, res_y=RES)
    assert int((tree.receiver < 0).sum()) == 1
    last = np.flatnonzero((tree.rows == JUNCTION) & (tree.cols == AXIS - 1))[0]
    junction = tree.receiver[last]
    assert (tree.rows[junction], tree.cols[junction]) == (JUNCTION, AXIS)
    assert tree.edge_length[last] == pytest.approx(RES)
    first = np.flatnonzero((diagonal.rows == 0) & (diagonal.cols == 0))[0]
    assert diagonal.edge_length[first] == pytest.approx(RES * np.sqrt(2.0))


def test_confluence_block_report() -> None:
    top, channel, d8 = _valley(sd=0.0)
    top[JUNCTION, AXIS] += 1.0
    _, report = _fit_column(top, channel, d8, TRANSFORM, min_slope=MIN_SLOPE)
    amplitudes = [block["amplitude_m"] for block in report.confluence_blocks]
    assert amplitudes
    assert amplitudes == sorted(amplitudes, reverse=True)
    junction_xy = [(AXIS + 0.5) * RES, (ROWS - JUNCTION - 0.5) * RES]
    held = [block for block in report.confluence_blocks if junction_xy in block["confluences"]]
    assert len(held) == 1
    assert held[0]["pixels"] >= 3
    assert held[0]["max_raise_m"] > 0.2
    assert held[0]["max_lowering_m"] > 0.5


# A straight channel down the middle column of a 25 m grid. The gap case puts a
# capped embankment on the bed; the weir case is the reach of a weir with a 2 m
# drop and an undeclared bump below its foot; the dam case is a pond held by a
# crest 10 m above it.

MID = 1


def _column(values: list[float]):
    rows = len(values)
    transform = from_origin(0.0, rows * RES, RES, RES)
    top = np.full((rows, 3), 200.0, dtype="float32")
    top[:, MID] = values
    channel = np.zeros((rows, 3), dtype=bool)
    channel[:, MID] = True
    d8 = np.full((rows, 3), SOUTH, dtype=int)
    d8[-1, :] = 0
    return top, channel, d8, transform


def _point(transform, row: int, dx: float = 0.0) -> Point:
    x, y = xy(transform, row, MID)
    return Point(x + dx, y)


BED = [10.0 - 0.25 * i for i in range(11)]
EMBANKMENT = 5


def test_notch_pixel_is_a_gap() -> None:
    values = list(BED)
    values[EMBANKMENT] += 1.5  # what the cap of the notch left of the embankment
    top, channel, d8, transform = _column(values)
    gap = np.zeros_like(channel)
    gap[EMBANKMENT, MID] = True
    as_bump, _ = _fit_column(top, channel, d8, transform)
    out, report = _fit_column(top, channel, d8, transform, gap=gap)
    assert as_bump[EMBANKMENT - 1, MID] > BED[EMBANKMENT - 1] + 0.4
    np.testing.assert_allclose(out[:, MID], BED, atol=1e-5)
    assert report.gap_pixels == 1
    assert (report.raised, report.lowered) == (0, 0)


# 0 (head) -> 1 -> 2 (weir crest) -> 3 (foot) -> 4 (bump) -> 5 (root).
WEIR_REACH = [12.5, 12.2, 12.0, 10.0, 15.0, 9.0]
WEIR = 2


def _weirs(transform, *, dx: float = 0.0):
    return [("weir", "moulin", 2.0, _point(transform, WEIR, dx))]


# fmt: off
@pytest.mark.parametrize(
    ("make", "lake", "cuts", "skipped"),
    [
        (_weirs, False, 1, {}),
        (lambda t: _weirs(t, dx=20.0), False, 1, {}),
        (lambda t: _weirs(t, dx=40.0), False, 0, {"off_channel": 1}),
        (_weirs, True, 0, {"in_lake": 1}),
        (lambda t: _weirs(t) + [("dam", "", np.nan, _point(t, WEIR, 5.0))], False, 1, {"same_pixel": 1}),
    ],
    ids=["at the crest", "within the radius", "beyond the radius", "in a declared lake", "two on one pixel"],
)
# fmt: on
def test_weir_cut(make, lake, cuts, skipped):
    top, channel, d8, transform = _column(WEIR_REACH)
    rows = len(WEIR_REACH)
    lakes = [box(0.0, (rows - WEIR - 2) * RES, 3 * RES, (rows - WEIR) * RES)] if lake else []
    out, report = _fit_column(top, channel, d8, transform, barriers=make(transform), lakes=lakes)
    assert len(report.cuts) == cuts
    assert report.barriers_skipped == skipped
    if cuts:
        # The reach above the drop is kept, and the foot is pooled with the bump.
        np.testing.assert_allclose(out[: WEIR + 1, MID], WEIR_REACH[: WEIR + 1])
        assert (report.climbs_at_cuts, report.violations_after) == (1, 0)
        cut = report.cuts[0]
        assert (cut["kind"], cut["name"], cut["drop_m"]) == ("weir", "moulin", 2.0)
        assert cut["climb_m"] == pytest.approx(12.5 + 1.0e-4 * RES / 2 - 12.0, abs=1e-4)
    elif lake:
        assert report.lake_pixels == 2
        np.testing.assert_array_equal(out[WEIR : WEIR + 2, MID], top[WEIR : WEIR + 2, MID])
    else:
        # Uncut, the fit rises at the crest.
        assert out[WEIR, MID] > WEIR_REACH[WEIR] + 0.1
        assert _fit_column(top, channel, d8, transform)[0][WEIR, MID] > WEIR_REACH[WEIR] + 0.1


POND = CREST = 40
POND_LEVEL, CREST_LEVEL, VALLEY = 300.0, 310.0, 280.0
DAM_REACH = [POND_LEVEL] * POND + [CREST_LEVEL] + [VALLEY - 0.1 * i for i in range(10)]


@pytest.mark.parametrize("snapped", [CREST, CREST - 1], ids=["crest", "pond-side foot"])
def test_dam_leaves_the_pond_untouched(snapped) -> None:
    top, channel, d8, transform = _column(DAM_REACH)
    dam = [("dam", "barrage", 10.0, _point(transform, snapped))]
    uncut, _ = _fit_column(top, channel, d8, transform)
    out, report = _fit_column(top, channel, d8, transform, barriers=dam)
    assert uncut[: POND - 1, MID].mean() > POND_LEVEL + 0.2
    # The pond above the snapped pixel is a tree of its own, tilted about its level.
    pond = out[:snapped, MID].astype(float)
    np.testing.assert_allclose(pond.mean(), POND_LEVEL, atol=1e-4)
    assert pond.max() - pond.min() <= 1.0e-4 * RES * (snapped - 1) + 1e-4
    np.testing.assert_array_equal(out[snapped : CREST + 1, MID], top[snapped : CREST + 1, MID])
    assert len(report.cuts) == 1


LAKE_ROWS = slice(5, 15)
LAKE_REACH = (
    [306.0, 305.0, 305.4, 304.0, 303.0] + [300.0] * 10 + [299.0, 298.0, 298.6, 297.0, 296.0]
)


def test_lake_keeps_its_surface() -> None:
    top, channel, d8, transform = _column(LAKE_REACH)
    rows = len(LAKE_REACH)
    lake = box(0.0, (rows - LAKE_ROWS.stop) * RES, 3 * RES, (rows - LAKE_ROWS.start) * RES)
    out, report = _fit_column(top, channel, d8, transform, lakes=[lake])
    np.testing.assert_array_equal(out[LAKE_ROWS, MID], top[LAKE_ROWS, MID])
    assert report.lake_pixels == 10
    assert report.channel_pixels == rows - 10
    for reach in (slice(0, LAKE_ROWS.start), slice(LAKE_ROWS.stop, rows)):
        assert (np.diff(out[reach, MID].astype(float)) < 0).all()
    assert report.rises_after_fit == 0


def test_no_channel_pixel() -> None:
    top, channel, d8, transform = _column(BED)
    out, report = _fit_column(top, np.zeros_like(channel), d8, transform)
    np.testing.assert_array_equal(out, top)
    assert report.channel_pixels == 0


GRID = from_origin(0.0, 10_000.0, 10.0, 10.0)  # 1000 x 1000 pixels of 10 m


@pytest.mark.parametrize(
    ("bounds", "margin", "kept"),
    [
        ((4000.0, 4000.0, 5000.0, 5000.0), 0.0, 100 * 100),
        ((4000.0, 4000.0, 5000.0, 5000.0), 100.0, 120 * 120),
        ((50_000.0, 0.0, 60_000.0, 1000.0), 0.0, 0),
    ],
    ids=["inside", "margin widens", "off the grid"],
)
def test_domain_window(bounds, margin, kept) -> None:
    channel = np.ones((1000, 1000), dtype=bool)
    window = window_channel(channel, tuple(GRID)[:6], bounds, margin)
    assert window.sum() == kept
    assert bool(window[500, 450]) is (kept > 0)  # inside the domain bounds
    assert not window[0, 0]
    assert channel.all()  # the input is left alone
    assert WINDOW_MARGIN_M == 2000.0




def case_valley():
    """The noisy valley of the v2 comparison: a tributary, a weir, a dam, a lake, a notch gap."""
    rows, cols = np.arange(ROWS)[:, None], np.arange(COLS)[None, :]
    top = 100 - 0.004 * RES * rows + 2 * np.abs(cols - AXIS) + 0.5
    channel = np.zeros((ROWS, COLS), bool)
    channel[:, AXIS] = True
    channel[JUNCTION, 2:AXIS] = True
    d8 = np.where(cols < AXIS, 2, 32) * np.ones((ROWS, 1), int)
    d8[:, AXIS] = 8
    d8[ROWS - 1, AXIS] = 0
    bed = np.full((ROWS, COLS), np.nan)
    bed[:, AXIS] = 100 - 0.004 * RES * np.arange(ROWS)
    bed[JUNCTION, 2:AXIS] = bed[JUNCTION, AXIS] + 0.01 * RES * (AXIS - np.arange(2, AXIS))
    noise = np.random.default_rng(11).normal(0, 0.4, (ROWS, COLS))
    top = np.where(channel, bed + noise, top).astype("float32")
    gap = np.zeros((ROWS, COLS), bool)
    gap[25:27, AXIS] = True
    top[25:27, AXIS] += 2
    x = (AXIS + 0.5) * RES

    def y(row):
        return ROWS * RES - (row + 0.5) * RES

    barriers = [
        Barrier("weir", "w1", 1.5, Point(x + 5, y(30))),
        Barrier("dam", "", float("nan"), Point(x, y(8))),
    ]
    lake = [box(0, ROWS * RES - 20 * RES, COLS * RES, ROWS * RES - 18 * RES)]
    return top, channel, d8, gap, barriers, lake


def test_chain_equals_the_v2_numbers() -> None:
    top, channel, d8, gap, barriers, lakes = case_valley()
    transform = (RES, 0.0, 0.0, 0.0, -RES, ROWS * RES)
    dem = Raster(top, transform, "EPSG:2154", -9999.0)
    pointer = Raster(d8.astype("int16"), transform, "EPSG:2154", -32768)
    fitted, report = regularize_bed(
        dem, pointer, channel, BedRegularization(), barriers, lakes, gap, 30.0
    )
    digest = hashlib.sha256(fitted.values.tobytes()).hexdigest()[:16]
    assert digest == "3165102b9bc2621e"
    assert fitted.values.dtype == top.dtype
    assert (report.channel_pixels, report.lake_pixels, report.gap_pixels) == (46, 2, 2)
    assert (len(report.cuts), report.barriers_skipped) == (2, {})
    assert (report.raised, report.lowered, report.violations_before) == (20, 17, 22)
    assert bed_document(report)["cut_pixels"] == 2
    assert fitted.transform == dem.transform


def test_barriers_of_keeps_weirs_and_dams() -> None:
    import geopandas as gpd

    frame = gpd.GeoDataFrame(
        {"kind": [" Weir ", "road", "dam"], "name": ["a", "b", "c"], "drop_m": [2.0, 9.0, "?"]},
        geometry=[Point(0, 0), Point(1, 1), Point(2, 2)],
        crs="EPSG:2154",
    )
    kept = barriers_of(frame)
    assert [(b.kind, b.name) for b in kept] == [("weir", "a"), ("dam", "c")]
    assert kept[0].drop_m == 2.0
    assert np.isnan(kept[1].drop_m)
