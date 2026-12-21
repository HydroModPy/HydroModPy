"""Validate PETSc Boussinesq variants on the steady Dupuit fixed-head case.

Runs the Boussinesq surface-interaction closures (regularized partition,
complementarity, VI obstacle) selected through the PETSc engine of
``hydromodpy.solvers.boussinesq``, which have no MODFLOW counterpart. The
tolerances come from the per-solver tolerance TOML of the case. The tests run
only under the hmp_petsc Python (petsc4py) and skip while the validation_cases
launcher runtime is not ported yet.
"""

from __future__ import annotations

import pytest
from flow_helpers import (
    assert_metric_below,
    require_linux_petsc4py,
    require_validation_runtime,
)


def _run_comparison(solver: str):
    from validation_cases.analytical.steady.dupuit_fixed_head_1d.comparison import (
        run_dupuit_fixed_head_comparison,
    )

    return run_dupuit_fixed_head_comparison(caller_file=__file__, solver=solver)


@pytest.mark.validation
@pytest.mark.analytical
@pytest.mark.steady
@pytest.mark.fast
@pytest.mark.petsc
@pytest.mark.parametrize(
    "solver",
    [
        pytest.param("petsc_partition", id="petsc_partition"),
        pytest.param("petsc", id="petsc_complementarity"),
    ],
)
def test_dupuit_fixed_head_petsc_variants_match_reference_profile(solver: str) -> None:
    """Run the small analytical PETSc smoke case and assert physical metrics."""
    require_linux_petsc4py()
    require_validation_runtime()

    comparison = _run_comparison(solver)
    tolerances = dict(comparison.tolerances)

    assert_metric_below(
        "Head-profile RMSE", comparison.rms_error, float(tolerances["rms_error_max"]), unit="m"
    )
    assert_metric_below(
        "Head-profile max abs error",
        comparison.max_error,
        float(tolerances["max_error_max"]),
        unit="m",
    )
    assert_metric_below(
        "Cross-row head spread",
        comparison.row_spread,
        float(tolerances["row_spread_max"]),
        unit="m",
    )


@pytest.mark.validation
@pytest.mark.analytical
@pytest.mark.steady
@pytest.mark.fast
@pytest.mark.petsc
def test_dupuit_fixed_head_petsc_vi_obstacle_reaches_reference_profile() -> None:
    """Validate steady VI obstacle against the existing Dupuit fixed-head profile."""
    require_linux_petsc4py()
    require_validation_runtime()

    comparison = _run_comparison("petsc_vi_obstacle")
    tolerances = dict(comparison.tolerances)

    assert comparison.solver == "petsc_vi_obstacle"
    assert_metric_below(
        "Head-profile RMSE", comparison.rms_error, float(tolerances["rms_error_max"]), unit="m"
    )
    assert_metric_below(
        "Head-profile max abs error",
        comparison.max_error,
        float(tolerances["max_error_max"]),
        unit="m",
    )
    assert_metric_below(
        "Cross-row head spread",
        comparison.row_spread,
        float(tolerances["row_spread_max"]),
        unit="m",
    )
