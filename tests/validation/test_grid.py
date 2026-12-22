"""Every validation case, on every solver and mesh its limits name.

The case is played at its cell size h and at h / 2 (`validation_cases/grid.py`). It fails when an
error at h passes its limit, when the water balance does not close, or when the error does not
fall fast enough with the cell size.
"""

from __future__ import annotations

import pytest

from validation_cases.cases import CASES
from validation_cases.grid import PETSC_LABEL, play, variants


def rows() -> list:
    """One test per case and solver column."""
    out = []
    for case_id, case in sorted(CASES.items()):
        for variant in variants(case):
            marks = [pytest.mark.slow if case.slow else pytest.mark.fast]
            marks += [pytest.mark.petsc] * (variant.label == PETSC_LABEL)
            out.append(pytest.param(case, variant, id=f"{case_id}-{variant.label}", marks=marks))
    return out


@pytest.mark.analytical
@pytest.mark.parametrize(("case", "variant"), rows())
def test_the_error_stays_under_its_limit(case, variant, scratch) -> None:
    if variant.missing:
        pytest.skip(variant.missing)
    result = play(case, variant, scratch)
    assert result["faults"] == [], f"{result['errors']}, order {result['order']}"
