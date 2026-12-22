"""The base of the options classes: one table of a project file, or the same arguments in a script.

A class inherits `Options` and declares its keys. Two class attributes say what a TOML reader
has to know to read a table and to lay a later file over an earlier one:

- `shorthand` is the key a bare value fills, so `K = "5e-5 m/s"` reads as `K = { value = "5e-5 m/s" }`.
  A class with several short forms overrides `expand`, and `short_form` is their JSON schema.
- `choices` lists the ways of the table that exclude each other, each with the keys only it
  reads: `({"value": (), "map": ("unit", "mean")},)`. Two ways in one table are refused. In a
  later file, a way replaces the one of the earlier file and leaves the other keys alone.
"""

from __future__ import annotations

import re
import types
from typing import Annotated, Any, ClassVar, Literal, Union, get_args, get_origin

from pydantic import AfterValidator, BaseModel, ConfigDict, GetJsonSchemaHandler, model_validator
from pydantic.fields import FieldInfo

DEVICES = frozenset(
    ["CON", "PRN", "AUX", "NUL", *(f"{port}{n}" for port in ("COM", "LPT") for n in range(1, 10))]
)
"""Names Windows keeps for its devices, with any extension."""


def folder_name(value: str) -> str:
    """A name a folder may have on every system: letters, digits, `_ . -`, none of them at a bad end."""
    if not re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9_.-]*[A-Za-z0-9_-])?", value):
        raise ValueError(
            f"{value!r} is not a folder name, keep letters, digits, _ . -, with a letter or a digit "
            "first and no dot last"
        )
    if value.split(".")[0].upper() in DEVICES:
        raise ValueError(f"{value!r} is a device on Windows, no folder can have this name")
    return value


FolderName = Annotated[str, AfterValidator(folder_name)]
"""The name of a run, a site or a transport, which names folders and files."""

BOUNDS = {"gt": "exclusiveMinimum", "ge": "minimum", "lt": "exclusiveMaximum", "le": "maximum"}
"""The word of the JSON schema for each bound of a field."""


class Options(BaseModel):
    """A table of options: an unknown key is refused, and so are two ways to say one thing."""

    model_config = ConfigDict(extra="forbid")

    shorthand: ClassVar[str | None] = None
    short_form: ClassVar[dict[str, Any] | None] = None
    choices: ClassVar[tuple[dict[str, tuple[str, ...]], ...]] = ()

    @classmethod
    def expand(cls, value: Any) -> Any:
        """The table a short form stands for. A table or an instance goes through as it is."""
        if cls.shorthand is None or isinstance(value, dict | BaseModel):
            return value
        return {cls.shorthand: value}

    @classmethod
    def ways(cls) -> list[dict[str, tuple[str, ...]]]:
        """The exclusive ways of the class and of the classes it gathers by inheritance."""
        return [way for base in cls.__mro__ for way in vars(base).get("choices", ())]

    @model_validator(mode="before")
    @classmethod
    def _read_the_table(cls, value: Any) -> Any:
        value = cls.expand(value)
        if isinstance(value, dict):
            for ways in cls.ways():
                written = [way for way in ways if value.get(way) is not None]
                if len(written) > 1:
                    raise ValueError(f"{' and '.join(written)} say the same thing, keep one")
                if written:
                    kept = ways[written[0]]
                    for way, keys in ways.items():
                        lost = [k for k in keys if k not in kept and value.get(k) is not None]
                        if way != written[0] and lost:
                            raise ValueError(f"{lost[0]} goes with {way}, not with {written[0]}")
        return value

    @classmethod
    def __get_pydantic_json_schema__(cls, core: Any, handler: GetJsonSchemaHandler) -> dict:
        """The schema of the class, with its short form and the bounds Pydantic leaves out."""
        schema = handler(core)
        table = handler.resolve_ref_schema(schema)
        written = table.get("properties", {})
        for name, field in cls.model_fields.items():
            ways = _alternatives(written.get(name, {}))
            if len(ways) > 1:
                written[name]["anyOf"] = ways
            for way in ways:
                if way.get("type") in ("number", "integer"):
                    for bound in field.metadata:
                        for key, word in BOUNDS.items():
                            if getattr(bound, key, None) is not None:
                                way.setdefault(word, getattr(bound, key))
        short = cls.short_form
        if short is None and cls.shorthand in written:
            short = {k: v for k, v in written[cls.shorthand].items() if k not in TEXTS}
        if short is not None and "anyOf" not in table:
            kept = {k: table.pop(k) for k in TEXTS if k in table}
            whole = dict(table)
            table.clear()
            table.update(kept, anyOf=[whole, short])
        return schema


TEXTS = ("title", "description", "default")
"""The words of a JSON schema that say what a value is for, and not what it may be."""


def _alternatives(schema: dict) -> list[dict]:
    """The members of a union, at any depth, or the schema itself."""
    if "anyOf" not in schema:
        return [schema]
    return [way for member in schema["anyOf"] for way in _alternatives(member)]


def _members(annotation: Any) -> list[Any]:
    """The types of a union, the metadata of `Annotated` and None left out."""
    if get_origin(annotation) is Annotated:
        return _members(get_args(annotation)[0])
    if get_origin(annotation) in (Union, types.UnionType):
        return [m for part in get_args(annotation) for m in _members(part)]
    return [] if annotation is type(None) else [annotation]


def _picks(cls: type[Options], table: dict) -> bool:
    """Whether every key of the class with a fixed value has this value in the table."""
    for key, field in cls.model_fields.items():
        if get_origin(field.annotation) is Literal and len(get_args(field.annotation)) == 1:
            if table.get(key, field.default) != get_args(field.annotation)[0]:
                return False
    return True


def classes_of(annotation: Any) -> list[type[Options]]:
    """Every options class a field of this annotation may hold."""
    return [m for m in _members(annotation) if isinstance(m, type) and issubclass(m, Options)]


def class_of(annotation: Any, table: Any) -> type[Options] | None:
    """The options class that reads `table` under a field of this annotation, None for a plain value.

    In a union, the class is the one whose fixed keys (`name = "modflow6"`) agree with the table.
    """
    classes = classes_of(annotation)
    if len(classes) > 1 and isinstance(table, dict):
        classes = [c for c in classes if _picks(c, table)] or classes
    return classes[0] if classes else None


def entry_annotation(annotation: Any, container: type) -> Any | None:
    """The annotation of one entry of a `dict[str, X]` or a `list[X]` field, None for another field."""
    for member in _members(annotation):
        if get_origin(member) is container:
            return get_args(member)[-1]
    return None


def reads_path(annotation: Any, text: str) -> bool:
    """Whether a field takes `text` as a path, and not as one of its fixed words."""
    from pathlib import Path

    members = _members(annotation)
    words = [word for m in members if get_origin(m) is Literal for word in get_args(m)]
    return text not in words and any(isinstance(m, type) and issubclass(m, Path) for m in members)


def reads_text(annotation: Any) -> bool:
    """Whether a field takes a text and nothing else."""
    return bool(members := _members(annotation)) and all(m is str for m in members)


def description_of(field: FieldInfo) -> str:
    """What a field is, in words. A field with one word only is the one that picks its table."""
    if field.description:
        return field.description
    annotation = field.annotation
    fixed = get_origin(annotation) is Literal and len(get_args(annotation)) == 1
    return "The word that picks this kind of table." if fixed else ""


def field_at(annotation: Any, keys: tuple[str, ...], tables: Any = None) -> FieldInfo | None:
    """The field a dotted key names under a class, None when no class knows it.

    `tables` holds what is written there, to pick the class of a union. A key only another class
    of the union has is found there: `solver.headtol` is a key of MODFLOW-NWT.
    """
    found = None
    for key in keys:
        entry = entry_annotation(annotation, list)
        if entry is not None:  # an entry of a list is read like the table it is
            annotation, tables = entry, None
        entry = entry_annotation(annotation, dict)
        if entry is not None:
            found = FieldInfo(annotation=entry)
        else:
            first = class_of(annotation, tables)
            known = [c for c in (first, *classes_of(annotation)) if c and key in c.model_fields]
            if not known:
                return None
            found = known[0].model_fields[key]
        annotation = found.annotation
        tables = tables.get(key) if isinstance(tables, dict) else None
    return found
