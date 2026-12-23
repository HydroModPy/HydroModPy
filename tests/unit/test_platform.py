"""Platform: Windows paths, retries, processes, environment, folders and PROJ."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest

from hydromodpy import platform as plat
from hydromodpy.api import binaries
from hydromodpy.errors import ConfigError

on_windows = pytest.mark.skipif(os.name != "nt", reason="proves a Windows behaviour")


# -- Windows paths ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        # The Windows branch of the long-path prefix.
        ("C:\\data\\run", "\\\\?\\C:\\data\\run"),
        ("\\\\srv\\share\\run", "\\\\?\\UNC\\srv\\share\\run"),
        ("\\\\?\\C:\\data\\run", "\\\\?\\C:\\data\\run"),
    ],
)
def test_long_path_prefix(value, expected):
    assert plat.long_path(value) == expected


def test_native_path_is_the_resolved_path_off_windows(scratch):
    (scratch / "a").mkdir()
    assert plat.native_path(scratch / "a" / ".." / "a", windows=False) == str(scratch / "a")
    assert plat.native_path(scratch / "a", windows=True) == "\\\\?\\" + str(scratch / "a")


@pytest.mark.parametrize(
    ("length", "windows", "refused"),
    [
        # 259 - 160 = 99 characters at most on Windows.
        (99, True, False),
        (100, True, True),
        (500, False, False),
    ],
)
def test_a_project_folder_over_99_characters_is_refused_on_windows(length, windows, refused):
    root = "/" + "a" * (length - 1)
    assert len(root) == length
    if not refused:
        plat.check_root_length(root, windows=windows)
        return
    with pytest.raises(ConfigError, match=r"^HMPY\.E100: .*100 characters long.*99 at most"):
        plat.check_root_length(root, windows=windows)


# -- Retries ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fails", "attempts", "windows", "calls", "raises"),
    [
        (2, 6, True, 3, False),  # a reader lets go on the third try
        (99, 6, True, 6, True),  # the error of the last try is raised
        (99, 3, True, 3, True),
        (1, 6, False, 1, True),  # off Windows a PermissionError is permanent
        (0, 6, False, 1, False),
    ],
)
def test_retry_when_in_use(fails, attempts, windows, calls, raises):
    seen = []

    def action():
        seen.append(1)
        if len(seen) <= fails:
            raise PermissionError("in use")

    if raises:
        with pytest.raises(PermissionError):
            plat.retry_when_in_use(action, attempts, windows=windows)
    else:
        plat.retry_when_in_use(action, attempts, windows=windows)
    assert len(seen) == calls


def test_unlink_when_free_takes_an_absent_file(scratch):
    target = scratch / "f"
    plat.unlink_when_free(target)
    target.write_text("x")
    plat.unlink_when_free(target)
    assert not target.exists()


def test_replace_file_keeps_a_reader_on_the_old_bytes(scratch):
    target, source = scratch / "t.txt", scratch / "s.txt"
    target.write_text("old")
    source.write_text("new")
    with target.open() as reader:
        plat.replace_file(source, target)
        assert reader.read() == "old"
    assert target.read_text() == "new"
    assert not source.exists()


def test_fsync_directory(scratch):
    plat.fsync_directory(scratch)
    plat.fsync_directory(scratch / "absent", windows=True)  # Windows cannot open a folder


# -- Processes -------------------------------------------------------------------


def test_process_is_alive_and_death_is_proven(scratch):
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    host = plat.host_name()
    assert plat.process_is_alive(os.getpid())
    assert not plat.process_is_alive(child.pid)
    assert plat.death_is_proven(host, child.pid)
    assert not plat.death_is_proven(host, os.getpid())
    assert not plat.death_is_proven("another-host", child.pid)  # never judged
    assert not plat.death_is_proven(host, None)


def test_group_options():
    assert plat.group_options(windows=False) == {"start_new_session": True}
    assert plat.group_options(windows=True) == {"creationflags": 0x200}


def test_kill_process_tree_kills_the_children_too():
    code = (
        "import subprocess, sys, time;"
        "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']);"
        "print(c.pid, flush=True); time.sleep(60)"
    )
    parent = subprocess.Popen(
        [sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, **plat.group_options()
    )
    assert parent.stdout is not None
    grandchild = int(parent.stdout.readline())
    assert plat.process_is_alive(grandchild)
    plat.kill_process_tree(parent.pid)
    parent.wait(timeout=10)
    for _ in range(100):
        if not plat.process_is_alive(grandchild):
            break
        time.sleep(0.05)
    assert not plat.process_is_alive(grandchild)
    plat.kill_process_tree(parent.pid)  # already gone, not an error


def test_sigterm_unwinds_the_stack_and_the_handler_comes_back():
    before = signal.getsignal(signal.SIGTERM)
    with pytest.raises(plat.TerminationRequested, match="signal 15"):
        with plat.terminate_as_interrupt():
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(1)
    assert signal.getsignal(signal.SIGTERM) is before


def test_terminate_as_interrupt_does_nothing_off_the_main_thread():
    seen = []

    def work():
        with plat.terminate_as_interrupt():
            seen.append(signal.getsignal(signal.SIGTERM))

    before = signal.getsignal(signal.SIGTERM)
    thread = threading.Thread(target=work)
    thread.start()
    thread.join()
    assert seen == [before]


# -- Environment and folders -----------------------------------------------------


def test_env_reads_a_listed_name_and_refuses_the_others(monkeypatch):
    monkeypatch.setenv("HMP_BIN", "ada")
    monkeypatch.delenv("HMP_EXAMPLES_SOURCE", raising=False)
    assert plat.env("HMP_BIN") == "ada"
    assert plat.env("HMP_EXAMPLES_SOURCE") is None
    assert plat.env("HMP_EXAMPLES_SOURCE", "normal") == "normal"
    with pytest.raises(ValueError, match="not in platform.ENVIRONMENT"):
        plat.env("HOME")


def test_every_environment_name_has_a_meaning():
    assert all(meaning for meaning in plat.ENVIRONMENT.values())
    assert all(name.startswith(("HMP_", "PROJ_")) for name in plat.ENVIRONMENT)


def test_cache_dir(monkeypatch, scratch):
    monkeypatch.delenv("HMP_CACHE_DIR", raising=False)
    assert plat.cache_dir() == Path.home() / ".cache" / "hydromodpy-cible"
    monkeypatch.setenv("HMP_CACHE_DIR", str(scratch / "cache"))
    assert plat.cache_dir() == scratch / "cache"


def test_bin_dir(monkeypatch, scratch):
    monkeypatch.delenv("HMP_BIN", raising=False)
    assert plat.bin_dir().name == f"bin-{plat.BINARIES_RELEASE}"  # one folder per release
    monkeypatch.setenv("HMP_BIN", str(scratch / "bin"))
    assert plat.bin_dir() == scratch / "bin"


@pytest.mark.parametrize(
    ("stem", "library", "system", "expected"),
    [
        ("mf6", False, "linux", "mf6"),
        ("mf6", False, "win", "mf6.exe"),
        ("mf6", False, "win32", "mf6.exe"),
        ("mfnwt", False, "win", "mfnwt.exe"),
        ("mp7", False, "darwin", "mp7"),
        ("mt3dusgs", False, "win", "mt3dusgs.exe"),
        ("libmf6", True, "linux", "libmf6.so"),
        ("libmf6", True, "darwin", "libmf6.dylib"),
        ("libmf6", True, "win", "libmf6.dll"),
    ],
)
def test_binary_name(stem, library, system, expected):
    assert plat.binary_name(stem, library=library, system=system) == expected


def test_the_binaries_of_the_machine_are_where_bin_dir_says(monkeypatch):
    monkeypatch.delenv("HMP_BIN", raising=False)
    if not (plat.bin_dir() / plat.binary_name("mf6")).is_file():
        pytest.skip("no solver binary on this machine")
    assert (plat.bin_dir() / plat.binary_name("libmf6", library=True)).is_file()


# -- PROJ ------------------------------------------------------------------------


def make_proj_db(folder: Path, minor: int | None, column: str = "key") -> Path:
    import sqlite3

    folder.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(folder / "proj.db") as db:
        db.execute(f"create table metadata ({column} text, value text)")
        if minor is not None:
            db.execute(
                f"insert into metadata values ('DATABASE.LAYOUT.VERSION.MAJOR', '1'),"
                f" ('DATABASE.LAYOUT.VERSION.MINOR', '{minor}')"
            )
    return folder


@pytest.mark.parametrize(
    ("minor", "column", "expected"),
    [(4, "key", 4), (2, "name", 2), (None, "key", None)],
)
def test_proj_layout_minor(scratch, minor, column, expected):
    folder = make_proj_db(scratch / "p", minor, column)
    assert plat.proj_layout_minor(folder / "proj.db") == expected


def test_proj_layout_minor_of_a_missing_or_foreign_file(scratch):
    assert plat.proj_layout_minor(scratch / "absent" / "proj.db") is None
    (scratch / "junk.db").write_text("not a database")
    assert plat.proj_layout_minor(scratch / "junk.db") is None


def test_choose_proj_dir_takes_the_first_recent_enough_folder(scratch):
    old, new, newer = (make_proj_db(scratch / n, m) for n, m in (("old", 2), ("new", 4), ("n2", 6)))
    assert plat.choose_proj_dir([old, new, newer], 4) == new
    assert plat.choose_proj_dir([old, new, newer], 5) == newer
    assert plat.choose_proj_dir([old, scratch / "absent"], 4) is None
    assert plat.choose_proj_dir([], 0) is None


def test_bootstrap_proj_sets_the_environment_to_a_database_that_reads(monkeypatch):
    pytest.importorskip("pyproj")
    monkeypatch.setenv("PROJ_DATA", "/nonexistent/proj")
    monkeypatch.setenv("PROJ_LIB", "/nonexistent/proj")
    chosen = plat.bootstrap_proj()
    assert chosen is not None and (chosen / "proj.db").is_file()
    assert os.environ["PROJ_DATA"] == str(chosen) == os.environ["PROJ_LIB"]


@pytest.mark.allow_subprocess
@pytest.mark.parametrize("name", ["PROJ_DATA", "PROJ_LIB"])
def test_a_script_reads_a_crs_with_a_foreign_proj_folder(name):
    script = "import hydromodpy; from rasterio.crs import CRS; print(CRS.from_epsg(2154).to_epsg())"
    clean = {k: v for k, v in os.environ.items() if k not in ("PROJ_DATA", "PROJ_LIB")}
    done = subprocess.run(
        [sys.executable, "-c", script],
        env=clean | {name: "/nonexistent/proj"},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.stdout.strip() == "2154", done.stderr


# -- Windows only ----------------------------------------------------------------


@pytest.mark.windows
@on_windows
def test_windows_native_path_has_the_long_prefix(scratch):
    assert plat.native_path(scratch).startswith("\\\\?\\")


@pytest.mark.windows
@on_windows
def test_windows_replace_file_over_a_file_a_reader_holds(scratch):
    target, source = scratch / "t.txt", scratch / "s.txt"
    target.write_text("old")
    source.write_text("new")
    with target.open():
        plat.replace_file(source, target)
    assert target.read_text() == "new"


@pytest.mark.windows
@on_windows
def test_windows_kill_process_tree():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    plat.kill_process_tree(child.pid)
    child.wait(timeout=10)
    assert not plat.process_is_alive(child.pid)


def test_an_install_cut_short_is_done_again(scratch, monkeypatch):
    def download(call, url, archive, digest):
        with zipfile.ZipFile(archive, "w") as content:
            content.writestr("mf6", "program")
            content.writestr("mfnwt", "program")

    monkeypatch.setattr(binaries, "download", download)
    monkeypatch.setenv("HMP_BIN", str(scratch))
    (scratch / "mf6").write_text("program")  # what an install killed half way leaves
    (scratch / f".{binaries.system_of()}.zip").write_text("")
    assert set(binaries.install()) == {"mf6", "mfnwt"}
    assert set(binaries.install()) == {"mf6", "mfnwt"}
    assert not list(scratch.glob(".*.zip"))
