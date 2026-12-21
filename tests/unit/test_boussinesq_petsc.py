"""The PETSc engines of the Boussinesq solver.

One row per `surface_interaction_model` on the steady strip of one analytical case,
compared with its oracle fields at the DIRECT tolerance; the two drying cases of the
v2 PETSc tests (`REF/tests/.../test_boussinesq_drying_petsc.py`) ported to the engine
call on a hand-built mesh; and the E407 refusals of the adapter. The PETSc rows are
skipped when petsc4py is missing (the hmp_cible build runs this file too); the refusal
rows run in every environment.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.call import Call
from hydromodpy.errors import SolverError
from hydromodpy.grid import Grid
from hydromodpy.model import Model
from hydromodpy.model.boundaries import FixedHead
from hydromodpy.model.column import Column
from hydromodpy.model.initial import HeadRule
from hydromodpy.solvers import _boussinesq_petsc as bp
from hydromodpy.solvers import boussinesq as bq
from hydromodpy.solvers import solve
from hydromodpy.solvers._boussinesq_jacobian import Mesh, Step
from hydromodpy.time import TimeAxis

NOTES = Path("/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21")
ORACLE = NOTES / "oracle"
DATA = (
    Path(__file__).parent.parent
    / "scenarios"
    / "data"
    / "boussinesq"
    / "boussinesq_local_validation.npz"
)
PREFIX = "boussinesq_fixed_head_piecewise_k_1d"
CASE = "boussinesq_fixed_head_piecewise_k_1d__boussinesq"
SURFACES = ["regularized_partition", "complementarity", "vi_obstacle", "ts_vi_obstacle"]

HAS_PETSC = importlib.util.find_spec("petsc4py") is not None
needs_petsc = pytest.mark.skipif(
    not HAS_PETSC, reason="petsc4py is missing, run this file under hmp_petsc"
)


def _strip_model(z) -> tuple[Model, dict]:
    """The target Model of one captured v2 driver call of the data npz."""
    from hydromodpy.model.wells import Well

    call = "call0"
    mesh = z[f"{PREFIX}/{call}/mesh"].item()
    nodes = np.asarray(z[f"{PREFIX}/{call}/bundle_nodes"], dtype=float)
    cells = np.asarray(z[f"{PREFIX}/{call}/bundle_cells"], dtype=np.int64)
    n = int(mesh["cell_area_m2"].size)
    centres = np.column_stack([mesh["cell_centroid_x_m"], mesh["cell_centroid_y_m"]])
    grid = Grid(vertices=nodes, cells=cells, centres=centres, engine="triangle")
    top = np.asarray(mesh["z_top_m"], dtype=float)
    column = Column(
        ground=top,
        top=top,
        botm=np.asarray(mesh["z_bottom_m"], dtype=float)[None, :],
        idomain=np.ones((1, n), dtype=np.int64),
    )
    lengths = np.asarray(z[f"{PREFIX}/{call}/period_lengths"], dtype=float)
    nper = int(lengths.size)
    start = np.datetime64("2000-01-01T00:00:00")
    time = TimeAxis(
        start=start,
        ends=start + np.cumsum(lengths).astype("timedelta64[s]"),
        steady=np.asarray(z[f"{PREFIX}/{call}/steady"], dtype=bool),
        nstp=np.asarray(z[f"{PREFIX}/{call}/nstp"], dtype=int),
        tsmult=np.ones(nper),
        dated=True,
    )
    rch = np.asarray(z[f"{PREFIX}/{call}/recharge"], dtype=float)
    recharge = np.broadcast_to(rch[:, None], (nper, n)).copy() if rch.ndim == 1 else rch.copy()
    wells_arr = np.asarray(z[f"{PREFIX}/{call}/wells"], dtype=float)
    wells = tuple(
        Well(name=f"w{int(i)}", layer=0, cell=int(i), rate=np.ascontiguousarray(wells_arr[:, i]))
        for i in np.flatnonzero(np.abs(wells_arr).sum(axis=0) > 0.0)
    )
    prescribed = np.asarray(z[f"{PREFIX}/{call}/prescribed"], dtype=float)
    cells_p = np.flatnonzero(np.isfinite(prescribed).any(axis=0)).astype(np.int64)
    boundaries = (
        FixedHead(
            name="dirichlet",
            where="west",
            layers=np.zeros(cells_p.size, dtype=np.int64),
            cells=cells_p,
            head=np.ascontiguousarray(prescribed[:, cells_p]),
        ),
    )
    model = Model(
        grid=grid,
        column=column,
        ground=top,
        K=np.asarray(mesh["hydraulic_conductivity_m_s"], dtype=float)[None, :],
        K33=None,
        Sy=np.asarray(mesh["storage_coefficient"], dtype=float)[None, :],
        Ss=None,
        time=time,
        recharge=recharge,
        initial=HeadRule("custom", float(z[f"{PREFIX}/{call}/ic_value"])),
        boundaries=boundaries,
        wells=wells,
    )
    return model, mesh


def _bin_on_the_validation_grid(heads: np.ndarray, mesh: dict, case_id: str) -> np.ndarray:
    """Mean of the triangle heads per bin of the (ny, nx) validation grid of the case."""
    manifest = json.loads((ORACLE / "cases" / "validation" / case_id / "manifest.json").read_text())
    out = manifest["case_metadata"]["output"]
    solver = case_id.split("__", 1)[1]
    shape = None
    for key in ("expected_shape_by_solver", "expected_spatial_shape_by_solver"):
        by_solver = out.get(key, {})
        shape = by_solver.get(solver) or by_solver.get("boussinesq_local")
        if shape:
            break
    shape = shape or out.get("expected_spatial_shape") or out["expected_shape"]
    ny, nx = int(shape[0]), int(shape[1])
    xmin, xmax = float(mesh["node_x_m"].min()), float(mesh["node_x_m"].max())
    ymin, ymax = float(mesh["node_y_m"].min()), float(mesh["node_y_m"].max())
    col = np.clip(
        ((np.asarray(mesh["cell_centroid_x_m"]) - xmin) / ((xmax - xmin) / nx)).astype(int),
        0,
        nx - 1,
    )
    row = np.clip(
        ((np.asarray(mesh["cell_centroid_y_m"]) - ymin) / ((ymax - ymin) / ny)).astype(int),
        0,
        ny - 1,
    )
    idx = row * nx + col
    counts = np.bincount(idx, minlength=ny * nx)
    assert counts.min() > 0
    return np.stack(
        [np.bincount(idx, weights=h, minlength=ny * nx) / counts for h in heads]
    ).reshape(heads.shape[0], ny * nx)


@needs_petsc
@pytest.mark.parametrize("surface", SURFACES, ids=SURFACES)
def test_each_surface_model_matches_the_oracle(surface: str, scratch) -> None:
    case_dir = ORACLE / "cases" / "validation" / CASE
    if not DATA.is_file() or not case_dir.is_dir():
        pytest.skip("no data npz or no oracle snapshot")
    with np.load(DATA, allow_pickle=True) as z:
        model, mesh = _strip_model(z)
    options = bq.Options(backend="petsc", surface_interaction_model=surface)
    sim = solve(model, "boussinesq", options, Call.local(scratch), build_only=True)
    sim = bq.run(sim)
    heads = np.asarray(sim.native["heads"], dtype=float)
    we = _bin_on_the_validation_grid(heads, mesh, CASE)
    ref = np.load(case_dir / "fields.npz")["derived|watertable_elevation"]
    if we.shape[0] == ref.shape[0] + 1:
        we = we[1:]
    assert we.shape == ref.shape
    assert np.allclose(we, ref, rtol=1e-8, atol=1e-12)


def _runtime(tol: float, max_iterations: int) -> bq.Runtime:
    """The petsc runtime of the complementarity engine with the v2 test tolerances."""
    return bq.Runtime(
        engine="petsc",
        tol=tol,
        tol_state=1.0e-9,
        max_iterations=max_iterations,
        min_damping=1.0e-4,
        petsc=bp.PetscSettings(surface="complementarity"),
    )


def _derived_drain(mesh: Mesh) -> np.ndarray:
    """The conductance a cell takes when no Drain boundary is configured."""
    return mesh.K * mesh.area / mesh.bed


@needs_petsc
def test_single_cell_pumping_activates_the_lower_obstacle() -> None:
    mesh = Mesh(
        area=np.array([1.0]),
        centres=np.zeros((1, 2)),
        z_top=np.array([2.0]),
        z_bot=np.array([0.0]),
        K=np.array([1.0]),
        Sy=np.array([0.2]),
        ea=np.zeros(0, dtype=np.int64),
        eb=np.zeros(0, dtype=np.int64),
        length=np.zeros(0),
        dist=np.zeros(0),
        dist_mid_a=np.zeros(0),
        dist_mid_b=np.zeros(0),
        bed=1.0,
    )
    step = Step(
        recharge=np.zeros(1),
        wells=np.array([-0.01]),
        prescribed=np.full(1, np.nan),
        drain=_derived_drain(mesh),
        dt=10.0,
        head_prev=np.array([0.1]),
        radius=0.05,
    )
    result = bp.solve_step(mesh, step, np.array([0.1]), _runtime(1.0e-10, 30))
    assert result.converged
    assert result.residual_norm <= 1.0e-10
    np.testing.assert_allclose(result.head, mesh.z_bot, atol=1.0e-12)
    np.testing.assert_allclose(result.dry_deficit, [0.008], atol=1.0e-12)
    np.testing.assert_allclose(result.assembly.excess_rate, [0.0], atol=1.0e-12)


@needs_petsc
def test_steep_sloping_hillslope_zero_recharge_dries_then_rewets() -> None:
    n = 8
    z_bot = np.linspace(20.0, 0.0, n)
    ea = np.arange(n - 1, dtype=np.int64)
    mesh = Mesh(
        area=np.full(n, 100.0),
        centres=np.column_stack([np.arange(n) * 10.0 + 5.0, np.zeros(n)]),
        z_top=z_bot + 1.5,
        z_bot=z_bot,
        K=np.full(n, 1.0e-3),
        Sy=np.full(n, 0.2),
        ea=ea,
        eb=ea + 1,
        length=np.full(n - 1, 10.0),
        dist=np.full(n - 1, 10.0),
        dist_mid_a=np.full(n - 1, 5.0),
        dist_mid_b=np.full(n - 1, 5.0),
        bed=1.0,
    )
    drain = _derived_drain(mesh)
    prescribed = np.full(n, np.nan)
    prescribed[-1] = z_bot[-1]
    rt = _runtime(1.0e-8, 80)

    def step_of(head: np.ndarray, dt: float, recharge: float) -> Step:
        return Step(
            recharge=np.full(n, recharge),
            wells=np.zeros(n),
            prescribed=prescribed,
            drain=drain,
            dt=dt,
            head_prev=head,
            radius=0.05,
        )

    head = z_bot + 1.0
    first = bp.solve_step(mesh, step_of(head, 30.0 * 86400.0, 0.0), head.copy(), rt)
    assert first.converged
    assert np.max(first.head - z_bot) < 0.1
    assert np.count_nonzero(first.dry_deficit > 1.0e-12) >= 1

    second = bp.solve_step(mesh, step_of(first.head, 30.0 * 86400.0, 0.0), first.head.copy(), rt)
    assert second.converged
    assert second.residual_norm <= 1.0e-8
    assert np.min(second.head - z_bot) >= -1.0e-8
    assert np.max(second.head - z_bot) < np.max(first.head - z_bot)
    assert np.count_nonzero(second.dry_deficit > 1.0e-12) >= 3
    assert second.dry_deficit[-1] == pytest.approx(0.0)

    rewet = bp.solve_step(
        mesh, step_of(second.head, 10.0 * 86400.0, 2.0e-6), second.head.copy(), rt
    )
    assert rewet.converged
    assert rewet.residual_norm <= 1.0e-8
    assert np.max(rewet.head - z_bot) > 0.5
    assert np.count_nonzero(rewet.dry_deficit > 1.0e-12) == 0


NODES = np.array([[0, 0], [1, 0], [2, 0], [3, 0], [0, 1], [1, 1], [2, 1], [3, 1]], dtype=float)
CELLS = np.array([[0, 1, 5], [0, 5, 4], [1, 2, 6], [1, 6, 5], [2, 3, 7], [2, 7, 6]], dtype=np.int64)


def _tiny_model() -> Model:
    """The six-triangle 3 m x 1 m strip with a west Dirichlet side, one steady period."""
    from hydromodpy.grid import geometry

    bare = Grid(vertices=NODES, cells=CELLS, centres=NODES.mean(axis=0), engine="triangle")
    grid = Grid(
        vertices=NODES, cells=CELLS, centres=geometry(bare).area_centroids, engine="triangle"
    )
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
        boundaries=(
            FixedHead(
                name="west",
                where="west",
                layers=np.zeros(2, dtype=np.int64),
                cells=np.array([0, 1]),
                head=np.array([[8.0, 8.0]]),
            ),
        ),
    )


def test_an_engine_the_dict_does_not_hold_is_refused() -> None:
    options = bq.Options.model_construct(backend="quantum")
    with pytest.raises(SolverError) as caught:
        solve(
            _tiny_model(), "boussinesq", options, Call.local(Path(__file__).parent), build_only=True
        )
    assert caught.value.code == "E407"
    assert "is not an engine of this build" in str(caught.value)


def test_a_petsc_surface_model_on_another_engine_is_refused() -> None:
    options = bq.Options(surface_interaction_model="vi_obstacle")
    with pytest.raises(SolverError) as caught:
        solve(
            _tiny_model(), "boussinesq", options, Call.local(Path(__file__).parent), build_only=True
        )
    assert caught.value.code == "E407"
    assert "runs only on the petsc engine" in str(caught.value)
