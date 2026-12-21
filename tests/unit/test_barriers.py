"""Flow barriers, [flow.sinks_sources.flow_barriers]: options, trace, rows and oracle runs.

Expected rows come from the v2 (`build_flow_barrier_hfb` of the frozen tree, run once on
the same n x n unit-quad grids) and from the oracle snapshots of the v2.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import numpy as np
import pytest
from pydantic import ValidationError
from shapely.geometry import LineString

from hydromodpy.errors import ConfigError
from hydromodpy.grid import Grid
from hydromodpy.model.barriers import (
    TRAITS,
    BarrierOptions,
    barrier_line,
    barrier_rows,
)
from hydromodpy.model.column import Column

ORACLE = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle/cases"
)
HELPERS = (
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/work/L03/shared"
)
RAW = Path("/home/bb/.cache/hmp-cible-oracle/runs")

# A near-vertical trace across a 2x2 grid of unit quads (c0=(0,0), c1=(1,0), c2=(0,1),
# c3=(1,1)): it bars the faces (0, 1) and (2, 3).
CUT = [[1.01, -0.5], [1.01, 2.5]]


def unit_grid(n: int) -> Grid:
    """An n x n grid of unit quads, cell j*n+i at (i, j), as the v2 test grid builds it."""
    verts = np.array([[i, j] for j in range(n + 1) for i in range(n + 1)], dtype=float)

    def v(i: int, j: int) -> int:
        return j * (n + 1) + i

    cells = np.array(
        [[v(i, j), v(i + 1, j), v(i + 1, j + 1), v(i, j + 1)] for j in range(n) for i in range(n)],
        dtype=np.int64,
    )
    centres = np.array([[i + 0.5, j + 0.5] for j in range(n) for i in range(n)])
    return Grid(vertices=verts, cells=cells, centres=centres, engine="regular", shape=(n, n))


def column_of(
    n: int, botm0: np.ndarray | None = None, inactive: np.ndarray | None = None
) -> Column:
    """Two layers, top 10 m, layer 0 bottom 5 m (or `botm0`), layer 1 bottom 0 m."""
    nc = n * n
    b0 = np.full(nc, 5.0) if botm0 is None else botm0
    mask = np.zeros((2, nc), dtype=bool) if inactive is None else inactive
    return Column(
        ground=np.full(nc, 10.0),
        top=np.full(nc, 10.0),
        botm=np.array([b0, np.zeros(nc)]),
        idomain=np.where(mask, 0, 1).astype(np.int32),
    )


def options(**kw) -> BarrierOptions:
    base = {"enabled": True, "line": CUT, "depths": [7.0], "hydchr": 1e-9}
    base.update(kw)
    if "base_elevation" in kw and "depths" not in kw:
        del base["depths"]
    return BarrierOptions.model_validate(base)


def rows_of(grid: Grid, column: Column, opts: BarrierOptions, line=None, name="b"):
    return barrier_rows([(name, line or LineString(CUT), opts)], grid, column)[0]


# (grid n, botm0, inactive, options kwargs, expected rows [(layer, cell_a, cell_b, hydchr)])
# Expected rows are the ones build_flow_barrier_hfb of the v2 returns on the same grid.
SYNTHETIC = [
    (2, None, None, {"depths": [3.0], "crest_elevation": 4.0}, [(1, 0, 1, 1e-9), (1, 2, 3, 1e-9)]),
    (
        2,
        None,
        None,
        {"base_elevation": 1.0},
        [(0, 0, 1, 1e-9), (1, 0, 1, 1e-9), (0, 2, 3, 1e-9), (1, 2, 3, 1e-9)],
    ),
    (
        2,
        None,
        None,
        {"base_elevation": 2.0},
        [(0, 0, 1, 1e-9), (1, 0, 1, 1e-9), (0, 2, 3, 1e-9), (1, 2, 3, 1e-9)],
    ),
    (
        2,
        np.array([5.0, 3.0, 5.0, 3.0]),
        None,
        {"crest_elevation": 4.5, "depths": [1.0]},
        [(0, 0, 1, 1e-9), (1, 0, 1, 1e-9), (0, 2, 3, 1e-9), (1, 2, 3, 1e-9)],
    ),
    (
        2,
        None,
        None,
        {"base_elevation": 12.0, "crest_elevation": 15.0},
        [(0, 0, 1, 1e-9), (0, 2, 3, 1e-9)],
    ),
    (
        2,
        None,
        None,
        {"base_elevation": -5.0, "crest_elevation": -1.0},
        [(1, 0, 1, 1e-9), (1, 2, 3, 1e-9)],
    ),
    (
        2,
        None,
        np.array([[True] * 4, [False] * 4]),
        {"base_elevation": 12.0, "crest_elevation": 15.0},
        [(1, 0, 1, 1e-9), (1, 2, 3, 1e-9)],
    ),
    (2, None, np.ones((2, 4), dtype=bool), {"base_elevation": 12.0, "crest_elevation": 15.0}, []),
    (2, None, None, {"depths": [4.0, 7.0]}, [(0, 0, 1, 1e-9), (0, 2, 3, 1e-9), (1, 2, 3, 1e-9)]),
    (
        2,
        None,
        None,
        {"depths": [7.0], "hydchr": None, "k": 2e-4, "k_unit": "m/day", "thickness": 1.0},
        [
            (0, 0, 1, 2.3148148148148148e-09),
            (1, 0, 1, 2.3148148148148148e-09),
            (0, 2, 3, 2.3148148148148148e-09),
            (1, 2, 3, 2.3148148148148148e-09),
        ],
    ),
]


@pytest.mark.parametrize(("n", "botm0", "inactive", "kw", "expected"), SYNTHETIC)
def test_rows_equal_the_v2(n, botm0, inactive, kw, expected):
    bar = rows_of(unit_grid(n), column_of(n, botm0, inactive), options(**kw))
    got = list(
        zip(bar.layer.tolist(), bar.cell_a.tolist(), bar.cell_b.tolist(), bar.hydchr.tolist())
    )
    assert got == expected


def test_trace_weight_on_a_diagonal():
    # A diagonal trace bars a staircase of faces longer than the trace itself.
    line = LineString([(0.0, 0.3), (6.0, 5.7)])
    bar = rows_of(unit_grid(6), column_of(6), options(depths=[2.0], hydchr=1e-6), line=line)
    pairs = list(zip(bar.cell_a.tolist(), bar.cell_b.tolist()))
    assert pairs == [
        (0, 6),
        (6, 7),
        (7, 13),
        (13, 14),
        (14, 20),
        (15, 21),
        (21, 22),
        (22, 28),
        (28, 29),
        (29, 35),
    ]
    # v2: trace 8.072174428244226 m, chain 10 m, weight 0.8072174428244226.
    np.testing.assert_array_equal(bar.hydchr, np.full(10, 8.072174428244226e-07))
    np.testing.assert_array_equal(bar.layer, np.zeros(10, dtype=int))


def test_disabled_barrier_builds_nothing():
    assert (
        barrier_rows([("b", LineString(CUT), options(enabled=False))], unit_grid(2), column_of(2))
        == ()
    )


def test_effective_hydchr_units():
    assert (
        options(hydchr=1.0, hydchr_unit="1/day", depths=[7.0]).effective_hydchr() == 1.0 / 86400.0
    )
    assert options(hydchr=None, k=1e-12, thickness=1.0, depths=[7.0]).effective_hydchr() == 1e-12
    opts = options(
        hydchr=None, k=2e-4, k_unit="m/day", thickness=100.0, thickness_unit="cm", depths=[7.0]
    )
    assert opts.effective_hydchr() == 2e-4 / 86400.0 / 1.0


REFUSALS = [
    ({"line": [[1.0, 2.0]]}, "flow barrier line needs at least two vertices."),
    ({"depths": [0.0]}, "flow barrier depths must be positive (metres below the top)."),
    ({"depths": [1.0], "base_elevation": 41.0}, "needs exactly one vertical extent"),
    ({"depths": None}, "needs exactly one vertical extent"),
    ({"line": CUT, "line_path": "w.gpkg"}, "needs exactly one geometry source"),
    ({"auto": True, "line": CUT}, "auto derives the trace; do not also set line or line_path"),
    ({"hydchr": 1e-9, "k": 1e-12}, "resistance is over-specified"),
    ({"hydchr": None, "k": 1e-12}, "needs a resistance source"),
    ({"hydchr_unit": "m"}, "accepted for inverse_time"),
    ({"k_unit": "m"}, "accepted for velocity"),
    ({"thickness_unit": "1/s"}, "accepted for length"),
    ({"unknown_key": 1}, "extra_forbidden"),
]


@pytest.mark.parametrize(("kw", "message"), REFUSALS)
def test_options_refusals(kw, message):
    with pytest.raises(ValidationError, match=re.escape(message)):
        options(**kw)


def test_no_interior_face_is_refused():
    line = LineString([(50.0, 50.0), (60.0, 60.0)])
    with pytest.raises(ConfigError, match="crosses no interior mesh face") as err:
        barrier_rows([("b", line, options())], unit_grid(2), column_of(2))
    assert err.value.code == "E101"


def test_wrong_depths_count_is_refused():
    with pytest.raises(ConfigError, match=r"depths must have 1 value or one per line vertex \(2\)"):
        barrier_rows(
            [("b", LineString(CUT), options(depths=[1.0, 2.0, 3.0]))], unit_grid(2), column_of(2)
        )


def test_barrier_line_inline():
    assert barrier_line(options(), Path("/nowhere")).coords[:] == [(1.01, -0.5), (1.01, 2.5)]


def test_barrier_line_reads_a_csv(scratch):
    (scratch / "wall.csv").write_text("x,y\n1.01,-0.5\n1.01,2.5\n")
    line = barrier_line(options(line=None, line_path="wall.csv"), scratch)
    assert line.coords[:] == [(1.01, -0.5), (1.01, 2.5)]


def test_barrier_line_without_a_source_is_refused():
    with pytest.raises(ValueError, match="has neither auto, line, nor line_path"):
        barrier_line(options(auto=True, line=None, line_path=None), Path("/nowhere"))


def test_flow_barriers_trait():
    fn = TRAITS["flow_barriers"][1]
    assert fn({"a": options()}) is True
    assert fn({"a": options(enabled=False)}) is False
    assert fn({}) is False


# Oracle runs of the v2: the HFB rows it wrote for the general barriers.


def _oracle_case(case_run: str, case: str):
    sys.path.insert(0, HELPERS)
    from oracle_case import config, grid_of, inputs, raw_run, snapshot

    snap = snapshot(case_run)
    arrays = inputs(snap)
    grid = grid_of(snap)
    column = Column(
        ground=arrays["mf6/gwf6/disv/top"],
        top=arrays["mf6/gwf6/disv/top"],
        botm=arrays["mf6/gwf6/disv/botm"],
        idomain=arrays["mf6/gwf6/disv/idomain"],
    )
    bars = config(snap)["flow"]["sinks_sources"]["flow_barriers"]
    folder = raw_run(case) / "projects" / "case"
    entries = []
    for bid, raw in bars.items():
        opts = BarrierOptions.model_validate(raw)
        entries.append(
            (bid, barrier_line(opts, folder, where=f"flow.sinks_sources.flow_barriers.{bid}"), opts)
        )
    return grid, column, entries, arrays


def _rows_of(barriers):
    return [
        (int(lay), int(a), int(b), float(h))
        for bar in barriers
        for lay, a, b, h in zip(bar.layer, bar.cell_a, bar.cell_b, bar.hydchr)
    ]


@pytest.mark.skipif(
    not (ORACLE / "projects/cheze_valley/cheze_valley/inputs.npz").exists()
    or not Path(HELPERS).exists(),
    reason="oracle snapshot or helpers missing",
)
def test_cheze_valley_hfb_rows():
    grid, column, entries, arrays = _oracle_case(
        "projects/cheze_valley/cheze_valley", "cheze_valley"
    )
    got = _rows_of(barrier_rows(entries, grid, column))
    c1 = arrays["mf6/gwf6/hfb/stress_period_data/0/cellid1"]
    c2 = arrays["mf6/gwf6/hfb/stress_period_data/0/cellid2"]
    hyd = arrays["mf6/gwf6/hfb/stress_period_data/0/hydchr"]
    expected = [(int(a[0]), int(a[1]), int(b[1]), float(h)) for a, b, h in zip(c1, c2, hyd)]
    assert got == expected


@pytest.mark.skipif(
    not (ORACLE / "projects/lake_island/a6_lake_and_wall/inputs.npz").exists()
    or not Path(HELPERS).exists(),
    reason="oracle snapshot or helpers missing",
)
def test_lake_island_barrier_rows():
    grid, column, entries, arrays = _oracle_case(
        "projects/lake_island/a6_lake_and_wall", "lake_island"
    )
    barriers = barrier_rows(entries, grid, column)
    got = _rows_of(barriers)
    c1 = arrays["mf6/gwf6/hfb/stress_period_data/0/cellid1"]
    c2 = arrays["mf6/gwf6/hfb/stress_period_data/0/cellid2"]
    hyd = arrays["mf6/gwf6/hfb/stress_period_data/0/hydchr"]
    oracle = [(int(a[1]), int(b[1])) for a, b in zip(c1, c2)]
    mine = {(a, b) for _lay, a, b, _h in got}
    # The lake cutoff wall (another concept) comes first in the oracle rows.
    split = len(oracle) - len([p for p in oracle if p in mine])
    assert all(p not in mine for p in oracle[:split])
    expected = [
        (int(a[0]), int(a[1]), int(b[1]), float(h))
        for a, b, h in zip(c1[split:], c2[split:], hyd[split:])
    ]
    assert got == expected
