"""Read a project: its base files, the file, the overlays, then `--set`, laid over one another.

Each layer is laid over the one below it with the options classes in hand:

- a short form becomes its table first, so `K = "1e-5 m/s"` and `K = { map = "k" }` meet as tables;
- two tables merge key by key, and a way of a table (`map`) drops the other ways of the layer
  below (`value`), see `Options.choices`;
- a [solver] or [transport.x] that names another solver drops the keys of the former one;
- a list of tables that carry a `name` merges by name, any other list is replaced;
- `unset = ["data.runoff"]` at the top of a file takes keys of the layers below away first;
- a relative path is read from the folder of the file that writes it.

Every key keeps the name of the layer that wrote it, so a refusal says where to look. A file whose
name ends in `.json` holds the same tables in JSON.
"""

from __future__ import annotations

import copy
import json
import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

from hydromodpy.config.check import check
from hydromodpy.config.schema import Document, ProjectBase, project_class
from hydromodpy.errors import ConfigError, nearest
from hydromodpy.options import (
    Options,
    class_of,
    entry_annotation,
    field_at,
    reads_path,
    reads_text,
)
from hydromodpy.units import parse

OLD_SECTIONS = {
    "base_config": "base",
    "domain": "[model]",
    "flow": "[model]",
    "geographic": "[site]",
    "simulation": "[run]",
    "spinup": '[run] spinup, with mode = "spinup"',
    "recharge_estimates": "[model] recharge_estimates",
    "publication": "[study]",
    "observation": "[run] points",
    "display": "[figures]",
    "overview": '[run] mode = "prepare", with report = true in [figures]',
    "workflow": "[run] mode",
    "schema": "nothing, delete it",
    "config": "the top of the file, a JSON request is the project itself",
}
"""Root section of a HydroModPy 2 project, or of its JSON request -> where its keys went."""

SELECTORS = ("name", "solver")
"""Keys that pick the class of a table in a union, see `solvers.options_class`."""

SHOWN_ERRORS = 5
"""Broken keys a refusal names, the rest would hide the first ones."""

Path_ = tuple[str, ...]


@dataclass
class _Layer:
    """One file, overlay or group of `--set` values, and how its relative paths are read.

    Parameters
    ----------
    origin : str
        File, overlay or `--set` key that wrote the layer.
    values : dict
        Tables of the layer.
    prefix : str, optional
        Path from the project root to the folder of the file, empty when it is the root.
    unset : tuple[str, ...], optional
        Dotted keys of the layers below that this one takes away.
    """

    origin: str
    values: dict
    prefix: str = ""  # from the project root to the folder of the file, "" when it is the root
    unset: tuple[str, ...] = ()  # dotted keys of the layers below this one takes away


@dataclass
class _Laid:
    """The tables laid so far and the origin of each of their keys.

    Parameters
    ----------
    values : dict, optional
        Tables laid so far.
    origins : dict[Path_, str], optional
        Layer that wrote each key, by the path of the key.
    """

    values: dict = field(default_factory=dict)
    origins: dict[Path_, str] = field(default_factory=dict)

    def forget(self, path: Path_) -> None:
        """Drop the origins of a key and of everything under it.

        Parameters
        ----------
        path : Path_
            Path of the key.
        """
        for known in [k for k in self.origins if k[: len(path)] == path]:
            del self.origins[known]


# -- laying one layer over the others ---------------------------------------------------------


def _unset(laid: _Laid, dotted: str, origin: str) -> None:
    """Take a key, or an entry of a list by its name, away from the layers below.

    Parameters
    ----------
    laid : _Laid
        Tables laid so far, changed in place. Set in `config.load.laid_over`.
    dotted : str
        Dotted key, or entry of a list by its name. Set in `config.load.laid_over`.
    origin : str
        Layer that asks, for the refusal. Set in `config.load.laid_over`.

    Raises
    ------
    ConfigError
        When no layer below writes the key.
    """
    *parents, last = path = keys_of(dotted)
    at: Any = laid.values
    for key in parents:
        if isinstance(at, list):
            at = next((row for row in at if row.get("name") == key), None)
        else:
            at = at.get(key) if isinstance(at, dict) else None
    if isinstance(at, dict) and last in at:
        del at[last]
    elif _named(at) and any(row["name"] == last for row in at):
        at[:] = [row for row in at if row["name"] != last]
    else:
        raise ConfigError(
            f"unset names {dotted}, which no file below writes, remove it ({origin})", code="E101"
        )
    laid.forget(path)


def _rebased(value: Any, annotation: Any, layer: _Layer) -> Any:
    """A relative path as the project root reads it. Every other value goes through as it is.

    Parameters
    ----------
    value : Any
        Value written by a layer. Set in `config.load._laid_value`.
    annotation : Any
        Type annotation of the key, which says whether it is a path. Set in `config.load._lay`.
    layer : _Layer
        Layer that writes the value. Set in `config.load.laid_over`.

    Returns
    -------
    Any
        Relative path read from the project root, any other value unchanged.
    """
    if isinstance(value, list):
        entry = entry_annotation(annotation, list)
        return [_rebased(v, entry, layer) for v in value] if entry is not None else value
    if not (layer.prefix and isinstance(value, str) and reads_path(annotation, value)):
        return value
    if value.startswith(("/", "~", "data:")) or "://" in value:
        return value
    return os.path.normpath(Path(layer.prefix) / value)  # pathlib keeps the `..`


def _named(value: Any) -> bool:
    """Tell whether a value is a list of tables that all carry a `name`.

    Parameters
    ----------
    value : Any
        Value of a key. Set in `config.load._laid_value` or `config.load._unset`.

    Returns
    -------
    bool
        True for such a list, also for an empty one.
    """
    return isinstance(value, list) and all(isinstance(v, dict) and "name" in v for v in value)


def _drop_the_other_ways(cls: type[Options], below: dict, above: dict) -> list[str]:
    """The keys of `below` that a way written by `above` replaces.

    Parameters
    ----------
    cls : type[Options]
        Options class of the table, which declares the ways. Set in `config.load._lay`.
    below : dict
        Table of the layers below. From `_Laid.values` or set in `config.load._laid_value`.
    above : dict
        Table laid over it. Set in `config.load._laid_value` or `config.load.laid_over`.

    Returns
    -------
    list[str]
        Keys of `below` to drop.
    """
    dropped: list[str] = []
    for ways in cls.ways():
        written = [way for way in ways if way in above]
        if len(written) != 1:
            continue
        kept = {written[0], *ways[written[0]]}
        for way, keys in ways.items():
            dropped += [key for key in (way, *keys) if key not in kept and key in below]
    value = above.get("value")
    if isinstance(value, str) and "unit" in below and "unit" not in above and _with_unit(value):
        dropped.append("unit")  # "0.8 mm/day" brings its own, the one below was for other numbers
    return list(dict.fromkeys(dropped))  # two ways may share a key, `unit`


def _with_unit(text: str) -> bool:
    """Whether a text is a number followed by its unit.

    Parameters
    ----------
    text : str
        Text value of a key. Set in `config.load._drop_the_other_ways`.

    Returns
    -------
    bool
        True when `units.parse` finds a unit.
    """
    try:
        return bool(parse(text)[1])
    except ValueError:
        return False


def _lay(laid: _Laid, below: dict, above: dict, annotation: Any, path: Path_, layer: _Layer):
    """Lay the table `above` of a layer over `below`, in place.

    Parameters
    ----------
    laid : _Laid
        Tables laid so far, whose origins are updated. Set in `config.load.laid_over`.
    below : dict
        Table changed in place. From `_Laid.values` or set in `config.load._laid_value`.
    above : dict
        Table of the layer. Set in `config.load._laid_value` or `config.load.laid_over`.
    annotation : Any
        Type annotation of the table.
    path : Path_
        Path of the table.
    layer : _Layer
        Layer that writes `above`. Set in `config.load.laid_over`.
    """
    entry = entry_annotation(annotation, dict)
    cls = None if entry is not None else class_of(annotation, above)
    if cls is not None:
        for key in SELECTORS:
            # the same key also names a run or a site: only a union of classes makes it a selector
            if key in above and class_of(annotation, below | {key: above[key]}) is not class_of(
                annotation, below
            ):
                below.clear()
                laid.forget(path)
        for key in _drop_the_other_ways(cls, below, above):
            del below[key]
            laid.forget((*path, key))
        cls = class_of(annotation, below | above)
    for key, value in above.items():
        known = cls.model_fields.get(key) if cls is not None else None
        inner = entry if entry is not None else known.annotation if known is not None else None
        below[key] = _laid_value(laid, below.get(key), value, inner, (*path, key), layer)


def _laid_value(
    laid: _Laid, old: Any, new: Any, annotation: Any, path: Path_, layer: _Layer
) -> Any:
    """The value of one key once `new` is laid over `old`.

    Parameters
    ----------
    laid : _Laid
        Tables laid so far, whose origins are updated. Set in `config.load.laid_over`.
    old : Any
        Value of the layers below, None when there is none. Set in `config.load._lay`.
    new : Any
        Value the layer writes. Set in `config.load._lay`.
    annotation : Any
        Type annotation of the key, None when unknown. Set in `config.load._lay`.
    path : Path_
        Path of the key. Set in `config.load._lay`.
    layer : _Layer
        Layer that writes `new`. Set in `config.load.laid_over`.

    Returns
    -------
    Any
        Value of the key.
    """
    cls = class_of(annotation, new) if annotation is not None else None
    if cls is not None and entry_annotation(annotation, list) is None:
        new = cls.expand(new)
    if isinstance(new, dict):
        if not isinstance(old, dict):
            laid.forget(path)
            old = {}
        laid.origins[path] = layer.origin
        _lay(laid, old, new, annotation, path, layer)
        return old
    if _named(new) and _named(old) and new:
        rows = {row["name"]: row for row in old}
        for row in new:
            entry = entry_annotation(annotation, list)
            spot = (*path, row["name"])
            rows[row["name"]] = _laid_value(laid, rows.get(row["name"]), row, entry, spot, layer)
        return list(rows.values())
    laid.forget(path)
    laid.origins[path] = layer.origin
    if isinstance(new, list) and any(isinstance(v, dict) for v in new):
        entry = entry_annotation(annotation, list)
        return [
            _laid_value(laid, None, v, entry, (*path, str(i)), layer) for i, v in enumerate(new)
        ]
    return _rebased(new, annotation, layer)


# -- reading the layers -----------------------------------------------------------------------


def read_tables(path: Path) -> dict:
    """The tables of a project file, TOML, or JSON when its name ends in `.json`.

    A form, a portal or another program writes JSON more easily than TOML. The two hold the same
    tables under the same names, and a date is a text in JSON.

    Parameters
    ----------
    path : Path
        TOML or JSON file. From `api.verbs.project_file` or set in `config.load.laid_over`.

    Returns
    -------
    dict
        Its tables.

    Raises
    ------
    ConfigError
        When the file is missing or does not parse.
    """
    path = Path(path)
    kind = "JSON" if path.suffix.lower() == ".json" else "TOML"
    try:
        text = path.read_text(encoding="utf-8")
        return tables_of_json(text) if kind == "JSON" else tomllib.loads(text)
    except FileNotFoundError:
        raise ConfigError(f"no project file at {path}, check the path", code="E102") from None
    except (ValueError, RecursionError) as error:  # both parsers and the encoding raise it
        raise ConfigError(
            f"{path} is not valid {kind} ({error}), correct it", code="E101"
        ) from None


def tables_of_json(text: str) -> dict:
    """The tables a JSON text holds.

    `null` is a key that is not written, because a form sends its empty fields that way.

    Parameters
    ----------
    text : str
        JSON text. Set in `config.load.read_tables`.

    Returns
    -------
    dict
        Tables, without the keys whose value is `null`.

    Raises
    ------
    ValueError
        When the text does not parse, holds no table, writes a key twice, or a number that is not
        finite.
    """

    def table(pairs: list[tuple[str, Any]]) -> dict:
        """Build one table, refused when a key comes twice.

        Parameters
        ----------
        pairs : list[tuple[str, Any]]
            Keys and values of the table, in the order of the text.

        Returns
        -------
        dict
            Table, without its empty keys.
        """
        names = [name for name, _ in pairs]
        if twice := [name for name in dict.fromkeys(names) if names.count(name) > 1]:
            raise ValueError(f"the key {twice[0]!r} is written twice")
        return {name: value for name, value in pairs if value is not None}

    def refused(word: str) -> None:
        """Refuse NaN and the infinities, which JSON does not have.

        Parameters
        ----------
        word : str
            Word read, `NaN` for instance.
        """
        raise ValueError(f"{word} is no JSON number")

    found = json.loads(text, object_pairs_hook=table, parse_constant=refused)
    if not isinstance(found, dict):
        raise ValueError("a project is one object, { ... }")
    return found


def root_of(path: Path) -> Path:
    """The folder the relative paths of a project file start from: its own.

    A run and a calibration session keep project files in their folders, `<root>/runs/<run>/` and
    `<root>/sessions/<session>/found/`: these were written for the project they are in.

    Parameters
    ----------
    path : Path
        Project file.

    Returns
    -------
    Path
        Folder of the project.
    """
    folder = Path(path).resolve().parent
    if (folder / "outcome.json").is_file() or (folder / "session.json").is_file():
        return folder.parent.parent
    return folder.parents[2] if (folder.parent / "session.json").is_file() else folder


def _layers_of(path: Path, root: Path, reading: tuple[Path, ...] = ()) -> list[_Layer]:
    """The base files of a file, theirs first, then the file itself.

    Parameters
    ----------
    path : Path
        Project file or overlay, resolved. Set in `config.load.laid_over`.
    root : Path
        Folder of the project. From `Document.root`.
    reading : tuple[Path, ...], optional
        Files being read above this one, to refuse a loop.

    Returns
    -------
    list[_Layer]
        Layers of the base files, then of the file.

    Raises
    ------
    ConfigError
        When base files read each other, or the file is not valid or is of HydroModPy 2.
    """
    if path in reading:
        chain = " -> ".join(p.name for p in (*reading, path))
        raise ConfigError(f"base files read each other ({chain}), remove one", code="E101")
    values = read_tables(path)
    _refuse_the_old_form(path, values)
    bases = _texts_of(values, "base", path)
    folder = root_of(path)
    layers = [
        layer
        for base in bases
        for layer in _layers_of((folder / base).resolve(), root, (*reading, path))
    ]
    prefix = "" if folder == root else str(folder.relative_to(root, walk_up=True))
    unset = _texts_of(values, "unset", path)
    return [*layers, _Layer(str(path.relative_to(root, walk_up=True)), values, prefix, unset)]


def files_of(path: Path | str) -> list[Path]:
    """A project file and the files its `base` names, at any depth, the first bases first.

    Parameters
    ----------
    path : Path | str
        Project file.

    Returns
    -------
    list[Path]
        Absolute paths, each one once.
    """
    path = Path(path).resolve()
    root = root_of(path)
    return list(dict.fromkeys((root / layer.origin).resolve() for layer in _layers_of(path, root)))


def _texts_of(values: dict, key: str, path: Path) -> tuple[str, ...]:
    """Take a text, or a list of texts, out of the top of a file.

    Parameters
    ----------
    values : dict
        Tables of the file, from which `key` is removed. From `config.load.read_tables`.
    key : str
        "base" or "unset".
    path : Path
        File, for the refusal. Set in `config.load.laid_over`.

    Returns
    -------
    tuple[str, ...]
        The texts.

    Raises
    ------
    ConfigError
        When the value is not a text or a list of texts.
    """
    found = values.pop(key, [])
    found = [found] if isinstance(found, str) else found
    if not isinstance(found, list) or not all(isinstance(text, str) for text in found):
        raise ConfigError(f"{key} is a text or a list of texts ({path})", code="E101")
    return tuple(found)


def _refuse_the_old_form(path: Path, values: dict) -> None:
    """Refuse a project of HydroModPy 2 with the new place of each of its sections.

    Parameters
    ----------
    path : Path
        File, for the refusal. Set in `config.load.laid_over`.
    values : dict
        Tables of the file. From `config.load.read_tables`.

    Raises
    ------
    ConfigError
        When the file has a section of HydroModPy 2.
    """
    old = [key for key in values if key in OLD_SECTIONS]
    if old:
        places = ", ".join(f"{key} -> {OLD_SECTIONS[key]}" for key in old)
        raise ConfigError(
            f"{path} is written for HydroModPy 2 ({places}), rewrite it in the sections of this "
            "version, `hmp init` writes an example",
            code="E101",
        )


def read_assignments(texts: tuple[str, ...] | list[str]) -> dict[str, Any]:
    """The `key.path=value` texts of a command line, as the `set` argument of `load`.

    The right side is a TOML value, and a text when it does not parse or when the key only takes
    a text (`--set run.name=2024`). A key with a dot is quoted (`data.maps."k.2024".path=...`).

    Parameters
    ----------
    texts : tuple[str, ...] | list[str]
        The `key.path=value` texts of a command line.

    Returns
    -------
    dict[str, Any]
        Value of each dotted key.

    Raises
    ------
    ConfigError
        When a text has no "=" or its key is not a key.
    """
    out = {}
    for text in texts:
        key, equal, right = text.partition("=")
        if not equal:
            raise ConfigError(f"--set {text!r} has no '=', write key.path=value", code="E101")
        value = value_of(right)
        known = field_at(project_class(), keys_of(key))
        if not isinstance(value, str) and known is not None and reads_text(known.annotation):
            value = right.strip()
        out[key.strip()] = value
    return out


def value_of(text: str) -> Any:
    """A value written on a command line, read as TOML, and the text itself when it is not TOML.

    Parameters
    ----------
    text : str
        Right side of an assignment. Set in `api.verbs.figure` or `config.load.read_assignments`.

    Returns
    -------
    Any
        TOML value, or the stripped text.
    """
    try:
        return tomllib.loads(f"v = {text.strip()}")["v"]
    except tomllib.TOMLDecodeError:
        return text.strip()


def keys_of(dotted: str) -> Path_:
    """The keys of a dotted path, a quoted one kept whole.

    Parameters
    ----------
    dotted : str
        Dotted key.

    Returns
    -------
    Path_
        Its parts.

    Raises
    ------
    ConfigError
        When the text is not a key.
    """
    try:
        table = tomllib.loads(f"{dotted} = 0")
    except tomllib.TOMLDecodeError:
        raise ConfigError(f"{dotted!r} is not a key, write section.key", code="E101") from None
    keys = []
    while isinstance(table, dict):
        key, table = next(iter(table.items()))
        keys.append(key)
    return tuple(keys)


def _tables_of(assignments: Mapping[str, Any]) -> dict:
    """The tables a mapping of dotted keys writes.

    Parameters
    ----------
    assignments : Mapping[str, Any]
        Values by dotted key. Set in `config.load.laid_over`.

    Returns
    -------
    dict
        Nested tables.
    """
    out: dict = {}
    for dotted, value in assignments.items():
        *parents, last = keys_of(dotted)
        table = out
        for key in parents:
            table = table.setdefault(key, {})
        table[last] = value
    return out


def read(path: Path | str, overlays: tuple = (), set: Mapping[str, Any] | None = None) -> Document:  # noqa: A002
    """The tables of a project file once laid, before any validation.

    Parameters
    ----------
    path : Path | str
        Project file.
    overlays : tuple, optional
        Files laid over it, in order.
    set : Mapping[str, Any] | None, optional
        Values by dotted key, laid last.

    Returns
    -------
    Document
        Laid tables with the origin of each key.
    """
    path = Path(path).resolve()
    return laid_over(Document(root_of(path), {}, {}), (path, *overlays), set)


def laid_over(
    document: Document,
    overlays: tuple = (),
    set: Mapping[str, Any] | None = None,  # noqa: A002
) -> Document:
    """A document with project files, then the values of `set`, laid over it.

    Parameters
    ----------
    document : Document
        Tables laid so far, which are not changed.
    overlays : tuple, optional
        Project files laid over it, in order. Set in `campaign.run._cases_of` or `config.load.read`.
    set : Mapping[str, Any] | None, optional
        Values by dotted key, laid last.

    Returns
    -------
    Document
        New document.
    """
    laid = _Laid(copy.deepcopy(dict(document.values)), dict(document.origins))
    layers = [
        layer for path in overlays for layer in _layers_of(Path(path).resolve(), document.root)
    ]
    # one key at a time, so `--set model.K=... --set model.K.unit=...` reads in the order given
    layers += [
        _Layer(f"--set {dotted}", _tables_of({dotted: value}))
        for dotted, value in (set or {}).items()
    ]
    for layer in layers:
        for dotted in layer.unset:
            _unset(laid, dotted, layer.origin)
        _lay(laid, laid.values, layer.values, project_class(), (), layer)
    return Document(document.root, laid.values, laid.origins)


# -- validating them --------------------------------------------------------------------------


def _where(document: Document, loc: tuple) -> tuple[Path_, str]:
    """The key an error of the schema is about, and the layer that wrote it.

    The schema puts the names of its classes and validators in the path of an error. They are
    no keys of the project, so a part the tables do not hold is left out, except the last one.

    Parameters
    ----------
    document : Document
        Laid tables of the project.
    loc : tuple
        Path of a schema error. Set in `config.load.project_of`.

    Returns
    -------
    keys : Path_
        Parts of the key the error is about.
    origin : str
        Layer that wrote it, "the project" when none did.
    """
    keys: list[str] = []
    at: Any = document.values
    for i, part in enumerate(loc):
        if isinstance(at, Mapping) and part in at:
            at = at[part]
        elif isinstance(at, list) and isinstance(part, int) and part < len(at):
            at = at[part]
        elif i < len(loc) - 1 or not isinstance(part, str) or not part.isidentifier():
            continue
        keys.append(str(part))
    for n in range(len(keys), -1, -1):
        if tuple(keys[:n]) in document.origins:
            return tuple(keys), document.origins[tuple(keys[:n])]
    return tuple(keys), "the project"


def _sentence(document: Document, error: Mapping[str, Any]) -> str:
    """Write the refusal of one schema error.

    Parameters
    ----------
    document : Document
        Laid tables of the project.
    error : Mapping[str, Any]
        One entry of `ValidationError.errors()`. Set in `config.load.project_of`.

    Returns
    -------
    str
        Sentence with the key, the message and the layer.
    """
    keys, origin = _where(document, error["loc"])
    message = error["msg"].removeprefix("Value error, ")
    if error["type"] == "extra_forbidden":
        *parents, key = keys
        listed = [isinstance(document_at(document, parents[:i]), list) for i in range(len(parents))]
        names = tuple(p for p, rank in zip(parents, listed, strict=True) if not rank)
        above = field_at(project_class(), names, document.values)
        annotation = above.annotation if above is not None else project_class()
        annotation = entry_annotation(annotation, list) or annotation
        cls = class_of(annotation, document_at(document, parents))
        known = list(cls.model_fields) if cls is not None else []
        message = f"no such key{nearest(key, known)}"
    return f"{'.'.join(keys) or 'the project'}: {message} ({origin})"


def document_at(document: Document, keys: list[str] | Path_) -> Any:
    """The value at a path of keys, None when a part is absent. A number is a rank in a list.

    Parameters
    ----------
    document : Document
        Laid tables of the project.
    keys : list[str] | Path_
        Parts of the path.

    Returns
    -------
    Any
        Value at the path, None when a part is absent.
    """
    at: Any = document.values
    for key in keys:
        if isinstance(at, list) and key.isdigit() and int(key) < len(at):
            at = at[int(key)]
        else:
            at = at.get(key) if isinstance(at, Mapping) else None
    return at


def project_of(document: Document) -> ProjectBase:
    """The Project of the laid tables, refused with E101 and the first broken keys.

    Parameters
    ----------
    document : Document
        Laid tables, from `config.load.laid_over`.

    Returns
    -------
    ProjectBase
        Checked project.

    Raises
    ------
    ConfigError
        When a key is broken or a rule between sections is.
    """
    try:
        project = project_class().model_validate(document.values)
    except ValidationError as error:
        # a key of a union fails once per class it could be: one sentence each is enough
        lines = list(dict.fromkeys(_sentence(document, e) for e in error.errors()))
        more = f"; and {len(lines) - SHOWN_ERRORS} more" if len(lines) > SHOWN_ERRORS else ""
        raise ConfigError("; ".join(lines[:SHOWN_ERRORS]) + more, code="E101") from None
    return check(project.placed(document))


def from_dict(tables: Mapping[str, Any], root: Path | str = ".") -> ProjectBase:
    """The Project of tables written in Python, the ones a project file would hold.

    `root` is the folder of the project: its runs go there and a relative path is read from it.

    Parameters
    ----------
    tables : Mapping[str, Any]
        Tables of a project.
    root : Path | str, optional
        Folder of the project.

    Returns
    -------
    ProjectBase
        Checked project.
    """
    return project_of(Document(Path(root).expanduser().resolve(), copy.deepcopy(dict(tables)), {}))


def load(path: Path | str, overlays: tuple = (), set: Mapping[str, Any] | None = None) -> BaseModel:  # noqa: A002
    """The Project of a file, its overlays laid over it, then the values of `set`.

    `set` maps a dotted key to a value: `load("p.toml", set={"model.K": "2e-4 m/s"})`.

    Parameters
    ----------
    path : Path | str
        Project file.
    overlays : tuple, optional
        Files laid over it, in order.
    set : Mapping[str, Any] | None, optional
        Values by dotted key, laid last.

    Returns
    -------
    BaseModel
        Checked project.
    """
    return project_of(read(path, overlays, set))
