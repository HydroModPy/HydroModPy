"""Rules that read several sections at once, about the solver of the run."""

from __future__ import annotations


def solver_reads_the_mesh(simulation, solver, mesh) -> str | None:
    """The solver of the flow must read the mesh engine the TOML names."""
    from hydromodpy.solvers import SOLVERS

    name = solver.backend or simulation.process[0].solvers[0]
    if name in SOLVERS and mesh.engine not in SOLVERS[name].MESHES:
        return f"{name} cannot read a {mesh.engine} mesh, it reads {sorted(SOLVERS[name].MESHES)}"
    return None


RULES = {"solver_reads_the_mesh": (("simulation", "solver", "mesh"), solver_reads_the_mesh)}
