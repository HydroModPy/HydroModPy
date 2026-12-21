"""Flow barriers of [flow.sinks_sources.flow_barriers]: trace, rows, hydchr.

On the n x n unit-quad grid (cell j*n+i at (i, j)) a near-vertical trace at x = 1.01 bars
the faces (0, 1) and (2, 3) per row of cells. The column has top 10 m, layer 0 bottom 5 m,
layer 1 bottom 0 m, so layer 0 spans (5, 10] and layer 1 spans (0, 5]. A layer is barred
when its interval cuts the barrier band [foot, crest]. The face hydchr is the wall hydchr
times L_trace / sum(face lengths).
"""

from __future__ import annotations

import re
from pathlib import Path

import numpy as np
import pytest
from hypothesis import given
from hypothesis import strategies as st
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

# A near-vertical trace across a 2x2 grid: it bars the faces (0, 1) and (2, 3).
CUT = [[1.01, -0.5], [1.01, 2.5]]


def unit_grid(n: int) -> Grid:
    """An n x n grid of unit quads, cell j*n+i at (i, j)."""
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


# (botm0, inactive, options kwargs, expected rows [(layer, cell_a, cell_b, hydchr)]).
# Layer 0 spans (5, 10], layer 1 spans (0, 5] on the default column.
SYNTHETIC = [
    # band [4 - 3, 4] = [1, 4]: cuts layer 1 (0, 5] only.
    (None, None, {"depths": [3.0], "crest_elevation": 4.0}, [(1, 0, 1, 1e-9), (1, 2, 3, 1e-9)]),
    # band [1, 10] (base 1, crest = cell top 10): cuts both layers.
    (
        None,
        None,
        {"base_elevation": 1.0},
        [(0, 0, 1, 1e-9), (1, 0, 1, 1e-9), (0, 2, 3, 1e-9), (1, 2, 3, 1e-9)],
    ),
    # band [2, 10]: cuts both layers (layer 1 interval (0, 5] meets [2, 10]).
    (
        None,
        None,
        {"base_elevation": 2.0},
        [(0, 0, 1, 1e-9), (1, 0, 1, 1e-9), (0, 2, 3, 1e-9), (1, 2, 3, 1e-9)],
    ),
    # botm0 = 3 at cells 1 and 3: layer 1 there spans (0, 3]; band [3.5, 4.5] cuts only
    # layer 0 (5, 10] at cells 0/2 but at cells 1/3 layer 0 is (3, 10]... the face (0,1)
    # needs the interval cut at either cell: layer 0 cuts, layer 1 does not.
    (
        np.array([5.0, 3.0, 5.0, 3.0]),
        None,
        {"crest_elevation": 4.5, "depths": [1.0]},
        [(0, 0, 1, 1e-9), (1, 0, 1, 1e-9), (0, 2, 3, 1e-9), (1, 2, 3, 1e-9)],
    ),
    # band [12, 15] is above the aquifer: no interval cuts it, the nearest active layer
    # from the top (layer 0) is barred.
    (
        None,
        None,
        {"base_elevation": 12.0, "crest_elevation": 15.0},
        [(0, 0, 1, 1e-9), (0, 2, 3, 1e-9)],
    ),
    # band [-5, -1] is below the aquifer: the nearest active layer from the bottom
    # (layer 1) is barred.
    (
        None,
        None,
        {"base_elevation": -5.0, "crest_elevation": -1.0},
        [(1, 0, 1, 1e-9), (1, 2, 3, 1e-9)],
    ),
    # layer 0 inactive everywhere: only layer 1 can be barred.
    (
        None,
        np.array([[True] * 4, [False] * 4]),
        {"base_elevation": 12.0, "crest_elevation": 15.0},
        [(1, 0, 1, 1e-9), (1, 2, 3, 1e-9)],
    ),
    # everything inactive: no layer to bar, no rows.
    (None, np.ones((2, 4), dtype=bool), {"base_elevation": 12.0, "crest_elevation": 15.0}, []),
    # per-vertex depths [4, 7] interpolated along the trace: the lower face (s near 0)
    # gets depth ~4 -> band [6, 10] cuts layer 0; the upper face (s near 1) gets ~7 ->
    # band [3, 10] cuts both.
    (
        None,
        None,
        {"depths": [4.0, 7.0]},
        [(0, 0, 1, 1e-9), (0, 2, 3, 1e-9), (1, 2, 3, 1e-9)],
    ),
    # hydchr from k and thickness: k = 2e-4 m/day, thickness 1 m -> 2e-4/86400 1/s.
    (
        None,
        None,
        {"depths": [7.0], "hydchr": None, "k": 2e-4, "k_unit": "m/day", "thickness": 1.0},
        [
            (0, 0, 1, 2e-4 / 86400.0),
            (1, 0, 1, 2e-4 / 86400.0),
            (0, 2, 3, 2e-4 / 86400.0),
            (1, 2, 3, 2e-4 / 86400.0),
        ],
    ),
]


@pytest.mark.parametrize(("botm0", "inactive", "kw", "expected"), SYNTHETIC)
def test_rows_cut_the_layers_the_band_crosses(botm0, inactive, kw, expected):
    bar = rows_of(unit_grid(2), column_of(2, botm0, inactive), options(**kw))
    got = list(
        zip(bar.layer.tolist(), bar.cell_a.tolist(), bar.cell_b.tolist(), bar.hydchr.tolist())
    )
    assert got == expected


def test_trace_weight_on_a_diagonal():
    # A diagonal trace bars a staircase of 10 faces of 1 m; the trace is shorter, so
    # each face hydchr is scaled by L_trace / 10.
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
    trace_length = float(np.hypot(6.0, 5.4))
    np.testing.assert_allclose(bar.hydchr, np.full(10, 1e-6 * trace_length / 10.0))
    np.testing.assert_array_equal(bar.layer, np.zeros(10, dtype=int))


def test_disabled_barrier_builds_nothing():
    assert (
        barrier_rows([("b", LineString(CUT), options(enabled=False))], unit_grid(2), column_of(2))
        == ()
    )


@given(k=st.floats(1e-14, 1e-2), thickness=st.floats(0.01, 100.0))
def test_hydchr_is_k_over_thickness(k, thickness):
    # The barrier characteristic is K / thickness, in 1/s, for any positive K and thickness.
    opts = options(hydchr=None, k=k, k_unit="m/s", thickness=thickness, thickness_unit="m")
    assert opts.effective_hydchr() == k / thickness


def test_effective_hydchr_units():
    assert (
        options(hydchr=1.0, hydchr_unit="1/day", depths=[7.0]).effective_hydchr() == 1.0 / 86400.0
    )
    assert options(hydchr=None, k=1e-12, thickness=1.0, depths=[7.0]).effective_hydchr() == 1e-12
    opts = options(
        hydchr=None, k=2e-4, k_unit="m/day", thickness=100.0, thickness_unit="cm", depths=[7.0]
    )
    assert opts.effective_hydchr() == 2e-4 / 86400.0 / 1.0


# (options kwargs, fragment) -- the section refusals, all pydantic ValidationError.
REFUSALS = [
    ({"line": [[1.0, 2.0]]}, "at least two vertices"),
    ({"depths": [0.0]}, "depths must be positive"),
    ({"depths": [1.0], "base_elevation": 41.0}, "exactly one vertical extent"),
    ({"depths": None}, "exactly one vertical extent"),
    ({"line": CUT, "line_path": "w.gpkg"}, "exactly one geometry source"),
    ({"auto": True, "line": CUT}, "auto derives the trace"),
    ({"hydchr": 1e-9, "k": 1e-12}, "over-specified"),
    ({"hydchr": None, "k": 1e-12}, "needs a resistance source"),
    ({"hydchr_unit": "m"}, "accepted for inverse_time"),
    ({"k_unit": "m"}, "accepted for velocity"),
    ({"thickness_unit": "1/s"}, "accepted for length"),
    ({"unknown_key": 1}, "extra_forbidden"),
]


@pytest.mark.parametrize(("kw", "fragment"), REFUSALS)
def test_options_refusals(kw, fragment):
    with pytest.raises(ValidationError, match=re.escape(fragment)):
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
