"""Unit tests of the PETSc Boussinesq engines: Dupuit parity, obstacle drying, refusals.

Runs under `hmp_petsc` (PETSc rows skip automatically when `petsc4py` is absent; refusal
rows run in every environment):
- All four PETSc surface models match the closed-form 1D Dupuit parabola within the
  validation bar and agree with the SciPy/local engine within 1e-3 m.
- Transient mass balance closes and PETSc agrees with local within 1e-3 m.
- Single-cell pumping activates the lower obstacle with exact dry deficit conservation.
- A steep sloping hillslope dries under zero recharge and rewets under positive recharge.
- Invalid surface / TS-adapt combinations raise `SolverError` with code `E407`.
"""

from __future__ import annotations

import dataclasses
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
from hydromodpy.solvers import solve
from hydromodpy.solvers.boussinesq import flow as bq
from hydromodpy.solvers.boussinesq import petsc as bp
from hydromodpy.solvers.boussinesq.balance import Mesh, Step
from hydromodpy.store import MemoryStore
from hydromodpy.time import TimeAxis

SURFACES = ("regularized_partition", "complementarity", "vi_obstacle", "ts_vi_obstacle")
DAY_S = 86400.0
DUPUIT_BAR_MAX_M = 2.2e-4
ENGINE_PARITY_M = 1.0e-3

HAS_PETSC = importlib.util.find_spec("petsc4py") is not None
without_petsc = pytest.mark.skipif(
    not HAS_PETSC, reason="petsc4py not installed; run under hmp_petsc"
)


def needs_petsc(test):
    """Mark `petsc`, which the nightly workflow selects, and skip where it is missing."""
    return pytest.mark.petsc(without_petsc(test))


def _dupuit_strip(
    *,
    nx: int = 20,
    ny: int = 2,
    dx: float = 10.0,
    k_val: float = 1.0e-4,
    recharge: float = 2.0e-8,
    east_head: float = 5.0,
    steady: tuple[bool, ...] = (True,),
) -> tuple[Model, np.ndarray]:
    """Self-contained alternating-diagonal 1D triangle strip for analytical and parity tests."""
    xs = np.arange(nx + 1, dtype=float) * dx
    ys = np.arange(ny + 1, dtype=float) * dx
    vertices = np.array([(x, y) for y in ys for x in xs], dtype=float)
    cells = []
    stride = nx + 1
    for j in range(ny):
        for i in range(nx):
            bl = j * stride + i
            br, tl, tr = bl + 1, bl + stride, bl + stride + 1
            if (i + j) % 2 == 0:
                cells.extend([[bl, br, tr], [bl, tr, tl]])
            else:
                cells.extend([[bl, br, tl], [br, tr, tl]])
    cells_arr = np.asarray(cells, dtype=np.int64)
    bare = Grid(
        vertices=vertices, cells=cells_arr, centres=vertices.mean(axis=0), engine="triangle"
    )
    grid = Grid(
        vertices=vertices, cells=cells_arr, centres=geometry(bare).area_centroids, engine="triangle"
    )
    n = grid.n_cells
    nper = len(steady)
    top = np.full(n, 25.0)
    start = np.datetime64("2000-01-01T00:00:00")
    ends = start + (np.arange(1, nper + 1) * int(10 * DAY_S)).astype("timedelta64[s]")
    time = TimeAxis(
        start=start,
        ends=ends,
        steady=np.asarray(steady, dtype=bool),
        nstp=np.ones(nper, dtype=np.int64),
        tsmult=np.ones(nper, dtype=float),
    )
    verts_x = grid.vertices[grid.cells, 0]
    east_cells = np.flatnonzero(np.sum(np.isclose(verts_x, nx * dx), axis=1) == 2).astype(np.int64)
    model = Model(
        grid=grid,
        column=Column(
            ground=top, top=top, botm=np.zeros((1, n)), idomain=np.ones((1, n), dtype=np.int64)
        ),
        ground=top,
        K=np.full((1, n), k_val, dtype=float),
        K33=None,
        Sy=np.full((1, n), 0.2, dtype=float),
        Ss=None,
        time=time,
        recharge=np.full((nper, n), recharge, dtype=float),
        initial=HeadRule("custom", east_head),
        boundaries=(
            FixedHead(
                name="east",
                where="east",
                layers=np.zeros(east_cells.size, dtype=np.int64),
                cells=east_cells,
                head=np.full((nper, east_cells.size), east_head, dtype=float),
            ),
        ),
    )
    return model, east_cells


@needs_petsc
@pytest.mark.parametrize("surface", SURFACES, ids=SURFACES)
def test_petsc_surface_models_match_dupuit_and_scipy_engine(surface: str, scratch) -> None:
    """Every PETSc surface model matches Dupuit closed form and agrees with local within 1e-3 m."""
    k_val, r_val, h0 = 1.0e-4, 2.0e-8, 5.0
    model, east_cells = _dupuit_strip(nx=40, ny=2, k_val=k_val, recharge=r_val, east_head=h0)
    call = Call.local(scratch)
    petsc_sim = solve(
        model,
        "boussinesq",
        bq.Options(engine="petsc", surface=surface, tolerance_flux=1.0e-12),
        call,
    )
    local_sim = solve(model, "boussinesq", bq.Options(engine="local", tolerance_flux=1.0e-12), call)
    head_petsc = petsc_sim.native["heads"][0]
    head_local = local_sim.native["heads"][0]

    cx = model.grid.centres[:, 0]
    x_e = float(np.mean(cx[east_cells]))
    free = np.ones(model.grid.n_cells, dtype=bool)
    free[east_cells] = False
    exact = np.sqrt(h0**2 + r_val * np.maximum(x_e**2 - cx**2, 0.0) / k_val)
    assert float(np.abs(head_petsc[free] - exact[free]).max()) <= DUPUIT_BAR_MAX_M
    assert float(np.abs(head_petsc - head_local).max()) <= ENGINE_PARITY_M


@needs_petsc
@pytest.mark.parametrize("surface", ("regularized_partition", "complementarity", "vi_obstacle"))
def test_transient_petsc_matches_local_engine_within_1mm(surface: str, scratch) -> None:
    """Transient PETSc engines agree with the local SciPy engine within 1e-3 m."""
    model, _ = _dupuit_strip(nx=12, ny=1, steady=(False, False), recharge=3.0e-8)
    call = Call.local(scratch)
    petsc_sim = solve(
        model,
        "boussinesq",
        bq.Options(engine="petsc", surface=surface, tolerance_flux=1.0e-12),
        call,
    )
    local_sim = solve(model, "boussinesq", bq.Options(engine="local", tolerance_flux=1.0e-12), call)
    assert (
        float(np.abs(petsc_sim.native["heads"] - local_sim.native["heads"]).max())
        <= ENGINE_PARITY_M
    )


def _petsc_runtime(tol: float, max_iterations: int) -> bq.Runtime:
    """Complementarity PETSc Runtime for direct step-level obstacle tests."""
    opts = bq.Options(
        engine="petsc",
        surface="complementarity",
        tolerance_flux=tol,
        max_iterations=max_iterations,
    )
    return bq.runtime_of(opts, "petsc")


def _derived_drain(mesh: Mesh) -> np.ndarray:
    return mesh.K * mesh.area / 1.0


@needs_petsc
def test_single_cell_pumping_activates_lower_obstacle_exactly() -> None:
    """Pumping faster than available storage pins head at z_bot with exact dry deficit."""
    mesh = Mesh(
        area=np.array([1.0]),
        z_top=np.array([2.0]),
        z_bot=np.array([0.0]),
        K=np.array([1.0]),
        Sy=np.array([0.2]),
        ea=np.zeros(0, dtype=np.int64),
        eb=np.zeros(0, dtype=np.int64),
        length=np.zeros(0),
        dist=np.zeros(0),
    )
    # Available storage flux: A * Sy * (h0 - z_bot) / dt = 1 * 0.2 * 0.1 / 10 = 0.002 m3/s.
    # Pumping is 0.01 m3/s, so exact dry deficit rate is 0.01 - 0.002 = 0.008 m/s.
    step = Step(
        recharge=np.zeros(1),
        wells=np.array([-0.01]),
        prescribed=np.full(1, np.nan),
        drain=_derived_drain(mesh),
        dt=10.0,
        head_prev=np.array([0.1]),
        radius=0.05,
    )
    res = bp.solve_step(mesh, step, np.array([0.1]), _petsc_runtime(1.0e-10, 30))
    assert res.converged
    np.testing.assert_allclose(res.head, mesh.z_bot, atol=1.0e-12)
    np.testing.assert_allclose(res.assembly.dry_deficit, [0.008], atol=1.0e-12)
    np.testing.assert_allclose(res.assembly.excess_rate, [0.0], atol=1.0e-12)


def _hillslope() -> Mesh:
    """Eight cells of a steep bed falling from 20 m to 0 m, 1.5 m of aquifer."""
    n = 8
    z_bot = np.linspace(20.0, 0.0, n)
    ea = np.arange(n - 1, dtype=np.int64)
    return Mesh(
        area=np.full(n, 100.0),
        z_top=z_bot + 1.5,
        z_bot=z_bot,
        K=np.full(n, 1.0e-3),
        Sy=np.full(n, 0.2),
        ea=ea,
        eb=ea + 1,
        length=np.full(n - 1, 10.0),
        dist=np.full(n - 1, 10.0),
    )


def _hillslope_step(mesh: Mesh, head: np.ndarray, days: float, recharge: float) -> Step:
    """A transient step of the hillslope, the foot held on the bed."""
    prescribed = np.full(mesh.n, np.nan)
    prescribed[-1] = mesh.z_bot[-1]
    return Step(
        recharge=np.full(mesh.n, recharge),
        wells=np.zeros(mesh.n),
        prescribed=prescribed,
        drain=_derived_drain(mesh),
        dt=days * DAY_S,
        head_prev=head,
        radius=0.05,
    )


@needs_petsc
def test_steep_hillslope_dries_under_zero_recharge_then_rewets() -> None:
    """Zero recharge activates lower obstacle on a steep hillslope; recharge rewets all cells."""
    mesh = _hillslope()
    z_bot = mesh.z_bot
    rt = _petsc_runtime(1.0e-8, 80)

    head = z_bot + 1.0
    s1 = bp.solve_step(mesh, _hillslope_step(mesh, head, 30.0, 0.0), head, rt)
    assert s1.converged and np.count_nonzero(s1.assembly.dry_deficit > 1.0e-12) >= 1

    s2 = bp.solve_step(mesh, _hillslope_step(mesh, s1.head, 30.0, 0.0), s1.head, rt)
    assert s2.converged
    assert np.min(s2.head - z_bot) >= -1.0e-8
    assert np.max(s2.head - z_bot) < np.max(s1.head - z_bot)
    assert np.count_nonzero(s2.assembly.dry_deficit > 1.0e-12) >= 3
    assert s2.assembly.dry_deficit[-1] == pytest.approx(0.0)

    rewet = bp.solve_step(mesh, _hillslope_step(mesh, s2.head, 10.0, 2.0e-6), s2.head, rt)
    assert rewet.converged
    assert np.max(rewet.head - z_bot) > 0.5
    assert np.count_nonzero(rewet.assembly.dry_deficit > 1.0e-12) == 0


@needs_petsc
def test_regularized_partition_solves_rows_emptied_by_dry_cells() -> None:
    """Drying twice leaves dry cells among dry cells, a singular Jacobian that still solves."""
    mesh = _hillslope()
    opts = bq.Options(
        engine="petsc",
        surface="regularized_partition",
        tolerance_flux=1.0e-8,
        max_iterations=80,
    )
    rt = bq.runtime_of(opts, "petsc")
    head = mesh.z_bot + 1.0
    for _ in range(2):
        result = bp.solve_step(mesh, _hillslope_step(mesh, head, 30.0, 0.0), head, rt)
        assert result.converged
        head = result.head
    assert np.count_nonzero(head <= mesh.z_bot + 1.0e-9) >= 3


@pytest.mark.parametrize(
    ("options", "code"),
    [
        pytest.param(bq.Options(surface="vi_obstacle"), "E407", id="petsc_surface_on_auto"),
    ],
)
def test_petsc_option_refusals(options: bq.Options, code: str) -> None:
    model, _ = _dupuit_strip(nx=4, ny=1)
    with pytest.raises(SolverError) as caught:
        solve(model, "boussinesq", options, Call.local(Path(__file__).parent), build_only=True)
    assert caught.value.code == code


@needs_petsc
@pytest.mark.parametrize("surface", ["complementarity", "vi_obstacle"])
def test_the_budget_closes_on_the_water_a_dry_cell_can_give(surface: str, scratch) -> None:
    """A well asks 0.05 m3/s of a triangle that the recharge of the strip cannot feed."""
    model, _ = _dupuit_strip(recharge=1.0e-9)
    asked = Well(name="w", layer=0, cell=3, rate=np.array([-0.05]))
    model = dataclasses.replace(model, wells=(asked,))
    options = bq.Options(engine="petsc", surface=surface)
    with pytest.warns(UserWarning, match="dry cells lack .* m3/s in period 1"):
        sim = solve(model, "boussinesq", options, Call.local(scratch))
    store = MemoryStore()
    bq.read(sim, store)
    assert abs(store.tables["mass_balance"]["percent_error"].iloc[0]) < 0.01
    well, lack = (store.fields[f"budget_{t}"].sum() for t in ("well", "dry_deficit"))
    assert well == pytest.approx(-0.05, abs=1e-6)  # stored in single precision
    assert 0.0 < well + lack + 0.05 < 0.05  # some water is pumped, less than asked


@needs_petsc
def test_a_run_whose_wells_are_fed_writes_no_deficit(scratch) -> None:
    model, _ = _dupuit_strip()
    options = bq.Options(engine="petsc", surface="complementarity")
    store = MemoryStore()
    bq.read(solve(model, "boussinesq", options, Call.local(scratch)), store)
    assert "budget_dry_deficit" not in store.fields
