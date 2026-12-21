"""The whole MODFLOW-NWT run of two oracle cases, compared row by row with the v2 snapshot.

Each case runs the lot harness `run_rows` (the whole `pipeline.run.run`, then compare on the
run folder) and asserts every row ok. The keys the pipeline itself writes after the solver
(the mesh arrays other than idomain and layer_thickness, the geographic and forcing
arrays) and the tables of a later lot are left out, as the lot harness does for its own
later-lot keys. Skipped when the oracle snapshot or the harness is missing.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

NOTES = Path("/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21")
ORACLE = NOTES / "oracle"
HARNESS = NOTES / "work" / "L04" / "shared"

CASES = (
    "projects/demo_frozen/demo",
    "projects/demo_transient/demo_etp",
    "validation/stream_depletion_glover_balmer_2d__modflow_nwt",
)

# Keys the pipeline writes before the solver read (the solver rewrites the vertical mesh
# from its DIS), or a later lot writes. The compare prefixes each key with its group,
# e.g. fields/mesh/topography.
PIPELINE_KEYS = re.compile(
    r"(^|/)(mesh/(?!idomain$|layer_thickness$|topography$|z_interfaces$)|geographic/|forcing/|tables/timeseries)"
)


def oracle_ready(case: str) -> bool:
    """Whether the snapshot of the case and the harness are on disk."""
    parts = case.split("/")
    snapshot = ORACLE / "cases" / parts[0] / parts[1]
    return snapshot.is_dir() and (HARNESS / "oracle_run.py").is_file()


@pytest.mark.parametrize("case", CASES)
def test_the_whole_run_matches_the_oracle(case: str, scratch):
    if not oracle_ready(case):
        pytest.skip(f"no oracle snapshot or harness for {case}")
    sys.path.insert(0, str(HARNESS))
    sys.path.insert(0, str(ORACLE))
    from oracle_run import LATER, run_rows

    rows, _result = run_rows(case, scratch)
    rows = [row for row in rows if not re.search(LATER, row.key)]
    bad = [row for row in rows if row.status != "ok" and not PIPELINE_KEYS.search(row.key)]
    assert not bad, f"{case}: {len(bad)} rows not ok, first: {bad[0].key} ({bad[0].status})"
