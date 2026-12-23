"""Layers: every import of the tree goes up the order of the layers, never down.

The order is the one of `gates.toml`. An entry reads only the entries above it and the
members of its own row. The facade and `__main__` read anything. The check reads the
syntax of each file with ast, so a function-local import counts as well.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import hydromodpy

PACKAGE = Path(hydromodpy.__file__).parent
ROOT_NAME = "hydromodpy"

ORDER = [
    [
        "errors",
        "units",
        "time",
        "platform",
        "io",
        "budget",
        "call",
        "fields",
        "store",
        "scoring",
        "registry",
        "options",
        "events",
        "screen",
    ],
    ["grid"],
    ["terrain"],
    ["mesh"],
    ["data"],
    ["model"],
    ["solvers"],
    ["runs"],
    ["calibration"],
    ["figure_style"],
    ["figures"],
    ["config"],
    ["pipeline"],
    ["campaign"],
    ["api"],
    ["cli"],
]
FREE = {"__init__", "__main__"}
RANK = {name: i for i, row in enumerate(ORDER) for name in row}


def entry_of(rel: Path) -> str:
    """Top folder of a module of the package, or its file stem at the root."""
    return rel.parts[0] if len(rel.parts) > 1 else rel.stem


def imported_entries(rel: Path, tree: ast.AST) -> list[tuple[str, str]]:
    """(entry, spelling of the import) for each import of the package inside a module."""
    package = [ROOT_NAME, *rel.parts[:-1]]
    found: list[tuple[str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if parts[0] == ROOT_NAME and len(parts) > 1:
                    found.append((parts[1], f"import {alias.name}"))
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package[: len(package) - (node.level - 1)]
                parts = [*base, *(node.module.split(".") if node.module else [])]
            else:
                parts = (node.module or "").split(".")
            if parts[0] != ROOT_NAME:
                continue
            spelling = f"from {'.' * node.level}{node.module or ''} import {', '.join(a.name for a in node.names)}"
            if len(parts) > 1:
                found.append((parts[1], spelling))
            else:  # `from hydromodpy import grid`: each name is an entry
                found += [(a.name, spelling) for a in node.names]
    return found


def layer_violations(rel: Path, text: str) -> list[str]:
    """One sentence per import that goes down the order of the layers."""
    me = entry_of(rel)
    if me in FREE:
        return []
    out = []
    for target, spelling in imported_entries(rel, ast.parse(text)):
        if target == me:
            continue
        if me not in RANK:
            out.append(f"{rel}: the entry {me!r} is not in the layers")
        elif target not in RANK:
            out.append(f"{rel}: `{spelling}` reads {target!r}, which is not in the layers")
        elif RANK[target] > RANK[me]:
            out.append(
                f"{rel}: `{spelling}` reads {target!r}, a layer below {me!r}. Move the import"
            )
    return out


MODULES = sorted(
    p.relative_to(PACKAGE) for p in PACKAGE.rglob("*.py") if "__pycache__" not in p.parts
)


@pytest.mark.parametrize("rel", MODULES, ids=[str(m) for m in MODULES])
def test_imports_follow_the_layers(rel):
    problems = layer_violations(rel, (PACKAGE / rel).read_text(encoding="utf-8"))
    assert problems == []


def test_every_entry_of_the_tree_is_in_the_layers():
    entries = {entry_of(m) for m in MODULES} - FREE
    assert entries <= set(RANK), sorted(entries - set(RANK))


# The checker itself, on text: a refusal names the import to move.
VIOLATIONS = [
    ("errors.py", "import hydromodpy.grid", "`import hydromodpy.grid` reads 'grid'"),
    (
        "budget.py",
        "from hydromodpy.fields import FIELDS\nfrom hydromodpy.model import Model",
        "`from hydromodpy.model import Model` reads 'model'",
    ),
    ("grid.py", "def f():\n    from hydromodpy.solvers import SOLVERS", "reads 'solvers'"),
    (
        "mesh/regular.py",
        "from hydromodpy import data",
        "`from hydromodpy import data` reads 'data'",
    ),
    (
        "solvers/modflow6/flow.py",
        "from ...runs import record",
        "`from ...runs import record` reads 'runs'",
    ),
    ("solvers/modflow6/flow.py", "from ... import config", "reads 'config'"),
    ("store.py", "from hydromodpy.nowhere import x", "'nowhere', which is not in the layers"),
]
ALLOWED = [
    ("store.py", "from hydromodpy.fields import FIELDS"),  # same row
    ("fields.py", "from hydromodpy.store import TABLES"),  # same row, both ways
    ("solvers/modflow6/flow.py", "from hydromodpy.model import Model\nfrom . import results"),
    ("solvers/__init__.py", "from . import reservoir\nfrom .modflow6 import flow"),
    ("pipeline/run.py", "from hydromodpy.runs.record import open_run"),
    ("__init__.py", "from hydromodpy.cli import main"),  # the facade reads anything
    ("__main__.py", "from hydromodpy.cli import main"),
    ("errors.py", "import numpy\nimport os.path"),
]


@pytest.mark.parametrize(("rel", "text", "phrase"), VIOLATIONS)
def test_the_checker_names_the_import_to_move(rel, text, phrase):
    problems = layer_violations(Path(rel), text)
    assert len(problems) == 1
    assert phrase in problems[0]
    assert problems[0].startswith(rel)


@pytest.mark.parametrize(("rel", "text"), ALLOWED)
def test_the_checker_lets_a_legal_import_pass(rel, text):
    assert layer_violations(Path(rel), text) == []
