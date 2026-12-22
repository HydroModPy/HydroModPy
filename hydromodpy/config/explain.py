"""Say what a key of a project file means, and bring an older file to the names of today."""

from __future__ import annotations

import types
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, Union, get_args, get_origin

from pydantic.fields import FieldInfo

from hydromodpy.config.load import document_at, read_toml
from hydromodpy.config.schema import ProjectBase, project_class
from hydromodpy.config.write import toml_text
from hydromodpy.errors import NotFoundError, nearest
from hydromodpy.options import (
    Options,
    class_of,
    classes_of,
    description_of,
    entry_annotation,
    field_at,
)
from hydromodpy.runs.changes import Changes, changes

FORMS = {bool: "true or false", int: "integer", float: "number", str: "text", Path: "path"}
"""What a type is called in front of a user."""


def _form(annotation: Any) -> str:
    """A type in words: `number`, `"fill" or "breach"`, `table`."""
    origin = get_origin(annotation)
    if origin is Literal:
        return " or ".join(f'"{v}"' if isinstance(v, str) else str(v) for v in get_args(annotation))
    if origin in (Union, types.UnionType):
        parts = [_form(a) for a in get_args(annotation) if a is not type(None)]
        return " or ".join(dict.fromkeys(parts))
    if origin in (list, tuple):
        inner = dict.fromkeys(_form(a) for a in get_args(annotation) if a is not Ellipsis)
        return f"list of {' and '.join(inner)}"
    if origin is dict or classes_of(annotation):
        return "table"
    if origin is not None:  # Annotated: the type it carries
        return _form(get_args(annotation)[0])
    return FORMS.get(annotation, getattr(annotation, "__name__", "value"))


def explain(key: str, project: ProjectBase | None = None) -> dict[str, Any]:
    """What a dotted key means: its description, its form, its default, and who wrote it.

    The key of a table lists the keys under it. A key nobody knows is refused with the nearest one.
    """
    keys = tuple(key.split("."))
    document = project.document if project is not None else None
    tables = document.values if document is not None else None
    found = field_at(project_class(), keys, tables)
    if found is None:
        hint = nearest(key, every_key()) or ", `hmp config explain model` lists the keys"
        raise NotFoundError(f"no key {key!r} in a project file{hint}", code="E002")
    out: dict[str, Any] = {
        "key": key,
        "description": description_of(found),
        "form": _forms_of(keys, tables) or _form(found.annotation),
        "required": found.is_required(),
        "default": _defaults_of(keys, tables) or _default(found),
    }
    if document is not None:
        out["value"] = document_at(document, keys)
        out["origin"] = document.origins.get(keys, "default")
    cls = class_of(found.annotation, document_at(document, keys) if document else None)
    if cls is not None:
        out["keys"] = {n: description_of(f) for n, f in cls.model_fields.items()}
        out["description"] = out["description"] or (cls.__doc__ or "").strip().splitlines()[0]
    return out


def _shared(keys: tuple[str, ...], tables: Any) -> dict[type[Options], FieldInfo]:
    """The classes of a union that have the key, with their field."""
    above = field_at(project_class(), keys[:-1], tables) if len(keys) > 1 else None
    if above is None or entry_annotation(above.annotation, dict) is not None:
        return {}
    known = {c: c.model_fields.get(keys[-1]) for c in classes_of(above.annotation)}
    return {c: field for c, field in known.items() if field is not None}


def _forms_of(keys: tuple[str, ...], tables: Any) -> str:
    """The forms of a key that several classes of a union share: every name of `solver.name`."""
    known = _shared(keys, tables).values()
    return " or ".join(dict.fromkeys(_form(k.annotation) for k in known))


def _defaults_of(keys: tuple[str, ...], tables: Any) -> str | None:
    """The default of each class of a union when they differ, None when one default holds.

    A project file that writes the table picks the class, so its default is the one that holds.
    """
    table = tables
    for key in keys[:-1]:
        table = table.get(key) if isinstance(table, Mapping) else None
    if table is not None:
        return None
    named = {}
    for cls, field in _shared(keys, tables).items():
        fixed = [f.annotation for f in cls.model_fields.values() if _is_fixed(f.annotation)]
        if fixed and not _is_fixed(field.annotation):
            named[get_args(fixed[0])[0]] = _default(field)
    if len({repr(value) for value in named.values()}) < 2:
        return None
    return ", ".join(f"{'none' if v is None else v} ({name})" for name, v in named.items())


def _is_fixed(annotation: Any) -> bool:
    """Whether a field takes one word only, the one that names its class."""
    return get_origin(annotation) is Literal and len(get_args(annotation)) == 1


def _default(field: FieldInfo) -> Any:
    return None if field.is_required() else field.get_default(call_default_factory=True)


def every_key(cls: type[Options] | None = None, above: str = "", seen: tuple = ()) -> list[str]:
    """Every dotted key of a project file, the name of a table the user names written `<name>`."""
    out = []
    for name, known in (cls or project_class()).model_fields.items():
        path = f"{above}.{name}" if above else name
        out.append(path)
        entry = entry_annotation(known.annotation, dict) or entry_annotation(known.annotation, list)
        below = f"{path}.<name>" if entry_annotation(known.annotation, dict) else path
        for inner in classes_of(entry if entry is not None else known.annotation):
            if inner not in seen:
                out += every_key(inner, below, (*seen, inner))
    return list(dict.fromkeys(out))


def upgrade(path: Path | str, registry: Changes | None = None) -> tuple[str, list[str]]:
    """The text of an older project file in the names of today, and one sentence per change.

    The file is not touched: the caller writes the text beside it. The changes that need a choice
    carry their note, and the defects that moved numbers since are listed.
    """
    registry = registry or changes()
    tables = read_toml(Path(path))
    said = []
    for change in sorted(registry.conversions, key=lambda c: c.format):
        if change.document != "key":
            continue
        value = _taken(tables, change.old.split("."))
        if value is None:
            continue
        if change.new is None:
            said.append(f"{change.old} went away. {change.note}".strip())
            continue
        if change.factor != 1.0 and isinstance(value, int | float):
            value = value * change.factor
        _put(tables, change.new.split("."), value)
        said.append(f"{change.old} -> {change.new}. {change.note}".strip())
    said += [f"numbers moved after {d.until}: {d.what}" for d in registry.defects]
    return toml_text(tables), said


def _taken(tables: dict, keys: list[str]) -> Any:
    """The value of a key, taken out of the tables, None when it is absent."""
    for key in keys[:-1]:
        tables = tables.get(key)
        if not isinstance(tables, Mapping):
            return None
    return tables.pop(keys[-1], None)


def _put(tables: dict, keys: list[str], value: Any) -> None:
    for key in keys[:-1]:
        tables = tables.setdefault(key, {})
    tables[keys[-1]] = value
