"""Write a project as TOML: the form `load` reads back, with the origin of each key beside it."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from datetime import date, datetime
from pathlib import PurePath
from typing import Any

from hydromodpy.config.load import project_of
from hydromodpy.config.schema import ProjectBase
from hydromodpy.options import class_of, entry_annotation

INLINE_WIDTH = 88
"""A table with only plain values stays on the line of its key up to this width."""

BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")

Note = Callable[[tuple[str, ...]], str | None]
"""The comment of a key from its path, None for no comment."""


def _key(name: str | int) -> str:
    name = str(name)  # a zone may be numbered
    return name if BARE_KEY.fullmatch(name) else json.dumps(name, ensure_ascii=False)


def _literal(value: Any) -> str:
    """A value on one line, as TOML writes it."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, float):
        return repr(float(value))  # a number of numpy writes its type around it
    if isinstance(value, int):
        return repr(value)
    if isinstance(value, Mapping):
        inner = ", ".join(f"{_key(k)} = {_literal(v)}" for k, v in value.items() if v is not None)
        return f"{{ {inner} }}" if inner else "{}"
    if isinstance(value, list | tuple | set | frozenset):
        return f"[{', '.join(_literal(v) for v in value)}]"
    text = value.as_posix() if isinstance(value, PurePath) else str(value)
    return json.dumps(text, ensure_ascii=False)


def line_of(name: str, value: Any) -> str:
    """The line of a project file that gives a value to a key, "" for None."""
    return "" if value is None else f"{_key(name)} = {_literal(value)}"


def _on_its_line(value: Any) -> bool:
    """Whether a value is written beside its key, and not under a [header]."""
    if isinstance(value, list | tuple):
        return not (value and all(isinstance(v, Mapping) for v in value))
    if not isinstance(value, Mapping):
        return True
    return not any(isinstance(v, Mapping) for v in value.values()) and (
        len(_literal(value)) <= INLINE_WIDTH
    )


def toml_text(values: Mapping[str, Any], note: Note = lambda path: None) -> str:
    """The TOML text of nested tables, each key followed by its note."""
    lines: list[str] = []

    def plain(table: Mapping[str, Any], path: tuple[str, ...]) -> None:
        for key, value in table.items():
            if value is not None and _on_its_line(value) and (path or not isinstance(value, dict)):
                remark = note((*path, key))
                lines.append(
                    f"{_key(key)} = {_literal(value)}" + (f"  # {remark}" if remark else "")
                )

    def nested(table: Mapping[str, Any], path: tuple[str, ...]) -> None:
        for key, value in table.items():
            if value is None or (_on_its_line(value) and (path or not isinstance(value, dict))):
                continue
            inner = (*path, key)
            name = ".".join(_key(k) for k in inner)
            for row in [value] if isinstance(value, Mapping) else value:
                direct = [v for v in row.values() if v is not None and _on_its_line(v)]
                if direct or not row or not isinstance(value, Mapping):
                    header = f"[{name}]" if isinstance(value, Mapping) else f"[[{name}]]"
                    lines.extend(["", header] if lines else [header])
                plain(row, inner)
                nested(row, inner)

    plain(values, ())
    nested(values, ())
    return "\n".join(lines) + "\n"


def folded(value: Any, annotation: Any) -> Any:
    """A table under its short form when it has one: `K = { value = "1e-5 m/s" }` as `K = "1e-5 m/s"`."""
    entry = entry_annotation(annotation, list)
    if isinstance(value, list) and entry is not None:
        return [folded(v, entry) for v in value]
    if not isinstance(value, Mapping):
        return value
    entry = entry_annotation(annotation, dict)
    cls = None if entry is not None else class_of(annotation, value)
    out = {}
    for key, inner in value.items():
        known = cls.model_fields.get(key) if cls is not None else None
        under = entry if entry is not None else known.annotation if known is not None else None
        out[key] = folded(inner, under)
    if cls is not None and len(out) == 1:
        only = next(iter(out.values()))
        if not isinstance(only, Mapping) and cls.expand(only) == value:
            return only
    return out


def tables_of(project: ProjectBase) -> Mapping[str, Any]:
    """The tables of a project: the words of its files, or its SI values when a script changed it."""
    document = project.document
    written = project.model_dump(exclude_unset=True)
    if document is not None and project_of(document).model_dump(exclude_unset=True) == written:
        return document.values
    return written


def project_text(project: ProjectBase) -> str:
    """The resolved project as TOML, the layer that wrote each key in a comment."""
    tables = tables_of(project)
    document = project.document
    text = folded(dict(tables), type(project))
    if document is None or tables is not document.values:
        return toml_text(text)
    return toml_text(text, document.origins.get)
