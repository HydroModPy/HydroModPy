"""Model-phase adapter verbs used by :class:`Project`.

Split from :mod:`hydromodpy.project.facade` so the facade keeps the
run/lifecycle API only.

Functions here mutate the :class:`Project` instance directly and call the
same ``workflow.steps`` helpers that the full Pipeline uses. They are not a
second execution engine; they only adapt the shared step logic to the
interactive phase verbs (``prepare`` and the per-phase builders).
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hydromodpy.config.workflow_mode import mode_solves
from hydromodpy.core.console import progress
from hydromodpy.core.exceptions import ConfigError, ConfigMissingError
from hydromodpy.core.logging import get_logger
from hydromodpy.core.state.layout import PROJECT_MARKER_FILENAME

if TYPE_CHECKING:
    from hydromodpy.config.hydromodpy_config import HydroModPyConfig
    from hydromodpy.core.state.run_state import SetupContext
    from hydromodpy.data.loading.plan import DataLoadPlan
    from hydromodpy.project.environment import Environment
    from hydromodpy.project.facade import Project

logger = get_logger(__name__)


def _read_config(
    project: Project,
    config: str | Path | HydroModPyConfig,
    *,
    base: Path | None,
    document: Mapping[str, Any] | None,
    source: Path | None,
) -> dict:
    """Set the configuration of *project* from a built object or a TOML file; return its document.

    A TOML file is read through :func:`~hydromodpy.config.loading.load`, relative
    paths against *base* or the project root above the file. A built object is
    copied. Its *document* is the one it was loaded from, which the planner of the
    data reads for the sections the configuration does not hold; without it, the
    document is what the configuration writes as a file. *source* is the file an
    object was read from, when it came from one.
    """
    from hydromodpy.config.hydromodpy_config import ROOT_CONFIG, HydroModPyConfig
    from hydromodpy.config.loading import load, read_document
    from hydromodpy.core.config_kit.base import thawed_copy
    from hydromodpy.core.config_kit.written import written_as_a_file

    if isinstance(config, HydroModPyConfig):
        project._config_path = None if source is None else Path(source).resolve()
        # A frozen copy opens a project of its own: the phases below write in this object.
        project._cfg = thawed_copy(config)
        return copy.deepcopy(dict(document)) if document is not None else written_as_a_file(config)
    project._config_path = Path(config).resolve()
    project._cfg = load(project._config_path, base)
    return read_document(project._config_path, root=ROOT_CONFIG)


def configure(
    project: Project,
    config: str | Path | HydroModPyConfig,
    *,
    solver: str | None,
    headless: bool,
    no_display: bool,
    environment: Environment | None = None,
    base: Path | None = None,
    document: Mapping[str, Any] | None = None,
    source: Path | None = None,
) -> None:
    """Resolve the config, time grid and data plan, then build an empty ctx.

    ``base``, ``document`` and ``source`` are those of :func:`_read_config`.
    ``environment`` is the :class:`~hydromodpy.project.environment.Environment`
    of the call that opened the project. Only its bounds cross here: they ride
    on the workflow context, and the object itself stays on the project state.
    """
    from hydromodpy.catchment.algorithms.river_network_config import river_network_for_the_mesh
    from hydromodpy.core.state.result_dirs import refuse_a_sealed_run_as_project
    from hydromodpy.core.state.run_state import WorkflowContext
    from hydromodpy.model.domain.spatial_support import (
        build_default_spatial_support_provider_registry,
    )
    from hydromodpy.workflow.steps.data import log_data_plan, plan_of_the_data, supports_of

    raw_toml = _read_config(project, config, base=base, document=document, source=source)
    refuse_a_sealed_run_as_project(project._cfg.workspace.project_root)
    _refuse_another_solver(project._cfg, solver)
    project._solver = solver or detect_solver(project)
    _ensure_simulation_block(project)

    project._cfg.geographic = river_network_for_the_mesh(project._cfg)

    project._spatial_support_registry = build_default_spatial_support_provider_registry()
    project._requested_support_ids, project._requested_domain_supports = supports_of(project._cfg)

    data_plan = plan_of_the_data(
        project._cfg,
        requested_support_ids=project._requested_support_ids,
        requested_domain_supports=project._requested_domain_supports,
        raw_toml=raw_toml,
    )
    log_data_plan(data_plan)
    project._cfg.data = project._cfg.data.with_resolved_types(data_plan.types)

    project._ctx = WorkflowContext(
        cfg=project._cfg,
        config_path=project._config_path
        or Path(project._cfg.workspace.project_root) / PROJECT_MARKER_FILENAME,
        raw_toml=raw_toml,
        bounds=environment.bounds if environment is not None else None,
    )
    project._data_plan = data_plan
    project._ctx.data_plan = data_plan
    put_time_grids(project._ctx.setup, project._cfg)
    project._time_grid = project._ctx.setup.time_grid

    project._environment = environment
    project._headless = headless
    project._no_display = no_display

    project._store = None
    project._project_name = None
    project._run_counter = 0
    project._active_runs = {}
    project._phase = "uninitialized"
    project._data_loaded = set()
    project._run_history = []
    source = project._config_path.name if project._config_path else "<in-memory config>"
    logger.info("Project configured: %s", source)


def config_of_the_run(
    project: Project, changes: Mapping[str, Any]
) -> tuple[HydroModPyConfig, DataLoadPlan]:
    """Return the configuration of *project* with the *changes* of a run, and its data plan.

    The plan is made again from the changed configuration, so ``data.types`` and the
    sections that infer a data family are read with the changes of the run. The changes
    are applied on the types the project declares, without the inferred ones. A run
    whose changes leave the data alone keeps the ``data`` section of the project itself.
    The river network is switched on when the changed mesh needs it.
    """
    from hydromodpy.catchment.algorithms.river_network_config import river_network_for_the_mesh
    from hydromodpy.workflow.steps.data import plan_of_the_data, supports_of

    cfg, planned = project._cfg, project._data_plan
    if not changes:
        return cfg, planned
    declared = cfg.data.model_copy(update={"types": list(planned.explicit_types)})
    cfg_run = cfg.model_copy(update={"data": declared}).with_changes(changes)
    support_ids, supports = supports_of(cfg_run)
    plan = plan_of_the_data(
        cfg_run,
        requested_support_ids=support_ids,
        requested_domain_supports=supports,
        raw_toml=None,
    )
    if cfg_run.data is declared and plan.types == planned.types:
        data = cfg.data
    else:
        data = cfg_run.data.with_resolved_types(plan.types)
    geographic = river_network_for_the_mesh(cfg_run)
    return cfg_run.model_copy(update={"data": data, "geographic": geographic}), plan


def put_time_grids(setup: SetupContext, cfg: HydroModPyConfig) -> None:
    """Put the whole time grid of ``cfg``, the grid its run solves and its chain window on ``setup``."""
    from hydromodpy.core.time.window import require_flow_simulation_time_grid
    from hydromodpy.project.windows import cut_grid

    setup.whole_time_grid = require_flow_simulation_time_grid(cfg)
    setup.time_grid, setup.chain_window = cut_grid(
        setup.whole_time_grid, getattr(cfg.simulation, "time", None)
    )


def setup_workspace(project: Project) -> None:
    """Bootstrap shared runtime state for a Project session.

    Idempotent: calling twice resets workspace, geographic, domain, and process
    objects. Opens the index for reading as a side effect, when one exists.
    """
    from hydromodpy.workflow.steps.setup import step_setup, step_spatial_supports

    step_setup(
        project._ctx,
        requested_spatial_support_ids=project._requested_support_ids,
        requested_domain_supports=project._requested_domain_supports,
    )
    step_spatial_supports(
        project._ctx,
        phase="setup",
        requested_domain_supports=project._requested_domain_supports,
        registry=project._spatial_support_registry,
    )
    project._phase = "setup_workspace"
    open_catalog(project)


MODEL_PHASE_BY_STEP = {
    "build_geographic": "geographic",
    "load_data": "data",
    "build_mesh": "mesh",
}


def _invalidate_data_and_mesh(project: Project) -> None:
    """A rebuilt geographic invalidates the data and the mesh drawn on it."""
    project._data_loaded.clear()
    project._ctx.loaded_data.loaded_plan_types = None
    project._ctx.setup.cell_mesh = None
    project._ctx.setup.mesh_summary = None


def adopt_pipeline_phase(project: Project, executed_steps: Sequence[str]) -> None:
    """Record on the Project what a Pipeline just built on the shared context.

    A run bounded before ``setup_process`` executes the model-phase steps
    itself instead of going through the facade verbs, on the very ``ctx`` the
    Project holds. Without this, the phase marker still reads
    ``"uninitialized"`` and the next call rebuilds from scratch what is
    already there. The invalidations mirror :func:`build_geographic` and
    :func:`load_data`, which are the verbs these steps stand in for.
    """
    phase = None
    for name in executed_steps:
        phase = MODEL_PHASE_BY_STEP.get(name, phase)
    if phase is None:
        return
    if phase == "geographic":
        # A rebuilt geographic invalidates the data and the mesh drawn on it.
        _invalidate_data_and_mesh(project)
    else:
        project._data_loaded = set(getattr(project._ctx.data_plan, "types", ()) or ())
    project._phase = phase


def build_geographic(project: Project, *, reuse_dem: bool = False) -> None:
    """Expose the geographic/domain runtime as ready for later phases.

    Runs ``setup_workspace`` first when it has not happened yet. The heavy
    geographic/domain construction currently happens there because flow/data
    binders need those objects early. This verb records the public Project phase
    and invalidates downstream data/mesh state.
    """
    if project._phase == "uninitialized":
        with progress.phase("build_geographic"):
            setup_workspace(project)
    project._phase = "geographic"
    _invalidate_data_and_mesh(project)


def load_data(project: Project, *, types: list[str] | None = None) -> None:
    """Load the external forcings declared in [data]."""
    from hydromodpy.workflow.steps.data import step_data_loading
    from hydromodpy.workflow.steps.setup import step_spatial_supports

    if project._phase == "uninitialized":
        build_geographic(project)
    with progress.phase("load_data"):
        # A run that prepares builds no model, so its forcings stay on the data.
        step_data_loading(project._ctx, binds_forcings=mode_solves(project._ctx.cfg.workflow.mode))
        step_spatial_supports(
            project._ctx,
            phase="data",
            requested_domain_supports=project._requested_domain_supports,
            registry=project._spatial_support_registry,
        )
    if types is None:
        project._data_loaded = set(getattr(project._ctx.data_plan, "types", ()))
    else:
        project._data_loaded.update(types)
    project._phase = "data"


def reload_data(project: Project, *, types: list[str]) -> None:
    """Reload a subset of data variables without touching the others."""
    load_data(project, types=list(types))


def rebuild_geographic(project: Project, *, reuse_dem: bool = False) -> None:
    """Rerun the geographic pipeline and invalidate the mesh."""
    # Drop the setup products so the pipeline re-runs the geographic step
    # instead of reusing the in-memory context.
    setup = project._ctx.setup
    setup.geographic = None
    setup.geographic_features = None
    setup.domain_geographic = None
    setup.domain = None
    build_geographic(project, reuse_dem=reuse_dem)


def build_mesh(project: Project, **overrides: object) -> None:
    """Build the cell mesh from the current geographic context.

    ``overrides`` patch ``cfg.mesh`` before the mesh step runs.
    """
    from hydromodpy.mesh.mesh_config import MeshConfig
    from hydromodpy.workflow.steps.mesh import step_mesh

    if project._phase == "uninitialized":
        load_data(project)
    if overrides:
        current = (
            {} if project._cfg.mesh is None else project._cfg.mesh.model_dump(exclude_unset=True)
        )
        project._cfg.mesh = MeshConfig.model_validate({**current, **overrides})
    with progress.phase("build_mesh"):
        step_mesh(project._ctx)
    project._phase = "mesh"


def open_catalog(project: Project) -> None:
    """Open the index of the project for reading (idempotent).

    A project reads its index; it never writes it. Without an index yet
    (a project that has not been indexed since its first run) the store
    stays ``None`` and the read-only views answer empty.
    """
    from hydromodpy.core.state.layout import catalog_path_for
    from hydromodpy.results.catalog.facade import Catalog

    if project._store is not None:
        return
    ws = project._ctx.setup.workspace
    if ws is None:
        return
    project._project_name = ws.project_root.name
    if not catalog_path_for(Path(ws.project_root)).is_file():
        return
    from hydromodpy.project.facade import read_sealed_config
    from hydromodpy.project.show import render

    project._store = Catalog(Path(ws.project_root), read_config=read_sealed_config, render=render)


def _refuse_another_solver(cfg: HydroModPyConfig, solver: str | None) -> None:
    """Refuse a ``solver=`` the plan of the configuration would not run.

    The plan is read from the configuration, and so is the replay of the run: a
    solver chosen beside it would not be what the run seals.
    """
    declared = [
        name
        for process in cfg.simulation.process or ()
        if process.kind == "flow"
        for name in process.solvers
    ]
    if solver and declared and solver not in declared:
        raise ConfigError(
            f"solver={solver!r} is not in [[simulation.process]], which runs "
            f"{', '.join(declared)}. Write the solver in the file, or leave solver= out."
        )


def detect_solver(project: Project) -> str:
    """Resolve the flow solver from the declared process list or solver block."""
    sim = project._cfg.simulation
    if sim.process:
        for proc in sim.process:
            if proc.kind == "flow" and proc.solvers:
                return proc.solvers[0]
        if all(proc.kind == "mesh" for proc in sim.process):
            return "mesh"
    solver_cfg = getattr(project._cfg, "solver", None)
    engine = getattr(solver_cfg, "backend_name", None) if solver_cfg else None
    if engine:
        return str(engine)
    raise ConfigMissingError(
        "No flow solver declared. Add a [[simulation.process]] entry with "
        "type='flow' or set solver.backend."
    )


def _ensure_simulation_block(project: Project) -> None:
    """Synthesize [simulation] from [data.recharge] when it is absent.

    A draft may lack both, since the lab asks for [simulation] before the step that reads it.
    A run of ``[workflow] mode = "prepare"`` solves nothing, so it gets no process.
    """
    if project._cfg.simulation.has_processes() or not mode_solves(project._cfg.workflow.mode):
        return

    from hydromodpy.solver.base.simulation_config import (
        FlowProcessConfig,
        SimulationConfig,
        SimulationTimeConfig,
    )
    from hydromodpy.workflow.steps.planning import DEFAULT_FLOW_PROCESS_ID

    recharge_cfg = getattr(project._cfg.data, "recharge", None)
    start = getattr(recharge_cfg, "date_start", None) if recharge_cfg else None
    end = getattr(recharge_cfg, "date_end", None) if recharge_cfg else None
    if start is None or end is None:
        if project._cfg.read_as_draft:
            return
        raise ConfigMissingError(
            "Simulation requires [simulation.time] or [data.recharge] with "
            "date_start/date_end to define the simulation window."
        )

    default_name = (
        re.sub(r"^run_", "", project._config_path.stem)
        if project._config_path is not None
        else "simulation"
    )
    project._cfg.simulation = SimulationConfig(
        name=default_name,
        time=SimulationTimeConfig(
            start_datetime=start,
            end_datetime=end,
        ),
        process=[
            FlowProcessConfig(
                id=DEFAULT_FLOW_PROCESS_ID,
                solvers=[project._solver],
            )
        ],
    )
