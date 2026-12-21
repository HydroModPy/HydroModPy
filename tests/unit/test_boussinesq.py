"""The Boussinesq numerical core on a six-triangle mesh, and the refusals of its adapter.

The mesh is the 3 m x 1 m strip of six triangles of two node rows. The residual and the
semi-analytic Jacobian are checked against a central finite difference, one steady and one
transient step close their mass balance, the three engines of `NEWTON_ENGINES` solve the same small
case to equal heads, and the refusals of `boussinesq.build` raise the v2 wording.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.call import Call
from hydromodpy.errors import SolverError
from hydromodpy.grid import Grid, geometry
from hydromodpy.model import Model
from hydromodpy.model.boundaries import FixedHead
from hydromodpy.model.column import Column
from hydromodpy.model.initial import HeadRule
from hydromodpy.model.wells import Well
from hydromodpy.solvers import boussinesq as bq
from hydromodpy.solvers import solve
from hydromodpy.solvers._boussinesq_jacobian import Step, jacobian, residual
from hydromodpy.time import TimeAxis

NODES = np.array([[0, 0], [1, 0], [2, 0], [3, 0], [0, 1], [1, 1], [2, 1], [3, 1]], dtype=float)
CELLS = np.array([[0, 1, 5], [0, 5, 4], [1, 2, 6], [1, 6, 5], [2, 3, 7], [2, 7, 6]], dtype=np.int64)
TOP = 10.0
WELL_RATE = -1.0e-4
RECHARGE = 1.0e-8
WEST_HEAD = 8.0


def small_model(nlay: int = 1, well_layer: int = 0) -> Model:
    """The six-triangle strip: a west Dirichlet side, one well, one steady period."""
    bare = Grid(vertices=NODES, cells=CELLS, centres=NODES.mean(axis=0), engine="triangle")
    grid = Grid(
        vertices=NODES, cells=CELLS, centres=geometry(bare).area_centroids, engine="triangle"
    )
    n = grid.n_cells
    top = np.full(n, TOP)
    botm = np.zeros((nlay, n))
    column = Column(ground=top, top=top, botm=botm, idomain=np.ones((nlay, n), dtype=np.int64))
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
        recharge=np.full((1, n), RECHARGE),
        initial=HeadRule("custom", 5.0),
        boundaries=(
            FixedHead(
                name="west",
                where="west",
                layers=np.zeros(2, dtype=np.int64),
                cells=np.array([0, 1]),
                head=np.array([[WEST_HEAD, WEST_HEAD]]),
            ),
        ),
        wells=(Well(name="w", layer=well_layer, cell=3, rate=np.array([WELL_RATE])),),
    )


def built_step(model: Model, options: bq.Options, dt: float | None):
    """The built Sim of the small case and its first Step."""
    call = Call.local(Path(__file__).parent)
    sim = solve(model, "boussinesq", options, call, build_only=True)
    nat = sim.native
    forcing = nat["forcing"]
    step = Step(
        recharge=np.asarray(forcing["recharge"][0], dtype=float),
        wells=np.asarray(forcing["wells"][0], dtype=float),
        prescribed=np.asarray(forcing["prescribed"][0], dtype=float),
        drain=np.asarray(forcing["drain"][0], dtype=float),
        dt=dt,
        head_prev=np.asarray(nat["head0"], dtype=float),
        radius=float(nat["radius"]),
    )
    return sim, step


def test_jacobian_matches_a_finite_difference_of_the_residual():
    model = small_model()
    sim, step = built_step(model, bq.Options(), None)
    mesh = sim.native["mesh"]
    head = np.asarray(sim.native["head0"], dtype=float).copy()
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


def _closure(assembly, mesh: bq.Mesh, step: Step, head: np.ndarray, dt: float | None) -> float:
    """The gap of the global balance: sources + Dirichlet exchange - sinks - storage."""
    area = mesh.area
    sources = float((area * assembly.recharge).sum() + assembly.wells.sum())
    sinks = float(assembly.drain_flux.sum() + (area * assembly.excess_rate).sum())
    dirichlet = float(assembly.prescribed_flux.sum())
    storage = 0.0
    if dt is not None:
        volume = area * mesh.Sy * np.maximum(head - mesh.z_bot, 0.0)
        volume_prev = area * mesh.Sy * np.maximum(step.head_prev - mesh.z_bot, 0.0)
        storage = float((volume - volume_prev).sum() / dt)
    return sources - sinks - dirichlet - storage


@pytest.mark.parametrize("dt", [None, 86400.0], ids=["steady", "transient"])
def test_one_step_closes_its_mass_balance(dt):
    model = small_model()
    sim, step = built_step(model, bq.Options(), dt)
    mesh = sim.native["mesh"]
    rt = bq.runtime_of(bq.Options(), "local")
    result = bq.NEWTON_ENGINES["local"](
        mesh, step, np.asarray(sim.native["head0"], dtype=float), rt
    )
    assert result.converged
    free = ~np.isfinite(step.prescribed)
    assert np.abs(result.assembly.flow_residual[free]).max() <= rt.tol
    # the global balance closes up to the residual left on the free cells
    gap = abs(_closure(result.assembly, mesh, step, result.head, dt))
    assert gap <= float(np.abs(result.assembly.flow_residual[free]).sum()) + 1.0e-15


_ENGINES = sorted(bq.NEWTON_ENGINES)
if importlib.util.find_spec("petsc4py") is None:
    # the petsc engine refuses E407 without petsc4py; test_boussinesq_petsc covers it
    # under hmp_petsc, and the refusal itself is asserted below
    _ENGINES = [name for name in _ENGINES if name != "petsc"]


@pytest.mark.parametrize("engine", _ENGINES, ids=_ENGINES)
def test_every_engine_solves_the_same_small_case(engine):
    model = small_model()
    sim, step = built_step(model, bq.Options(), None)
    mesh = sim.native["mesh"]
    rt = bq.runtime_of(bq.Options(), engine)
    result = bq.NEWTON_ENGINES[engine](mesh, step, np.asarray(sim.native["head0"], dtype=float), rt)
    assert result.converged, result.reason
    reference = bq.NEWTON_ENGINES["local"](
        mesh, step, np.asarray(sim.native["head0"], dtype=float), rt
    )
    assert np.abs(result.head - reference.head).max() <= 1.0e-8


def test_a_layered_model_is_refused_with_the_v2_wording():
    call = Call.local(Path(__file__).parent)
    with pytest.raises(SolverError) as caught:
        solve(small_model(nlay=2), "boussinesq", bq.Options(), call, build_only=True)
    assert caught.value.code == "E407"
    assert (
        "solver.backend = 'boussinesq' solves one layer over the whole aquifer, and the "
        "column builds 2 layer(s)" in str(caught.value)
    )


@pytest.mark.skipif(
    importlib.util.find_spec("petsc4py") is not None,
    reason="petsc4py is present, the petsc backend runs; the refusal is for hmp_cible",
)
def test_the_petsc_backend_is_refused_until_the_petsc_job():
    call = Call.local(Path(__file__).parent)
    with pytest.raises(SolverError) as caught:
        solve(small_model(), "boussinesq", bq.Options(backend="petsc"), call, build_only=True)
    assert caught.value.code == "E407"
    assert "needs the PETSc engines" in str(caught.value)


def test_a_dense_engine_over_its_cell_limit_is_refused():
    call = Call.local(Path(__file__).parent)
    nx = 21  # 20 x 20 squares, two triangles each: 800 cells
    xs = np.arange(nx, dtype=float)
    vertices = np.array([(x, y) for y in xs for x in xs])
    cells = []
    for j in range(nx - 1):
        for i in range(nx - 1):
            a = j * nx + i
            cells += [[a, a + 1, a + nx + 1], [a, a + nx + 1, a + nx]]
    grid = Grid(
        vertices=vertices,
        cells=np.asarray(cells, dtype=np.int64),
        centres=vertices.mean(axis=0).reshape(1, 2).repeat(len(cells), axis=0),
        engine="triangle",
    )
    n = grid.n_cells
    assert n > bq.DENSE_ENGINE_MAX_CELLS
    top = np.full(n, TOP)
    model = Model(
        grid=grid,
        column=Column(
            ground=top, top=top, botm=np.zeros((1, n)), idomain=np.ones((1, n), dtype=np.int64)
        ),
        ground=top,
        K=np.full((1, n), 1.0e-4),
        K33=None,
        Sy=np.full((1, n), 0.2),
        Ss=None,
        time=TimeAxis(
            start=np.datetime64("2000-01-01T00:00:00"),
            ends=np.array([np.datetime64("2000-01-02T00:00:00")]),
            steady=np.array([True]),
            nstp=np.array([1]),
            tsmult=np.array([1.0]),
        ),
        recharge=np.full((1, n), RECHARGE),
        initial=HeadRule("custom", 5.0),
    )
    with pytest.raises(SolverError) as caught:
        solve(model, "boussinesq", bq.Options(backend="local"), call, build_only=True)
    assert caught.value.code == "E407"
    assert f"at most {bq.DENSE_ENGINE_MAX_CELLS} cells" in str(caught.value)


def test_a_well_on_another_layer_is_refused():
    call = Call.local(Path(__file__).parent)
    with pytest.raises(SolverError) as caught:
        solve(small_model(well_layer=1), "boussinesq", bq.Options(), call, build_only=True)
    assert caught.value.code == "E407"
    assert "targets layer=1" in str(caught.value)
