"""The laws of the bed regularisation, on small synthetic trees and rasters.

The fit is the weighted least-squares bed that never rises downstream and keeps a
minimum drop per metre (Pardalos and Xue, 1999). The laws checked here: the fit is
monotone with the minimum drop on every uncut edge, an already monotone bed is returned
unchanged (the least change), a single rise pools to its mean, a flat run keeps its mean
and is tilted about it, gaps are interpolated along the chain, and a cut edge (weir, dam)
is not constrained. One table row per case; the exact-squares test compares the fit to an
independent bounded least-squares solver.
"""

from __future__ import annotations

import numpy as np
import pytest
from hypothesis import given
from hypothesis import strategies as st
from rasterio.transform import from_origin, xy
from scipy.optimize import lsq_linear
from shapely.geometry import Point, box

from hydromodpy.errors import TerrainError
from hydromodpy.terrain.bed import (
    WINDOW_MARGIN_M,
    Barrier,
    Bed,
    ConfluenceBlock,
    PooledBlock,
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


def chain_receiver(n_nodes: int) -> np.ndarray:
    return np.r_[np.arange(1, n_nodes), -1]


# The monotonicity laws, one row per tree shape.

TREE_CASES = {
    "chain with a rise": ([5.0, 4.0, 3.0, 3.6, 2.0], [1, 2, 3, 4, -1], {}),
    "confluence": ([13.0, 12.0, 11.0, 8.0, 14.0, 10.0], [1, 2, 3, -1, 5, 2], {}),
    "forest of two stems": (
        [6.0, 4.0, 5.0, 1.0, 3.0, 2.5, 2.9, 2.0, 0.5],
        [1, 2, 3, -1, 5, 6, 7, 8, -1],
        {},
    ),
    "gaps on a bed": (
        [0.25 * i for i in range(11)],
        chain_receiver(11),
        {"gap": np.isin(np.arange(11), [5, 6])},
    ),
    "a cut at the weir crest": (
        [12.5, 12.2, 12.0, 10.0, 15.0, 9.0],
        [1, 2, 3, 4, 5, -1],
        {"cut": np.arange(6) == 2},
    ),
}


@pytest.mark.parametrize(
    ("values", "receiver", "kwargs"), TREE_CASES.values(), ids=list(TREE_CASES)
)
def test_the_fit_never_rises_downstream_and_keeps_the_minimum_drop(
    values, receiver, kwargs
) -> None:
    cut = np.asarray(kwargs.get("cut", np.zeros(len(values), dtype=bool)))
    fit = fit_tree(values, receiver, min_slope=MIN_SLOPE, **kwargs)

    edges = np.flatnonzero((np.asarray(receiver) >= 0) & ~cut)
    drop = fit.values[edges] - fit.values[np.asarray(receiver)[edges]]
    assert (drop >= DROP_M - 1e-12).all()
    assert fit.rises_after_fit == 0
    assert fit.violations_after == 0


def test_a_single_rise_pools_to_the_mean_then_tilts_about_it() -> None:
    fit = fit_tree([5.0, 4.0, 3.0, 3.6, 2.0], [1, 2, 3, 4, -1], min_slope=MIN_SLOPE)

    # Nodes 2 and 3 pool to their mean 3.3; the minimum drop tilts the pool about it.
    np.testing.assert_allclose(
        fit.values, [5.0, 4.0, 3.3 + DROP_M / 2, 3.3 - DROP_M / 2, 2.0], atol=1e-12
    )
    assert (fit.violations_before, fit.violations_after) == (1, 0)
    assert (fit.raised, fit.lowered) == (1, 1)


def test_a_confluence_pools_the_tributary_end_with_the_junction() -> None:
    # Nodes 1 and 5 both drain to node 2; node 5 rises into it, so the fit pools 5 with 2.
    fit = fit_tree([13.0, 12.0, 11.0, 8.0, 14.0, 10.0], [1, 2, 3, -1, 5, 2], min_slope=MIN_SLOPE)

    assert len(fit.blocks) == 1
    block = fit.blocks[0]
    assert isinstance(block, PooledBlock)
    assert set(block.nodes) == {2, 5}
    assert block.holds_confluence
    # Each of the two pooled nodes moves half a metre, one up and one down.
    assert block.max_raise_m == pytest.approx(0.5, abs=0.01)
    assert block.max_lowering_m == pytest.approx(0.5, abs=0.01)
    assert block.amplitude_m == max(block.max_raise_m, block.max_lowering_m)


def test_the_closing_pass_reports_what_it_raised() -> None:
    # The flat run {1, 2} is tilted about its mean, which lifts its head above node 0's
    # reach: the closing pass raises node 0 to keep the minimum drop on edge 0 -> 1.
    fit = fit_tree([5.001, 5.0, 5.0, 4.0], [1, 2, 3, -1], min_slope=MIN_SLOPE)

    assert fit.values[0] == pytest.approx(5.001 + fit.closing_max_raise_m)
    assert fit.closing_raised == 1
    assert fit.closing_max_raise_m == pytest.approx(0.00275, abs=1e-6)
    # The tilt alone lifts the head of the run by half its length times the slope.
    assert fit.min_drop_max_lift_m == pytest.approx(DROP_M / 2, abs=1e-9)
    # One edge was short after the tilt, the closing pass left none short.
    assert fit.violations_after == 1
    drop = fit.values[:-1] - fit.values[1:]
    assert (drop >= DROP_M - 1e-12).all()


def test_a_long_flat_run_keeps_its_mean() -> None:
    # 400 pixels at 300 m under one pixel at 300.5 m: the run is tilted about its mean.
    n_flat = 400
    values = np.r_[300.5, np.full(n_flat, 300.0)]
    fit = fit_tree(values, chain_receiver(values.size), min_slope=MIN_SLOPE)

    flat = fit.values[1:]
    half_tilt = DROP_M * (n_flat - 1) / 2
    np.testing.assert_allclose(flat.mean(), 300.0, atol=1e-9)
    np.testing.assert_allclose([flat[0], flat[-1]], [300.0 + half_tilt, 300.0 - half_tilt])
    assert np.all(np.diff(fit.values) <= -DROP_M + 1e-9)


def test_an_already_monotone_bed_is_returned_unchanged() -> None:
    values = np.array([10.0, 9.5, 9.0, 8.0, 7.0])
    fit = fit_tree(values, chain_receiver(5), min_slope=MIN_SLOPE)

    np.testing.assert_allclose(fit.values, values, atol=1e-12)
    assert (fit.raised, fit.lowered) == (0, 0)


def test_a_gap_is_interpolated_along_the_chain() -> None:
    fit = fit_tree(
        [10.0, np.nan, 4.0],
        [1, 2, -1],
        gap=np.array([False, True, False]),
        min_slope=0.0,
    )

    assert fit.values[1] == pytest.approx(7.0)  # halfway between the two measured ends


def test_a_cut_edge_is_not_constrained() -> None:
    # 0 -> 1 -> 2 (weir crest) -> 3 (foot) -> 4 (bump) -> 5 (root).
    values = np.array([12.5, 12.2, 12.0, 10.0, 15.0, 9.0])
    receiver = [1, 2, 3, 4, 5, -1]

    uncut = fit_tree(values, receiver, min_slope=MIN_SLOPE)
    fit = fit_tree(values, receiver, cut=np.arange(6) == 2, min_slope=MIN_SLOPE)

    assert uncut.values[2] > values[2] + 0.1  # without the cut, the crest is lifted
    np.testing.assert_allclose(
        fit.values[:3], values[:3]
    )  # with the cut, the pond side keeps its bed
    assert fit.climbs_at_cuts == 1
    assert fit.violations_after == 0


# The fit against an independent solver: bounded least squares on the step variables.


def exact_fit(values, receiver, cut):
    # A node is its receiver plus a non-negative step; a root (or the node above a
    # cut) is free. Minimising the squared steps under those bounds is the same problem.
    n = values.size
    down = np.where(cut, -1, receiver)
    path = np.zeros((n, n))
    for node in range(n):
        current = node
        while current >= 0:
            path[node, current] = 1.0
            current = int(down[current])
    lower = np.where(down >= 0, 0.0, -np.inf)
    result = lsq_linear(path, values, bounds=(lower, np.inf), method="bvls", tol=1e-14)
    return path @ result.x


def test_the_fit_is_the_exact_weighted_least_squares_on_small_trees() -> None:
    rng = np.random.default_rng(1999)
    worst = 0.0
    for _ in range(100):
        n = int(rng.integers(3, 14))
        # Receivers point to a lower index, so the tree is acyclic.
        receiver = np.r_[-1, [rng.integers(0, i) for i in range(1, n)]].astype(np.int64)
        values = rng.normal(0.0, 1.0, n)
        cut = (rng.random(n) < 0.1) & (receiver >= 0)

        fit = fit_bed_on_tree(values, receiver, np.full(n, LENGTH_M), cut=cut, min_slope=0.0)
        reference = exact_fit(values, receiver, cut)

        worst = max(worst, float(np.abs(fit.values - reference).max()))
        assert fit.rises_after_fit == 0
    assert worst < 1e-8


# Refusals: one row per refusal, the error class and its code.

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
    pytest.param(
        dict(
            values=np.arange(5.0),
            receiver=np.array([-1, 2, 3, 1, 1]),
            edge_length=np.full(5, LENGTH_M),
        ),
        r"receiver holds a cycle through node [123]\b",
        id="cycle",
    ),
]


@pytest.mark.parametrize(("kwargs", "message"), BAD_INPUTS)
def test_bad_inputs_are_refused(kwargs, message) -> None:
    with pytest.raises(TerrainError, match=message) as raised:
        fit_bed_on_tree(**kwargs)
    assert raised.value.code == "E1003"


# The pixel tree and the window.


def test_pixel_tree() -> None:
    channel = np.ones((3, 3), dtype=bool)
    pointer = np.full((3, 3), 8, dtype=int)  # south
    pointer[2, :] = 0  # no code on the last row

    tree = pixel_tree(channel, pointer, res_x=25.0, res_y=25.0)

    for row in range(2):
        for col in range(3):
            node = row * 3 + col
            assert tree.receiver[node] == (row + 1) * 3 + col
            assert tree.edge_length[node] == pytest.approx(25.0)
    assert (tree.receiver[6:] == -1).all()  # the last row drains off the grid: roots
    assert (tree.edge_length[tree.receiver < 0] == 0.0).all()

    pointer = np.zeros((3, 3), dtype=int)
    pointer[0, 0] = 4  # south-east
    pointer[0, 2] = 2  # east, off the grid
    tree = pixel_tree(channel, pointer, res_x=25.0, res_y=25.0)
    assert tree.receiver[0] == 1 * 3 + 1
    assert tree.edge_length[0] == pytest.approx(25.0 * np.sqrt(2.0))
    assert tree.receiver[2] == -1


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
def test_the_domain_window_keeps_the_bounds_plus_the_margin(bounds, margin, kept) -> None:
    channel = np.ones((1000, 1000), dtype=bool)

    window = window_channel(channel, tuple(GRID)[:6], bounds, margin)

    assert window.sum() == kept
    assert bool(window[500, 450]) is (kept > 0)
    assert not window[0, 0]
    assert channel.all()  # the input is left alone
    assert WINDOW_MARGIN_M == 2000.0


# The fit on a raster column and a raster valley.

ROWS, COLS, RES, AXIS, JUNCTION = 40, 21, 25.0, 10, 15
TRANSFORM = from_origin(0.0, ROWS * RES, RES, RES)
EAST, SOUTH = 2, 8


def _valley(seed: int = 7, sd: float = 0.4):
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


def _fit(top, channel, d8, transform, *, min_slope=MIN_SLOPE, barriers=(), lakes=(), gap=None):
    dem = Raster(top, tuple(transform)[:6], "EPSG:2154", -9999.0)
    pointer = Raster(d8.astype("int16"), dem.transform, "EPSG:2154", -32768)
    barriers = [Barrier(*row) for row in barriers]
    fitted, report = regularize_bed(
        dem, pointer, channel, Bed(min_slope=min_slope), barriers, lakes, gap
    )
    return fitted.values, report


def test_the_fit_moves_the_channel_pixels_only() -> None:
    top, channel, d8 = _valley()

    out, report = _fit(top, channel, d8, TRANSFORM)

    moved = out != top
    assert moved.any()
    assert not (moved & ~channel).any()  # off the channel the ground is the ground
    assert out.dtype == top.dtype
    assert report.channel_pixels == int(channel.sum())
    tree = pixel_tree(channel, d8, res_x=RES, res_y=RES)
    edges = np.flatnonzero(tree.receiver >= 0)
    down = tree.receiver[edges]
    up = (tree.rows[edges], tree.cols[edges])
    down_rc = (tree.rows[down], tree.cols[down])
    assert (top[up] < top[down_rc]).sum() > 10  # the noise really rises downstream
    assert report.violations_before > 10
    assert report.rises_after_fit == 0
    drop = out[up].astype(float) - out[down_rc].astype(float)
    assert (drop >= MIN_SLOPE * tree.edge_length[edges] - 1e-4).all()
    assert report.raised > 0 and report.lowered > 0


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


def test_a_notch_pixel_is_a_gap() -> None:
    bed = [10.0 - 0.25 * i for i in range(11)]
    bed[5] += 1.5  # what the cap of the notch left of the embankment
    top, channel, d8, transform = _column(bed)
    gap = np.zeros_like(channel)
    gap[5, MID] = True

    as_bump, _ = _fit(top, channel, d8, transform)
    out, report = _fit(top, channel, d8, transform, gap=gap)

    assert as_bump[4, MID] > bed[4] + 0.4  # read as a bump, the pixel lifts its reach
    np.testing.assert_allclose(out[:, MID], [10.0 - 0.25 * i for i in range(11)], atol=1e-5)
    assert report.gap_pixels == 1
    assert (report.raised, report.lowered) == (0, 0)


WEIR_REACH = [12.5, 12.2, 12.0, 10.0, 15.0, 9.0]
WEIR = 2


@pytest.mark.parametrize(
    ("make", "lake", "cuts", "skipped"),
    [
        (lambda t: [("weir", "moulin", 2.0, _point(t, WEIR))], False, 1, {}),
        (lambda t: [("weir", "moulin", 2.0, _point(t, WEIR, 20.0))], False, 1, {}),
        (lambda t: [("weir", "moulin", 2.0, _point(t, WEIR, 40.0))], False, 0, {"off_channel": 1}),
        (lambda t: [("weir", "moulin", 2.0, _point(t, WEIR))], True, 0, {"in_lake": 1}),
        (
            lambda t: [
                ("weir", "moulin", 2.0, _point(t, WEIR)),
                ("dam", "", np.nan, _point(t, WEIR, 5.0)),
            ],
            False,
            1,
            {"same_pixel": 1},
        ),
    ],
    ids=[
        "at the crest",
        "within the radius",
        "beyond the radius",
        "in a declared lake",
        "two on one pixel",
    ],
)
def test_a_barrier_cuts_the_tree_at_the_snapped_pixel(make, lake, cuts, skipped) -> None:
    top, channel, d8, transform = _column(WEIR_REACH)
    rows = len(WEIR_REACH)
    lakes = [box(0.0, (rows - WEIR - 2) * RES, 3 * RES, (rows - WEIR) * RES)] if lake else []

    out, report = _fit(top, channel, d8, transform, barriers=make(transform), lakes=lakes)

    assert len(report.cuts) == cuts
    assert report.barriers_skipped == skipped
    if cuts:
        # The reach above the drop keeps its bed, and the edge at the cut may climb.
        np.testing.assert_allclose(out[: WEIR + 1, MID], WEIR_REACH[: WEIR + 1])
        assert (report.climbs_at_cuts, report.violations_after) == (1, 0)
        cut = report.cuts[0]
        assert (cut["kind"], cut["name"], cut["drop_m"]) == ("weir", "moulin", 2.0)
    elif lake:
        assert report.lake_pixels == 2
        np.testing.assert_array_equal(out[WEIR : WEIR + 2, MID], top[WEIR : WEIR + 2, MID])
    else:
        assert out[WEIR, MID] > WEIR_REACH[WEIR] + 0.1  # uncut, the fit lifts the crest


POND, CREST = 40, 40
DAM_REACH = [300.0] * POND + [310.0] + [280.0 - 0.1 * i for i in range(10)]


@pytest.mark.parametrize("snapped", [CREST, CREST - 1], ids=["crest", "pond-side foot"])
def test_a_dam_leaves_the_pond_its_own_tree(snapped) -> None:
    top, channel, d8, transform = _column(DAM_REACH)
    dam = [("dam", "barrage", 10.0, _point(transform, snapped))]

    uncut, _ = _fit(top, channel, d8, transform)
    out, report = _fit(top, channel, d8, transform, barriers=dam)

    assert uncut[: POND - 1, MID].mean() > 300.0 + 0.2  # uncut, the pond is lifted
    pond = out[:snapped, MID].astype(float)
    np.testing.assert_allclose(pond.mean(), 300.0, atol=1e-4)  # the pond keeps its level
    assert pond.max() - pond.min() <= MIN_SLOPE * RES * (snapped - 1) + 1e-4  # only tilted
    np.testing.assert_array_equal(out[snapped : CREST + 1, MID], top[snapped : CREST + 1, MID])
    assert len(report.cuts) == 1


LAKE_ROWS = slice(5, 15)
LAKE_REACH = (
    [306.0, 305.0, 305.4, 304.0, 303.0] + [300.0] * 10 + [299.0, 298.0, 298.6, 297.0, 296.0]
)


def test_a_lake_keeps_its_surface() -> None:
    top, channel, d8, transform = _column(LAKE_REACH)
    rows = len(LAKE_REACH)
    lake = box(0.0, (rows - LAKE_ROWS.stop) * RES, 3 * RES, (rows - LAKE_ROWS.start) * RES)

    out, report = _fit(top, channel, d8, transform, lakes=[lake])

    np.testing.assert_array_equal(out[LAKE_ROWS, MID], top[LAKE_ROWS, MID])
    assert report.lake_pixels == 10
    assert report.channel_pixels == rows - 10
    for reach in (slice(0, LAKE_ROWS.start), slice(LAKE_ROWS.stop, rows)):
        assert (np.diff(out[reach, MID].astype(float)) < 0).all()
    assert report.rises_after_fit == 0


def test_no_channel_pixel_leaves_the_ground_alone() -> None:
    top, channel, d8, transform = _column([10.0 - 0.25 * i for i in range(11)])

    out, report = _fit(top, np.zeros_like(channel), d8, transform)

    np.testing.assert_array_equal(out, top)
    assert report.channel_pixels == 0


def test_barriers_of_keeps_the_weirs_and_dams() -> None:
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


# The report of the fit on a raster, at a confluence and as a JSON document.

JROWS, JCOLS, JAXIS = 10, 5, 2
JTRANSFORM = from_origin(0.0, JROWS * RES, RES, RES)


def _junction_valley():
    """A main channel down column 2 and a tributary along row 5 joining it there; the
    junction pixel stands 0.5 m above the tributary end, so the fit pools the two."""
    top = np.full((JROWS, JCOLS), 200.0, dtype="float32")
    top[:, JAXIS] = 100.0 - 1.0 * np.arange(JROWS)
    top[5, JAXIS] = 95.5  # the junction bump
    top[5, 0] = 95.5  # the tributary, descending east to the junction
    top[5, 1] = 95.0
    channel = np.zeros((JROWS, JCOLS), dtype=bool)
    channel[:, JAXIS] = True
    channel[5, :JAXIS] = True
    d8 = np.full((JROWS, JCOLS), SOUTH, dtype=int)
    d8[5, :JAXIS] = EAST
    d8[JROWS - 1, :] = 0
    return top, channel, d8


def test_the_report_says_how_far_the_bed_moved_at_a_confluence() -> None:
    top, channel, d8 = _junction_valley()

    out, report = _fit(top, channel, d8, JTRANSFORM)

    assert len(report.confluence_blocks) == 1
    block = report.confluence_blocks[0]
    assert isinstance(block, ConfluenceBlock)
    assert block.pixels == 2  # the tributary end and the junction pooled
    # The 0.5 m bump is split: each of the two pooled pixels moves a quarter of it.
    assert block.max_raise_m == pytest.approx(0.25, abs=0.01)
    assert block.max_lowering_m == pytest.approx(0.25, abs=0.01)
    # The block exits at the junction, where the two branches meet.
    assert block.exit_m == pytest.approx(xy(JTRANSFORM, 5, JAXIS))
    assert block.confluences_m == (pytest.approx(xy(JTRANSFORM, 5, JAXIS)),)
    # The pooled junction is no longer a rise.
    assert out[5, JAXIS - 1] >= out[5, JAXIS] - 1e-6


def test_the_bed_document_is_the_json_a_run_writes() -> None:
    import json

    top, channel, d8 = _junction_valley()
    _, report = _fit(top, channel, d8, JTRANSFORM)

    document = bed_document(report)
    assert json.loads(json.dumps(document)) == document  # plain data only
    assert document["channel_pixels"] == report.channel_pixels
    assert document["cut_pixels"] == len(report.cuts)
    assert (document["closing_raised"], document["min_drop_max_lift_m"]) == (
        report.closing_raised,
        report.min_drop_max_lift_m,
    )
    assert len(document["confluence_blocks"]) == 1
    block = document["confluence_blocks"][0]
    assert block["pixels"] == 2
    assert block["exit"] == [pytest.approx(v) for v in xy(JTRANSFORM, 5, JAXIS)]
    assert block["confluences"] == [[pytest.approx(v) for v in xy(JTRANSFORM, 5, JAXIS)]]
    assert set(document) == {
        "parameters",
        "channel_pixels",
        "lake_pixels",
        "gap_pixels",
        "cut_pixels",
        "cuts",
        "barriers_skipped",
        "raised",
        "lowered",
        "median_change_m",
        "max_change_m",
        "mean_bias_m",
        "violations_before",
        "rises_after_fit",
        "violations_after",
        "min_drop_max_lift_m",
        "closing_raised",
        "closing_max_raise_m",
        "climbs_at_cuts",
        "confluence_blocks",
    }


# Properties over random trees.


@given(data=st.data())
def test_the_fit_laws_hold_on_a_random_tree(data) -> None:
    n = data.draw(st.integers(2, 12))
    receiver = np.r_[-1, [data.draw(st.integers(0, i - 1)) for i in range(1, n)]].astype(np.int64)
    values = np.round(
        np.asarray(data.draw(st.lists(st.floats(0.0, 50.0), min_size=n, max_size=n))), 3
    )
    gap = np.asarray(data.draw(st.lists(st.booleans(), min_size=n, max_size=n)))
    cut = np.asarray(data.draw(st.lists(st.booleans(), min_size=n, max_size=n))) & (receiver >= 0)

    fit = fit_bed_on_tree(
        values, receiver, np.full(n, LENGTH_M), gap=gap, cut=cut, min_slope=MIN_SLOPE
    )

    edges = np.flatnonzero((receiver >= 0) & ~cut)
    drop = fit.values[edges] - fit.values[receiver[edges]]
    assert (drop >= DROP_M - 1e-9).all()
    assert fit.rises_after_fit == 0
    assert fit.closing_raised >= fit.violations_after  # each edge left short is closed


@given(data=st.data())
def test_a_monotone_bed_is_returned_unchanged_on_a_random_tree(data) -> None:
    n = data.draw(st.integers(2, 12))
    receiver = np.r_[-1, [data.draw(st.integers(0, i - 1)) for i in range(1, n)]].astype(np.int64)
    values = np.zeros(n)
    values[0] = data.draw(st.floats(0.0, 50.0))
    for node in range(1, n):
        values[node] = values[receiver[node]] + data.draw(st.floats(2 * DROP_M, 1.0))

    fit = fit_bed_on_tree(values, receiver, np.full(n, LENGTH_M), min_slope=MIN_SLOPE)

    np.testing.assert_allclose(fit.values, values, atol=1e-9)
