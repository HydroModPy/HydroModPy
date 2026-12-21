"""The rectified network: a channel drawn along the mesh cells on the descent of the top.

The laws, on an irregular triangle mesh: every reach feeds a reach in the same or a neighbour
cell, no path comes back on itself, the outlet stays, side threads go. One MODFLOW 6 run closes
the budget of the stream and of the aquifer.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from shapely.geometry import LineString

from hydromodpy.grid import Grid
from hydromodpy.model.column import Column
from hydromodpy.model.descent import descent_of
from hydromodpy.model.streams import resolve_network
from hydromodpy.model.streams_options import ReachNetworkOptions
from hydromodpy.model.streams_rectify import rectify_reaches


def triangle_grid(side: int = 9, step: float = 10.0, jitter: float = 3.0) -> Grid:
    """Delaunay triangles of a lattice whose inner points are moved at random."""
    from scipy.spatial import Delaunay

    x, y = np.meshgrid(np.arange(side) * step, np.arange(side) * step)
    points = np.column_stack([x.ravel(), y.ravel()])
    rim = (side - 1) * step
    inner = np.all((points > 0.0) & (points < rim), axis=1)
    points[inner] += np.random.default_rng(3).uniform(-jitter, jitter, (inner.sum(), 2))
    cells = Delaunay(points).simplices.astype(np.int64)
    centres = points[cells].mean(axis=1)
    return Grid(vertices=points, cells=cells, centres=centres, engine="triangle", crs="EPSG:2154")


def valley(grid: Grid) -> Column:
    """A valley along x = 40 sloping down to the south."""
    x, y = grid.centres.T
    top = 20.0 + 0.05 * y + 0.2 * np.abs(x - 40.0)
    n = grid.n_cells
    return Column(
        ground=top, top=top, botm=np.zeros((1, n)), idomain=np.ones((1, n), dtype=np.int64)
    )


def traced(ifno, points, upstream=(), downstream=()):
    return SimpleNamespace(
        ifno=ifno,
        line=LineString(points),
        rtp=20.0,
        rgrd=0.01,
        strahler=1,
        area_km2=1.0 + ifno,
        upstream=upstream,
        downstream=downstream,
        is_terminal_to_lake=False,
        terminal_lake=None,
    )


# a tributary from the north west and the main stem, both off the valley floor
LINES = [
    traced(0, [(12.0, 68.0), (30.0, 52.0), (42.0, 43.0)], downstream=(2,)),
    traced(1, [(47.0, 74.0), (46.0, 58.0), (42.0, 43.0)], downstream=(2,)),
    traced(2, [(42.0, 43.0), (38.0, 22.0), (41.0, 3.0)], upstream=(0, 1)),
]
GRID = triangle_grid()
COLUMN = valley(GRID)


def resolved(**kw):
    options = ReachNetworkOptions.model_validate({"enabled": True, **kw})
    return resolve_network(
        GRID,
        COLUMN,
        options,
        LINES,
        name="net0",
        location="t",
        descent=descent_of(GRID, COLUMN),
    )


def test_a_reach_feeds_one_reach_in_the_same_or_a_neighbour_cell():
    net = resolved(rectify_on_mesh=True)
    corners = [set(row) for row in GRID.cells.tolist()]
    for reach in range(net.n):
        below = net.downstream_of(reach)
        assert below.size <= 1
        for other in below:
            assert corners[net.cell[reach]] & corners[net.cell[other]]
    assert len(set(net.cell.tolist())) == net.n
    assert net.downstream_increasing  # so no path comes back on itself


def test_the_outlet_stays_and_the_length_stays_of_the_order_of_the_lines():
    net, traced_net = resolved(rectify_on_mesh=True), resolved()
    assert set(net.cell.tolist()) != set(traced_net.cell.tolist())  # the channel was redrawn
    cells = net.cell[[i for i in range(net.n) if net.downstream_of(i).size == 0]]
    descent = descent_of(GRID, COLUMN)
    assert cells.size == 1
    assert descent.stopping_receiver[cells[0]] == -1
    drawn = sum(line.line.length for line in LINES)
    assert 0.6 * drawn < net.rlen.sum() < 1.6 * drawn
    assert np.all(net.rlen > 0.0)


def quad_channel(
    *, lakes: dict[int, int] | None = None, toes: tuple[int, ...] = (), starts=(6, 2), **kw
) -> dict[int, dict]:
    """The reaches by cell on a 3 x 6 quad grid: a channel along row 1 (cells 6 to 11), a
    thread of two cells above it (2, 3) joining it through cell 4."""
    x, y = np.meshgrid(np.arange(7) * 10.0, np.arange(4)[::-1] * 10.0)
    vertices = np.column_stack([x.ravel(), y.ravel()])
    cells = np.array(
        [
            [r * 7 + c + 7, r * 7 + c + 8, r * 7 + c + 1, r * 7 + c]
            for r in range(3)
            for c in range(6)
        ]
    )
    grid = Grid(vertices=vertices, cells=cells, centres=vertices[cells].mean(axis=1), engine="t")
    receiver = np.full(18, -1)
    receiver[6:11] = np.arange(7, 12)
    receiver[[2, 3, 4]] = [3, 4, 10]
    receiver[13] = 7
    column = Column(
        ground=np.ones(18),
        top=np.ones(18),
        botm=np.zeros((1, 18)),
        idomain=np.ones((1, 18), dtype=np.int64),
    )
    traced_cells = [{"cellid": (0, cell), "area_km2": 1.0} for cell in starts]
    reaches, _ = rectify_reaches(
        traced_cells,
        ReachNetworkOptions(enabled=True, **kw),
        grid,
        column,
        SimpleNamespace(stopping_receiver=receiver),
        lake_number_of=lakes or {},
        spillway_cells=toes,
    )
    return {reach["cellid"][1]: reach for reach in reaches}


@pytest.mark.parametrize(
    ("max_upstream", "cells"),
    [
        pytest.param(-1, [2, 3, 4, 6, 7, 8, 9, 10, 11], id="keep every thread"),
        pytest.param(2, [4, 6, 7, 8, 9, 10, 11], id="drop the side thread"),
    ],
)
def test_a_side_thread_shorter_than_the_bound_is_removed(max_upstream, cells):
    assert sorted(quad_channel(rectify_stub_max_upstream=max_upstream)) == cells


# the dam toe is cell 13, under a lake on cell 12; cell 13 flows to cell 7
TOES = [
    pytest.param((), {12: 1}, (7, 13), [7, 8, 9, 10, 11], id="without toe"),
    pytest.param((13,), {12: 1}, (7,), [7, 8, 9, 10, 11, 13], id="channel up to the toe"),
    pytest.param((13,), {12: 1}, (7, 13), [7, 8, 9, 10, 11, 13], id="traced toe"),
    pytest.param((13,), {13: 1}, (8,), [8, 9, 10, 11], id="toe in a lake adds nothing"),
    # cell 7 alone on the shore of a lake on cell 6 is dropped, the toe path draws it again
    pytest.param((13,), {6: 1}, (7,), [7, 8, 9, 10, 11, 13], id="dropped shore cell redrawn"),
]


@pytest.mark.parametrize(("toes", "lakes", "starts", "cells"), TOES)
def test_the_channel_reaches_the_dam_toe_and_does_not_flow_back(toes, lakes, starts, cells):
    reaches = quad_channel(toes=toes, lakes=lakes, starts=starts)
    assert sorted(reaches) == cells
    assert not any(reach["is_terminal_to_lake"] for reach in reaches.values())


def test_a_lake_on_the_way_takes_the_channel_on_its_shore():
    descent = descent_of(GRID, COLUMN)
    options = ReachNetworkOptions(enabled=True)
    open_channel = resolved(rectify_on_mesh=True)
    lake = int(open_channel.cell[-1])
    starts = [
        {"cellid": (0, int(cell)), "area_km2": 1.0}
        for cell in open_channel.cell
        if int(cell) != lake
    ]
    reaches, links = rectify_reaches(
        starts, options, GRID, COLUMN, descent, lake_number_of={lake: 1}
    )
    cells = [reach["cellid"][1] for reach in reaches]
    assert lake not in cells
    shore = [i for i, reach in enumerate(reaches) if reach["is_terminal_to_lake"]]
    assert shore and {reaches[i]["terminal_lake"] for i in shore} == {1}
    assert not set(shore) & {up for up, _ in links}  # a shore reach hands all to the lake


@pytest.mark.mf6
@pytest.mark.binary
@pytest.mark.allow_subprocess
def test_a_run_on_the_rectified_network_closes_the_stream_and_aquifer_budgets(scratch: Path):
    from hydromodpy.call import Call
    from hydromodpy.model import Model
    from hydromodpy.model.boundaries import FixedHead
    from hydromodpy.model.initial import SolvedState
    from hydromodpy.solvers import _mf6_read, solve
    from hydromodpy.solvers.mf6 import Options
    from hydromodpy.time import TimeAxis

    net = resolved(rectify_on_mesh=True, streambed_k=1e-5)
    inflow = np.where(net.headwater, 0.01, 0.0)
    n = GRID.n_cells
    start = np.datetime64("2003-01-01T00:00:00", "s")
    low = int(np.argmin(COLUMN.top))
    model = Model(
        grid=GRID,
        column=COLUMN,
        ground=COLUMN.top,
        K=np.full((1, n), 1e-5),
        K33=np.full((1, n), 1e-6),
        Sy=np.full((1, n), 0.1),
        Ss=np.full((1, n), 1e-5),
        time=TimeAxis(
            start=start,
            ends=start + np.arange(1, 3, dtype="timedelta64[D]"),
            steady=np.array([False, False]),
            nstp=np.ones(2, dtype=np.int64),
            tsmult=np.ones(2),
        ),
        recharge=np.full((2, n), 1e-8),
        boundaries=(
            FixedHead(
                name="low",
                where="south",
                layers=np.array([0]),
                cells=np.array([low]),
                head=np.full((2, 1), float(COLUMN.top[low]) - 1.0),
            ),
        ),
        initial=SolvedState(head=(COLUMN.top - 1.0)[None, :], solver="modflow6"),
        rivers=(replace(net, inflow=np.tile(inflow, (2, 1))),),
    )
    sim = solve(model, "modflow6", Options(name="m"), Call.local(scratch))
    header, obs = _mf6_read.read_obs(sim.folder / "m.sfr.obs.bin")
    for row in obs:
        total = {
            kind: sum(float(v) for name, v in zip(header, row) if name.endswith(kind))
            for kind in ("_EXT_INFLOW", "_EXT_OUTFLOW", "_GW_EXCHANGE")
        }
        entered = total["_EXT_INFLOW"]
        left = -total["_EXT_OUTFLOW"] + total["_GW_EXCHANGE"]
        assert entered == pytest.approx(inflow.sum())
        assert left == pytest.approx(entered, rel=1e-4)
    listing = (sim.folder / "m.lst").read_text()
    assert "PERCENT DISCREPANCY" in listing
    discrepancies = [
        float(line.split()[-1]) for line in listing.splitlines() if "PERCENT DISCREPANCY" in line
    ]
    assert max(map(abs, discrepancies)) < 0.1
