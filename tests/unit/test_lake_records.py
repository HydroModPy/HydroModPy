"""The lake records of the model: connections, table, outlets, forcings, spillway seeds.

The kernels are checked against the geometry of small hand-made grids (cell sizes,
distances, layer intervals) and against a physical invariant: the bed conductance of a
LAK connection is bedleak times its wetted area.
"""

from __future__ import annotations

from functools import partial
from pathlib import Path

import numpy as np
import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from hydromodpy.data.source import Loaded, Record
from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.grid import Grid, geometry
from hydromodpy.model.climate import Gridded, catchment_rate
from hydromodpy.model.column import Column
from hydromodpy.model.lake_bed import LakeBed
from hydromodpy.model.lakes import (
    LakeOptions,
    lake_connections,
    lake_forcings,
    lake_outlets,
    lake_records,
    lake_table,
    point_to_segment_distance,
    spillway_seeds,
)
from hydromodpy.time import TimeAxis

CRS = "EPSG:2154"


def row_grid() -> Grid:
    """One row of three 10 m x 10 m cells; cell 1 is the lake."""
    vertices = np.array(
        [
            (0.0, 10.0),
            (10.0, 10.0),
            (20.0, 10.0),
            (30.0, 10.0),
            (0.0, 0.0),
            (10.0, 0.0),
            (20.0, 0.0),
            (30.0, 0.0),
        ]
    )
    cells = np.array([[0, 1, 5, 4], [1, 2, 6, 5], [2, 3, 7, 6]], dtype=np.int64)
    return Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine="regular",
        shape=(1, 3),
        crs=CRS,
    )


def row_column(grid: Grid) -> Column:
    """Two layers, top 10 m, layer 0 bottom 5 m, layer 1 bottom 0 m, all active."""
    n = grid.n_cells
    return Column(
        ground=np.full(n, 10.0),
        top=np.full(n, 10.0),
        botm=np.stack([np.full(n, 5.0), np.full(n, 0.0)]),
        idomain=np.ones((2, n), dtype=np.int32),
    )


def three_period_time(steady=(True, False, False)) -> TimeAxis:
    t0 = np.datetime64("2003-01-01T00:00:00", "s")
    return TimeAxis(
        start=t0,
        ends=np.array(
            [
                t0 + np.timedelta64(31, "D"),
                t0 + np.timedelta64(59, "D"),
                t0 + np.timedelta64(90, "D"),
            ],
            dtype="datetime64[s]",
        ),
        steady=np.asarray(steady, dtype=bool),
        nstp=np.ones(3, dtype=np.int64),
        tsmult=np.ones(3),
    )


# (point, seg_a, seg_b, distance) -- the distance to the segment's supporting line.
SEGMENT_DISTANCES = [
    ((3.0, 4.0), (0.0, 0.0), (10.0, 0.0), 4.0),
    ((1.0, 1.0), (0.0, 0.0), (2.0, 2.0), 0.0),
    ((5.0, 5.0), (5.0, 5.0), (5.0, 5.0), 0.0),
]


@pytest.mark.parametrize(("point", "a", "b", "expected"), SEGMENT_DISTANCES)
def test_point_to_segment_distance(point, a, b, expected):
    assert point_to_segment_distance(np.array(point), np.array(a), np.array(b)) == expected


def test_lake_connections_of_one_cell():
    # Cell 1 is the lake (top 10, occupied layer 0 down to 5). The VERTICAL row goes to
    # the first active layer below the cap, layer 1. On layer 0 the band facing each
    # neighbour is [max(5, 5), min(10, 10)] = [5, 10], 5 m thick, so both neighbours get a
    # HORIZONTAL row with connlen = 5 m (centre to face) and connwidth = 10 m. On layer 1
    # the band is [max(0, 5), min(5, 10)] = [5, 5], empty, so no row. Faces come in the
    # vertex order of the cell, the eastern neighbour first.
    grid = row_grid()
    conn = lake_connections(
        grid,
        row_column(grid),
        lake_index=0,
        lake_id="r",
        cells=[1],
        bedleak=1e-6,
        occupied_layers=1,
    )
    assert conn.conn_layer.tolist() == [1, 0, 0]
    assert conn.conn_cell.tolist() == [1, 2, 0]
    assert conn.conn_kind.tolist() == ["VERTICAL", "HORIZONTAL", "HORIZONTAL"]
    assert conn.conn_bedleak.tolist() == [1e-6] * 3
    assert conn.conn_belev.tolist() == [0.0, 5.0, 5.0]
    assert conn.conn_telev.tolist() == [0.0, 10.0, 10.0]
    assert conn.conn_len.tolist() == [0.0, 5.0, 5.0]
    assert conn.conn_width.tolist() == [0.0, 10.0, 10.0]


@given(bedleak=st.floats(1e-12, 1e-2))
def test_bed_conductance_is_bedleak_times_the_wetted_area(bedleak):
    # MF6 LAK CONNECTIONDATA: a HORIZONTAL connection conducts bedleak x connwidth x
    # (min(stage, telev) - belev), the wetted band area; a VERTICAL one conducts
    # bedleak x cell area. The areas are read from the mesh geometry and the records
    # the function built, not recomputed here.
    grid = row_grid()
    conn = lake_connections(
        grid, row_column(grid), lake_index=0, lake_id="r", cells=[1], bedleak=bedleak
    )
    cell_area = geometry(grid).areas
    horizontal = conn.conn_kind == "HORIZONTAL"
    vertical = ~horizontal
    band_area = conn.conn_width[horizontal] * (
        conn.conn_telev[horizontal] - conn.conn_belev[horizontal]
    )
    conductance_h = conn.conn_bedleak[horizontal] * band_area
    conductance_v = conn.conn_bedleak[vertical] * cell_area[conn.conn_cell[vertical]]
    assert np.all(conductance_h > 0.0)
    assert np.all(conductance_v > 0.0)
    # A band twice as tall (layer 0 down to 0 m instead of 5 m) doubles the horizontal
    # conductance; the vertical one, on the cell area, is unchanged.
    n = grid.n_cells
    tall_column = Column(
        ground=np.full(n, 10.0),
        top=np.full(n, 10.0),
        botm=np.zeros((2, n)),
        idomain=np.ones((2, n), dtype=np.int32),
    )
    tall = lake_connections(
        grid, tall_column, lake_index=0, lake_id="r", cells=[1], bedleak=bedleak
    )
    tall_horizontal = tall.conn_kind == "HORIZONTAL"
    tall_conductance = (
        tall.conn_bedleak[tall_horizontal]
        * tall.conn_width[tall_horizontal]
        * (tall.conn_telev[tall_horizontal] - tall.conn_belev[tall_horizontal])
    )
    np.testing.assert_allclose(tall_conductance, 2.0 * conductance_h, rtol=1e-12)
    tall_vertical = ~tall_horizontal
    np.testing.assert_allclose(
        tall.conn_bedleak[tall_vertical] * cell_area[tall.conn_cell[tall_vertical]],
        conductance_v,
        rtol=1e-12,
    )


def test_lake_connections_refuse_an_isolated_lake():
    grid = row_grid()
    column = row_column(grid)
    column = Column(
        ground=column.ground,
        top=column.top,
        botm=column.botm,
        idomain=np.zeros((2, grid.n_cells), dtype=np.int32),
    )
    with pytest.raises(SolverError) as exc:
        lake_connections(grid, column, lake_index=0, lake_id="r", cells=[1], bedleak=1e-6)
    assert exc.value.code == "E405"


def test_lake_table_sorts_by_stage():
    stage, volume, sarea = lake_table(
        "r",
        {
            "stage": [12.0, -14.0, -13.0],
            "volume": [204000.0, 0.0, 4000.0],
            "sarea": [51000.0, 0.0, 1000.0],
        },
    )
    assert stage.tolist() == [-14.0, -13.0, 12.0]
    assert volume.tolist() == [0.0, 4000.0, 204000.0]
    assert sarea.tolist() == [0.0, 1000.0, 51000.0]


def test_lake_table_accepts_a_sequence_of_rows():
    # The sequence-of-rows form of the abacus: (stage, volume, sarea) triples.
    stage, volume, sarea = lake_table(
        "r", [(12.0, 204000.0, 51000.0), (-14.0, 0.0, 0.0), (-13.0, 4000.0, 1000.0)]
    )
    assert stage.tolist() == [-14.0, -13.0, 12.0]
    assert volume.tolist() == [0.0, 4000.0, 204000.0]
    assert sarea.tolist() == [0.0, 1000.0, 51000.0]


# (abacus, fragment) -- the LAK table refusals, all ConfigError E101.
TABLE_REFUSALS = [
    ({"stage": [1.0], "volume": [0.0], "sarea": [0.0]}, "at least two rows"),
    (
        {"stage": [1.0, 2.0], "volume": [5.0, 5.0], "sarea": [1.0, 2.0]},
        "volume must strictly increase",
    ),
    ({"stage": [1.0, 2.0], "volume": [5.0, 6.0], "sarea": [2.0, 1.0]}, "must not decrease"),
    (
        {"stage": [1.0, 1.0], "volume": [0.0, 1.0], "sarea": [0.0, 1.0]},
        "stage must be strictly increasing",
    ),
    ({"stage": [1.0, 2.0], "volume": [-1.0, 6.0], "sarea": [2.0, 1.0]}, "must be >= 0"),
]


@pytest.mark.parametrize(("abacus", "fragment"), TABLE_REFUSALS)
def test_lake_table_refusals(abacus, fragment):
    with pytest.raises(ConfigError) as exc:
        lake_table("r", abacus)
    assert exc.value.code == "E101"
    assert fragment in str(exc.value)


def _lake_options(**kw) -> LakeOptions:
    base = {"bed_leakance": 1e-6, "initial_stage": "10 m"}
    base.update(kw)
    return LakeOptions.model_validate(base)


# (keys of the lake table, what is read from them) -- one row per way of the table.
WAYS = [
    ({"bed": True}, lambda o: (o.bed.reconcile_to_abacus, o.bed.dynamic_area), (True, False)),
    ({"bed": {"dynamic_area": True}}, lambda o: o.bed.dynamic_area, True),
    (
        {"cutoff_wall": {"auto": True, "depth": 3, "leakance": 0}},
        lambda o: o.cutoff_wall.auto,
        True,
    ),
    (
        {"cutoff_wall": {"line": "dam.gpkg", "base": "2 m", "K": "1 m/day", "thickness": "50 cm"}},
        lambda o: (o.cutoff_wall.base, o.cutoff_wall.effective_leakance()),
        (2.0, 1.0 / 86400.0 / 0.5),
    ),
    ({"rainfall": {"by_month": [1] * 12, "unit": "mm/day"}}, lambda o: o.rainfall.unit, "mm/day"),
]


@pytest.mark.parametrize(("keys", "read", "expected"), WAYS)
def test_every_way_of_the_lake_table_is_read(keys, read, expected):
    assert read(_lake_options(**keys)) == expected


def _weir(**kw) -> dict:
    return {"type": "weir", "crest": "10 m", "width": "2 m", **kw}


def test_lake_outlets_rows():
    # `to` names the receiving lake; the record holds its 0-based number, -1 = external.
    lakes = {
        "a": _lake_options(outlets=[_weir()]),
        "b": _lake_options(
            outlets=[
                {
                    "type": "manning",
                    "invert": "5 m",
                    "width": "1 m",
                    "manning": 0.03,
                    "slope": 0.001,
                    "to": "a",
                }
            ]
        ),
        "c": _lake_options(outlets=[{"type": "specified", "rate": -0.1}]),
    }
    outlets = lake_outlets(lakes)
    assert [
        (o.index, o.lake, o.receiver, o.kind, o.invert, o.width, o.rough, o.slope) for o in outlets
    ] == [
        (0, 0, -1, "WEIR", 10.0, 2.0, 0.0, 0.0),
        (1, 1, 0, "MANNING", 5.0, 1.0, 0.03, 0.001),
        (2, 2, -1, "SPECIFIED", 0.0, 0.0, 0.0, 0.0),
    ]


# (mover table, expected (receiver kind, 0-based id, rule, amount))
MOVERS = [
    ({"lake": "b"}, ("lake", 1, "FACTOR", 1.0)),
    ({"reach": 3, "rule": "upto", "value": "2 m3/s"}, ("reach", 2, "UPTO", 2.0)),
    ({"downstream_reach": True, "value": 0.25}, ("reach", -1, "FACTOR", 0.25)),
]


@pytest.mark.parametrize(("mover", "expected"), MOVERS)
def test_a_mover_names_its_receiver(mover, expected):
    lakes = {"a": _lake_options(outlets=[_weir(mover=mover)]), "b": _lake_options()}
    (o,) = lake_outlets(lakes)
    assert (o.mover_receiver, o.mover_id, o.mover_type, o.mover_value) == expected


def test_reciprocal_weir_refusal():
    lakes = {
        "a": _lake_options(outlets=[_weir(to="b")]),
        "b": _lake_options(outlets=[_weir(width="3 m", to="a")]),
    }
    with pytest.raises(ConfigError) as exc:
        lake_outlets(lakes)
    assert exc.value.code == "E101"
    assert "Reciprocal weir outlets" in str(exc.value)


def test_a_release_is_a_series_of_its_lake():
    lakes = {
        "r": _lake_options(
            outlets=[
                {"type": "specified", "rate": {"values": [-1.0, -2.0, -3.0]}},
                {"type": "specified", "rate": "-86400 m3/day"},
            ]
        )
    }
    grid = row_grid()
    abacus = {"r": {"stage": [8.0, 12.0], "volume": [100.0, 500.0], "sarea": [50.0, 100.0]}}
    (lake,) = lake_records(
        lakes,
        grid,
        row_column(grid),
        {"r": [1]},
        abacus,
        time=three_period_time(),
        folder=Path("."),
    )
    assert lake.forcings["release.0"].tolist() == [-1.0, -2.0, -3.0]
    assert lake.forcings["release.1"].tolist() == [-1.0, -1.0, -1.0]


def test_lake_forcings_units_and_steady_hold():
    # 2 m3/day = 2/86400 m3/s; 3 mm/day = 3e-3/86400 m/s. The managed inflow is zero on the
    # steady spin-up period, the rainfall is not managed.
    options = _lake_options(
        inflow={"value": 2.0, "unit": "m3/day"},
        rainfall="3 mm/day",
    )
    forcings = lake_forcings(options, "r", three_period_time(), Path("."))
    assert forcings["inflow"].tolist() == [0.0, 2.0 / 86400.0, 2.0 / 86400.0]
    assert forcings["rainfall"].tolist() == [3e-3 / 86400.0] * 3


def test_lake_forcings_refuse_a_negative_declared_value():
    with pytest.raises(ValidationError, match="must be >= 0"):
        _lake_options(inflow=-2.0)


def test_lake_forcings_refuse_a_negative_series_value():
    options = _lake_options()
    with pytest.raises(SolverError) as exc:
        lake_forcings(
            options,
            "r",
            three_period_time((False, False, False)),
            Path("."),
            series_values={"inflow": [-2.0, -2.0, -2.0]},
        )
    assert exc.value.code == "E405"
    assert "model.lakes.r.inflow is -2 in period 1" in str(exc.value)


def test_a_forcing_both_declared_and_loaded_is_refused():
    options = _lake_options(withdrawal=1.0)
    with pytest.raises(ConfigError, match="say the same thing") as exc:
        lake_forcings(
            options,
            "r",
            three_period_time(),
            Path("."),
            series_values={"withdrawal": [1.0, 1.0, 1.0]},
        )
    assert exc.value.code == "E101"


def test_spillway_seed():
    # 5 x 5 grid of 10 m cells, lake cell 12, discharge point at its centre (25, 25).
    # The foot cells of cell 12 are 7, 11, 13, 17 (all top 10 m); the seed is the one with
    # the lowest top, ties broken by the first in sorted order: cell 7.
    n = 5
    vertices = np.array([(i * 10.0, j * 10.0) for j in range(n + 1) for i in range(n + 1)])
    cells = np.array(
        [
            [r * (n + 1) + c, r * (n + 1) + c + 1, (r + 1) * (n + 1) + c + 1, (r + 1) * (n + 1) + c]
            for r in range(n)
            for c in range(n)
        ],
        dtype=np.int64,
    )
    grid = Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine="regular",
        shape=(n, n),
        crs=CRS,
    )
    top = np.full(n * n, 10.0)
    top[18] = 2.0
    top[8] = 3.0
    column = Column(
        ground=top,
        top=top,
        botm=np.stack([top - 5.0, top - 10.0]),
        idomain=np.ones((2, n * n), dtype=np.int32),
    )
    lakes = {
        "r": _lake_options(
            outlets=[{"type": "specified", "rate": 0.1, "mover": {"downstream_reach": True}}]
        )
    }
    seeds = spillway_seeds(grid, column, {"r": [12]}, lakes, None, (25.0, 25.0))
    assert seeds == {"r": 7}


def test_lake_records_end_to_end():
    # One lake on the row grid: the record carries its cells, its connection rows, the
    # abacus table and the resolved forcings.
    grid = row_grid()
    column = row_column(grid)
    lakes = {"r": _lake_options(inflow=1.0)}
    abacus = {"r": {"stage": [8.0, 12.0], "volume": [100.0, 500.0], "sarea": [50.0, 100.0]}}
    records = lake_records(
        lakes,
        grid,
        column,
        {"r": [1]},
        abacus,
        time=three_period_time(),
        folder=Path("."),
    )
    (lake,) = records
    assert lake.id == "r"
    assert lake.cells.tolist() == [1]
    assert lake.conn_layer.size == 3
    assert lake.table_stage.tolist() == [8.0, 12.0]
    assert lake.start_stage == 10.0
    assert lake.forcings["inflow"].tolist() == [0.0, 1.0, 1.0]
    assert lake.outlets == ()


def test_exposed_band_runoff_reaches_the_record_or_is_refused():
    grid = row_grid()
    bed = LakeBed(
        bed_by_cell={1: 9.0},
        area_by_cell={1: 100.0},
        occupied_layers=1,
        occupied_by_cell={},
        moving_shore=True,
        abacus_stage=None,
        abacus_sarea=None,
        diagnostics={},
    )
    carve = {"dynamic_area": True, "exposed_band_runoff": True}
    build = partial(
        lake_records,
        {"r": _lake_options(bed=carve)},
        grid,
        row_column(grid),
        {"r": [1]},
        {"r": {"stage": [8.0, 12.0], "volume": [100.0, 500.0], "sarea": [50.0, 100.0]}},
        time=three_period_time(),
        folder=Path("."),
        beds={"r": bed},
    )
    rate = np.array([1e-8, 2e-8, 3e-8])
    assert build(runoff_rate=rate)[0].band_runoff_rate.tolist() == rate.tolist()
    with pytest.raises(ConfigError) as err:
        build()
    assert err.value.code == "E101"


def test_the_catchment_rate_is_the_period_mean_in_m_s():
    time = three_period_time()
    days = np.arange(time.start, time.ends[-1], np.timedelta64(1, "D"))
    mm_day = np.arange(1.0, days.size + 1.0)
    edges = np.concatenate(([time.start], time.ends))
    want = [mm_day[(days >= a) & (days < b)].mean() / 86400e3 for a, b in zip(edges, edges[1:])]
    record = Record(stamps=days, values=mm_day, unit="mm/day", source="test")
    pixels = np.repeat(mm_day[:, None, None], 2, axis=2)
    soil = Gridded(days, np.array([0.0, 1.0]), np.array([0.0]), pixels, CRS)
    for source in (Loaded("runoff", records=(record,)), soil):
        rate = catchment_rate(time, source, "runoff", "refuse")
        np.testing.assert_allclose(rate, want, rtol=1e-12)
    assert catchment_rate(time, None, "runoff", "refuse") is None


@pytest.mark.parametrize(
    ("outlets", "said"),
    [
        ({"a": _weir(to="b"), "b": _weir(crest="9 m", to="c"), "c": _weir(to="a")}, "a, b, c"),
        ({"a": _weir(to="b"), "b": _weir(mover={"lake": "a"})}, "a, b"),
        ({"a": _weir(to="b"), "b": {"type": "specified", "rate": -0.1, "to": "a"}}, None),
        ({"a": _weir(to="b"), "b": _weir(to="c"), "c": _weir()}, None),
    ],
    ids=["three", "by_a_mover", "chosen_transfer", "chain"],
)
def test_outlets_that_send_the_water_round_are_said(outlets, said, recwarn):
    lake_outlets({name: _lake_options(outlets=[outlet]) for name, outlet in outlets.items()})
    assert len(recwarn) == (said is not None)
    assert said is None or f"outlets of {said} send" in str(recwarn[0].message)


def _said_of_the_record(recwarn, stage, steady=(False, False, False), **lake) -> str:
    """What the record of the lake of the row says, its cell being 5 m deep under 10 m."""
    grid = row_grid()
    abacus = {"r": {"stage": stage, "volume": [0.0, 100.0], "sarea": [50.0, 100.0]}}
    lakes = {"r": _lake_options(**lake)}
    time = three_period_time(steady)
    lake_records(lakes, grid, row_column(grid), {"r": [1]}, abacus, time=time, folder=Path("."))
    return " ".join(str(w.message) for w in recwarn)


@pytest.mark.parametrize(
    ("stage", "said"),
    [
        ([0.0, 10.0], "50 % of its volume is under the mesh"),
        ([8.0, 12.0], "under the bottom of its abacus"),
        ([5.0, 12.0], ""),
    ],
)
def test_an_abacus_that_does_not_reach_the_bed_is_said(stage, said, recwarn):
    text = _said_of_the_record(recwarn, stage)
    assert said in text if said else not text


@pytest.mark.parametrize(
    ("steady", "lake", "said"),
    [
        ((True, False, False), {}, True),
        ((True, False, False), {"steady_stage_hold": True}, False),
        ((True, False, False), {"steady_stage_hold": False}, False),
        ((False, False, False), {}, False),
        ((True, True, True), {}, False),
    ],
)
def test_an_initial_stage_the_first_period_replaces_is_said(steady, lake, said, recwarn):
    assert ("initial_stage" in _said_of_the_record(recwarn, [5.0, 12.0], steady, **lake)) is said
