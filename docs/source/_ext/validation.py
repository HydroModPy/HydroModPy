"""`hmp-validation`: the matrix case x solver of `validation_cases/results.json`.

Each cell is the main error of the case over its limit, with the order of convergence. Then
one part per case file: its source, the docstring of the module, and a figure that lays the
computed values on the exact ones. Nothing is computed again here.
"""

from __future__ import annotations

import base64
import importlib
import inspect
import io
import json
from pathlib import Path

import tables
from docutils import nodes
from sphinx.util import logging
from sphinx.util.docutils import SphinxDirective

LOG = logging.getLogger(__name__)
RESULTS = "validation_cases/results.json"
COLORS = ["#0072B2", "#D55E00", "#009E73", "#CC79A7", "#E69F00", "#56B4E9"]
MARKERS = "osD^vP"


def columns(rows: list[dict], cases: dict) -> list[str]:
    """The solver columns: the order of the grid first, then any other label."""
    grid = importlib.import_module("validation_cases.grid")
    known = [*grid.LABELS.values(), grid.PETSC_LABEL]
    found = {row["label"] for row in rows} | {x for case in cases.values() for x in case.limits}
    return [c for c in dict.fromkeys(known) if c in found] + sorted(found - set(known))


def cell(row: dict | None, named: bool) -> str:
    if row is None:
        return "not recorded" if named else ""
    if "errors" not in row:
        return "failed" if row.get("faults") else "not run"
    primary = row["primary"]
    limit = row["limits"].get(primary)
    error = abs(row["errors"][primary])  # a signed error is judged on its size, as the grid does
    text = f"{error / limit:.2f}" if limit else f"{error:.2g}"
    if row.get("order") is not None:
        text += f", p = {row['order']:.1f}"
    return text + (" FAILED" if row.get("faults") else "")


def matrix(rows: list[dict], labels: list[str], cases: dict) -> nodes.table:
    by_key = {(r["case"], r["label"]): r for r in rows}
    body = []
    for case in sorted(cases):
        link = nodes.reference("", "", nodes.literal(case, case), refid=f"case-{case}")
        name = nodes.paragraph("", "", link)
        limits = cases[case].limits
        body.append((name, *(cell(by_key.get((case, x)), x in limits) for x in labels)))
    widths = (28, *([12] * len(labels)))
    out = tables.table(("Case", *labels), body, widths)
    out["classes"].append("hmp-val-matrix")
    return out


def module_of(package, case: str) -> str:
    """The case file whose `CASES` holds a case."""
    for _, module in sorted(vars(package).items()):
        if case in getattr(module, "CASES", {}) and inspect.ismodule(module):
            return module.__name__
    raise KeyError(case)


def prose(doc: str) -> list[nodes.Node]:
    """A module docstring: paragraphs, and the indented blocks (equations) kept as they are."""
    out: list[nodes.Node] = []
    for block in inspect.cleandoc(doc).split("\n\n"):
        if block.startswith(" "):
            text = inspect.cleandoc("\n" + block)
            out.append(nodes.literal_block(text, text, language="text"))
        elif block.startswith("- "):
            items = [" ".join(x.split()) for x in f"\n{block}".split("\n- ")[1:]]
            rows = [nodes.list_item("", tables.paragraph(x)) for x in items]
            out.append(nodes.bullet_list("", *rows))
        elif block.strip():
            out.append(tables.paragraph(" ".join(block.split())))
    return out


def figure(rows: list[dict], theme: str) -> str:
    """The exact curve and the computed points of every solver, as a PNG data URI."""
    from matplotlib.figure import Figure

    ink, paper = ("#222222", "#ffffff") if theme == "light" else ("#dddddd", "#121212")
    fig = Figure(figsize=(6.4, 3.4), facecolor=paper)
    ax = fig.add_subplot(facecolor=paper)
    first = rows[0]["curve"]
    for i, row in enumerate(rows):
        curve = row["curve"]
        # One line per row: a reference anchored on each run gives several, the others overlap.
        points = sorted(zip(curve["x"], curve["exact"], strict=True))
        ax.plot(*zip(*points, strict=True), color=ink, lw=0.8, label="" if i else "exact")
        ax.plot(curve["x"], curve["computed"], MARKERS[i % 6], color=COLORS[i % 6], ms=4,
                mfc="none", label=row["label"])  # fmt: skip
    ax.set_xlabel(first["axes"][0], color=ink)
    ax.set_ylabel(first["axes"][1], color=ink)
    ax.tick_params(colors=ink)
    for spine in ax.spines.values():
        spine.set_color(ink)
    ax.grid(alpha=0.3)
    ax.legend(fontsize=8, facecolor=paper, edgecolor=ink, labelcolor=ink)
    out = io.BytesIO()
    fig.savefig(out, format="png", dpi=100, bbox_inches="tight", facecolor=paper)
    return "data:image/png;base64," + base64.b64encode(out.getvalue()).decode()


def one_case(case: str, rows: list[dict], title: str) -> list[nodes.Node]:
    """The errors of every solver of one case, then its figure."""
    played = [r for r in rows if "errors" in r]
    out: list[nodes.Node] = [nodes.rubric(text=title, ids=[f"case-{case}"])]
    if not played:
        return out
    names = list(dict.fromkeys(k for r in played for k in r["errors"]))
    body = []
    for row in played:
        pairs = [(row["errors"].get(n), row["limits"].get(n)) for n in names]
        values = ["" if v is None else f"{v:.3g}" + ("" if m is None else f" / {m:.3g}")
                  for v, m in pairs]  # fmt: skip
        body.append((row["label"], f"{row['h']:g}", str(row["cells"]), *values))
    header = ("Solver", "h (m)", "Cells", *names)
    out.append(tables.table(header, body, (18, 7, 8, *([14] * len(names)))))
    faults = [f"{r['label']}: {fault}" for r in rows for fault in r.get("faults") or []]
    if faults:
        warning = nodes.warning()
        warning += [tables.paragraph(f) for f in faults]
        out.append(warning)
    why = dict.fromkeys(r["why_no_order"] for r in played if r.get("why_no_order"))
    out += [tables.paragraph(f"No order of convergence is checked. {w}") for w in why]
    drawn = [r for r in played if r.get("curve")]
    if drawn:
        for theme in ("light", "dark"):
            image = nodes.image(uri=figure(drawn, theme), alt=f"{title}: exact and computed")
            image["classes"] += [f"only-{theme}", "dark-light"]
            out.append(image)
    return out


class ValidationDirective(SphinxDirective):
    """```{hmp-validation}"""

    def run(self) -> list[nodes.Node]:
        path = Path(self.config.hmp_root) / RESULTS
        self.env.note_dependency(str(path))
        if not path.is_file():
            return [tables.paragraph("No results recorded.")]
        rows = json.loads(path.read_text(encoding="utf-8"))["rows"]
        cases = importlib.import_module("validation_cases.cases").CASES
        gone = sorted({r["case"] for r in rows} - set(cases))
        if gone:
            LOG.warning("[hmp] results of unknown cases: %s", gone, location=self.get_location())
        rows = [r for r in rows if r["case"] in cases]
        labels = columns(rows, cases)
        out: list[nodes.Node] = [matrix(rows, labels, cases)]
        package = importlib.import_module("validation_cases.cases")
        modules: dict[str, list[str]] = {}
        for case in sorted(cases):
            modules.setdefault(module_of(package, case), []).append(case)
        for name, names in sorted(modules.items()):
            module = importlib.import_module(name)
            stem = name.rsplit(".", 1)[-1]
            part = tables.section(cases[names[0]].title if len(names) == 1 else stem, stem)
            sources = dict.fromkeys(cases[c].source for c in names)
            part += tables.paragraph(f"Reference solution: {'; '.join(sources)}.")
            part += prose(module.__doc__ or "")
            for case in names:
                mine = sorted(
                    (r for r in rows if r["case"] == case), key=lambda r: labels.index(r["label"])
                )
                part += one_case(case, mine, f"{case}: {cases[case].title}")
            out.append(part)
        return out


def setup(app):
    app.add_directive("hmp-validation", ValidationDirective)
    return {"parallel_read_safe": True, "parallel_write_safe": True}
