"""The MODFLOW 6 groundwater flow solver, as `solve` calls it.

`build` turns the Model into the input files (`packages.py`) and computes the start state when
the run asks for one (`initial_state.py`). `run` plays the program (`run_modflow.py`) and averages
the flows of its steps over each stress period (`results.py`). `read` puts the results in the
store.
`rerun` plays the same run with a few numbers changed (`rerun.py`), for a calibration.

The equation, the packages and the options are at the head of `packages.py`. What `sim.native`
holds is in the docstring of `packages.assemble`.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing

from hydromodpy.call import Call
from hydromodpy.errors import SolverError
from hydromodpy.model import Model
from hydromodpy.model.boundaries import traits_read
from hydromodpy.model.column import layered_column
from hydromodpy.model.descent import catchment_cells
from hydromodpy.platform import bin_dir, binary_name
from hydromodpy.solvers import Sim, StepView, time_limit, work_folder
from hydromodpy.solvers.forcing import FORCING_NAMES
from hydromodpy.solvers.modflow6 import rerun as rerun_file
from hydromodpy.solvers.modflow6 import results as out
from hydromodpy.solvers.modflow6 import run_modflow
from hydromodpy.solvers.modflow6.initial_state import set_start_state
from hydromodpy.solvers.modflow6.options import Options
from hydromodpy.solvers.modflow6.packages import BOUNDARY_PACKAGES, assemble, may_cycle, write
from hydromodpy.store import mask_sentinels
from hydromodpy.time import lengths

KIND = "flow"
REQUIRES = ()
SUPPORTS = frozenset(
    {
        "lake",
        "sfr",
        "skip_depressions",
        "drain_band_depth",
        "drain_bed_thickness",
        "drain_floor",
        "drain_cells",
        "head_rule",
        "start_level",
        "steady_start",
        "cyclic_start",
        "prior_state",
        "recharge",
        "wells",
        "etp",
        "flow_barriers",
        "cutoff_wall",
        "soil",
        "k_tensor",
        "properties",
        "layers",
        "pass_through",
    }
) | traits_read(BOUNDARY_PACKAGES)
MESHES = frozenset({"regular", "triangle", "voronoi"})
COLUMN = layered_column
MODEL_NAME = "model"
"""Name of the flow model in the files of MODFLOW 6, 16 letters at most."""
MUTABLE = rerun_file.MUTABLE
"""The fields of the Model `rerun` may change, see `rerun.py`."""
WRITES = (
    "head",
    "water_table_altitude",
    "connection_flow",
    "connection_cells",
    "budget_recharge",
    "budget_evapotranspiration",
    "budget_drain_to_mover",
    "budget_well",
    "budget_lake",
    "budget_stream",
    *(kind.budget for kind in BOUNDARY_PACKAGES),
    "constant_head_stream",
    "budget_storage_elastic",
    "budget_storage_yield",
    "hydraulic_conductivity",
    "hydraulic_conductivity_k22",
    "hydraulic_conductivity_k33",
    "specific_yield",
    "specific_storage",
    "budgets",
    "mass_balance",
    "checks",
    "timeseries",
    "stream_reaches",
)

BINARIES = ("mf6", "libmf6")
FORCINGS = FORCING_NAMES
"""What a function may change at each step of a run, see `solvers/forcing.py`."""
BOUNDARY_TYPES = BOUNDARY_PACKAGES
"""The boundaries this solver reads: the ones that have a writer."""


def build(model: Model, options: Options, call: Call, upstream=()) -> Sim:
    """Write the simulation of a Model, after the runs its start state needs.

    Parameters
    ----------
    model : Model
        Model of the run.
    options : Options
        Options of the solver, from `[solver]`.
    call : Call
        Bounds and observers of the run.
    upstream : tuple, optional
        Not read, a flow follows no other solve.

    Returns
    -------
    Sim
        Run with its input files written in its folder.
    """
    with work_folder(call, MODEL_NAME) as folder:
        sim = assemble(model, options, call, folder, MODEL_NAME)
        set_start_state(sim)
        write(sim)
    return sim


def run(sim: Sim, on_step=None, keep: frozenset[str] | None = None, forcing=None) -> Sim:
    """Run MODFLOW 6 and average its flows, period by period.

    `keep` names the flows to read, so a calibration trial pays only for what it scores; the
    heads are always there. `on_step` sees the head of each time step as it ends with
    libmf6, and the saved heads after the run with the mf6 program. `forcing` is a function
    that sets the forcings of each step from the state of the previous one
    (`solvers/forcing.py`); what it set is recorded in `applied_forcing.npz` of the work
    folder and `sim.applied_forcing` gives its path. The runs that find a steady or a cyclic
    start state are played without the function.

    Parameters
    ----------
    sim : Sim
        Built run, with its flopy simulation in `native`.
    on_step : Callable[[StepView], object] | None, optional
        Function that sees the head of each time step, or with the mf6 program the saved heads after
        the run.
    keep : frozenset[str] | None, optional
        Names of the flows to read, None for all, the heads are always read.
    forcing : Callable | None, optional
        Function that sets the forcings of each step, see `solvers/forcing.py`.

    Returns
    -------
    Sim
        Same Sim with the mean flows of each period in `native`.
    """
    native, options, folder = sim.native, sim.options, sim.folder
    if not native["written"]:
        write(sim)
    sim.applied_forcing = None  # the record of an earlier run is not the water of this one
    session = run_modflow.open_forcing(sim, forcing, folder) if forcing is not None else None
    if options.runner == "api":
        played = run_modflow.steps(
            sim, folder, keep, with_head=on_step is not None, session=session
        )
    else:
        exe = bin_dir() / binary_name("mf6")
        played = run_modflow.binary_steps(
            folder,
            native["name"],
            exe,
            sim.model.column.botm.shape,
            sim.call,
            time_limit(sim.options, sim.call),
            keep=keep,
            with_head=on_step is not None,
        )
    try:
        with closing(played):
            native["means"] = out.average_periods(
                played if on_step is None else shown(played, on_step),
                folder,
                grb=folder / f"{native['sim_name']}.disv.grb",
                catchment=catchment_cells(sim.model.descent),
                every_step=options.every_step,
            )
        refuse_a_short_run(sim)
        out.read_heads(sim)
        if options.profile:
            run_modflow.add_profile(sim.call.clock, run_modflow.profile_tree(folder / "mfsim.lst"))
    except SolverError as error:
        if error.code != "E401" or not may_cycle(sim.model, options):
            raise
        raise SolverError(
            f"{error.message}. The full gradient (XT3D) with Newton may turn without end on "
            'triangles: write [mesh] engine = "voronoi", which does not need it, or [solver] '
            "xt3d = false, which is less exact",
            code="E401",
        ) from error
    finally:
        if session is not None:
            session.close()
            sim.applied_forcing = session.recorder.path
    return sim


read = out.write
"""Put the results in the store. The files of MODFLOW 6 are read in `results.py`."""
observe = out.observe
locate = out.locate
top_active_layer = out.top_active_layer
rerun = rerun_file.rerun
"""Play a run again with a few numbers changed, see `rerun.py`."""


def shown(steps: Iterator[out.Step], on_step) -> Iterator[out.Step]:
    """The same steps, each one shown to `on_step` when its head is there.

    Parameters
    ----------
    steps : Iterator[out.Step]
        Time steps of the run, as MODFLOW 6 plays them. Set in `solvers.modflow6.flow.run`.
    on_step : Callable[[StepView], object]
        Function that sees each step with a head.

    Yields
    ------
    out.Step
        The same steps, unchanged.
    """
    for number, step in enumerate(steps):
        if step.head is not None:
            head = mask_sentinels(step.head)  # a dry cell reads NaN, as in the store
            head.setflags(write=False)
            on_step(
                StepView(
                    time=step.time,
                    dt=step.dt,
                    iteration=number,
                    head=head,
                    residual=None,
                    native=None,
                )
            )
        yield step


def refuse_a_short_run(sim: Sim) -> None:
    """Refuse a run whose last step ends before the last period.

    The mf6 program marks the end of the simulation when it starts the last step. If the
    adaptive time step then cuts this step, the program stops after the first piece and says
    that all went well. The loop on libmf6 goes to the end.

    Parameters
    ----------
    sim : Sim
        Solved run.

    Raises
    ------
    SolverError
        When the last step ends before the last period (E401).
    """
    reached, asked = sim.native["means"].step_ends[-1], lengths(sim.model.time).sum()
    if reached < asked * (1.0 - out.SAME_TIME):
        raise SolverError(
            f"MODFLOW 6 stopped at {reached:g} s of {asked:g} s, because it cut a step of the "
            'last period; use runner = "api"',
            code="E401",
        )
