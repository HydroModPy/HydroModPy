"""`hmp-notation`: the symbols of a theory page, from `theory/symbols.yaml`.

The body of the directive lists the ids the page shows, `:groups:` shows whole groups:

    ```{hmp-notation}
    head thickness conductivity
    ```

The file has one entry per meaning, and knows no page. The text of an entry is reStructuredText.
The build stops when one symbol has two meanings, unless the pair is declared under `collisions`
and no page lists both.
"""

from __future__ import annotations

from itertools import combinations
from pathlib import Path

from docutils.parsers.rst import Parser, directives
from docutils.utils import new_document
from sphinx.errors import ExtensionError
from sphinx.util import logging
from sphinx.util.docutils import SphinxDirective

from hydromodpy.errors import nearest

LOG = logging.getLogger(__name__)
REGISTRY = "theory/symbols.yaml"
FIELDS = ("id", "symbol", "meaning", "unit", "group")  # each entry has them
OPTIONAL = ("set_by",)


def load(srcdir: str) -> dict:
    """The file, or a refusal that names it, the id and the field."""
    import yaml

    try:
        data = yaml.safe_load((Path(srcdir) / REGISTRY).read_text(encoding="utf-8"))
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        line = f":{mark.line + 1}" if mark else ""
        said = getattr(error, "problem", None) or error
        raise ExtensionError(f"{REGISTRY}{line}: this is no YAML, {said}") from None
    if found := problems(data):
        raise ExtensionError("\n".join(f"{REGISTRY}: {problem}" for problem in found))
    return data


def problems(data: dict) -> list[str]:
    """One sentence per wrong entry of the file."""
    if not isinstance(data, dict) or not isinstance(data.get("symbols"), list):
        return ["it needs a list `symbols` and a table `groups`"]
    groups, out, seen = data.get("groups") or {}, [], set()
    for rank, entry in enumerate(data["symbols"], start=1):
        if not isinstance(entry, dict) or not entry.get("id"):
            out.append(f"the entry number {rank} has no field 'id'")
            continue
        name = f"the symbol {entry['id']!r}"
        out += [f"{name} has no field {f!r}" for f in FIELDS if entry.get(f) in (None, "")]
        known = (*FIELDS, *OPTIONAL)
        out += [f"{name} has a field {f!r}{nearest(f, known)}" for f in entry if f not in known]
        if entry.get("group") and entry["group"] not in groups:
            out.append(
                f"{name} is in the group {entry['group']!r}{nearest(entry['group'], groups)}"
            )
        if entry["id"] in seen:
            out.append(f"{name} is written twice")
        seen.add(entry["id"])
    if out:
        return out
    pairs = data.get("collisions") or []
    for pair in pairs:
        for name in pair:
            if name not in seen:
                out.append(f"`collisions` names the symbol {name!r}{nearest(name, seen)}")
    declared = {frozenset(pair) for pair in pairs}
    for a, b in same_symbol(data["symbols"]):
        if frozenset((a["id"], b["id"])) not in declared:
            out.append(f"${a['symbol']}$ means both {a['id']!r} and {b['id']!r}")
    return out


def same_symbol(symbols: list[dict]) -> list[tuple[dict, dict]]:
    """The pairs written with the same letters."""
    return [
        (a, b)
        for a, b in combinations(symbols, 2)
        if "".join(str(a["symbol"]).split()) == "".join(str(b["symbol"]).split())
    ]


def table_rst(symbols: list[dict]) -> str:
    lines = [".. list-table::", "   :header-rows: 1", "   :widths: 16 50 10 24", ""]
    rows = [("Symbol", "Meaning", "Unit", "Set by")]
    for s in symbols:
        cells = (f":math:`{s['symbol']}`", s["meaning"], str(s["unit"]), s.get("set_by") or "\\-")
        rows.append(tuple(" ".join(str(c).split()) for c in cells))
    lines += ["   * - " + "\n     - ".join(row) for row in rows]
    return "\n".join(lines) + "\n"


class NotationDirective(SphinxDirective):
    """The table of the ids in the body, or of `:groups:` a, b."""

    has_content = True
    option_spec = {"groups": directives.unchanged}

    def run(self):
        data = load(self.env.srcdir)
        self.env.note_dependency(str(Path(self.env.srcdir) / REGISTRY))
        groups = [g.strip() for g in self.options.get("groups", "").split(",") if g.strip()]
        ids = " ".join(self.content).split()
        for name, known in (
            *((g, data["groups"]) for g in groups),
            *((i, [s["id"] for s in data["symbols"]]) for i in ids),
        ):
            if name not in known:
                self.refuse(f"{REGISTRY} has no {name!r}{nearest(name, known)}")
        chosen = [s for s in data["symbols"] if s["id"] in ids or s["group"] in groups]
        for a, b in same_symbol([s for s in chosen if s["id"] in ids]):
            self.refuse(f"${a['symbol']}$ means both {a['id']!r} and {b['id']!r} on this page")
        if not chosen:
            self.refuse("the notation table is empty, write the ids of its symbols in the block")
            return []
        document = new_document(self.env.docname, self.state.document.settings)
        Parser().parse(table_rst(chosen), document)
        return list(document.children)

    def refuse(self, problem: str) -> None:
        LOG.warning("[hmp] %s", problem, location=self.get_location())


def setup(app):
    app.add_directive("hmp-notation", NotationDirective)
    app.connect("builder-inited", lambda app: load(app.srcdir))
    return {"parallel_read_safe": True, "parallel_write_safe": True}
