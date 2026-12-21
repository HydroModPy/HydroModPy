"""`on_step` on the demo: one head per time step through the api runner, the last equals the subprocess head."""

from __future__ import annotations

import dataclasses
import shutil
import sys
from pathlib import Path

import numpy as np
import pytest

NOTES = Path("/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21")
HARNESS = NOTES / "work" / "L04" / "shared"
ORACLE = NOTES / "oracle"
CASE = "projects/demo_transient/demo_mf6"
RTOL, ATOL = 1e-2, 0.05  # REF/tests/TOLERANCES.md row 43, subprocess exe vs api libmf6 heads

_ready = (ORACLE / "cases" / "projects" / "demo_transient" / "demo_mf6").is_dir() and (
    HARNESS / "oracle_run.py"
).is_file()
if _ready:
    sys.path.insert(0, str(HARNESS))
    sys.path.insert(0, str(ORACLE))
    from oracle_run import model_of_case
else:
    model_of_case = None
pytestmark = pytest.mark.skipif(not _ready, reason="no oracle snapshot or harness for the demo")

from hydromodpy.platform import bin_dir, binary_name  # noqa: E402
from hydromodpy.solvers import _mf6_run, solve  # noqa: E402

LIB = bin_dir() / binary_name("libmf6", library=True)


def collect(seen: list):
    def on_step(view) -> None:
        seen.append((view.time, view.head.copy()))

    return on_step


def test_solve_with_the_api_runner_collects_one_head_per_step(scratch):
    _, call, model, _, options, _ = model_of_case(CASE, scratch / "case")
    api = options.model_copy(
        update={"runtime": options.runtime.model_copy(update={"mf6_runner": "api"})}
    )
    seen: list = []
    solve(model, "modflow6", api, call, on_step=collect(seen))
    assert len(seen) == int(np.sum(model.time.nstp))
    ref = solve(model, "modflow6", options, call)
    assert np.allclose(seen[-1][1], ref.native["heads"][-1], rtol=RTOL, atol=ATOL)


def test_run_api_on_the_built_demo_matches_the_subprocess_head(scratch):
    _, call, model, _, options, _ = model_of_case(CASE, scratch / "case")
    built = solve(model, "modflow6", options, call, build_only=True)
    ref = solve(model, "modflow6", options, call)
    nlay, n = model.column.botm.shape
    api_folder = scratch / "api"
    shutil.copytree(built.folder, api_folder)
    seen: list = []
    got = _mf6_run.run_api(api_folder, LIB, call, nlay, n, on_step=collect(seen))
    assert len(seen) == int(np.sum(model.time.nstp))
    assert np.allclose(seen[-1][1], ref.native["heads"][-1], rtol=RTOL, atol=ATOL)
    assert np.allclose(
        np.asarray(got["times"]), np.asarray(ref.native["times"]), rtol=RTOL, atol=ATOL
    )
