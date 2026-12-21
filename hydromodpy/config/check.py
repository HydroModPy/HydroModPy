"""Rules on several sections of a loaded project, run after the schema."""

from __future__ import annotations

from pydantic import BaseModel

from hydromodpy.errors import ConfigError
from hydromodpy.mesh.plan import check as check_mesh
from hydromodpy.model import RULES as MODEL_RULES
from hydromodpy.solvers import RULES as SOLVER_RULES


def problems(config: BaseModel) -> list[str]:
    """One sentence per broken rule, empty when the project holds together."""
    out = []
    # Solver rules first: a trait the solver ignores is named before any pair of sections.
    for name, (sections, rule) in (SOLVER_RULES | MODEL_RULES).items():
        found = rule(*(getattr(config, s) for s in sections))
        if found:
            out.append(f"{name}: {found}")
    return out


def check(config: BaseModel) -> BaseModel:
    """The config itself, or a refusal E101 naming the first broken rule.

    The cross checks of [mesh] run here too, so a table the engine never reads is refused at
    load and not after the terrain step.
    """
    check_mesh(config.mesh)
    found = problems(config)
    if found:
        raise ConfigError(f"{found[0]}, change the project file", code="E101")
    return config
