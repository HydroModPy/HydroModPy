"""Validation grid: play one analytical case across every compatible solver and mesh.

For each case in ``cases/`` and every compatible ``(solver, mesh)`` pair from
``hydromodpy.solvers.SOLVERS``, this module solves the model at reference cell size ``h``
and at ``h / 2`` (in metres) and computes the empirical convergence order:

    p = log2(e_h / e_{h/2})

on the case's primary head error (m). When both errors lie below the solver-closure floor
``EXACT_FLOOR_M`` (scheme algebraically exact on the case), ``order`` is ``None``. Each
run is written to ``HMP_TEST_SCRATCH_ROOT/validation_grid/<case>__<label>.json`` with its
errors at ``h`` and ``h / 2``, convergence order, reference errors and declared tolerances
from ``validation_bar.json``. All inputs and outputs are in SI units (m, s, m/s).
"""

from __future__ import annotations

import importlib.util
import json
import os
import platform
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

from flow_helpers import NOTES, solver_binary  # noqa: E402

from hydromodpy.call import Call  # noqa: E402
from hydromodpy.grid import Grid  # noqa: E402
from hydromodpy.model import Model  # noqa: E402
from hydromodpy.solvers import SOLVERS, solve  # noqa: E402

BAR_FILE = NOTES / "oracle" / "validation_bar.json"
BAR = json.loads(BAR_FILE.read_text(encoding="utf-8"))

LABELS = {
    ("modflow6", "regular"): "modflow6",
    ("modflow6", "triangle"): "modflow6_irregular_tri",
    ("modflow6", "voronoi"): "modflow6_voronoi",
    ("modflow_nwt", "regular"): "modflow_nwt",
    ("boussinesq", "triangle"): "boussinesq_local",
}

TOLERANCE_KEYS = {
    ("head_profile", "rmse"): "rms_error",
    ("head_profile", "max_abs_error"): "max_error",
    ("head_profile", "row_spread"): "row_spread",
    ("radial_profile", "rmse"): "rms_error",
    ("radial_profile", "max_abs_error"): "max_error",
    ("radial_profile", "azimuthal_spread"): "azimuthal_spread",
    ("space_time", "rmse"): "space_time_rmse",
    ("space_time", "max_abs_error"): "space_time_max_error",
    ("space_time", "row_spread"): "row_spread",
    ("final_profile", "rmse"): "final_profile_rmse",
    ("final_profile", "max_abs_error"): "final_profile_max_error",
}

# Head error floor (m) below which a scheme is exact to solver closure.
EXACT_FLOOR_M = 1.0e-7
# Cross-row Krylov noise floor (m) for a 2D MODFLOW 6 strip at dvclose = 1e-8 m.
MF6_STRIP_SPREAD_FLOOR_M = 1.0e-6

# MODERATE uses BCGS + ILU(0), avoiding ILUT stagnation on XT3D triangle meshes.
MF6_RUNTIME = dict(
    mf6_ims_complexity="MODERATE",
    mf6_outer_dvclose=1e-8,
    mf6_inner_dvclose=1e-9,
    mf6_inner_rclose=1e-9,
    mf6_outer_maximum=500,
    mf6_inner_maximum=500,
)
# Tight absolute closures for small-recharge strips (float32-safe headtol).
NWT_TOLERANCES = dict(headtol=1e-7, fluxtol=1e-9)
# Fine 1 m triangles carry ~6e-8 m3/s recharge per cell; 1e-12 m3/s prevents early exit.
BOUSSINESQ_TOLERANCES = dict(tol_residual_inf=1e-12, tol_state_update_inf=1e-10)


@dataclass(frozen=True)
class Case:
    """One analytical validation case in SI units (m, s)."""

    id: str
    needs: frozenset[str]
    h: float
    primary: str
    build: Callable[[float, str], Model]
    errors: Callable[[Grid, float, np.ndarray, np.ndarray], dict[str, float]]
    slow: bool = False


@dataclass(frozen=True)
class Variant:
    """One compatible ``(solver, mesh)`` pair with its bar label and availability."""

    solver: str
    mesh: str
    label: str
    options: object
    missing: str | None = None


def head_series(sim) -> tuple[np.ndarray, np.ndarray]:
    """Return period-end ``(times_s, heads)`` of layer 0, shape ``(nper, n_cells)`` in s and m."""
    native = sim.native
    heads = np.asarray(native["heads"], dtype=float)
    if heads.ndim == 3:
        times = np.asarray(native["times"], dtype=float)
        layer0 = heads[:, 0, :]
        nstp = np.asarray(sim.model.time.nstp, dtype=int)
        if layer0.shape[0] == int(nstp.sum()) and layer0.shape[0] > nstp.size:
            end_idx = np.cumsum(nstp) - 1
            return times[end_idx], layer0[end_idx]
        return times, layer0
    elapsed = np.asarray(native["elapsed"], dtype=float)
    times = elapsed[1:] if heads.shape[0] == elapsed.size - 1 else elapsed
    return times, heads


def play(case: Case, variant: Variant, scratch: Path) -> dict:
    """Run ``(case, variant)`` at ``h`` and ``h / 2``, write JSON and return the summary."""
    rows = []
    for h in (case.h, case.h / 2.0):
        model = case.build(h, variant.mesh)
        call = Call.local(scratch / f"{case.id}__{variant.label}_{h:g}")
        sim = solve(model, variant.solver, variant.options, call)
        times, heads = head_series(sim)
        rows.append(
            {
                "case": case.id,
                "solver": variant.solver,
                "mesh": variant.mesh,
                "label": variant.label,
                "h": h,
                "errors": case.errors(model.grid, h, times, heads),
            }
        )
    e_h, e_h2 = rows[0]["errors"][case.primary], rows[1]["errors"][case.primary]
    exact_at_closure = e_h <= EXACT_FLOOR_M and e_h2 <= EXACT_FLOOR_M
    order = None if exact_at_closure else float(np.log2(e_h / max(e_h2, 1e-30)))
    payload = {
        **rows[0],
        "errors_h2": rows[1]["errors"],
        "order": order,
        "bar": bar_errors(case.id, variant.label),
        "tolerances": bar_tolerances(case.id, variant.label, variant.solver),
    }
    root = os.environ.get("HMP_TEST_SCRATCH_ROOT")
    folder = (Path(root) if root else scratch) / "validation_grid"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{case.id}__{variant.label}.json").write_text(
        json.dumps(payload, indent=1, sort_keys=True), encoding="utf-8"
    )
    return payload


def bar_errors(case_id: str, label: str) -> dict[str, float]:
    """Return reference measured errors (m) for ``case_id__label``, or empty dict if absent."""
    entry = BAR.get(f"{case_id}__{label}")
    return dict(entry["errors"]) if entry else {}


def bar_tolerances(case_id: str, label: str, solver: str = "") -> dict[str, float]:
    """Return declared error tolerances (m) from ``validation_bar.json`` for ``case_id__label``."""
    entry = BAR.get(f"{case_id}__{label}")
    if not entry:
        return {}
    out: dict[str, float] = {}
    for section, values in entry.get("tolerances", {}).items():
        if section == "doc" or not isinstance(values, dict):
            continue
        for key, limit in values.items():
            mapped = TOLERANCE_KEYS.get((section, key))
            if mapped is not None:
                out[mapped] = float(limit)
    # Unstructured MODFLOW 6 strips solve full 2D meshes, so spread reflects Krylov closure.
    if solver == "modflow6" and "row_spread" in out:
        out["row_spread"] = max(out["row_spread"], MF6_STRIP_SPREAD_FLOOR_M)
    return out


def variants(case: Case, *, available_only: bool = False) -> list[Variant]:
    """Return every compatible ``(solver, mesh)`` variant for ``case`` from ``SOLVERS``."""
    out: list[Variant] = []
    for name, module in SOLVERS.items():
        if module.KIND != "flow" or not set(case.needs) <= set(module.SUPPORTS):
            continue
        for mesh in sorted(module.MESHES):
            label = LABELS.get((name, mesh))
            if label is None:
                continue
            if name == "modflow6":
                from hydromodpy.solvers import mf6

                missing = None if solver_binary("mf6").is_file() else "mf6 binary is missing"
                opt = mf6.Options(name="grid", runtime=mf6.Runtime(**MF6_RUNTIME))
                out.append(Variant(name, mesh, label, opt, missing))
            elif name == "modflow_nwt":
                from hydromodpy.solvers import nwt

                missing = None if solver_binary("mfnwt").is_file() else "mfnwt binary is missing"
                opt = nwt.Options(
                    name="grid", runtime=nwt.Runtime(nwt=nwt.NwtOptions(**NWT_TOLERANCES))
                )
                out.append(Variant(name, mesh, label, opt, missing))
            elif name == "boussinesq":
                from hydromodpy.solvers import boussinesq

                local_opt = boussinesq.Options(**BOUSSINESQ_TOLERANCES)
                out.append(Variant(name, mesh, "boussinesq_local", local_opt))
                has_petsc = (
                    platform.system() == "Linux"
                    and importlib.util.find_spec("petsc4py") is not None
                )
                petsc_missing = (
                    None if has_petsc else "petsc4py on Linux is required for PETSc Boussinesq"
                )
                surface = "vi_obstacle" if "steady_start" in case.needs else "ts_vi_obstacle"
                petsc_opt = boussinesq.Options(
                    backend="petsc", surface_interaction_model=surface, **BOUSSINESQ_TOLERANCES
                )
                out.append(Variant(name, mesh, "boussinesq", petsc_opt, petsc_missing))
    return [v for v in out if v.missing is None] if available_only else out
