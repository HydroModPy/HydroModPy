"""The reach network of the model (SFR reaches, widths, beds, transfers), against HydroModPy 2."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from shapely import wkt as shapely_wkt
from shapely.geometry import LineString

from hydromodpy.grid import Chain, Grid
from hydromodpy.model.column import Column
from hydromodpy.model.streams import (
    MIN_PIECE_LENGTH_M,
    TRAITS,
    ReachNetworkOptions,
    ReachWidthByOrder,
    ReachWidthConstant,
    ReachWidthPowerLaw,
    bed_profile,
    chain_pieces,
    crossing_pieces,
    number_reaches,
    reach_forcings,
    reach_width,
    resolve_network,
)
from hydromodpy.model.transfers import drainage_transfers, sfr_to_lake_transfers
from hydromodpy.time import axis

HELPERS = (
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/work/L03/shared"
)
V2DUMP = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/work/L03/shared/v2"
)


# --- the SFR model concept (lot L03, aSfr) -------------------------------------

# The five traced parent reaches of the cheze cases, dumped from the frozen v2 run
# (SfrReachTrace of flow.sinks_sources.sfr.net0): (ifno, wkt, rtp, rgrd, strahler,
#  area_km2, upstream, downstream, terminal_to_lake, terminal_lake).
TRACES = [
    (
        0,
        "LINESTRING (300012.5 6702062.5, 300012.5 6702037.5, 300012.5 6702012.5, 300012.5 6701987.5, 300012.5 6701962.5, 300012.5 6701937.5, 300012.5 6701912.5, 300012.5 6701887.5, 300012.5 6701862.5, 300012.5 6701837.5, 300012.5 6701812.5, 300012.5 6701787.5, 300012.5 6701762.5, 300012.5 6701737.5, 300012.5 6701712.5, 300012.5 6701687.5, 300012.5 6701662.5, 300012.5 6701637.5, 300012.5 6701612.5, 300012.5 6701587.5, 300012.5 6701562.5, 300012.5 6701537.5, 300012.5 6701512.5, 300012.5 6701487.5, 300012.5 6701462.5, 300012.5 6701437.5, 300012.5 6701412.5, 300012.5 6701387.5, 300012.5 6701362.5, 300012.5 6701337.5, 300012.5 6701312.5, 300012.5 6701287.5)",
        90.625,
        0.015,
        1,
        0.765625,
        [],
        [4],
        False,
        None,
    ),
    (
        1,
        "LINESTRING (302187.5 6701262.5, 302162.5 6701262.5, 302137.5 6701262.5, 302112.5 6701262.5, 302087.5 6701262.5, 302062.5 6701262.5, 302037.5 6701262.5, 302012.5 6701262.5, 301987.5 6701262.5, 301962.5 6701262.5, 301937.5 6701262.5, 301912.5 6701262.5, 301887.5 6701262.5, 301862.5 6701262.5, 301837.5 6701262.5, 301812.5 6701262.5, 301787.5 6701262.5, 301762.5 6701262.5, 301737.5 6701262.5, 301712.5 6701262.5, 301687.5 6701262.5, 301662.5 6701262.5, 301637.5 6701262.5, 301612.5 6701262.5, 301587.5 6701262.5, 301562.5 6701262.5, 301537.5 6701262.5, 301512.5 6701262.5, 301487.5 6701262.5, 301462.5 6701262.5, 301437.5 6701262.5, 301412.5 6701262.5, 301387.5 6701262.5, 301362.5 6701262.5, 301337.5 6701262.5, 301312.5 6701262.5, 301287.5 6701262.5, 301262.5 6701262.5, 301237.5 6701262.5, 301212.5 6701262.5, 301187.5 6701262.5, 301162.5 6701262.5, 301137.5 6701262.5, 301112.5 6701262.5, 301087.5 6701262.5, 301062.5 6701262.5, 301037.5 6701262.5, 301012.5 6701262.5, 300987.5 6701262.5, 300962.5 6701262.5, 300937.5 6701262.5, 300912.5 6701262.5, 300887.5 6701262.5, 300862.5 6701262.5, 300837.5 6701262.5, 300812.5 6701262.5, 300787.5 6701262.5, 300762.5 6701262.5, 300737.5 6701262.5, 300712.5 6701262.5, 300687.5 6701262.5, 300662.5 6701262.5, 300637.5 6701262.5, 300612.5 6701262.5, 300587.5 6701262.5, 300562.5 6701262.5, 300537.5 6701262.5, 300512.5 6701262.5, 300487.5 6701262.5, 300462.5 6701262.5, 300437.5 6701262.5, 300412.5 6701262.5, 300387.5 6701262.5, 300362.5 6701262.5, 300337.5 6701262.5, 300312.5 6701262.5, 300287.5 6701262.5)",
        95.75,
        0.02,
        1,
        4.0,
        [],
        [],
        True,
        1,
    ),
    (
        2,
        "LINESTRING (300012.5 6700437.5, 300012.5 6700462.5, 300012.5 6700487.5, 300012.5 6700512.5, 300012.5 6700537.5, 300012.5 6700562.5, 300012.5 6700587.5, 300012.5 6700612.5, 300012.5 6700637.5, 300012.5 6700662.5, 300012.5 6700687.5, 300012.5 6700712.5, 300012.5 6700737.5, 300012.5 6700762.5, 300012.5 6700787.5, 300012.5 6700812.5, 300012.5 6700837.5, 300012.5 6700862.5, 300012.5 6700887.5, 300012.5 6700912.5, 300012.5 6700937.5, 300012.5 6700962.5, 300012.5 6700987.5, 300012.5 6701012.5, 300012.5 6701037.5, 300012.5 6701062.5, 300012.5 6701087.5, 300012.5 6701112.5, 300012.5 6701137.5, 300012.5 6701162.5, 300012.5 6701187.5, 300012.5 6701212.5, 300012.5 6701237.5)",
        90.625,
        0.015,
        1,
        0.796875,
        [],
        [4],
        False,
        None,
    ),
    (
        3,
        "LINESTRING (300062.5 6701262.5, 300037.5 6701262.5)",
        90.75,
        0.02,
        1,
        4.625,
        [],
        [4],
        False,
        None,
    ),
    (
        4,
        "LINESTRING (300012.5 6701262.5, 300037.5 6701262.5)",
        90.25,
        0.0001,
        2,
        6.25,
        [0, 2, 3],
        [],
        False,
        None,
    ),
]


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


GRID = quad_grid(3, 4, 10.0)
"""Three rows of four 10 m cells on [0, 40] x [0, 30], row 0 north (the v2 test grid)."""

MIDDLE_ROW = [4, 5, 6, 7]


def _with_river(cells) -> Grid:
    from hydromodpy.grid import amend

    return amend(GRID, chains=(Chain("rivers", 0, np.asarray(cells, dtype=np.int64)),))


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
    stub = LineString([(14.0, 15.0), (14.0 + 0.5 * MIN_PIECE_LENGTH_M, 15.0)])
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
    graze = 0.5 * MIN_PIECE_LENGTH_M
    line = LineString([(10.0 + graze, 0.0), (30.0 + graze, 20.0)])
    pieces = crossing_pieces(GRID, line)
    assert sum(p.length for p in pieces) == pytest.approx(line.length, abs=1e-5)
    assert all(p.length >= MIN_PIECE_LENGTH_M for p in pieces)


WIDTH_CASES = [
    pytest.param(ReachWidthConstant(value=2.0), 1, 1.0, 2.0, id="constant"),
    pytest.param(ReachWidthByOrder(widths={1: 2.0, 3: 6.0}), 5, 1.0, 6.0, id="above the widest"),
    pytest.param(ReachWidthByOrder(widths={1: 2.0, 3: 6.0}), 2, 1.0, 2.0, id="between two orders"),
    pytest.param(ReachWidthByOrder(widths={2: 4.0, 3: 6.0}), 1, 1.0, 4.0, id="below the narrowest"),
    pytest.param(ReachWidthPowerLaw(coef=2.0, exp=0.5), 1, 4.0, 4.0, id="power law"),
]


@pytest.mark.parametrize(("width", "strahler", "area_km2", "expected"), WIDTH_CASES)
def test_reach_width_laws(width, strahler, area_km2, expected):
    assert reach_width(width, strahler=strahler, area_km2=area_km2, location="net") == expected


def test_the_kahn_numbering_keeps_the_v2_tie_rule():
    # Two zero-indegree nodes: the queue starts sorted [0, 1]; popping 0 frees nothing,
    # popping 1 frees 2, popping 2 frees 3. Expected order (v2 _number_and_freeze):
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


def _column(top, botm):
    top = np.asarray(top, dtype=float)
    botm = np.asarray(botm, dtype=float)
    n = top.size
    return Column(
        ground=top, top=top, botm=botm, idomain=np.ones((botm.shape[0], n), dtype=np.int64)
    )


def _network_3():
    """A 3-reach chain on cells 0, 1, 2 of a one-layer column, from the v2 bed test."""
    from hydromodpy.model.streams import freeze_network

    records = [
        {
            "ifno": 0,
            "cellid": (0, 0),
            "rlen": 10.0,
            "rwid": 1.0,
            "rgrd": 0.01,
            "rtp": 99.5,
            "upstream": (),
            "downstream": (1,),
            "ustrf": 1.0,
            "is_headwater": True,
            "is_terminal_to_lake": False,
            "terminal_lake": None,
        },
        {
            "ifno": 1,
            "cellid": (0, 1),
            "rlen": 10.0,
            "rwid": 1.0,
            "rgrd": 0.01,
            "rtp": 98.5,
            "upstream": (0,),
            "downstream": (2,),
            "ustrf": 1.0,
            "is_headwater": False,
            "is_terminal_to_lake": False,
            "terminal_lake": None,
        },
        {
            "ifno": 2,
            "cellid": (0, 2),
            "rlen": 10.0,
            "rwid": 1.0,
            "rgrd": 0.01,
            "rtp": 97.5,
            "upstream": (1,),
            "downstream": (),
            "ustrf": 1.0,
            "is_headwater": False,
            "is_terminal_to_lake": False,
            "terminal_lake": None,
        },
    ]
    return freeze_network("net0", records, rbth=1.0, rhk=1e-6, man=0.035)


def test_bed_profile_keeps_the_targets_inside_their_cells():
    column = _column([100.0, 99.0, 98.0], [[90.0, 89.0, 88.0]])
    net = _network_3()
    solved = bed_profile(
        net, column, min_slope=1e-4, bed_incision=None, max_bed_sag=5.0, location="t"
    )
    assert solved == pytest.approx([99.5, 98.5, 97.5])
    solved = bed_profile(
        net, column, min_slope=1e-4, bed_incision=0.5, max_bed_sag=5.0, location="t"
    )
    assert solved == pytest.approx([99.5, 98.5, 97.5])


def test_bed_profile_caps_a_bed_above_its_own_ground():
    column = _column([100.0, 99.0, 98.0], [[90.0, 89.0, 88.0]])
    net = _network_3()
    net = type(net)(**{**vars(net), "rtp": np.array([99.5, 99.9, 97.5])})
    solved = bed_profile(
        net, column, min_slope=1e-4, bed_incision=None, max_bed_sag=5.0, location="t"
    )
    assert solved == pytest.approx([99.5, 99.0, 97.5])  # v2 solve_reach_bed_profile


def test_the_sfr_trait():
    fn = TRAITS["sfr"][1]
    assert fn({"a": ReachNetworkOptions(enabled=True)}) is True
    assert fn({"a": ReachNetworkOptions(enabled=False)}) is False
    assert fn({}) is False


# --- the oracle runs ---------------------------------------------------------


def _parents():
    import shapely

    return [
        SimpleNamespace(
            ifno=t[0],
            line=shapely_wkt.loads(t[1]),
            rtp=t[2],
            rgrd=t[3],
            strahler=t[4],
            area_km2=t[5],
            upstream=tuple(t[6]),
            downstream=tuple(t[7]),
            is_terminal_to_lake=t[8],
            terminal_lake=t[9],
        )
        for t in TRACES
    ]


def _oracle_sfr(case_run: str, dump_name: str):
    sys.path.insert(0, HELPERS)
    from oracle_case import config, grid_of, inputs, snapshot

    snap = snapshot(case_run)
    arrays = inputs(snap)
    grid = grid_of(snap)
    ground = arrays["hmp/ground/ground"]
    column = Column(
        ground=ground,
        top=ground,
        botm=arrays["mf6/gwf6/disv/botm"],
        idomain=arrays["mf6/gwf6/disv/idomain"].astype(np.int64),
    )
    cfg = config(snap)
    net_id, net_cfg = next(iter(cfg["flow"]["sinks_sources"]["sfr"].items()))
    options = ReachNetworkOptions.model_validate(net_cfg)
    dump = np.load(V2DUMP / f"{dump_name}.npz", allow_pickle=True)
    lake_ids = [str(x) for x in dump["lake_ids"]]
    lake_cells_by_number = {
        i: [int(c) for c in dump[f"lake_cells|{lid}"]] for i, lid in enumerate(lake_ids)
    }
    lake_number_of = {int(c): num + 1 for num, cells in lake_cells_by_number.items() for c in cells}
    location = f"flow.sinks_sources.sfr.{net_id}"
    net = resolve_network(
        grid,
        column,
        options,
        _parents(),
        name=net_id,
        location=location,
        lake_cell2d=frozenset(lake_number_of),
        lake_number_of=lake_number_of,
    )
    return snap, arrays, grid, column, options, net, location, lake_cells_by_number, dump


ORACLE_CASES = [
    pytest.param(
        "projects/cheze_valley/cheze_valley",
        "cheze_valley__cheze_valley",
        id="cheze_valley",
    ),
    pytest.param(
        "projects/sfr_cheze_e2e/sfr_cheze_e2e_",
        "sfr_cheze_e2e__sfr_cheze_e2e_",
        id="sfr_cheze_e2e",
    ),
]


CASES = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle/cases"
)


def _oracle_available(case_run: str) -> bool:
    return (
        (CASES / case_run / "inputs.npz").exists()
        and (V2DUMP / "cheze_valley__cheze_valley.npz").exists()
        and Path(HELPERS).exists()
    )


@pytest.mark.parametrize(("case_run", "dump_name"), ORACLE_CASES)
def test_the_sfr_packagedata_matches_the_oracle(case_run, dump_name):
    if not _oracle_available(case_run):
        pytest.skip("oracle snapshot, helpers or v2 dump missing")
    snap, arrays, grid, column, options, net, location, lake_cells, dump = _oracle_sfr(
        case_run, dump_name
    )
    n = net.n
    pkg = {
        k.rsplit("/", 1)[-1]: v
        for k, v in arrays.items()
        if k.startswith("mf6/gwf6/sfr/packagedata/")
    }
    cellid = np.column_stack([net.layer, net.cell]).astype(float)
    ncon = (net.up_ptr[1:] - net.up_ptr[:-1]) + (net.down_ptr[1:] - net.down_ptr[:-1])
    assert np.array_equal(cellid, pkg["cellid"])
    assert np.array_equal(np.arange(n, dtype=np.int64), pkg["ifno"].astype(np.int64))
    for name, mine in [
        ("rlen", net.rlen),
        ("rwid", net.rwid),
        ("rgrd", net.rgrd),
        ("rtp", net.rtp),
        ("rbth", net.rbth),
        ("rhk", net.rhk),
        ("man", net.man),
        ("ustrf", net.ustrf),
    ]:
        assert np.array_equal(mine, pkg[name]), name
    assert np.array_equal(ncon.astype(np.int64), pkg["ncon"].astype(np.int64))
    assert np.array_equal(np.zeros(n), pkg["ndv"])
    # connections: signed rows [ifno, *up, *(-down)]
    con = {
        k.rsplit("/", 1)[-1]: v
        for k, v in arrays.items()
        if k.startswith("mf6/gwf6/sfr/connectiondata/")
    }
    rows = [
        [i, *(int(u) for u in net.upstream_of(i)), *(-int(d) for d in net.downstream_of(i))]
        for i in range(n)
    ]
    width = max(len(r) for r in rows)
    padded = np.full((n, width), np.nan)
    for i, r in enumerate(rows):
        padded[i, : len(r)] = r
    for j in range(width - 1):
        assert np.array_equal(padded[:, j + 1], con[f"ic_{j}"], equal_nan=True), f"ic_{j}"


@pytest.mark.parametrize(("case_run", "dump_name"), ORACLE_CASES)
def test_the_sfr_period_and_mvr_rows_match_the_oracle(case_run, dump_name):
    if not _oracle_available(case_run):
        pytest.skip("oracle snapshot, helpers or v2 dump missing")
    snap, arrays, grid, column, options, net, location, lake_cells, dump = _oracle_sfr(
        case_run, dump_name
    )
    n = net.n
    cfg_time = None
    import tomllib

    raw = tomllib.loads((snap / "config.toml").read_text())
    t = raw["simulation"]["time"]
    time = axis(
        str(t["start_datetime"]).replace(" ", "T"),
        str(t["end_datetime"]).replace(" ", "T"),
        t["step_value"],
        t["step_unit"].replace("day", "day"),
        first_period_steady=True,
    )
    forcings = reach_forcings(
        options,
        net,
        time,
        snap,
        location=location,
        coverage_policy=t.get("coverage_policy", "error"),
    )
    per = {
        k.rsplit("/", 1)[-1]: v
        for k, v in arrays.items()
        if k.startswith("mf6/gwf6/sfr/perioddata/0/")
    }
    if "sfrsetting_data" in per:
        assert np.array_equal(np.arange(n, dtype=np.int64), per["ifno"].astype(np.int64))
        assert np.array_equal(forcings["runoff"][0], per["sfrsetting_data"])
    # transfers: drainage rows then the stream-to-lake rows, in this order
    from hydromodpy.grid import neighbours

    drn_cells = dump["drn_rows|0|cellid"][:, 1].astype(np.int64)
    face_adjacency = [set(neighbours(grid, c).tolist()) for c in range(grid.n_cells)]
    reach_cell_to_ifno = {int(net.cell[i]): i for i in range(n) if net.cell[i] >= 0}
    lake_cell_to_number = {int(c): num for num, cells in lake_cells.items() for c in cells}
    drain_rows = drainage_transfers(
        drn_cells,
        arrays["hmp/descent/receiver"],
        arrays["hmp/descent/constant_head"],
        arrays["hmp/descent/basin"],
        face_adjacency,
        arrays["hmp/ground/ground"],
        reach_cell_to_ifno,
        lake_cell_to_number,
    )
    has_downstream = np.asarray([net.down_ptr[i + 1] - net.down_ptr[i] > 0 for i in range(n)])
    geo = raw["geographic"]["catchment"]
    outlet_xy = (float(geo["x_outlet"]), float(geo["y_outlet"]))
    sfr_rows = sfr_to_lake_transfers(
        reach_cell=net.cell,
        terminal=net.terminal,
        terminal_lake=net.terminal_lake,
        has_downstream=has_downstream,
        centroids=grid.centres,
        lake_cells_by_number=lake_cells,
        outlet_xy=outlet_xy,
        outflow_to_lake=options.outflow_to_lake,
        rule=options.outflow_mvrtype,
        value=options.outflow_value,
        feeder_snap_m=options.lake_feeder_snap,
        keepout_m=options.outlet_keepout,
        location=location,
    )
    rows = drain_rows + sfr_rows
    mvr = {
        k.rsplit("/", 1)[-1]: v
        for k, v in arrays.items()
        if k.startswith("mf6/gwf6/mvr/perioddata/0/")
    }
    assert np.array_equal(
        np.asarray([r.from_id for r in rows], dtype=np.int64), mvr["id1"].astype(np.int64)
    )
    assert np.array_equal(
        np.asarray([r.to_id for r in rows], dtype=np.int64), mvr["id2"].astype(np.int64)
    )
    assert np.array_equal(np.asarray([r.value for r in rows]), mvr["value"])
