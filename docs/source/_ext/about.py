"""The About pages: `hmp-citation`, `hmp-authors` and `hmp-studies`.

The entries come from `CITATION.cff`, the affiliations from `about/affiliations.yaml`, the
studies from `about/applications.yaml` and `theory/references.bib`. Nothing is typed twice.
"""

from __future__ import annotations

import re
from pathlib import Path

import tables
import yaml
from docutils import nodes
from sphinx.util import logging
from sphinx.util.docutils import SphinxDirective

LOG = logging.getLogger(__name__)
_ACCENT = {"'": "\u0301", "`": "\u0300", "^": "\u0302", '"': "\u0308", "~": "\u0303", "c": "\u0327"}
_TEX = re.compile(r"\\(['`^\"~]|c(?=\s|\{))\s*\{?\\?([A-Za-z])\}?")


def untex(text: str) -> str:
    """A BibTeX field as plain text."""
    import unicodedata

    text = _TEX.sub(lambda m: unicodedata.normalize("NFC", m[2] + _ACCENT[m[1]]), text)
    return text.replace("{", "").replace("}", "").replace("--", "-")


def initials(given: str) -> str:
    """`Jean-Raynald` gives `J.-R.`."""
    return " ".join("-".join(p[0] + "." for p in w.split("-") if p) for w in given.split())


def _people(entry: dict) -> list[tuple[str, str]]:
    return [(a["family-names"], a.get("given-names", "")) for a in entry["authors"]]


def records(cff: dict, version: str, year: str | None) -> list[dict]:
    """The technical note, then the software at `version`."""
    note = cff["preferred-citation"]
    versions = {i.get("description"): i["value"] for i in cff.get("identifiers", [])}
    pages = f"{note['start']}--{note['end']}" if note.get("start") else None
    return [
        {
            "kind": ("article", "JOUR"),
            "key": note["doi"].rsplit("/", 1)[-1],
            "title": note["title"],
            "authors": _people(note),
            "fields": {"journal": note["journal"], "volume": note.get("volume"),
                       "number": note.get("issue"), "year": note["year"], "pages": pages,
                       "doi": note["doi"], "url": note.get("url")},
        },
        {
            "kind": ("software", "COMP"),
            "key": "hydromodpy_software",
            "title": cff["title"],
            "authors": _people(cff),
            "fields": {"version": version, "year": year,
                       "doi": versions.get(f"Version {version}", cff.get("doi")),
                       "url": cff["repository-code"], "license": cff.get("license")},
        },
    ]  # fmt: skip


def bibtex(record: dict) -> str:
    names = " and ".join(f"{f}, {g}" for f, g in record["authors"])
    fields = {"title": record["title"], "author": names} | record["fields"]
    rows = ",\n".join(f"  {k} = {{{v}}}" for k, v in fields.items() if v)
    return f"@{record['kind'][0]}{{{record['key']},\n{rows}\n}}"


def ris(record: dict) -> str:
    tags = {"journal": "JO", "volume": "VL", "number": "IS", "year": "PY",
            "doi": "DO", "url": "UR", "version": "ET", "license": "N1"}  # fmt: skip
    lines = [f"TY  - {record['kind'][1]}", f"TI  - {record['title']}"]
    lines += [f"AU  - {f}, {g}" for f, g in record["authors"]]
    for name, value in record["fields"].items():
        if name == "pages" and value:
            start, _, end = value.partition("--")
            lines += [f"SP  - {start}", f"EP  - {end}"]
        elif value:
            lines.append(f"{tags[name]}  - {value}")
    return "\n".join([*lines, "ER  - "])


def text(record: dict) -> str:
    names = ", ".join(f"{f}, {initials(g)}" for f, g in record["authors"])
    f = record["fields"]
    where = f"https://doi.org/{f['doi']}" if f.get("doi") else f["url"]
    if record["kind"][0] == "article":
        middle = f"{f['journal']}, {f['volume']}({f['number']}), {f['pages'].replace('--', '-')}."
    else:
        middle = f"(Version {f['version']}) [Computer software]."
    return f"{names} ({f.get('year') or 'n.d.'}). {record['title']}. {middle} {where}"


FORMATS = {"bibtex": bibtex, "ris": ris, "text": text}


class CitationDirective(SphinxDirective):
    """```{hmp-citation} bibtex|ris|text"""

    required_arguments = 1

    def run(self):
        render = FORMATS[self.arguments[0]]
        root = Path(self.config.hmp_root)
        cff = yaml.safe_load((root / "CITATION.cff").read_text(encoding="utf-8"))
        changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
        released = re.search(
            rf"^## \[v?{re.escape(self.config.release)}\]\s*-\s*(\d{{4}})", changelog, re.M
        )
        entries = records(cff, self.config.release, released and released[1])
        body = "\n\n".join(render(r) for r in entries)
        block = nodes.literal_block(body, body)
        block["language"] = "bibtex" if self.arguments[0] == "bibtex" else "text"
        return [block]


class AuthorsDirective(SphinxDirective):
    def run(self):
        cff = yaml.safe_load(
            (Path(self.config.hmp_root) / "CITATION.cff").read_text(encoding="utf-8")
        )
        data = yaml.safe_load(
            (Path(self.env.srcdir) / "about/affiliations.yaml").read_text(encoding="utf-8")
        )
        names = nodes.paragraph()
        for i, (family, given) in enumerate(_people(cff)):
            numbers = data["authors"].get(family)
            if numbers is None:
                LOG.warning("%s has no affiliation in about/affiliations.yaml", family)
            names += nodes.Text(("" if i == 0 else ", ") + f"{initials(given)} {family}")
            names += nodes.superscript(text=",".join(map(str, numbers or [])))
        listing = nodes.bullet_list()
        for number, institution in sorted(data["institutions"].items()):
            line = nodes.paragraph()
            line += [nodes.superscript(text=str(number)), nodes.Text(f" {institution}")]
            listing += nodes.list_item("", line)
        return [names, listing]


class StudiesDirective(SphinxDirective):
    """The studies of `about/applications.yaml`, newest first."""

    def run(self):
        from pybtex.database import parse_file

        src = Path(self.env.srcdir)
        data = yaml.safe_load((src / "about/applications.yaml").read_text(encoding="utf-8"))
        entries = parse_file(str(src / "theory/references.bib"), bib_format="bibtex").entries
        for path in ("about/applications.yaml", "theory/references.bib"):
            self.env.note_dependency(str(src / path))
        found = []
        for study in data["studies"]:
            if study["bib"] not in entries:
                LOG.warning("applications.yaml: %s is not in references.bib", study["bib"])
                continue
            found.append((entries[study["bib"]], " ".join(study["use"].split())))
        found.sort(key=lambda pair: -int(pair[0].fields.get("year", 0)))
        rows = []
        for entry, use in found:
            people = [
                untex(" ".join(p.prelast_names + p.last_names)) for p in entry.persons["author"]
            ]
            who = f"{people[0]} et al." if len(people) > 2 else " and ".join(people)
            fields = entry.fields
            cite = nodes.paragraph()
            cite += nodes.strong(text=f"{who} ({fields.get('year', 'n.d.')})")
            title, journal = untex(fields.get("title", "")), untex(fields.get("journal", ""))
            cite += nodes.Text(f". {title}. {journal}")
            if "doi" in fields:
                url = f"https://doi.org/{fields['doi']}"
                cite += [nodes.Text(". "), nodes.reference("", f"doi:{fields['doi']}", refuri=url)]
            rows.append((cite, use))
        return [tables.table(("Paper", "What HydroModPy did"), rows, (45, 55))]


def setup(app):
    app.add_directive("hmp-citation", CitationDirective)
    app.add_directive("hmp-authors", AuthorsDirective)
    app.add_directive("hmp-studies", StudiesDirective)
    return {"parallel_read_safe": True, "parallel_write_safe": True}
