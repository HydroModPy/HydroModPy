"""`hmp-registry NAME`: one row per name of a registry, read from its dict."""

from __future__ import annotations

import inspect
from collections.abc import Callable

import tables
from docutils import nodes
from sphinx.util import logging
from sphinx.util.docutils import SphinxDirective

LOG = logging.getLogger(__name__)


def _modules(registry, third: str, value: Callable):
    rows = [(k, value(m), tables.first_sentence(m.__doc__)) for k, m in registry.items()]
    return ("Name", third, "Description"), (24, 20, 56), rows


def solvers():
    from hydromodpy.solvers import SOLVERS

    return _modules(SOLVERS, "Meshes", lambda m: ", ".join(sorted(getattr(m, "MESHES", ()))))


def capabilities():
    """What of [model] each flow solver reads: the rows of `TRAITS`, the columns of `SUPPORTS`."""
    from hydromodpy.model import TRAITS
    from hydromodpy.solvers import SOLVERS

    paths = [path for path, _ in TRAITS.values()]
    rows = []
    for trait, (path, _) in TRAITS.items():
        said = "" if paths.count(path) == 1 else trait.replace("_", " ")
        rows.append((path, said, *("yes" if trait in m.SUPPORTS else "" for m in SOLVERS.values())))
    return ("Key", "For", *SOLVERS), (34, 18, *(12 for _ in SOLVERS)), rows


def transports():
    from hydromodpy.solvers import TRANSPORTS

    return _modules(TRANSPORTS, "Kind", lambda m: str(getattr(m, "KIND", "")))


def sources():
    from hydromodpy.data import SECTIONS, SOURCES
    from hydromodpy.options import classes_of, entry_annotation

    classes = {}
    for variable, section in SECTIONS.items():
        field = section.model_fields.get("sources")
        entry = entry_annotation(field.annotation, list) if field else None
        for cls in classes_of(entry) if entry is not None else []:
            literal = cls.model_fields.get("source")
            names = getattr(literal and literal.annotation, "__args__", ())
            for name in names:
                classes[f"{variable}_{name}"] = cls
    rows = []
    for key, function in SOURCES.items():
        described = classes.get(key)
        doc = (described and described.__doc__) or function.__doc__
        rows.append((key, _source_unit(key), tables.first_sentence(doc)))
    return ("Name", "Unit inside", "Description"), (30, 12, 58), rows


def _source_unit(key: str) -> str:
    from hydromodpy.data.climate import INTERNAL_UNIT

    variable = max((v for v in INTERNAL_UNIT if key.startswith(v + "_")), key=len, default="")
    return INTERNAL_UNIT.get(variable, "")


def figures():
    from hydromodpy.figures import FIGURES

    rows = []
    for name, figure in FIGURES.items():
        options = list(inspect.signature(figure).parameters)[1:]  # the first is what is drawn
        options = [o for o in options if o != "style"]  # every figure has it, [figures.style]
        rows.append((name, tables.first_sentence(figure.__doc__), ", ".join(options)))
    return ("Name", "Description", "Options"), (26, 44, 30), rows


def metrics():
    from hydromodpy.scoring import METRICS

    rows = [
        (
            key,
            "none" if m.dimensionless else "the one of the series",
            "smallest" if m.best == "min" else "largest" if m.best == "max" else str(m.best),
            ", ".join(m.series),
            m.doc,
        )
        for key, m in METRICS.items()
    ]
    return ("Name", "Unit", "Best", "Series", "Description"), (16, 12, 8, 18, 46), rows


def methods():
    from hydromodpy.calibration.methods import METHODS

    rows = []
    for name, method in METHODS.items():
        options = ", ".join(
            f"{key} = {field.get_default(call_default_factory=True)!r}"
            for key, field in method.Options.model_fields.items()
        )
        rows.append((name, tables.first_sentence(method.propose.__doc__), options))
    return ("Name", "Description", "Options and defaults"), (20, 48, 32), rows


def fields():
    from hydromodpy.fields import FIELDS

    rows = [(k, f.units, f.shape.replace("_", ", "), f.long_name) for k, f in FIELDS.items()]
    return ("Name", "Unit", "Axes", "Description"), (30, 10, 18, 42), rows


def series_and_tables():
    from hydromodpy.store import TABLES

    rows = []
    for key, table in TABLES.items():
        columns = ", ".join(
            f"`{name}`" + (f" ({unit})" if unit not in ("none", "1") else "")
            for name, _, unit in table.columns
        )
        rows.append((key, columns))
    return ("Table", "Columns and units"), (22, 78), rows


def exports():
    from hydromodpy.runs.formats import FORMATS

    rows = [(k, f.suffix, ", ".join(f.writes), f.help) for k, f in FORMATS.items()]
    return ("Name", "Suffix", "Writes", "Description"), (16, 10, 14, 60), rows


def codes():
    from hydromodpy.errors import CODES, EXIT_OF_CODE

    rows = [
        (f"HMPY.{code}", cls.__name__, str(EXIT_OF_CODE.get(code, cls.exit)), meaning)
        for code, (cls, meaning) in CODES.items()
    ]
    return ("Code", "Error class", "Exit", "Meaning"), (14, 18, 6, 62), rows


def environment():
    from hydromodpy.platform import ENVIRONMENT

    return ("Variable", "What it sets"), (30, 70), list(ENVIRONMENT.items())


REGISTRIES = {
    "SOLVERS": solvers,
    "TRANSPORTS": transports,
    "CAPABILITIES": capabilities,
    "SOURCES": sources,
    "FIGURES": figures,
    "METRICS": metrics,
    "METHODS": methods,
    "FIELDS": fields,
    "TABLES": series_and_tables,
    "EXPORTS": exports,
    "CODES": codes,
    "ENVIRONMENT": environment,
}


class RegistryDirective(SphinxDirective):
    """```{hmp-registry} METRICS"""

    required_arguments = 1

    def run(self) -> list[nodes.Node]:
        self.env.note_reread()  # read from the code, which Sphinx does not watch
        name = self.arguments[0]
        if name not in REGISTRIES:
            LOG.warning("[hmp] no registry %r", name, location=self.get_location())
            return []
        header, widths, rows = REGISTRIES[name]()
        rows = [(tables.code(row[0]), *row[1:]) for row in rows]
        return [tables.table(header, rows, widths)]


def setup(app):
    app.add_directive("hmp-registry", RegistryDirective)
    return {"parallel_read_safe": True, "parallel_write_safe": True}
