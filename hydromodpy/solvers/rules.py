"""Rules that read several sections at once, about the solver of the run.

The first rule refuses a project that asks its flow solver for a trait the solver does
not honor: the trait would be dropped without a word. The traits are the dict `TRAITS`
the model gathers, each a section path and a test on that section. The next ones pair the
solver with the mesh and with the transports that follow it.
"""

from __future__ import annotations

from hydromodpy.errors import SolverError
from hydromodpy.model import TRAITS


def section_at(sections: dict, path: str):
    """The section a dotted path names, None when a part is absent.

    Parameters
    ----------
    sections : dict
        Sections of the project by name. Set in `solvers.rules.traits_of`.
    path : str
        Dotted path of a section, such as `model.wells`. Set in `solvers.rules.traits_of`.

    Returns
    -------
    object
        The section or value at the path, None when a part is absent.
    """
    head, *rest = path.split(".")
    value = sections.get(head)
    for part in rest:
        if value is None:
            return None
        value = value.get(part) if isinstance(value, dict) else getattr(value, part, None)
    return value


def traits_of(model) -> list[str]:
    """The traits the model asks for, in the order of `TRAITS`.

    Parameters
    ----------
    model : ModelOptions
        The `[model]` section of the project.

    Returns
    -------
    list[str]
        Names of the traits of `TRAITS` that the section asks for.
    """
    sections = {"model": model}
    return [name for name, (path, uses) in TRAITS.items() if uses(section_at(sections, path))]


def refuse_the_traits_the_solver_ignores(solver, model) -> str | None:
    """The flow solver must read every part of [model] the project asks for (E407).

    Parameters
    ----------
    solver : Options
        The `[solver]` section of the project.
    model : ModelOptions
        The `[model]` section of the project.

    Returns
    -------
    str | None
        Always None.

    Raises
    ------
    SolverError
        When the solver does not read a trait the project asks for.
    """
    from hydromodpy.solvers import known_solvers

    known = known_solvers()
    honored = known[solver.name].SUPPORTS
    texts = []
    for trait in traits_of(model):
        if trait in honored:
            continue
        others = sorted(name for name, module in known.items() if trait in module.SUPPORTS)
        tail = f"run {' or '.join(others)}" if others else "no flow solver reads it"
        texts.append(
            f"{solver.name} does not read [{TRAITS[trait][0]}] ({trait}): remove it, or {tail}"
        )
    if texts:
        raise SolverError("; ".join(texts), code="E407")
    return None


def solver_reads_the_mesh(solver, mesh) -> str | None:
    """The flow solver must read the meshes of the engine [mesh] names.

    Parameters
    ----------
    solver : Options
        The `[solver]` section of the project.
    mesh : MeshOptions
        The `[mesh]` section of the project.

    Returns
    -------
    str | None
        Sentence of the refusal, None when the solver reads the mesh.
    """
    from hydromodpy.solvers import known_solvers

    meshes = known_solvers()[solver.name].MESHES
    if mesh.engine not in meshes:
        return f"{solver.name} cannot read a {mesh.engine} mesh, it reads {sorted(meshes)}"
    return None


def refuse_a_transport_its_flow_does_not_feed(solver, transport) -> str | None:
    """Each transport must follow a flow solver it can read, with the flows it needs (E407).

    Parameters
    ----------
    solver : Options
        The `[solver]` section of the project.
    transport : dict
        The `[transport.<label>]` sections by label.

    Returns
    -------
    str | None
        Always None.
    """
    from hydromodpy.solvers import known_solvers, refuse_the_flow

    transports = known_solvers("transport")
    writes = known_solvers()[solver.name].WRITES
    for options in transport.values():
        refuse_the_flow(options.solver, transports[options.solver].REQUIRES, solver.name, writes)
    return None


RULES = {
    "refuse_a_transport_its_flow_does_not_feed": (
        ("solver", "transport"),
        refuse_a_transport_its_flow_does_not_feed,
    ),
    "refuse_the_traits_the_solver_ignores": (
        ("solver", "model"),
        refuse_the_traits_the_solver_ignores,
    ),
    "solver_reads_the_mesh": (("solver", "mesh"), solver_reads_the_mesh),
}
