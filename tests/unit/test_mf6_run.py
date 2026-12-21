"""The api runner of MODFLOW 6: profile tree, parity with the subprocess, stop flag, two threads."""

from __future__ import annotations

import dataclasses
import shutil
import subprocess
import threading
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.call import Call, Clock, StopRequested, request_stop, stop_flag_of
from hydromodpy.errors import SolverError
from hydromodpy.platform import bin_dir, binary_name
from hydromodpy.solvers import _mf6_run
from hydromodpy.solvers._mf6_read import heads as read_heads

EXE = bin_dir() / binary_name("mf6")
LIB = bin_dir() / binary_name("libmf6", library=True)
RTOL, ATOL = 0.0, 0.01  # 1 cm on heads, the target of the rewrite; both runners call one mf6
NPER, NSTP = 2, 2


def write_tiny(folder: Path, profile: bool = False) -> None:
    """A 3x3 DIS model, two periods of two steps, written with flopy."""
    import flopy

    sim = flopy.mf6.MFSimulation(
        sim_name="tiny",
        sim_ws=str(folder),
        exe_name=str(EXE),
        profile_option="DETAIL" if profile else None,
    )
    flopy.mf6.ModflowTdis(
        sim, nper=NPER, perioddata=[(86400.0, NSTP, 1.0)] * NPER, time_units="seconds"
    )
    ims = flopy.mf6.ModflowIms(
        sim,
        print_option="NONE",
        complexity="SIMPLE",
        outer_dvclose=1e-6,
        inner_dvclose=1e-8,
        outer_maximum=50,
        inner_maximum=50,
    )
    gwf = flopy.mf6.ModflowGwf(sim, modelname="tiny", save_flows=True)
    sim.register_ims_package(ims, [gwf.name])
    flopy.mf6.ModflowGwfdis(gwf, nlay=1, nrow=3, ncol=3, delr=10.0, delc=10.0, top=10.0, botm=0.0)
    flopy.mf6.ModflowGwfic(gwf, strt=5.0)
    flopy.mf6.ModflowGwfnpf(gwf, icelltype=0, k=1e-4)
    flopy.mf6.ModflowGwfsto(gwf, sy=0.2, ss=1e-5, iconvert=1, transient={0: True})
    flopy.mf6.ModflowGwfrcha(gwf, recharge={0: 1e-8})
    flopy.mf6.ModflowGwfchd(gwf, stress_period_data={0: [[(0, 0, 0), 8.0], [(0, 0, 2), 6.0]]})
    flopy.mf6.ModflowGwfoc(
        gwf,
        head_filerecord="tiny.hds",
        budget_filerecord="tiny.cbc",
        saverecord=[("HEAD", "LAST"), ("BUDGET", "ALL")],
    )
    sim.write_simulation(silent=True)


def run_exe(folder: Path) -> None:
    subprocess.run([str(EXE)], cwd=folder, check=True, capture_output=True, text=True)


def clean_outputs(folder: Path) -> None:
    for f in folder.iterdir():
        if f.suffix in {".hds", ".cbc", ".lst", ".grb"} or f.name.endswith(".ims.outer.csv"):
            f.unlink()


def watch(seen: list) -> None:
    """Collect (time, dt, head, writeable) of every step, the head copied out of the live pointer."""

    def on_step(view) -> None:
        seen.append((view.time, view.dt, view.head.copy(), view.head.flags.writeable))

    return on_step


def test_profile_tree_of_a_listing_the_test_produces(scratch):
    folder = scratch / "exe"
    folder.mkdir()
    write_tiny(folder, profile=True)
    run_exe(folder)
    tree = _mf6_run.profile_tree(folder / "mfsim.lst")
    assert tree[0][0] == "Run" and tree[0][2] == 1
    paths = [p for p, _, _ in tree]
    assert "Run/Initialize" in paths and "Run/Finalize/Deallocate" in paths
    assert all(seconds >= 0.0 and calls >= 1 for _, seconds, calls in tree)
    assert all(p.rpartition("/")[0] in paths for p in paths if "/" in p)
    api_folder = scratch / "api"
    shutil.copytree(folder, api_folder)
    clean_outputs(api_folder)
    _mf6_run.run_api(api_folder, LIB, Call.local(str(api_folder)), 1, 9)
    api_tree = _mf6_run.profile_tree(api_folder / "mfsim.lst")
    api_paths = [p for p, _, _ in api_tree]
    assert api_paths[0] == "Run" and api_tree[0][2] == 1
    assert "Run/Initialize" in api_paths  # the api loop skips Update and Finalize
    assert all(p.rpartition("/")[0] in api_paths for p in api_paths if "/" in p)


def test_add_profile_hands_the_tree_to_the_clock():
    clock = Clock()
    _mf6_run.add_profile(clock, [("Run", 1.0, 1), ("Run/Solve", 0.5, 4)])
    assert clock.totals["solve/mf6/Run"] == [1, 1.0, 1.0]
    assert clock.totals["solve/mf6/Run/Solve"] == [4, 0.5, 0.125]


def test_api_matches_the_subprocess_heads_on_a_3x3(scratch):
    exe_folder = scratch / "exe"
    exe_folder.mkdir()
    write_tiny(exe_folder)
    run_exe(exe_folder)
    api_folder = scratch / "api"
    shutil.copytree(exe_folder, api_folder)
    clean_outputs(api_folder)
    seen: list = []
    got = _mf6_run.run_api(api_folder, LIB, Call.local(str(api_folder)), 1, 9, on_step=watch(seen))
    heads_exe, _, _ = read_heads(exe_folder / "tiny.hds", 1, 9)
    heads_api, times_api, stamps = read_heads(api_folder / "tiny.hds", 1, 9)
    assert np.allclose(heads_api, heads_exe, rtol=RTOL, atol=ATOL)
    assert np.allclose(got["times"], times_api)
    assert [tuple(s) for s in got["stamps"]] == [tuple(s) for s in stamps]
    assert [t for t, _, _, _ in seen] == [43200.0, 86400.0, 129600.0, 172800.0]
    assert all(not writeable for _, _, _, writeable in seen)


def test_the_stop_flag_ends_an_api_run(scratch):
    folder = scratch / "stop"
    folder.mkdir()
    write_tiny(folder)
    call = dataclasses.replace(Call.local(str(folder)), stop_flag=stop_flag_of(folder))
    seen: list = []

    def on_step(view) -> None:
        seen.append(view.time)
        request_stop(folder, "2026-12-21T00:00:00", "test")  # read after this step

    with pytest.raises(StopRequested):
        _mf6_run.run_api(folder, LIB, call, 1, 9, on_step=on_step)
    assert seen == [43200.0]


def test_ats_is_refused_on_the_api_path(scratch):
    folder = scratch / "ats"
    folder.mkdir()
    write_tiny(folder)
    tdis = next(folder.glob("*.tdis"))
    tdis.write_text(tdis.read_text(encoding="utf-8") + "\nATS6 6.0 60.0\n")
    with pytest.raises(SolverError) as err:
        _mf6_run.run_api(folder, LIB, Call.local(str(folder)), 1, 9)
    assert err.value.code == "E407"
    assert "ATS is not supported on the MF6 API path" in err.value.message


def test_two_api_runs_in_two_threads_match_the_single_runs(scratch):
    refs = {}
    folders = {}
    for key in ("a", "b"):
        folder = scratch / key
        folder.mkdir()
        write_tiny(folder)
        seen: list = []
        _mf6_run.run_api(folder, LIB, Call.local(str(folder)), 1, 9, on_step=watch(seen))
        refs[key] = seen[-1][2]
        folders[key] = folder
    got = {}

    def work(key: str) -> None:
        seen: list = []
        _mf6_run.run_api(
            folders[key], LIB, Call.local(str(folders[key])), 1, 9, on_step=watch(seen)
        )
        got[key] = seen[-1][2]

    threads = [threading.Thread(target=work, args=(key,)) for key in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    for key in ("a", "b"):
        assert np.allclose(got[key], refs[key], rtol=1e-12, atol=1e-12)
