"""A steady start and a cyclic start on their oracle cases, through the lot harness.

Each case runs the whole harness `run_rows` (the pipeline builds the Model, `mf6.build`
runs the auxiliary steady solve or the spin-up cycles in their own folders beside the
main one, MODFLOW 6 runs, the run folder is compared with the v2 snapshot). The test
keeps the `inputs/mf6/*/ic/strt` keys and `fields/head` and asserts every row ok, and
checks the auxiliary folders carry the v2 layout (`_ssic/ssic`, `_cyc<n>/cyc<n>`).
Skipped when the oracle snapshot or the harness is missing.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

NOTES = Path("/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21")
ORACLE = NOTES / "oracle"
HARNESS = NOTES / "work" / "L04" / "shared"

CASES = {
    "projects/initial_steady_mf6/steady_ic_modflow6": ("_ssic", "ssic"),
    "projects/initial_cyclic/cyclic_ic": ("_cyc0", "cyc0"),
}


def oracle_ready(case: str) -> bool:
    """Whether the snapshot of the case and the harness are on disk."""
    parts = case.split("/")
    snapshot = ORACLE / "cases" / parts[0] / parts[1]
    return snapshot.is_dir() and (HARNESS / "oracle_run.py").is_file()


@pytest.mark.parametrize("case", sorted(CASES))
def test_the_initial_state_matches_the_oracle(case: str, scratch):
    if not oracle_ready(case):
        pytest.skip(f"no oracle snapshot or harness for {case}")
    sys.path.insert(0, str(HARNESS))
    sys.path.insert(0, str(ORACLE))
    import re

    from oracle_run import run_rows

    rows, result = run_rows(case, scratch)
    rows = [r for r in rows if re.search(r"ic/strt|fields/head$", r.key)]
    bad = [row for row in rows if row.status != "ok"]
    assert rows, f"{case}: no ic/strt or head key compared"
    assert not bad, f"{case}: {len(bad)} rows not ok, first: {bad[0].key} ({bad[0].status})"
    folder, name = CASES[case]
    solver = result.folder / "solver" / result.sim.options.name
    assert (solver / folder / name / "mfsim.nam").is_file(), f"{case}: no auxiliary {folder}/{name}"
