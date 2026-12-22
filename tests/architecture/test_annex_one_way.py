"""One way: `hydromodpy` never imports `hydromodpy_annex`.

The annex reads the library, never the other way round: a wheel user installs `hydromodpy`
alone, so an import of the annex from inside the package would break at import time for
everyone. The check reads the syntax of each file of `hydromodpy/` with ast, so a
function-local import counts as well. The annex itself imports `hydromodpy` freely.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import hydromodpy

PACKAGE = Path(hydromodpy.__file__).parent
ANNEX = "hydromodpy_annex"


def annex_imports(text: str) -> list[str]:
    """One sentence per import of the annex in a module of the package."""
    found = []
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Import):
            found += [f"import {a.name}" for a in node.names if a.name.split(".")[0] == ANNEX]
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                continue  # a relative import never leaves the package
            if module.split(".")[0] == ANNEX:
                found.append(f"from {module} import {', '.join(a.name for a in node.names)}")
    return found


MODULES = sorted(
    p.relative_to(PACKAGE) for p in PACKAGE.rglob("*.py") if "__pycache__" not in p.parts
)


@pytest.mark.parametrize("rel", MODULES, ids=[str(m) for m in MODULES])
def test_no_module_of_the_package_imports_the_annex(rel):
    problems = annex_imports((PACKAGE / rel).read_text(encoding="utf-8"))
    assert problems == []


def test_the_checker_names_the_import():
    text = "import hydromodpy\nfrom hydromodpy_annex import pathlines\n"
    assert annex_imports(text) == ["from hydromodpy_annex import pathlines"]
    local = "def f():\n    import hydromodpy_annex.pathlines\n"
    assert annex_imports(local) == ["import hydromodpy_annex.pathlines"]
    assert annex_imports("from . import sibling\nimport hydromodpy.runs") == []
