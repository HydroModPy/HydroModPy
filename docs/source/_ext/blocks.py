"""The TOML blocks of the pages written by hand, checked when the site is built.

Each key of a ```toml block must exist, and the class that reads it must accept its value. A block
is often a part of a file, so a key it leaves out is no fault, and neither is a rule that asks for
one. A block of another file, such as a `pyproject.toml`, says so on its first line:

    ```toml other-file

`hmp-starter NAME` shows a project file that `hmp init --start NAME` writes, read from the package.
"""

from __future__ import annotations

import re
import textwrap
import tomllib
from collections.abc import Iterator
from typing import Any, Literal, get_args, get_origin

from docutils import nodes
from pydantic import ValidationError
from sphinx.util import logging
from sphinx.util.docutils import SphinxDirective

from hydromodpy.api.examples import STARTERS
from hydromodpy.config.schema import project_class
from hydromodpy.errors import nearest
from hydromodpy.options import Options, class_of, classes_of, entry_annotation

LOG = logging.getLogger(__name__)
FENCE = re.compile(r"^( *)```toml\b *([^\n]*)\n(.*?)^\1```[ \t]*$", re.MULTILINE | re.DOTALL)
OTHER = "other-file"
OF_THE_FILE = ("base", "unset")  # what a file says of the files under it, no key of a section
HEADER = re.compile(r"\s*\[\[?\s*([^\]]+?)\s*\]\]?\s*(#.*)?$")
KEY = re.compile(r"""\s*((?:[\w-]+|"[^"]*"|'[^']*')(?:\s*\.\s*(?:[\w-]+|"[^"]*"|'[^']*'))*)\s*=""")

Path_ = tuple[str, ...]
Problem = tuple[Path_, str]


def on_page(text: str) -> list[tuple[int, str]]:
    """The line and the sentence of each fault in the TOML blocks of a page."""
    out = []
    for block in FENCE.finditer(text):
        first = text.count("\n", 0, block.start()) + 1
        if block[2].strip() == OTHER:
            continue
        if block[2].strip():
            out.append((first, f"a TOML block is ```toml or ```toml {OTHER}, not {block[2]!r}"))
        written = textwrap.dedent(block[3])
        try:
            tables = tomllib.loads(written)
        except tomllib.TOMLDecodeError as error:
            said = re.search(r"at line (\d+)", str(error))
            out.append((first + (int(said[1]) if said else 0), f"this is no TOML, {error}"))
            continue
        out += [(first + line_of(written, path), said) for path, said in in_block(tables)]
    return out


def in_block(tables: dict) -> list[Problem]:
    """The path and the sentence of each key that is unknown or has a wrong value."""
    tables = {key: value for key, value in tables.items() if key not in OF_THE_FILE}
    return list(_in_table([project_class()], tables, ()))


def _in_table(classes: list[type[Options]], table: dict, path: Path_) -> Iterator[Problem]:
    """The faults of one table, read by one of these classes."""
    picked = _picked(classes, table)
    for name, value in table.items():
        here = (*path, name)
        owners = [cls for cls in picked if name in cls.model_fields]
        if not owners:
            known = {key for cls in picked for key in cls.model_fields}
            where = f"[{'.'.join(path)}]" if path else "a project file"
            yield here, f"{where} has no key {name!r}{nearest(name, known)}"
            continue
        yield from _in_value(owners[0], name, value, here)
    for ways in picked[0].ways():
        written = [way for way in ways if table.get(way) is not None]
        if len(written) > 1:
            yield (*path, written[1]), f"{' and '.join(written)} say the same thing, keep one"


def _in_value(cls: type[Options], name: str, value: Any, path: Path_) -> Iterator[Problem]:
    """The faults of one value: of the tables it holds, else of the value itself."""
    inner = list(_tables(cls.model_fields[name].annotation, value, path))
    for classes, table, where in inner:
        yield from _in_table(classes, table, where)
    if inner:
        return
    try:
        cls.model_validate(_fixed(cls) | {name: value})
    except ValidationError as error:
        wrong = [e for e in error.errors() if _speaks_of(e, name, value)]
        if wrong:
            said = wrong[0]["msg"].removeprefix("Value error, ")
            yield path, f"{'.'.join(path)} does not take {value!r}: {said}"


def _speaks_of(error: dict, name: str, value: Any) -> bool:
    """Whether an error is the fault of this value, and not of a key the block leaves out."""
    if error["loc"]:
        return error["loc"][0] == name and error["type"] != "missing"
    # a rule of the whole table speaks of this value when it quotes a part of it
    return any(quoted in str(value) for quoted in re.findall(r"'([^']+)'", error["msg"]))


def _tables(annotation: Any, value: Any, path: Path_) -> Iterator[tuple[list, dict, Path_]]:
    """The tables with an options class in a value: itself, its named entries, or its list."""
    if isinstance(value, list):
        entry = entry_annotation(annotation, list)
        for one in value if entry is not None else []:
            yield from _tables(entry, one, path)
    elif isinstance(value, dict):
        entry = entry_annotation(annotation, dict)
        if entry is not None and classes_of(entry):
            for name, one in value.items():
                yield from _tables(entry, one, (*path, name))
        elif classes := classes_of(annotation):
            first = class_of(annotation, value)
            if "sources" in first.model_fields and "sources" not in value:
                # a data section with one source holds its keys itself, `path` beside `start`
                full = first.expand(value)
                sources = full.pop("sources", []) if full is not value else []
                yield from _tables(first.model_fields["sources"].annotation, sources, path)
                value = full
            yield [first, *(cls for cls in classes if cls is not first)], value, path


def _fixed(cls: type[Options]) -> dict[str, Any]:
    """The keys with one word only, such as `name = "modflow6"`, which pick the class in a union."""
    return {
        name: get_args(field.annotation)[0]
        for name, field in cls.model_fields.items()
        if get_origin(field.annotation) is Literal and len(get_args(field.annotation)) == 1
    }


def _picked(classes: list[type[Options]], table: dict) -> list[type[Options]]:
    """The class the table names with a fixed key, else every class it may be."""
    named = [cls for cls in classes if any(table.get(k) == v for k, v in _fixed(cls).items())]
    return named or classes


def line_of(text: str, path: Path_) -> int:
    """The line that writes a key, from 1, or the nearest table or key above it in its path."""
    best, line, table = 0, 1, ()
    for number, written in enumerate(text.splitlines(), start=1):
        if header := HEADER.match(written):
            table = found = _parts(header[1])
        elif key := KEY.match(written):
            found = (*table, *_parts(key[1]))
        else:
            continue
        if len(found) > best and path[: len(found)] == found:
            best, line = len(found), number
    return line


def _parts(dotted: str) -> Path_:
    parts = re.findall(r"""[\w-]+|"[^"]*"|'[^']*'""", dotted)
    return tuple(part.strip("\"'") for part in parts)


def check(app, docname: str, source: list[str]) -> None:
    if app.env.doc2path(docname).suffix != ".md":
        return
    for line, said in on_page(source[0]):
        LOG.warning("[hmp] %s", said, location=(docname, line))


class StarterDirective(SphinxDirective):
    """The text of a starter, as a TOML block with its copy button."""

    required_arguments = 1

    def run(self):
        name = self.arguments[0]
        if name not in STARTERS:
            LOG.warning(
                "[hmp] no starter %r%s", name, nearest(name, STARTERS), location=self.get_location()
            )
            return []
        self.env.note_dependency(str(STARTERS[name]))
        text = STARTERS[name].read_text(encoding="utf-8")
        return [nodes.literal_block(text, text, language="toml")]


def setup(app):
    app.add_directive("hmp-starter", StarterDirective)
    app.connect("source-read", check)
    return {"parallel_read_safe": True, "parallel_write_safe": True}
