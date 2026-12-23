"""Say what a key of a project file means, and bring an older file to the names of today."""

from __future__ import annotations

import types
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Annotated, Any, Literal, Union, get_args, get_origin

from pydantic import BaseModel
from pydantic.fields import FieldInfo

from hydromodpy.config.check import rules_between_sections
from hydromodpy.config.load import document_at, read_toml
from hydromodpy.config.schema import ProjectBase, project_class
from hydromodpy.config.write import line_of, toml_text
from hydromodpy.errors import NotFoundError, nearest
from hydromodpy.options import (
    LEVELS,
    Options,
    Rule,
    class_of,
    classes_of,
    description_of,
    entry_annotation,
    field_at,
    members_of,
    rules_of,
    word_of,
)
from hydromodpy.runs.changes import Changes, changes
from hydromodpy.units import as_days, as_length, as_rate

FORMS = {bool: "true or false", int: "integer", float: "number", str: "text", Path: "path"}
"""What a type is called in front of a user."""

UNITS_OF_TEXTS = {as_length: "m", as_rate: "m/s", as_days: "days"}
"""The function that reads a quantity -> the unit its value has once it is read."""

SIGNS = {"gt": ">", "ge": ">=", "lt": "<", "le": "<="}


def _pieces(annotation: Any) -> Iterator[Any]:
    """The metadata found at any depth of a type: its bounds and the functions that read it."""
    for part in get_args(annotation):
        yield from _pieces(part)
    yield from getattr(annotation, "__metadata__", ())


def unit_of(field: FieldInfo) -> str:
    """The unit of the value of a key once it is read, "" when it has none."""
    if word_of(field, "unit"):
        return word_of(field, "unit")
    pieces = [*_pieces(field.annotation), *field.metadata]
    return next((u for p in pieces if (u := UNITS_OF_TEXTS.get(getattr(p, "func", None)))), "")


def bounds_of(field: FieldInfo) -> str:
    """The bounds of a key, `>= 0, < 1`."""
    pieces = [*_pieces(field.annotation), *field.metadata]
    found = [
        f"{sign} {value:g}"
        for piece in pieces
        for name, sign in SIGNS.items()
        if (value := getattr(piece, name, None)) is not None
    ]
    return ", ".join(dict.fromkeys(found))


def form_of(annotation: Any, metadata: Iterable[Any] = ()) -> str:
    """How a value is written: `number`, `"fill" or "breach"`, `number, text with a unit or table`."""
    parts = list(dict.fromkeys(_forms(annotation, metadata)))
    return parts[0] if len(parts) == 1 else f"{', '.join(parts[:-1])} or {parts[-1]}"


def _forms(annotation: Any, metadata: Iterable[Any] = ()) -> list[str]:
    """Every way to write a value of this type, the short ones first and a table last."""
    origin = get_origin(annotation)
    if any(getattr(piece, "func", None) in UNITS_OF_TEXTS for piece in metadata):
        return ["number", "text with a unit"]
    if origin is Annotated:
        kind, *inside = get_args(annotation)
        return _forms(kind, inside)
    if origin is Literal:
        return [f'"{v}"' if isinstance(v, str) else str(v).lower() for v in get_args(annotation)]
    if origin in (Union, types.UnionType):
        found = [f for a in get_args(annotation) if a is not type(None) for f in _forms(a)]
        return sorted(dict.fromkeys(found), key=lambda form: form == "table")
    if origin in (list, tuple):
        inner = dict.fromkeys(
            f for a in get_args(annotation) if a is not Ellipsis for f in _forms(a)
        )
        many = {"table": "tables", "number": "numbers", "text": "texts", "integer": "integers"}
        return [f"list of {' and '.join(many.get(form, form) for form in inner)}"]
    if origin is dict:
        return ["one table per name"] if classes_of(get_args(annotation)[-1]) else ["table"]
    if isinstance(annotation, type) and issubclass(annotation, Options):
        return [*_short_forms(annotation), "table"]
    return [FORMS.get(annotation, getattr(annotation, "__name__", "value"))]


def _short_forms(cls: type[Options]) -> list[str]:
    """How a table is written on the line of its key, without its keys."""
    if cls.shorthand is not None:
        field = cls.model_fields[cls.shorthand]
        return _forms(field.annotation, field.metadata)
    short = cls.short_form or {}
    if "const" in short or "enum" in short:
        return _forms(Literal[tuple(short.get("enum", [short.get("const")]))])
    named = {"boolean": "true or false", "string": "text", "array": "list", "object": "table"}
    ways = short.get("anyOf", [short])
    kinds = [k for way in ways for k in _as_list(way.get("type"))]
    words = [short["description"]] if "description" in short else []
    return words if not kinds else [named.get(k, k) for k in kinds]


def _as_list(value: Any) -> list[Any]:
    return [] if value is None else value if isinstance(value, list) else [value]


def example_of(field: FieldInfo) -> Any:
    """One value to write for a key: its first example, else its default, else its first choice.

    None for a table, which its own keys show.
    """
    if field.examples:
        return field.examples[0]
    value = _default(field)
    if value is None:
        choices = [m for m in members_of(field.annotation) if get_origin(m) is Literal]
        return get_args(choices[0])[0] if choices else None
    return None if isinstance(value, Options) or value in ({}, []) else value


def facts_of(name: str, field: FieldInfo) -> dict[str, Any]:
    """What a key is, read from its field alone. The documentation prints the same facts."""
    return {
        "description": description_of(field),
        "form": form_of(field.annotation, field.metadata),
        "level": word_of(field, "level"),
        "unit": unit_of(field),
        "bounds": bounds_of(field),
        "required": field.is_required(),
        "default": _default(field),
        "unset": word_of(field, "unset"),
        "example": line_of(name, example_of(field)),
    }


def explain(key: str, project: ProjectBase | None = None) -> dict[str, Any]:
    """What a dotted key means: its description, its form, its default, and who wrote it.

    The key of a table lists the keys under it. A key nobody knows is refused with the nearest one.
    """
    keys = tuple(key.split("."))
    document = project.document if project is not None else None
    tables = document.values if document is not None else None
    found = field_at(project_class(), keys, tables)
    if found is None:
        hint = nearest(key, every_key()) or ", `hmp explain model` lists the keys"
        raise NotFoundError(f"no key {key!r} in a project file{hint}", code="E002")
    out = {"key": key} | facts_of(keys[-1], found)
    out |= {"form": _forms_of(keys, tables) or out["form"]}
    out |= {"default": _defaults_of(keys, tables) or out["default"]}
    out |= {"rules": [rule.text for rule in _rules_on(keys, tables)]}
    out = {name: said for name, said in out.items() if said not in ("", []) or name == "default"}
    if document is not None:
        out["value"] = document_at(document, keys)
        out["origin"] = document.origins.get(keys, "default")
    cls = class_of(found.annotation, document_at(document, keys) if document else None)
    if cls is not None:
        for level in LEVELS:
            name = "keys" if level == "user" else f"{level}_keys"
            fields = cls.model_fields.items()
            held = {n: description_of(f) for n, f in fields if word_of(f, "level") == level}
            out |= {name: held} if held else {}
        out["description"] = out["description"] or (cls.__doc__ or "").strip().splitlines()[0]
    return out


def moved_keys(options: BaseModel, above: str = "", inside: str = "user") -> dict[str, str]:
    """The expert and dev keys that no longer have their default, with their value in words.

    `inside` is the level of the table that holds the keys: the keys of a dev table are dev keys.
    """
    out: dict[str, str] = {}
    order = list(LEVELS)
    for name in sorted(options.model_fields_set):
        field, value = type(options).model_fields[name], getattr(options, name)
        level = max(inside, word_of(field, "level"), key=order.index)
        path = f"{above}.{name}" if above else name
        tables = value if isinstance(value, dict) else {"": value}
        held = {k: v for k, v in tables.items() if isinstance(v, Options)}
        if held:
            for key, table in held.items():
                out |= moved_keys(table, f"{path}.{key}" if key else path, level)
        elif level != "user" and value != _default(field):
            out[path] = f"{value} ({level})"
    return out


def _rules_on(keys: tuple[str, ...], tables: Any) -> list[Rule]:
    """The rules that speak of a key, in the table that holds it and between the sections."""
    between = [r for r in rules_between_sections() if ".".join(keys) in r.keys]
    above = field_at(project_class(), keys[:-1], tables) if len(keys) > 1 else None
    if above is None:
        return between
    known = [c for c in classes_of(_entry(above.annotation)) if keys[-1] in c.model_fields]
    found = [rule for cls in known for rule in rules_of(cls) if keys[-1] in rule.keys]
    return list(dict.fromkeys(found + between))


def _entry(annotation: Any) -> Any:
    """The annotation of one entry of a dict or of a list, or the annotation itself."""
    entry = entry_annotation(annotation, dict) or entry_annotation(annotation, list)
    return annotation if entry is None else entry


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
    return " or ".join(dict.fromkeys(form_of(k.annotation, k.metadata) for k in known))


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
