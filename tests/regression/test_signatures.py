"""Play each project of `projects/` and refuse a signature number that moved.

The numbers and their tolerances are in `signatures.json` (see `signature.py`); a failure names
the number, its frozen value and the value the run gives, with the tolerance. A project that
drives the Whitebox native binding is marked `whitebox`: run it alone, never under xdist.

    python -m pytest tests/regression -n 6 -q                          # the family
    python -m pytest tests/regression -q -m whitebox                   # the Whitebox one, alone
"""

from __future__ import annotations

import pytest

from tests.regression.signature import CASES, check, load, play, signature_of_run

PROJECTS = sorted(CASES)


def params():
    for name in PROJECTS:
        marks = [pytest.mark.whitebox] if CASES[name]["whitebox"] else []
        yield pytest.param(name, marks=marks)


@pytest.mark.parametrize("name", params())
def test_the_run_keeps_its_signature(name: str, scratch):
    frozen = load()
    run = play(name, scratch)
    found = signature_of_run(run)
    failures = check(name, found, frozen)
    assert not failures, "\n".join(failures)
