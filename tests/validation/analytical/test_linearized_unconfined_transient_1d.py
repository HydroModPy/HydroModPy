"""Validate the linearized unconfined transient cases against their analytical references.

One parametrized suite over five sibling 1D linearized-unconfined transient
benchmarks. Each scenario keeps its own forcing (through its own comparison
function of ``validation_cases``) and its own tolerances (read from the per-case
tolerance TOML). The references pose the side heads where the model holds them,
at the centers of the boundary cells.

The Boussinesq and PETSc legs run through ``hydromodpy.solvers.boussinesq``;
they skip while the validation_cases launcher runtime is not ported yet, and
the PETSc obstacle legs only under the hmp_petsc Python (petsc4py).
"""

from __future__ import annotations

from typing import Any

import pytest
from flow_helpers import (
    assert_profile_metrics,
    assert_space_time_metrics,
    require_binaries,
    require_linux_petsc4py,
    require_validation_runtime,
)

SCENARIO_NAMES = (
    "recharge_step",
    "recharge_periodic",
    "boundary_piecewise",
    "boundary_step",
    "recharge_step_deep",
)

# Scenarios that additionally exercise the Boussinesq PETSc obstacle solvers.
PETSC_SCENARIOS: tuple[str, ...] = ("recharge_step", "boundary_step")


def _scenario_runners() -> dict[str, Any]:
    """The five launcher comparison functions, imported lazily (heavy runtime)."""
    from validation_cases.analytical.transient.linearized_unconfined_boundary_piecewise_1d.comparison import (
        run_linearized_unconfined_boundary_piecewise_comparison,
    )
    from validation_cases.analytical.transient.linearized_unconfined_boundary_step_1d.comparison import (
        run_linearized_unconfined_boundary_step_comparison,
    )
    from validation_cases.analytical.transient.linearized_unconfined_recharge_periodic_1d.comparison import (
        run_linearized_unconfined_recharge_periodic_comparison,
    )
    from validation_cases.analytical.transient.linearized_unconfined_recharge_step_1d.comparison import (
        run_linearized_unconfined_recharge_step_comparison,
    )
    from validation_cases.analytical.transient.linearized_unconfined_recharge_step_deep_1d.comparison import (
        run_linearized_unconfined_recharge_step_deep_comparison,
    )

    return {
        "recharge_step": run_linearized_unconfined_recharge_step_comparison,
        "recharge_periodic": run_linearized_unconfined_recharge_periodic_comparison,
        "boundary_piecewise": run_linearized_unconfined_boundary_piecewise_comparison,
        "boundary_step": run_linearized_unconfined_boundary_step_comparison,
        "recharge_step_deep": run_linearized_unconfined_recharge_step_deep_comparison,
    }


@pytest.mark.validation
@pytest.mark.analytical
@pytest.mark.transient
@pytest.mark.slow
@pytest.mark.parametrize("scenario", [pytest.param(name, id=name) for name in SCENARIO_NAMES])
@pytest.mark.parametrize(
    ("solver", "require_modflow", "require_modflow6"),
    [
        pytest.param("modflow_nwt", True, False, id="modflow_nwt"),
        pytest.param("modflow6", False, True, id="modflow6"),
        pytest.param("modflow6_irregular_tri", False, True, id="modflow6_irregular_tri"),
        pytest.param("modflow6_voronoi", False, True, id="modflow6_voronoi"),
        pytest.param("boussinesq", False, False, id="boussinesq"),
    ],
)
def test_linearized_unconfined_transient_1d_matches_reference_profiles(
    scenario: str,
    solver: str,
    require_modflow: bool,
    require_modflow6: bool,
) -> None:
    """Run one scenario through one solver and compare the full transient profile matrix."""
    require_binaries(
        *(["mfnwt"] if require_modflow else []) + (["mf6"] if require_modflow6 else [])
    )
    require_validation_runtime()

    comparison = _scenario_runners()[scenario](caller_file=__file__, solver=solver)

    assert_space_time_metrics(comparison)
    assert_profile_metrics(comparison)


@pytest.mark.validation
@pytest.mark.analytical
@pytest.mark.transient
@pytest.mark.slow
@pytest.mark.parametrize("scenario", [pytest.param(name, id=name) for name in SCENARIO_NAMES])
@pytest.mark.parametrize(
    "solver",
    [pytest.param("boussinesq_local", id="boussinesq_local")],
)
def test_linearized_unconfined_transient_1d_default_engine_matches_reference_profiles(
    scenario: str,
    solver: str,
) -> None:
    """Run one scenario on the default Boussinesq engine, which needs no PETSc."""
    require_validation_runtime()

    comparison = _scenario_runners()[scenario](caller_file=__file__, solver=solver)

    assert comparison.result.solver_name == solver
    assert_space_time_metrics(comparison)
    assert_profile_metrics(comparison)


@pytest.mark.validation
@pytest.mark.analytical
@pytest.mark.transient
@pytest.mark.petsc
@pytest.mark.parametrize(
    "scenario",
    [pytest.param(name, id=name) for name in PETSC_SCENARIOS],
)
@pytest.mark.parametrize(
    "solver",
    [
        pytest.param("petsc_ts_vi_obstacle", id="petsc_ts_vi_obstacle"),
        pytest.param("petsc_vi_obstacle", id="petsc_vi_obstacle"),
    ],
)
def test_linearized_unconfined_transient_1d_petsc_obstacle_matches_reference_profiles(
    scenario: str,
    solver: str,
) -> None:
    """Run one scenario through a PETSc obstacle solver and compare the profile matrix."""
    require_linux_petsc4py()
    require_validation_runtime()

    comparison = _scenario_runners()[scenario](caller_file=__file__, solver=solver)

    assert comparison.result.solver_name == solver
    assert_space_time_metrics(comparison)
    assert_profile_metrics(comparison)
