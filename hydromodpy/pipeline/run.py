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
from hydromodpy.data.source import Loaded
from hydromodpy.errors import ConfigError
from hydromodpy.grid import Grid
from hydromodpy.mesh.layout import cell_family_rows, face_family_rows
from hydromodpy.model import DrainRule, Model, build
from hydromodpy.model.column import ConstantThickness, modflow_column
from hydromodpy.model.initial import restart_heads
from hydromodpy.model.properties import KINDS
from hydromodpy.pipeline.data import DataStep, data_of
from hydromodpy.pipeline.fields import write_fields
from hydromodpy.pipeline.mesh import mesh_of, structures_of
from hydromodpy.pipeline.site import site_of
from hydromodpy.pipeline.spinup import prior_state_of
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
from hydromodpy.solvers import Sim, known_solvers, module_of, read, solve
from hydromodpy.terrain.delineate import geographic_tables
from hydromodpy.terrain.dem import Raster, Site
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


def _on_dem_grid(raster: Raster, site: Site) -> np.ndarray:
    """The values of `raster` on the DEM grid of `site`, NaN where it has no data.

    The v2 rule (`Surface.reprojected_onto`, catchment/surface.py of the v2): a raster
    already on the grid is copied as it is, another one is warped, by `average` when it is
    finer than the DEM in the same CRS, else `bilinear`.
    """
    from rasterio.enums import Resampling
    from rasterio.transform import from_bounds
    from rasterio.warp import reproject

    values = np.asarray(raster.values, dtype=float)
    if raster.nodata is not None:
        values = np.where(values == float(raster.nodata), np.nan, values)
    nrows, ncols = values.shape
    a, _, c, _, e, f = raster.transform
    src_bounds = (float(c), float(f + e * nrows), float(c + a * ncols), float(f))
    drows, dcols = site.dem.shape
    dst_bounds = site.bounds  # (xmin, ymin, xmax, ymax)
    same_crs = str(raster.crs).strip().lower() == str(site.crs).strip().lower()
    if (
        (nrows, ncols) == (drows, dcols)
        and same_crs
        and all(abs(src_bounds[i] - dst_bounds[i]) <= 1e-9 for i in range(4))
    ):
        return values
    finer = same_crs and (
        (src_bounds[2] - src_bounds[0]) * (src_bounds[3] - src_bounds[1]) / (nrows * ncols)
        < (dst_bounds[2] - dst_bounds[0]) * (dst_bounds[3] - dst_bounds[1]) / (drows * dcols)
    )
    out = np.full((drows, dcols), np.nan, dtype=float)
    reproject(
        source=values,
        destination=out,
        src_transform=from_bounds(*src_bounds, ncols, nrows),
        src_crs=raster.crs,
        dst_transform=from_bounds(*dst_bounds, dcols, drows),
        dst_crs=site.crs,
        src_nodata=np.nan,
        dst_nodata=np.nan,
        resampling=Resampling.average if finer else Resampling.bilinear,
    )
    return out


def _domain_surfaces(
    config, loaded: dict[str, Loaded], site: Site
) -> tuple[np.ndarray | None, dict[str, np.ndarray] | None]:
    """The substratum and layer base rasters the data step loaded, on the DEM grid of the site.

    The substratum is passed only when the depth model reads one, as the v2
    `read_substratum_source` (model/domain/build.py) does. Each layer base keeps the
    `name` its `[[data.layer_base.sources]]` entry declared.
    """
    substratum = None
    if config.domain.depth_model.kind in ("raster_substratum", "raster_thickness"):
        item = loaded.get("substratum")
        if item is not None and item.rasters:
            substratum = _on_dem_grid(item.rasters[0], site)
    bases = None
    item = loaded.get("layer_base")
    if item is not None and item.rasters:
        bases = {}
        for raster in item.rasters:
            name = getattr(raster, "name", None)
            if not name:
                raise ConfigError(
                    "[data.layer_base] loaded a raster with no name: give each "
                    "[[data.layer_base.sources]] entry its name",
                    code="E101",
                )
            bases[name] = _on_dem_grid(raster, site)
    return substratum, bases


def solver_of(config) -> tuple[str, BaseModel]:
    """The name of the flow solver and its options, the model name filled from [simulation]."""
    process = config.simulation.process[0]
    name = config.solver.backend or process.solvers[0]
    if name not in known_solvers():
        raise ConfigError(
            f"no solver named {name!r}, pick one of {sorted(known_solvers())}", code="E101"
        )
    options = getattr(config.solver, name, None)
    if options is None:
        try:
            options = module_of(name).Options.model_validate({})
        except ValidationError:
            raise ConfigError(
                f"the section [solver.{name}] is missing, write it in the project file",
                code="E102",
            ) from None
    if "name" in type(options).model_fields and "name" not in options.model_fields_set:
        options = options.model_copy(update={"name": config.simulation.name})
    return name, options


def model_of(
    config, call: Call, site: Site, grid: Grid, solver: str, options: BaseModel, step: DataStep
) -> Model:
    """The Model of the run, on the column rule of the solver and the data the run loaded."""
    s = config.solver
    rule = DrainRule(
        s.drain_bed_thickness_m, s.drain_conductance_floor_m2_s, s.drain_band_depth_m, s.sink_fill
    )
    column = module_of(solver).COLUMN or modflow_column
    # Only the solvers that write a vertical conductivity carry the ratio K / K33.
    process = getattr(options, "process_specific", None)
    # The data step loaded everything once, for a dated run and an undated one alike.
    loaded = dict(step.loaded)
    substratum, layer_bases = _domain_surfaces(config, loaded, site)
    prior = None
    if config.flow.restart_from is not None:
        prior = prior_state_of(
            config.flow.restart_from,
            Path(call.root),
            [lid for lid, o in config.flow.sinks_sources.lakes.items() if o.enabled],
        )
    model = build(
        config.flow,
        config.domain,
        time_of(config),
        grid,
        site,
        column,
        drain_rule=rule,
        vka=process.vka if process is not None else 1.0,
        loaded=loaded,
        folder=call.root,
        prior=prior,
        domain_extent=config.geographic.domain_extent,
        coverage_policy=(
            config.simulation.time.coverage_policy if config.simulation.time is not None else "fail"
        ),
        substratum=substratum,
        layer_bases=layer_bases,
    )
    if prior is not None:
        # a prior head that does not fit the cells of this run is refused here, with the v2 wording
        restart_heads(
            prior.head,
            top=np.asarray(model.column.top, dtype=float),
            shape=np.asarray(model.column.botm).shape,
        )
    return model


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


def record(run: RunFolder, config, site: Site, model: Model, sim: Sim, solver: str) -> Sim:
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
    # The generic writer runs first, so a solver that rewrites a field from its own files
    # (the NWT DIS carries E15.6 values) has the last word on it.
    write_fields(store, site, model.grid, model)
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
    step = data_of(config, site, call)
    structures = structures_of(
        config.mesh, config.flow, config.domain, step.loaded, site, Path(call.root)
    )
    grid = mesh_of(config.mesh, config.geographic, site, call, structures)
    model = model_of(config, call, site, grid, solver, options, step)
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
            sim = module_of(solver).run(built, on_step)
        sim = record(folder, config, site, model, sim, solver)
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
