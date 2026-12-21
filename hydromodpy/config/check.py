"""Rules on several sections of a loaded project, run after the schema."""

from __future__ import annotations

from pydantic import BaseModel

from hydromodpy.errors import ConfigError
from hydromodpy.solvers import RULES


def problems(config: BaseModel) -> list[str]:
    """One sentence per broken rule, empty when the project holds together."""
    out = []
    for name, (sections, rule) in RULES.items():
        found = rule(*(getattr(config, s) for s in sections))
        if found:
            out.append(f"{name}: {found}")
    return out


def check(config: BaseModel) -> BaseModel:
    """The config itself, or a refusal E101 naming the first broken rule."""
    found = problems(config)
    if found:
        raise ConfigError(f"{found[0]}, change the project file", code="E101")
    return config
