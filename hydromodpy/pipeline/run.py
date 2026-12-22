"""The steps of a run, as plain functions, in the order a simulation runs them.

`run(config, root)` does the whole chain on a ProjectConfig. Each step is a function a
script may call alone, with the section it reads. The steps, and what each one leaves
behind (all SI inside: metres, seconds, m/s, m3/s):

1. `site_of` builds the site from `[geographic]` and `[data.dem]`: the terrain engine
   conditions the DEM and delineates the domain, the river network is traced on it;
   its products are kept in `.hmp/terrain/` of the project.
2. `data_of` loads the variables of `[data]`, once, in the cache of the data root.
3. `ground_of` applies the DEM corrections of `[geographic.crossings]` and
   `[geographic.bed_regularization]`; `write_reports` writes what they did as
   `dem_ground_crossings.json` and `dem_ground_bed.json` in the run folder.
4. `structures_of` gathers the lines the mesh follows, `mesh_of` builds the grid;
   `write_mesh` writes it as `mesh/mesh.npz` in the run folder.
5. `model_of` builds the Model on that grid and the loaded data;
   `write_recharge_reports` writes the soil budget, the recharge estimates and the volume
   closure as JSON documents in the run folder.
6. `solve` writes the solver files in a work folder of `.hmp/work/` and `play` runs them;
   `record` writes the results as `fields.zarr`, `tables.parquet/` and `final_state/`.
7. `carry` runs the transports of `[[simulation.process]]` one after the other on the
   solved flow, and adds their concentration or their particles to the same store.
8. `keep_solver` keeps the work folders under `solver/` or drops them, then `seal` writes
   `manifest.json` and closes `outcome.json`.
"""

from __future__ import annotations

import dataclasses
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from types import ModuleType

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
from hydromodpy.model.properties import CATCHMENT, KINDS
from hydromodpy.pipeline.data import DataStep, NamedRaster, data_of
from hydromodpy.pipeline.estimates import write_recharge_reports
from hydromodpy.pipeline.fields import write_fields
from hydromodpy.pipeline.ground import Ground, ground_of, write_reports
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
from hydromodpy.solvers import Sim, known_solvers, module_of, play, read, solve
from hydromodpy.solvers.forcing import APPLIED_FORCING
from hydromodpy.solvers.rules import flow_solver, transports_of
from hydromodpy.terrain.delineate import geographic_tables
from hydromodpy.terrain.dem import Raster, Site, window_of
from hydromodpy.terrain.site import GeographicOptions
from hydromodpy.terrain.streams import network_table, table_name
from hydromodpy.time import TimeAxis, axis_of
from hydromodpy.units import SI_SPELLING

SAME_BOUNDS_M = 1e-9
"""Two rasters of the same shape and CRS are on one grid when their edges agree within this."""


@dataclass(frozen=True)
class Result:
    """What a run leaves: its folder, the Model it solved, the flow and the transports."""

    folder: Path
    sim_id: str
    model: Model
    sim: Sim
    transports: tuple[Sim, ...] = ()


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

    A raster already on the DEM grid is used as it is. A finer raster in the same CRS is
    averaged onto the DEM cells, because each DEM cell covers several source pixels; any
    other raster is warped bilinearly.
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
        and all(abs(src_bounds[i] - dst_bounds[i]) <= SAME_BOUNDS_M for i in range(4))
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

    The substratum is passed only when the depth model reads one (`raster_substratum` or
    `raster_thickness`). Each layer base keeps the `name` its `[[data.layer_base.sources]]`
    entry declared, so the column can tell the layers apart.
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
            name = raster.name if isinstance(raster, NamedRaster) else None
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
    name = flow_solver(config.simulation, config.solver)
    if name not in known_solvers():
        raise ConfigError(
            f"no solver named {name!r}, pick one of {sorted(known_solvers())}", code="E101"
        )
    # the [solver] section holds one optional subsection per solver, named after it
    options = getattr(config.solver, name)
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
    # a transport may read a file of the flow that the flow does not write by default
    known = known_solvers("transport")
    for _, transport in transports_of(config.simulation):
        if hasattr(known[transport], "flow_options"):
            options = known[transport].flow_options(options)
    return name, options


def transport_solvers(config) -> list[tuple[str, ModuleType, BaseModel]]:
    """The transports of the run in their order: name, solver module and options."""
    known = known_solvers("transport")
    # the [transport] section holds one optional subsection per transport, named after it
    return [
        (name, known[name], getattr(config.transport, name) or known[name].Options())
        for _, name in transports_of(config.simulation)
    ]


def _vka_of(options: BaseModel) -> float:
    """The vertical anisotropy ratio K33/K of the solver options, 1 when they carry none.

    Only a solver that writes a vertical conductivity has a `process_specific` section to
    read the ratio from.
    """
    if "process_specific" in type(options).model_fields:
        return options.process_specific.vka
    return 1.0


def model_site_of(site: Site, ground: Ground) -> Site:
    """The site the Model reads: on the regularized bed when the bed was fitted, so the
    model top and the stream bed never rise downstream. The routing, the catchment and
    the stored rasters keep the notched ground."""
    if ground.bed is None:
        return site
    dem = np.where(np.isfinite(site.dem), window_of(ground.bed, site), np.nan)
    return dataclasses.replace(site, dem=dem, routed=ground.bed)


def model_of(
    config, call: Call, site: Site, grid: Grid, solver: str, options: BaseModel, step: DataStep
) -> Model:
    """The Model of the run, on the column rule of the solver and the data the run loaded."""
    s = config.solver
    rule = DrainRule(
        s.drain_bed_thickness_m, s.drain_conductance_floor_m2_s, s.drain_band_depth_m, s.sink_fill
    )
    column = module_of(solver).COLUMN or modflow_column
    if "sgrid" in type(options).model_fields:
        column = partial(column, top_sampling=options.sgrid.top_sampling)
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
        vka=_vka_of(options),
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
        # a restart head field that does not fit the cells of this run is refused here
        restart_heads(
            prior.head,
            top=np.asarray(model.column.top, dtype=float),
            shape=np.asarray(model.column.botm).shape,
        )
    return model


def parameters(model: Model, config) -> pd.DataFrame:
    """The declared parameters of the run in SI, one row per zone of each property."""
    declared = config.flow.param
    rows = [
        # a storage the user left out takes its uniform default, so it has no section
        (
            name,
            zone,
            value,
            SI_SPELLING[KINDS[name]],
            declared[name].field.kind if name in declared else "homogeneous",
        )
        for name, zones in model.params.items()
        for zone, value in zones.items()
    ]
    if isinstance(config.domain.depth_model, ConstantThickness):
        thickness = float(config.domain.depth_model.thickness)
        rows.append(("thickness", CATCHMENT, thickness, SI_SPELLING["length"], "homogeneous"))
    names = ["param_name", "zone_id", "value", "unit", "parameterization"]
    return pd.DataFrame(rows, columns=names).assign(
        valid_from=pd.Timestamp(datetime.now(UTC)),
        origin="declared",
        calibrated=False,
    )


def write_run_tables(
    run: RunFolder, site: Site, geographic: GeographicOptions, grid: Grid, ground: Ground
) -> None:
    """Write the static products of the run into its folder: the ground reports, the mesh
    bundle, and the geographic tables (catchment, network) as GeoParquet."""
    write_reports(run.path, ground)
    write_mesh(run, grid)
    layers = geographic_tables(site, geographic.terrain_engine)
    generated = network_table(site)
    if generated is not None:
        layers[table_name("generated")] = generated
    write_layers(run, layers)


def record(run: RunFolder, config, site: Site, model: Model, sim: Sim, solver: str) -> FolderStore:
    """Write the results of a solved flow into the run folder. Return the store, still open."""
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
    # (a text grid file carries fewer digits than the model) has the last word on it.
    write_fields(store, site, model.grid, model)
    read(sim, store)
    store.write_table("parameters", parameters(model, config))
    if model.grid.faces is not None:
        store.write_table("mesh_face_families", face_family_rows(model.grid))
    if model.grid.chains:
        store.write_table("mesh_cell_families", cell_family_rows(model.grid))
    return store


def carry(
    flow: Sim, module: ModuleType, options: BaseModel, call: Call, store: FolderStore, works: list
) -> Sim:
    """Run one transport on a solved flow and write its results beside those of the flow.

    `works` receives the work folder before the run, so a failed transport keeps its files.
    """
    transport = solve(flow.model, module, options, call, upstream=(flow,), build_only=True)
    works.append(transport.folder)
    transport = play(transport)
    read(transport, store)
    return transport


def run(
    config,
    root: Path | str,
    call: Call | None = None,
    config_text: str | None = None,
    on_step=None,
    forcing=None,
) -> Result:
    """Run a project: site, data, ground, structures, mesh, model, solve, transport, record.

    `on_step` sees each step of the flow as it ends. `forcing` is a function that sets the
    recharge, the wells or the lake runoff at the start of each step (`solvers/forcing.py`);
    what it set is kept in `applied_forcing.npz` of the run folder, so the run can be replayed.
    """
    call = call or Call.local(root)
    solver, options = solver_of(config)
    transports = transport_solvers(config)
    site = site_of(config.geographic, config.data, call)
    step = data_of(config, site, call)
    ground = ground_of(config, call, site, step.loaded)
    site = ground.site
    structures = structures_of(
        config.mesh, config.flow, config.domain, step.loaded, site, Path(call.root)
    )
    grid = mesh_of(config.mesh, config.geographic, site, call, structures)
    model = model_of(config, call, model_site_of(site, ground), grid, solver, options, step)
    for _, transport, chosen in transports:
        if hasattr(transport, "foresee"):
            transport.foresee(model, chosen)
    folder = open_run(call.root, config.simulation.name, config_text)
    works: list[Path | None] = []
    try:
        write_run_tables(folder, site, config.geographic, grid, ground)
        write_recharge_reports(folder.path, config, site, step, model.time)
        built = solve(model, solver, options, call, build_only=True)
        works.append(built.folder)
        sim = play(built, on_step, forcing)
        if sim.applied_forcing is not None:
            kept = Path(shutil.copy2(sim.applied_forcing, folder.path / APPLIED_FORCING))
            sim = dataclasses.replace(sim, applied_forcing=kept)
        store = record(folder, config, site, model, sim, solver)
        carried = [carry(sim, s, chosen, call, store, works) for _, s, chosen in transports]
        keep = config.simulation.results.keep_solver_files
        sims = [
            dataclasses.replace(s, folder=keep_solver(folder, s.folder, keep=keep))
            for s in (sim, *carried)
        ]
        works.clear()
        seal(folder)
    except BaseException as error:
        # the first folder is the one of the flow; a transport replays the record in its own
        if works and works[0] is not None and (works[0] / APPLIED_FORCING).is_file():
            shutil.copy2(works[0] / APPLIED_FORCING, folder.path / APPLIED_FORCING)
        for work in works:
            # a failed run keeps the files of its solvers, the listing says why it failed
            keep_solver(folder, work, keep=True)
        fail(folder, error)
        raise
    return Result(folder.path, folder.sim_id, model, sims[0], tuple(sims[1:]))


def run_file(
    path: Path | str,
    overlays: tuple = (),
    sets: tuple[str, ...] = (),
    call: Call | None = None,
    on_step=None,
    forcing=None,
) -> Result:
    """Run a project file: its folder is the project root. The functions go to `run`."""
    from hydromodpy.config.load import load

    path = Path(path).resolve()
    config = load(path, overlays, sets)
    text = path.read_text(encoding="utf-8")
    return run(config, path.parent, call, text, on_step=on_step, forcing=forcing)
