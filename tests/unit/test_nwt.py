"""The MODFLOW-NWT build: the name rule, the contract check, refusals, and the packages.

A small 3x3 model is built in memory, written, and read back with flopy as mfnwt, so the
WEL, EVT and CHD files the build writes are the ones MODFLOW-NWT reads.
"""

from __future__ import annotations

import dataclasses

import numpy as np
import pytest

from hydromodpy.call import Call
from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.grid import Grid
from hydromodpy.model import Model
from hydromodpy.model.boundaries import FixedHead
from hydromodpy.model.column import Column
from hydromodpy.model.initial import HeadRule
from hydromodpy.model.recharge import Evaporation
from hydromodpy.model.wells import Well
from hydromodpy.solvers import check, nwt
from hydromodpy.time import TimeAxis


def grid_3x3() -> Grid:
    """A 3x3 regular grid of 10 m cells, row 0 north."""
    xs = [0.0, 10.0, 20.0, 30.0]
    ys = [0.0, 10.0, 20.0, 30.0]
    vertices = np.array([(x, y) for y in ys for x in xs], dtype=float)
    cells = np.array(
        [
            [r * 4 + c, r * 4 + c + 1, (r + 1) * 4 + c + 1, (r + 1) * 4 + c]
            for r in range(3)
            for c in range(3)
        ],
        dtype=np.int64,
    )
    return Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine="regular",
        shape=(3, 3),
        crs="EPSG:2154",
    )


def two_periods() -> TimeAxis:
    t0 = np.datetime64("2003-01-01T00:00:00", "s")
    return TimeAxis(
        start=t0,
        ends=np.array(
            [t0 + np.timedelta64(1, "D"), t0 + np.timedelta64(2, "D")], dtype="datetime64[s]"
        ),
        steady=np.array([False, False]),
        nstp=np.ones(2, dtype=np.int64),
        tsmult=np.ones(2),
    )


def small_model(**kwargs) -> Model:
    """A Model on the 3x3 grid, one layer of 5 m under a 10 m ground, two periods."""
    grid = grid_3x3()
    n = grid.n_cells
    column = Column(
        ground=np.full(n, 10.0),
        top=np.full(n, 10.0),
        botm=np.full((1, n), 5.0),
        idomain=np.ones((1, n), dtype=np.int32),
    )
    base = dict(
        grid=grid,
        column=column,
        ground=np.full(n, 10.0),
        K=np.full((1, n), 1e-4),
        K33=None,
        Sy=np.full((1, n), 0.15),
        Ss=np.full((1, n), 1e-5),
        time=two_periods(),
        recharge=np.full((2, n), 1.0e-8),
        initial=HeadRule("top"),
    )
    base.update(kwargs)
    return Model(**base)


def options(name: str = "build_test") -> nwt.Options:
    return nwt.Options(name=name)


def test_the_contract_of_the_module_holds():
    assert check(nwt) == []
    assert nwt.MESHES == {"regular"}
    assert len(nwt.SUPPORTS) == 17


def test_a_name_with_a_space_is_collapsed_not_truncated():
    assert nwt.safe_name("Example 12 launcher fast") == "Example_12_launcher_fast"
    assert nwt.safe_name("  demo   nwt ") == "demo_nwt"
    assert nwt.safe_name("Demo_NWT") == "Demo_NWT"  # the case is kept
    assert len(nwt.safe_name("a" * 60)) == 60  # no length limit, the v2 does not truncate


def test_a_mesh_that_is_not_a_regular_raster_is_refused(scratch):
    grid = grid_3x3()
    other = Grid(
        vertices=grid.vertices,
        cells=grid.cells,
        centres=grid.centres,
        engine="voronoi",
        shape=None,
        crs="EPSG:2154",
    )
    model = small_model(grid=other)
    with pytest.raises(SolverError) as caught:
        nwt.build(model, options(), Call.local(scratch))
    assert caught.value.code == "E407"
    assert "regular raster" in str(caught.value)


def test_a_missing_or_nan_k_is_refused(scratch):
    with pytest.raises(SolverError) as caught:
        nwt.build(small_model(K=None), options(), Call.local(scratch))
    assert caught.value.code == "E405"
    assert "modflow_nwt reads K on every cell" in str(caught.value)
    nan_k = small_model(K=np.full((1, 9), np.nan))
    with pytest.raises(SolverError) as caught:
        nwt.build(nan_k, options(), Call.local(scratch))
    assert caught.value.code == "E405"


def test_a_vertical_pass_through_cell_is_refused(scratch):
    column = dataclasses.replace(
        small_model().column,
        idomain=np.where(np.arange(9) == 4, -1, 1).reshape(1, 9).astype(np.int32),
    )
    model = small_model(column=column)
    with pytest.raises(ConfigError) as caught:
        nwt.build(model, options(), Call.local(scratch))
    assert caught.value.code == "E101"
    assert "pass-through" in str(caught.value)


def test_a_kv_with_a_vka_ratio_is_refused(scratch):
    model = small_model(K33=np.full((1, 9), 1e-6))
    opts = nwt.Options(name="build_test", process_specific=nwt.ProcessSpecific(vka=2.0))
    with pytest.raises(ConfigError) as caught:
        nwt.build(model, opts, Call.local(scratch))
    assert caught.value.code == "E101"
    assert "vka=2.0" in str(caught.value)


def test_a_constant_head_below_the_bottom_is_refused(scratch):
    side = FixedHead(
        name="west",
        where="west",
        layers=np.array([0, 0, 0], dtype=np.int64),
        cells=np.array([0, 3, 6], dtype=np.int64),
        head=np.full((2, 3), 1.0),  # below the 5 m bottom of every cell
    )
    model = small_model(boundaries=(side,))
    with pytest.raises(SolverError) as caught:
        nwt.build(model, options(), Call.local(scratch))
    assert caught.value.code == "E405"


def test_a_build_writes_wel_evt_and_chd_and_flopy_reads_them_back(scratch):
    n = 9
    well = Well(name="w0", layer=0, cell=4, rate=np.array([-1.0e-4, -2.0e-4]))
    evaporation = Evaporation(rate=np.full((2, n), 2.0e-8), surface=np.full(n, 10.0), depth=1.0)
    west = FixedHead(
        name="west",
        where="west",
        layers=np.array([0, 0, 0], dtype=np.int64),
        cells=np.array([0, 3, 6], dtype=np.int64),
        head=np.array([[9.0, 9.0, 9.0], [8.0, 8.0, 8.0]]),  # changes: CHD, not ibound -1
    )
    model = small_model(wells=(well,), evaporation=evaporation, boundaries=(west,))
    call = Call.local(scratch)
    sim = nwt.build(model, options(), call)
    assert sim.native["flopy"] is not None
    assert sim.native["sim_name"] == "build_test"
    nwt.write(sim)
    nam = sim.folder / "build_test.nam"
    assert nam.is_file()

    import flopy

    mf = flopy.modflow.Modflow.load(
        str(nam), version="mfnwt", check=False, verbose=False, model_ws=str(sim.folder)
    )
    wel = mf.wel.stress_period_data.data
    assert wel[0]["flux"].tolist() == pytest.approx([-1.0e-4], rel=1e-6)
    assert wel[1]["flux"].tolist() == pytest.approx([-2.0e-4], rel=1e-6)
    assert [(int(r[0]), int(r[1]), int(r[2])) for r in wel[0]] == [
        (0, 1, 1)
    ]  # cell 4 = row 1, col 1
    np.testing.assert_allclose(np.asarray(mf.evt.evtr.array[0]).ravel(), np.full(n, 2.0e-8))
    np.testing.assert_allclose(np.asarray(mf.evt.surf.array[0]).ravel(), np.full(n, 10.0))
    assert float(np.asarray(mf.evt.exdp.array).ravel()[0]) == 1.0
    chd = mf.chd.stress_period_data.data
    assert set(chd.keys()) == {0, 1}  # a CHD row per period, the head changes
    rows0 = sorted((int(r[0]), int(r[1]), int(r[2]), float(r[3]), float(r[4])) for r in chd[0])
    assert rows0 == [(0, 0, 0, 9.0, 9.0), (0, 1, 0, 9.0, 9.0), (0, 2, 0, 9.0, 9.0)]
    rows1 = sorted((int(r[0]), int(r[1]), int(r[2]), float(r[3]), float(r[4])) for r in chd[1])
    assert all(r[3] == 8.0 for r in rows1)
    ibound = mf.bas6.ibound.array
    assert not (ibound == -1).any()  # a transient side stays active, the CHD holds the head
    np.testing.assert_allclose(np.asarray(mf.rch.rech.array[0]).ravel(), np.full(n, 1.0e-8))


def test_a_static_side_becomes_constant_head_and_writes_no_chd(scratch):
    west = FixedHead(
        name="west",
        where="west",
        layers=np.array([0, 0, 0], dtype=np.int64),
        cells=np.array([0, 3, 6], dtype=np.int64),
        head=np.full((2, 3), 9.0),
        static=True,  # a scalar value with no forcing, the v2 static side
    )
    model = small_model(boundaries=(west,))
    sim = nwt.build(model, options(), Call.local(scratch))
    nwt.write(sim)

    import flopy

    mf = flopy.modflow.Modflow.load(
        str(sim.folder / "build_test.nam"),
        version="mfnwt",
        check=False,
        verbose=False,
        load_only=["BAS6"],
        model_ws=str(sim.folder),
    )
    ibound = mf.bas6.ibound.array
    assert ibound[0, :, 0].tolist() == [-1, -1, -1]  # the west column, every row
    assert mf.chd is None  # a static side writes no CHD package
    strt = mf.bas6.strt.array
    assert strt[0, :, 0].tolist() == [9.0, 9.0, 9.0]


def test_a_constant_forcing_on_a_side_writes_chd_not_constant_head(scratch):
    # The same constant head read from a forcing (static=False): the v2 writes CHD rows for
    # it, only a scalar `value` makes the side static.
    west = FixedHead(
        name="west",
        where="west",
        layers=np.array([0, 0, 0], dtype=np.int64),
        cells=np.array([0, 3, 6], dtype=np.int64),
        head=np.full((2, 3), 9.0),
    )
    model = small_model(boundaries=(west,))
    sim = nwt.build(model, options(), Call.local(scratch))
    nwt.write(sim)

    import flopy

    mf = flopy.modflow.Modflow.load(
        str(sim.folder / "build_test.nam"),
        version="mfnwt",
        check=False,
        verbose=False,
        model_ws=str(sim.folder),
    )
    assert not (mf.bas6.ibound.array == -1).any()
    chd = mf.chd.stress_period_data.data
    assert set(chd.keys()) == {0, 1}
    assert sorted((int(r[0]), int(r[1]), int(r[2]), float(r[3])) for r in chd[0]) == [
        (0, 0, 0, 9.0),
        (0, 1, 0, 9.0),
        (0, 2, 0, 9.0),
    ]


def test_a_stamp_closes_its_period():
    stamps = [(k, p) for p in range(3) for k in range(4)]  # 4 saved steps per period
    assert nwt._period_ends(stamps) == [3, 7, 11]
    assert nwt._period_ends([(0, 0)]) == [0]
    assert nwt._period_ends([(0, 0), (1, 0), (0, 1)]) == [1, 2]
