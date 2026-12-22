"""Rules that read several sections at once, about the solver of the run.

The first rule refuses a project that asks its flow solver for a trait the solver does
not honor: the trait would be dropped without a word. The traits are the dict `TRAITS`
the model gathers, each a section path and a test on that section. The next ones read the
list of processes: one flow, then the transports that follow it.
"""

from __future__ import annotations

from hydromodpy.errors import SolverError
from hydromodpy.model import TRAITS


def flow_solver(simulation, solver) -> str:
    """The name of the flow solver of the run: `solver.backend`, else the one of the flow process, "" without one."""
    if solver.backend:
        return solver.backend
    flows = [process.solvers[0] for process in simulation.process if process.kind == "flow"]
    return flows[0] if flows else ""


def transports_of(simulation) -> list[tuple[str, str]]:
    """The transports of the run in their order: (id of the process, name of the solver)."""
    return [
        (process.id, name)
        for process in simulation.process
        if process.kind == "transport"
        for name in process.solvers
    ]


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
    """Refuse (E407) a trait the flow solver would ignore without a word."""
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


def one_flow_then_its_transport(simulation) -> str | None:
    """A run solves one flow, and the transport reads it, so the flow comes first."""
    kinds = [process.kind for process in simulation.process]
    ids = [process.id for process in simulation.process]
    if len(set(ids)) < len(ids):
        return f"[[simulation.process]] uses an id twice ({', '.join(ids)}), give each its own"
    if kinds not in (["flow"], ["flow", "transport"]):
        return (
            f"[[simulation.process]] lists {', '.join(kinds) or 'nothing'}, and a run is one flow "
            "then at most one transport, which may name several solvers"
        )
    if len(simulation.process[0].solvers) > 1:
        return "the flow process names several solvers and a run solves one flow, keep one"
    names = [name for _, name in transports_of(simulation)]
    if len(set(names)) < len(names):
        return f"the transport process names a solver twice ({', '.join(names)}), keep one"
    return None


def refuse_a_transport_its_flow_does_not_feed(simulation, solver) -> str | None:
    """Refuse (E407) a transport that cannot follow the flow solver of the run."""
    from hydromodpy.solvers import known_solvers, refuse_the_flow

    flows, transports = known_solvers(), known_solvers("transport")
    flow = flow_solver(simulation, solver)
    for _, name in transports_of(simulation):
        if name not in transports:
            return f"no transport named {name!r}, pick one of {', '.join(sorted(transports))}"
        if flow in flows:
            refuse_the_flow(name, transports[name].REQUIRES, flow, flows[flow].WRITES)
    return None


def every_transport_section_is_played(simulation, transport) -> str | None:
    """A [transport.<name>] section no process lists would be dropped without a word."""
    played = {name for _, name in transports_of(simulation)}
    idle = [name for name, options in transport if options is not None and name not in played]
    if idle:
        return (
            f"[transport.{idle[0]}] is written and no process plays it; add "
            f'[[simulation.process]] kind = "transport", solvers = ["{idle[0]}"] after the flow, '
            "or remove the section"
        )
    return None


RULES = {
    "one_flow_then_its_transport": (("simulation",), one_flow_then_its_transport),
    "refuse_a_transport_its_flow_does_not_feed": (
        ("simulation", "solver"),
        refuse_a_transport_its_flow_does_not_feed,
    ),
    "every_transport_section_is_played": (
        ("simulation", "transport"),
        every_transport_section_is_played,
    ),
    "refuse_the_traits_the_solver_ignores": (
        ("simulation", "solver", "flow", "domain"),
        refuse_the_traits_the_solver_ignores,
    ),
    "solver_reads_the_mesh": (("simulation", "solver", "mesh"), solver_reads_the_mesh),
}
