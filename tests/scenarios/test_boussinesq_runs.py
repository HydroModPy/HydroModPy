"""The Boussinesq solver on two whole oracle projects and four analytical cases.

The two project cases run the lot harness `run_rows` (the whole `pipeline.run.run`, then
compare on the run folder) and assert every solver-owned row ok: the heads, the budget
fields, the derived fields and the budgets, mass-balance and timeseries tables. The three
analytical cases of `data/boussinesq/boussinesq_local_validation.npz` (a copy of the v2 dump,
the v2 itself takes minutes to rebuild it) are rebuilt as target Models, solved in process,
and their heads are binned on the validation grid and compared with the oracle `fields.npz`
through `compare.compare` at the DIRECT tolerance of a boussinesq case. The seepage-limit
k_only case of `data/boussinesq/boussinesq_local_seepage_k_only.npz` is the row the local
engine used to fail on: it must run, stay within 1 cm of the oracle heads and within the
case tolerance on the analytical profile. All skipped when the oracle snapshot or the
harness is missing.
"""

from __future__ import annotations

import json
import re
import shutil
import sys
from pathlib import Path

import numpy as np
import pytest

NOTES = Path("/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21")
ORACLE = NOTES / "oracle"
HARNESS = NOTES / "work" / "L04" / "shared"
DATA = Path(__file__).parent / "data" / "boussinesq" / "boussinesq_local_validation.npz"

PROJECT_CASES = (
    "projects/island_boussinesq/boussinesq",
    "projects/regression_fast_boussinesq/simulation_regression_fast_boussinesq",
)

# The keys the boussinesq solver owns in a run folder; the pipeline writes the mesh and
# geographic arrays and a later lot writes the rest.
OWNED = re.compile(r"^fields/(head|budget/|derived/)|^tables/(budgets|mass_balance|timeseries)")

# The three analytical cases kept in the data npz, with the oracle case id of each.
VALIDATION_CASES = {
    "boussinesq_fixed_head_piecewise_k_1d": "boussinesq_fixed_head_piecewise_k_1d__boussinesq_local",
    "boussinesq_hillslope_recharge_step_interception_1d": (
        "boussinesq_hillslope_recharge_step_interception_1d__boussinesq_local"
    ),
    "linearized_unconfined_boundary_step_1d": (
        "linearized_unconfined_boundary_step_1d__boussinesq_local"
    ),
}

# The seepage-limit k_only case, one row: the local engine used to stop on E401 there.
# Its seepage face is ill-conditioned at the 1e-8 m3/s closure, so its heads are read
# against the oracle at the 1 cm objective and its analytical profile error against the
# tolerance of the case, not at the DIRECT tolerance of the rows above.
SEEPAGE_K_ONLY = {
    "dupuit_seepage_limit_1d__boussinesq_local_k_only": (
        Path(__file__).parent / "data" / "boussinesq" / "boussinesq_local_seepage_k_only.npz"
    ),
}
HEAD_LIMIT_M = 1.0e-2


def oracle_ready(case: str) -> bool:
    parts = case.split("/")
    snapshot = ORACLE / "cases" / parts[0] / parts[1]
    return snapshot.is_dir() and (HARNESS / "oracle_run.py").is_file()


@pytest.mark.parametrize("case", PROJECT_CASES)
def test_the_whole_run_matches_the_oracle(case: str, scratch):
    if not oracle_ready(case):
        pytest.skip(f"no oracle snapshot or harness for {case}")
    sys.path.insert(0, str(HARNESS))
    sys.path.insert(0, str(ORACLE))
    from oracle_run import LATER, run_rows

    rows, _result = run_rows(case, scratch)
    rows = [row for row in rows if not re.search(LATER, row.key)]
    owned = [row for row in rows if OWNED.search(row.key)]
    assert owned, f"{case}: no solver-owned row was compared"
    bad = [row for row in owned if row.status != "ok"]
    assert not bad, f"{case}: {len(bad)} owned rows not ok, first: {bad[0].key} ({bad[0].status})"


def _model_of_call(z, prefix: str, call: str):
    """A target Model from one captured v2 driver call of the data npz."""
    from hydromodpy.grid import Grid
    from hydromodpy.model import Model
    from hydromodpy.model.boundaries import FixedHead
    from hydromodpy.model.column import Column
    from hydromodpy.model.initial import HeadRule
    from hydromodpy.model.wells import Well
    from hydromodpy.time import TimeAxis

    mesh = z[f"{prefix}/{call}/mesh"].item()
    nodes = np.asarray(z[f"{prefix}/{call}/bundle_nodes"], dtype=float)
    cells = np.asarray(z[f"{prefix}/{call}/bundle_cells"], dtype=np.int64)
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
    lengths = np.asarray(z[f"{prefix}/{call}/period_lengths"], dtype=float)
    nper = int(lengths.size)
    start = np.datetime64("2000-01-01T00:00:00")
    time = TimeAxis(
        start=start,
        ends=start + np.cumsum(lengths).astype("timedelta64[s]"),
        steady=np.asarray(z[f"{prefix}/{call}/steady"], dtype=bool),
        nstp=np.asarray(z[f"{prefix}/{call}/nstp"], dtype=int),
        tsmult=np.ones(nper),
        dated=True,
    )
    rch = np.asarray(z[f"{prefix}/{call}/recharge"], dtype=float)
    recharge = np.broadcast_to(rch[:, None], (nper, n)).copy() if rch.ndim == 1 else rch.copy()
    wells_arr = np.asarray(z[f"{prefix}/{call}/wells"], dtype=float)
    wells = tuple(
        Well(name=f"w{int(i)}", layer=0, cell=int(i), rate=np.ascontiguousarray(wells_arr[:, i]))
        for i in np.flatnonzero(np.abs(wells_arr).sum(axis=0) > 0.0)
    )
    prescribed = np.asarray(z[f"{prefix}/{call}/prescribed"], dtype=float)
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
        initial=HeadRule("custom", float(z[f"{prefix}/{call}/ic_value"])),
        boundaries=boundaries,
        wells=wells,
    )
    opts = json.loads(str(z[f"{prefix}/{call}/options"]))
    opts["exchange_mesh"] = None
    from hydromodpy.solvers import boussinesq as bq

    return model, bq.Options(**opts), mesh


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


@pytest.mark.parametrize("prefix", sorted(VALIDATION_CASES), ids=sorted(VALIDATION_CASES))
def test_an_analytical_case_matches_the_oracle(prefix: str, scratch):
    case_id = VALIDATION_CASES[prefix]
    case_dir = ORACLE / "cases" / "validation" / case_id
    if not case_dir.is_dir() or not DATA.is_file():
        pytest.skip("no oracle snapshot or no data npz")
    sys.path.insert(0, str(ORACLE))
    import compare

    from hydromodpy.call import Call
    from hydromodpy.solvers import boussinesq as bq
    from hydromodpy.solvers import solve

    with np.load(DATA, allow_pickle=True) as z:
        model, options, mesh = _model_of_call(z, prefix, "call0")
    call = Call.local(scratch)
    sim = solve(model, "boussinesq", options, call, build_only=True)
    sim = bq.run(sim)
    heads = np.asarray(sim.native["heads"], dtype=float)
    we = _bin_on_the_validation_grid(heads, mesh, case_id)
    rows = compare.compare(
        case_dir,
        {"fields": {"derived/watertable_elevation": we}},
        groups=("fields",),
        keys="watertable_elevation",
    )
    bad = [row for row in rows if row.status != "ok"]
    assert not bad, f"{case_id}: {bad[0].key} {bad[0].status} max_abs={bad[0].max_abs:.3g}"


@pytest.mark.parametrize("case_id", sorted(SEEPAGE_K_ONLY), ids=sorted(SEEPAGE_K_ONLY))
def test_the_seepage_k_only_case_converges_and_matches_the_case_tolerance(case_id: str, scratch):
    data = SEEPAGE_K_ONLY[case_id]
    case_dir = ORACLE / "cases" / "validation" / case_id
    if not case_dir.is_dir() or not data.is_file():
        pytest.skip("no oracle snapshot or no data npz")
    sys.path.insert(0, str(ORACLE))
    import compare

    from hydromodpy.call import Call
    from hydromodpy.solvers import boussinesq as bq
    from hydromodpy.solvers import solve

    prefix = case_id
    with np.load(data, allow_pickle=True) as z:
        calls = sorted({k.split("/")[1] for k in z.files if k.count("/") == 2})
        model, options, mesh = _model_of_call(z, prefix, calls[-1])
    call = Call.local(scratch)
    sim = solve(model, "boussinesq", options, call, build_only=True)
    sim = bq.run(sim)  # this case raised E401 before the continuation fallback
    heads = np.asarray(sim.native["heads"], dtype=float)
    we = _bin_on_the_validation_grid(heads, mesh, case_id)
    oracle = np.load(case_dir / "fields.npz")["derived|watertable_elevation"]
    gap = float(np.abs(we - oracle).max())
    assert gap <= HEAD_LIMIT_M, f"{case_id}: heads {gap:.3g} m from the oracle"

    # the analytical profile error, through compare.analytical_check, within the
    # tolerance of the case; the case keeps the profile under 'analytical_head_profile',
    # so the check runs on a scratch copy of the case with the key it reads
    manifest = json.loads((case_dir / "manifest.json").read_text())
    tol = manifest["case_tolerances"]["seepage_limit"]["head_profile_max_abs_error"]
    out = manifest["case_metadata"]["output"]
    shape = out["expected_shape_by_solver"]["boussinesq_local"]
    ny, nx = int(shape[0]), int(shape[1])
    profile = we[0].reshape(ny, nx).mean(axis=0)
    fake = scratch / "analytical_case"
    fake.mkdir(parents=True, exist_ok=True)
    shutil.copy(case_dir / "manifest.json", fake / "manifest.json")
    comp = dict(np.load(case_dir / "comparison.npz"))
    comp["analytical_profile"] = comp.pop("analytical_head_profile")
    np.savez(fake / "comparison.npz", **comp)
    ana = compare.analytical_check(fake, profile)
    assert ana["max_abs_error"] <= tol, (
        f"{case_id}: analytical max_abs_error={ana['max_abs_error']:.3g} > {tol:.3g}"
    )
