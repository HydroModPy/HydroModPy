"""No number is hidden in the code: it is a key of the project file, or it has its line in the list.

`fixed_numbers.tsv` holds the numbers that stay in the code, with their nature and the reason. The
documentation shows this list to the readers, so a reason is a sentence for a hydrogeologist.
"""

from __future__ import annotations

import ast
import csv
from pathlib import Path

import pytest

import hydromodpy
from hydromodpy.config.schema import project_class
from hydromodpy.options import LEVELS, Options, classes_of, entry_annotation, word_of

PACKAGE = Path(hydromodpy.__file__).parent
LIST = Path(__file__).with_name("fixed_numbers.tsv")

NATURES = {
    "unit": "a conversion between two units, or the length of a day",
    "constant": "a constant of physics or of the Earth",
    "law": "a coefficient of a published law, another value is another law",
    "code": "a number another program or a file format chose",
    "rounding": "the rounding of numbers with 16 digits, far under any physical size",
    "text": "how much of a message or of a list is shown",
    "default": "the value a key takes when the file leaves it out and another key has a given value",
    "machine": "a limit of an operating system or of a process, no result depends on it",
}
SCIENCE = ("terrain", "mesh", "model", "solvers", "calibration", "grid.py", "scoring.py")
"""Where a decimal number inside a function is read too, and not only the named ones."""
PLAIN = {0.0, 0.25, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 4.0, 10.0, 100.0, 1000.0}
"""Decimal numbers of the arithmetic of a formula: a half, a square, a percentage."""


def rows() -> list[dict[str, str]]:
    with LIST.open(encoding="utf-8", newline="") as text:
        return list(csv.DictReader(text, delimiter="\t"))


def _holds_a_number(node: ast.expr) -> bool:
    """Whether an expression is made of literals only, one of them a number."""
    literal = (ast.Constant, ast.Tuple, ast.List, ast.Set, ast.Dict, ast.BinOp, ast.UnaryOp)
    inside = (ast.operator, ast.unaryop, ast.expr_context)
    if not all(isinstance(n, literal + inside) for n in ast.walk(node)):
        return False
    return any(
        isinstance(n, ast.Constant)
        and isinstance(n.value, int | float)
        and not isinstance(n.value, bool)
        for n in ast.walk(node)
    )


def numbers_of(path: Path) -> set[str]:
    """The named numbers of a module, and the decimal ones written inside its functions."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = set()
    for node in tree.body:
        if isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None:
            target = node.targets[0] if isinstance(node, ast.Assign) else node.target
            if _holds_a_number(node.value):  # `WIDTH, HEIGHT = 11, 24` names two numbers
                found |= {n.id for n in ast.walk(target) if isinstance(n, ast.Name)}
    if path.relative_to(PACKAGE).parts[0] in SCIENCE:
        for function in ast.walk(tree):
            if isinstance(function, ast.FunctionDef):
                found |= {
                    repr(n.value)
                    for n in ast.walk(function)
                    if isinstance(n, ast.Constant)
                    and isinstance(n.value, float)
                    and n.value not in PLAIN
                }
    return found


def test_every_number_is_a_key_or_has_its_reason():
    listed = {(row["file"], row["name"]) for row in rows()}
    there = {
        (path.relative_to(PACKAGE).as_posix(), name)
        for path in sorted(PACKAGE.rglob("*.py"))
        for name in numbers_of(path)
    }
    hidden = sorted(there - listed)
    assert not hidden, (
        f"{len(hidden)} numbers are written in the code: {hidden[:20]}. Make each one a key of the "
        "options class of its step, with `expert(...)` or `dev(...)`, and pass the options to the "
        f"function. A number nobody may change gets a line in {LIST.name}"
    )
    gone = sorted(listed - there)
    assert not gone, f"{gone[:20]} are in {LIST.name} and not in the code any more, delete them"


def test_every_reason_has_a_known_nature():
    assert {row["nature"] for row in rows()} <= NATURES.keys()
    assert [row for row in rows() if len(row["reason"].split()) < 3] == []


def tables() -> list[type[Options]]:
    """Every options class of a project."""
    seen: list[type[Options]] = []

    def walk(cls: type[Options]) -> None:
        if cls in seen:
            return
        seen.append(cls)
        for field in cls.model_fields.values():
            kind = field.annotation
            entry = entry_annotation(kind, dict) or entry_annotation(kind, list)
            for inner in classes_of(entry if entry is not None else kind):
                walk(inner)

    walk(project_class())
    return seen


@pytest.mark.parametrize("cls", tables(), ids=lambda c: f"{c.__module__[11:]}.{c.__name__}")
def test_a_table_says_its_levels_and_its_rules(cls):
    fields = cls.model_fields
    assert {word_of(field, "level") for field in fields.values()} <= LEVELS.keys()
    ways = [way for group in cls.ways() for way in group]
    ties = [key for tie in cls.every_tie() for key in tie.keys]
    assert [key for key in (*ways, *ties) if key not in fields] == []
    silent = [
        name
        for name, check in cls.__pydantic_decorators__.model_validators.items()
        if check.info.mode == "after" and not (check.func.__doc__ or "").strip()
    ]
    assert not silent, f"{silent}: write the rule in the docstring, the documentation shows it"
