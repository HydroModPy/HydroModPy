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
    """Write a key as TOML writes it, quoted when it is not bare.

    Parameters
    ----------
    name : str | int
        Key of a table, a number for a numbered zone.

    Returns
    -------
    str
        The key, ready to be written.
    """
    name = str(name)  # a zone may be numbered
    return name if BARE_KEY.fullmatch(name) else json.dumps(name, ensure_ascii=False)


def _literal(value: Any) -> str:
    """A value on one line, as TOML writes it.

    Parameters
    ----------
    value : Any
        Value of a key. None entries of a table are left out.

    Returns
    -------
    str
        TOML text of the value.
    """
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
    """The line of a project file that gives a value to a key, "" for None.

    Parameters
    ----------
    name : str
        Key of a project file. Set in `config.explain.explain`.
    value : Any
        Value given to the key, None for no line. From `config.explain.example_of`.

    Returns
    -------
    str
        Line `name = value`, or "".
    """
    return "" if value is None else f"{_key(name)} = {_literal(value)}"


def _on_its_line(value: Any) -> bool:
    """Whether a value is written beside its key, and not under a [header].

    Parameters
    ----------
    value : Any
        Value of a key. Set in `config.write.toml_text.nested` or `config.write.toml_text.plain`.

    Returns
    -------
    bool
        False for a list of tables, and for a table that holds tables or is wider than
        `INLINE_WIDTH`.
    """
    if isinstance(value, list | tuple):
        return not (value and all(isinstance(v, Mapping) for v in value))
    if not isinstance(value, Mapping):
        return True
    return not any(isinstance(v, Mapping) for v in value.values()) and (
        len(_literal(value)) <= INLINE_WIDTH
    )


def toml_text(values: Mapping[str, Any], note: Note = lambda path: None) -> str:
    """The TOML text of nested tables, each key followed by its note.

    Parameters
    ----------
    values : Mapping[str, Any]
        Nested tables of a project.
    note : Note, optional
        Comment of each key from its path, None for no comment. From `ProjectBase.document`.

    Returns
    -------
    str
        TOML text, ending with a newline.
    """
    lines: list[str] = []

    def plain(table: Mapping[str, Any], path: tuple[str, ...]) -> None:
        """Append the lines of the keys written beside their name.

        Parameters
        ----------
        table : Mapping[str, Any]
            Table whose keys are written.
        path : tuple[str, ...]
            Keys that lead to `table` from the top, empty at the top. Set in
            `config.write.toml_text` or `config.write.toml_text.nested`.
        """
        for key, value in table.items():
            if value is not None and _on_its_line(value) and (path or not isinstance(value, dict)):
                remark = note((*path, key))
                lines.append(
                    f"{_key(key)} = {_literal(value)}" + (f"  # {remark}" if remark else "")
                )

    def nested(table: Mapping[str, Any], path: tuple[str, ...]) -> None:
        """Append the sub-tables and arrays of tables, each under its header.

        Parameters
        ----------
        table : Mapping[str, Any]
            Table whose entries are written.
        path : tuple[str, ...]
            Keys that lead to `table` from the top, empty at the top. Set in
            `config.write.toml_text`.
        """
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
    """Replace each table by its short form when it has one.

    `K = { value = "1e-5 m/s" }` becomes `K = "1e-5 m/s"`.

    Parameters
    ----------
    value : Any
        Value of a project, a table, a list or a plain value. Set in `config.write.project_text`.
    annotation : Any
        Type the value is read as, which tells the options class of a table. Set in
        `config.write.project_text`.

    Returns
    -------
    Any
        The value, each table that has a short form replaced by it.
    """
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
    """The tables of a project: the words of its files, or its SI values when a script changed it.

    Parameters
    ----------
    project : ProjectBase
        Project, read from files or built in a script.

    Returns
    -------
    Mapping[str, Any]
        Tables as written in the files, or the SI values when the project no longer matches its
        files.
    """
    document = project.document
    written = project.model_dump(exclude_unset=True)
    if document is not None and project_of(document).model_dump(exclude_unset=True) == written:
        return document.values
    return written


def project_text(project: ProjectBase) -> str:
    """The resolved project as TOML, the layer that wrote each key in a comment.

    Parameters
    ----------
    project : ProjectBase
        Project to write.

    Returns
    -------
    str
        TOML text of the project, with the origin of each key in a comment when it was read from
        files.
    """
    tables = tables_of(project)
    document = project.document
    text = folded(dict(tables), type(project))
    if document is None or tables is not document.values:
        return toml_text(text)
    return toml_text(text, document.origins.get)
