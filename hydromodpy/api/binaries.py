"""The solver executables of the USGS, installed into `platform.bin_dir()`.

One archive per system holds every program the solvers run. Its digest is pinned here, and checked
before anything is taken out of it. A manifest beside the programs names the release.
"""

from __future__ import annotations

import platform
import shutil
import sys
import zipfile
from pathlib import Path

from hydromodpy.call import Call
from hydromodpy.data.http import download
from hydromodpy.errors import SolverError
from hydromodpy.io import write_document
from hydromodpy.platform import BINARIES_RELEASE, bin_dir, make_executable

ADDRESS = "https://github.com/MODFLOW-ORG/executables/releases/download/{release}/{system}.zip"

ARCHIVES = {
    "linux": "28212cd1800ccf7667effab15eea901732ab90a595188c28a03b501857c23df0",
    "macarm": "dad34521b5447d7454be3721331799c9f03f762c2af3be2dee1998766f328b09",
    "win64": "5eb7ca672c9a7eac602272f0371ea8d9e0f8088d4d6a59f81db586627f756d96",
}
"""System -> SHA-256 of its archive in `BINARIES_RELEASE`. The USGS builds none for an Intel Mac."""

MANIFEST = "hydromodpy.binaries"


def system_of() -> str:
    """The archive this machine takes."""
    if sys.platform.startswith("win"):
        return "win64"
    if sys.platform == "darwin" and platform.machine() != "arm64":
        raise SolverError(
            f"the USGS release {BINARIES_RELEASE} has no executables for an Intel Mac; "
            "build MODFLOW 6 and set HMP_BIN to its folder",
            code="E403",
        )
    if sys.platform == "darwin":
        return "macarm"
    return "linux"


def programs(folder: Path) -> dict[str, Path]:
    """The programs and libraries of a folder, by file name."""
    if not folder.is_dir():
        return {}
    return {p.name: p for p in sorted(folder.iterdir()) if p.is_file() and p.name[0] != "."}


def install(call: Call | None = None, *, force: bool = False) -> dict[str, Path]:
    """Install the executables of the release, and give them by name.

    The ones that are there are kept. `force` downloads them again.
    """
    folder = bin_dir()
    present = programs(folder)
    # an archive left behind means the last install was cut short
    if present and not force and not any(folder.glob(".*.zip")):
        return present
    folder.mkdir(parents=True, exist_ok=True)
    system = system_of()
    archive = folder / f".{system}.zip"
    download(
        call or Call.local(folder),
        ADDRESS.format(release=BINARIES_RELEASE, system=system),
        archive,
        ARCHIVES[system],
    )
    with zipfile.ZipFile(archive) as content:
        for member in content.infolist():
            name = Path(member.filename).name
            if member.is_dir() or name.endswith(".json"):
                continue
            # written aside and moved: a run that uses the former program keeps its file
            fresh = folder / f".{name}.new"
            with content.open(member) as source, open(fresh, "wb") as sink:
                shutil.copyfileobj(source, sink)
            make_executable(fresh).replace(folder / name)
    archive.unlink()  # only now: it marks an install that is not complete
    write_document(folder / ".manifest.json", {"release": BINARIES_RELEASE}, MANIFEST, "1")
    return programs(folder)
