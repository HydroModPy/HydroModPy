"""The solver inputs the target writes against the v2 oracle, for five cases of lot L04.

Each case runs the lot harness `inputs_rows` (build the Model, `solve(build_only=True)`,
`write(sim)`, harvest the folder, compare with the snapshot) and asserts every row ok.
Skipped when the oracle snapshot or the harness is missing.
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
    "projects/demo_transient/demo_mf6",
    "projects/xt3d_tilted_tensor/tilted",
    "validation/dupuit_fixed_head_1d__modflow6_voronoi",
    "validation/k_tensor_tilted_section_2d__modflow6",
    "validation/patch_test_skewed_triangles__modflow6_irregular_tri_xt3d_off",
)


def oracle_ready(case: str) -> bool:
    """Whether the snapshot of the case and the harness are on disk."""
    parts = case.split("/")
    snapshot = ORACLE / "cases" / parts[0] / parts[1]
    return snapshot.is_dir() and (HARNESS / "oracle_run.py").is_file()


@pytest.mark.parametrize("case", CASES)
def test_the_solver_inputs_match_the_oracle(case: str, scratch):
    if not oracle_ready(case):
        pytest.skip(f"no oracle snapshot or harness for {case}")
    sys.path.insert(0, str(HARNESS))
    sys.path.insert(0, str(ORACLE))
    from oracle_run import inputs_rows

    rows, _sim = inputs_rows(case, scratch)
    bad = [row for row in rows if row.status != "ok"]
    assert not bad, f"{case}: {len(bad)} rows not ok, first: {bad[0].key} ({bad[0].status})"


SOIL_CASES = (
    "projects/soil_e2e/soil_replay",
    "projects/soil_e2e/soil_replay_v2",
)


@pytest.mark.parametrize("case", SOIL_CASES)
def test_the_long_recharge_record_is_bit_equal_to_the_v2(case: str, scratch):
    """A record of 100 array periods goes to OPEN/CLOSE .rcha.<kper>.bin (BINARY) files, so
    the rcha and evta keys of the main sim are the exact doubles of the v2 (v2
    externalize_recharge_spd). The ssic steady-start key is the known model-layer residual
    and is not asserted here."""
    if not oracle_ready(case):
        pytest.skip(f"no oracle snapshot or harness for {case}")
    sys.path.insert(0, str(HARNESS))
    sys.path.insert(0, str(ORACLE))
    from oracle_run import inputs_rows

    rows, sim = inputs_rows(case, scratch)
    forcing = [
        row for row in rows if re.search(r"gwf6/(rcha|evta)/", row.key) and ":_ssic:" not in row.key
    ]
    assert forcing, f"{case}: no rcha/evta row compared"
    bad = [row for row in forcing if row.status != "ok"]
    assert not bad, f"{case}: {[(row.key, row.status) for row in bad][:5]}"
    assert list(sim.folder.glob("*.rcha.*.bin")), "no binary rcha file written"
