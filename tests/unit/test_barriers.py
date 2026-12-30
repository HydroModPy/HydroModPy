"""Flow barriers of [model.barriers.<name>]: trace, rows, leakance.

On the n x n unit-quad grid (cell j*n+i at (i, j)) a near-vertical trace at x = 1.01 bars
the faces (0, 1) and (2, 3) per row of cells. The column has top 10 m, layer 0 bottom 5 m,
layer 1 bottom 0 m, so layer 0 spans (5, 10] and layer 1 spans (0, 5]. A layer is barred
when its interval cuts the barrier band [foot, crest]. The face hydchr is the wall hydchr
times L_trace / sum(face lengths).
"""

from __future__ import annotations

import re
import warnings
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
    base = {"line": CUT, "depth": [7.0], "leakance": 1e-9}
    base.update(kw)
    if "base" in kw and "depth" not in kw:
        del base["depth"]
    return BarrierOptions.model_validate(base)


def rows_of(grid: Grid, column: Column, opts: BarrierOptions, line=None, name="b"):
    return barrier_rows([(name, line or LineString(CUT), opts)], grid, column)[0]


# (botm0, inactive, options kwargs, expected rows [(layer, cell_a, cell_b, hydchr)]).
# Layer 0 spans (5, 10], layer 1 spans (0, 5] on the default column.
SYNTHETIC = [
    # band [4 - 3, 4] = [1, 4]: cuts layer 1 (0, 5] only.
    (None, None, {"depth": [3.0], "crest": 4.0}, [(1, 0, 1, 1e-9), (1, 2, 3, 1e-9)]),
    # band [1, 10] (base 1, crest = cell top 10): cuts both layers.
    (
        None,
        None,
        {"base": 1.0},
        [(0, 0, 1, 1e-9), (1, 0, 1, 1e-9), (0, 2, 3, 1e-9), (1, 2, 3, 1e-9)],
    ),
    # band [2, 10]: cuts both layers (layer 1 interval (0, 5] meets [2, 10]).
    (
        None,
        None,
        {"base": 2.0},
        [(0, 0, 1, 1e-9), (1, 0, 1, 1e-9), (0, 2, 3, 1e-9), (1, 2, 3, 1e-9)],
    ),
    # botm0 = 3 at cells 1 and 3: layer 1 there spans (0, 3]; band [3.5, 4.5] cuts only
    # layer 0 (5, 10] at cells 0/2 but at cells 1/3 layer 0 is (3, 10]... the face (0,1)
    # needs the interval cut at either cell: layer 0 cuts, layer 1 does not.
    (
        np.array([5.0, 3.0, 5.0, 3.0]),
        None,
        {"crest": 4.5, "depth": [1.0]},
        [(0, 0, 1, 1e-9), (1, 0, 1, 1e-9), (0, 2, 3, 1e-9), (1, 2, 3, 1e-9)],
    ),
    # band [12, 15] is above the aquifer: no interval cuts it, the nearest active layer
    # from the top (layer 0) is barred.
    (
        None,
        None,
        {"base": 12.0, "crest": 15.0},
        [(0, 0, 1, 1e-9), (0, 2, 3, 1e-9)],
    ),
    # band [-5, -1] is below the aquifer: the nearest active layer from the bottom
    # (layer 1) is barred.
    (
        None,
        None,
        {"base": -5.0, "crest": -1.0},
        [(1, 0, 1, 1e-9), (1, 2, 3, 1e-9)],
    ),
    # layer 0 inactive everywhere: only layer 1 can be barred.
    (
        None,
        np.array([[True] * 4, [False] * 4]),
        {"base": 12.0, "crest": 15.0},
        [(1, 0, 1, 1e-9), (1, 2, 3, 1e-9)],
    ),
    # everything inactive: no layer to bar, no rows.
    (None, np.ones((2, 4), dtype=bool), {"base": 12.0, "crest": 15.0}, []),
    # per-vertex depths [4, 7] interpolated along the trace: the lower face (s near 0)
    # gets depth ~4 -> band [6, 10] cuts layer 0; the upper face (s near 1) gets ~7 ->
    # band [3, 10] cuts both.
    (
        None,
        None,
        {"depth": [4.0, 7.0]},
        [(0, 0, 1, 1e-9), (0, 2, 3, 1e-9), (1, 2, 3, 1e-9)],
    ),
    # leakance from K and thickness: K = 2e-4 m/day, thickness 1 m -> 2e-4/86400 1/s.
    (
        None,
        None,
        {"depth": 7.0, "leakance": None, "K": "2e-4 m/day", "thickness": 1.0},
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
    bar = rows_of(unit_grid(6), column_of(6), options(depth=[2.0], leakance=1e-6), line=line)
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


@given(K=st.floats(1e-14, 1e-2), thickness=st.floats(0.01, 100.0))
def test_leakance_is_k_over_thickness(K, thickness):
    # The barrier characteristic is K / thickness, in 1/s, for any positive K and thickness.
    opts = options(leakance=None, K=K, thickness=thickness)
    assert opts.effective_leakance() == K / thickness


def test_effective_leakance_units():
    assert options(leakance="1 1/day").effective_leakance() == 1.0 / 86400.0
    assert options(leakance=None, K=1e-12, thickness=1.0).effective_leakance() == 1e-12
    opts = options(leakance=None, K="2e-4 m/day", thickness="100 cm")
    assert opts.effective_leakance() == 2e-4 / 86400.0 / 1.0


def test_one_depth_is_the_same_as_a_list_of_one():
    assert options(depth="7 m").depth == options(depth=[7.0]).depth == [7.0]


# (options kwargs, fragment) -- the section refusals, all pydantic ValidationError.
REFUSALS = [
    ({"line": [[1.0, 2.0]]}, "at least two [x, y] points"),
    ({"line": None}, "line"),
    ({"depth": [0.0]}, "write it positive"),
    ({"depth": []}, "write it positive"),
    ({"depth": [1.0], "base": 41.0}, "depth and base say the same thing"),
    ({"depth": None}, "needs depth or base"),
    ({"leakance": 1e-9, "K": 1e-12}, "leakance and K say the same thing"),
    ({"thickness": 1.0}, "thickness goes with K, not with leakance"),
    ({"leakance": None, "K": 1e-12}, "K needs thickness"),
    ({"leakance": -1e-9}, "greater than or equal to 0"),
    ({"leakance": "1 m"}, "not inverse_time"),
    ({"leakance": None, "K": "1 m", "thickness": 1.0}, "not velocity"),
    ({"thickness": "1 1/s", "leakance": None, "K": 1e-12}, "not length"),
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
    with pytest.raises(ConfigError, match=r"depth must have 1 value or one per line vertex \(2\)"):
        barrier_rows(
            [("b", LineString(CUT), options(depth=[1.0, 2.0, 3.0]))], unit_grid(2), column_of(2)
        )


def test_barrier_line_inline():
    assert barrier_line(options(), Path("/nowhere")).coords[:] == [(1.01, -0.5), (1.01, 2.5)]


def test_barrier_line_reads_a_csv(scratch):
    (scratch / "wall.csv").write_text("x,y\n1.01,-0.5\n1.01,2.5\n")
    line = barrier_line(options(line="wall.csv"), scratch)
    assert line.coords[:] == [(1.01, -0.5), (1.01, 2.5)]


def test_flow_barriers_trait():
    fn = TRAITS["flow_barriers"][1]
    assert fn({"a": options()}) is True
    assert fn({}) is False


def test_a_wall_between_closed_cells_is_said():
    with pytest.warns(UserWarning, match="none of its 2 faces parts two active cells"):
        rows_of(unit_grid(2), column_of(2, None, np.ones((2, 4), dtype=bool)), options())


@pytest.mark.parametrize(("end", "said"), [(1.95, True), (2.5, False), (1.2, False)])
def test_a_wall_that_stops_just_before_the_edge_is_said(end, said):
    # the model ends at y = 2: 0.05 m is under a tenth of the trace, 0.8 m is a choice
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")
        rows_of(unit_grid(2), column_of(2), options(), LineString([(1.01, -0.5), (1.01, end)]))
    assert bool([w for w in seen if "goes round" in str(w.message)]) is said
