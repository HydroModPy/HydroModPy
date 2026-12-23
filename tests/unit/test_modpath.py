"""Kernels of the MODPATH 6 transport, one row per case.

The kernels are read on small arrays: the water table off the heads, the release and stop
cells off the model, the release rows off the options, the selection, the grid origin, the
DIS time unit and the reference time.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from hydromodpy.call import Call
from hydromodpy.errors import SolverError
from hydromodpy.grid import Grid
from hydromodpy.model import Model
from hydromodpy.model.boundaries import Drain
from hydromodpy.model.column import Column
from hydromodpy.model.descent import Descent, catchment_cells
from hydromodpy.model.initial import HeadRule
from hydromodpy.solvers.modflow_nwt import particles as modpath
from hydromodpy.time import TimeAxis


def grid(nrow=3, ncol=4, x0=0.0, y0=0.0, dx=10.0, dy=10.0) -> Grid:
    xs = [x0 + i * dx for i in range(ncol + 1)]
    ys = [y0 + j * dy for j in range(nrow + 1)]
    vertices = np.array([(x, y) for y in ys for x in xs], dtype=float)
    cells = np.array(
        [
            [
                r * (ncol + 1) + c,
                r * (ncol + 1) + c + 1,
                (r + 1) * (ncol + 1) + c + 1,
                (r + 1) * (ncol + 1) + c,
            ]
            for r in range(nrow)
            for c in range(ncol)
        ],
        dtype=np.int64,
    )
    return Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine="regular",
        shape=(nrow, ncol),
        crs="EPSG:2154",
    )


def model_of(g: Grid, nlay: int = 1, top=10.0, botm=0.0, boundaries=(), descent=None) -> Model:
    n = g.n_cells
    return Model(
        grid=g,
        column=Column(
            ground=np.full(n, top),
            top=np.full(n, top),
            botm=np.full((nlay, n), botm),
            idomain=np.ones((nlay, n), dtype=np.int32),
        ),
        ground=np.full(n, top),
        K=np.full((nlay, n), 1e-4),
        K33=None,
        Sy=np.full((nlay, n), 0.2),
        Ss=np.full((nlay, n), 1e-5),
        time=TimeAxis(
            start=np.datetime64("2003-01-01T00:00:00", "s"),
            ends=np.array([np.datetime64("2003-01-02T00:00:00", "s")]),
            steady=np.array([True]),
            nstp=np.ones(1, dtype=np.int64),
            tsmult=np.ones(1),
        ),
        recharge=np.array([np.full(n, 1e-9)]),
        initial=HeadRule(kind="top"),
        boundaries=tuple(boundaries),
        descent=descent,
    )


def descent_of(basin, rule="within_polygon") -> Descent:
    basin = np.asarray(basin, dtype=bool)
    n = basin.size
    zeros_bool = np.zeros(n, dtype=bool)
    return Descent(
        receiver=np.zeros(n, dtype=np.int64),
        surface=np.zeros(n),
        base_level=zeros_bool,
        constant_head=zeros_bool,
        raised=zeros_bool,
        channel=zeros_bool,
        pinned=zeros_bool,
        epsilon=0.001,
        dam_foot=np.zeros(0, dtype=np.int64),
        n_raised=0,
        max_raise_m=0.0,
        n_lake_flooded=0,
        max_lake_flood_m=0.0,
        n_pinned_raised=0,
        max_pinned_raise_m=0.0,
        basin=np.asarray(basin, dtype=bool),
        basin_outlet=0,
        basin_rule=rule,
        basin_area_m2=0.0,
        basin_seeded_at_outlet=False,
        catchment_fraction=None,
        stopping_receiver=np.zeros(n, dtype=np.int64),
        lake_of=np.full(n, -1, dtype=np.int64),
    )


# --- the water table -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("head", "sentinels", "expected"),
    [
        # one layer: the head itself
        (np.array([[8.0, 7.0, 6.0, 5.0]]), (-9999.0, -100.0), [8.0, 7.0, 6.0, 5.0]),
        # two layers: the topmost layer that holds water wins
        (
            np.array([[9.0, -100.0, 5.0, -100.0], [3.0, 2.0, 1.0, -100.0]]),
            (-9999.0, -100.0),
            [9.0, 2.0, 5.0, np.nan],
        ),
        # the no-flow sentinel in the top layer is not water
        (
            np.array([[-9999.0, 6.0], [4.0, 5.0]]),
            (-9999.0, -100.0),
            [4.0, 6.0],
        ),
    ],
)
def test_water_table_reads_the_topmost_wet_layer(head, sentinels, expected):
    head = np.asarray(head, dtype=float)
    botm = np.zeros(head.shape)
    wt, layer = modpath.water_table(modpath.wet_head(head, botm, sentinels))
    np.testing.assert_allclose(wt, expected, equal_nan=True)
    holds = np.isfinite(wt)
    np.testing.assert_array_equal(head[layer, np.arange(head.shape[1])][holds], wt[holds])


def test_a_head_under_the_bottom_of_its_cell_is_a_dry_cell():
    head = np.array([[4.0, 6.0], [3.0, 6.0]])
    wet = modpath.wet_head(head, np.array([[5.0, 5.0], [0.0, 0.0]]), (-9999.0,))
    assert modpath.water_table(wet)[1].tolist() == [1, 0]


# --- the seepage and the catchment ---------------------------------------------------------


def test_drain_bed_takes_the_highest_drain_of_each_cell():
    g = grid()
    m = model_of(
        g,
        boundaries=(
            Drain(
                layers=np.array([0, 0]),
                cells=np.array([0, 1]),
                elevation=np.array([8.0, 6.0]),
                conductance=np.array([1e-3, 1e-3]),
            ),
            Drain(
                layers=np.array([0]),
                cells=np.array([1]),
                elevation=np.array([9.0]),
                conductance=np.array([1e-3]),
            ),
        ),
    )
    bed = modpath.drain_bed(m)
    assert bed[0] == 8.0
    assert bed[1] == 9.0  # the highest drain of the cell
    assert np.isinf(bed[2])


@pytest.mark.parametrize(
    ("watertable", "expected"),
    [
        ([9.0, 8.0, 7.0, 5.0], [True, True, False, False]),  # wt at or above the bed seeps
        ([7.999, 8.0, 0.0, np.nan], [False, True, False, False]),
    ],
)
def test_seepage_cells_are_where_the_water_table_reaches_the_drain_bed(watertable, expected):
    g = grid(nrow=1, ncol=4)
    m = model_of(
        g,
        boundaries=(
            Drain(
                layers=np.zeros(4, dtype=np.int64),
                cells=np.arange(4),
                elevation=np.full(4, 8.0),
                conductance=np.full(4, 1e-3),
            ),
        ),
    )
    np.testing.assert_array_equal(
        modpath.seepage_cells(m, np.asarray(watertable, dtype=float)),
        np.asarray(expected, dtype=bool),
    )


@pytest.mark.parametrize(
    ("basin", "rule", "expected"),
    [
        ([True, True, False, False], "within_polygon", [True, True, False, False]),
        ([True, True, False, False], "largest_basin", None),  # not a catchment
        (None, "within_polygon", None),
        ([False, False, False, False], "within_polygon", None),  # an empty basin clips nothing
    ],
)
def test_catchment_of_reads_the_basin_of_the_descent(basin, rule, expected):
    g = grid()
    m = model_of(g, descent=None if basin is None else descent_of(basin, rule))
    got = catchment_cells(m.descent)
    if expected is None:
        assert got is None
    else:
        np.testing.assert_array_equal(got, np.asarray(expected, dtype=bool))


# --- the release cells ---------------------------------------------------------------------


def test_release_mask_domain_is_the_active_cells_of_the_flow(scratch):
    g = grid()
    m = model_of(g)
    call = Call.local(scratch)
    opts = modpath.Options(release="domain")
    active = np.array([True, True, False, True, True, True, True, True, True, True, True, False])
    mask = modpath.release_mask(m, opts, call, np.full(12, 5.0), active)
    np.testing.assert_array_equal(mask, active)


def test_release_mask_raster_marks_the_cells_on_the_solver_grid(scratch):
    import rasterio
    from rasterio.transform import from_origin

    g = grid()
    m = model_of(g)
    call = Call.local(scratch)
    values = np.zeros((3, 4), dtype=np.float32)
    values[1, 2] = 1.0
    values[0, 0] = 2.0
    path = scratch / "release.tif"
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=3,
        width=4,
        count=1,
        dtype="float32",
        transform=from_origin(0.0, 30.0, 10.0, 10.0),
        crs="EPSG:2154",
    ) as dst:
        dst.write(values, 1)
    opts = modpath.Options(release="release.tif")
    active = np.ones(12, dtype=bool)
    mask = modpath.release_mask(m, opts, call, np.full(12, 5.0), active)
    assert mask.sum() == 2
    assert mask[0] and mask[6]  # row 0 col 0 and row 1 col 2, row-major


def test_release_mask_refuses_a_raster_off_the_grid(scratch):
    import rasterio

    g = grid()
    m = model_of(g)
    call = Call.local(scratch)
    path = scratch / "small.tif"
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=2,
        width=2,
        count=1,
        dtype="float32",
        transform=rasterio.Affine(10.0, 0.0, 0.0, 0.0, -10.0, 20.0),
    ) as dst:
        dst.write(np.ones((2, 2), dtype=np.float32), 1)
    opts = modpath.Options(release=str(path))
    with pytest.raises(SolverError, match="E405"):
        modpath.release_mask(m, opts, call, np.full(12, 5.0), np.ones(12, dtype=bool))


def test_release_mask_refuses_a_missing_raster(scratch):
    g = grid()
    m = model_of(g)
    call = Call.local(scratch)
    opts = modpath.Options(release="no_such_raster.tif")
    with pytest.raises(SolverError, match="E405"):
        modpath.release_mask(m, opts, call, np.full(12, 5.0), np.ones(12, dtype=bool))


def test_release_mask_seepage_clip_is_clipped_by_the_catchment(scratch):
    g = grid()
    m = model_of(
        g,
        boundaries=(
            Drain(
                layers=np.zeros(12, dtype=np.int64),
                cells=np.arange(12),
                elevation=np.full(12, 8.0),
                conductance=np.full(12, 1e-3),
            ),
        ),
        descent=descent_of([True] * 6 + [False] * 6),
    )
    call = Call.local(scratch)
    opts = modpath.Options(release="seepage_clip")
    watertable = np.array([9.0, 8.0, 7.0, 9.0, 8.0, 7.0, 9.0, 9.0, 7.0, 9.0, 8.0, 7.0])
    mask = modpath.release_mask(m, opts, call, watertable, np.ones(12, dtype=bool))
    # seepage where wt >= 8, clipped to the first six cells of the catchment
    np.testing.assert_array_equal(
        mask,
        np.array([True, True, False, True, True, False, False, False, False, False, False, False]),
    )


def test_release_mask_refuses_an_empty_zone(scratch):
    g = grid()
    m = model_of(g)
    call = Call.local(scratch)
    opts = modpath.Options(release="domain")
    with pytest.raises(SolverError, match="E405"):
        modpath.release_mask(m, opts, call, np.full(12, 5.0), np.zeros(12, dtype=bool))


# --- the stop zone -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ibound", "drain_out", "recharge", "expected"),
    [
        # a constant-head cell stops the particle in every layer
        (
            np.array([[-1, 1], [1, 1]]),
            np.zeros((2, 2)),
            np.full((2, 2), 1e-9),
            [[1, 0], [0, 0]],
        ),
        # a drain that takes the recharge of the cell stops, a weaker one is passed
        (
            np.ones((1, 4), dtype=np.int64),
            np.array([[2e-9, 1e-9, 0.5e-9, 0.0]]),
            np.full((1, 4), 1e-9),
            [[1, 1, 0, 0]],
        ),
        # no drain at all: nothing stops but the constant heads
        (
            np.ones((1, 2), dtype=np.int64),
            np.zeros((1, 2)),
            np.full((1, 2), 1e-9),
            [[0, 0]],
        ),
    ],
)
def test_stop_zone_marks_where_a_particle_stops(ibound, drain_out, recharge, expected):
    zone = modpath.stop_zone(np.asarray(ibound), np.asarray(drain_out), np.asarray(recharge))
    np.testing.assert_array_equal(zone, np.asarray(expected, dtype=np.int32))


# --- the starting locations ----------------------------------------------------------------


def loc_model(nlay=2):
    g = grid(nrow=2, ncol=3)
    m = model_of(g, nlay=nlay)
    # two layers: top 10, interface 5, bottom 0
    m.column.botm[...] = 0.0
    object.__setattr__(m, "column", m.column)
    botm = np.full((nlay, m.grid.n_cells), 0.0)
    if nlay > 1:
        botm[0] = 5.0
    import dataclasses

    return dataclasses.replace(m, column=dataclasses.replace(m.column, botm=botm))


@pytest.mark.parametrize(
    ("options", "head", "expected"),
    [
        # forward: the layer of the water table, at the water table (zloc 1)
        (
            modpath.Options(direction="forward", porosity=0.2),
            np.array([[7.0] * 6, [2.0] * 6]),
            [(0, 1.0)],  # one row per cell, layer 0, zloc 1
        ),
        # backward: the top active layer, mid-height
        (
            modpath.Options(direction="backward", porosity=0.2),
            np.array([[7.0] * 6, [2.0] * 6]),
            [(0, 0.5)],
        ),
        # a dry top layer: the particles start in the wet one below
        (
            modpath.Options(direction="backward", porosity=0.2),
            np.array([[np.nan] * 6, [2.0] * 6]),
            [(1, 0.5)],
        ),
        # a depth above the water table starts at the water table, 1 m under the ground here
        (
            modpath.Options(direction="backward", bore_depth=[1.0, 9.0], porosity=0.2),
            np.array([[np.nan] * 6, [2.0] * 6]),
            [(1, 1.0), (1, 0.5)],
        ),
        # cell_div 2: four particles per cell, at the quarter positions
        (
            modpath.Options(direction="forward", cell_div=2, porosity=0.2),
            np.array([[7.0] * 6, [2.0] * 6]),
            [(0, 1.0)] * 4,
        ),
        # zloc_div: the release layer divided vertically as well
        (
            modpath.Options(direction="backward", cell_div=2, zloc_div=True, porosity=0.2),
            np.array([[7.0] * 6, [2.0] * 6]),
            [(0, 0.25)] * 4 + [(0, 0.75)] * 4,
        ),
    ],
)
def test_starting_locations_forward_backward_and_subdivisions(options, head, expected):
    m = loc_model(nlay=2)
    mask = np.ones(m.grid.n_cells, dtype=bool)
    rows = modpath.starting_locations(m, options, mask, np.asarray(head))
    per_cell = len(expected)
    assert rows.size == m.grid.n_cells * per_cell
    # every cell gets the same layers and zlocs, in release order
    for c in range(m.grid.n_cells):
        block = rows[c * per_cell : (c + 1) * per_cell]
        for row, (k, zloc) in zip(block, expected):
            assert row["k"] == k
            assert row["zloc"] == pytest.approx(zloc, abs=2.0e-6)


def test_starting_locations_cell_div_spreads_over_the_cell():
    m = loc_model(nlay=1)
    mask = np.zeros(m.grid.n_cells, dtype=bool)
    mask[4] = True  # row 1, column 1
    options = modpath.Options(direction="forward", cell_div=2, porosity=0.2)
    rows = modpath.starting_locations(m, options, mask, np.full((1, 6), 7.0))
    assert rows.size == 4
    np.testing.assert_allclose(sorted(rows["xloc"]), [0.25, 0.25, 0.75, 0.75])
    np.testing.assert_allclose(sorted(rows["yloc"]), [0.25, 0.25, 0.75, 0.75])
    assert set(zip(rows["i"], rows["j"])) == {(1, 1)}


def test_starting_locations_bore_depth_releases_at_each_depth_under_the_ground():
    m = loc_model(nlay=2)  # top 10, interface 5, bottom 0
    mask = np.zeros(m.grid.n_cells, dtype=bool)
    mask[0] = True
    options = modpath.Options(direction="forward", bore_depth=[2.0, 7.0], porosity=0.2)
    # a head above the top: the cell is confined and MODPATH measures zloc over the layer
    rows = modpath.starting_locations(m, options, mask, np.full((2, 6), 12.0))
    assert rows.size == 2
    # 2 m under the ground: elevation 8, layer 0, zloc (8 - 5) / (10 - 5)
    assert rows[0]["k"] == 0 and rows[0]["zloc"] == pytest.approx(0.6)
    # 7 m under the ground: elevation 3, layer 1, zloc (3 - 0) / (5 - 0)
    assert rows[1]["k"] == 1 and rows[1]["zloc"] == pytest.approx(0.6)


def test_starting_locations_refuses_a_depth_below_the_aquifer():
    m = loc_model(nlay=2)
    mask = np.ones(m.grid.n_cells, dtype=bool)
    options = modpath.Options(direction="forward", bore_depth=[30.0], porosity=0.2)
    with pytest.raises(SolverError, match="E405"):
        modpath.starting_locations(m, options, mask, np.full((2, 6), 9.0))


# --- the selection -------------------------------------------------------------------------


def test_sel_random_draws_without_replacement_and_repeats():
    first = modpath.select_rows(100, modpath.Options(draw=10))
    second = modpath.select_rows(100, modpath.Options(draw=10))
    assert first.size == 10
    assert np.unique(first).size == 10  # without replacement
    np.testing.assert_array_equal(first, second)  # the same seed, the same draw
    other = modpath.select_rows(100, modpath.Options(draw=10, draw_seed=1))
    assert not np.array_equal(first, other)


def test_sel_random_refuses_more_than_the_release():
    with pytest.raises(SolverError, match="E405"):
        modpath.select_rows(5, modpath.Options(draw=5))


@pytest.mark.parametrize(
    ("count", "sel_slice", "expected"),
    [
        (10, None, np.arange(10)),
        (10, 1, np.arange(10)),
        (10, 3, np.array([0, 3, 6, 9])),
        (7, 4, np.array([0, 4])),
    ],
)
def test_sel_slice_keeps_one_of_every_n_in_release_order(count, sel_slice, expected):
    np.testing.assert_array_equal(
        modpath.select_rows(count, modpath.Options(every=sel_slice)), expected
    )


def test_sel_random_then_sel_slice_applies_to_the_draw():
    idx = modpath.select_rows(100, modpath.Options(draw=20, every=2))
    assert idx.size == 10
    drawn = modpath.select_rows(100, modpath.Options(draw=20))
    np.testing.assert_array_equal(idx, drawn[::2])


# --- the grid, the time unit and the reference time ----------------------------------------


def test_grid_origin_is_the_lower_left_corner():
    assert modpath.grid_origin(grid(x0=1000.0, y0=2000.0, nrow=3, ncol=4)) == (1000.0, 2000.0)


@pytest.mark.parametrize(
    ("itmuni", "expected"),
    [(1, 1.0), (2, 60.0), (4, 86400.0), (0, 1.0)],
)
def test_dis_time_unit_s_reads_the_itmuni(scratch, itmuni, expected):
    dis = scratch / "m.dis"
    dis.write_text(f"# DIS\n  1  3  4  1  {itmuni}  2\n")
    assert modpath.dis_time_unit_s(dis) == expected


@pytest.mark.parametrize(
    ("direction", "expected"),
    [
        ("forward", 0.0),
        ("backward", 86400.0 + 3.0 * 86400.0),  # the end of the last period
    ],
)
def test_reference_time_s(direction, expected):
    g = grid()
    m = model_of(g)
    import dataclasses

    ends = np.array(
        [np.datetime64("2003-01-02T00:00:00", "s"), np.datetime64("2003-01-05T00:00:00", "s")]
    )
    m = dataclasses.replace(
        m,
        time=dataclasses.replace(
            m.time,
            ends=ends,
            steady=np.array([False, False]),
            nstp=np.ones(2, dtype=np.int64),
            tsmult=np.ones(2),
        ),
    )
    assert modpath.reference_time_s(m, direction) == expected
