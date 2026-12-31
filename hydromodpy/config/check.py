"""Rules on several sections of a project, run after the schema."""

from __future__ import annotations

from pydantic import BaseModel

from hydromodpy.errors import ConfigError
from hydromodpy.fields import solute_slug
from hydromodpy.model import RULES as MODEL_RULES
from hydromodpy.options import Rule
from hydromodpy.runs.export import check as check_export
from hydromodpy.solvers import RULES as SOLVER_RULES
from hydromodpy.solvers import module_of


def refuse_windows(run, transport, initial, solver, lakes) -> str | None:
    """A run cut in windows (`[run] chunk`) is transient, has dates, no transport, and a solver that can start from the state of another run.

    Parameters
    ----------
    run : RunOptions
        The [run] section.
    transport : Mapping
        Transport options by label, from the [transport.<name>] tables.
    initial : InitialOptions
        The [model.initial] section.
    solver : Options
        The [solver] section.
    lakes : Mapping
        Lake options by name, from the [model.lakes.<name>] tables.

    Returns
    -------
    str | None
        Refusal sentence, None when the rule holds.
    """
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
    for lake_id, lake in lakes.items():
        if any(getattr(outlet, "target", None) is not None for outlet in lake.outlets):
            return (
                f"{name}: the gate of model.lakes.{lake_id} counts on the inflow of the days before, "
                "which a new window does not know, leave chunk out"
            )
    return None


def rules_between_sections() -> list[Rule]:
    """The rules on several sections, each with the sections it reads and its sentence.

    Returns
    -------
    list[Rule]
        Rules on several sections of the solvers, the model and the run.
    """
    found = []
    for sections, rule in (SOLVER_RULES | MODEL_RULES | RULES).values():
        first = (rule.__doc__ or "").split("\n\n")[0]
        said = " ".join(first.split()).rstrip(".")
        found.append(Rule(tuple(sections), said))
    return found


def problems(project: BaseModel) -> list[str]:
    """One sentence per broken rule, empty when the project holds together.

    Parameters
    ----------
    project : BaseModel
        Project to check. Set in `config.load.project_of`.

    Returns
    -------
    list[str]
        One sentence per broken rule.
    """
    out = []
    # Solver rules first: a trait the solver ignores is named before any pair of sections.
    for sections, rule in (SOLVER_RULES | MODEL_RULES | RULES).values():
        found = rule(*(_section(project, s) for s in sections))
        if found:
            out.append(found)
    return out


def _section(project: BaseModel, path: str):
    """A section by its dotted name, `model.recharge_estimates` for instance.

    Parameters
    ----------
    project : BaseModel
        Project to read. Set in `config.load.project_of`.
    path : str
        Dotted name of a section. Set in `config.check.problems`.

    Returns
    -------
    Any
        The section.
    """
    at = project
    for part in path.split("."):
        at = getattr(at, part)
    return at


def check(project: BaseModel) -> BaseModel:
    """The project itself, or a refusal E101 with every broken rule.

    The cross checks of each [[export]] run here too, so a file no format writes is refused at load, and
    not after the solve. The rules
    between sections wait when there is a [sites]: the campaign checks the project of each site, once
    the columns of the table are laid over it.

    Parameters
    ----------
    project : BaseModel
        Project to check, placed by `config.schema.ProjectBase.placed`. Set in
        `config.load.project_of`.

    Returns
    -------
    BaseModel
        The same project.

    Raises
    ------
    ConfigError
        When a rule between sections is broken.
    """
    for request in project.export:
        check_export(request, project.root)
    found = problems(project) if project.sites is None else []
    if found:
        raise ConfigError("; ".join(found) + ", change the project file", code="E101")
    return project


def refuse_one_field_for_two(transport) -> str | None:
    """Two transports of one run have names that stay different in plain letters, since each one names a field.

    Parameters
    ----------
    transport : Mapping
        Transport options by label, from the [transport.<name>] tables.

    Returns
    -------
    str | None
        Refusal sentence, None when the rule holds.
    """
    seen: dict[str, str] = {}
    for label in transport:
        other = seen.setdefault(solute_slug(label), label)
        if other != label:
            return f"[transport.{other}] and [transport.{label}] would write the same field, rename one"
    return None


RULES = {
    "windows": (("run", "transport", "model.initial", "solver", "model.lakes"), refuse_windows),
    "transports": (("transport",), refuse_one_field_for_two),
}
"""Rules on [run], beside the ones of the solvers and of the model."""
