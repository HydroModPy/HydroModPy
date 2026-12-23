"""The state a MODFLOW 6 run starts from, when a run of its own has to find it.

A steady start solves the mean forcing of the run. A cyclic start plays the forcing of the run
again and again until the heads settle. The stage of the reaches before the first step comes
from the same state, or from the first period held until nothing moves. Each of these runs is a
MODFLOW 6 simulation in a folder beside the one of the run, with a loose closure, the table [solver.start]
(`solve_start`).

Heads and stages are in m.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import numpy as np

from hydromodpy.call import Call, check_stop
from hydromodpy.events import warn
from hydromodpy.model import Model
from hydromodpy.model.initial import (
    CyclicStart,
    HeadRule,
    SolvedState,
    SteadyStart,
    cycles_settled,
    first_period,
    restart_reaches,
    steady_forcing,
)
from hydromodpy.platform import bin_dir, binary_name
from hydromodpy.solvers import Sim, execute, time_limit
from hydromodpy.solvers.modflow6 import results as out
from hydromodpy.solvers.modflow6 import run_modflow
from hydromodpy.solvers.modflow6.lakes import apply_lake_stages, lake_bands
from hydromodpy.solvers.modflow6.options import Options
from hydromodpy.solvers.modflow6.packages import assemble, write
from hydromodpy.solvers.modflow6.streams import put_reach_stages, stores_water


def set_start_state(sim: Sim) -> None:
    """Compute the start state a transient run asks for, and put it in its packages.

    Parameters
    ----------
    sim : Sim
        Built run, before its files are written. From `solvers.modflow6.packages.assemble`.
    """
    start, native = sim.model.initial, sim.native
    if np.all(sim.model.time.steady):
        return  # a steady run does not depend on its start
    if isinstance(start, SteadyStart):
        start = steady_start(sim)
        native["ic"].strt.set_data(start.head)
    elif isinstance(start, CyclicStart):
        start = cyclic_start(sim)
        native["ic"].strt.set_data(start.head)
        if start.lake_stages:
            apply_lake_stages(native["gwf"].get_package("LAK"), start.lake_stages)
    if stores_water(sim.model):
        stages = reach_start(sim, start)
        put_reach_stages(native["gwf"].get_package("SFR"), sim.model.rivers[0], stages)


def reach_start(sim: Sim, start) -> dict[str, float]:
    """The stage of each reach before the first transient step, by id, m.

    It is the one of the state the run starts from. The stages of the first period, held until
    nothing moves, serve in two cases: this period is steady and sets them, or the start is only
    a head (`top`, a depth) and says nothing of the channels.

    Parameters
    ----------
    sim : Sim
        Built run. From `solvers.modflow6.packages.assemble`.
    start : HeadRule | PriorState | SolvedState
        State the run starts from. Set in `solvers.modflow6.initial_state.set_start_state`.

    Returns
    -------
    dict[str, float]
        Stage of each reach by id, in m.
    """
    restart_reaches(sim.model)
    stages = getattr(start, "reach_stages", None)
    if stages and not sim.model.time.steady[0]:
        return stages
    folder = sim.folder / "first_period"
    return out.final_reach_stages(
        solve_start(first_period(sim.model), sim.options, sim.call, folder)
    )


def steady_start(sim: Sim) -> SolvedState:
    """The steady head (nlay, n) and reach stages under the mean forcing of the run, m.

    Parameters
    ----------
    sim : Sim
        Built run. From `solvers.modflow6.packages.assemble` or set in
        `solvers.modflow6.rerun.rerun`.

    Returns
    -------
    SolvedState
        Steady head, (nlay, n), and reach stages under the mean forcing, in m.
    """
    folder = sim.folder / "steady_start"
    done = solve_start(steady_forcing(sim.model), sim.options, sim.call, folder)
    return SolvedState(
        done.native["heads"][-1], "modflow6", reach_stages=out.final_reach_stages(done)
    )


def cyclic_start(sim: Sim) -> SolvedState:
    """The heads, lake and reach stages once the forcing of the run was repeated until they settle.

    Each cycle starts from the end of the one before. They have settled when no head and no
    stage moves by more than `tol_head_m` between the ends of two cycles.

    Parameters
    ----------
    sim : Sim
        Built run, with a cyclic start in its Model. From `solvers.modflow6.packages.assemble`.

    Returns
    -------
    SolvedState
        Heads, lake and reach stages once they settle, or after the last cycle allowed, in m.
    """
    strategy = sim.model.initial.strategy
    start = HeadRule("top")
    if strategy.first_cycle_from == "steady_state":
        start = steady_start(sim)
    head, stages, change = None, {}, np.inf
    for cycle in range(1, strategy.max_cycles + 1):
        check_stop(sim.call)
        before, stages_before = head, stages
        model = dataclasses.replace(sim.model, initial=start)
        done = solve_start(model, sim.options, sim.call, sim.folder / f"cycle{cycle}")
        head, stages = done.native["heads"][-1], out.final_lake_stages(done)
        settled = cycles_settled(
            before,
            head,
            tol_head_m=strategy.tol_head_m,
            previous_stages=stages_before,
            current_stages=stages,
        )
        if before is not None:
            change = float(np.max(np.abs(head - before)))
        if settled:
            break
        start = SolvedState(head=head, solver="modflow6", lake_stages=stages)
    else:
        warn(
            f"the cyclic start did not settle: the head still moves by {change:.3g} m after "
            f"{cycle} cycles, for a tolerance of {strategy.tol_head_m} m; raise model.initial.cycles.max",
        )
    sim.native["cyclic_spinup"] = {"settled": settled, "cycles": cycle, "max_head_diff_m": change}
    return SolvedState(head, "modflow6", stages, out.final_reach_stages(done))


NEWTON_TERMS = {"vertical_conductance": None, "perched": False, "fixed_cell": False}
"""The terms of the flow that Newton replaces, taken away from the run that finds a start."""


def solve_start(model: Model, options: Options, call: Call, folder: Path) -> Sim:
    """Run a model only to get the head it ends with, with a loose closure.

    It starts far from the answer, so it takes Newton with under-relaxation, whatever the
    options of the run say, and it runs the mf6 program, which writes nothing but the heads.
    A lake with exposed-band runoff needs libmf6, which sets its runoff at each step. The reaches
    store no water here: what a channel holds is gone in hours, long before the heads settle.

    Parameters
    ----------
    model : Model
        Model to run.
    options : Options
        Options of the run, loosened to the closure of `[solver.start]`. From `Sim.options`.
    call : Call
        Bounds and observers of the run. From `Sim.call`.
    folder : Path
        Folder of this run, beside the one of the main run.

    Returns
    -------
    Sim
        Run whose heads are read.
    """
    rivers = tuple(dataclasses.replace(net, storage=False) for net in model.rivers)
    model = dataclasses.replace(model, rivers=rivers)
    closure, iterations = options.start.closure, options.start.iterations
    options = options.model_copy(
        update={
            "outer_dvclose": max(options.outer_dvclose, closure),
            "inner_dvclose": max(options.inner_dvclose, closure),
            "outer_maximum": max(options.outer_maximum, iterations),
            "inner_maximum": max(options.inner_maximum, iterations),
            "newton": True,
            "newton_under_relaxation": True,
            "flow_terms": options.flow_terms.model_copy(update=NEWTON_TERMS),
            "rewet": False,
            "ats": False,
            "linear_acceleration": "bicgstab",
        }
    )
    sim = assemble(model, options, call, folder, folder.name, heads_only=True)
    write(sim)
    if bands := lake_bands(model):
        for _ in run_modflow.library_steps(
            folder,
            sim.native["sim_name"],
            model.column.botm.shape,
            call,
            time_limit(options, call),
            keep=frozenset(),
            bands=bands,
        ):
            pass
    else:
        exe = bin_dir() / binary_name("mf6")
        execute([exe], folder, call, time_limit(options, call), "MODFLOW 6")
    out.read_heads(sim)
    return sim
