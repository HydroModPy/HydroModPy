"""Read a project: its base files, the file, the overlays, then `--set`, laid over one another.

Each layer is laid over the one below it with the options classes in hand:

- a short form becomes its table first, so `K = "1e-5 m/s"` and `K = { map = "k" }` meet as tables;
- two tables merge key by key, and a way of a table (`map`) drops the other ways of the layer
  below (`value`), see `Options.choices`;
- a [solver] or [transport.x] that names another solver drops the keys of the former one;
- a list of tables that carry a `name` merges by name, any other list is replaced;
- `unset = ["data.runoff"]` at the top of a file takes keys of the layers below away first;
- a relative path is read from the folder of the file that writes it.

Every key keeps the name of the layer that wrote it, so a refusal says where to look.
"""

from __future__ import annotations

import copy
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
    "spinup": "[run] spinup",
    "recharge_estimates": "[model] recharge_estimates",
    "publication": "[study]",
    "observation": "[run] points",
    "display": "[figures]",
    "workflow": "nothing, delete it",
}
"""Root section of a HydroModPy 2 project -> where its keys went."""

SELECTORS = ("name", "solver")
"""Keys that pick the class of a table in a union, see `solvers.options_class`."""

SHOWN_ERRORS = 5
"""Broken keys a refusal names, the rest would hide the first ones."""

Path_ = tuple[str, ...]


@dataclass
class _Layer:
    """One file, overlay or group of `--set` values, and how its relative paths are read."""

    origin: str
    values: dict
    prefix: str = ""  # from the project root to the folder of the file, "" when it is the root
    unset: tuple[str, ...] = ()  # dotted keys of the layers below this one takes away


@dataclass
class _Laid:
    """The tables laid so far and the origin of each of their keys."""

    values: dict = field(default_factory=dict)
    origins: dict[Path_, str] = field(default_factory=dict)

    def forget(self, path: Path_) -> None:
        """Drop the origins of a key and of everything under it."""
        for known in [k for k in self.origins if k[: len(path)] == path]:
            del self.origins[known]


# -- laying one layer over the others ---------------------------------------------------------


def _unset(laid: _Laid, dotted: str, origin: str) -> None:
    """Take a key, or an entry of a list by its name, away from the layers below."""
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
    """A relative path as the project root reads it. Every other value goes through as it is."""
    if isinstance(value, list):
        entry = entry_annotation(annotation, list)
        return [_rebased(v, entry, layer) for v in value] if entry is not None else value
    if not (layer.prefix and isinstance(value, str) and reads_path(annotation, value)):
        return value
    if value.startswith(("/", "~", "data:")) or "://" in value:
        return value
    return os.path.normpath(Path(layer.prefix) / value)  # pathlib keeps the `..`


def _named(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, dict) and "name" in v for v in value)


def _drop_the_other_ways(cls: type[Options], below: dict, above: dict) -> list[str]:
    """The keys of `below` that a way written by `above` replaces."""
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
    """Whether a text is a number followed by its unit."""
    try:
        return bool(parse(text)[1])
    except ValueError:
        return False


def _lay(laid: _Laid, below: dict, above: dict, annotation: Any, path: Path_, layer: _Layer):
    """Lay the table `above` of a layer over `below`, in place."""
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
    """The value of one key once `new` is laid over `old`."""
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


def read_toml(path: Path) -> dict:
    """A TOML file as a dict, refused with E101 when it does not parse."""
    try:
        return tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"no project file at {path}, check the path", code="E102") from None
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise ConfigError(
            f"{path} is not valid TOML ({error}), fix the line it names", code="E101"
        ) from None


def root_of(path: Path) -> Path:
    """The folder the relative paths of a project file start from: its own.

    A run and a calibration session keep project files in their folders, `<root>/runs/<run>/` and
    `<root>/sessions/<session>/found/`: these were written for the project they are in.
    """
    folder = Path(path).resolve().parent
    if (folder / "outcome.json").is_file() or (folder / "session.json").is_file():
        return folder.parent.parent
    return folder.parents[2] if (folder.parent / "session.json").is_file() else folder


def _layers_of(path: Path, root: Path, reading: tuple[Path, ...] = ()) -> list[_Layer]:
    """The base files of a file, theirs first, then the file itself."""
    if path in reading:
        chain = " -> ".join(p.name for p in (*reading, path))
        raise ConfigError(f"base files read each other ({chain}), remove one", code="E101")
    values = read_toml(path)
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


def _texts_of(values: dict, key: str, path: Path) -> tuple[str, ...]:
    """Take a text, or a list of texts, out of the top of a file."""
    found = values.pop(key, [])
    found = [found] if isinstance(found, str) else found
    if not isinstance(found, list) or not all(isinstance(text, str) for text in found):
        raise ConfigError(f"{key} is a text or a list of texts ({path})", code="E101")
    return tuple(found)


def _refuse_the_old_form(path: Path, values: dict) -> None:
    """Refuse a project of HydroModPy 2 with the new place of each of its sections."""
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
    """A value written on a command line, read as TOML, and the text itself when it is not TOML."""
    try:
        return tomllib.loads(f"v = {text.strip()}")["v"]
    except tomllib.TOMLDecodeError:
        return text.strip()


def keys_of(dotted: str) -> Path_:
    """The keys of a dotted path, a quoted one kept whole."""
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
    """The tables a mapping of dotted keys writes."""
    out: dict = {}
    for dotted, value in assignments.items():
        *parents, last = keys_of(dotted)
        table = out
        for key in parents:
            table = table.setdefault(key, {})
        table[last] = value
    return out


def read(path: Path | str, overlays: tuple = (), set: Mapping[str, Any] | None = None) -> Document:  # noqa: A002
    """The tables of a project file once laid, before any validation."""
    path = Path(path).resolve()
    return laid_over(Document(root_of(path), {}, {}), (path, *overlays), set)


def laid_over(
    document: Document,
    overlays: tuple = (),
    set: Mapping[str, Any] | None = None,  # noqa: A002
) -> Document:
    """A document with project files, then the values of `set`, laid over it."""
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
    """The value at a path of keys, None when a part is absent. A number is a rank in a list."""
    at: Any = document.values
    for key in keys:
        if isinstance(at, list) and key.isdigit() and int(key) < len(at):
            at = at[int(key)]
        else:
            at = at.get(key) if isinstance(at, Mapping) else None
    return at


def project_of(document: Document) -> ProjectBase:
    """The Project of the laid tables, refused with E101 and the first broken keys."""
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
    """
    return project_of(Document(Path(root).expanduser().resolve(), copy.deepcopy(dict(tables)), {}))


def load(path: Path | str, overlays: tuple = (), set: Mapping[str, Any] | None = None) -> BaseModel:  # noqa: A002
    """The Project of a file, its overlays laid over it, then the values of `set`.

    `set` maps a dotted key to a value: `load("p.toml", set={"model.K": "2e-4 m/s"})`.
    """
    return project_of(read(path, overlays, set))
