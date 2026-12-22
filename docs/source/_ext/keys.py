"""`{toml}`: the dotted keys of a project file, located on the pages of `reference/parameters/`.

One walk of the project class gives the blocks of those pages and the anchor of every key. A
block is one options class at one place of the file. A class that was already printed is not
printed again: its keys point at the first place.

The build also writes the JSON schema of a project file in `_static/`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any, Literal, get_args, get_origin

from docutils import nodes
from sphinx import addnodes
from sphinx.util import logging
from sphinx.util.docutils import SphinxRole
from sphinx.util.nodes import make_refnode

from hydromodpy.config.schema import json_schema, project_class
from hydromodpy.options import classes_of, entry_annotation, field_at

LOG = logging.getLogger(__name__)
PAGES = "reference/parameters/"
SCHEMA = "hydromodpy-schema.json"


@dataclass(frozen=True)
class Block:
    path: str  # "model.K", "solver", "transport.<name>"
    cls: type
    which: str  # 'name = "modflow6"' in a union, else ""
    description: str
    same_as: str = ""  # the path where this class was printed first


def _which(cls: type) -> str:
    """The fixed key that picks this class in a union."""
    for name, field in cls.model_fields.items():
        if get_origin(field.annotation) is Literal and len(get_args(field.annotation)) == 1:
            return f'{name} = "{get_args(field.annotation)[0]}"'
    return ""


def below(path: str, annotation: Any) -> tuple[str, list[type]]:
    """The path of the tables under a key, and their classes."""
    named = entry_annotation(annotation, dict)
    entry = named or entry_annotation(annotation, list)
    path = f"{path}.<name>" if named else path
    return path, classes_of(annotation if entry is None else entry)


@cache
def index() -> tuple[tuple[Block, ...], dict[str, tuple[str, str]]]:
    """Every block in the order of the file, and key -> (page, anchor)."""
    blocks: list[Block] = []
    anchors: dict[str, tuple[str, str]] = {}
    printed: dict[type, str] = {}

    def walk(path: str, cls: type, which: str, description: str) -> None:
        page = PAGES + path.split(".")[0]
        anchors.setdefault(path, (page, path.replace("<name>", "NAME")))
        first = printed.get(cls, "")
        blocks.append(Block(path, cls, which, description, first))
        if first:
            for key, target in list(anchors.items()):
                if key.startswith(first + "."):
                    anchors.setdefault(path + key[len(first) :], target)
            return
        printed[cls] = path
        for name, field in cls.model_fields.items():
            key = f"{path}.{name}"
            anchors.setdefault(key, (page, key.replace("<name>", "NAME")))
            under, classes = below(key, field.annotation)
            anchors.setdefault(under, anchors[key])
            for inner in classes:
                walk(under, inner, _which(inner) if len(classes) > 1 else "", field.description)

    for name, field in project_class().model_fields.items():
        under, classes = below(name, field.annotation)
        anchors[name] = (PAGES + name, name)
        anchors.setdefault(under, anchors[name])
        for cls in classes:
            walk(under, cls, _which(cls) if len(classes) > 1 else "", field.description)
    return tuple(blocks), anchors


def locate(key: str) -> tuple[str, str] | None:
    """(page, anchor) of a dotted key. A name the user chooses reads as `<name>`."""
    anchors = index()[1]
    path = ""
    for part in key.split("."):
        step = f"{path}.{part}" if path else part
        if step not in anchors and f"{path}.<name>" in anchors:
            step = f"{path}.<name>"
            if f"{step}.{part}" in anchors:  # the name was left out: transport.porosity
                step = f"{step}.{part}"
        if step not in anchors:
            break
        path = step
    if path.count(".") >= key.count("."):
        return anchors.get(path)
    return anchors.get(path) if field_at(project_class(), tuple(key.split("."))) else None


class TomlRole(SphinxRole):
    """{toml}`model.K`, or {toml}`text|model.K`."""

    def run(self):
        label, _, key = self.text.rpartition("|")
        key = key.strip().strip("[]")
        shown = label or self.text.strip()
        literal = nodes.literal(shown, shown, classes=["hmp-key"])
        target = locate(key)
        if target is None:
            LOG.warning("[hmp] unknown TOML key %r", key, location=(self.env.docname, self.lineno))
            return [literal], []
        return [link(self.env, key, literal)], []


def link(env, key: str, content: nodes.Node) -> nodes.Node:
    """A link to the row of a key, resolved once every page is read."""
    return addnodes.pending_xref(
        "", content, refdomain="", reftype="hmp-toml", reftarget=key, refdoc=env.docname
    )


def resolve(app, env, node, contnode):
    if node["reftype"] != "hmp-toml":
        return None
    page, anchor = locate(node["reftarget"])
    if page not in env.found_docs:
        LOG.warning("[hmp] no page %s for the key %r", page, node["reftarget"], location=node)
        return contnode
    return make_refnode(app.builder, node["refdoc"], page, anchor, contnode)


def write_schema(app, exception) -> None:
    """The schema an editor reads, from the code the pages describe."""
    if exception is None and app.builder.format == "html":
        target = Path(app.outdir) / "_static" / SCHEMA
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(json_schema(), indent=1), encoding="utf-8")


def setup(app):
    app.add_role("toml", TomlRole())
    app.connect("missing-reference", resolve)
    app.connect("build-finished", write_schema)
    return {"parallel_read_safe": True, "parallel_write_safe": True}
