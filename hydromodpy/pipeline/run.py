"""The steps of a run, as plain functions: site, mesh, data, Model, solve, record.

`run(config, root)` does the whole chain on a ProjectConfig. Each step is a function a
script may call alone, with the section it reads.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd
from pydantic import BaseModel, ValidationError

from hydromodpy.call import Call
from hydromodpy.data import recharge
from hydromodpy.errors import ConfigError
from hydromodpy.grid import Grid
from hydromodpy.mesh.layout import cell_family_rows, face_family_rows
from hydromodpy.model import DrainRule, Model, build
from hydromodpy.model.column import ConstantThickness, modflow_column
from hydromodpy.model.properties import KINDS
from hydromodpy.pipeline.mesh import mesh_of
from hydromodpy.pipeline.site import site_of
from hydromodpy.runs.record import (
    RunFolder,
    fail,
    keep_solver,
    open_run,
    seal,
    write_layers,
    write_mesh,
)
from hydromodpy.runs.zarr_store import FolderStore
from hydromodpy.solvers import SOLVERS, Sim, read, solve
from hydromodpy.terrain.delineate import geographic_tables
from hydromodpy.terrain.dem import Site
from hydromodpy.terrain.streams import network_table, table_name
from hydromodpy.time import TimeAxis, axis_of
from hydromodpy.units import SI_SPELLING

CATCHMENT = "catchment"
"""Zone of the parameters declared for the whole catchment."""


@dataclass(frozen=True)
class Result:
    """What a run leaves: its folder, the Model it solved and the solver state."""

    folder: Path
    sim_id: str
    model: Model
    sim: Sim


def time_of(config) -> TimeAxis:
    """The period axis of the run."""
    flow = config.flow
    try:
        return axis_of(
            config.simulation.time,
            steady=flow.flow_regime == "steady",
            first_period_steady=flow.first_period_steady,
        )
    except ValueError as error:
        raise ConfigError(f"[simulation.time] {error}", code="E101") from None


def recharge_record(config, call: Call, time: TimeAxis) -> recharge.Record | None:
    """The recharge record of [data.recharge]. An undated run reads one sample at its start."""
    if not config.flow.sinks_sources.recharge.enabled or config.data.recharge is None:
        return None
    t = config.simulation.time
    start, end = (t.start_datetime, t.end_datetime) if t is not None else (time.start, time.start)
    return recharge.load(
        config.data.recharge, call, start, end, config.flow.sinks_sources.recharge.units
    )


def solver_of(config) -> tuple[str, BaseModel]:
    """The name of the flow solver and its options, the model name filled from [simulation]."""
    process = config.simulation.process[0]
    name = config.solver.backend or process.solvers[0]
    if name not in SOLVERS:
        raise ConfigError(f"no solver named {name!r}, pick one of {sorted(SOLVERS)}", code="E101")
    options = getattr(config.solver, name, None)
    if options is None:
        try:
            options = SOLVERS[name].Options.model_validate({})
        except ValidationError:
            raise ConfigError(
                f"the section [solver.{name}] is missing, write it in the project file",
                code="E102",
            ) from None
    if "name" in type(options).model_fields and "name" not in options.model_fields_set:
        options = options.model_copy(update={"name": config.simulation.name})
    return name, options


def model_of(config, call: Call, site: Site, grid: Grid, solver: str) -> Model:
    """The Model of the run, on the column rule of the solver."""
    time = time_of(config)
    s = config.solver
    rule = DrainRule(s.drain_bed_thickness_m, s.drain_conductance_floor_m2_s, s.drain_band_depth_m)
    column = SOLVERS[solver].COLUMN or modflow_column
    return build(
        config.flow,
        config.domain,
        time,
        grid,
        site,
        column,
        recharge_record(config, call, time),
        rule,
    )


def parameters(model: Model, config) -> pd.DataFrame:
    """The declared parameters of the run, one row each, in SI."""
    rows = [(name, value, SI_SPELLING[KINDS[name]]) for name, (value, _) in model.params.items()]
    if isinstance(config.domain.depth_model, ConstantThickness):
        rows.append(
            ("thickness", float(config.domain.depth_model.thickness), SI_SPELLING["length"])
        )
    frame = pd.DataFrame(rows, columns=["param_name", "value", "unit"])
    return frame.assign(
        zone_id=CATCHMENT,
        parameterization="homogeneous",
        valid_from=pd.Timestamp(datetime.now(UTC)),
        origin="declared",
        calibrated=False,
    )


def record(run: RunFolder, config, model: Model, sim: Sim, solver: str) -> Sim:
    """Write the results of a solved run into its folder. Return the Sim on its kept files."""
    process = config.simulation.process[0]
    results = config.simulation.results
    store = FolderStore(
        run.path,
        run.sim_id,
        n_cells=model.grid.n_cells,
        n_layers=int(np.asarray(model.column.botm).shape[0]),
        precision=results.persistence.field_precision,
        footer={"name": run.name, "solver": solver},
        defaults={"metrics": {"station_id": f"{process.id}::{solver}"}},
    )
    read(sim, store)
    store.write_table("parameters", parameters(model, config))
    if model.grid.faces is not None:
        store.write_table("mesh_face_families", face_family_rows(model.grid))
    if model.grid.chains:
        store.write_table("mesh_cell_families", cell_family_rows(model.grid))
    kept = keep_solver(run, sim.folder, keep=results.keep_solver_files)
    return dataclasses.replace(sim, folder=kept)


def run(
    config, root: Path | str, call: Call | None = None, config_text: str | None = None, on_step=None
) -> Result:
    """Run a project: build the site, the mesh and the Model, solve, write the run folder."""
    call = call or Call.local(root)
    solver, options = solver_of(config)
    site = site_of(config.geographic, config.data, call)
    grid = mesh_of(config.mesh, config.geographic, site, call)
    model = model_of(config, call, site, grid, solver)
    folder = open_run(call.root, config.simulation.name, config_text)
    work = None
    try:
        write_mesh(folder, grid)
        layers = geographic_tables(site, config.geographic.terrain_engine)
        generated = network_table(site)
        if generated is not None:
            layers[table_name("generated")] = generated
        write_layers(folder, layers)
        built = solve(model, solver, options, call, build_only=True)
        work = built.folder
        with call.clock.span("solve"):
            sim = SOLVERS[solver].run(built, on_step)
        sim = record(folder, config, model, sim, solver)
        work = None
        seal(folder)
    except BaseException as error:
        # a failed run keeps the files of its solver, the listing says why it failed
        keep_solver(folder, work, keep=True)
        fail(folder, error)
        raise
    return Result(folder=folder.path, sim_id=folder.sim_id, model=model, sim=sim)


def run_file(
    path: Path | str, overlays: tuple = (), sets: tuple[str, ...] = (), call: Call | None = None
) -> Result:
    """Run a project file: its folder is the project root."""
    from hydromodpy.config.load import load

    path = Path(path).resolve()
    config = load(path, overlays, sets)
    return run(config, path.parent, call=call, config_text=path.read_text(encoding="utf-8"))
