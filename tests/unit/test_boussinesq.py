"""Unit tests of the 2D Boussinesq solver: Dupuit analytical law, Jacobian, conservation, refusals.

Verifies the finite-volume Boussinesq solver against:
- the closed-form 1D steady Dupuit parabola h(x)^2 = h0^2 + R (L^2 - x^2) / K;
- central finite differences of the residual for the analytical Jacobian;
- global mass conservation on steady, transient, multi-period steady and steady-start runs;
- the fixed head of a shared cell and the conductance of the surface drain;
- monotonicity of head with recharge (Hypothesis property test);
- solver refusals with their error class and code.
"""

from __future__ import annotations

import dataclasses
import importlib.util
from pathlib import Path

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from hydromodpy.call import Call
from hydromodpy.errors import SolverError
from hydromodpy.grid import Grid, geometry
from hydromodpy.model import Model
from hydromodpy.model.boundaries import Drain, FixedHead
from hydromodpy.model.column import Column
from hydromodpy.model.initial import HeadRule, SteadyStart, SteadyStateStrategy
from hydromodpy.model.wells import Well
from hydromodpy.solvers import solve
from hydromodpy.solvers.boussinesq import flow as bq
from hydromodpy.solvers.boussinesq.balance import Step, jacobian, residual
from hydromodpy.time import TimeAxis

DAY_S = 86400.0
DUPUIT_BAR_RMSE_M = 1.4e-4
DUPUIT_BAR_MAX_M = 2.2e-4
ENGINE_PARITY_M = 1.0e-3

NODES_6 = np.array([[0, 0], [1, 0], [2, 0], [3, 0], [0, 1], [1, 1], [2, 1], [3, 1]], dtype=float)
CELLS_6 = np.array(
    [[0, 1, 5], [0, 5, 4], [1, 2, 6], [1, 6, 5], [2, 3, 7], [2, 7, 6]], dtype=np.int64
)


def _triangle_strip(nx: int, ny: int, dx: float, dy: float) -> Grid:
    """Alternating-diagonal right-triangle strip covering [0, nx*dx] x [0, ny*dy]."""
    xs = np.arange(nx + 1, dtype=float) * dx
    ys = np.arange(ny + 1, dtype=float) * dy
    vertices = np.array([(x, y) for y in ys for x in xs], dtype=float)
    cells = []
    stride = nx + 1
    for j in range(ny):
        for i in range(nx):
            bl = j * stride + i
            br = bl + 1
            tl = bl + stride
            tr = tl + 1
            if (i + j) % 2 == 0:
                cells.extend([[bl, br, tr], [bl, tr, tl]])
            else:
                cells.extend([[bl, br, tl], [br, tr, tl]])
    cells_arr = np.asarray(cells, dtype=np.int64)
    bare = Grid(
        vertices=vertices, cells=cells_arr, centres=vertices.mean(axis=0), engine="triangle"
    )
    return Grid(
        vertices=vertices,
        cells=cells_arr,
        centres=geometry(bare).area_centroids,
        engine="triangle",
    )


def dupuit_strip_model(
    *,
    nx: int = 40,
    ny: int = 2,
    dx: float = 10.0,
    k_val: float = 1.0e-4,
    recharge: float = 2.0e-8,
    east_head: float = 5.0,
    steady: tuple[bool, ...] = (True,),
    recharge_by_period: tuple[float, ...] | None = None,
    initial=None,
) -> tuple[Model, np.ndarray]:
    """1D strip with no-flow west divide (x=0) and fixed-head east outlet (x=nx*dx)."""
    grid = _triangle_strip(nx, ny, dx, dx)
    n = grid.n_cells
    top = np.full(n, 25.0)
    botm = np.zeros((1, n))
    column = Column(ground=top, top=top, botm=botm, idomain=np.ones((1, n), dtype=np.int64))
    nper = len(steady)
    start = np.datetime64("2000-01-01T00:00:00")
    ends = start + (np.arange(1, nper + 1) * int(10 * DAY_S)).astype("timedelta64[s]")
    time = TimeAxis(
        start=start,
        ends=ends,
        steady=np.asarray(steady, dtype=bool),
        nstp=np.ones(nper, dtype=np.int64),
        tsmult=np.ones(nper, dtype=float),
    )
    rates = recharge_by_period if recharge_by_period is not None else (recharge,) * nper
    rch = np.stack([np.full(n, r, dtype=float) for r in rates])

    # East-boundary cells are the triangles sharing an edge on x = nx * dx.
    length_x = nx * dx
    verts_x = grid.vertices[grid.cells, 0]
    east_cells = np.flatnonzero(np.sum(np.isclose(verts_x, length_x), axis=1) == 2).astype(np.int64)
    boundaries = (
        FixedHead(
            name="east",
            where="east",
            layers=np.zeros(east_cells.size, dtype=np.int64),
            cells=east_cells,
            head=np.full((nper, east_cells.size), east_head, dtype=float),
        ),
    )
    model = Model(
        grid=grid,
        column=column,
        ground=top,
        K=np.full((1, n), k_val, dtype=float),
        K33=None,
        Sy=np.full((1, n), 0.2, dtype=float),
        Ss=None,
        time=time,
        recharge=rch,
        initial=initial if initial is not None else HeadRule("custom", east_head),
        boundaries=boundaries,
    )
    return model, east_cells


def small_model(nlay: int = 1, well_layer: int = 0) -> Model:
    """Six-triangle 3 m x 1 m strip with west Dirichlet side and one pumping well."""
    bare = Grid(vertices=NODES_6, cells=CELLS_6, centres=NODES_6.mean(axis=0), engine="triangle")
    grid = Grid(
        vertices=NODES_6, cells=CELLS_6, centres=geometry(bare).area_centroids, engine="triangle"
    )
    n = grid.n_cells
    top = np.full(n, 10.0)
    column = Column(
        ground=top, top=top, botm=np.zeros((nlay, n)), idomain=np.ones((nlay, n), dtype=np.int64)
    )
    time = TimeAxis(
        start=np.datetime64("2000-01-01T00:00:00"),
        ends=np.array([np.datetime64("2000-01-02T00:00:00")]),
        steady=np.array([True]),
        nstp=np.array([1]),
        tsmult=np.array([1.0]),
    )
    k = np.full((1, n), 1.0e-4)
    k[0, 2] = 5.0e-4
    return Model(
        grid=grid,
        column=column,
        ground=top,
        K=k,
        K33=None,
        Sy=np.full((1, n), 0.2),
        Ss=None,
        time=time,
        recharge=np.full((1, n), 1.0e-8),
        initial=HeadRule("custom", 5.0),
        boundaries=(
            FixedHead(
                name="west",
                where="west",
                layers=np.zeros(2, dtype=np.int64),
                cells=np.array([0, 1]),
                head=np.array([[8.0, 8.0]]),
            ),
        ),
        wells=(Well(name="w", layer=well_layer, cell=3, rate=np.array([-1.0e-4])),),
    )


def _closure(assembly, mesh: bq.Mesh, step: Step, head: np.ndarray, dt: float | None) -> float:
    """Global mass-balance gap (m3/s): sources - sinks - Dirichlet outflow - storage change.

    A fixed-head cell stores nothing in the balance: its outflow is what crosses its faces.
    """
    area = mesh.area
    sources = float((area * assembly.recharge).sum() + assembly.wells.sum())
    sinks = float(assembly.drain_flux.sum() + (area * assembly.excess_rate).sum())
    dirichlet = float(assembly.prescribed_flux.sum())
    storage = 0.0
    if dt is not None:
        vol = area * mesh.Sy * np.maximum(head - mesh.z_bot, 0.0)
        vol_prev = area * mesh.Sy * np.maximum(step.head_prev - mesh.z_bot, 0.0)
        free = ~np.isfinite(step.prescribed)
        storage = float((vol - vol_prev)[free].sum() / dt)
    return sources - sinks - dirichlet - storage


_ENGINES = [
    pytest.param(name, marks=pytest.mark.petsc) if name == "petsc" else name
    for name in sorted(bq.NEWTON_ENGINES)
    if name != "petsc" or importlib.util.find_spec("petsc4py") is not None
]


@pytest.mark.parametrize("engine", _ENGINES)
def test_steady_1d_dupuit_matches_closed_form_and_engines_agree(engine: str) -> None:
    """1D unconfined flow with recharge matches h^2 = h0^2 + R (L^2 - x^2) / K within the bar."""
    k_val, r_val, h0 = 1.0e-4, 2.0e-8, 5.0
    model, east_cells = dupuit_strip_model(k_val=k_val, recharge=r_val, east_head=h0)
    call = Call.local(Path(__file__).parent)
    opts = bq.Options(engine=engine, tolerance_flux=1.0e-12)
    sim = solve(model, "boussinesq", opts, call)
    head = sim.native["heads"][0]

    # Boundary head sits at the centroid of the east Dirichlet triangles (x_e = L - dx/3).
    cx = model.grid.centres[:, 0]
    x_e = float(np.mean(cx[east_cells]))
    free = np.ones(model.grid.n_cells, dtype=bool)
    free[east_cells] = False
    exact = np.sqrt(h0**2 + r_val * np.maximum(x_e**2 - cx**2, 0.0) / k_val)
    err = np.abs(head[free] - exact[free])
    rmse = float(np.sqrt(np.mean(err**2)))
    assert rmse <= DUPUIT_BAR_RMSE_M
    assert float(err.max()) <= DUPUIT_BAR_MAX_M

    ref_sim = solve(model, "boussinesq", bq.Options(engine="local", tolerance_flux=1.0e-12), call)
    assert float(np.abs(head - ref_sim.native["heads"][0]).max()) <= ENGINE_PARITY_M


def test_analytical_jacobian_matches_central_finite_difference() -> None:
    """Semi-analytic Jacobian matches central finite differences of residual on free and BC cells."""
    model = small_model()
    call = Call.local(Path(__file__).parent)
    sim = solve(model, "boussinesq", bq.Options(), call, build_only=True)
    nat = sim.native
    mesh = nat["mesh"]
    step = bq.step_of(nat["forcing"], 0, None, nat["head0"], nat["runtime"].radius)
    head = nat["head0"].copy()
    head[2], head[4] = 7.5, 3.0

    data, rows, cols = jacobian(mesh, step, head)
    dense = np.zeros((mesh.n, mesh.n), dtype=float)
    np.add.at(dense, (rows, cols), data)
    eps = 1.0e-6
    fd = np.zeros_like(dense)
    for j in range(mesh.n):
        bump = np.zeros(mesh.n)
        bump[j] = eps
        fd[:, j] = (residual(mesh, step, head + bump) - residual(mesh, step, head - bump)) / (
            2.0 * eps
        )
    scale = np.maximum(np.abs(fd).max(axis=0), 1.0e-30)
    assert np.abs(dense - fd).max() < 1.0e-8
    assert (np.abs(dense - fd) / scale).max() < 1.0e-6


@pytest.mark.parametrize("dt", [None, DAY_S], ids=["steady", "transient"])
def test_one_step_closes_global_mass_balance(dt: float | None) -> None:
    """A converged steady or transient step closes global mass balance to solver tolerance."""
    model = small_model()
    call = Call.local(Path(__file__).parent)
    sim = solve(model, "boussinesq", bq.Options(), call, build_only=True)
    nat = sim.native
    mesh = nat["mesh"]
    step = bq.step_of(nat["forcing"], 0, dt, nat["head0"], nat["runtime"].radius)
    rt = bq.runtime_of(bq.Options(), "local")
    res = bq.NEWTON_ENGINES["local"](mesh, step, nat["head0"], rt)
    assert res.converged
    free = ~np.isfinite(step.prescribed)
    gap = abs(_closure(res.assembly, mesh, step, res.head, dt))
    assert gap <= float(np.abs(res.assembly.flow_residual[free]).sum()) + 1.0e-15


def test_transient_run_closes_mass_balance_across_periods() -> None:
    """Multi-period transient run with SteadyStart conserves mass over every period."""
    model, _ = dupuit_strip_model(
        nx=12,
        ny=1,
        steady=(False, False, False),
        recharge_by_period=(1.0e-8, 3.0e-8, 0.5e-8),
        initial=SteadyStart(SteadyStateStrategy()),
    )
    call = Call.local(Path(__file__).parent)
    sim = solve(model, "boussinesq", bq.Options(), call)
    nat = sim.native
    mesh = nat["mesh"]
    history = np.vstack([nat["start"], nat["heads"]])
    dts = nat["lengths"]
    for kper, asm in enumerate(nat["fluxes"]):
        step = bq.step_of(
            nat["forcing"], kper, float(dts[kper]), history[kper], nat["runtime"].radius
        )
        gap = abs(_closure(asm, mesh, step, history[kper + 1], float(dts[kper])))
        scale = float((mesh.area * asm.recharge).sum()) + abs(float(asm.prescribed_flux.sum()))
        assert gap <= 1.0e-7 * max(scale, 1.0)


def test_multi_period_all_steady_solves_every_period() -> None:
    """When all periods are steady with varying recharge, every period reaches its own equilibrium."""
    model, _ = dupuit_strip_model(
        nx=10, ny=1, steady=(True, True), recharge_by_period=(1.0e-8, 4.0e-8)
    )
    sim = solve(model, "boussinesq", bq.Options(), Call.local(Path(__file__).parent))
    heads = sim.native["heads"]
    assert heads.shape[0] == 2
    assert float(heads[1].max()) > float(heads[0].max()) + 0.1


@settings(max_examples=8, deadline=None)
@given(
    r_low=st.floats(min_value=1.0e-9, max_value=2.0e-8),
    delta_r=st.floats(min_value=2.0e-9, max_value=2.0e-8),
)
def test_higher_recharge_raises_dupuit_divide_head(r_low: float, delta_r: float) -> None:
    """Monotonicity: strictly higher recharge yields strictly higher head at the divide."""
    call = Call.local(Path(__file__).parent)
    m1, _ = dupuit_strip_model(nx=10, ny=1, recharge=r_low)
    m2, _ = dupuit_strip_model(nx=10, ny=1, recharge=r_low + delta_r)
    h1 = solve(m1, "boussinesq", bq.Options(), call).native["heads"][0]
    h2 = solve(m2, "boussinesq", bq.Options(), call).native["heads"][0]
    assert float(h2.max()) > float(h1.max())


@pytest.mark.parametrize("sea_first", [True, False], ids=["sea_listed_first", "sea_listed_last"])
def test_the_sea_holds_a_cell_it_shares_with_a_side(sea_first: bool) -> None:
    """A sea at 1 m and a side at 9 m claim one cell: its head is 1 m, in either order."""
    model = small_model()
    cell = np.array([0])
    layer = np.zeros(1, dtype=np.int64)
    sea = FixedHead("ocean", "top", layer, cell, np.array([[1.0]]))
    side = FixedHead("west_side", "west side", layer, cell, np.array([[9.0]]))
    rows = (sea, side) if sea_first else (side, sea)
    shared = dataclasses.replace(model, boundaries=rows, wells=())
    sim = solve(shared, "boussinesq", bq.Options(), Call.local(Path(__file__).parent))
    assert sim.native["heads"][0, 0] == pytest.approx(1.0, abs=1.0e-9)


_CELL_AREA_M2 = 0.5  # every triangle of `small_model`


@pytest.mark.parametrize(
    ("conductance", "open_top"),
    [
        pytest.param(None, False, id="no_drain_boundary"),
        pytest.param(np.array([1.0, 1.0, 5.0, 1.0, 1.0, 1.0]) * 1.0e-4, False, id="derived_1m"),
        pytest.param(np.array([1.0, 1.0, 5.0, 1.0, 1.0, 1.0]) * 0.25e-4, False, id="derived_4m"),
        pytest.param(np.full(6, 3.0e-3), True, id="set_by_the_user"),
        pytest.param(np.array([0.0, 1.0, 5.0, 1.0, 1.0, 1.0]) * 1.0e-4, False, id="filled_sink"),
    ],
)
def test_drain_conductance_and_open_top(conductance, open_top: bool) -> None:
    """A derived drain K A / b keeps the ground as a bound, a configured one does not."""
    model = small_model()
    if conductance is not None:
        conductance = conductance * _CELL_AREA_M2
        drain = Drain(np.zeros(6, np.int64), np.arange(6), model.column.top, conductance)
        model = dataclasses.replace(model, boundaries=(*model.boundaries, drain))
    mesh = bq.mesh_of(model)
    got, is_open = bq.drain_by_period(model, mesh, 1)
    expected = mesh.K * mesh.area / bq.SEEPAGE_BED_M if conductance is None else conductance
    np.testing.assert_allclose(got[0], expected, rtol=1.0e-12)
    assert bool(is_open[0]) is open_top


def test_a_cell_without_a_drain_row_takes_the_bed_of_the_others() -> None:
    """Rows of K A / 4 m on four cells: the two other cells drain through K A / 4 m too."""
    model = small_model()
    covered = np.arange(4)
    given = np.array([1.0, 1.0, 5.0, 1.0]) * 0.25e-4 * _CELL_AREA_M2
    drain = Drain(np.zeros(4, np.int64), covered, model.column.top[covered], given)
    model = dataclasses.replace(model, boundaries=(*model.boundaries, drain))
    mesh = bq.mesh_of(model)
    got, is_open = bq.drain_by_period(model, mesh, 1)
    np.testing.assert_allclose(got[0, covered], given, rtol=1.0e-12)
    np.testing.assert_allclose(got[0, 4:], mesh.K[4:] * mesh.area[4:] / 4.0, rtol=1.0e-12)
    assert not is_open[0]


def _large_model() -> Model:
    """Triangle mesh exceeding DENSE_ENGINE_MAX_CELLS (400 cells)."""
    grid = _triangle_strip(20, 11, 10.0, 10.0)  # 440 triangles
    assert grid.n_cells > bq.DENSE_ENGINE_MAX_CELLS
    n = grid.n_cells
    top = np.full(n, 10.0)
    time = TimeAxis(
        start=np.datetime64("2000-01-01T00:00:00"),
        ends=np.array([np.datetime64("2000-01-02T00:00:00")]),
        steady=np.array([True]),
        nstp=np.array([1]),
        tsmult=np.array([1.0]),
    )
    return Model(
        grid=grid,
        column=Column(
            ground=top, top=top, botm=np.zeros((1, n)), idomain=np.ones((1, n), dtype=np.int64)
        ),
        ground=top,
        K=np.full((1, n), 1.0e-4),
        K33=None,
        Sy=np.full((1, n), 0.2),
        Ss=None,
        time=time,
        recharge=np.full((1, n), 1.0e-8),
        initial=HeadRule("custom", 5.0),
    )


def _model_with_nan_k() -> Model:
    model = small_model()
    return dataclasses.replace(model, K=np.full_like(model.K, np.nan))


def _transient_without_sy() -> Model:
    model, _ = dupuit_strip_model(nx=4, ny=1, steady=(False,))
    return dataclasses.replace(model, Sy=None)


def _well_series_of_two_periods() -> Model:
    well = Well(name="w", layer=0, cell=3, rate=np.array([-1.0e-4, 0.0]))
    return dataclasses.replace(small_model(), wells=(well,))


@pytest.mark.parametrize(
    ("builder", "options", "code"),
    [
        pytest.param(lambda: small_model(nlay=2), bq.Options(), "E407", id="layered"),
        pytest.param(lambda: small_model(well_layer=1), bq.Options(), "E407", id="well_layer_1"),
        pytest.param(_large_model, bq.Options(engine="local"), "E407", id="dense_over_limit"),
        pytest.param(
            small_model,
            bq.Options(surface="vi_obstacle"),
            "E407",
            id="petsc_surface_on_local",
        ),
        pytest.param(_model_with_nan_k, bq.Options(), "E405", id="non_finite_k"),
        pytest.param(_transient_without_sy, bq.Options(), "E405", id="transient_no_sy"),
        pytest.param(_well_series_of_two_periods, bq.Options(), "E405", id="well_series_length"),
    ],
)
def test_refusals_raise_expected_solver_error_code(builder, options: bq.Options, code: str) -> None:
    """Every unsupported feature or missing property raises SolverError with its code."""
    with pytest.raises(SolverError) as caught:
        solve(builder(), "boussinesq", options, Call.local(Path(__file__).parent), build_only=True)
    assert caught.value.code == code


@pytest.mark.skipif(
    importlib.util.find_spec("petsc4py") is not None,
    reason="petsc4py is installed; missing-petsc refusal applies to hmp_cible only",
)
def test_petsc_backend_is_refused_without_petsc4py() -> None:
    with pytest.raises(SolverError) as caught:
        solve(
            small_model(),
            "boussinesq",
            bq.Options(engine="petsc"),
            Call.local(Path(__file__).parent),
            build_only=True,
        )
    assert caught.value.code == "E407"
