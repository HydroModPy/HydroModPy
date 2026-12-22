"""`hmp-section`: the tables of the keys of one section, from its options classes.

A key, its type, its unit when the class states one, its bounds, its default and its
description. The blocks and the anchors come from `keys.py`.
"""

from __future__ import annotations

import types
from pathlib import Path
from typing import Annotated, Any, Literal, Union, get_args, get_origin

import keys
import tables
from docutils import nodes
from pydantic import BaseModel
from sphinx.util import logging
from sphinx.util.docutils import SphinxDirective

from hydromodpy.options import classes_of, description_of

LOG = logging.getLogger(__name__)
UNITS = {"as_length": "m", "as_rate": "m/s", "as_days": "days"}
"""The validator of a `units.py` type -> the unit a bare number has."""
FORMS = {bool: "true or false", int: "integer", float: "number", str: "text", Path: "path"}
BOUNDS = (("gt", ">"), ("ge", ">="), ("lt", "<"), ("le", "<="))


def _kind(annotation: Any) -> str:
    """The form of a value in words."""
    origin = get_origin(annotation)
    if origin is Literal:
        return " or ".join(_plain(v) for v in get_args(annotation))
    if origin in (Union, types.UnionType):
        parts = [_kind(a) for a in get_args(annotation) if a is not type(None)]
        return " or ".join(dict.fromkeys(parts))
    if origin in (list, tuple):
        inner = dict.fromkeys(_kind(a) for a in get_args(annotation) if a is not Ellipsis)
        return f"list of {' and '.join(inner)}"
    if origin is dict or classes_of(annotation):
        return "table"
    if origin is Annotated:
        return _kind(get_args(annotation)[0])
    return FORMS.get(annotation, getattr(annotation, "__name__", "value"))


def _unit(field) -> str:
    stack = [field.annotation, *field.metadata]
    while stack:
        item = stack.pop()
        func = getattr(item, "func", None)
        if func is not None and func.__name__ in UNITS:
            return UNITS[func.__name__]
        stack += [*get_args(item), *getattr(item, "__metadata__", ())]
    return ""


def _bounds(field) -> str:
    found = []
    stack = [*field.metadata]
    for arg in get_args(field.annotation):
        stack += getattr(arg, "__metadata__", ())
    for item in stack:
        for name, sign in BOUNDS:
            value = getattr(item, name, None)
            if value is not None:
                found.append(f"{sign} {value:g}")
    return ", ".join(dict.fromkeys(found))


def _plain(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return f'"{value}"'
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_plain(v) for v in value) + "]"
    return str(value)


def default_of(field) -> str:
    """The default as a TOML writer reads it."""
    if field.is_required():
        return "required"
    value = field.get_default(call_default_factory=True)
    if value is None:
        return "unset"
    if isinstance(value, BaseModel):
        return "table"
    if isinstance(value, (dict, list, tuple)) and not value:
        return "empty"
    return _plain(value)


def _key_table(block: keys.Block, anchors: dict, used: set) -> nodes.table:
    rows, ids = [], []
    for name, field in block.cls.model_fields.items():
        key = f"{block.path}.{name}"
        anchor = key.replace("<name>", "NAME")
        keep = anchors.get(key, ("", ""))[1] == anchor and anchor not in used
        used.add(anchor)
        ids.append(anchor if keep else None)
        below, classes = keys.below(key, field.annotation)
        cell = tables.code(name)
        if classes:  # the table under this key has its own block below
            link = nodes.reference("", "", nodes.literal(name, name), refid=_anchor_of(below))
            cell = nodes.paragraph("", "", link)
        unit = _unit(field)
        bounds = _bounds(field)
        rows.append(
            (
                cell,
                _kind(field.annotation),
                unit,
                bounds,
                tables.code(default_of(field)),
                " ".join(description_of(field).split()),
            )
        )
    header = ("Key", "Type", "Unit", "Bounds", "Default", "Description")
    return tables.table(header, rows, (16, 14, 6, 8, 14, 42), ids)


def _anchor_of(path: str, which: str = "") -> str:
    base = "table-" + path.replace("<name>", "NAME")
    return f"{base}-{which.split()[-1].strip(chr(34))}" if which else base


class SectionDirective(SphinxDirective):
    """```{hmp-section} model: the tables of the keys of one section."""

    required_arguments = 1

    def run(self):
        self.env.note_reread()  # read from the code, which Sphinx does not watch
        wanted = self.arguments[0].strip("[]")
        blocks, anchors = keys.index()
        chosen = [
            b
            for b in blocks
            if b.path == wanted or b.path.startswith((wanted + ".", wanted + ".<"))
        ]
        if not chosen:
            LOG.warning("[hmp] no section %r", wanted, location=self.get_location())
            return []
        out: list[nodes.Node] = [nodes.target("", "", ids=[wanted])]
        used: set[str] = set()
        done: set[str] = set()
        for block in chosen:
            anchor = _anchor_of(block.path, block.which)
            if anchor in done:
                continue
            done.add(anchor)
            body: list[nodes.Node] = []
            if block.same_as:
                first = self._same(block.same_as)
                body.append(nodes.paragraph("", "Same keys as ", first, nodes.Text(".")))
            else:
                body.append(_key_table(block, anchors, used))
            if block.path == wanted and not block.which:
                out += body
                continue
            title = f"[{block.path}]" + (f" with {block.which}" if block.which else "")
            part = tables.section(title, anchor)
            if block.which and _anchor_of(block.path) not in done:
                done.add(_anchor_of(block.path))
                out.append(nodes.target("", "", ids=[_anchor_of(block.path)]))
            if block.description and not block.which and block.path != wanted:
                part += tables.paragraph(" ".join(block.description.split()))
            part += body
            out.append(part)
        return out

    def _same(self, path: str) -> nodes.Node:
        return keys.link(self.env, path, nodes.literal(f"[{path}]", f"[{path}]"))


def setup(app):
    app.setup_extension("keys")
    app.add_directive("hmp-section", SectionDirective)
    return {"parallel_read_safe": True, "parallel_write_safe": True}
