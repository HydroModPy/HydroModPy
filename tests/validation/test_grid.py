"""Validation grid pytest entry: every declared case on every compatible solver and mesh.

One test per ``(case, solver, mesh)`` pair. Each pair runs at its reference cell size ``h``
and at ``h / 2`` through the public API (``Model``, ``hydromodpy.solvers.solve``), writes
its errors to ``HMP_TEST_SCRATCH_ROOT/validation_grid/<case>__<label>.json``, and checks
that every metric stays within its declared tolerance from ``validation_bar.json`` and that
the convergence order ``log2(e_h / e_{h/2})`` is positive whenever the error lies above
solver closure. Pairs whose binary or engine is missing are skipped explicitly.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from cases import CASES  # noqa: E402
from grid import play, variants  # noqa: E402


def _params() -> list:
    """Build parametrized ``(case_id, variant)`` test items with fast/slow/petsc markers."""
    params = []
    for case_id in sorted(CASES):
        case = CASES[case_id]
        for variant in variants(case):
            marks = [pytest.mark.slow if case.slow else pytest.mark.fast]
            if variant.label == "boussinesq":
                marks.append(pytest.mark.petsc)
            params.append(
                pytest.param(case_id, variant, id=f"{case_id}__{variant.label}", marks=marks)
            )
    return params


@pytest.mark.validation
@pytest.mark.analytical
@pytest.mark.parametrize(("case_id", "variant"), _params())
def test_case_converges_on_one_solver_and_mesh(case_id: str, variant, scratch) -> None:
    """Error at h stays within its declared tolerance and decreases when h is halved."""
    if variant.missing:
        pytest.skip(variant.missing)
    case = CASES[case_id]
    payload = play(case, variant, scratch)
    errors_h = payload["errors"]
    errors_h2 = payload["errors_h2"]
    limits = payload["tolerances"] or payload["bar"]
    order = payload["order"]
    order_str = "exact" if order is None else f"{order:.3f}"
    print(
        f"{case_id} {variant.label} h={payload['h']:g}: "
        + ", ".join(f"{k}={v:.6g}" for k, v in sorted(errors_h.items()))
        + " | h/2: "
        + ", ".join(f"{k}={v:.6g}" for k, v in sorted(errors_h2.items()))
        + f" | order {order_str}"
    )
    for name, value in sorted(errors_h.items()):
        limit = limits.get(name, payload["bar"].get(name))
        if limit is not None:
            assert value <= limit, (
                f"{case_id}__{variant.label}: {name}={value:.6g} at h={payload['h']:g} "
                f"exceeds tolerance {limit:.6g}"
            )
    if order is not None:
        assert order > 0.0, (
            f"{case_id}__{variant.label}: order {order:.3f} on {case.primary} "
            f"is not positive ({errors_h[case.primary]:.6g} at h, {errors_h2[case.primary]:.6g} at h/2)"
        )
