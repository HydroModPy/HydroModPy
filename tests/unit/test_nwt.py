"""Kernels of the MODFLOW-NWT build: the name rule, the OC words, and the packages.

A small 3x3 model is built in memory, written, and read back with flopy as mfnwt, so the
WEL, EVT, CHD, RCH and BAS6 files the build writes are the ones MODFLOW-NWT reads.
"""

from __future__ import annotations

import dataclasses

import numpy as np
import pytest
from hypothesis import given
from hypothesis import strategies as st

from hydromodpy.call import Call
from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.grid import Grid
from hydromodpy.model import Model
from hydromodpy.model.boundaries import Drain, FixedHead
from hydromodpy.model.column import Column
from hydromodpy.model.initial import HeadRule
from hydromodpy.model.recharge import Evaporation
from hydromodpy.model.wells import Well
from hydromodpy.solvers import check, solve
from hydromodpy.solvers.modflow_nwt import flow as nwt
from hydromodpy.time import TimeAxis

SUPPORTED_TRAITS = (
    "west east north south ocean drain skip_depressions "
    "drain_band_depth drain_bed_thickness drain_floor drain_cells "
    "head_rule start_level steady_start recharge wells etp properties layers".split()
)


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


def options() -> nwt.Options:
    return nwt.Options()


def side_west(head, static: bool = False) -> FixedHead:
    """A fixed head on the west column (cells 0, 3, 6), one row per cell."""
    return FixedHead(
        name="west",
        where="west",
        layers=np.array([0, 0, 0], dtype=np.int64),
        cells=np.array([0, 3, 6], dtype=np.int64),
        head=np.asarray(head, dtype=float),
        static=static,
    )


def read_back(sim) -> object:
    """The flopy model of the written files, loaded as mfnwt."""
    import flopy

    return flopy.modflow.Modflow.load(
        str(sim.folder / f"{sim.native['sim_name']}.nam"),
        version="mfnwt",
        check=False,
        verbose=False,
        model_ws=str(sim.folder),
    )


def test_the_contract_of_the_module_holds():
    assert check(nwt) == []
    assert nwt.MESHES == {"regular"}
    assert sorted(nwt.SUPPORTS) == sorted(SUPPORTED_TRAITS)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Example 12 launcher fast", "Example_12_launcher_fast"),
        ("  demo   nwt ", "demo_nwt"),
        ("Demo_NWT", "Demo_NWT"),  # the case is kept
        ("a" * 60, "a" * 60),  # no length limit
    ],
)
def test_a_name_with_a_space_is_collapsed_not_truncated(name, expected):
    assert nwt.safe_name(name) == expected


@given(st.text(alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters="\x00")))
def test_safe_name_never_keeps_whitespace_and_is_idempotent(name):
    collapsed = nwt.safe_name(name)
    assert not any(ch.isspace() for ch in collapsed)
    assert nwt.safe_name(collapsed) == collapsed


@pytest.mark.parametrize(
    ("nstp", "expected"),
    [
        ([1], {(0, 0): ["save head", "save budget"]}),
        (
            [3],
            {
                (0, 0): ["save head", "save budget", "print budget"],
                (0, 1): ["save head", "save budget", "print budget"],
                (0, 2): ["save head", "save budget", "print budget"],
            },
        ),
        (
            [1, 2],
            {
                (0, 0): ["save head", "save budget"],
                (1, 0): ["save head", "save budget", "print budget"],
                (1, 1): ["save head", "save budget", "print budget"],
            },
        ),
    ],
)
def test_the_oc_words_of_every_saved_step(nstp, expected):
    assert nwt.output_control_words(nstp) == expected


def test_a_build_writes_wel_evt_chd_and_rch_and_flopy_reads_them_back(scratch):
    n = 9
    well = Well(name="w0", layer=0, cell=4, rate=np.array([-1.0e-4, -2.0e-4]))
    evaporation = Evaporation(rate=np.full((2, n), 2.0e-8), surface=np.full(n, 10.0), depth=1.0)
    west = side_west(np.array([[9.0, 9.0, 9.0], [8.0, 8.0, 8.0]]))  # changes: CHD, not ibound -1
    model = small_model(wells=(well,), evaporation=evaporation, boundaries=(west,))
    sim = nwt.build(model, options(), Call.local(scratch))
    assert sim.native["sim_name"] == "model"
    nwt.write(sim)
    mf = read_back(sim)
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
    assert all(float(r[3]) == 8.0 for r in chd[1])
    assert not (mf.bas6.ibound.array == -1).any()  # a transient side stays active
    np.testing.assert_allclose(np.asarray(mf.rch.rech.array[0]).ravel(), np.full(n, 1.0e-8))


def test_a_static_side_becomes_constant_head_and_writes_no_chd(scratch):
    model = small_model(boundaries=(side_west(np.full((2, 3), 9.0), static=True),))
    sim = nwt.build(model, options(), Call.local(scratch))
    nwt.write(sim)
    mf = read_back(sim)
    assert mf.bas6.ibound.array[0, :, 0].tolist() == [-1, -1, -1]  # the west column
    assert mf.chd is None  # a static side writes no CHD package
    assert mf.bas6.strt.array[0, :, 0].tolist() == [9.0, 9.0, 9.0]


def test_a_static_side_leaves_the_inactive_layers_of_its_column_inactive():
    column = Column(
        ground=np.full(9, 10.0),
        top=np.full(9, 10.0),
        botm=np.array([np.full(9, 5.0), np.zeros(9)]),
        idomain=np.array([np.ones(9), np.r_[0, np.ones(8)]], dtype=np.int32),
    )
    model = small_model(column=column, boundaries=(side_west(np.full((2, 3), 9.0), static=True),))
    ibound, strt, _ = nwt._bas_payload(model, 3, 3)
    assert ibound[:, :, 0].tolist() == [[-1, -1, -1], [0, -1, -1]]
    assert strt[:, :, 0].tolist() == [[9.0, 9.0, 9.0], [0.0, 9.0, 9.0]]


def test_a_constant_forcing_on_a_side_writes_chd_not_constant_head(scratch):
    # The same constant head read from a forcing (static=False) writes CHD rows: only a
    # scalar `value` makes the side constant-head.
    model = small_model(boundaries=(side_west(np.full((2, 3), 9.0)),))
    sim = nwt.build(model, options(), Call.local(scratch))
    nwt.write(sim)
    mf = read_back(sim)
    assert not (mf.bas6.ibound.array == -1).any()
    chd = mf.chd.stress_period_data.data
    assert set(chd.keys()) == {0, 1}
    assert sorted((int(r[0]), int(r[1]), int(r[2]), float(r[3])) for r in chd[0]) == [
        (0, 0, 0, 9.0),
        (0, 1, 0, 9.0),
        (0, 2, 0, 9.0),
    ]


def test_the_sea_wins_a_cell_a_side_also_claims(scratch):
    # The sea is a fixed head on the top with a constant level: its cells become
    # constant-head at the sea level, not at the side head.
    sea = FixedHead(
        name="ocean",
        where="top",
        layers=np.array([0, 0, 0], dtype=np.int64),
        cells=np.array([0, 3, 6], dtype=np.int64),
        head=np.full((2, 3), 6.0),  # above the 5 m bottom, under the 10 m ground
    )
    model = small_model(boundaries=(side_west(np.full((2, 3), 9.0), static=True), sea))
    sim = nwt.build(model, options(), Call.local(scratch))
    nwt.write(sim)
    mf = read_back(sim)
    assert mf.bas6.ibound.array[0, :, 0].tolist() == [-1, -1, -1]
    assert mf.bas6.strt.array[0, :, 0].tolist() == [6.0, 6.0, 6.0]  # the sea level, not 9 m


def test_a_constant_sea_takes_the_rows_of_a_side_that_varies(scratch):
    # The side writes a head per period, the sea holds the same cells constant: a cell must
    # not be both constant-head (ibound -1) and in the CHD package.
    sea = FixedHead(
        name="ocean",
        where="top",
        layers=np.array([0], dtype=np.int64),
        cells=np.array([0], dtype=np.int64),
        head=np.full((2, 1), 6.0),
    )
    model = small_model(boundaries=(sea, side_west(np.array([[9.0] * 3, [8.0] * 3]))))
    sim = nwt.build(model, options(), Call.local(scratch))
    nwt.write(sim)
    mf = read_back(sim)
    assert mf.bas6.ibound.array[0, :, 0].tolist() == [-1, 1, 1]
    assert mf.bas6.strt.array[0, 0, 0] == 6.0
    rows = {tuple(int(v) for v in list(r)[:3]) for r in mf.chd.stress_period_data.data[0]}
    assert rows == {(0, 1, 0), (0, 2, 0)}


def test_a_hypothesis_without_storage_is_refused_before_the_run(scratch):
    model = small_model(Sy=np.zeros((1, 9)), Ss=np.full((1, 9), 1e-5))
    with pytest.raises(SolverError, match="Sy") as caught:
        solve(model, "modflow_nwt", options(), Call.local(scratch), build_only=True)
    assert caught.value.code == "E405"


# -- the DRN rows: the ones the Model holds, row for row ------------------------------------


def drain_of(conductance, periods=None, elevation: float = 9.5) -> Drain:
    """A drain on every cell of the 3x3 grid, layer 0, at `elevation` m."""
    return Drain(
        layers=np.zeros(9, dtype=np.int64),
        cells=np.arange(9, dtype=np.int64),
        elevation=np.full(9, elevation),
        conductance=np.asarray(conductance, dtype=float),
        periods=None if periods is None else np.asarray(periods, dtype=np.int64),
    )


def written_drn_rows(model: Model, scratch) -> dict[tuple[int, int, int], tuple[float, float]]:
    """The DRN rows of the written files: {(kper, row, col): (elevation, conductance)}."""
    sim = nwt.build(model, options(), Call.local(scratch))
    nwt.write(sim)
    data = read_back(sim).drn.stress_period_data.data
    return {
        (int(kper), int(row[1]), int(row[2])): (float(row[3]), float(row[4]))
        for kper, rows in data.items()
        for row in rows
    }


def assert_rows(actual, expected) -> None:
    assert actual.keys() == expected.keys()
    for cell, (elevation, conductance) in expected.items():
        assert actual[cell] == pytest.approx((elevation, conductance), rel=1e-6)


@pytest.mark.parametrize(
    ("drain", "expected"),
    [
        pytest.param(
            drain_of(np.full(9, 1e-3)),
            {(k, r, c): (9.5, 1e-3) for k in (0, 1) for r in range(3) for c in range(3)},
            id="uniform-conductance-repeated-every-period",
        ),
        pytest.param(
            drain_of(np.where(np.arange(9) == 4, 0.0, 1e-3)),
            {
                (k, r, c): (9.5, 0.0 if (r, c) == (1, 1) else 1e-3)
                for k in (0, 1)
                for r in range(3)
                for c in range(3)
            },
            id="closed-depression-keeps-its-zero-row",
        ),
        pytest.param(
            drain_of(1e-3 * (1.0 + np.arange(9))),
            {
                (k, r, c): (9.5, 1e-3 * (1.0 + r * 3 + c))
                for k in (0, 1)
                for r in range(3)
                for c in range(3)
            },
            id="heterogeneous-conductance",
        ),
        pytest.param(
            drain_of(np.stack([np.full(9, 1e-3), np.full(9, 2e-3)]), periods=[0, 1]),
            {
                (k, r, c): (9.5, 1e-3 if k == 0 else 2e-3)
                for k in (0, 1)
                for r in range(3)
                for c in range(3)
            },
            id="one-row-set-per-changing-period",
        ),
    ],
)
def test_the_drn_rows_are_the_ones_the_model_holds(drain, expected, scratch):
    model = small_model(boundaries=(drain,))
    assert_rows(written_drn_rows(model, scratch), expected)


def test_tripling_one_drain_cell_changes_that_cell_only(scratch):
    drain = drain_of(np.full(9, 1e-3))
    model = small_model(boundaries=(drain,))
    before = written_drn_rows(model, scratch)
    tripled = dataclasses.replace(drain, conductance=np.where(np.arange(9) == 4, 3e-3, 1e-3))
    after = written_drn_rows(dataclasses.replace(model, boundaries=(tripled,)), scratch)
    assert after.keys() == before.keys()
    changed = {
        cell[1:]
        for cell in before
        if before[cell][0] != after[cell][0]
        or not np.isclose(before[cell][1], after[cell][1], rtol=1e-6)
    }
    assert changed == {(1, 1)}  # cell 4 = row 1, col 1, and only it
    assert after[(0, 1, 1)] == pytest.approx((9.5, 3e-3), rel=1e-6)
