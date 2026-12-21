"""The lake records of the model (connections, table, outlets, forcings, spillway seeds), against HydroModPy 2."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

# --- the Lake records: connections, table, outlets, forcings, spillway seeds -----
from pydantic import ValidationError

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.grid import Grid
from hydromodpy.model.column import Column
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

V2 = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/work/L03/shared/v2"
)
RAW_ISLAND = Path("/home/bb/.cache/hmp-cible-oracle/runs/projects/lake_island/projects/case")
RAW_E2E = Path(
    "/home/bb/.cache/hmp-cible-oracle/runs/projects/lake_e2e/basetemp/"
    "test_lake_project_e2e_builds_l0/lake_run"
)
REF_DATA = Path("/home/bb/.cache/hmp-frozen/74654eb1d/tests/data/sfr_cheze")
CRS = "EPSG:2154"


def row_grid() -> Grid:
    """One row of three 10 m x 10 m cells: cell 1 is the lake."""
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


# (point, seg_a, seg_b, distance) -- v2 point_to_segment_distance.
SEGMENT_DISTANCES = [
    ((3.0, 4.0), (0.0, 0.0), (10.0, 0.0), 4.0),
    ((1.0, 1.0), (0.0, 0.0), (2.0, 2.0), 0.0),
    ((5.0, 5.0), (5.0, 5.0), (5.0, 5.0), 0.0),
]


@pytest.mark.parametrize(("point", "a", "b", "expected"), SEGMENT_DISTANCES)
def test_point_to_segment_distance(point, a, b, expected):
    assert point_to_segment_distance(np.array(point), np.array(a), np.array(b)) == expected


def test_lake_connections_of_one_cell():
    grid = row_grid()
    column = row_column(grid)
    arrays = lake_connections(
        grid, column, lake_index=0, lake_id="r", cells=[1], bedleak=1e-6, occupied_layers=1
    )
    layer, cell, kind, bedleak, belev, telev, connlen, connwidth = arrays
    # one VERTICAL row to layer 1 of the lake column, then one HORIZONTAL row per
    # active neighbour on layer 0 (layer 1 is pinched out of the band); the faces
    # come in the vertex order of the cell, so the eastern neighbour first
    assert layer.tolist() == [1, 0, 0]
    assert cell.tolist() == [1, 2, 0]
    assert kind.tolist() == ["VERTICAL", "HORIZONTAL", "HORIZONTAL"]
    assert bedleak.tolist() == [1e-6] * 3
    assert belev.tolist() == [0.0, 5.0, 5.0]
    assert telev.tolist() == [0.0, 10.0, 10.0]
    assert connlen.tolist() == [0.0, 5.0, 5.0]
    assert connwidth.tolist() == [0.0, 10.0, 10.0]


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
    assert "no aquifer connection" in str(exc.value)


# (abacus columns, expected (stage, volume, sarea) rows) -- v2 build_lake_table.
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


# (abacus, message start) -- v2 build_lake_table refusals.
TABLE_REFUSALS = [
    ({"stage": [1.0], "volume": [0.0], "sarea": [0.0]}, "needs at least two rows"),
    (
        {"stage": [1.0, 2.0], "volume": [5.0, 5.0], "sarea": [1.0, 2.0]},
        "volume must strictly increase",
    ),
    (
        {"stage": [1.0, 2.0], "volume": [5.0, 6.0], "sarea": [2.0, 1.0]},
        "surface area must not decrease",
    ),
    (
        {"stage": [1.0, 1.0], "volume": [0.0, 1.0], "sarea": [0.0, 1.0]},
        "stage must be strictly increasing",
    ),
    (
        {"stage": [1.0, 2.0], "volume": [-1.0, 6.0], "sarea": [2.0, 1.0]},
        "volume and sarea must be >= 0",
    ),
]


@pytest.mark.parametrize(("abacus", "message"), TABLE_REFUSALS)
def test_lake_table_refusals(abacus, message):
    with pytest.raises(ConfigError) as exc:
        lake_table("r", abacus)
    assert exc.value.code == "E101"
    assert message in str(exc.value)


def _lake_options(**kw) -> LakeOptions:
    base = {"enabled": True, "bedleak": 1e-6, "initial_stage": "10 m"}
    base.update(kw)
    return LakeOptions.model_validate(base)


def test_lake_outlets_rows():
    # v2 build_lake_outlets on lakes a (WEIR to the outside) and b (MANNING into a).
    lakes = {
        "a": _lake_options(
            outlets=[{"kind": "WEIR", "invert": "10 m", "width": "2 m", "lakeout": 0}]
        ),
        "b": _lake_options(
            outlets=[
                {
                    "kind": "MANNING",
                    "invert": "5 m",
                    "width": "1 m",
                    "rough": 0.03,
                    "slope": 0.001,
                    "lakeout": 1,
                }
            ]
        ),
    }
    outlets = lake_outlets(lakes)
    assert [
        (o.index, o.lake, o.receiver, o.kind, o.invert, o.width, o.rough, o.slope) for o in outlets
    ] == [
        (0, 0, -1, "WEIR", 10.0, 2.0, 0.0, 0.0),
        (1, 1, 0, "MANNING", 5.0, 1.0, 0.03, 0.001),
    ]


# (outlets of one lake, message start) -- v2 build_lake_outlets refusals.
OUTLET_REFUSALS = [
    (
        [{"kind": "WEIR", "invert": "10 m", "width": "2 m", "lakeout": 1}],
        "routes the lake to itself",
    ),
    (
        [{"kind": "WEIR", "invert": "10 m", "width": "2 m", "lakeout": 5}],
        "no matching downstream lake",
    ),
]


@pytest.mark.parametrize(("outlets", "message"), OUTLET_REFUSALS)
def test_lake_outlet_refusals(outlets, message):
    with pytest.raises(ConfigError) as exc:
        lake_outlets({"a": _lake_options(outlets=outlets)})
    assert exc.value.code == "E101"
    assert message in str(exc.value)


def test_reciprocal_weir_refusal():
    lakes = {
        "a": _lake_options(
            outlets=[{"kind": "WEIR", "invert": "10 m", "width": "2 m", "lakeout": 2}]
        ),
        "b": _lake_options(
            outlets=[{"kind": "WEIR", "invert": "10 m", "width": "3 m", "lakeout": 1}]
        ),
    }
    with pytest.raises(ConfigError) as exc:
        lake_outlets(lakes)
    assert exc.value.code == "E101"
    assert str(exc.value).startswith("HMPY.E101: Reciprocal WEIR outlets with the same crest")


def test_lake_forcings_units_and_steady_hold():
    # v2 forcing_to_si: 2 m3/day = 2.3148148148148147e-05 m3/s, 3 mm/day = 3.472222222222222e-08 m/s.
    options = _lake_options(
        inflow={"kind": "constant", "value": 2.0, "units": "m3/day"},
        rainfall={"kind": "constant", "value": 3.0, "units": "mm/day"},
    )
    forcings = lake_forcings(options, "r", three_period_time(), Path("."))
    assert forcings["inflow"][1:].tolist() == [2.3148148148148147e-05] * 2
    assert forcings["rainfall"].tolist() == [3.472222222222222e-08] * 3
    # the managed inflow is zero on the steady period, the rainfall is not
    assert forcings["inflow"].tolist() == [0.0, 2.3148148148148147e-05, 2.3148148148148147e-05]
    assert forcings["rainfall"].tolist() == [3.472222222222222e-08] * 3


def test_lake_forcings_refuse_a_negative_declared_value():
    # refused already at validation time (v2 lake_forcing_sign_refusal)
    with pytest.raises(ValidationError, match="Lake inflow = -2 is negative"):
        _lake_options(inflow={"kind": "constant", "value": -2.0, "units": "m3/s"})


def test_lake_forcings_refuse_a_negative_series_value():
    # a negative value coming from a loaded series is refused at build time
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
    assert "Lake inflow = -2" in str(exc.value) and "period 1" in str(exc.value)


def test_spillway_seed():
    # v2 resolve_spillway_seed_cells on a 5 x 5 grid with a sorted adjacency (trap 6),
    # lake cell 12, outlet at its centre: all four foot cells tie at top 10, the
    # first in sorted order wins, the seed is cell 7.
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
            outlets=[{"kind": "SPECIFIED", "rate": 0.1, "mover": {"to_downstream_reach": True}}]
        )
    }
    seeds = spillway_seeds(grid, column, {"r": [12]}, lakes, None, (25.0, 25.0))
    assert seeds == {"r": 7}


ORACLE_ROOT = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle/cases"
)

ORACLE_CASES = [
    (
        "lake_island",
        "a6_lake_and_wall",
        "lake_island__a6_lake_and_wall.npz",
        RAW_ISLAND,
        RAW_ISLAND / "inputs/lake_polygon.geojson",
        RAW_ISLAND / "inputs/lake_abacus.csv",
    ),
    (
        "lake_e2e",
        "lake_e2e",
        "lake_e2e__lake_e2e.npz",
        RAW_E2E,
        RAW_E2E / "data/lake_geometry/lac0.gpkg",
        RAW_E2E / "data/lake_abacus/lac0.csv",
    ),
    (
        "cheze_valley",
        "cheze_valley",
        "cheze_valley__cheze_valley.npz",
        RAW_ISLAND,
        REF_DATA / "lake_geometry.gpkg",
        REF_DATA / "lake_abacus.csv",
    ),
]


@pytest.mark.skipif(
    not (ORACLE_ROOT / "projects/lake_island/a6_lake_and_wall/inputs.npz").exists()
    or not (V2 / "lake_island__a6_lake_and_wall.npz").exists(),
    reason="oracle snapshots missing",
)
@pytest.mark.parametrize(("case", "run", "dump", "folder", "polygon", "abacus"), ORACLE_CASES)
def test_lake_records_against_the_oracle(case, run, dump, folder, polygon, abacus):
    import sys

    sys.path.insert(
        0,
        "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/work/L03/shared",
    )
    import geopandas as gpd
    import pandas as pd
    from oracle_case import config, grid_of, inputs, snapshot

    from hydromodpy.model.lake_cells import (
        apply_lake_mask,
        lake_cells_of_lakes,
        resolve_occupied_layers,
    )
    from hydromodpy.model.lake_wall import mesh_lines, sealed_pairs
    from hydromodpy.time import TimeOptions, axis_of

    snap = snapshot(f"projects/{case}/{run}")
    oracle = inputs(snap)
    cfg = config(snap)
    grid = grid_of(snap)
    z = np.load(V2 / dump)
    column = Column(
        ground=z["ground"], top=z["top_raw"], botm=z["botm_raw"], idomain=z["idomain_raw"]
    )
    table = cfg["flow"]["sinks_sources"]["lakes"]
    lakes = {lid: LakeOptions.model_validate(v) for lid, v in table.items()}
    frame = gpd.read_file(polygon)
    if "lake_id" in frame.columns:
        polygons = {str(k): g.union_all() for k, g in frame.groupby("lake_id")}
    else:
        polygons = {next(iter(lakes)): frame.union_all()}
    lines = mesh_lines(lakes, polygons, folder)
    cells_by_lake, _ = lake_cells_of_lakes(
        grid, column, lines.polygons, wall_lines={k: w.line for k, w in lines.walls.items()}
    )
    column2 = apply_lake_mask(
        column, cells_by_lake, occupied_layers_by_lake=resolve_occupied_layers(lakes)
    )
    sealed = {
        k: sealed_pairs(grid, w.line, cells_by_lake[k], w.trace) for k, w in lines.walls.items()
    }
    t = cfg["simulation"].get("time")
    time = axis_of(
        TimeOptions.model_validate(t) if t else None,
        steady=cfg["flow"]["flow_regime"] == "steady",
        first_period_steady=cfg["flow"].get("first_period_steady", True),
    )
    ab_frame = pd.read_csv(abacus)
    if "lake_id" not in ab_frame.columns:
        ab_frame.insert(0, "lake_id", next(iter(lakes)))
    ab = {
        str(k): {c: [float(v) for v in g[c]] for c in ("stage", "volume", "sarea")}
        for k, g in ab_frame.groupby("lake_id")
    }
    records = lake_records(
        lakes, grid, column2, cells_by_lake, ab, time=time, folder=folder, sealed_faces=sealed
    )
    pre = "mf6/gwf6/lak/connectiondata/"
    ifno, iconn, cellid = [], [], []
    for i, lake in enumerate(records):
        ifno += [i] * lake.conn_layer.size
        iconn += list(range(lake.conn_layer.size))
        cellid += [[lay, c] for lay, c in zip(lake.conn_layer, lake.conn_cell)]
    assert np.array_equal(np.asarray(ifno, dtype=np.int64), oracle[pre + "ifno"])
    assert np.array_equal(np.asarray(iconn, dtype=np.int64), oracle[pre + "iconn"])
    assert np.array_equal(np.asarray(cellid, dtype=float), oracle[pre + "cellid"])
    for key, mine in [
        ("bedleak", np.concatenate([lake.conn_bedleak for lake in records])),
        ("belev", np.concatenate([lake.conn_belev for lake in records])),
        ("telev", np.concatenate([lake.conn_telev for lake in records])),
        ("connlen", np.concatenate([lake.conn_len for lake in records])),
        ("connwidth", np.concatenate([lake.conn_width for lake in records])),
    ]:
        ref = oracle[pre + key]
        assert np.allclose(mine, ref, rtol=1e-12, atol=1e-14), key
    pre = "mf6/gwf6/lak/packagedata/"
    assert np.array_equal(np.asarray([lake.start_stage for lake in records]), oracle[pre + "strt"])
    assert np.array_equal(
        np.asarray([lake.conn_layer.size for lake in records], dtype=np.int64),
        oracle[pre + "nlakeconn"],
    )
    pre = "mf6/gwf6/lak_laktab/table/"
    assert np.array_equal(
        np.concatenate([lake.table_stage for lake in records]), oracle[pre + "stage"]
    )
    assert np.array_equal(
        np.concatenate([lake.table_volume for lake in records]), oracle[pre + "volume"]
    )
    assert np.array_equal(
        np.concatenate([lake.table_sarea for lake in records]), oracle[pre + "sarea"]
    )
    if "mf6/gwf6/lak/outlets/outletno" in oracle:
        pre = "mf6/gwf6/lak/outlets/"
        outlets = [o for lake in records for o in lake.outlets]
        assert np.array_equal(
            np.asarray([o.index for o in outlets], dtype=np.int64), oracle[pre + "outletno"]
        )
        assert np.array_equal(
            np.asarray([o.lake for o in outlets], dtype=np.int64), oracle[pre + "lakein"]
        )
        assert np.array_equal(
            np.asarray([o.receiver for o in outlets], dtype=np.int64), oracle[pre + "lakeout"]
        )
        for key, field in [
            ("invert", "invert"),
            ("width", "width"),
            ("rough", "rough"),
            ("slope", "slope"),
        ]:
            assert np.array_equal(
                np.asarray([getattr(o, field) for o in outlets]), oracle[pre + key]
            )
