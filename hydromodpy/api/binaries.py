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
from hydromodpy.io import write_document
from hydromodpy.platform import bin_dir, make_executable

RELEASE = "23.0"
"""The release of the USGS repository of executables."""

ADDRESS = "https://github.com/MODFLOW-ORG/executables/releases/download/{release}/{system}.zip"

ARCHIVES = {
    "linux": "610bb1918e3f9d9b7d0124de158b65281e42a086205c3adf342324ca7d067adb",
    "mac": "2a8c31084e20d4d0318fbb2e54cedee6799fda2205b796af6c18e7732acde14b",
    "macarm": "a075ea618d38d8cdf32d5ecd4f354f173950239639a86391dbf4236b68c0e6d2",
    "win64": "83f95eaf5c2492b0471d621de960893a1576d4ba6db80195d789dd28503df7d2",
}
"""System -> SHA-256 of its archive."""

MANIFEST = "hydromodpy.binaries"


def system_of() -> str:
    """The archive this machine takes."""
    if sys.platform.startswith("win"):
        return "win64"
    if sys.platform == "darwin":
        return "macarm" if platform.machine() == "arm64" else "mac"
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
    if present and not force:
        return present
    folder.mkdir(parents=True, exist_ok=True)
    system = system_of()
    archive = folder / f".{system}.zip"
    download(
        call or Call.local(folder),
        ADDRESS.format(release=RELEASE, system=system),
        archive,
        ARCHIVES[system],
    )
    try:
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
    finally:
        archive.unlink()
    write_document(folder / ".manifest.json", {"release": RELEASE}, MANIFEST, "1")
    return programs(folder)
