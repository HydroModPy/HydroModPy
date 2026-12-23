"""Add a transport model to the solved simulation of MODFLOW 6, and play both together.

MODFLOW 6 solves a transport (GWT) or tracks particles (PRT) in one simulation with the flow:
at each time step it solves the heads, then hands the flow of every face to the transport
through an exchange. So the flow is solved a second time here, in a copy of its folder. It costs
the time of the flow again, and it is exact: the transport sees every step of the flow, the
ones cut by the adaptive time step too, and no budget file of several GB is written.

The input files of the flow are copied and not one is written again, only `mfsim.nam`, which
names the models, and for the particles the face that the rain and the seepage cross. A run whose
forcings were set by a function plays them again from the file where they were recorded, so the
transport moves in the flow that the user saw.
Reference: Langevin et al. (2022), USGS TM 6-A61, for GWT and its exchange.
"""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from hydromodpy.call import Call
from hydromodpy.errors import SolverError
from hydromodpy.platform import bin_dir, binary_name
from hydromodpy.solvers import Sim, execute, forcing, time_limit, work_folder
from hydromodpy.solvers.modflow6 import packages, run_modflow
from hydromodpy.solvers.modflow6.rerun import OUTPUTS

TOP_FACE = -1
"""IFLOWFACE of the top face of a cell (MODFLOW 6 input guide, PRT)."""


@contextmanager
def followed(flow: Sim, call: Call, tag: str) -> Iterator[tuple[object, dict]]:
    """A copy of the simulation of a solved flow, ready to take the model of a transport.

    It gives the flopy simulation and the arguments of its DISV package: the cells of the
    transport are the ones of the flow.

    Parameters
    ----------
    flow : Sim
        Solved flow of MODFLOW 6. Set in `solvers.modflow6.particles.build` or
        `solvers.modflow6.solute.build`.
    call : Call
        Call of the run, which holds the work folder.
    tag : str
        Short name of the transport.

    Yields
    ------
    simulation : object
        flopy simulation loaded from the copy of the flow.
    disv : dict
        Arguments of the DISV package of the transport, the cells of the flow.

    Raises
    ------
    SolverError
        When the MODFLOW 6 files of the flow are gone (E406).
    """
    import flopy

    if flow.folder is None or not (flow.folder / "mfsim.nam").is_file():
        raise SolverError(
            f"the transport {tag} reads the MODFLOW 6 files of its flow, which are gone; "
            "set [run] keep_solver_files = true",
            code="E406",
        )
    with work_folder(call, f"{flow.native['name']}_{tag}") as folder:
        shutil.copytree(flow.folder, folder, ignore=OUTPUTS, dirs_exist_ok=True)
        with packages.STRUCTURE_LOCK:
            simulation = flopy.mf6.MFSimulation.load(
                sim_ws=str(folder), verbosity_level=0, load_only=["disv"]
            )
        packages.write_all_digits(simulation)
        yield simulation, packages.disv_arguments(flow.model, flow.options.equal_thickness)


def cross_the_top_face(folder: Path) -> None:
    """Make the recharge, the drains and the evaporation of a copied flow cross the top face.

    PRT spreads the flow of a package inside its cell unless the auxiliary IFLOWFACE names a
    face. A drain spread inside a cell is a weak sink: the particle goes on under the seepage
    face that takes its water, and the travel times come out too long. At the top face the
    particle leaves with the seepage, and the mean travel time from the water table of a steady
    aquifer is n V / Q, as it must be. MODPATH takes the same three terms at the same face. The heads do not
    change, no equation of the flow reads the auxiliary.

    Parameters
    ----------
    folder : Path
        Folder of the copied flow, whose DRN, RCHA and EVTA files are rewritten. Set in
        `solvers.modflow6.particles.build`.
    """
    for path in sorted(folder.iterdir()):
        if path.suffix not in (".drn", ".rcha", ".evta"):
            continue
        lines, block = [], ""
        for line in path.read_text().splitlines():
            words = line.lower().split()
            if words[:1] == ["end"]:
                if block == "period" and path.suffix != ".drn":  # after irch or ievt, read first
                    lines += ["  iflowface", f"    CONSTANT  {TOP_FACE}"]
                block = ""
            is_row = block == "period" and path.suffix == ".drn" and words
            lines.append(f"{line} {TOP_FACE}" if is_row else line)
            if words[:1] == ["begin"]:
                block = words[1]
                if block == "options":
                    lines.append("  AUXILIARY  IFLOWFACE")
            if block == "options" and words[:1] == ["auxiliary"]:  # the depth of the drains, first
                lines.remove("  AUXILIARY  IFLOWFACE")
                lines[-1] += "  IFLOWFACE"
        path.write_text("\n".join(lines) + "\n")


def write_beside(simulation, model, solution, exchange) -> None:
    """Write the files of a transport beside those of its flow, and name them in `mfsim.nam`.

    Parameters
    ----------
    simulation : flopy.mf6.MFSimulation
        Simulation that holds the flow and the transport. From
        `solvers.modflow6.coupled_transport.followed`.
    model : flopy.mf6.MFModel
        Model of the transport. Set in `solvers.modflow6.particles.build` or
        `solvers.modflow6.solute.build`.
    solution : flopy.mf6.ModflowIms | flopy.mf6.ModflowEms
        Solution package of the transport. Set in `solvers.modflow6.particles.build` or
        `solvers.modflow6.solute.build`.
    exchange : flopy.mf6.MFPackage
        Exchange between the flow and the transport. Set in `solvers.modflow6.particles.build` or
        `solvers.modflow6.solute.build`.
    """
    packages.refuse_long_paths(simulation)
    for part in (model, solution, exchange, simulation.name_file):
        part.write()


def play_both(sim: Sim) -> None:
    """Solve the flow again with the transport in it, as the flow was solved the first time.

    When the flow was run with a forcing function, its record `flow.applied_forcing` is
    replayed here, so the transport moves in the water the user saw. The time limit and the
    stop flag are the ones of the call of the transport.

    Parameters
    ----------
    sim : Sim
        Built transport, whose `native` holds the Sim of its flow.
    """
    flow, folder = replace(sim.native["flow"], call=sim.call), sim.folder
    options = flow.options
    if options.runner == "subprocess":
        exe = bin_dir() / binary_name("mf6")
        execute([exe], folder, flow.call, time_limit(options, flow.call), "MODFLOW 6")
        return
    session = None
    if flow.applied_forcing is not None:
        session = run_modflow.open_forcing(flow, forcing.replay(flow.applied_forcing), folder)
    try:
        for _ in run_modflow.steps(
            flow, folder, keep=frozenset(), with_head=False, session=session
        ):
            pass  # the transport writes its own files
    finally:
        if session is not None:
            session.close()
