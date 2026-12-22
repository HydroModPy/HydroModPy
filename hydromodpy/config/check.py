"""Rules on several sections of a project, run after the schema."""

from __future__ import annotations

from pydantic import BaseModel

from hydromodpy.errors import ConfigError
from hydromodpy.fields import solute_slug
from hydromodpy.mesh.plan import check as check_mesh
from hydromodpy.model import RULES as MODEL_RULES
from hydromodpy.runs.export import check as check_export
from hydromodpy.solvers import RULES as SOLVER_RULES
from hydromodpy.solvers import module_of


def refuse_windows(run, transport, initial, solver) -> str | None:
    """A run in windows needs a state to hand from one to the next, and nothing that reads it whole."""
    if run.chunk is None:
        return None
    name = "[run] chunk"
    if run.start is None or run.regime == "steady":
        return f"{name} cuts a transient run with dates, this one is steady"
    if transport:
        return f"{name} and [transport.{next(iter(transport))}]: a transport reads the flow in one piece"
    if initial.steady is not None or initial.cycles is not None:
        return f'{name}: the first head comes from the whole run, use first_period = "steady"'
    if "prior_state" not in module_of(solver.name).SUPPORTS:
        return f"{name}: {solver.name} cannot start from the state of another run"
    return None


def problems(project: BaseModel) -> list[str]:
    """One sentence per broken rule, empty when the project holds together."""
    out = []
    # Solver rules first: a trait the solver ignores is named before any pair of sections.
    for sections, rule in (SOLVER_RULES | MODEL_RULES | RULES).values():
        found = rule(*(_section(project, s) for s in sections))
        if found:
            out.append(found)
    return out


def _section(project: BaseModel, path: str):
    """A section by its dotted name, `model.recharge_estimates` for instance."""
    at = project
    for part in path.split("."):
        at = getattr(at, part)
    return at


def check(project: BaseModel) -> BaseModel:
    """The project itself, or a refusal E101 with every broken rule.

    The cross checks of [mesh] and of each [[export]] run here too, so a table the engine never reads or
    a file no format writes is refused at load, and not after the terrain step or the solve. The rules
    between sections wait when there is a [sites]: the campaign checks the project of each site, once
    the columns of the table are laid over it.
    """
    check_mesh(project.mesh)
    for request in project.export:
        check_export(request, project.root)
    found = problems(project) if project.sites is None else []
    if found:
        raise ConfigError("; ".join(found) + ", change the project file", code="E101")
    return project


def refuse_one_field_for_two(transport) -> str | None:
    """Two transports write in one run, each under the plain form of its label."""
    seen: dict[str, str] = {}
    for label in transport:
        other = seen.setdefault(solute_slug(label), label)
        if other != label:
            return f"[transport.{other}] and [transport.{label}] would write the same field, rename one"
    return None


RULES = {
    "windows": (("run", "transport", "model.initial", "solver"), refuse_windows),
    "transports": (("transport",), refuse_one_field_for_two),
}
"""Rules on [run], beside the ones of the solvers and of the model."""
