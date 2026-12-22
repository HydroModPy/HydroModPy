# -----------------------------------------------------------------------------
# Copyright © PyHelp Project Contributors
# https://github.com/cgq-qgc/pyhelp
#
# This file is part of PyHELP.
# Licensed under the terms of the MIT License.
# -----------------------------------------------------------------------------

"""Download, unpack and import of the HELP3O Fortran extension.

HELP3O is native code loaded into a worker process, so it comes from one pinned
release of HydroModPy/HELP3O-binaries: one tag, one sha256 per platform and Python
version. A platform the release does not cover is refused, bytes that do not hash to
the pin are refused, and nothing else is ever loaded. The asset is cached under
`hydromodpy.platform.cache_dir()/help3o/<release>/`; without network, the file
downloaded elsewhere is placed there and checked against its pin before it is loaded.

On Linux the asset is the extension itself. On macOS and Windows it is an archive
with the compiler runtime beside the extension, so the archive is unpacked next to
itself and the extension is loaded from the unpacked copy; on Windows the runtime DLLs
of the bundle are preloaded from its folder first.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import platform
import sys
import tarfile
import urllib.request
import zipfile
from collections.abc import Iterator
from functools import lru_cache
from pathlib import Path

from hydromodpy.errors import DataError, SolverError
from hydromodpy.platform import cache_dir

HELP3O_BINARIES_REPO = "HydroModPy/HELP3O-binaries"
"""GitHub repository of the pre-compiled HELP3O binaries."""

HELP3O_RELEASE = "v2025.11-34"
"""The tag of that repository this annex loads."""

HELP3O_ASSETS: dict[str, str] = {
    "HELP3O.cpython-311-x86_64-linux-gnu.so": (
        "9827073946ef0ca7576c35de7799de76757af6efd90bbe7dc666b15224ca5ea0"
    ),
    "HELP3O.cpython-312-x86_64-linux-gnu.so": (
        "01a5a3de10cde4005eca7782566e4675a5b747c344dc585dbd9f190f66e303b9"
    ),
    "HELP3O.cpython-313-x86_64-linux-gnu.so": (
        "2c5f2d68eafefc62b19417303c144d7ddeedadd63c3562ad70ca762655b28dd3"
    ),
    "HELP3O.cpython-311-macosx_arm64_bundle.tar.gz": (
        "69ddc57830950f111cb37a51c71d8274b166957898a971ee949974a809b2c73e"
    ),
    "HELP3O.cpython-312-macosx_arm64_bundle.tar.gz": (
        "14ad4c7e3f4de6feb037382c0fc41ea6fd8f009047c92e987e51b346629806d1"
    ),
    "HELP3O.cpython-313-macosx_arm64_bundle.tar.gz": (
        "31b44321d17ce1c4556106bba5dd62d5698272be61112a4296949fa1aaf6d677"
    ),
    "HELP3O.cpython-311-macosx_x86_64_bundle.tar.gz": (
        "7744bf6acb0d858f5d73ff1eb24a3f9a27e0bf2764ff7596cb2cafc456b40416"
    ),
    "HELP3O.cpython-312-macosx_x86_64_bundle.tar.gz": (
        "3b08717c457b15d1a182c33a41322319f025a2c41b07b6c87638718da843f92a"
    ),
    "HELP3O.cpython-313-macosx_x86_64_bundle.tar.gz": (
        "0a89f617b14b67946bb352c0d9db2c2fb73618e935c2f572d8174ef19fddaadc"
    ),
    "HELP3O.cp311-win_amd64_bundle.zip": (
        "344b024a538b316a0c61f50c55c7def8e12068c5e0385a45fbabef711c234105"
    ),
    "HELP3O.cp312-win_amd64_bundle.zip": (
        "3ccad537b25260950221edae0ee81868b370f1321f36d3d0246d959332670fed"
    ),
    "HELP3O.cp313-win_amd64_bundle.zip": (
        "fd8787ecdf6ff1e7f893e61bdebfda261c129b726775fa41825bc3f4fbb85b1c"
    ),
}
"""The sha256 of the asset of `HELP3O_RELEASE` for each platform and Python version."""

_COVERED = "Python 3.11, 3.12 and 3.13 on Linux x86_64, macOS arm64 and x86_64, and Windows amd64"


def _binary_filename() -> str:
    """The name of the extension for this platform and Python version."""
    py_ver = f"{sys.version_info.major}{sys.version_info.minor}"
    system = platform.system().lower()
    machine = platform.machine().lower()
    if system == "linux":
        return f"HELP3O.cpython-{py_ver}-{machine}-linux-gnu.so"
    if system == "darwin":
        arch = "arm64" if machine in {"arm64", "aarch64"} else machine
        return f"HELP3O.cpython-{py_ver}-macosx_{arch}.so"
    if system == "windows":
        arch = "amd64" if machine in {"amd64", "x86_64"} else machine
        return f"HELP3O.cp{py_ver}-win_{arch}.pyd"
    return f"HELP3O.cp{py_ver}-{system}_{machine}"


def _asset_filename(binary_filename: str) -> str:
    """The name of the release asset that holds the extension."""
    if binary_filename.endswith(".pyd"):
        return binary_filename.removesuffix(".pyd") + "_bundle.zip"
    if "-macosx_" in binary_filename:
        return binary_filename.removesuffix(".so") + "_bundle.tar.gz"
    return binary_filename


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _download(url: str, destination: Path) -> None:
    """Download *url* to *destination* through a partial file, so a cut is not a cache hit."""
    partial = destination.with_name(f".{destination.name}.{os.getpid()}.part")
    try:
        with urllib.request.urlopen(url) as response, open(partial, "wb") as fh:
            for block in iter(lambda: response.read(1 << 20), b""):
                fh.write(block)
        partial.replace(destination)
    except OSError as exc:
        partial.unlink(missing_ok=True)
        raise DataError(
            f"could not download the HELP3O binary from {url}: {exc}. Without network, download "
            f"that file elsewhere and place it in {destination.parent}: it is checked "
            "against its pin before it is loaded",
            code="E204",
        ) from exc


def _bundle_members(archive: Path) -> Iterator[tuple[str, bytes]]:
    """Yield the name and the bytes of each file of a verified bundle."""
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as bundle:
            for name in bundle.namelist():
                yield name, bundle.read(name)
        return
    with tarfile.open(archive, "r:gz") as bundle:
        for member in bundle.getmembers():
            reader = bundle.extractfile(member) if member.isfile() else None
            if reader is not None:
                yield member.name, reader.read()


def _unpack_bundle(archive: Path, folder: Path) -> Path:
    """Make the files of *folder* equal to the members of a verified bundle, and return it."""
    folder.mkdir(parents=True, exist_ok=True)
    for name, payload in _bundle_members(archive):
        target = folder / Path(name).name
        if target.is_file() and target.read_bytes() == payload:
            continue
        partial = target.with_name(f".{target.name}.{os.getpid()}.part")
        partial.write_bytes(payload)
        partial.replace(target)
    return folder


def install() -> Path:
    """Return the verified extension of this platform, downloading and unpacking it once.

    The asset is checked against its sha256 pin in this very call. A bundle asset
    (macOS, Windows) is unpacked beside itself and the extension of the unpacked copy
    is returned. The extension is not loaded into this process here.
    """
    binary_filename = _binary_filename()
    asset = _asset_filename(binary_filename)
    sha256 = HELP3O_ASSETS.get(asset)
    if sha256 is None:
        raise SolverError(
            f"HELP3O has no pinned build for Python {sys.version_info.major}."
            f"{sys.version_info.minor} on {platform.system()} {platform.machine()} (asset "
            f"{asset}). Release {HELP3O_RELEASE} of {HELP3O_BINARIES_REPO} covers {_COVERED}. "
            "No extension is loaded without a pin, so run on one of these",
            code="E403",
        )
    folder = cache_dir() / "help3o" / HELP3O_RELEASE
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / asset
    if not target.is_file():
        url = (
            f"https://github.com/{HELP3O_BINARIES_REPO}/releases/download/{HELP3O_RELEASE}/{asset}"
        )
        _download(url, target)
    if _sha256(target) != sha256:
        raise SolverError(
            f"{target} does not hash to the pin of release {HELP3O_RELEASE}, so it is not "
            "loaded. Check the proxy, download the asset again, and report it at "
            "https://github.com/HydroModPy/HydroModPy/issues if it stays",
            code="E403",
        )
    if asset == binary_filename:
        return target
    return _unpack_bundle(target, folder / Path(binary_filename).stem) / binary_filename


def _load(binary_path: Path):
    """Load the HELP3O module from *binary_path*, preloading the bundle DLLs on Windows."""
    dll_token = None
    if sys.platform == "win32" and hasattr(os, "add_dll_directory"):
        try:
            dll_token = os.add_dll_directory(str(binary_path.parent))
        except FileNotFoundError:
            dll_token = None
        else:
            import ctypes

            for dll in sorted(binary_path.parent.glob("lib*.dll")):
                ctypes.WinDLL(str(dll))
    try:
        spec = importlib.util.spec_from_file_location("HELP3O", binary_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load HELP3O from {binary_path}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        if dll_token is not None:
            dll_token.close()


@lru_cache(maxsize=1)
def help3o():
    """The HELP3O Fortran module, loaded once per process from the verified extension.

    The extension is verified against its sha256 pin in this very call, before it is
    loaded into the process.
    """
    binary_path = install()
    try:
        return _load(binary_path)
    except (OSError, ImportError) as exc:
        raise SolverError(
            f"the HELP3O extension {binary_path} passed its sha256 check but did not load "
            f"on this system: {exc}",
            code="E403",
        ) from exc
