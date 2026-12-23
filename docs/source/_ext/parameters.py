"""The reference of the project file: one page per section, one entry per key.

The build writes the pages, so a section added to the code has its page and its line in the menu.
`hmp-table` prints the keys of a page, `hmp-sections` the list the index page opens on. Both read
the options classes through `keys.py` and `hydromodpy.config.explain`, so an entry says what
`hmp explain` says. The build also writes `_static/keys.json`, one record per key, which the search
of `js/hmp-keys.js` reads. Nothing about a key is typed in the documentation.
"""

from __future__ import annotations

import ast
import csv
import json
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

import keys
import tables
from docutils import nodes
from sphinx.util import logging
from sphinx.util.docutils import SphinxDirective

from hydromodpy.config.check import rules_between_sections
from hydromodpy.config.explain import facts_of
from hydromodpy.options import LEVELS, entry_annotation, rules_under, word_of

LOG = logging.getLogger(__name__)
KEYS = "keys.json"
GROUPS = {
    "user": "",
    "expert": "Expert keys",
    "dev": "Dev keys",
}
"""The heading of the keys of each level in a table. The user keys come first, without one."""
TABLES = ("table", "one table per name", "list of tables")
"""The forms of a key that is a table and has no shorter way to be written."""


# -- the facts of a key -----------------------------------------------------------------------------


def _default_text(value: Any) -> str:
    """A default as a project file writes it."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return f'"{value}"'
    if isinstance(value, list | tuple):
        return f"[{', '.join(_default_text(v) for v in value)}]"
    return str(value)


def facts_line(facts: dict[str, Any], *, table: bool) -> list[tuple[str, str]]:
    """What stands under a description: the form, the unit, the bounds, and what holds without it."""
    out = [("", facts["form"])]
    if facts["unit"] == "-":
        out.append(("", "no unit"))
    elif facts["unit"]:
        out.append(("", f"in {facts['unit']}"))
    if facts["bounds"]:
        out.append(("", facts["bounds"]))
    if facts["required"]:
        out.append(("required", ""))
    elif facts["unset"]:
        out.append(("left out:", facts["unset"]))
    elif not table and facts["default"] is not None and facts["default"] not in ([], {}):
        out.append(("default", f"`{_default_text(facts['default'])}`"))
    return out


def _picks(key: keys.Key) -> bool:
    """Whether the key holds the word that picks its table among others."""
    return bool(key.which) and key.which.startswith(f"{key.path.split('.')[-1]} = ")


def example_line(key: keys.Key, facts: dict[str, Any]) -> str:
    """The line of a project file that writes the key, "" when no example is known."""
    if _picks(key):
        return key.which  # the word that picks the table is its own example
    return facts["example"]


# -- the entry of a key -----------------------------------------------------------------------------


def _path(path: str) -> list[nodes.Node]:
    """`model.drain.` in grey and `conductance` in black, one text for a search in the page."""
    above, dot, name = path.rpartition(".")
    grey = [nodes.inline("", above + dot, classes=["hmp-above"])] if above else []
    return [nodes.literal("", "", *grey, nodes.Text(name))]


def _tag(level: str) -> list[nodes.Node]:
    return [] if level == "user" else [nodes.inline("", level, classes=["hmp-level", level])]


def _facts(facts: list[tuple[str, str]]) -> nodes.paragraph:
    line = nodes.paragraph(classes=["hmp-facts"])
    for word, said in facts:
        text = f"{word} {said}".strip()
        line += nodes.inline(
            "",
            "",
            *tables.inline(text),
            classes=[word.rstrip(":").replace(" ", "-")] if word else [],
        )
    return line


def entry(env, key: keys.Key, rules: list[str]) -> nodes.definition_list_item:
    """One key: its path, the line that writes it, what it does, what holds without it."""
    facts = facts_of(key.path.split(".")[-1], key.field)
    is_table = bool(key.below)
    item = nodes.definition_list_item(classes=["hmp-key"])
    term = nodes.term("", "", *_path(key.path))
    if is_table:
        to = nodes.inline("", "", *term.children)
        term = nodes.term("", "", keys.link_to(env, key.page, key.anchor, to))
    else:
        term["ids"].append(key.anchor)
    term += _tag(key.level)
    if not is_table:
        term += nodes.reference("", "¶", refid=key.anchor, classes=["headerlink"])
    item += term
    body = nodes.definition()
    if facts["description"]:
        body += tables.paragraph(" ".join(facts["description"].split()))
    if line := example_line(key, facts):
        if not is_table or facts["form"] not in TABLES:
            body += nodes.paragraph("", "", nodes.literal(line, line), classes=["hmp-line"])
    body += _facts(facts_line(facts, table=is_table))
    for rule in rules:
        body += nodes.paragraph("", "", *tables.inline(rule), classes=["hmp-rule"])
    item += body
    return item


def entries(env, block: keys.Block) -> list[nodes.Node]:
    """The keys of a table, the ones of a study first, the ones of a method, the dev ones, then the rules."""
    by_key = rules_under(block.cls)
    out: list[nodes.Node] = []
    for level, heading in GROUPS.items():
        held = [key for key in block.keys if key.level == level]
        held.sort(key=lambda key: not _picks(key))  # the word that picks the table comes first
        if not held:
            continue
        listed = nodes.definition_list(classes=["hmp-keys"])
        for key in held:
            listed += entry(env, key, by_key.get(key.path.split(".")[-1], []))
        if heading:
            names = ", ".join(key.path.split(".")[-1] for key in held)
            out += folded(heading, LEVELS[level], names, listed, closed=level == "dev")
        else:
            out.append(listed)
    if told := by_key.get("", []):
        out.append(nodes.rubric("", "Rules between these keys", classes=["hmp-group"]))
        out += [
            nodes.paragraph("", "", *tables.inline(rule), classes=["hmp-rule"]) for rule in told
        ]
    return out


def folded(heading: str, meaning: str, names: str, body: nodes.Node, *, closed: bool) -> list:
    """A group of keys under its heading. The dev keys are closed, and their names stay in sight."""
    if not closed:
        return [
            nodes.rubric("", heading, classes=["hmp-group"]),
            nodes.paragraph("", meaning, classes=["hmp-meaning"]),
            body,
        ]
    opening = (
        f'<details class="hmp-dev"><summary><span class="hmp-group">{heading}</span> '
        f'<code>{names}</code></summary><p class="hmp-meaning">{meaning}</p>'
    )
    return [nodes.raw("", opening, format="html"), body, nodes.raw("", "</details>", format="html")]


# -- the tables of a section ------------------------------------------------------------------------


def opener(block: keys.Block, holder: keys.Key | None) -> nodes.literal_block | None:
    """The lines that write a table: its short form when it has one, else its required keys."""
    header = f"[{block.path}]"
    if holder is not None:
        above, _, name = holder.path.rpartition(".")
        facts = facts_of(name, holder.field)
        if entry_annotation(holder.field.annotation, list) is not None:
            header = f"[{header}]"
        elif above and facts["example"] and facts["form"] not in TABLES and not block.which:
            return _toml(f"[{above}]", facts["example"])
    needed = [k for k in block.keys if k.field.is_required() and not k.below]
    written = [example_line(k, facts_of(k.path.split(".")[-1], k.field)) for k in needed]
    if block.which and block.which not in written:
        written.insert(0, block.which)
    return _toml(header, *filter(None, written)) if any(written) else None


def _toml(*lines: str) -> nodes.literal_block:
    text = "\n".join(lines).replace("<name>", "NAME")
    return nodes.literal_block(text, text, language="toml", classes=["hmp-opener"])


def _table_title(block: keys.Block) -> str:
    return f"[{block.path}]" + (f" with {block.which}" if block.which else "")


def _copies(env, blocks: list[keys.Block]) -> nodes.Node:
    """A table that takes the keys of another one: their names, each with its own anchor."""
    out = nodes.container(classes=["hmp-copies"])
    for block in blocks:
        first = block.same_as
        title = _table_title(first)
        line = nodes.paragraph("", "Same keys as ")
        line += keys.link_to(env, first.page, first.anchor, nodes.literal(title, title))
        line += nodes.Text(": ")
        for i, key in enumerate(block.keys):
            name = key.path[len(block.path) + 1 :]
            described = keys.every_key()[key.copy_of]
            line += nodes.Text(", ") if i else nodes.Text("")
            line += nodes.inline(
                "",
                "",
                keys.link_to(env, described.page, described.anchor, nodes.literal(name, name)),
                ids=[key.anchor],
            )
        line += nodes.Text(".")
        out += line
    return out


def _parts(env, blocks: list[keys.Block], holder: keys.Key | None) -> Iterator[nodes.Node]:
    """The sections of the tables at one place, each with the tables under it inside."""
    copies = [b for b in blocks if b.same_as is not None]
    if copies:
        part = tables.section(f"[{copies[0].path}]", copies[0].anchor)
        part["ids"] += [b.anchor for b in copies[1:]]
        if copies[0].description:
            part += tables.paragraph(" ".join(copies[0].description.split()))
        part += _copies(env, copies)
        yield part
    for block in blocks:
        if block.same_as is not None:
            continue
        part = tables.section(_table_title(block), block.anchor)
        for node in _content(env, block, holder):
            part += node
        yield part


def _content(env, block: keys.Block, holder: keys.Key | None) -> Iterator[nodes.Node]:
    opens = holder is None or holder is keys.pages()[block.page][0]
    if block.description and not opens:  # the page says it under its title
        yield tables.paragraph(" ".join(block.description.split()))
    if (lines := opener(block, holder)) is not None:
        yield lines
    yield from entries(env, block)
    for key in block.keys:
        if key.below and key.page == block.page:
            yield from _parts(env, [b for b in block.inner if b.path == key.below], key)


class TableDirective(SphinxDirective):
    """```{hmp-table}: the keys of the page it is on, and the tables under them."""

    def run(self):
        self.env.note_reread()  # read from the code, which Sphinx does not watch
        opened, blocks = keys.pages()[self.env.docname]
        section = "." not in opened.path
        if len(blocks) == 1 and "<name>" not in blocks[0].path:
            out: list[nodes.Node] = [nodes.target("", "", ids=[blocks[0].anchor])]
            out += _content(self.env, blocks[0], None if section else opened)
        else:
            out = [*_parts(self.env, blocks, opened)]
        between = [
            rule
            for rule in rules_between_sections()
            if section and opened.path in (key.split(".")[0] for key in rule.keys)
        ]
        if between:
            part = tables.section("Rules with the other sections", f"rules-of-{opened.path}")
            listed = nodes.bullet_list()
            for rule in between:
                listed += nodes.list_item("", tables.paragraph(rule.text + "."))
            part += listed
            out.append(part)
        return out


WRITTEN = "% Written by the documentation build, from the options classes."


def menu(entries: list[str]) -> str:
    """A list of pages for the menu, printed nowhere on the page."""
    return "\n".join(["```{toctree}", ":hidden:", "", *entries, "```", ""])


def write_pages(app) -> None:
    """One page per section, and one per table of a large section. Pages of old keys go."""
    root = Path(app.srcdir)
    folder = root / keys.PAGES
    wanted = {}
    for page, (key, _) in keys.pages().items():
        said = " ".join((key.field.description or "").split())
        text = f"{WRITTEN}\n\n# [{key.path}]\n\n{said}\n\n```{{hmp-table}}\n```\n"
        under = [other for other in keys.pages() if other.startswith(f"{page}/")]
        if under:  # the menu says the last word of each table, the first one is above it
            text += "\n" + menu([f"{other.rpartition('/')[2]} </{other}>" for other in under])
        wanted[root / f"{page}.md"] = text
    for path, text in wanted.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists() or path.read_text(encoding="utf-8") != text:
            path.write_text(text, encoding="utf-8")
    for path in folder.rglob("*.md"):
        if path not in wanted and path.read_text(encoding="utf-8").startswith(WRITTEN):
            path.unlink()


# -- the index page ---------------------------------------------------------------------------------


def _count(found: Iterable[keys.Key]) -> str:
    n = len({key.path for key in found})
    return f"{n} key{'s' if n > 1 else ''}"


class SectionsDirective(SphinxDirective):
    """```{hmp-sections}: the search box, and the sections of a project file with their tables."""

    def run(self):
        self.env.note_reread()
        out: list[nodes.Node] = [nodes.raw("", SEARCH_BOX, format="html")]
        listed = nodes.definition_list(classes=["hmp-sections"])
        for name, (section, blocks) in keys.sections().items():
            item = nodes.definition_list_item()
            term = nodes.term()
            shown = f"[{name}]"
            term += keys.link_to(
                self.env, section.page, section.anchor, nodes.literal(shown, shown)
            )
            term += nodes.inline(
                "", _count(k for b in blocks for k in b.every()), classes=["hmp-count"]
            )
            item += term
            body = nodes.definition()
            said = blocks[0].description or (blocks[0].cls.__doc__ or "").strip().splitlines()[0]
            body += tables.paragraph(" ".join(said.split()))
            line = nodes.paragraph(classes=["hmp-tables"])
            for block in blocks:
                for key in block.keys:
                    if key.below:
                        text = key.path.split(".", 1)[1]
                        line += keys.link_to(
                            self.env, key.page, key.anchor, nodes.literal(text, text)
                        )
                        line += nodes.Text(" ")
            if line.children:
                body += line
            item += body
            listed += item
        out.append(listed)
        return out + self.parse_text_to_nodes(menu([f"/{keys.PAGES}{s}" for s in keys.sections()]))


SEARCH_BOX = """
<div class="hmp-find" data-hmp-keys hidden>
  <label for="hmp-find-text">Find a key</label>
  <input id="hmp-find-text" type="search" autocomplete="off" spellcheck="false"
         placeholder="conductivity, model.K, HK, time step">
  <fieldset><legend>Level</legend>
    <label><input type="radio" name="level" value="all" checked> all</label>
    <label><input type="radio" name="level" value="user"> user</label>
    <label><input type="radio" name="level" value="expert"> expert</label>
    <label><input type="radio" name="level" value="dev"> dev</label>
  </fieldset>
  <label>Section <select name="section"><option value="">all</option></select></label>
  <p class="hmp-found" aria-live="polite"></p>
  <ol class="hmp-results"></ol>
</div>
"""


# -- the numbers without a key ----------------------------------------------------------------------


class NumbersDirective(SphinxDirective):
    """```{hmp-numbers}: the numbers that stay in the code, from the list the tests hold."""

    def run(self):
        folder = Path(self.config.hmp_root) / "tests" / "architecture"
        listed, test = folder / "fixed_numbers.tsv", folder / "test_numbers.py"
        self.env.note_dependency(str(listed))
        self.env.note_dependency(str(test))
        natures = next(
            ast.literal_eval(node.value)
            for node in ast.parse(test.read_text(encoding="utf-8")).body
            if isinstance(node, ast.Assign) and node.targets[0].id == "NATURES"
        )
        rows = list(csv.DictReader(listed.open(encoding="utf-8"), delimiter="\t"))
        out: list[nodes.Node] = []
        for nature, meaning in natures.items():
            held = [row for row in rows if row["nature"] == nature]
            if not held:
                continue
            part = tables.section(nature.capitalize(), f"numbers-{nature}")
            part += tables.paragraph(f"{meaning[0].upper()}{meaning[1:]}.")
            part += tables.table(
                ("Number", "File", "Why it stays"),
                [(tables.code(r["name"]), tables.code(r["file"]), r["reason"]) for r in held],
                (24, 26, 50),
            )
            out.append(part)
        return out


# -- the records the search reads -------------------------------------------------------------------


def records() -> list[dict[str, Any]]:
    """One record per dotted key: its path, its page, the line that writes it, its words.

    A key that several tables of a union hold with the same words is told once, with the tables.
    """
    out: dict[tuple, dict[str, Any]] = {}
    for section, blocks in keys.sections().values():
        for key in [section, *(key for block in blocks for key in block.every())]:
            facts = facts_of(key.path.split(".")[-1], key.field)
            says = " ".join(facts["description"].split())
            record = {
                "path": key.path,
                "url": f"{key.page}.html#{key.anchor}",
                "level": key.level,
                "line": example_line(key, facts),
                "says": says,
                "form": facts["form"] if '"' in facts["form"] else "",
                "words": word_of(key.field, "words"),
                "which": key.which,
                "copy_of": key.copy_of,
            }
            told = out.setdefault((key.path, says), record)
            if key.which not in told["which"]:
                told["which"] += f", {key.which}"
    return [{name: value for name, value in r.items() if value} for r in out.values()]


def write_keys(app, exception) -> None:
    if exception is None and app.builder.format == "html":
        target = Path(app.outdir) / "_static" / KEYS
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(records(), separators=(",", ":")), encoding="utf-8")


def on_page(app, pagename, templatename, context, doctree) -> None:
    if pagename.startswith(keys.PAGES) or pagename == "search":
        app.add_css_file("css/hmp-keys.css")
        app.add_js_file("js/hmp-keys.js", type="module")


def setup(app):
    app.setup_extension("keys")
    app.connect("html-page-context", on_page)
    app.add_directive("hmp-table", TableDirective)
    app.add_directive("hmp-sections", SectionsDirective)
    app.add_directive("hmp-numbers", NumbersDirective)
    app.connect("builder-inited", write_pages)
    app.connect("build-finished", write_keys)
    return {"parallel_read_safe": True, "parallel_write_safe": True}
