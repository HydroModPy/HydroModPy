"""What this machine and this project hold: one line per check, nothing is fixed.

`checks(root)` gives a list of `{check, state, detail, what_to_do}`, where the state is `ok`,
`warn` or `ko`. It reaches no host and starts no run. A solver executable is asked its version.
"""

from __future__ import annotations

import json
import shutil
import sys
from importlib.metadata import PackageNotFoundError, requires, version
from pathlib import Path

from hydromodpy.api.binaries import programs
from hydromodpy.errors import HmpError
from hydromodpy.platform import (
    BINARIES_RELEASE,
    bin_dir,
    binary_version,
    cache_dir,
    proj_layout_minor,
)

FREE_BYTES = 1024**3
"""Disk below which a run may fail to write its fields."""

INSTALL = "run `hmp install-binaries`"


def _row(check: str, state: str, detail: str, what_to_do: str = "") -> dict[str, str]:
    """Build the row of one check.

    Parameters
    ----------
    check : str
        Name of what is checked.
    state : str
        `ok`, `warn` or `ko`.
    detail : str
        What was found.
    what_to_do : str, optional
        Advice on how to fix it, empty when there is nothing to do.

    Returns
    -------
    dict[str, str]
        Row with the keys `check`, `state`, `detail` and `what_to_do`.
    """
    return {"check": check, "state": state, "detail": detail, "what_to_do": what_to_do}


def _packages() -> list[dict]:
    """The packages HydroModPy needs, the extras left out.

    Returns
    -------
    list[dict]
        One row per package, `ko` when missing, `warn` when its version is out of the asked range.
    """
    from packaging.requirements import Requirement

    rows = []
    for text in requires("hydromodpy") or ():
        need = Requirement(text)
        if need.marker is not None and not need.marker.evaluate({"extra": ""}):
            continue
        try:
            found = version(need.name)
        except PackageNotFoundError:
            rows.append(_row(need.name, "ko", "not installed", f"install {need.name}"))
            continue
        fits = need.specifier.contains(found, prereleases=True)
        rows.append(
            _row(need.name, "ok", found)
            if fits
            else _row(need.name, "warn", found, f"HydroModPy asks for {need.specifier}")
        )
    return rows


def _binaries() -> list[dict]:
    """The solver executables: their release, and the version each one prints.

    Returns
    -------
    list[dict]
        One row for the release, then one per executable, shared libraries left out.
    """
    folder = bin_dir()
    found = programs(folder)
    if not found:
        return [_row("executables", "ko", f"none in {folder}", INSTALL)]
    manifest = folder / ".manifest.json"
    release = json.loads(manifest.read_text("utf-8"))["release"] if manifest.is_file() else None
    rows = [
        _row("executables", "ok", f"release {release} in {folder}")
        if release == BINARIES_RELEASE
        else _row("executables", "warn", f"release {release or 'unknown'}", f"{INSTALL} --force")
    ]
    for name, path in found.items():
        if path.suffix in (".so", ".dll", ".dylib"):
            continue
        printed = binary_version(path)
        rows.append(
            _row(name, "ok", printed)
            if printed
            else _row(name, "warn", "it prints no version", f"{INSTALL} --force if a run fails")
        )
    return rows


def _proj() -> dict:
    """The projection database, which a mix of conda and pip packages often breaks.

    Returns
    -------
    dict
        Row of the check, `ko` when EPSG:2154 cannot be read.
    """
    from pyproj import CRS, datadir

    folder = Path(datadir.get_data_dir())
    try:
        CRS.from_epsg(2154)
    except Exception as error:  # pyproj raises whatever its library says
        return _row("projections", "ko", " ".join(str(error).split()), "reinstall pyproj")
    return _row("projections", "ok", f"{folder}, layout {proj_layout_minor(folder / 'proj.db')}")


def _disk(name: str, folder: Path) -> dict:
    """The free disk of a folder, or of the first one above it that is there.

    Parameters
    ----------
    name : str
        Name of the check.
    folder : Path
        Folder whose disk is measured, which may not exist yet. From `platform.cache_dir` or set in
        `api.doctor.checks`.

    Returns
    -------
    dict
        Row of the check, `warn` below `FREE_BYTES` of free space.
    """
    there = next(p for p in (folder, *folder.parents) if p.is_dir())
    free = shutil.disk_usage(there).free
    said = f"{free / 1024**3:.1f} GiB free"
    if free >= FREE_BYTES:
        return _row(name, "ok", said)
    return _row(name, "warn", said, "`hmp clean` frees some, a run writes its fields there")


def _runs(root: Path) -> list[dict]:
    """The runs that need something, then how many are fine.

    Parameters
    ----------
    root : Path
        Project folder, resolved. Set in `api.doctor.checks`.

    Returns
    -------
    list[dict]
        One row per run in trouble, then a row that counts the runs in order.
    """
    from hydromodpy.runs.folder import seal_problems, sealed, status_of

    folders = sorted(p.parent for p in (root / "runs").glob("*/outcome.json"))
    rows = []
    for folder in folders:
        problems = seal_problems(folder) if sealed(folder) else []
        if problems:
            said = "; ".join(problems[:3])
            rows.append(_row(folder.name, "ko", said, "the run was changed by hand, play it again"))
        elif status_of(folder) == "dead":
            todo = f"`hmp run --resume`, or `hmp trash {folder.name}`"
            rows.append(_row(folder.name, "warn", "its process is gone", todo))
    return [*rows, _row("runs", "ok", f"{len(folders) - len(rows)} in order")]


def _project(root: Path) -> dict:
    """Check that the project.toml of a folder loads.

    Parameters
    ----------
    root : Path
        Project folder, resolved. Set in `api.doctor.checks`.

    Returns
    -------
    dict
        Row of the check, `ko` when the file is refused.
    """
    from hydromodpy.api.verbs import project_file
    from hydromodpy.config.load import load

    file = project_file(root)
    if not file.is_file():
        return _row("project", "ok", f"no project.toml in {root}", "`hmp init` writes one")
    try:
        load(file)
    except HmpError as error:
        return _row("project", "ko", str(error))
    return _row("project", "ok", str(file))


def checks(root: Path | str) -> list[dict]:
    """Every check on this machine and on the project of `root`.

    Parameters
    ----------
    root : Path | str
        Project folder.

    Returns
    -------
    list[dict]
        Rows with the keys `check`, `state`, `detail` and `what_to_do`.
    """
    root = Path(root).expanduser().resolve()
    return [
        _row("python", "ok", sys.version.split()[0]),
        _row("hydromodpy", "ok", version("hydromodpy")),
        *_packages(),
        *_binaries(),
        _proj(),
        _disk("disk of the project", root),
        _disk("disk of the cache", cache_dir()),
        *_runs(root),
        _project(root),
    ]
