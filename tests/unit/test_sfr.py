"""The reach network of the model: the split of the traced lines, the numbering, the bed profile.

Kernels in tables, one row per case, plus property tests (hypothesis) on the laws: the pieces of
a line sum to its length inside the domain, the numbering increases downstream, the solved bed
never rises downstream, the runoff is shared by length and sums to the declared rate.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
from hypothesis import assume, given
from hypothesis import strategies as st
from shapely.geometry import LineString

from hydromodpy.grid import Chain, Grid, amend
from hydromodpy.model.column import Column
from hydromodpy.model.streams import (
    TRAITS,
    apply_bed_profile,
    bed_profile,
    chain_pieces,
    crossing_pieces,
    forcing_targets,
    freeze_network,
    number_reaches,
    reach_forcings,
    reach_width,
    resolve_network,
)
from hydromodpy.model.streams_options import (
    ReachNetworkOptions,
    ReachTolerances,
    ReachWidth,
)
from hydromodpy.time import TimeOptions, axis_of


def quad_grid(nrow: int, ncol: int, dx: float) -> Grid:
    """The nrow x ncol grid of dx-sized cells on [0, ncol*dx] x [0, nrow*dx], row 0 north."""
    verts = np.array(
        [[i * dx, (nrow - j) * dx] for j in range(nrow + 1) for i in range(ncol + 1)], dtype=float
    )

    def v(i: int, j: int) -> int:
        return j * (ncol + 1) + i

    cells = np.array(
        [
            [v(i, j), v(i + 1, j), v(i + 1, j + 1), v(i, j + 1)]
            for j in range(nrow)
            for i in range(ncol)
        ],
        dtype=np.int64,
    )
    centres = verts[cells].mean(axis=1)
    return Grid(vertices=verts, cells=cells, centres=centres, engine="regular", shape=(nrow, ncol))


SHORTEST = ReachTolerances().shortest_piece
GRID = quad_grid(3, 4, 10.0)
"""Three rows of four 10 m cells on [0, 40] x [0, 30], row 0 north."""

MIDDLE_ROW = [4, 5, 6, 7]


def _with_river(cells) -> Grid:
    return amend(GRID, chains=(Chain("rivers", 0, np.asarray(cells, dtype=np.int64)),))


def _column(top, botm):
    top = np.asarray(top, dtype=float)
    botm = np.asarray(botm, dtype=float)
    n = top.size
    return Column(
        ground=top, top=top, botm=botm, idomain=np.ones((botm.shape[0], n), dtype=np.int64)
    )


# -- the split of a traced line among the cells ------------------------------------------------------


def test_a_line_along_the_chain_shares_its_length_among_its_cells():
    line = LineString([(0.0, 15.0), (40.0, 15.0)])
    [pieces] = chain_pieces(_with_river(MIDDLE_ROW), [line], family="rivers")
    assert [p.cell for p in pieces] == MIDDLE_ROW
    assert [p.length for p in pieces] == pytest.approx([10.0, 10.0, 10.0, 10.0])
    assert [p.middle for p in pieces] == pytest.approx([5.0, 15.0, 25.0, 35.0])


def test_a_mesh_without_chains_or_without_lines_gives_no_piece():
    line = LineString([(0.0, 15.0), (40.0, 15.0)])
    assert chain_pieces(GRID, [line], family="rivers") == [[]]
    assert chain_pieces(_with_river(MIDDLE_ROW), [], family="rivers") == []


def test_a_line_farther_than_a_cell_size_from_every_chain_cell_gets_no_piece():
    near = LineString([(0.0, 15.0), (40.0, 15.0)])
    far = LineString([(0.0, 60.0), (40.0, 60.0)])
    pieces = chain_pieces(_with_river(MIDDLE_ROW), [near, far], family="rivers")
    assert len(pieces[0]) == 4
    assert pieces[1] == []


def test_a_line_shorter_than_the_smallest_share_stays_in_one_piece():
    stub = LineString([(14.0, 15.0), (14.0 + 0.5 * SHORTEST, 15.0)])
    [pieces] = chain_pieces(_with_river(MIDDLE_ROW), [stub], family="rivers")
    assert len(pieces) == 1
    assert pieces[0].length == pytest.approx(stub.length)


def test_without_chains_each_cell_gets_the_length_of_the_line_inside_it():
    line = LineString([(5.0, 15.0), (35.0, 15.0)])
    pieces = crossing_pieces(GRID, line)
    assert [p.cell for p in pieces] == MIDDLE_ROW
    assert [p.length for p in pieces] == pytest.approx([5.0, 10.0, 10.0, 5.0])


def test_a_line_off_the_mesh_crosses_no_cell():
    assert crossing_pieces(GRID, LineString([(50.0, 0.0), (60.0, 10.0)])) == []


def test_a_line_that_grazes_a_corner_leaves_that_cell_out():
    graze = 0.5 * SHORTEST
    line = LineString([(10.0 + graze, 0.0), (30.0 + graze, 20.0)])
    pieces = crossing_pieces(GRID, line)
    assert sum(p.length for p in pieces) == pytest.approx(line.length, abs=1e-5)
    assert all(p.length >= SHORTEST for p in pieces)


@given(
    x0=st.floats(0.0, 40.0),
    y0=st.floats(0.0, 30.0),
    dx=st.floats(-40.0, 40.0),
    dy=st.floats(-30.0, 30.0),
)
def test_the_pieces_of_a_line_sum_to_its_length_inside_the_domain(x0, y0, dx, dy):
    from shapely.geometry import box

    assume((dx * dx + dy * dy) > 1.0)  # a line of real length, not a point
    line = LineString([(x0, y0), (x0 + dx, y0 + dy)])
    # a line lying on the domain rim crosses no cell interior; the law reads on lines through it
    interior = box(1e-9, 1e-9, 40.0 - 1e-9, 30.0 - 1e-9)
    assume(line.intersection(interior).length > 1e-6)
    pieces = crossing_pieces(GRID, line)
    inside = line.intersection(box(0.0, 0.0, 40.0, 30.0))
    assert sum(p.length for p in pieces) == pytest.approx(inside.length, abs=1e-6)
    assert all(p.length >= SHORTEST for p in pieces)
    assert len({p.cell for p in pieces}) == len(pieces)


# -- the reach width laws ----------------------------------------------------------------------------


WIDTH_CASES = [
    pytest.param(ReachWidth(value=2.0), 1, 1.0, 2.0, id="constant"),
    pytest.param(ReachWidth(by_order={1: 2.0, 3: 6.0}), 5, 1.0, 6.0, id="above the widest"),
    pytest.param(ReachWidth(by_order={1: 2.0, 3: 6.0}), 2, 1.0, 2.0, id="between two orders"),
    pytest.param(ReachWidth(by_order={2: 4.0, 3: 6.0}), 1, 1.0, 4.0, id="below the narrowest"),
    pytest.param(ReachWidth(coef=2.0, exp=0.5), 1, 4.0, 4.0, id="power law"),
]


@pytest.mark.parametrize(("width", "strahler", "area_km2", "expected"), WIDTH_CASES)
def test_reach_width_laws(width, strahler, area_km2, expected):
    assert reach_width(width, strahler=strahler, area_km2=area_km2) == expected


@pytest.mark.parametrize(
    ("written", "expected"),
    [
        ("200 cm", 2.0),
        (3, 3.0),
        ({"by_order": {"1": "2 m"}}, 2.0),
        ({"coef": 2.0}, 4.0),
    ],
    ids=["text", "number", "by_order with toml keys", "power law with its exponent"],
)
def test_every_way_of_the_width_is_read(written, expected):
    width = ReachNetworkOptions.model_validate({"width": written}).width
    assert reach_width(width, strahler=1, area_km2=4.0) == expected


# -- the numbering ------------------------------------------------------------------------------------


def test_the_kahn_numbering_is_downstream_increasing():
    # Two headwaters 0 and 1 both feed 2, which feeds 3; 0 also feeds 3 directly.
    nodes = [
        {"cellid": (0, i), "rlen": 10.0, "rwid": 1.0, "rgrd": 0.01, "rtp": 100.0 - i}
        for i in range(4)
    ]
    edges = [(0, 2), (1, 2), (2, 3), (0, 3)]
    records = number_reaches(nodes, edges, location="t")
    assert [(r["ifno"], r["upstream"], r["downstream"]) for r in records] == [
        (0, (), (2, 3)),
        (1, (), (2,)),
        (2, (0, 1), (3,)),
        (3, (0, 2), ()),
    ]


@given(edges=st.lists(st.tuples(st.integers(0, 9), st.integers(0, 9)), min_size=1, max_size=20))
def test_the_numbering_of_a_dag_increases_downstream(edges):
    edges = [(a, b) for a, b in edges if a < b]  # a < b keeps the graph acyclic
    assume(edges)
    nodes = [{"cellid": (0, i)} for i in range(10)]
    records = number_reaches(nodes, edges, location="t")
    for record in records:
        for down in record["downstream"]:
            assert down > record["ifno"]
        for up in record["upstream"]:
            assert up < record["ifno"]


# -- the bed profile -----------------------------------------------------------------------------------


def _network_3():
    """A 3-reach chain on cells 0, 1, 2 of a one-layer column."""
    records = [
        {
            "ifno": i,
            "cellid": (0, i),
            "rlen": 10.0,
            "rwid": 1.0,
            "rgrd": 0.01,
            "rtp": 99.5 - i,
            "upstream": () if i == 0 else (i - 1,),
            "downstream": (i + 1,) if i < 2 else (),
            "ustrf": 1.0,
            "is_headwater": i == 0,
            "is_terminal_to_lake": False,
            "terminal_lake": None,
        }
        for i in range(3)
    ]
    return freeze_network("net0", records, ReachNetworkOptions())


def test_bed_profile_keeps_the_targets_inside_their_cells():
    column = _column([100.0, 99.0, 98.0], [[90.0, 89.0, 88.0]])
    net = _network_3()
    solved = bed_profile(
        net,
        column,
        min_slope=1e-4,
        bed_incision=0.0,
        max_bed_sag=5.0,
        bed_clearance=0.1,
        location="t",
    )
    assert solved == pytest.approx([99.5, 98.5, 97.5])
    solved = bed_profile(
        net,
        column,
        min_slope=1e-4,
        bed_incision=0.5,
        max_bed_sag=5.0,
        bed_clearance=0.1,
        location="t",
    )
    assert solved == pytest.approx([99.5, 98.5, 97.5])


def _incised(network, **written) -> np.ndarray:
    """The beds of a network on 20 m of aquifer whose cells go down by 0.2 m each."""
    top = 100.0 - 0.2 * np.arange(network.n)
    column = _column(top, [top - 20.0])
    options = ReachNetworkOptions.model_validate(written)
    at_ground = replace(network, rtp=top.copy())
    return top - apply_bed_profile(at_ground, column, options, location="t").rtp


@pytest.mark.parametrize(
    ("written", "orders", "depths"),
    [
        ({}, (1, 1, 2), (0.5, 0.5, 0.5)),
        ({"bed_incision": "80 cm"}, (1, 1, 2), (0.8, 0.8, 0.8)),
        ({"bed_incision": 0}, (1, 1, 2), (0.0, 0.0, 0.0)),
        ({"bed_incision": {"by_order": {1: 0.3, 2: "1 m"}}}, (1, 2, 3), (0.3, 1.0, 1.0)),
        ({"bed_incision": {"by_order": {2: 0.4}}}, (1, 1, 2), (0.4, 0.4, 0.4)),
    ],
    ids=["default", "one_depth", "at_the_dem", "by_order", "order_not_written"],
)
def test_the_bed_lies_under_the_ground_by_its_depth(written, orders, depths):
    network = replace(_network_3(), strahler=np.array(orders))
    assert _incised(network, **written) == pytest.approx(depths)


def test_a_shallow_order_below_a_deep_one_still_goes_downhill():
    network = replace(_network_3(), strahler=np.array([1, 2, 2]))
    found = _incised(network, bed_incision={"by_order": {1: 1.0, 2: 0.2}}, min_slope=1e-4)
    assert found[0] == pytest.approx(1.0)
    fall = 1e-4 * network.rlen[0]  # the least fall between two reaches of one length
    assert found[1:] == pytest.approx([0.8 + fall, 0.6 + 2 * fall])


@pytest.mark.parametrize("under", [2.0, 7.5])  # 7.5 m is deeper than max_bed_sag
def test_a_bed_the_dem_puts_lower_does_not_move(under):
    column = _column([100.0, 99.0, 98.0], [[80.0, 79.0, 78.0]])
    low = replace(_network_3(), rtp=np.array([100.0, 99.0, 98.0]) - under)
    found = apply_bed_profile(low, column, ReachNetworkOptions(), location="t")
    assert found.rtp == pytest.approx(low.rtp)


def test_a_bed_sinks_by_max_bed_sag_at_most_to_go_downhill():
    column = _column(
        [100.0, 90.0, 98.0], [[70.0, 60.0, 68.0]]
    )  # the ground climbs after the middle
    given = replace(_network_3(), rtp=np.array([100.0, 90.0, 98.0]))
    with pytest.warns(UserWarning, match="climbs downstream at 1 of 3 reaches"):
        found = apply_bed_profile(given, column, ReachNetworkOptions(), location="t")
    assert found.rtp == pytest.approx([99.5, 89.5, 92.5])  # 98 - 0.5 - 5


def test_a_written_reach_keeps_the_altitude_of_its_bed():
    column = _column([100.0, 99.0, 98.0], [[80.0, 79.0, 78.0]])
    reach = {"length": 10.0, "width": 1.0, "slope": 0.01, "top": 100.0}
    given = replace(_network_3(), rtp=np.array([100.0, 99.0, 98.0]))
    options = ReachNetworkOptions(reaches=[reach])
    assert apply_bed_profile(given, column, options, location="t").rtp == pytest.approx(given.rtp)


def test_the_bed_keeps_its_clearance_above_the_bottom_of_the_cell():
    column = _column([100.0, 99.0, 98.0], [[99.0, 98.0, 97.0]])
    low = [98.0, 97.0, 96.0]  # targets under the cells, so the clearance decides
    net = replace(_network_3(), rbth=np.full(3, 0.5), rtp=np.array(low))
    for clearance in (0.1, 0.3):
        solved = bed_profile(
            net,
            column,
            min_slope=1e-4,
            bed_incision=0.0,
            max_bed_sag=5.0,
            bed_clearance=clearance,
            location="t",
        )
        assert solved == pytest.approx([99.5 + clearance, 98.5 + clearance, 97.5 + clearance])


def test_bed_profile_caps_a_bed_above_its_own_ground():
    column = _column([100.0, 99.0, 98.0], [[90.0, 89.0, 88.0]])
    net = _network_3()
    net = type(net)(**{**vars(net), "rtp": np.array([99.5, 99.9, 97.5])})
    solved = bed_profile(
        net,
        column,
        min_slope=1e-4,
        bed_incision=0.0,
        max_bed_sag=5.0,
        bed_clearance=0.1,
        location="t",
    )
    assert solved == pytest.approx([99.5, 99.0, 97.5])  # a bed never sits above its own cell top


@given(rlen=st.lists(st.floats(5.0, 50.0), min_size=2, max_size=8))
def test_the_solved_bed_never_rises_downstream(rlen):
    n = len(rlen)
    top = 100.0 - 2.0 * np.arange(n)  # cells sloping down downstream
    column = _column(top, [top - 10.0])
    records = [
        {
            "ifno": i,
            "cellid": (0, i),
            "rlen": rlen[i],
            "rwid": 1.0,
            "rgrd": 0.01,
            "rtp": top[i] - 0.5,  # a target inside its cell
            "upstream": () if i == 0 else (i - 1,),
            "downstream": (i + 1,) if i < n - 1 else (),
            "ustrf": 1.0,
            "is_headwater": i == 0,
            "is_terminal_to_lake": False,
            "terminal_lake": None,
        }
        for i in range(n)
    ]
    net = freeze_network("net0", records, ReachNetworkOptions())
    solved = bed_profile(
        net,
        column,
        min_slope=1e-4,
        bed_incision=0.5,
        max_bed_sag=5.0,
        bed_clearance=0.1,
        location="t",
    )
    for i in range(n - 1):
        assert solved[i + 1] <= solved[i] + 1e-9  # the bed drops, never rises, downstream
        assert solved[i] <= top[i]  # and stays under the top of its own cell


# -- the forcings --------------------------------------------------------------------------------------


def test_forcing_targets_share_the_runoff_by_length_and_the_inflow_by_area():
    net = _network_3()
    runoff = forcing_targets("runoff", net)
    assert runoff.sum() == pytest.approx(1.0)
    assert np.array_equal(runoff, net.rlen / net.rlen.sum())
    head = forcing_targets("inflow", net)
    assert head[0] == pytest.approx(1.0) and head[1:].sum() == 0.0  # one headwater takes all


def _axis() -> object:
    return axis_of(TimeOptions(start="2003-01-01", end="2003-03-31", step="30 days"))


@given(rate=st.floats(min_value=0.0, max_value=1e-2))
def test_the_runoff_is_shared_by_length_and_keeps_its_total(rate):
    options = ReachNetworkOptions(runoff=rate)
    net = _network_3()
    forcings = reach_forcings(options, net, _axis(), Path("."), location="model.streams.net0")
    runoff = forcings["runoff"]
    assert runoff.shape == (3, 3)  # (nper, n)
    for kper in range(3):
        # the runoff is shared by length, so the per-reach rates sum to the declared rate
        assert runoff[kper].sum() == pytest.approx(rate)
        assert (runoff[kper] >= 0.0).all()


# -- resolve_network and the trait ---------------------------------------------------------------------


def test_an_explicit_network_is_numbered_as_declared():
    options = ReachNetworkOptions.model_validate(
        {
            "reaches": [
                {"length": 10.0, "width": 1.0, "slope": 0.01, "top": 99.0, "downstream": [2]},
                {"length": 20.0, "width": 2.0, "slope": 0.01, "top": 98.0, "upstream": [1]},
            ],
        }
    )
    net = resolve_network(
        GRID,
        _column(np.full(4, 100.0), [np.full(4, 90.0)]),
        options,
        None,
        name="net0",
        location="t",
    )
    assert net.n == 2
    assert net.rlen.tolist() == [10.0, 20.0]
    assert net.downstream_of(0).tolist() == [1]
    assert net.upstream_of(1).tolist() == [0]
    assert net.downstream_increasing


def test_the_sfr_trait():
    fn = TRAITS["sfr"][1]
    assert fn({"a": ReachNetworkOptions()}) is True
    assert fn({}) is False


def test_a_bed_that_climbs_where_the_ground_does_is_said():
    # the bottom of the second cell is 1 m above the bed that comes in
    column = _column([100.0, 105.0, 98.0], [[90.0, 100.4, 88.0]])
    with pytest.warns(UserWarning, match="climbs downstream at 1 of 3 reaches.*at reach 2"):
        bed_profile(
            _network_3(),
            column,
            min_slope=1e-4,
            bed_incision=0.0,
            max_bed_sag=5.0,
            bed_clearance=0.1,
            location="t",
        )
