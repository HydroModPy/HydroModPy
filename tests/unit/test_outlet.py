"""The discharge of the catchment is read where its water leaves it, not at the edge of the model.

The cells are a row that drains east. The catchment is the first ones, the others are the margin
the mesh takes around it. Each case gives the reaches, the lakes, the mover and the flows of a run,
and the discharge expected at the outlet.
"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from hydromodpy.budget import catchment_series
from hydromodpy.model.boundaries import Drain
from hydromodpy.model.outlet import catchment_exits
from hydromodpy.model.streams import (
    ReachNetwork,
    catchment_reaches,
    last_reaches,
    route_catchment_runoff,
)
from hydromodpy.model.transfers import Transfer

BASIN = np.array([True, True, True, False, False, False])


def network(cells, below=None, name="main", lengths=None, runoff=None) -> ReachNetwork:
    """A network of one reach per entry of `cells`, each feeding the reaches of `below`."""
    n = len(cells)
    below = below if below is not None else [[i + 1] for i in range(n - 1)] + [[]]
    above = [[i for i in range(n) if j in below[i]] for j in range(n)]
    floats = ("rwid", "rgrd", "rtp", "rbth", "rhk", "man", "ustrf", "area_km2")
    return ReachNetwork(
        name=name,
        cell=np.array(cells),
        layer=np.minimum(cells, 0),
        rlen=np.ones(n) if lengths is None else np.array(lengths, dtype=float),
        **{f: np.ones(n) for f in floats},
        strahler=np.ones(n, dtype=int),
        headwater=np.array([not up for up in above]),
        terminal=np.zeros(n, dtype=bool),
        terminal_lake=np.full(n, -1),
        up_ptr=np.cumsum([0, *map(len, above)]),
        up_val=np.array([i for up in above for i in up], dtype=int),
        down_ptr=np.cumsum([0, *map(len, below)]),
        down_val=np.array([i for down in below for i in down], dtype=int),
        runoff=runoff,
    )


def lake(name, cells, index=0):
    return SimpleNamespace(
        id=name, cells=np.array(cells), outlets=(SimpleNamespace(index=index, lake=index),)
    )


def model(rivers=(), lakes=(), transfers=(), basin=BASIN, rule="near_point"):
    descent = SimpleNamespace(basin=basin, basin_rule=rule)
    drain = object.__new__(Drain)
    object.__setattr__(drain, "cells", np.arange(6))
    return SimpleNamespace(
        rivers=rivers, lakes=lakes, transfers=transfers, descent=descent, boundaries=(drain,)
    )


def discharge(built, flows, drained=0.0, moved=None, runoff=None) -> float:
    """The discharge of one step. `flows` is {(station, variable): m3/s}."""
    terms = {"budget_drain": drained} | ({} if moved is None else {"budget_drain_to_mover": moved})
    budgets = pd.DataFrame(
        [(0, "catchment", term, 0.0, out) for term, out in terms.items()],
        columns=["timestep", "zone_id", "term", "flux_in", "flux_out"],
    )
    series = pd.DataFrame(
        [(station, variable, 0, value) for (station, variable), value in flows.items()],
        columns=["station_id", "variable", "timestep", "value"],
    )
    runoff = None if runoff is None else np.array([runoff])
    return float(catchment_series(budgets, series, runoff, catchment_exits(built))["discharge"][0])


def reaches(name, flows, end) -> dict:
    """The flow of each reach, and the one the last reach sends out of the model."""
    found = {(f"{name}:{i}", "discharge"): q for i, q in enumerate(flows)}
    return (
        found
        | {(f"{name}:{i}", "external_outflow"): 0.0 for i in range(len(flows) - 1)}
        | {(f"{name}:{len(flows) - 1}", "external_outflow"): end}
    )


@pytest.mark.parametrize("margin", [0, 1, 3])
def test_the_margin_does_not_move_the_discharge(margin):
    """The river gains 0.5 m3/s per cell of the margin, the outlet reach carries 3."""
    flows = [1.0, 2.0, 3.0, *(3.0 + 0.5 * (i + 1) for i in range(margin))]
    built = model([network(range(3 + margin))])
    assert discharge(built, reaches("main", flows, flows[-1])) == 3.0


def test_two_networks_add_the_flow_of_their_outlet_reaches():
    built = model([network([0, 2, 3]), network([1, 4], name="side")])
    flows = reaches("main", [1.0, 2.0, 9.0], 9.0) | reaches("side", [0.5, 7.0], 7.0)
    assert discharge(built, flows) == 2.5


# (cells, connections, lengths, last reaches)
LAST = {
    "out and back on the edge": ([0, 3, 2, 4], None, None, [2]),
    "a fork, both branches leave": ([0, 1, 2, 3, 4], [[1, 2], [3], [4], [], []], None, [1, 2]),
    "a river of the next valley": ([0, 1, 3, 4, 2, 5], [[1], [], [3], [4], [5], []], None, [1]),
    "a stream that joins the river of the next valley": (
        [0, 1, 3, 4, 2, 5],
        [[1], [4], [3], [4], [5], []],
        [1, 1, 9, 9, 1, 1],
        [1],
    ),
    "a network that stops in the catchment": ([0, 1], None, None, [1]),
    "no reach in the catchment": ([3, 4], None, None, []),
    "a reach without a cell": ([0, -1, 3], None, None, [1]),
}


@pytest.mark.parametrize("case", LAST)
def test_the_last_reaches_of_the_catchment(case):
    cells, below, lengths, expected = LAST[case]
    net = network(cells, below, lengths=lengths)
    assert last_reaches(net, BASIN).tolist() == expected


def test_without_a_reach_in_the_outlet_cell_the_drains_below_the_last_one_still_count():
    """The network skips cell 2, the outlet. Its drain goes to the reach of the margin."""
    moves = [Transfer("drain", cell, "reach", reach) for cell, reach in ((0, 0), (1, 1), (2, 2))]
    built = model([network([0, 1, 3])], transfers=moves)
    flows = reaches("main", [1.0, 2.0, 2.7], 2.7)
    flows |= {("main:0", "from_mover"): 1.0, ("main:1", "from_mover"): 1.0}
    flows |= {("main:2", "from_mover"): 0.4}
    assert discharge(built, flows, moved=2.4) == pytest.approx(2.4)


def test_without_a_reach_in_the_catchment_the_drains_and_the_runoff_leave():
    moves = [Transfer("drain", cell, "reach", 0) for cell in range(3)]
    built = model([network([3, 4])], transfers=moves)
    flows = reaches("main", [5.0, 6.0], 6.0) | {("main:0", "from_mover"): 1.5}
    assert discharge(built, flows, moved=1.5, runoff=0.2) == pytest.approx(1.7)


def test_a_river_of_the_next_valley_takes_nothing_away():
    """It crosses cell 2 and nothing else drains the catchment: its drains and runoff still count."""
    river = network([3, 4, 2, 5])
    assert not catchment_reaches(river, BASIN).any()
    moves = [Transfer("drain", cell, "reach", 2) for cell in range(3)]
    flows = reaches("main", [5.0, 6.0, 7.5, 8.0], 8.0) | {("main:2", "from_mover"): 1.5}
    assert discharge(model([river], transfers=moves), flows, moved=1.5, runoff=0.2) == (
        pytest.approx(1.7)
    )


def test_a_drain_no_stream_takes_is_added():
    built = model([network([0, 2, 3])], transfers=[Transfer("drain", 0, "reach", 0)])
    flows = reaches("main", [1.0, 2.0, 3.0], 3.0)
    assert discharge(built, flows, drained=0.25, moved=1.0) == 2.25


LAKES = {
    "its water leaves the model": ([], {("lake:dam", "external_outflow"): 2.0}, 2.0),
    "its water goes to the reach under the dam, outside": (
        [Transfer("lake", 0, "reach", 1), Transfer("reach", 0, "lake", 0)],
        {
            ("lake:dam", "to_mover"): 2.0,
            ("lake:dam", "from_mover"): 1.5,
            ("lake:dam", "external_outflow"): 0.0,
            ("main:0", "to_mover"): 1.5,
            ("main:1", "from_mover"): 2.0,
        },
        2.0,
    ),
}


@pytest.mark.parametrize("case", LAKES)
def test_a_lake_at_the_outlet_gives_what_it_releases(case):
    """The river enters the lake, cells 1 and 2, and starts again below the dam."""
    moves, water, expected = LAKES[case]
    river = network([0, 3, 4], [[], [2], []])
    built = model([river], [lake("dam", [1, 2])], moves)
    below = {("main:0", "discharge"): 1.5, ("main:0", "external_outflow"): 0.0}
    below |= {("main:2", "discharge"): 8.0, ("main:2", "external_outflow"): 8.0}
    assert discharge(built, below | water) == expected


def test_a_lake_under_the_outlet_does_not_hide_the_river_that_feeds_it():
    moves = [Transfer("reach", 1, "lake", 0)]
    built = model([network([0, 2])], [lake("low", [3, 4])], moves)
    flows = reaches("main", [1.0, 2.0], 0.0) | {("main:1", "to_mover"): 2.0}
    flows |= {("lake:low", "from_mover"): 2.0, ("lake:low", "external_outflow"): 6.0}
    assert discharge(built, flows) == 2.0


def test_a_reach_upstream_of_the_mesh_catchment_that_feeds_a_lake_is_not_taken_away():
    moves = [Transfer("reach", 0, "lake", 0), Transfer("lake", 0, "reach", 1)]
    river = network([5, 3, 4], [[], [2], []])
    built = model([river], [lake("dam", [1, 2])], moves)
    flows = {("main:0", "to_mover"): 1.5, ("lake:dam", "from_mover"): 1.5}
    flows |= {("lake:dam", "to_mover"): 2.0, ("main:1", "from_mover"): 2.0}
    assert discharge(built, flows) == 2.0


def test_without_a_catchment_the_discharge_is_what_leaves_the_model():
    built = model([network(range(6))], rule="largest_basin")
    flows = reaches("main", [1, 2, 3, 4, 5, 6], 6.0)
    assert discharge(built, flows, drained=0.5) == 6.5
    assert discharge(built, flows, drained=0.5, moved=1.0) == 6.0


def test_without_streams_or_lakes_the_drains_and_the_runoff_make_the_discharge():
    assert catchment_exits(model()) is None
    assert discharge(model(), {("x", "head"): 1.0}, drained=2.0, runoff=0.5) == 2.5


def test_the_runoff_goes_to_the_reaches_of_the_catchment_only():
    water = np.array([2.0, 4.0])
    nets = [network([0, 2, 3, 4], lengths=[1, 2, 5, 5]), network([1, 5], name="side")]
    main, side = route_catchment_runoff(nets, water, BASIN)
    np.testing.assert_allclose(main.runoff[0], [0.5, 1.0, 0.0, 0.0])
    np.testing.assert_allclose(side.runoff[0], [0.5, 0.0])
    np.testing.assert_allclose(main.runoff.sum(axis=1) + side.runoff.sum(axis=1), water)


def test_a_network_without_cells_takes_the_runoff_on_all_its_reaches():
    (net,) = route_catchment_runoff([network([-1, -1])], np.array([2.0]), BASIN)
    np.testing.assert_allclose(net.runoff[0], [1.0, 1.0])
