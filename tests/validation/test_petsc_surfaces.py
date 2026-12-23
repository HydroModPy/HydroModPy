"""The four PETSc surface closures of the Boussinesq solver on the Dupuit fixed-head case.

`hydromodpy.solvers.boussinesq.flow.Options.surface` names four closures the PETSc engine runs:
regularized_partition, complementarity, vi_obstacle and ts_vi_obstacle (a steady step falls
back to vi_obstacle). Each is played on dupuit_fixed_head_1d through
`validation_cases.grid.solved`, with the options of the case replaced by engine = "petsc" and
that surface, and must give the exact Dupuit profile under the limits the case declares for
the boussinesq label. Skipped without petsc4py.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import platform

import pytest

from validation_cases.cases import CASES
from validation_cases.grid import PETSC_LABEL, Variant, budget_error, solved

SURFACES = ("regularized_partition", "complementarity", "vi_obstacle", "ts_vi_obstacle")


@pytest.mark.petsc
@pytest.mark.parametrize("surface", SURFACES)
def test_petsc_surface_gives_the_exact_profile(surface: str, scratch) -> None:
    """One surface closure: the case played with replaced options, under its limits."""
    if importlib.util.find_spec("petsc4py") is None:
        pytest.skip("petsc4py is not installed")
    if platform.system() != "Linux":
        pytest.skip("the PETSc engine runs on Linux only")
    case = CASES["dupuit_fixed_head_1d"]
    replaced = dataclasses.replace(
        case, options={"boussinesq": {"engine": "petsc", "surface": surface}}
    )
    variant = Variant(f"petsc_{surface}", "boussinesq", "triangle")
    played = solved(replaced, variant, case.h, scratch)
    found = case.compare(played)
    for name, limit in case.limits[PETSC_LABEL].items():
        assert abs(found.errors[name]) <= limit, (
            f"{surface}: {name} is {found.errors[name]:.3g}, over its limit {limit:.3g}"
        )
    assert budget_error(played) <= case.budget_limit
