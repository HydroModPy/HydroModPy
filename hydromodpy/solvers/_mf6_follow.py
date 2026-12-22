"""Add a transport model to the solved simulation of MODFLOW 6, and play both together.

MODFLOW 6 solves a transport (GWT) or tracks particles (PRT) in one simulation with the flow:
at each time step it solves the heads, then hands the flow of every face to the transport
through an exchange. So the flow is solved a second time here, in a copy of its folder. It costs
the time of the flow again, and it is exact: the transport sees every step of the flow, the
ones cut by the adaptive time step too, and no budget file of several GB is written.

The input files of the flow are copied and not one is written again, only `mfsim.nam`, which
names the models. A run whose forcings were set by a function plays them again from the file
where they were recorded, so the transport moves in the flow that the user saw.
Reference: Langevin et al. (2022), USGS TM 6-A61, for GWT and its exchange.
"""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace

from hydromodpy.call import Call
from hydromodpy.errors import SolverError
from hydromodpy.platform import bin_dir, binary_name
from hydromodpy.solvers import Sim, execute, forcing, work_folder
from hydromodpy.solvers import mf6 as flow_solver


@contextmanager
def followed(flow: Sim, call: Call, tag: str) -> Iterator[tuple[object, dict]]:
    """A copy of the simulation of a solved flow, ready to take the model of a transport.

    It gives the flopy simulation and the arguments of its DISV package: the cells of the
    transport are the ones of the flow.
    """
    import flopy

    if flow.folder is None or not (flow.folder / "mfsim.nam").is_file():
        raise SolverError(
            f"the transport {tag} reads the MODFLOW 6 files of its flow, which are gone; "
            "set [simulation.results] keep_solver_files = true",
            code="E406",
        )
    with work_folder(call, f"{flow.native['name']}_{tag}") as folder:
        shutil.copytree(flow.folder, folder, ignore=flow_solver.OUTPUTS, dirs_exist_ok=True)
        with flow_solver.STRUCTURE_LOCK:
            simulation = flopy.mf6.MFSimulation.load(
                sim_ws=str(folder), verbosity_level=0, load_only=["disv"]
            )
        flow_solver.write_all_digits(simulation)
        yield simulation, flow_solver.disv_arguments(flow.model)


def write_beside(simulation, model, solution, exchange) -> None:
    """Write the files of a transport beside those of its flow, and name them in `mfsim.nam`."""
    flow_solver.refuse_long_paths(simulation)
    for part in (model, solution, exchange, simulation.name_file):
        part.write()


def play_both(sim: Sim) -> None:
    """Solve the flow again with the transport in it, as the flow was solved the first time.

    When the flow was run with a forcing function, its record `flow.applied_forcing` is
    replayed here, so the transport moves in the water the user saw. The time limit and the
    stop flag are the ones of the call of the transport.
    """
    flow, folder = replace(sim.native["flow"], call=sim.call), sim.folder
    runtime = flow.options.runtime
    if runtime.mf6_runner == "subprocess":
        exe = bin_dir() / binary_name(runtime.mf6_executable_name)
        execute([exe], folder, flow.call, flow_solver.time_limit(flow), "MODFLOW 6")
        return
    session = None
    if flow.applied_forcing is not None:
        session = forcing.begin(flow, forcing.replay(flow.applied_forcing), folder)
    try:
        for _ in flow_solver.steps(
            flow, folder, keep=frozenset(), with_head=False, session=session
        ):
            pass  # the transport writes its own files
    finally:
        if session is not None:
            session.close()
