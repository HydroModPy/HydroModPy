"""The cutoff wall: snapping on the shore, its barrier rows, the seal check, mesh lines.

Expected values of the kernel rows were computed once with the v2 python
(`v2_refs.py` of the aLake2 scratch); the oracle rows compare against the v2
snapshots of lake_island and cheze_valley.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from shapely.geometry import LineString, Polygon, box

from hydromodpy.errors import ConfigError
from hydromodpy.grid import Grid
from hydromodpy.model.column import Column
from hydromodpy.model.lake_wall import (
    auto_dam_axis,
    check_wall_seal,
    cutoff_wall_faces,
    mesh_lines,
    resolve_wall,
    sealed_pairs,
    snap_wall_to_shore,
    wall_rows,
)
from hydromodpy.model.lakes import CutoffWallOptions, LakeOptions

ORACLE = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle/cases"
)
V2 = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/work/L03/shared/v2"
)
RAW_ISLAND = Path("/home/bb/.cache/hmp-cible-oracle/runs/projects/lake_island/projects/case")
REF = Path("/home/bb/.cache/hmp-frozen/74654eb1d")
CRS = "EPSG:2154"


def quads(nrow: int = 2, ncol: int = 3, dx: float = 10.0, dy: float = 20.0) -> Grid:
    """A regular quad grid, cell (r, c) = r * ncol + c."""
    nodes = [(i * dx, (nrow - j) * dy) for j in range(nrow + 1) for i in range(ncol + 1)]
    cells = []
    for r in range(nrow):
        for c in range(ncol):
            nw = r * (ncol + 1) + c
            cells.append([nw, nw + 1, nw + ncol + 2, nw + ncol + 1])
    vertices, cells = np.array(nodes, dtype=float), np.array(cells, dtype=np.int64)
    return Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine="regular",
        shape=(nrow, ncol),
        crs=CRS,
    )


def column_of(grid: Grid, nlay: int = 2, top: float = 5.0) -> Column:
    n = grid.n_cells
    return Column(
        ground=np.full(n, top),
        top=np.full(n, top),
        botm=np.stack([np.full(n, top - 10.0), np.full(n, top - 20.0)])[:nlay],
        idomain=np.ones((nlay, n), dtype=np.int32),
    )


def wall_options(**kw) -> CutoffWallOptions:
    base = {"enabled": True, "depths": [2.0], "hydchr": 1e-12}
    base.update(kw)
    return CutoffWallOptions.model_validate(base)


# (polygon, trace, tolerance, expected line coords, shore length, gap, cut area) -- v2 snap_wall_to_shore.
SNAP = [
    (
        box(260, 260, 360, 300),
        LineString([(420, 300), (360, 300), (260, 300), (250, 300)]),
        50.0,
        [(420.0, 300.0), (360.0, 300.0), (260.0, 300.0), (250.0, 300.0)],
        100.0,
        0.0,
        0.0,
    ),
    (
        box(0, 0, 100, 100),
        LineString([(0, -100), (0, 100)]),
        50.0,
        [(0.0, 100.0), (0.0, 0.0), (0.0, -100.0)],
        100.0,
        0.0,
        0.0,
    ),
]


@pytest.mark.parametrize(("polygon", "trace", "tol", "line", "shore_len", "gap", "cut"), SNAP)
def test_snap_wall_to_shore(polygon, trace, tol, line, shore_len, gap, cut):
    wall = snap_wall_to_shore(polygon, trace, tol)
    assert [tuple(c) for c in wall.line.coords] == line
    assert wall.shore.length == shore_len
    assert wall.gap_m == gap
    assert wall.cut_area_m2 == cut


# (polygon, trace, tolerance, refusal message) -- v2 snap_wall_to_shore.
SNAP_REFUSALS = [
    (
        box(0, 0, 100, 100),
        LineString([(200, 0), (200, 50)]),
        50.0,
        "the trace stops 100.0 m from the lake shore, farther than snap_tolerance = 50 m",
    ),
    (
        box(0, 0, 100, 100),
        LineString([(50, 50), (60, 50)]),
        50.0,
        "the trace enters the lake without crossing it; extend it past both banks",
    ),
    (
        box(0, 0, 100, 100),
        LineString([(200, 200), (300, 200)]),
        50.0,
        "the trace stops 141.4 m from the lake shore, farther than snap_tolerance = 50 m",
    ),
]


@pytest.mark.parametrize(("polygon", "trace", "tol", "message"), SNAP_REFUSALS)
def test_snap_wall_to_shore_refusals(polygon, trace, tol, message):
    with pytest.raises(ValueError, match=message.replace("?", "\\?")):
        snap_wall_to_shore(polygon, trace, tol)


def test_resolve_wall_wraps_the_snap_error():
    options = wall_options(line=[[200.0, 0.0], [200.0, 50.0]])
    with pytest.raises(ConfigError) as exc:
        resolve_wall(
            options,
            Path("."),
            box(0, 0, 100, 100),
            None,
            where="flow.sinks_sources.lakes.r.cutoff_wall",
        )
    assert exc.value.code == "E101"
    assert str(exc.value).startswith(
        "HMPY.E101: flow.sinks_sources.lakes.r.cutoff_wall: the trace stops 100.0 m "
        "from the lake shore, farther than snap_tolerance = 50 m."
    )


def test_auto_dam_axis():
    # v2 auto_dam_axis on the unit square with the outlet south of it.
    axis = auto_dam_axis(box(0, 0, 100, 100), (50.0, -30.0))
    assert [tuple(c) for c in axis.coords] == [(-6.000000000000007, 0.0), (106.0, 0.0)]


def test_mesh_lines_cuts_the_polygon_and_snaps_the_wall():
    polygon = box(260, 260, 360, 300)
    trace = [(420.0, 300.0), (360.0, 300.0), (260.0, 300.0), (250.0, 300.0)]
    lakes = {
        "r": LakeOptions.model_validate(
            {
                "enabled": True,
                "bedleak": 1e-6,
                "initial_stage": "10 m",
                "cutoff_wall": {
                    "enabled": True,
                    "line": trace,
                    "depths": [2.0],
                    "k": 1e-12,
                    "thickness": 1.0,
                },
            }
        )
    }
    lines = mesh_lines(lakes, {"r": polygon}, Path("."))
    assert lines.lakes == (("r", lines.polygons["r"]),)
    assert lines.cutoff_walls == (("r", lines.walls["r"].line),)
    wall = lines.walls["r"]
    assert [tuple(c) for c in wall.line.coords] == trace
    assert wall.polygon.equals(Polygon([(360, 300), (360, 260), (260, 260), (260, 300)]))
    assert wall.trace.coords[0] == (420.0, 300.0)


def test_wall_faces_and_sealed_pairs_on_quads():
    grid = quads(2, 3, 10.0, 20.0)
    # the wall along x = 10 between cell 0 and cell 1, lake on its left (cells 0, 3).
    line = LineString([(10.0, -5.0), (10.0, 45.0)])
    faces = cutoff_wall_faces(grid, line, np.array([0, 3]))
    # ordered along the trace, which runs from y = -5 up: the lower face first
    assert [(f.cell_a, f.cell_b) for f in faces] == [(3, 4), (0, 1)]
    assert sealed_pairs(grid, line, np.array([0, 3])) == {(0, 1), (3, 4)}


def test_wall_rows_weight_and_band():
    grid = quads(2, 3, 10.0, 20.0)
    column = column_of(grid)
    line = LineString([(10.0, -5.0), (10.0, 45.0)])
    wall = resolve_wall(
        wall_options(line=[(10.0, -5.0), (10.0, 45.0)], hydchr=None, k=1e-12, thickness=1.0),
        Path("."),
        box(0, 0, 10, 40),
        None,
        where="flow.sinks_sources.lakes.r.cutoff_wall",
    )
    rows = wall_rows({"r": wall}, grid, column, {"r": [0, 3]})
    assert len(rows) == 1
    barrier = rows[0]
    assert barrier.name == "r"
    # the two faces of the line, lower first along the trace; the band [3, 5] cuts layer 0 only
    assert barrier.cell_a.tolist() == [3, 0]
    assert barrier.cell_b.tolist() == [4, 1]
    assert barrier.layer.tolist() == [0, 0]
    # hydchr = k / thickness * L_trace_in_domain / sum(face lengths) = 1e-12 * 40 / 40
    assert np.allclose(barrier.hydchr, 1e-12)


@pytest.mark.skipif(
    not (ORACLE / "projects/lake_island/a6_lake_and_wall/inputs.npz").exists()
    or not (RAW_ISLAND / "inputs/lake_polygon.geojson").exists(),
    reason="oracle or raw run missing",
)
def test_wall_rows_against_the_oracle():
    import sys

    sys.path.insert(
        0,
        "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/work/L03/shared",
    )
    import geopandas as gpd
    from oracle_case import grid_of, inputs, snapshot

    from hydromodpy.model.lake_cells import apply_lake_mask, lake_cells_of_lakes
    from hydromodpy.model.lakes import lake_records

    snap = snapshot("projects/lake_island/a6_lake_and_wall")
    oracle = inputs(snap)
    grid = grid_of(snap)
    z = np.load(V2 / "lake_island__a6_lake_and_wall.npz")
    column = Column(
        ground=z["ground"], top=z["top_raw"], botm=z["botm_raw"], idomain=z["idomain_raw"]
    )
    polygon = gpd.read_file(RAW_ISLAND / "inputs/lake_polygon.geojson").union_all()
    lakes = {
        "reservoir": LakeOptions.model_validate(
            {"enabled": True, "bedleak": 1e-6, "initial_stage": "10.0 m"}
        )
    }
    wall_cfg = {
        "enabled": True,
        "line_path": "inputs/cutoff_wall.csv",
        "depths": [2.0],
        "k": 1e-12,
        "thickness": 1.0,
    }
    lakes["reservoir"] = LakeOptions.model_validate(
        {
            "enabled": True,
            "bedleak": 1e-6,
            "initial_stage": "10.0 m",
            "cutoff_wall": wall_cfg,
        }
    )
    lines = mesh_lines(lakes, {"reservoir": polygon}, RAW_ISLAND)
    cells_by_lake, _ = lake_cells_of_lakes(
        grid, column, lines.polygons, wall_lines={k: w.line for k, w in lines.walls.items()}
    )
    column2 = apply_lake_mask(column, cells_by_lake)
    rows = wall_rows(lines.walls, grid, column2, cells_by_lake)
    cellid1 = np.concatenate([np.stack([b.layer, b.cell_a], axis=1) for b in rows]).astype(float)
    cellid2 = np.concatenate([np.stack([b.layer, b.cell_b], axis=1) for b in rows]).astype(float)
    hydchr = np.concatenate([b.hydchr for b in rows])
    # lake walls come first in the HFB rows: the first len(rows) rows of the oracle
    n = len(hydchr)
    assert np.array_equal(cellid1, oracle["mf6/gwf6/hfb/stress_period_data/0/cellid1"][:n])
    assert np.array_equal(cellid2, oracle["mf6/gwf6/hfb/stress_period_data/0/cellid2"][:n])
    assert np.array_equal(hydchr, oracle["mf6/gwf6/hfb/stress_period_data/0/hydchr"][:n])
    # the seal check passes on the oracle case
    time = None
    from hydromodpy.time import TimeAxis

    t0 = np.datetime64("2003-01-01T00:00:00", "s")
    time = TimeAxis(
        start=t0,
        ends=np.array(
            [
                t0 + np.timedelta64(31, "D"),
                t0 + np.timedelta64(59, "D"),
                t0 + np.timedelta64(90, "D"),
            ],
            dtype="datetime64[s]",
        ),
        steady=np.array([True, False, False]),
        nstp=np.ones(3, dtype=np.int64),
        tsmult=np.ones(3),
    )
    import pandas as pd

    abacus = pd.read_csv(RAW_ISLAND / "inputs/lake_abacus.csv")
    ab = {"reservoir": {c: [float(v) for v in abacus[c]] for c in ("stage", "volume", "sarea")}}
    sealed = {
        k: sealed_pairs(grid, w.line, cells_by_lake[k], w.trace) for k, w in lines.walls.items()
    }
    lakes_rec = lake_records(
        lakes, grid, column2, cells_by_lake, ab, time=time, folder=RAW_ISLAND, sealed_faces=sealed
    )
    check_wall_seal(grid, column2, cells_by_lake, lines.walls, lakes_rec, rows)
    # without the LAK-side seal the bank connections reach downstream cells: refused
    from hydromodpy.errors import SolverError

    unsealed = lake_records(
        lakes, grid, column2, cells_by_lake, ab, time=time, folder=RAW_ISLAND, sealed_faces=None
    )
    with pytest.raises(SolverError) as exc:
        check_wall_seal(grid, column2, cells_by_lake, lines.walls, unsealed, rows)
    assert exc.value.code == "E405"
    assert "cutoff wall leaves the lake open past the dam" in str(exc.value)
