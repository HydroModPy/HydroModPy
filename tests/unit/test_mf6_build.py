"""What the MODFLOW 6 build writes from a Model, and what it refuses, on small meshes.

`small_model` and `built` also serve the tests of the runners and of the reader.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.call import Call
from hydromodpy.errors import SolverError
from hydromodpy.grid import Grid
from hydromodpy.mesh.regular import quad_grid
from hydromodpy.model import Model
from hydromodpy.model.barriers import Barrier
from hydromodpy.model.boundaries import Drain, FixedHead
from hydromodpy.model.column import Column
from hydromodpy.model.initial import HeadRule
from hydromodpy.model.recharge import Evaporation
from hydromodpy.model.wells import Well
from hydromodpy.solvers import Sim
from hydromodpy.solvers.modflow6 import flow as mf6
from hydromodpy.solvers.modflow6 import packages
from hydromodpy.solvers.modflow6.options import FullGradient
from hydromodpy.time import TimeAxis

START = np.datetime64("2003-01-01T00:00:00", "s")
SIDE = 10.0  # m, the side of a cell


def time_axis(days=(1.0,), steady=False, nstp=1) -> TimeAxis:
    """Periods of the given lengths in days."""
    ends = START + (np.cumsum(days) * 86400).astype("timedelta64[s]")
    n = len(days)
    return TimeAxis(
        start=START,
        ends=ends,
        steady=np.full(n, steady),
        nstp=np.full(n, nstp, dtype=np.int64),
        tsmult=np.ones(n),
    )


def small_model(
    nrow=1, ncol=5, nlay=1, time=None, origin=(0.0, 0.0), idomain=None, recharge=1e-8, **changes
) -> Model:
    """A flat aquifer of 10 m in `nlay` equal layers, K = 1e-4 m/s, on cells of 10 m."""
    vertices, cells = quad_grid(nrow, ncol, SIDE, SIDE, *origin)
    grid = Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine="regular",
        shape=(nrow, ncol),
        crs="EPSG:2154",
    )
    time = time or time_axis()
    n, shape = nrow * ncol, (nlay, nrow * ncol)
    ground = np.full(n, 10.0)
    botm = np.repeat(np.linspace(10.0, 0.0, nlay + 1)[1:, None], n, axis=1)
    if idomain is None:
        idomain = np.ones(shape, dtype=np.int32)
    given = {
        "K": np.full(shape, 1e-4),
        "K33": None,
        "Sy": np.full(shape, 0.1),
        "Ss": np.full(shape, 1e-5),
        "recharge": np.full((time.ends.size, n), recharge),
        "initial": HeadRule("custom", 8.0),
    }
    column = Column(ground=ground, top=ground, botm=botm, idomain=idomain)
    return Model(grid=grid, column=column, ground=ground, time=time, **(given | changes))


def fixed_head(cells, head, name="west_side", where="west", layer=0) -> FixedHead:
    """Heads (nper, n) or one per cell, m, on cells of one layer."""
    cells = np.asarray(cells, dtype=np.int64)
    return FixedHead(name, where, np.full(cells.size, layer), cells, np.atleast_2d(head))


def drain(cells, elevation, conductance=1e-3) -> Drain:
    cells = np.asarray(cells, dtype=np.int64)
    n = cells.size
    return Drain(np.zeros(n, dtype=int), cells, np.full(n, elevation), np.full(n, conductance))


def built(model: Model, scratch: Path, **runtime) -> Sim:
    """The simulation of the model, written on disk, with a tight closure."""
    closure = {"outer_dvclose": 1e-9, "inner_dvclose": 1e-10}
    options = mf6.Options(**closure | runtime)
    return mf6.build(model, options, Call.local(scratch))


def test_a_long_name_is_cut_to_16_characters_with_a_stable_hash():
    assert packages.safe_name("Demo mf6") == "demo_mf6"
    long = "a_very_long_model_name_for_modflow"
    assert len(packages.safe_name(long)) == 16
    assert packages.safe_name(long) == packages.safe_name(long) != packages.safe_name(long + "_2")


def test_the_files_hold_every_digit_of_a_vertex_in_lambert_93(scratch):
    model = small_model(origin=(352_123.123_456, 6_789_123.123_456))
    lines = (built(model, scratch).folder / "model.disv").read_text().splitlines()
    first = lines.index("BEGIN vertices") + 1
    rows = [line.split() for line in lines[first : first + len(model.grid.vertices)]]
    written = np.array([[float(x), float(y)] for _, x, y in rows])
    np.testing.assert_allclose(written, model.grid.vertices, rtol=1e-15)


def test_wells_walls_and_evaporation_are_read_back_as_the_model_gives_them(scratch):
    import flopy

    wall = Barrier("b", np.array([0]), np.array([1]), np.array([0]), np.array([1e-9]))
    model = small_model(
        wells=(Well("w", 0, 4, np.array([-1e-4])),),
        barriers=(wall,),
        evaporation=Evaporation(rate=np.full((1, 5), 2e-8), surface=np.full(5, 9.5), depth=1.5),
    )
    sim = built(model, scratch)
    gwf = flopy.mf6.MFSimulation.load(sim_ws=str(sim.folder), verbosity_level=0).get_model()
    wel = gwf.get_package("wel")
    assert [(r["cellid"], r["q"]) for r in wel.stress_period_data.get_data(0)] == [((0, 4), -1e-4)]
    assert wel.auto_flow_reduce.get_data() == pytest.approx(0.1)
    hfb = gwf.get_package("hfb").stress_period_data.get_data(0)
    assert [(r["cellid1"], r["cellid2"], r["hydchr"]) for r in hfb] == [((0, 0), (0, 1), 1e-9)]
    evta = gwf.get_package("evta")
    assert (evta.rate.get_data(0) == 2e-8).all() and (evta.surface.get_data(0) == 9.5).all()
    assert (evta.depth.get_data(0) == 1.5).all()


def test_the_vertical_conductivity_is_declared_or_comes_from_the_ratio(scratch):
    from_ratio = built(small_model(K_over_Kv=20.0), scratch).native["gwf"].npf.k33.get_data()
    np.testing.assert_allclose(from_ratio, 1e-4 / 20.0)
    declared = built(small_model(K33=np.full((1, 5), 3e-9)), scratch)
    np.testing.assert_allclose(declared.native["gwf"].npf.k33.get_data(), 3e-9)


def test_a_cell_that_two_heads_claim_has_one_row(scratch):
    sides = (fixed_head([0], [9.0]), fixed_head([0, 1], [7.0, 7.0], name="stream", where="top"))
    chd = built(small_model(boundaries=sides), scratch).native["gwf"].get_package("chd")
    rows = {r["cellid"]: r["head"] for r in chd.stress_period_data.get_data(0)}
    assert rows == {(0, 0): 7.0, (0, 1): 7.0}
    assert len(chd.stress_period_data.get_data(0)) == 2


def test_a_drain_sits_in_the_first_layer_that_has_a_thickness(scratch):
    """The first layer is pinched out on cell 2: its drain row keeps its rank, for the mover."""
    idomain = np.ones((2, 5), dtype=np.int32)
    idomain[0, 2] = -1
    drains = dataclasses.replace(drain(range(5), 9.0), layers=np.array([0, 0, 1, 0, 0]))
    model = small_model(nlay=2, idomain=idomain, boundaries=(drains,))
    rows = built(model, scratch).native["gwf"].get_package("drn").stress_period_data.get_data(0)
    assert [tuple(r["cellid"]) for r in rows] == [(0, 0), (0, 1), (1, 2), (0, 3), (0, 4)]


def test_a_period_is_written_only_when_its_values_change():
    rates = np.array([[1.0, 1.0], [1.0, 1.0], [1.0, 2.0], [1.0, 2.0], [0.0, 0.0]])
    assert packages.changing_periods(rates) == [0, 2, 4]
    written = packages.areal_rates(rates)
    assert (written[0], written[4]) == (1.0, 0.0)
    assert written[2].tolist() == [1.0, 2.0]


def test_the_raised_top_gives_one_thickness_and_the_well_keeps_its_threshold():
    ground, bottom = np.array([10.0, 12.0, 9.0]), np.array([5.0, 2.0, 5.0])
    top = packages.computational_top(ground, bottom, np.array([True, True, False]), 1e-3)
    assert (top - bottom).tolist() == [10.0, 10.0, 4.0]  # the last cell is not raised
    well = Well("w", 0, 0, np.array([-1.0]))
    fraction = packages.well_flow_reduce_fraction([well], ground, top, bottom, 0.1)
    # the pumping is reduced under a tenth of the 5 m of rock, whatever the raised top
    assert fraction * (top[0] - bottom[0]) == pytest.approx(0.1 * 5.0)


def test_the_recharge_skips_a_layer_without_thickness():
    assert packages.recharged_layer(np.array([[1, 0], [1, 1]])) is None
    assert packages.recharged_layer(np.array([[1, -1, -1], [1, 1, -1], [1, 1, 1]])).tolist() == [
        0,
        1,
        2,
    ]


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, False),
        ({"K22": np.full((1, 5), 1e-5)}, False),  # along the rows and the columns
        ({"K22": np.full((1, 5), 1e-5), "angles": {"angle1": np.full((1, 5), 90.0)}}, False),
        ({"K22": np.full((1, 5), 1e-5), "angles": {"angle1": np.full((1, 5), 30.0)}}, True),
        ({"angles": {"angle2": np.full((1, 5), 5.0)}}, True),
    ],
)
def test_xt3d_is_on_when_the_tensor_is_not_along_the_faces(changes, expected):
    model = small_model(**changes)
    assert packages.xt3d_enabled(model, mf6.Options()) is expected
    assert packages.xt3d_enabled(model, mf6.Options(xt3d=not expected)) is not expected


@pytest.mark.parametrize(("tilt_deg", "expected"), [(0.0, False), (20.0, False), (45.0, True)])
def test_xt3d_is_on_when_the_faces_are_crossed_far_from_the_right_angle(tilt_deg, expected):
    model = small_model()
    square = model.grid
    leaning = square.vertices + np.outer(square.vertices[:, 1], [np.tan(np.radians(tilt_deg)), 0.0])
    centres = np.array([leaning[cell].mean(axis=0) for cell in square.cells])
    grid = Grid(vertices=leaning, cells=square.cells, centres=centres, engine="msh")
    assert packages.xt3d_enabled(dataclasses.replace(model, grid=grid), mf6.Options()) is expected


def test_xt3d_follows_the_angle_and_the_share_of_the_options():
    square = small_model().grid
    leaning = square.vertices + np.outer(square.vertices[:, 1], [np.tan(np.radians(20.0)), 0.0])
    centres = np.array([leaning[cell].mean(axis=0) for cell in square.cells])
    grid = Grid(vertices=leaning, cells=square.cells, centres=centres, engine="msh")
    assert not packages.too_skewed(grid, FullGradient())
    assert packages.too_skewed(grid, FullGradient(skew_angle=10.0))


def test_switching_xt3d_off_on_a_tilted_tensor_warns(scratch):
    tilted = small_model(nlay=2, angles={"angle2": np.full((2, 5), 5.0)})
    with pytest.warns(UserWarning, match="xt3d = false"):
        built(tilted, scratch, xt3d=False)


def test_the_simple_preset_is_raised_for_the_matrices_it_cannot_solve():
    simple = {"complexity": "simple"}
    assert packages.ims_complexity(mf6.Options(**simple), xt3d=True) == "COMPLEX"
    assert packages.ims_complexity(mf6.Options(**simple), xt3d=False) == "MODERATE"
    assert packages.ims_complexity(mf6.Options(**simple, newton=False), xt3d=False) == "SIMPLE"


@pytest.mark.parametrize(
    ("options", "damped"),
    [
        ({}, (0, 0.7, 0.1)),
        ({"backtracking_number": 5, "matrix_solver": {"relaxation_theta": 0.6}}, (5, 0.6, 0.1)),
        ({"under_relaxation": "cooley"}, (0, None, None)),  # theta and kappa are numbers of dbd
        ({"complexity": "moderate"}, (None, None, None)),
        ({"newton": False}, (None, None, None)),
    ],
)
def test_a_newton_solve_is_damped_and_never_backtracks(scratch, options, damped):
    """The backtracking of COMPLEX kept 1 % of each step once the water table reached the drains."""
    built(small_model(), scratch, **options)
    text = next(scratch.rglob("*_gwf.ims")).read_text().lower().split()
    names = ("backtracking_number", "under_relaxation_theta", "under_relaxation_kappa")
    written = [float(text[text.index(name) + 1]) if name in text else None for name in names]
    assert tuple(written) == damped


def test_the_adaptive_step_starts_at_the_step_of_each_transient_period():
    rows = packages.ats_perioddata([10.0, 600.0], [1, 3], [True, False], mf6.Options())
    assert rows == [(1, 200.0, 60.0, 200.0, 1.0, 5.0)]


def test_a_cell_is_written_clockwise():
    square = np.array([[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]])
    assert packages.oriented(np.array([0, 1, 2, 3, -1]), square) == [0, 3, 2, 1]
    assert packages.oriented(np.array([0, 3, 2, 1]), square) == [0, 3, 2, 1]


def test_rewetting_is_written_without_newton_and_refused_with_it(scratch):
    with pytest.raises(SolverError) as refusal:
        built(small_model(), scratch, rewet=True)
    assert refusal.value.code == "E405"
    sim = built(small_model(), scratch, rewet=True, newton=False)
    assert "wetdry" in (sim.folder / "model.npf").read_text().lower()


def test_a_mesh_of_one_catchment_cell_is_refused_before_writing(scratch):
    import dataclasses

    model = small_model(ncol=1)
    model = dataclasses.replace(
        model, grid=dataclasses.replace(model.grid, engine="catchment", shape=None)
    )
    with pytest.raises(SolverError, match="catchment") as refusal:
        built(model, scratch)
    assert refusal.value.code == "E407"
    assert not list(scratch.rglob("*.disv"))


def test_a_path_too_long_for_windows_is_refused(scratch):
    short = built(small_model(), scratch).native["flopy"]
    long = built(small_model(), scratch.joinpath(*["d" * 60] * 4)).native["flopy"]
    packages.refuse_long_paths(short, windows=True)
    packages.refuse_long_paths(long, windows=False)
    with pytest.raises(SolverError, match="shorter folder") as refusal:
        packages.refuse_long_paths(long, windows=True)
    assert refusal.value.code == "E406"


def test_the_contract_exposes_the_forcings_a_function_may_change():
    from hydromodpy.solvers import check, forcing

    assert mf6.FORCINGS == forcing.FORCING_NAMES
    assert check(mf6) == []
