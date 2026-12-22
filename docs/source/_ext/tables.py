"""Docutils nodes of the generated tables: no markup parsing, so a docstring cannot warn."""

from __future__ import annotations

import re
from collections.abc import Sequence

from docutils import nodes

_CODE = re.compile(r"``([^`]+)``|`([^`]+)`")


def inline(text: str) -> list[nodes.Node]:
    """Plain text where `a` and ``a`` are code."""
    out: list[nodes.Node] = []
    last = 0
    for match in _CODE.finditer(text):
        out.append(nodes.Text(text[last : match.start()]))
        code = match.group(1) or match.group(2)
        out.append(nodes.literal(code, code))
        last = match.end()
    out.append(nodes.Text(text[last:]))
    return out


def paragraph(text: str) -> nodes.paragraph:
    return nodes.paragraph("", "", *inline(text))


def code(text: str) -> nodes.paragraph:
    return nodes.paragraph("", "", nodes.literal(text, text))


def table(
    header: Sequence[str], rows: Sequence[Sequence], widths: Sequence[int], ids: Sequence = ()
) -> nodes.table:
    """A table. A cell is a text or a node. `ids[i]` is the anchor of row i, or None."""
    out = nodes.table(classes=["hmp-cat"])
    group = nodes.tgroup(cols=len(header))
    out += group
    for width in widths:
        group += nodes.colspec(colwidth=width)
    head = nodes.thead()
    head += _row(header)
    group += head
    body = nodes.tbody()
    for i, cells in enumerate(rows):
        row = _row(cells)
        if i < len(ids) and ids[i]:
            row["ids"].append(ids[i])
        body += row
    group += body
    return out


def _row(cells: Sequence) -> nodes.row:
    row = nodes.row()
    for cell in cells:
        node = cell if isinstance(cell, nodes.Node) else paragraph(str(cell))
        row += nodes.entry("", node)
    return row


def section(title: str, anchor: str) -> nodes.section:
    out = nodes.section(ids=[anchor])
    out += nodes.title("", "", *inline(title))
    return out


def first_sentence(doc: str | None) -> str:
    """The first sentence of a docstring, on one line."""
    head = " ".join((doc or "").strip().split("\n\n")[0].split())
    return re.split(r"(?<=[.!?])\s+(?=[A-Z`\[])", head)[0]
