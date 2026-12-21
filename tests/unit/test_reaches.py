"""The reach network on a small hand-made grid, with the values HydroModPy 2 gave.

The 8 x 8 grid drains east. Link 1 and link 2 are one channel on row 4 (link 2 starts at
column 4), link 3 runs on row 6 and climbs north through a no-data gap cell of the link
raster to join link 2. The expected tuples are `(ifno, rlen, rtp, rgrd, strahler, area_km2,
upstream, downstream, to_lake, lake, n_vertices)` computed by `delineate_sfr_reaches` of the v2.
"""

from __future__ import annotations

import numpy as np
import pytest

from hydromodpy.errors import TerrainError
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.reaches import ReachRule, reach_network, reach_traces

TRANSFORM = (10.0, 0.0, 1000.0, 0.0, -10.0, 2000.0)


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


def rows(network):
    return [
        (
            r.ifno,
            round(r.rlen, 6),
            round(r.rtp, 6),
            round(r.rgrd, 6),
            r.strahler,
            round(r.area_km2, 9),
            r.upstream,
            r.downstream,
            r.is_terminal_to_lake,
            r.terminal_lake,
            len(r.line.coords),
        )
        for r in network.reaches
    ]


def build(**kw):
    d8, link, acc, top, strahler, lake = grids()
    kw = {"lake_mask": None} | kw
    return reach_network(
        link_id=link,
        d8=d8,
        acc=acc,
        top_dem=top,
        transform=__import__("affine").Affine(*TRANSFORM),
        crs_wkt="X",
        dem_res_m=10.0,
        strahler=strahler,
        **kw,
    )


FREE = [
    (0, 30.0, 98.9, 0.05, 1, 0.0036, (), (2,), False, None, 4),
    (1, 40.0, 98.6, 0.05, 1, 0.0053, (), (2,), False, None, 5),
    (2, 30.0, 96.9, 0.05, 2, 0.004, (0, 1), (), False, None, 4),
]
LAKE = [FREE[0], FREE[1], (2, 10.0, 97.9, 0.05, 2, 0.0038, (0, 1), (), True, 1, 2)]
PRUNED = [(0, 40.0, 98.6, 0.05, 1, 0.0053, (), (), False, None, 5)]
STEEP = [(r[0], r[1], r[2], 0.5, *r[4:]) for r in FREE]


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({}, FREE),
        ({"lake_mask": grids()[5]}, LAKE),
        ({"min_reach_length_m": 35.0}, PRUNED),
        ({"min_slope": 0.5}, STEEP),
    ],
    ids=["free", "lake", "prune", "slope"],
)
def test_reach_network_against_v2(kwargs, expected):
    assert rows(build(**kwargs)) == expected


def test_downstream_ifno_is_greater():
    for reach in build().reaches:
        assert all(d > reach.ifno for d in reach.downstream)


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
    assert rows(traces["a"]) == FREE
    assert rows(traces["b"]) == PRUNED
    assert "2154" in traces["a"].crs_wkt


def test_top_nodata_is_not_a_bed():
    d8, link, acc, top, strahler, _ = grids()
    top[4, 0] = -9999.0
    with pytest.raises(TerrainError, match=r"HMPY\.E1002: .*no-data model top"):
        reach_traces(
            links=raster(link),
            pointer=raster(d8),
            accumulation=raster(acc),
            top=raster(top, -9999.0),
            networks={"a": ReachRule()},
        )


def test_misaligned_rasters_are_refused():
    d8, link, acc, top, _, _ = grids()
    moved = Raster(top, (10.0, 0.0, 1010.0, 0.0, -10.0, 2000.0), "EPSG:2154", None)
    with pytest.raises(TerrainError, match=r"HMPY\.E1002: .*misaligned"):
        reach_traces(
            links=raster(link),
            pointer=raster(d8),
            accumulation=raster(acc),
            top=moved,
            networks={"a": ReachRule()},
        )


def test_no_stream_cell_is_refused():
    d8, link, acc, top, _, _ = grids()
    with pytest.raises(TerrainError, match=r"HMPY\.E1002: no stream cell"):
        reach_traces(
            links=raster(link * 0),
            pointer=raster(d8),
            accumulation=raster(acc),
            top=raster(top),
            networks={"a": ReachRule()},
        )
