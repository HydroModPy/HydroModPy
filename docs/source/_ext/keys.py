"""`{toml}`: the dotted keys of a project file, located on the pages of `reference/parameters/`.

One walk of the project class gives the tables of those pages and the anchor of every key. A
block is one options class at one place of the file. A class met again is not described again: its
keys have an anchor there, and point at the first place.

The build also writes the JSON schema of a project file in `_static/`.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path
from typing import Any, Literal, get_args, get_origin

from docutils import nodes
from sphinx import addnodes
from sphinx.util import logging
from sphinx.util.docutils import SphinxRole
from sphinx.util.nodes import make_refnode

from hydromodpy.config.schema import json_schema, project_class
from hydromodpy.errors import nearest
from hydromodpy.options import LEVELS, classes_of, entry_annotation, field_at, word_of

LOG = logging.getLogger(__name__)
PAGES = "reference/parameters/"
SCHEMA = "hydromodpy-schema.json"
RANK = list(LEVELS)
LARGE = 200
"""Past this number of keys, each table of a section has a page of its own."""


@dataclass
class Key:
    """One dotted key at one place of the file."""

    path: str  # "model.K.value"
    field: Any  # its pydantic field
    level: str  # its own level or the one of its table, whichever is the rarer
    page: str
    anchor: str
    which: str = ""  # 'name = "modflow6"' when only one table of a union has it
    below: str = ""  # the path of the table under this key, "" for a value
    copy_of: str = ""  # the path where the same key is described


@dataclass
class Block:
    """One options class at one place of the file: a table of the reference."""

    path: str  # "model.K", "solver", "transport.<name>"
    cls: type
    which: str
    description: str
    page: str
    anchor: str
    keys: list[Key]
    inner: list[Block]  # the tables under it
    same_as: Block | None = None  # the block that describes this class

    def every(self) -> list[Key]:
        """Its keys and the ones of the tables under it."""
        return self.keys + [key for block in self.inner for key in block.every()]


def _which(cls: type) -> str:
    """The fixed key that picks this class in a union."""
    for name, field in cls.model_fields.items():
        if get_origin(field.annotation) is Literal and len(get_args(field.annotation)) == 1:
            return f'{name} = "{get_args(field.annotation)[0]}"'
    return ""


def _first_line(cls: type) -> str:
    """What the docstring of a class says first, without the name of its table."""
    said = " ".join((cls.__doc__ or "").split("\n\n")[0].split())
    said = re.sub(r"^\[[^]]*\]:? *", "", said)
    said = re.sub(r'^(With )?`?\w+ = "\w+"`?: *', "", said)  # the title of the table says it
    return said[:1].upper() + said[1:]


def below(path: str, annotation: Any) -> tuple[str, list[type]]:
    """The path of the tables under a key, and their classes."""
    named = entry_annotation(annotation, dict)
    entry = named or entry_annotation(annotation, list)
    path = f"{path}.<name>" if named else path
    return path, classes_of(annotation if entry is None else entry)


class _Walk:
    """The blocks of the file in its order, with an anchor for every key."""

    def __init__(self, large: frozenset[str] = frozenset()) -> None:
        self.large = large  # the sections whose tables have a page of their own
        self.described: dict[type, Block] = {}
        self.taken: set[tuple[str, str]] = set()

    def anchor(self, page: str, path: str, which: str) -> str:
        """The path itself, with the word of its table when another table of the page has it."""
        name = path.replace("<name>", "NAME")
        if (page, name) in self.taken:
            word = which.split()[-1].strip('"') if which else "again"
            name = f"{name}--{word}"
            times = 2
            while (page, name if times == 2 else f"{name}-{times}") in self.taken:
                times += 1
            name = name if times == 2 else f"{name}-{times}"
        self.taken.add((page, name))
        return name

    def blocks(self, path: str, annotation: Any, description: str, level: str, page: str) -> list:
        """The tables under a key of a page. In a large section they go on a page of their own."""
        under, classes = below(path, annotation)
        section, _, table = path.partition(".")
        first_level = table and "." not in table
        if first_level and section in self.large and set(classes) - self.described.keys():
            page = f"{PAGES}{section}/{table}"
        if len(classes) == 1:
            return [self.block(page, under, classes[0], "", description, level)]
        # each table of a union says what it is itself
        return [
            self.block(page, under, cls, _which(cls), _first_line(cls) or description, level)
            for cls in classes
        ]

    def block(self, page, path, cls, which, description, level) -> Block:
        anchor = self.anchor(page, path, which)
        first = self.described.get(cls)
        if first is not None:
            keys = [
                replace(
                    key,
                    path=path + key.path[len(first.path) :],
                    page=page,
                    anchor=self.anchor(page, path + key.path[len(first.path) :], which),
                    copy_of=key.path,
                )
                for key in first.every()
            ]
            return Block(path, cls, which, description, page, anchor, keys, [], first)
        block = Block(path, cls, which, description, page, anchor, [], [])
        self.described[cls] = block
        for name, field in cls.model_fields.items():
            key = f"{path}.{name}"
            own = max(level, word_of(field, "level"), key=RANK.index)
            tables = self.blocks(key, field.annotation, field.description or "", own, page)
            block.inner += tables
            block.keys.append(
                Key(
                    key,
                    field,
                    own,
                    tables[0].page if tables else page,
                    tables[0].anchor if tables else self.anchor(page, key, which),
                    which,
                    tables[0].path if tables else "",
                )
            )
        return block


@cache
def sections() -> dict[str, tuple[Key, list[Block]]]:
    """Each section of a project file: its key and its tables."""
    counted = _sections(_Walk())
    sizes = {
        name: len({k.path for b in blocks for k in b.every() if not k.copy_of})
        for name, (_, blocks) in counted.items()
    }
    return _sections(_Walk(frozenset(name for name, size in sizes.items() if size > LARGE)))


def _sections(walk: _Walk) -> dict[str, tuple[Key, list[Block]]]:
    out = {}
    for name, field in project_class().model_fields.items():
        level = word_of(field, "level")
        page = PAGES + name
        blocks = walk.blocks(name, field.annotation, field.description or "", level, page)
        key = Key(name, field, level, page, blocks[0].anchor, "", blocks[0].path)
        out[name] = (key, blocks)
    return out


@cache
def pages() -> dict[str, tuple[Key, list[Block]]]:
    """Each page of `reference/parameters/`: the key it opens on and the tables under this key."""
    out = {}
    for section, blocks in sections().values():
        out[section.page] = (section, blocks)
        for block in blocks:
            for key in block.keys:
                if key.below and key.page != section.page:
                    inner = [b for b in block.inner if b.path == key.below]
                    out[key.page] = (key, inner)
    return out


@cache
def every_key() -> dict[str, Key]:
    """Every dotted key -> its place. The first table of a union speaks for a key they share."""
    out: dict[str, Key] = {}
    for section, blocks in sections().values():
        for key in [section, *(key for block in blocks for key in block.every())]:
            out.setdefault(key.path, key)
            if key.below:
                out.setdefault(key.below, key)
    return out


def locate(key: str) -> tuple[str, str] | None:
    """(page, anchor) of a dotted key. A name the user chooses reads as `<name>`."""
    known = every_key()
    path = ""
    for part in key.split("."):
        step = f"{path}.{part}" if path else part
        if step not in known and f"{path}.<name>" in known:
            step = f"{path}.<name>"
            if f"{step}.{part}" in known:  # the name was left out: transport.porosity
                step = f"{step}.{part}"
        if step not in known:
            break
        path = step
    if (
        path.count(".") < key.count(".")
        and field_at(project_class(), tuple(key.split("."))) is None
    ):
        return None
    found = known.get(path)
    return None if found is None else (found.page, found.anchor)


class TomlRole(SphinxRole):
    """{toml}`model.K`, or {toml}`text|model.K`."""

    def run(self):
        label, _, key = self.text.rpartition("|")
        key = key.strip().strip("[]")
        shown = label or self.text.strip()
        literal = nodes.literal(shown, shown, classes=["hmp-key"])
        target = locate(key)
        if target is None:
            hint = nearest(key, every_key())
            where = (self.env.docname, self.lineno)
            LOG.warning("[hmp] unknown TOML key %r%s", key, hint, location=where)
            return [literal], []
        return [link(self.env, key, literal)], []


def link_to(env, page: str, anchor: str, content: nodes.Node) -> nodes.Node:
    """A link to an anchor of a parameter page, from the place a walk of the keys found."""
    return addnodes.pending_xref(
        "",
        content,
        refdomain="",
        reftype="hmp-place",
        reftarget=f"{page}#{anchor}",
        refdoc=env.docname,
    )


def link(env, key: str, content: nodes.Node) -> nodes.Node:
    """A link to the row of a key, resolved once every page is read."""
    return addnodes.pending_xref(
        "", content, refdomain="", reftype="hmp-toml", reftarget=key, refdoc=env.docname
    )


def resolve(app, env, node, contnode):
    if node["reftype"] not in ("hmp-toml", "hmp-place"):
        return None
    asked = node["reftarget"]
    page, anchor = locate(asked) if node["reftype"] == "hmp-toml" else asked.split("#")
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
