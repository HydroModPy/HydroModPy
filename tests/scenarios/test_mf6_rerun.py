"""`rerun` of MODFLOW 6: a changed K is rewritten in a copy of the solved folder.

The demo case is built and run once. A `dataclasses.replace` of K then goes through
`mf6.rerun` (asserted directly, then through `solve(..., previous=sim)`), and the heads
of the rerun equal the heads of a fresh build and run of the changed model at the
double-run tolerance (TOLERANCES rows 69 and 70). A changed recharge is refused by
`rerun` (None), so `solve` rebuilds. Skipped when the oracle snapshot or the harness is
missing.
"""

from __future__ import annotations

import dataclasses
import sys
from pathlib import Path

import numpy as np
import pytest

NOTES = Path("/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21")
ORACLE = NOTES / "oracle"
HARNESS = NOTES / "work" / "L04" / "shared"

CASE = "projects/demo_transient/demo_mf6"
RTOL, ATOL = 1e-9, 1e-12  # DOUBLE_RUN, TOLERANCES rows 69 and 70


def oracle_ready() -> bool:
    """Whether the snapshot of the case and the harness are on disk."""
    return (ORACLE / "cases" / "projects" / "demo_transient" / "demo_mf6").is_dir() and (
        HARNESS / "oracle_run.py"
    ).is_file()


def test_rerun_of_a_changed_k(scratch):
    if not oracle_ready():
        pytest.skip("no oracle snapshot or harness for the demo case")
    sys.path.insert(0, str(HARNESS))
    sys.path.insert(0, str(ORACLE))
    from oracle_run import model_of_case

    from hydromodpy.solvers import mf6, solve

    _config, call, model, _backend, options, module = model_of_case(CASE, scratch)
    sim = solve(model, module, options, call)  # build and run once
    assert sim.native.get("heads") is not None

    recharged = dataclasses.replace(model, recharge=np.asarray(model.recharge) * 1.5)
    assert mf6.rerun(sim, recharged, call) is None  # a rebuild, not a rerun

    changed = dataclasses.replace(model, K=np.asarray(model.K) * 2.0)
    assert mf6.rerun(sim, changed, call) is not None  # the change reaches only NPF
    rerun_sim = solve(changed, module, options, call, previous=sim)
    assert rerun_sim is not sim and rerun_sim.folder != sim.folder
    heads = np.asarray(rerun_sim.native["heads"], dtype=float)

    fresh = solve(changed, module, options, call)  # a build of the same changed model
    reference = np.asarray(fresh.native["heads"], dtype=float)
    assert heads.shape == reference.shape
    assert np.allclose(heads, reference, rtol=RTOL, atol=ATOL), (
        f"rerun heads differ from a fresh build: max abs {np.abs(heads - reference).max():.3e}"
    )


def test_rerun_twice_from_one_base(scratch):
    """Two reruns branch from one solved base, each equal to a fresh build, base untouched."""
    if not oracle_ready():
        pytest.skip("no oracle snapshot or harness for the demo case")
    sys.path.insert(0, str(HARNESS))
    sys.path.insert(0, str(ORACLE))
    from oracle_run import model_of_case

    from hydromodpy.solvers import mf6, solve

    _config, call, model, _backend, options, module = model_of_case(CASE, scratch)
    sim = solve(model, module, options, call)  # the one base
    npf = sim.native["gwf"].get_package("NPF")
    base_k = np.asarray(npf.k.get_data(), dtype=float)
    base_ws = str(sim.native["flopy"].simulation_data.mfpath.get_sim_path())
    base_heads = np.asarray(sim.native["heads"], dtype=float)

    for factor in (2.0, 3.0):
        changed = dataclasses.replace(model, K=np.asarray(model.K) * factor)
        rerun_sim = solve(changed, module, options, call, previous=sim)
        assert rerun_sim is not sim and rerun_sim.folder != sim.folder
        got = np.asarray(rerun_sim.native["heads"], dtype=float)
        fresh = solve(changed, module, options, call)  # a build of the same changed model
        reference = np.asarray(fresh.native["heads"], dtype=float)
        assert got.shape == reference.shape
        assert np.allclose(got, reference, rtol=RTOL, atol=ATOL), (
            f"rerun with K x {factor} differs from a fresh build: "
            f"max abs {np.abs(got - reference).max():.3e}"
        )

    # the source sim kept its own flopy objects, folder and heads
    assert np.array_equal(np.asarray(npf.k.get_data(), dtype=float), base_k)
    assert str(sim.native["flopy"].simulation_data.mfpath.get_sim_path()) == base_ws
    assert np.array_equal(np.asarray(sim.native["heads"], dtype=float), base_heads)


def test_rerun_refuses_a_tensor_that_appears(scratch):
    """K22 or an angle going from None to set is a build, not a rerun (v2 plan_rerun)."""
    if not oracle_ready():
        pytest.skip("no oracle snapshot or harness for the demo case")
    sys.path.insert(0, str(HARNESS))
    sys.path.insert(0, str(ORACLE))
    from oracle_run import model_of_case

    from hydromodpy.solvers import mf6, solve

    _config, call, model, _backend, options, module = model_of_case(CASE, scratch)
    assert model.K22 is None and not (model.angles or {})
    sim = solve(model, module, options, call)

    tensored = dataclasses.replace(model, K22=np.asarray(model.K) * 0.5)
    assert mf6.rerun(sim, tensored, call) is None
    angled = dataclasses.replace(model, angles={"angle1": np.full(np.asarray(model.K).shape, 10.0)})
    assert mf6.rerun(sim, angled, call) is None
    built = solve(tensored, module, options, call, previous=sim)  # falls back to a build
    assert built is not sim and built.native.get("heads") is not None


def _md5_of_text_files(folder: Path) -> dict[str, str]:
    """md5 of every file of the folder except the solver outputs (hds, cbc, lst)."""
    import hashlib

    out = {}
    for path in sorted(folder.rglob("*")):
        if path.is_file() and path.suffix not in (".hds", ".cbc", ".lst"):
            out[str(path.relative_to(folder))] = hashlib.md5(path.read_bytes()).hexdigest()
    return out


def test_a_rerun_leaves_the_base_folder_byte_identical(scratch):
    """The base folder files keep their md5 across the reruns, and every text file of the
    rerun folder (NPF and STO included) is byte-identical to a fresh build of the changed
    model, float format kept; only the flopy header line carries the write time."""
    if not oracle_ready():
        pytest.skip("no oracle snapshot or harness for the demo case")
    sys.path.insert(0, str(HARNESS))
    sys.path.insert(0, str(ORACLE))
    from oracle_run import model_of_case

    from hydromodpy.solvers import solve

    _config, call, model, _backend, options, module = model_of_case(CASE, scratch)
    sim = solve(model, module, options, call)  # the one base
    before = _md5_of_text_files(sim.folder)

    changed = dataclasses.replace(
        model, K=np.asarray(model.K) * 1.37, Sy=np.asarray(model.Sy) * 0.9
    )
    rerun_sim = solve(changed, module, options, call, previous=sim)
    assert rerun_sim is not sim and rerun_sim.folder != sim.folder
    fresh = solve(changed, module, options, call)  # a build of the same changed model

    assert _md5_of_text_files(sim.folder) == before  # the base folder did not move

    rerun_files = {
        str(p.relative_to(rerun_sim.folder)): p
        for p in rerun_sim.folder.rglob("*")
        if p.is_file() and p.suffix not in (".hds", ".cbc", ".lst", ".grb", ".csv", ".bin")
    }
    fresh_files = {
        str(p.relative_to(fresh.folder)): p
        for p in fresh.folder.rglob("*")
        if p.is_file() and p.suffix not in (".hds", ".cbc", ".lst", ".grb", ".csv", ".bin")
    }
    assert set(rerun_files) == set(fresh_files)
    for rel in sorted(rerun_files):
        got = rerun_files[rel].read_bytes()
        want = fresh_files[rel].read_bytes()
        if got.startswith(b"#"):  # drop the flopy header line, it carries the write time
            got = got.split(b"\n", 1)[1]
            want = want.split(b"\n", 1)[1]
        assert got == want, f"{rel} differs from a fresh build"
