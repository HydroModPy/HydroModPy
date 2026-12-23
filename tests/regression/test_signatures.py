"""Play each project of `projects/` and refuse a signature number that moved.

The numbers and their tolerances are in `signatures.json` (see `signature.py`); a failure names
the number, its frozen value and the value the run gives, with the tolerance.

    python -m pytest tests/regression -n 6 -q                          # the family
"""

from __future__ import annotations

import pytest

from tests.regression.signature import CASES, check, load, play, signature_of_run

PROJECTS = sorted(CASES)


@pytest.mark.parametrize("name", PROJECTS)
def test_the_run_keeps_its_signature(name: str, scratch):
    frozen = load()
    run = play(name, scratch)
    found = signature_of_run(run)
    failures = check(name, found, frozen)
    assert not failures, "\n".join(failures)
