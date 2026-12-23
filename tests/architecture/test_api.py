"""The surface of the API: JSON-able arguments, documented arguments, a CLI that reads no science.

Every verb of `api/verbs.py` takes plain arguments besides `call`, so it goes through JSON
to a server, and every argument is documented by the text of its `Annotated` type, which
the command line prints as its help. The `cli/` folder imports only the kernels, `config`
and `api`: no grid, terrain, mesh, data, model, solver, run, calibration, figure, pipeline
or campaign entry.
"""

from __future__ import annotations

import ast
import inspect
import types
from pathlib import Path
from typing import Union, get_args, get_origin, get_type_hints

import pytest

import hydromodpy
from hydromodpy.api.verbs import VERBS

PACKAGE = Path(hydromodpy.__file__).parent
CLI = PACKAGE / "cli"

JSONABLE = {str, int, float, bool, type(None)}

SCIENCE = {
    "grid",
    "terrain",
    "mesh",
    "data",
    "model",
    "solvers",
    "runs",
    "calibration",
    "figures",
    "pipeline",
    "campaign",
}
KERNELS = {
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
}
ALLOWED = KERNELS | {"config", "api", "__init__"}  # the facade reads anything


def _plain(annotation):
    """The annotation without Annotated and None: a type, or a tuple of the union, or a container."""
    if hasattr(annotation, "__metadata__"):
        return _plain(annotation.__origin__)
    origin = get_origin(annotation)
    if origin in (Union, types.UnionType):
        return tuple(_plain(a) for a in get_args(annotation) if a is not type(None))
    if origin in (list, dict, tuple, set):
        return (origin, *(_plain(a) for a in get_args(annotation)))
    return annotation


def _jsonable(plain) -> bool:
    if isinstance(plain, tuple):
        if plain and plain[0] in (list, dict, tuple, set):
            return all(_jsonable(part) for part in plain[1:])
        return all(_jsonable(part) for part in plain)
    return plain in JSONABLE


@pytest.mark.parametrize("verb", sorted(VERBS))
def test_every_argument_besides_call_is_jsonable(verb):
    function = VERBS[verb]
    hints = get_type_hints(function, include_extras=True)
    for key in inspect.signature(function).parameters:
        if key == "call":
            continue
        assert _jsonable(_plain(hints[key])), f"{verb}.{key} is not a JSON type"


@pytest.mark.parametrize("verb", sorted(VERBS))
def test_every_argument_is_documented(verb):
    function = VERBS[verb]
    hints = get_type_hints(function, include_extras=True)
    for key in inspect.signature(function).parameters:
        if key == "call":
            continue
        metadata = getattr(hints[key], "__metadata__", ())
        assert any(isinstance(m, str) and m.strip() for m in metadata), (
            f"{verb}.{key} has no help text"
        )


def _imports_of(path: Path) -> list[str]:
    """Every module the file imports, at the top or inside a function."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            out.append(node.module)
    return out


def test_the_cli_imports_nothing_from_the_science():
    for path in sorted(CLI.glob("*.py")):
        for module in _imports_of(path):
            if module == "hydromodpy" or module.startswith("hydromodpy."):
                entry = module.split(".")[1] if module.count(".") >= 1 else "__init__"
                assert entry in ALLOWED, f"{path.name} imports {module}, a science entry"


def test_the_verbs_are_the_commands_of_the_cli():
    from hydromodpy.cli.main import parser

    commands = parser(VERBS)._subparsers._group_actions[0].choices
    assert set(commands) == set(VERBS)
