"""A project up to its Model: the site, the data, the mesh, the Model, one function per step.

`prepare(project)` plays them all and `prepare(project, until="mesh")` stops after one. Nothing here
solves nor writes a run. The site and the data come from their caches when nothing moved, so
preparing twice is cheap, and a script changes the Model before it runs:

    prepared = prepare(load("project.toml"))
    drier = replace(prepared.model, recharge=0.8 * prepared.model.recharge)
    run(prepared.project, model=drier)
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

import numpy as np
from pydantic import BaseModel

from hydromodpy.call import Call, check_stop
from hydromodpy.config.schema import ProjectBase
from hydromodpy.data.source import Loaded
from hydromodpy.errors import ConfigError, UsageError
from hydromodpy.events import doing, note
from hydromodpy.grid import Grid
from hydromodpy.model import Model, ModelOptions, build
from hydromodpy.model.column import layered_column
from hydromodpy.model.initial import restart_heads, restart_reaches
from hydromodpy.model.soil import SoilProduct, soil_of
from hydromodpy.pipeline.data import DataStep, area_of, data_of
from hydromodpy.pipeline.ground import Ground, ground_of
from hydromodpy.pipeline.mesh import mesh_of, structures_of
from hydromodpy.pipeline.site import site_of
from hydromodpy.runs.options import RunOptions
from hydromodpy.runs.restart import run_named, state_of
from hydromodpy.solvers import known_solvers, module_of
from hydromodpy.terrain.dem import Raster, Site, window_of
from hydromodpy.time import TimeAxis, axis_of

SAME_BOUNDS_M = 1e-9
"""Two rasters of the same shape and CRS are on one grid when their edges agree within this."""


@dataclass(frozen=True)
class Prepared:
    """A project and what its steps made. A step not played yet leaves None."""

    project: ProjectBase
    call: Call
    site: Site
    step: DataStep | None = None
    ground: Ground | None = None
    soil: SoilProduct | None = None
    grid: Grid | None = None
    model: Model | None = None


def prepare(project: ProjectBase, call: Call | None = None, *, until: str = "model") -> Prepared:
    """Play the steps of a project up to one of `STEPS`, and give what each one made."""
    if until not in STEPS:
        raise UsageError(f"no step {until!r}, the steps are {', '.join(STEPS)}", code="E001")
    prepared = prepare_inputs(project, project.call(call), until)
    return prepare_model(prepared, until) if until in ("mesh", "model") else prepared


def prepare_inputs(project: ProjectBase, call: Call, until: str = "data") -> Prepared:
    """The steps that read files and sources: the site, then the data."""
    with doing(call, "site"):
        prepared = Prepared(project, call, site_of(project.site, project.data, call))
        area = area_of(prepared.site)
        note(prepared.site.name if area is None else f"{prepared.site.name}, {area:.1f} km2")
    if until == "site":
        return prepared
    check_stop(call)
    with doing(call, "data"):
        return dataclasses.replace(prepared, step=data_of(project, prepared.site, call))


def prepare_model(prepared: Prepared, until: str = "model") -> Prepared:
    """The steps that compute: the ground, the mesh, then the Model."""
    project, call, step = prepared.project, prepared.call, prepared.step
    check_stop(call)
    with doing(call, "mesh"):
        ground = ground_of(project, call, prepared.site, step.loaded)
        site = ground.site
        lines = structures_of(project.mesh, project.model, step.loaded, site, Path(call.root))
        grid = mesh_of(project.mesh, project.site, site, call, lines)
        note(f"cells: {grid.n_cells}")
    prepared = dataclasses.replace(prepared, site=site, ground=ground, grid=grid)
    if until == "mesh":
        return prepared
    check_stop(call)
    return model_step(prepared)


def model_step(prepared: Prepared) -> Prepared:
    """The last step: the soil and the Model, on a mesh that is there."""
    project, call, step, site = prepared.project, prepared.call, prepared.step, prepared.site
    with doing(call, "model"):
        options = project.model.soil
        soil = None
        if options is not None:
            soil = soil_of(
                step.loaded, options, time_of(project.run), site, project.model.weather_limits
            )
        ground = model_site_of(site, prepared.ground)
        model = model_of(project, call, ground, prepared.grid, step, soil=soil)
        for label, transport, chosen in transports_of(project):
            if hasattr(transport, "foresee"):
                transport.foresee(model, chosen, label)
        note(f"periods: {model.time.ends.size}, layers: {len(model.column.botm)}")
    return dataclasses.replace(prepared, soil=soil, model=model)


# -- the solvers of a project -----------------------------------------------------------------


def solver_of(project: ProjectBase) -> tuple[str, BaseModel]:
    """The name of the flow solver and its options, with what the transports of the run read."""
    options = project.solver
    for _, transport, _ in transports_of(project):
        if hasattr(transport, "flow_options"):
            options = transport.flow_options(options)
    return options.name, options


def transports_of(project: ProjectBase) -> list[tuple[str, ModuleType, BaseModel]]:
    """The transports of the run in their order: label, solver module and options."""
    known = known_solvers("transport")
    return [(label, known[o.solver], o) for label, o in project.transport.items()]


# -- the Model --------------------------------------------------------------------------------


def time_of(run_options: RunOptions) -> TimeAxis:
    """The period axis of the run."""
    try:
        return axis_of(run_options)
    except ValueError as error:
        raise ConfigError(f"[run] {error}", code="E101") from None


def _on_dem_grid(raster: Raster, site: Site) -> np.ndarray:
    """The values of `raster` on the DEM grid of `site`, NaN where it has no data.

    A raster already on the DEM grid is used as it is. A finer raster in the same CRS is
    averaged onto the DEM cells, because each DEM cell covers several source pixels; any
    other raster is warped bilinearly.
    """
    from rasterio.enums import Resampling
    from rasterio.transform import Affine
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

    def over(bounds: tuple[float, float, float, float], rows: int, cols: int) -> Affine:
        xmin, ymin, xmax, ymax = bounds
        return Affine((xmax - xmin) / cols, 0.0, xmin, 0.0, (ymin - ymax) / rows, ymax)

    out = np.full((drows, dcols), np.nan, dtype=float)
    reproject(
        source=values,
        destination=out,
        src_transform=over(src_bounds, nrows, ncols),
        src_crs=raster.crs,
        dst_transform=over(dst_bounds, drows, dcols),
        dst_crs=site.crs,
        src_nodata=np.nan,
        dst_nodata=np.nan,
        resampling=Resampling.average if finer else Resampling.bilinear,
    )
    return out


def surfaces_of(
    model: ModelOptions, loaded: dict[str, Loaded], site: Site
) -> dict[str, np.ndarray]:
    """The maps the column reads (aquifer thickness or bottom, layer bases), on the DEM grid."""
    names = model.map_names
    if not names:
        return {}
    return {r.name: _on_dem_grid(r, site) for r in loaded["maps"].rasters if r.name in names}


def model_site_of(site: Site, ground: Ground) -> Site:
    """The site the Model reads: on the regularized bed when the bed was fitted, so the
    model top and the stream bed never rise downstream. The routing, the catchment and
    the stored rasters keep the notched ground."""
    if ground.bed is None:
        return site
    dem = np.where(np.isfinite(site.dem), window_of(ground.bed, site), np.nan)
    return dataclasses.replace(site, dem=dem, routed=ground.bed)


def model_of(
    project: ProjectBase,
    call: Call,
    site: Site,
    grid: Grid,
    step: DataStep,
    before: Model | None = None,
    soil: SoilProduct | None = None,
) -> Model:
    """The Model of the run, on the column rule of the solver and the data the run loaded.

    `before` is a Model of this site and this mesh, for what does not depend on its properties.
    `soil` is the balance of the `[model.soil]` of this project, when it is computed already.
    """
    options = project.model
    prior = None
    if options.initial.run is not None:
        parent = run_named(options.initial.run, Path(call.root))
        prior = state_of(parent, list(options.lakes))
    model = build(
        options,
        time_of(project.run),
        grid,
        site,
        module_of(project.solver.name).COLUMN or layered_column,
        loaded=step.loaded,
        surfaces=surfaces_of(options, step.loaded, site),
        folder=call.root,
        prior=prior,
        extent=project.site.extent,
        descent_numbers=project.site.descent,
        coverage_policy=project.run.outside_record,
        before=before,
        soil=soil,
    )
    if prior is not None:
        # a restart head that does not fit the cells of this run is refused here
        restart_heads(
            prior.head,
            top=np.asarray(model.column.top, dtype=float),
            shape=np.asarray(model.column.botm).shape,
        )
        restart_reaches(model)
    return model


STEPS = {
    "site": "the terrain, the streams and the catchment",
    "data": "the records and the maps",
    "mesh": "the ground and the cells",
    "model": "what the solver reads",
}
"""The steps before the solver in their order, and what each one makes."""
