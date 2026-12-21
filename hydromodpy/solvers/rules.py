"""Rules that read several sections at once, about the solver of the run.

The first rule refuses a project that asks its flow solver for a trait the solver does not
honor: the trait would be dropped without a word. The traits are the dict `TRAITS` the
model gathers, each a section path and a test on that section.
"""

from __future__ import annotations

from hydromodpy.errors import SolverError
from hydromodpy.model import TRAITS


def flow_solver(simulation, solver) -> str:
    """The name of the flow solver of the run: `solver.backend`, else the first process."""
    return solver.backend or simulation.process[0].solvers[0]


def section_at(sections: dict, path: str):
    """The section a dotted path names, None when a part is absent."""
    head, *rest = path.split(".")
    value = sections.get(head)
    for part in rest:
        if value is None:
            return None
        value = value.get(part) if isinstance(value, dict) else getattr(value, part, None)
    return value


def traits_of(flow, domain, solver) -> list[str]:
    """The traits the sections ask for, in the order of `TRAITS`."""
    sections = {"flow": flow, "domain": domain, "solver": solver}
    found = [name for name, (path, uses) in TRAITS.items() if uses(section_at(sections, path))]
    if "properties" not in found and "depth_model" in domain.model_fields_set:
        found.append("properties")
    return found


def refuse_the_traits_the_solver_ignores(simulation, solver, flow, domain) -> str | None:
    """Refuse (E407) a trait the flow solver would ignore without a word (v2 wording)."""
    from hydromodpy.solvers import known_solvers

    known = known_solvers()

    name = flow_solver(simulation, solver)
    if name not in known:
        return None
    honored = known[name].SUPPORTS
    texts = []
    for trait in traits_of(flow, domain, solver):
        if trait in honored:
            continue
        others = sorted(
            n for n, m in known.items() if m.KIND == "flow" and n != name and trait in m.SUPPORTS
        )
        where = f"{TRAITS[trait][0] if trait in TRAITS else 'domain.depth_model'} ({trait})"
        tail = (
            f"run a flow solver that honors it ({', '.join(others)})"
            if others
            else "no flow solver of this installation honors it"
        )
        texts.append(
            f"solver.backend = {name!r} does not honor {where}: it would be ignored "
            f"without a word. Remove it, or {tail}."
        )
    if texts:
        raise SolverError(" ".join(texts), code="E407")
    return None


def solver_reads_the_mesh(simulation, solver, mesh) -> str | None:
    """The solver of the flow must read the mesh engine the TOML names."""
    from hydromodpy.solvers import known_solvers

    known = known_solvers()

    name = flow_solver(simulation, solver)
    if name in known and mesh.engine not in known[name].MESHES:
        return f"{name} cannot read a {mesh.engine} mesh, it reads {sorted(known[name].MESHES)}"
    return None


RULES = {
    "refuse_the_traits_the_solver_ignores": (
        ("simulation", "solver", "flow", "domain"),
        refuse_the_traits_the_solver_ignores,
    ),
    "solver_reads_the_mesh": (("simulation", "solver", "mesh"), solver_reads_the_mesh),
}
