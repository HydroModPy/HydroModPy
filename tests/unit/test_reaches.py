"""The reach network on a small hand-made grid: the laws of the delineation.

The 8 x 8 grid drains east. Link 1 and link 2 are one channel on row 4 (link 2 starts at
column 4), link 3 runs on row 6 and climbs north through a no-data gap cell of the link
raster to join link 2. The laws checked here: a reach always feeds a reach of higher `ifno`,
upstream and downstream are reciprocal, the bed top is the model top at the outlet cell, the
gradient is the top drop over the length floored at `min_slope`, the drainage area is the
accumulation at the outlet times the cell area, a reach entering a lake is terminal and
numbered, and pruning never leaves a reach shorter than the rule.
"""

from __future__ import annotations

import numpy as np
import pytest
from affine import Affine

from hydromodpy.errors import TerrainError
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.reaches import ReachRule, reach_network, reach_traces

TRANSFORM = (10.0, 0.0, 1000.0, 0.0, -10.0, 2000.0)
RES = 10.0
CELL_KM2 = RES * RES / 1_000_000.0


def grids():
    d8 = np.full((8, 8), 2)
    d8[6, 4] = 128
    d8[5, 4] = 128
    link = np.zeros((8, 8), int)
    link[4, 0:4] = 1
    link[4, 4:8] = 2
    link[6, 0:5] = 3
    acc = np.arange(64, dtype=float).reshape(8, 8) + 1
    top = (100 - np.arange(8)[None, :] * 0.5 + np.arange(8)[:, None] * 0.1).copy()
    strahler = np.where(link > 0, 1, 0)
    strahler[4, 4:] = 2
    lake = np.zeros((8, 8), int)
    lake[3:6, 6:8] = 1
    return d8, link, acc, top, strahler, lake


def build(**kw):
    d8, link, acc, top, strahler, lake = grids()
    kw = {"lake_mask": None} | kw
    return reach_network(
        link_id=link,
        d8=d8,
        acc=acc,
        top_dem=top,
        transform=Affine(*TRANSFORM),
        crs_wkt="X",
        dem_res_m=RES,
        strahler=strahler,
        **kw,
    )


def cell_of(xy):
    """The (row, col) of the cell whose centroid is (x, y)."""
    x, y = xy
    return int(round((2000.0 - y) / RES - 0.5)), int(round((x - 1000.0) / RES - 0.5))


def test_every_reach_feeds_a_higher_ifno():
    network = build()
    assert sorted(r.ifno for r in network.reaches) == list(range(len(network.reaches)))
    for reach in network.reaches:
        assert all(down > reach.ifno for down in reach.downstream)
        for down in reach.downstream:
            assert reach.ifno in network.reaches[down].upstream
        for up in reach.upstream:
            assert reach.ifno in network.reaches[up].downstream


def test_reach_attributes_read_the_grid():
    d8, link, acc, top, strahler, _ = grids()
    for reach in build().reaches:
        head = cell_of(reach.line.coords[0])
        outlet = cell_of(reach.line.coords[-1])
        assert reach.rlen == max(reach.line.length, RES)
        assert reach.rtp == top[outlet]
        assert reach.rgrd == max((top[head] - top[outlet]) / reach.rlen, 1e-4)
        assert reach.area_km2 == acc[outlet] * CELL_KM2
        assert reach.strahler == strahler[outlet]


def test_a_reach_entering_a_lake_is_terminal_and_numbered():
    d8, link, acc, top, strahler, lake = grids()
    network = build(lake_mask=lake)
    terminal = [r for r in network.reaches if r.is_terminal_to_lake]
    assert len(terminal) == 1
    assert terminal[0].terminal_lake == 0
    assert terminal[0].downstream == ()
    # no reach line enters the lake footprint
    for reach in network.reaches:
        for xy in reach.line.coords:
            assert not lake[cell_of(xy)]


def test_a_link_crossing_a_lake_splits_into_inflow_and_tailwater():
    d8, link, acc, top, strahler, _ = grids()
    mid_lake = np.zeros((8, 8), int)
    mid_lake[4, 6] = 1  # cuts link 2 (cols 4..7) into inflow (cols 4..5) and tailwater (col 7)
    network = build(lake_mask=mid_lake)
    terminal = [r for r in network.reaches if r.is_terminal_to_lake]
    assert len(terminal) == 1
    assert terminal[0].terminal_lake == 0
    # 4 reaches: link 1, link 3, upper link 2 (into lake), lower link 2 (below lake)
    assert len(network.reaches) == 4
    tailwater = [r for r in network.reaches if cell_of(r.line.coords[0]) == (4, 7)]
    assert len(tailwater) == 1 and tailwater[0].upstream == ()
    for reach in network.reaches:
        for xy in reach.line.coords:
            row, col = cell_of(xy)
            if 0 <= row < 8 and 0 <= col < 8:
                assert not mid_lake[row, col]


def test_pruning_keeps_the_network_connected():
    network = build(min_reach_length_m=35.0)
    assert all(r.rlen >= 35.0 for r in network.reaches)
    by_ifno = {r.ifno: r for r in network.reaches}
    for reach in network.reaches:
        for down in reach.downstream:
            assert down in by_ifno
            assert reach.ifno in by_ifno[down].upstream


def test_min_slope_floors_the_gradient():
    for reach in build(min_slope=0.5).reaches:
        assert reach.rgrd == 0.5


def raster(values, nodata=None):
    return Raster(np.asarray(values), TRANSFORM, "EPSG:2154", nodata)


def test_traces_read_rasters_and_each_network():
    d8, link, acc, top, strahler, _ = grids()
    networks = {"a": ReachRule(), "b": ReachRule(min_reach_length_m=35.0)}
    traces = reach_traces(
        links=raster(link),
        pointer=raster(d8),
        accumulation=raster(acc),
        top=raster(top),
        strahler=raster(strahler),
        networks=networks,
    )
    assert set(traces) == {"a", "b"}
    assert len(traces["a"].reaches) == 3
    assert all(r.rlen >= 35.0 for r in traces["b"].reaches)
    assert "2154" in traces["a"].crs_wkt


def test_traces_keep_only_the_links_inside_the_watershed():
    from shapely.geometry import box

    d8, link, acc, top, strahler, _ = grids()
    traces = reach_traces(
        links=raster(link),
        pointer=raster(d8),
        accumulation=raster(acc),
        top=raster(top),
        networks={"a": ReachRule()},
        watershed=[box(1000.0, 1950.0, 1050.0, 2000.0)],  # only row 4, cols 0-4
    )
    assert len(traces["a"].reaches) == 2  # links 1 and 2, link 3 is outside


REFUSALS = [
    (
        "misaligned rasters",
        lambda: reach_traces(
            links=raster(grids()[1]),
            pointer=raster(grids()[0]),
            accumulation=raster(grids()[2]),
            top=Raster(grids()[3], (10.0, 0.0, 1010.0, 0.0, -10.0, 2000.0), "EPSG:2154", None),
            networks={"a": ReachRule()},
        ),
        "E1002",
    ),
    (
        "no stream cell",
        lambda: reach_traces(
            links=raster(grids()[1] * 0),
            pointer=raster(grids()[0]),
            accumulation=raster(grids()[2]),
            top=raster(grids()[3]),
            networks={"a": ReachRule()},
        ),
        "E1002",
    ),
    (
        "no-data model top",
        lambda: reach_traces(
            links=raster(grids()[1]),
            pointer=raster(grids()[0]),
            accumulation=raster(grids()[2]),
            top=raster(np.where(grids()[0] == 2, -9999.0, grids()[3]), nodata=-9999.0),
            networks={"a": ReachRule()},
        ),
        "E1002",
    ),
    (
        "cycle in reach graph",
        lambda: reach_network(
            link_id=np.array([[1, 2]]),
            d8=np.array([[2, 32]]),  # east into link 2, west back into link 1
            acc=np.array([[1.0, 2.0]]),
            top_dem=np.array([[10.0, 10.0]]),
            transform=Affine(*TRANSFORM),
            crs_wkt="X",
            dem_res_m=RES,
        ),
        "E1002",
    ),
    (
        "grid shape mismatch",
        lambda: reach_network(
            link_id=grids()[1],
            d8=grids()[0][:-1],
            acc=grids()[2],
            top_dem=grids()[3],
            transform=Affine(*TRANSFORM),
            crs_wkt="X",
            dem_res_m=RES,
        ),
        "E1003",
    ),
]


@pytest.mark.parametrize(("label", "call", "code"), REFUSALS, ids=[row[0] for row in REFUSALS])
def test_refusals(label, call, code):
    with pytest.raises(TerrainError) as caught:
        call()
    assert caught.value.code == code
    assert str(caught.value).startswith(f"HMPY.{code}: ")
    assert "\n" not in str(caught.value)
