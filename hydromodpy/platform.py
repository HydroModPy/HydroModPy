"""What depends on the machine: Windows paths, processes, the environment, the folders.

Every Windows branch of the library lives here, with the one function that reads the
environment. `env(name, default)` reads a variable, and `ENVIRONMENT` at the end of the
file lists every name the library reads and what it does. A name that is not listed is
refused. Nothing here writes the environment except `bootstrap_proj`, which `import hydromodpy`
calls once, before any run starts.

A function that has a Windows branch takes `windows=None`, so a test plays the branch on
any machine. `None` means the system the code runs on.
"""

from __future__ import annotations

import os
import re
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from types import FrameType
from typing import Any

from hydromodpy.errors import ConfigError

WINDOWS_PATH_LIMIT = 259
"""Longest path the external programs and DuckDB open on Windows: MAX_PATH is 260 with the NUL."""

PROJECT_TREE_DEPTH = 160
"""Longest path a run writes below its root folder, on the deepest reference project."""

RETRY_ATTEMPTS = 6
"""Tries of a rename or a removal that Windows refuses while a reader holds the file."""

FIRST_RETRY_S = 0.01
"""First wait between two tries. It doubles, so six tries last 310 ms."""


def _is_windows(windows: bool | None) -> bool:
    """Tell whether to take the Windows branch.

    Parameters
    ----------
    windows : bool | None
        Value forced by the caller, None for the system the code runs on.

    Returns
    -------
    bool
        True for the Windows branch.
    """
    return os.name == "nt" if windows is None else windows


class TerminationRequested(KeyboardInterrupt):
    """SIGTERM, raised so that the stack unwinds and the run closes its record."""


# -- Windows paths ---------------------------------------------------------------


def long_path(value: str) -> str:
    """Add the extended-length prefix of Windows, which lifts the 260 character limit, to a path.

    Parameters
    ----------
    value : str
        Absolute Windows path. Set in `platform.native_path`.

    Returns
    -------
    str
        Path with the prefix, unchanged when it has it already.
    """
    if value.startswith("\\\\?\\"):
        return value
    if value.startswith("\\\\"):
        return "\\\\?\\UNC\\" + value[2:]
    return "\\\\?\\" + value


def native_path(path: Path | str, *, windows: bool | None = None) -> str:
    """The path as a string for a library that opens files itself (Zarr, DuckDB, pyarrow).

    On Windows it is resolved and carries the long path prefix. Elsewhere it is resolved.

    Parameters
    ----------
    path : Path | str
        Path to resolve. Set in `io.write_parquet`.
    windows : bool | None, optional
        True or False to force the branch, None for the system the code runs on.

    Returns
    -------
    str
        Resolved path as a string.
    """
    value = str(Path(path).resolve())
    return long_path(value) if _is_windows(windows) else value


def check_root_length(root: Path | str, *, windows: bool | None = None) -> None:
    """Refuse a project folder that is too long for the paths a run writes on Windows.

    mf6 and DuckDB open no path over `WINDOWS_PATH_LIMIT`. Elsewhere nothing is refused.

    Parameters
    ----------
    root : Path | str
        Project folder. From `Call.root`.
    windows : bool | None, optional
        True or False to force the branch, None for the system the code runs on.

    Raises
    ------
    ConfigError
        When on Windows the folder leaves too little room under `WINDOWS_PATH_LIMIT`.
    """
    if not _is_windows(windows):
        return
    absolute = str(Path(root).resolve())
    room = WINDOWS_PATH_LIMIT - PROJECT_TREE_DEPTH
    if len(absolute) <= room:
        return
    raise ConfigError(
        f"the project folder {absolute} is {len(absolute)} characters long, and on Windows "
        f"it may hold {room} at most. Move the project to a shorter folder, "
        "for example D:\\hmp\\projects\\name",
        code="E100",
    )


# -- Files that another process may hold -----------------------------------------


def retry_when_in_use(
    action: Callable[[], None],
    attempts: int = RETRY_ATTEMPTS,
    *,
    windows: bool | None = None,
) -> None:
    """Call `action`, and on Windows try again while it raises `PermissionError`.

    The wait doubles from 10 ms. The error of the last try is raised. Elsewhere a
    `PermissionError` is permanent and raised at once.

    Parameters
    ----------
    action : Callable[[], None]
        Function to call, with no argument.
    attempts : int, optional
        Number of tries.
    windows : bool | None, optional
        True or False to force the branch, None for the system the code runs on.
    """
    if not _is_windows(windows):
        action()
        return
    delay = FIRST_RETRY_S
    for attempt in range(attempts):
        try:
            action()
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(delay)
            delay *= 2


def unlink_when_free(path: Path | str, *, windows: bool | None = None) -> None:
    """Remove a file, an absent one included, waiting on Windows while a reader holds it.

    Parameters
    ----------
    path : Path | str
        File to remove. From `io._move_aside` or set in `io._take_back_if_stale`.
    windows : bool | None, optional
        True or False to force the branch, None for the system the code runs on.
    """
    retry_when_in_use(lambda: Path(path).unlink(missing_ok=True), windows=windows)


def replace_file(source: Path | str, target: Path | str, *, windows: bool | None = None) -> None:
    """Rename `source` onto `target` in one step, even while a reader holds `target`.

    On POSIX it is `Path.replace`. On Windows that fails while another handle is on
    the target, so the rename is then asked of the kernel with POSIX semantics, and both
    are retried as `retry_when_in_use` does.

    Parameters
    ----------
    source : Path | str
        File to rename.
    target : Path | str
        Name it takes, replaced when it exists.
    windows : bool | None, optional
        True or False to force the branch, None for the system the code runs on.
    """
    if not _is_windows(windows):
        Path(source).replace(target)
        return

    def rename() -> None:
        """Rename with `Path.replace`, else with the POSIX semantics of the Windows kernel."""
        try:
            Path(source).replace(target)
        except PermissionError:
            _rename_posix_semantics(Path(source), Path(target))

    retry_when_in_use(rename, windows=True)


def fsync_directory(directory: Path | str, *, windows: bool | None = None) -> None:
    """Flush a directory entry to disk. Windows cannot open a directory, so it does nothing.

    Parameters
    ----------
    directory : Path | str
        Folder whose entry is flushed.
    windows : bool | None, optional
        True or False to force the branch, None for the system the code runs on.
    """
    if _is_windows(windows):
        return
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _rename_posix_semantics(source: Path, target: Path) -> None:  # pragma: no cover
    """Ask the Windows kernel for a rename(2)-shaped rename (Windows 10 1709, NTFS).

    Parameters
    ----------
    source : Path
        File to rename.
    target : Path
        Name it takes, replaced when it exists.

    Raises
    ------
    WinError
        When the kernel refuses to open or to rename the file.
    """
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.SetFileInformationByHandle.restype = wintypes.BOOL
    kernel32.SetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    name = str(target)

    class RenameInfo(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("RootDirectory", wintypes.HANDLE),
            ("FileNameLength", wintypes.DWORD),
            ("FileName", wintypes.WCHAR * (len(name) + 1)),
        ]

    delete_and_synchronize = 0x00010000 | 0x00100000
    share_read_write_delete = 0x00000007
    open_existing = 3
    file_rename_info_ex = 22
    replace_if_exists_posix_semantics = 0x1 | 0x2
    handle = kernel32.CreateFileW(
        str(source), delete_and_synchronize, share_read_write_delete, None, open_existing, 0, None
    )
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        info = RenameInfo(
            Flags=replace_if_exists_posix_semantics,
            RootDirectory=None,
            FileNameLength=len(name) * ctypes.sizeof(wintypes.WCHAR),
            FileName=name,
        )
        done = kernel32.SetFileInformationByHandle(
            handle, file_rename_info_ex, ctypes.byref(info), ctypes.sizeof(info)
        )
        if not done:
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel32.CloseHandle(handle)


# -- Processes -------------------------------------------------------------------


def host_name() -> str:
    """The name of this host. A lock or a record writes it with its pid.

    Returns
    -------
    str
        Name of this host.
    """
    return socket.gethostname()


def process_is_alive(pid: int, *, windows: bool | None = None) -> bool:
    """Whether a process of this host still runs.

    Windows is probed by handle, because `os.kill(pid, 0)` sends a Ctrl+C event there.

    Parameters
    ----------
    pid : int
        Process id on this host.
    windows : bool | None, optional
        True or False to force the branch, None for the system the code runs on.

    Returns
    -------
    bool
        True when the process still runs.
    """
    if _is_windows(windows):  # pragma: no cover
        return _windows_process_is_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def death_is_proven(host: str | None, pid: int | None) -> bool:
    """Whether a recorded process is gone: it ran on this host and its pid is absent.

    A process of another host is never judged dead.

    Parameters
    ----------
    host : str | None
        Host the process ran on, None when unknown.
    pid : int | None
        Process id, None when unknown.

    Returns
    -------
    bool
        True when the process ran on this host and its pid is absent.
    """
    return host == host_name() and pid is not None and not process_is_alive(pid)


def _windows_process_is_alive(pid: int) -> bool:  # pragma: no cover
    """Tell whether a process still runs, probed by handle on Windows.

    Parameters
    ----------
    pid : int
        Process id on this host.

    Returns
    -------
    bool
        True when the process still runs, under another account too.
    """
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ctypes.get_last_error() == 5  # access denied: it runs under another account
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True
        return code.value == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


ONE_THREAD = {
    "OMP_NUM_THREADS": "1",
    "OPENBLAS_NUM_THREADS": "1",
    "MKL_NUM_THREADS": "1",
    "NUMEXPR_NUM_THREADS": "1",
    "VECLIB_MAXIMUM_THREADS": "1",
}
"""The environment of a process that shares the CPUs with others like it: a case, a trial."""


def group_options(*, windows: bool | None = None) -> dict[str, Any]:
    """The `subprocess.Popen` options that put a child in a process group of its own.

    Parameters
    ----------
    windows : bool | None, optional
        True or False to force the branch, None for the system the code runs on.

    Returns
    -------
    dict[str, Any]
        Keyword arguments of `subprocess.Popen`.
    """
    if _is_windows(windows):
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)}
    return {"start_new_session": True}


def kill_process_tree(pid: int, *, windows: bool | None = None) -> None:
    """Kill a process and every process it started.

    Windows has no group to signal, so `taskkill /T` walks the tree. Elsewhere the process
    leads a group of its own (`group_options`) and the whole group gets SIGKILL. A process
    that is already gone is not an error.

    Parameters
    ----------
    pid : int
        Process id of the leader of the tree.
    windows : bool | None, optional
        True or False to force the branch, None for the system the code runs on.
    """
    if _is_windows(windows):
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, check=False)
        return
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        return


@contextmanager
def terminate_as_interrupt() -> Iterator[None]:
    """Raise `TerminationRequested` on SIGTERM inside the block.

    Called by the command line only: a run never changes a signal handler. Outside the
    main thread it does nothing, because `signal.signal` is main-thread only.
    """
    import threading

    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def raise_it(signum: int, frame: FrameType | None) -> None:
        """Raise `TerminationRequested` with the number of the signal.

        Parameters
        ----------
        signum : int
            Number of the signal received.
        frame : FrameType | None
            Stack frame at the signal, not used.

        Raises
        ------
        TerminationRequested
            Always.
        """
        raise TerminationRequested(f"signal {signum}")

    previous = signal.signal(signal.SIGTERM, raise_it)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


# -- Environment and folders -----------------------------------------------------


def env(name: str, default: str | None = None) -> str | None:
    """Read one environment variable of `ENVIRONMENT`. An unlisted name is refused.

    Parameters
    ----------
    name : str
        Name of a variable listed in `ENVIRONMENT`.
    default : str | None, optional
        Value when the variable is not set.

    Returns
    -------
    str | None
        Value of the variable, else `default`.

    Raises
    ------
    ValueError
        When the name is not listed.
    """
    if name not in ENVIRONMENT:
        raise ValueError(f"HMPY.E000: {name} is not in platform.ENVIRONMENT, add its line there")
    return os.environ.get(name, default)


def container_image() -> dict[str, str]:
    """The tag and the digest of the container image, empty outside a container.

    Returns
    -------
    dict[str, str]
        `tag` and `digest` of the image, for the ones that are set.
    """
    found = {"tag": env("HMP_IMAGE_TAG"), "digest": env("HMP_IMAGE_DIGEST")}
    return {name: value for name, value in found.items() if value}


def cache_dir() -> Path:
    """The cache of the library: downloads and the data cache.

    Returns
    -------
    Path
        `HMP_CACHE_DIR`, else `~/.cache/hydromodpy-cible`.
    """
    return Path(env("HMP_CACHE_DIR") or Path.home() / ".cache" / "hydromodpy-cible").expanduser()


BINARIES_RELEASE = "30.0"
"""The release of the USGS executables the solvers run. It holds MODFLOW 6.8.2."""


def bin_dir() -> Path:
    """The folder of the solver binaries. Each release has its own, so an update breaks no run.

    Returns
    -------
    Path
        `HMP_BIN`, else the folder of the release under `~/.cache/hydromodpy-cible`.
    """
    own = Path.home() / ".cache" / "hydromodpy-cible" / f"bin-{BINARIES_RELEASE}"
    return Path(env("HMP_BIN") or own).expanduser()


def binary_name(stem: str, *, library: bool = False, system: str | None = None) -> str:
    """The file name of a program or a shared library on a system: `linux`, `darwin` or `win`.

    Parameters
    ----------
    stem : str
        Name of the program or library without suffix.
    library : bool, optional
        True for a shared library.
    system : str | None, optional
        `linux`, `darwin` or `win`, None for the system the code runs on.

    Returns
    -------
    str
        File name on that system.
    """
    system = system or ("win" if sys.platform.startswith("win") else sys.platform)
    system = "darwin" if system == "darwin" else "win" if system.startswith("win") else "linux"
    if library:
        return f"{stem}.{LIBRARY_SUFFIX[system]}"
    return f"{stem}.exe" if system == "win" else stem


BINARY_VERSION_TIMEOUT_S = 10.0
"""Seconds a `-v` of an installed executable may take."""

_VERSION_LINE = re.compile(r"\d+(\.\d+)+")
"""What a version looks like in the first lines of a program run with `-v`."""


def make_executable(path: Path | str, *, windows: bool | None = None) -> Path:
    """Give an installed executable its execute bits on POSIX, from its read bits. Windows: nothing.

    Parameters
    ----------
    path : Path | str
        Installed executable. Set in `api.binaries.install`.
    windows : bool | None, optional
        True or False to force the branch, None for the system the code runs on.

    Returns
    -------
    Path
        The same path.
    """
    exe = Path(path)
    if _is_windows(windows) or not exe.is_file():
        return exe
    mode = exe.stat().st_mode
    bits = 0
    for read, execute in (
        (stat.S_IRUSR, stat.S_IXUSR),
        (stat.S_IRGRP, stat.S_IXGRP),
        (stat.S_IROTH, stat.S_IXOTH),
    ):
        if mode & read:
            bits |= execute
    if not bits or mode & bits == bits:
        return exe
    exe.chmod(mode | bits)
    return exe


def binary_version(exe: Path | str, *, timeout_s: float = BINARY_VERSION_TIMEOUT_S) -> str | None:
    """The version an installed executable prints with `-v`, None when it prints none.

    One short subprocess, no input file, in a folder of its own: MODPATH writes a log
    where it starts. A program that hangs or crashes answers None.

    Parameters
    ----------
    exe : Path | str
        Executable to run with `-v`. Set in `api.doctor._binaries`.
    timeout_s : float, optional
        Longest wait, in seconds.

    Returns
    -------
    str | None
        Version printed, None when it prints none, hangs, crashes or is absent.
    """
    exe = Path(exe).resolve()
    if not exe.is_file():
        return None
    try:
        with tempfile.TemporaryDirectory(prefix="hmp-version-") as folder:
            done = subprocess.run(
                [str(exe), "-v"],
                cwd=folder,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
    except (OSError, subprocess.SubprocessError):
        return None
    for line in (done.stdout + done.stderr).splitlines():
        found = _VERSION_LINE.search(line)
        if found:
            return found.group(0)
    return None


# -- PROJ ------------------------------------------------------------------------

_PROJ_DB = "proj.db"
_LAYOUT_REFUSAL = re.compile(
    r"DATABASE\.LAYOUT\.VERSION\.MINOR\s*=\s*\d+\s*whereas a number >=\s*(\d+)\s*is expected"
)
_BUNDLING_PACKAGES = ("rasterio", "pyogrio", "fiona")
"""Wheels that carry their own PROJ library, with its database under their folder."""


def proj_layout_minor(db: Path) -> int | None:
    """The minor layout version of a PROJ database, or None when it does not read.

    Parameters
    ----------
    db : Path
        PROJ database file.

    Returns
    -------
    int | None
        Minor layout version, None when the file does not read.
    """
    import sqlite3

    keys = ("DATABASE.LAYOUT.VERSION.MAJOR", "DATABASE.LAYOUT.VERSION.MINOR")
    try:
        with closing(sqlite3.connect(str(db))) as connection:
            columns = [row[1] for row in connection.execute("pragma table_info(metadata)")]
            column = "key" if "key" in columns else "name" if "name" in columns else None
            if column is None:
                return None
            found = dict(
                connection.execute(
                    f"select {column}, value from metadata where {column} in (?, ?)", keys
                ).fetchall()
            )
        return int(found[keys[1]]) if int(found.get(keys[0], -1)) >= 0 else None
    except (sqlite3.Error, KeyError, ValueError):
        return None


def choose_proj_dir(candidates: Iterable[Path], min_minor: int) -> Path | None:
    """The first folder whose `proj.db` has a layout of at least `min_minor`.

    Parameters
    ----------
    candidates : Iterable[Path]
        Folders to try, in their order. Set in `platform.bootstrap_proj`.
    min_minor : int
        Lowest minor layout version accepted. Set in `platform.bootstrap_proj`.

    Returns
    -------
    Path | None
        First folder that fits, None when none does.
    """
    seen: set[Path] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        minor = proj_layout_minor(candidate / _PROJ_DB)
        if minor is not None and minor >= min_minor:
            return candidate
    return None


def _bundled_proj_dirs() -> list[Path]:
    """List the PROJ folders that the installed wheels carry.

    Returns
    -------
    list[Path]
        Folders that hold a `proj.db`.
    """
    from importlib.util import find_spec

    found: list[Path] = []
    for package in _BUNDLING_PACKAGES:
        spec = find_spec(package)
        if spec is None or not spec.origin:
            continue
        base = Path(spec.origin).resolve().parent
        found.extend(
            c
            for c in (
                base / "proj_data",
                base / "proj_dir" / "share" / "proj",
                base / "share" / "proj",
            )
            if (c / _PROJ_DB).exists()
        )
    return found


def bootstrap_proj() -> Path | None:
    """Point PROJ_DATA and PROJ_LIB at a database every PROJ of the environment reads.

    `import hydromodpy` calls it once, when one of the two is set: without them each library reads
    the database it came with. A PROJ_DATA that already points inside the environment, with a
    recent enough layout, stays. Returns the folder chosen, or None when pyproj is absent or
    nothing fits.

    Returns
    -------
    Path | None
        Folder chosen, None when pyproj is absent, its refusal cannot be read or nothing fits.
    """
    import warnings

    try:
        from pyproj import CRS, datadir
    except ImportError:
        return None
    pyproj_dir = Path(datadir.get_data_dir()) if datadir.get_data_dir() else None
    bundled = _bundled_proj_dirs()
    layouts = [proj_layout_minor(d / _PROJ_DB) for d in [pyproj_dir, *bundled] if d]
    min_minor = max((m for m in layouts if m is not None), default=0)
    try:
        CRS.from_epsg(4326)
    except Exception as error:  # pyproj raises a bare ProjError that carries the layout wanted
        refusal = _LAYOUT_REFUSAL.search(str(error))
        if refusal is None:
            return None
        min_minor = max(min_minor, int(refusal.group(1)))
    current = Path(env("PROJ_DATA") or env("PROJ_LIB") or "/nonexistent").expanduser()
    prefix = Path(sys.prefix).resolve()
    candidates = [
        current if current.resolve().is_relative_to(prefix) else None,
        pyproj_dir,
        prefix / "share" / "proj",
        prefix / "Library" / "share" / "proj",
        *bundled,
        Path("/usr/local/share/proj"),
        Path("/usr/share/proj"),
    ]
    chosen = choose_proj_dir([c for c in candidates if c is not None], min_minor)
    if chosen is None:
        warnings.warn(f"no PROJ database with layout >= {min_minor}, update pyproj", stacklevel=2)
        return None
    os.environ["PROJ_DATA"] = str(chosen)
    os.environ["PROJ_LIB"] = str(chosen)
    return chosen


LIBRARY_SUFFIX = {"win": "dll", "linux": "so", "darwin": "dylib"}
"""Suffix of a shared library on each system."""

ENVIRONMENT: dict[str, str] = {
    "HMP_CACHE_DIR": "Cache of HydroModPy, default ~/.cache/hydromodpy-cible",
    "HMP_BIN": f"Folder of the solver binaries, default ~/.cache/hydromodpy-cible/bin-{BINARIES_RELEASE}",
    "HMP_EXAMPLES_SOURCE": "Where the examples come from: a checkout folder, a file:// or https:// archive, "
    "default the archive of this release",
    "HMP_TEST_SCRATCH_ROOT": "Scratch root of the tests, a folder on disk",
    "HMP_IMAGE_TAG": "Tag of the container image, set in the image, written in the provenance of a run",
    "HMP_IMAGE_DIGEST": "Digest of the image, sha256:..., given to the container when it starts",
    "PROJ_DATA": "PROJ database folder, set once by bootstrap_proj",
    "PROJ_LIB": "Older name of PROJ_DATA, set once by bootstrap_proj",
}
