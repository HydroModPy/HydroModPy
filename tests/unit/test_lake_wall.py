"""The cutoff wall: snapping on the shore, its barrier rows, the seal check, mesh lines.

The kernels are checked against the geometry of small hand-made grids and boxes; the
wall leakance is checked against the law K / thickness for any positive K and thickness.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from hypothesis import given
from hypothesis import strategies as st
from shapely.geometry import LineString, Polygon, box

from hydromodpy.errors import ConfigError, SolverError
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
from hydromodpy.model.lakes import CutoffWallOptions, DamAxis, Lake, LakeOptions

CRS = "EPSG:2154"


def quads(nrow: int = 2, ncol: int = 3, dx: float = 10.0, dy: float = 20.0) -> Grid:
    """A regular quad grid, cell (r, c) = r * ncol + c, row 0 at the north."""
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
    base = {"depth": [2.0], "leakance": 1e-12, "line": [[0.0, 0.0], [1.0, 1.0]]}
    base.update(kw)
    return CutoffWallOptions.model_validate(base)


# (polygon, trace, tolerance, expected line coords, shore length, gap, cut area).
# The snapped line is the trace with the part facing the shore replaced by the shore arc.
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


# (polygon, trace, tolerance, refusal fragment).
SNAP_REFUSALS = [
    (
        box(0, 0, 100, 100),
        LineString([(200, 0), (200, 50)]),
        50.0,
        "stops 100.0 m from the lake shore",
    ),
    (
        box(0, 0, 100, 100),
        LineString([(50, 50), (60, 50)]),
        50.0,
        "enters the lake without crossing it",
    ),
    (
        box(0, 0, 100, 100),
        LineString([(200, 200), (300, 200)]),
        50.0,
        "stops 141.4 m from the lake shore",
    ),
]


@pytest.mark.parametrize(("polygon", "trace", "tol", "fragment"), SNAP_REFUSALS)
def test_snap_wall_to_shore_refusals(polygon, trace, tol, fragment):
    with pytest.raises(ValueError, match=fragment.replace(".", "\\.")):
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
    assert "stops 100.0 m from the lake shore" in str(exc.value)


def test_the_dam_axis_is_longer_with_its_extension():
    square, outlet = box(0, 0, 100, 100), (50.0, -30.0)
    plain = auto_dam_axis(square, outlet, DamAxis(extension=1.0))
    assert plain.length == pytest.approx(100.0)
    assert auto_dam_axis(square, outlet, DamAxis(extension=1.5)).length == pytest.approx(150.0)
    with pytest.raises(ValueError, match="does not cross"):
        auto_dam_axis(square, outlet, DamAxis(setback=200.0))


def test_auto_dam_axis():
    # Unit square, outlet at (50, -30): the nearest shore point is (50, 0), the chord
    # through it is the full width y = 0 from (0, 0) to (100, 0), extended by 1.12:
    # half-length 56 m around (50, 0).
    axis = auto_dam_axis(box(0, 0, 100, 100), (50.0, -30.0))
    np.testing.assert_allclose([tuple(c) for c in axis.coords], [(-6.0, 0.0), (106.0, 0.0)])


def test_mesh_lines_cuts_the_polygon_and_snaps_the_wall():
    # The trace runs along the north shore y = 300 and cuts the box down to its south
    # piece; the snapped line is the trace itself (it already lies on the shore).
    polygon = box(260, 260, 360, 300)
    trace = [(420.0, 300.0), (360.0, 300.0), (260.0, 300.0), (250.0, 300.0)]
    lakes = {
        "r": LakeOptions.model_validate(
            {
                "bed_leakance": 1e-6,
                "initial_stage": "10 m",
                "cutoff_wall": {"line": trace, "depth": 2.0, "K": 1e-12, "thickness": 1.0},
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
    # The wall along x = 10 between cell 0 and cell 1, lake on its left (cells 0, 3).
    # The line runs from y = -5 up, so the lower face (3, 4) comes first.
    grid = quads(2, 3, 10.0, 20.0)
    line = LineString([(10.0, -5.0), (10.0, 45.0)])
    faces = cutoff_wall_faces(grid, line, np.array([0, 3]))
    assert [(f.cell_a, f.cell_b) for f in faces] == [(3, 4), (0, 1)]
    assert sealed_pairs(grid, line, np.array([0, 3])) == {(0, 1), (3, 4)}


def _wall_on_quads(**kw) -> tuple:
    grid = quads(2, 3, 10.0, 20.0)
    wall = resolve_wall(
        wall_options(line=[(10.0, -5.0), (10.0, 45.0)], **kw),
        Path("."),
        box(0, 0, 10, 40),
        None,
        where="flow.sinks_sources.lakes.r.cutoff_wall",
    )
    return grid, wall


def test_wall_rows_weight_and_band():
    # The band [crest - depth, crest] = [3, 5] cuts layer 0 only (layer 0 is (botm 5, top 5)
    # = empty at the wall cells... the band [3, 5] overlaps layer 0 interval (-5, 5)). The two
    # faces of the line have total length 40 m, the trace inside the footprint also 40 m,
    # so the weight is 1 and hydchr = K / thickness = 1e-12.
    grid, wall = _wall_on_quads(leakance=None, K=1e-12, thickness=1.0)
    rows = wall_rows({"r": wall}, grid, column_of(grid), {"r": [0, 3]})
    assert len(rows) == 1
    barrier = rows[0]
    assert barrier.name == "r"
    assert barrier.cell_a.tolist() == [3, 0]
    assert barrier.cell_b.tolist() == [4, 1]
    assert barrier.layer.tolist() == [0, 0]
    np.testing.assert_allclose(barrier.hydchr, 1e-12)


@given(K=st.floats(1e-14, 1e-2), thickness=st.floats(0.01, 100.0))
def test_wall_hydchr_is_k_over_thickness(K, thickness):
    # The hydraulic characteristic of the wall is its conductivity over its thickness;
    # the face rows carry it scaled by L_trace / L_faces, here 40 m / 40 m = 1.
    grid, wall = _wall_on_quads(leakance=None, K=K, thickness=thickness)
    rows = wall_rows({"r": wall}, grid, column_of(grid), {"r": [0, 3]})
    np.testing.assert_allclose(rows[0].hydchr, K / thickness, rtol=1e-12)


def _bare_lake(conn_cells, conn_kinds) -> Lake:
    """A minimal Lake record carrying only its bank connections."""
    n = len(conn_cells)
    empty_i = np.zeros(0, dtype=np.int64)
    empty_f = np.zeros(0, dtype=float)
    return Lake(
        id="r",
        cells=np.array([0, 3], dtype=np.int64),
        conn_layer=np.zeros(n, dtype=np.int64),
        conn_cell=np.asarray(conn_cells, dtype=np.int64),
        conn_kind=np.asarray(conn_kinds, dtype="<U10"),
        conn_bedleak=np.full(n, 1e-6),
        conn_belev=empty_f.copy(),
        conn_telev=empty_f.copy(),
        conn_len=empty_f.copy(),
        conn_width=empty_f.copy(),
        table_stage=np.array([0.0, 1.0]),
        table_volume=np.array([0.0, 1.0]),
        table_sarea=np.array([1.0, 1.0]),
        start_stage=0.5,
        surfdep=None,
        outlets=(),
        forcings={},
        steady_hold=False,
    )


def test_check_wall_seal_passes_and_refuses():
    # Grid 2x3, wall along x = 10, lake cells 0 and 3 (left of the wall, x < 10), so the
    # downstream shore cells are 1 and 4. A bank connection to cell 1 leaves the lake
    # open past the dam: refused. A bank connection only to non-downstream cells passes.
    grid = quads(2, 3, 10.0, 20.0)
    column = column_of(grid)
    _, wall = _wall_on_quads(leakance=None, K=1e-12, thickness=1.0)
    hfb = wall_rows({"r": wall}, grid, column, {"r": [0, 3]})
    cells_by_lake = {"r": [0, 3]}
    sealed = _bare_lake([2], ["HORIZONTAL"])
    check_wall_seal(grid, column, cells_by_lake, {"r": wall}, [sealed], hfb)
    leaking = _bare_lake([1], ["HORIZONTAL"])
    with pytest.raises(SolverError) as exc:
        check_wall_seal(grid, column, cells_by_lake, {"r": wall}, [leaking], hfb)
    assert exc.value.code == "E405"
    assert "leaves the lake open past the dam" in str(exc.value)


def test_auto_dam_axis_takes_the_part_of_the_reservoir_nearest_the_outlet():
    near, far = box(0, 0, 100, 100), box(0, 300, 100, 400)
    axis = auto_dam_axis(far.union(near), (50.0, -30.0))
    assert axis.equals_exact(auto_dam_axis(near, (50.0, -30.0)), 1e-9)
