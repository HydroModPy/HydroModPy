"""The examples that ship with HydroModPy, and the project file `hmp init` writes.

An example is a folder of `examples/projects/` that holds a `project.toml`. The examples come
from the archive of this release, kept in the cache. `HMP_EXAMPLES_SOURCE` names another source:
the folder of a checkout, or the address of an archive.
"""

from __future__ import annotations

import shutil
from pathlib import Path

from hydromodpy.call import Call
from hydromodpy.data.http import download
from hydromodpy.errors import NotFoundError, StoreError
from hydromodpy.io import atomic_write_text, sha256_value
from hydromodpy.platform import cache_dir, env

PROJECT_FILE = "project.toml"
STARTER = Path(__file__).with_name("starter.toml")
"""The project file `hmp init` writes. It runs offline, in a few seconds, on a synthetic site."""

RELEASES = "https://github.com/HydroModPy/HydroModPy/archive/refs/tags/v{version}.tar.gz"


def source() -> str:
    """Where the examples come from: a folder, or the address of an archive."""
    from importlib.metadata import version

    return env("HMP_EXAMPLES_SOURCE") or RELEASES.format(version=version("hydromodpy"))


def _unpacked(address: str, call: Call) -> Path:
    """The folder of an archive in the cache, downloaded the first time."""
    folder = cache_dir() / "examples" / sha256_value(address)[:16]
    if folder.is_dir():
        return folder
    archive = folder.with_name(folder.name + (".zip" if address.endswith(".zip") else ".tar.gz"))
    download(call, address, archive)
    aside = folder.with_name(folder.name + ".new")
    shutil.rmtree(aside, ignore_errors=True)
    # the filter refuses a member that would land outside the folder
    shutil.unpack_archive(archive, aside, filter=None if address.endswith(".zip") else "data")
    aside.rename(folder)
    archive.unlink()
    return folder


def _projects(call: Call | None = None) -> dict[str, Path]:
    """Name of each example -> its folder."""
    where = source()
    root = (
        _unpacked(where, call or Call.local(cache_dir()))
        if "://" in where
        else Path(where).expanduser()
    )
    # an archive of the repository holds everything in one folder
    for base in (root, *root.glob("*/")):
        found = sorted((base / "examples" / "projects").glob(f"*/{PROJECT_FILE}"))
        if found:
            return {file.parent.name: file.parent for file in found}
    raise NotFoundError(
        f"{where} holds no examples/projects folder, set HMP_EXAMPLES_SOURCE to a checkout or to "
        "the archive of a release",
        code="E002",
    )


def _example(name: str, call: Call | None) -> Path:
    found = _projects(call)
    if name not in found:
        raise NotFoundError(
            f"no example named {name!r}, the examples are {', '.join(found)}", code="E002"
        )
    return found[name]


def _title_of(folder: Path) -> str:
    """The first heading of the README of an example."""
    readme = folder / "README.md"
    lines = readme.read_text(encoding="utf-8").splitlines() if readme.is_file() else []
    return next((line[2:].strip() for line in lines if line.startswith("# ")), "")


def examples(call: Call | None = None) -> list[dict]:
    """The name and the title of every example."""
    return [{"name": name, "title": _title_of(folder)} for name, folder in _projects(call).items()]


def describe(name: str, call: Call | None = None) -> dict:
    """What an example shows, and the files it holds."""
    folder = _example(name, call)
    files = sorted(p for p in folder.rglob("*") if p.is_file())
    return {
        "name": name,
        "title": _title_of(folder),
        "files": [p.relative_to(folder).as_posix() for p in files],
        "bytes": sum(p.stat().st_size for p in files),
    }


def install(name: str, folder: Path, call: Call | None = None) -> Path:
    """Copy an example in `folder`, under its name. Never over an existing folder."""
    target = Path(folder).expanduser() / name
    if target.exists():
        raise StoreError(f"{target} exists, give another folder", code="E804")
    shutil.copytree(_example(name, call), target)
    return target


def starter(folder: Path) -> Path:
    """Write the starter `project.toml` in `folder`. Never over an existing file."""
    target = Path(folder).expanduser() / PROJECT_FILE
    if target.exists():
        raise StoreError(f"{target} exists, give another folder", code="E804")
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(target, STARTER.read_text(encoding="utf-8"))
    return target
