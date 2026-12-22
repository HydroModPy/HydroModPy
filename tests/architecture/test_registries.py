"""Registries: each one of the gates list is a dict or a read-only mapping with str keys."""

from __future__ import annotations

import ast
import importlib
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType

import pytest

import hydromodpy

PACKAGE = Path(hydromodpy.__file__).parent

NAMES = {
    "TRAITS", "RULES", "METRICS", "SOURCES", "SOLVERS", "TRANSPORTS", "BOUNDARIES",
    "ENGINES", "MESHES_ENGINES", "TERRAIN_ENGINES", "OPTIMIZERS", "SAMPLERS", "EVALUATORS",
    "EXPORTS", "FORMATS", "FIGURES", "FIELDS", "STEPS", "RECHARGE", "SOIL_LAWS",
    "ESTIMATORS", "INITIALS", "VERBS",
}  # fmt: skip


def module_name(rel: Path) -> str:
    parts = rel.with_suffix("").parts
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(["hydromodpy", *parts])


def found() -> list[tuple[str, str]]:
    """(module, registry name) for each module-level assignment of a registry name."""
    out = []
    for path in sorted(PACKAGE.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            targets = (
                node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
            )
            for t in targets:
                if isinstance(t, ast.Name) and t.id in NAMES:
                    out.append((module_name(path.relative_to(PACKAGE)), t.id))
    return out


REGISTRIES = found()
IDS = [f"{m.removeprefix('hydromodpy.')}:{n}" for m, n in REGISTRIES]


def test_the_tree_holds_registries():
    names = {n for _, n in REGISTRIES}
    assert {"SOLVERS", "FIELDS", "ENGINES", "SOURCES", "BOUNDARIES", "INITIALS", "RULES"} <= names


@pytest.mark.parametrize(("module", "name"), REGISTRIES, ids=IDS)
def test_a_registry_is_a_mapping_with_str_keys(module, name):
    registry = getattr(importlib.import_module(module), name)
    assert isinstance(registry, (dict, MappingProxyType)), type(registry)
    assert isinstance(registry, Mapping)
    assert all(isinstance(k, str) and k for k in registry)
    assert registry, f"{module}.{name} is empty"
