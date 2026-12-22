"""`hmp-notation`: the symbols of a theory page, from `theory/symbols.yaml`.

One entry per meaning. The text of an entry is reStructuredText. The build fails when one
symbol has two meanings, unless the pair is declared under `collisions` and the two never
share a page.
"""

from __future__ import annotations

from itertools import combinations
from pathlib import Path

from docutils.parsers.rst import Parser, directives
from docutils.utils import new_document
from sphinx.errors import ExtensionError
from sphinx.util import logging
from sphinx.util.docutils import SphinxDirective

LOG = logging.getLogger(__name__)
REGISTRY = "theory/symbols.yaml"


def load(srcdir: str) -> dict:
    import yaml

    data = yaml.safe_load((Path(srcdir) / REGISTRY).read_text(encoding="utf-8"))
    for symbol in data["symbols"]:
        symbol["pages"] = [p[1:] if p.startswith("/") else f"theory/{p}" for p in symbol["pages"]]
    return data


def collisions(data: dict) -> list[str]:
    declared = {frozenset(pair) for pair in data.get("collisions") or []}
    out = []
    for a, b in combinations(data["symbols"], 2):
        if "".join(str(a["symbol"]).split()) != "".join(str(b["symbol"]).split()):
            continue
        shared = set(a["pages"]) & set(b["pages"])
        if shared or frozenset((a["id"], b["id"])) not in declared:
            out.append(f"${a['symbol']}$ means both {a['id']!r} and {b['id']!r}")
    return out


def table_rst(symbols: list[dict], title: str = "") -> str:
    lines = [f".. list-table:: {title}".rstrip(), "   :header-rows: 1", "   :widths: 16 50 10 24"]
    lines.append("")
    rows = [("Symbol", "Meaning", "Unit", "Set by")]
    for s in symbols:
        cells = (f":math:`{s['symbol']}`", s["meaning"], str(s["unit"]), s.get("set_by") or "\\-")
        rows.append(tuple(" ".join(str(c).split()) for c in cells))
    lines += ["   * - " + "\n     - ".join(row) for row in rows]
    return "\n".join(lines) + "\n"


class NotationDirective(SphinxDirective):
    """The table of a page (the current one by default), or of `:groups:` a, b."""

    optional_arguments = 1
    option_spec = {"groups": directives.unchanged}

    def run(self):
        data = load(self.env.srcdir)
        self.env.note_dependency(str(Path(self.env.srcdir) / REGISTRY))
        groups = [g.strip() for g in self.options.get("groups", "").split(",") if g.strip()]
        if groups:
            chosen = [s for s in data["symbols"] if s["group"] in groups]
        else:
            page = self.arguments[0] if self.arguments else self.env.docname
            if self.arguments:
                page = page[1:] if page.startswith("/") else f"theory/{page}"
            chosen = [s for s in data["symbols"] if page in s["pages"]]
        if not chosen:
            LOG.warning("[hmp] the notation table is empty", location=self.get_location())
            return []
        document = new_document(self.env.docname, self.state.document.settings)
        Parser().parse(table_rst(chosen), document)
        return list(document.children)


def check_registry(app) -> None:
    problems = collisions(load(app.srcdir))
    if problems:
        raise ExtensionError(f"{REGISTRY}: " + "; ".join(problems))


def check_pages(app, env) -> None:
    for symbol in load(app.srcdir)["symbols"]:
        for page in symbol["pages"]:
            if page not in env.found_docs:
                LOG.warning(
                    "[hmp] symbol %r lists the page %r, which does not exist",
                    symbol["id"],
                    page,
                    location=REGISTRY,
                )


def setup(app):
    app.add_directive("hmp-notation", NotationDirective)
    app.connect("builder-inited", check_registry)
    app.connect("env-check-consistency", check_pages)
    return {"parallel_read_safe": True, "parallel_write_safe": True}
