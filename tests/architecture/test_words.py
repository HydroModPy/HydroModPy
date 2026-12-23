"""Who may speak: a run says what it does through `events.py`, and only the command line prints."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).parents[2] / "hydromodpy"

PRINTS = {
    "cli/main.py",  # the result of a command
    "events.py",  # the plain lines
    "solvers/modflow6/libmf6_process.py",  # a process of its own, its output is a file
}
PYTHON_WARNINGS = {"events.py", "registry.py", "io.py", "platform.py"}


def _spoken() -> tuple[set[str], set[str], set[str]]:
    prints, warned, logs = set(), set(), set()
    for path in ROOT.rglob("*.py"):
        name = path.relative_to(ROOT).as_posix()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and ast.unparse(node.func) == "print":
                prints.add(name)
            elif isinstance(node, ast.Call) and ast.unparse(node.func) == "warnings.warn":
                warned.add(name)
            elif isinstance(node, ast.Import) and any(a.name == "logging" for a in node.names):
                logs.add(name)
            elif isinstance(node, ast.ImportFrom) and node.module == "logging":
                logs.add(name)
    return prints, warned, logs


def test_only_the_command_line_prints_and_nothing_logs():
    prints, warned, logs = _spoken()
    assert prints == PRINTS
    assert warned == PYTHON_WARNINGS
    assert logs == set()
