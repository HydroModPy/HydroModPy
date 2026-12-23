"""What a run is made of: the key of its solution, the edits of a script, its provenance.

Two runs with the same solution key give the same numbers, so the second one is not played. The
key is the SHA-256 of all that moves a number:

- the options of the site, the data, the mesh, the model, the solver, the transports and the time;
- the content of every file these options name, and of every file a source brought;
- the sources of HydroModPy, its plugins, the numeric packages and the solver binaries;
- the runs it starts from, by their own seal;
- the arrays a script changed in the Model.

The name of the run, the study, the figures and the exports are not in it.

A Model changed by a script cannot be built again from the project file alone. `write_edits` keeps
the arrays that differ in `edits.zarr/`, at the path they have in the Model (`K`, `wells/0/rate`), and
`edited` lays them back over the Model the project gives.
"""

from __future__ import annotations

import dataclasses
import hashlib
from collections.abc import Iterable, Mapping
from functools import cache
from importlib import metadata
from pathlib import Path
from typing import Any

import numpy as np
from pydantic import BaseModel

from hydromodpy.data.chronicles import SHAPEFILE_PARTS
from hydromodpy.errors import StoreError
from hydromodpy.io import read_document, sha256_file, sha256_value, write_document
from hydromodpy.platform import container_image
from hydromodpy.registry import GROUPS, entry_points
from hydromodpy.solvers import PACKAGES
from hydromodpy.store import FORMAT

PROVENANCE = "hydromodpy.provenance"

NUMERIC_PACKAGES = (*PACKAGES, "numpy", "pandas", "rasterio", "shapely", "triangle", "gmsh")
"""Packages whose version may move a number."""


# -- the key ----------------------------------------------------------------------------------


@cache
def source_digest() -> str:
    """The digest of the Python and TOML files of the installed HydroModPy.

    Returns
    -------
    str
        SHA-256 in hexadecimal.
    """
    package = Path(__file__).resolve().parents[1]
    h = hashlib.sha256()
    for path in sorted(p for p in package.rglob("*") if p.suffix in (".py", ".toml")):
        h.update(f"{path.relative_to(package).as_posix()} {sha256_file(path)}\n".encode())
    return h.hexdigest()


@cache
def packages() -> dict[str, str]:
    """Version of each numeric package that is installed.

    Returns
    -------
    dict[str, str]
        Version by package name.
    """
    out = {}
    for name in NUMERIC_PACKAGES:
        try:
            out[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            continue
    return out


def plugins_installed() -> list[str]:
    """`group:name distribution version` of every plugin of HydroModPy.

    Returns
    -------
    list[str]
        Sorted lines, one per plugin.
    """
    return sorted(
        f"{group}:{point.name} {point.dist.name} {point.dist.version}"
        for group in GROUPS
        for point in entry_points(group)
        if point.dist is not None
    )


def files_named(options: Any, root: Path) -> list[Path]:
    """The files the options name, wherever they sit. A relative path is read from `root`.

    A shapefile is several files: its attributes and its projection are read too.

    Parameters
    ----------
    options : Any
        Options, or a part of them: a path, a model, a mapping, a list or a plain value.
    root : Path
        Folder a relative path is read from.

    Returns
    -------
    list[Path]
        Files that exist, with the sidecar files of a shapefile.
    """
    if isinstance(options, Path):
        path = root / options.expanduser()
        if not path.is_file():
            return []
        if path.suffix.lower() != ".shp":
            return [path]
        return sorted(
            part
            for part in path.parent.iterdir()
            if part.stem == path.stem and part.suffix.lower() in SHAPEFILE_PARTS
        )
    if isinstance(options, BaseModel):
        options = [getattr(options, name) for name in type(options).model_fields]
    elif isinstance(options, Mapping):
        options = list(options.values())
    if isinstance(options, list | tuple):
        return [path for value in options for path in files_named(value, root)]
    return []


def input_rows(files: Iterable[Path], root: Path) -> list[dict]:
    """Path, size and SHA-256 of each input file, once, relative to the project when inside it.

    Parameters
    ----------
    files : Iterable[Path]
        Input files, a repeated one counted once. Set in `pipeline.run.Identity.of`.
    root : Path
        Folder of the project. From `Call.root`.

    Returns
    -------
    list[dict]
        One dict per file with `path`, `bytes` and `sha256`, sorted by path.
    """
    rows = {}
    for path in files:
        path = Path(path).resolve()
        shown = path.relative_to(root).as_posix() if path.is_relative_to(root) else path.as_posix()
        rows[shown] = {"path": shown, "bytes": path.stat().st_size, "sha256": sha256_file(path)}
    return [rows[name] for name in sorted(rows)]


def solution_key(
    options: Mapping[str, Any],
    inputs: list[dict],
    binaries: Iterable[Path] = (),
    parents: Iterable[Mapping[str, Any]] = (),
    edits: str | None = None,
) -> str:
    """The key of a solution, see the head of this file. `options` holds one dump per section.

    Parameters
    ----------
    options : Mapping[str, Any]
        One dump per section that moves a number.
    inputs : list[dict]
        Rows of the input files, from `runs.identity.input_rows`.
    binaries : Iterable[Path], optional
        Solver binaries and libraries. A missing one is skipped.
    parents : Iterable[Mapping[str, Any]], optional
        Rows of the runs it starts from, each with its `seal`.
    edits : str | None, optional
        Digest of the arrays a script changed, None when there are none. Set in
        `pipeline.run.Identity.key`.

    Returns
    -------
    str
        SHA-256 key in hexadecimal.
    """
    return sha256_value(
        {
            "options": options,
            # the content of a file counts, not the place it sits in
            "inputs": sorted(row["sha256"] for row in inputs),
            "code": source_digest(),
            "packages": packages(),
            "plugins": plugins_installed(),
            "binaries": {Path(b).name: sha256_file(b) for b in binaries if Path(b).is_file()},
            "parents": sorted(parent["seal"] for parent in parents),
            "edits": edits,
        }
    )


# -- the edits of a script --------------------------------------------------------------------


def leaves_of(value: Any, path: str = "") -> dict[str, Any]:
    """Every array and every plain value inside a Model, or a part of one, at its path.

    A part that holds others has a leaf too, `wells/`, which says how many and of what class: a
    field emptied by a script is not a field left alone.

    Parameters
    ----------
    value : Any
        Model, or a part of it. From `runs.identity._with_arrays` or set in
        `runs.identity.edits_between`.
    path : str, optional
        Path of `value` inside the Model, empty at the root. Set in `runs.identity.edits_between`.

    Returns
    -------
    dict[str, Any]
        Leaf by path, with a `<path>/` entry for each part that holds others.
    """
    kind = ""
    if dataclasses.is_dataclass(value):
        kind = type(value).__qualname__
        parts = [(f.name, getattr(value, f.name)) for f in dataclasses.fields(value)]
    elif isinstance(value, Mapping):
        parts = [(str(key), v) for key, v in value.items()]
    elif isinstance(value, tuple | list):
        parts = [(str(i), v) for i, v in enumerate(value)]
    else:
        return {path: value}
    return {f"{path}/": f"{kind} {len(parts)}"} | {
        name: leaf
        for key, part in parts
        for name, leaf in leaves_of(part, f"{path}/{key}" if path else key).items()
    }


def _with_arrays(value: Any, arrays: Mapping[str, np.ndarray], path: str = "") -> Any:
    """The same value with the arrays of `arrays` in the place of its own.

    Parameters
    ----------
    value : Any
        Model, or a part of it.
    arrays : Mapping[str, np.ndarray]
        Replacement arrays by path inside the Model. Set in `runs.identity.edited` or
        `runs.identity.edits_between`.
    path : str, optional
        Path of `value` inside the Model, empty at the root. Set in `runs.identity.edits_between`.

    Returns
    -------
    Any
        Copy with these arrays, or `value` itself when none lies under it.
    """

    def at(key: str) -> str:
        """Give the path of a child of the present part.

        Parameters
        ----------
        key : str
            Name or index of the child. Set in `runs.identity._with_arrays`.

        Returns
        -------
        str
            Path inside the Model, joined with `/`.
        """
        return f"{path}/{key}" if path else key

    if isinstance(value, np.ndarray) or value is None:
        return arrays.get(path, value)
    if not any(name.startswith(f"{path}/" if path else "") for name in arrays):
        return value
    if dataclasses.is_dataclass(value):
        new = {
            f.name: _with_arrays(getattr(value, f.name), arrays, at(f.name))
            for f in dataclasses.fields(value)
            if f.init
        }
        return dataclasses.replace(value, **new)
    if isinstance(value, Mapping):
        return {key: _with_arrays(v, arrays, at(str(key))) for key, v in value.items()}
    if isinstance(value, tuple | list):
        return type(value)(_with_arrays(v, arrays, at(str(i))) for i, v in enumerate(value))
    return value


@dataclasses.dataclass(frozen=True)
class Edits:
    """What a script changed in the Model the project gives.

    Parameters
    ----------
    arrays : dict[str, np.ndarray]
        Changed arrays by path inside the Model.
    digest : str
        Digest of every value of the changed fields, part of the solution key.
    lost : tuple[str, ...], optional
        Fields that changed in another way than by the values of an array.
    """

    arrays: dict[str, np.ndarray]
    digest: str  # of every value of the changed fields, part of the solution key
    lost: tuple[str, ...] = ()  # fields that changed in another way than by the values of an array


def edits_between(built: Any, given: Any, changed: Iterable[str]) -> Edits:
    """The arrays of the `changed` fields of a Model that differ from the ones the project gives.

    A field whose change is not only in the values of its arrays (a well more, another law) cannot
    be laid back over the Model: its name goes in `lost`, and the run says it cannot be replayed.

    Parameters
    ----------
    built : Any
        Model the project gives. From `Prepared.model`.
    given : Any
        Model of the script. From `Asked.model`.
    changed : Iterable[str]
        Names of the fields of the Model that changed. From `model.model.changed`.

    Returns
    -------
    Edits
        Arrays to keep, digest and lost fields.
    """
    arrays, lost, h = {}, [], hashlib.sha256()
    for name in sorted(changed):
        before, after = getattr(built, name), getattr(given, name)
        old, wanted = leaves_of(before, name), leaves_of(after, name)
        new = {
            path: leaf
            for path, leaf in wanted.items()
            if isinstance(leaf, np.ndarray) and not _same(old.get(path), leaf)
        }
        back = leaves_of(_with_arrays(before, new, name), name)
        if back.keys() == wanted.keys() and all(_same(back[p], wanted[p]) for p in wanted):
            arrays |= new
        else:
            lost.append(name)
        for path, leaf in wanted.items():
            if isinstance(leaf, np.ndarray):
                h.update(f"{path} {leaf.dtype.str} {leaf.shape}\n".encode())
                h.update(np.ascontiguousarray(leaf).tobytes())
            else:
                h.update(f"{path} {leaf!r}\n".encode())
    return Edits(arrays, h.hexdigest(), tuple(lost))


def _same(a: Any, b: Any) -> bool:
    """Whether two leaves of a Model are equal, NaN being equal to NaN.

    Parameters
    ----------
    a : Any
        Leaf of a Model. From `runs.identity.leaves_of` or set in `runs.identity.edits_between`.
    b : Any
        Leaf it is compared with. From `runs.identity.leaves_of` or set in
        `runs.identity.edits_between`.

    Returns
    -------
    bool
        True when both are equal.
    """
    if not isinstance(a, np.ndarray) or not isinstance(b, np.ndarray):
        return type(a) is type(b) and repr(a) == repr(b)
    floats = a.dtype.kind == "f" and b.dtype.kind == "f"
    return a.shape == b.shape and np.array_equal(a, b, equal_nan=floats)


def write_edits(folder: Path, edits: Edits) -> None:
    """Write the changed arrays in `edits.zarr/`, in the dtype of the Model.

    Parameters
    ----------
    folder : Path
        Run folder. From `RunFolder.path`.
    edits : Edits
        Changes of the script, from `runs.identity.edits_between`.
    """
    import zarr

    group = zarr.open_group(str(folder / "edits.zarr"), mode="w", zarr_format=3)
    group.attrs.update({"format": FORMAT, "title": "Arrays of the Model a script changed"})
    for name, array in edits.arrays.items():
        *parents, last = name.split("/")
        at = group
        for part in parents:
            at = at.require_group(part)
        at.create_array(last, data=np.asarray(array))


def edited(model: Any, folder: Path) -> Any:
    """The Model with the arrays of `edits.zarr/` laid over it, itself when there are none.

    Parameters
    ----------
    model : Any
        Model the project gives.
    folder : Path
        Run folder that may hold `edits.zarr/`. From `Run.path`.

    Returns
    -------
    Any
        Model with the edits, or `model` itself.
    """
    import zarr

    store = Path(folder) / "edits.zarr"
    if not store.is_dir():
        return model
    group = zarr.open_group(str(store), mode="r")
    arrays = {
        path: np.asarray(node[...])
        for path, node in group.members(max_depth=None)
        if isinstance(node, zarr.Array)
    }
    return _with_arrays(model, arrays)


# -- provenance -------------------------------------------------------------------------------


def write_provenance(folder: Path, document: Mapping[str, Any]) -> None:
    """Write provenance.json: who made the run, from what, and whether it can be played again.

    Parameters
    ----------
    folder : Path
        Run folder. From `RunFolder.path`.
    document : Mapping[str, Any]
        Fields of the run, added to the versions and plugins. They win over them. Set in
        `pipeline.run.Identity.write`.
    """
    own = {
        "hydromodpy": {"version": metadata.version("hydromodpy"), "sources": source_digest()},
        "packages": packages(),
        "plugins": plugins_installed(),
    }
    if image := container_image():
        own["image"] = image
    write_document(folder / "provenance.json", own | dict(document), PROVENANCE, str(FORMAT))


def provenance_of(folder: Path) -> dict:
    """The provenance document of a run.

    Parameters
    ----------
    folder : Path
        Run folder.

    Returns
    -------
    dict
        Content of `provenance.json`.

    Raises
    ------
    StoreError
        When the folder has no `provenance.json`.
    """
    try:
        return read_document(Path(folder) / "provenance.json", PROVENANCE)
    except FileNotFoundError:
        raise StoreError(f"{folder} has no provenance.json, it is no run", code="E800") from None
