"""The mesh step of a run: from the site and the model sections to the grid.

`structures_of` gathers the lines of the model sections the mesh follows (lakes, cutoff
walls, flow barriers, geology contacts) and the points of its wells, because the engines
draw the lines on the mesh and the `[mesh.wells]` refinement circles the points.
`mesh_inputs` then turns the site into the inputs of the planner: the DEM grid, the
domain of `extent`, the watershed, the traced rivers, the refinement zones. A
triangulation read from a `.msh` file or a bundle replaces the generated one. A zone with
`run` outlines in polygons the cells of a previous run where its field passes the
threshold. `mesh_of` runs the engine the `[mesh]` section names on the
plan of those inputs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from hydromodpy.call import Call
from hydromodpy.data.lakes import lake_polygons
from hydromodpy.data.source import Loaded
from hydromodpy.errors import ConfigError, MeshError
from hydromodpy.events import warn
from hydromodpy.grid import Grid, amend
from hydromodpy.mesh import ENGINES, MeshOptions
from hydromodpy.mesh.inputs import GRADED, LUMPED, MeshInputs, RasterGrid, Triangulation
from hydromodpy.mesh.msh import read_msh
from hydromodpy.mesh.plan import plan
from hydromodpy.mesh.quality import note_warnings, quality, quality_warnings
from hydromodpy.mesh.sizing import RunField, ZoneRegion, lake_structures, refinement_regions
from hydromodpy.model import ModelOptions
from hydromodpy.model.barriers import barrier_line
from hydromodpy.model.lake_wall import mesh_lines
from hydromodpy.model.properties import properties_of
from hydromodpy.model.supports import (
    VectorZones,
    build_support,
    geology_zones,
    support_contacts,
    vector_contacts,
)
from hydromodpy.model.wells import well_point
from hydromodpy.pipeline.site import project_file
from hydromodpy.registry import with_plugins
from hydromodpy.runs.restart import run_named
from hydromodpy.runs.run import Run
from hydromodpy.terrain.dem import Site, window_of
from hydromodpy.terrain.site import SiteOptions
from hydromodpy.terrain.streams import ORDER_FULL, river_trace


# %% the lines and points of the model
def raster_grid(site: Site) -> RasterGrid:
    """The DEM grid of the site, row 0 at the north.

    Parameters
    ----------
    site : Site
        Site whose DEM gives the grid. From `pipeline.ground.ground_of`.

    Returns
    -------
    RasterGrid
        Edges, cell size, shape and CRS of the DEM, in m.
    """
    nrow, ncol = site.dem.shape
    return RasterGrid(
        xmin=site.xmin,
        xmax=site.xmin + ncol * site.dx,
        ymin=site.ymax - nrow * site.dy,
        ymax=site.ymax,
        dx=site.dx,
        dy=site.dy,
        nrow=nrow,
        ncol=ncol,
        crs=site.crs,
    )


@dataclass(frozen=True)
class Structures:
    """The lines and points of the model sections that the mesh follows, by id in table order.

    Parameters
    ----------
    lakes : tuple, optional
        Pairs (lake id, Polygon), cut along the wall when the lake has one.
    cutoff_walls : tuple, optional
        Pairs (lake id, LineString).
    barriers : tuple, optional
        Pairs (barrier id, LineString).
    contacts : object | None, optional
        Shared edges between the zones of a support, None when there is none.
    walls : dict, optional
        Wall LineString by lake id, for the lake sizes.
    footprints : dict, optional
        Polygon by lake id, for the lake sizes.
    wells : tuple, optional
        Point (x, y) of each well, on the DEM grid.
    stream_boundary : bool, optional
        True when `[model.boundaries]` has a stream boundary.
    """

    lakes: tuple = ()  # (lake id, Polygon), cut along the wall when the lake has one
    cutoff_walls: tuple = ()  # (lake id, LineString)
    barriers: tuple = ()  # (barrier id, LineString)
    contacts: object | None = None  # the shared edges between the zones of a support
    walls: dict = field(default_factory=dict)  # lake id -> wall LineString, for the lake sizes
    footprints: dict = field(default_factory=dict)  # lake id -> Polygon, for the lake sizes
    wells: tuple = ()  # (x, y) of each well, on the DEM grid
    stream_boundary: bool = False  # True when [model.boundaries] carries a stream boundary


def contacts_of(
    mesh: MeshOptions, model: ModelOptions, grid: RasterGrid, loaded: dict[str, Loaded]
) -> object | None:
    """The contacts a parameter reads.

    For a generated graded mesh, the bands and rings of a `[model.zones]` entry give their
    cut lines. For any non-lumped mesh, the user's vector geology file gives the shared
    edges of its polygons. A raster map and the national maps give none, their zones are
    sampled on the cells: the hundreds of small outcrops of a 1:50 000 map would set the
    size of the mesh.

    Parameters
    ----------
    mesh : MeshOptions
        Section `[mesh]`. From `Prepared.project`.
    model : ModelOptions
        Section `[model]`. From `Prepared.project`.
    grid : RasterGrid
        DEM grid of the site, from `pipeline.mesh.raster_grid`.
    loaded : dict[str, Loaded]
        Data of the run by kind, read for the geology. From `Prepared.step`.

    Returns
    -------
    object | None
        Contact lines, None when no parameter reads any.
    """
    if mesh.families.geology != "face" or mesh.engine in LUMPED:
        return None
    bounds = (grid.xmin, grid.ymin, grid.xmax, grid.ymax)
    read = [field.zones for field in properties_of(model, transient=False).values()]
    if mesh.engine in GRADED and mesh.path is None:
        for name in filter(None, read):
            if name in model.zones:
                support = build_support(name, model.zones[name], bounds)
                return support_contacts(support, bounds, mesh.lines)
    if "geology" not in read:
        return None
    geology = loaded.get("geology")
    if geology is None or any(p.source.startswith("geology_brgm") for p in geology.provenance):
        return None
    zones = geology_zones(geology)
    return vector_contacts(zones, mesh.lines) if isinstance(zones, VectorZones) else None


def structures_of(
    mesh: MeshOptions,
    model: ModelOptions,
    loaded: dict[str, Loaded],
    site: Site,
    folder: Path,
) -> Structures:
    """The lakes, walls, barriers and support contacts the mesh step follows.

    `loaded` is the data the run loaded (the lake footprints of `lake_geometry`), `folder`
    the project folder a wall or barrier file resolves against.

    Parameters
    ----------
    mesh : MeshOptions
        Section `[mesh]`. From `Prepared.project`.
    model : ModelOptions
        Section `[model]`. From `Prepared.project`.
    loaded : dict[str, Loaded]
        Data of the run by kind, read for the lake footprints. From `Prepared.step`.
    site : Site
        Site of the run. From `pipeline.ground.ground_of`.
    folder : Path
        Project folder against which a wall or barrier file is resolved. From `Prepared.call`.

    Returns
    -------
    Structures
        Lines and well points that the mesh follows.
    """
    lakes = list(model.lakes)
    found = Structures()
    if lakes:
        loaded_lakes = [loaded["lake_geometry"]] if "lake_geometry" in loaded else []
        polygons = lake_polygons(loaded_lakes, lakes)
        lines = mesh_lines(model.lakes, polygons, folder, site.outlet, crs=site.crs)
        found = Structures(
            lakes=lines.lakes,
            cutoff_walls=lines.cutoff_walls,
            walls={lid: wall.line for lid, wall in lines.walls.items()},
            footprints=lines.polygons,
        )
    barriers = tuple(
        (sid, barrier_line(options, folder, crs=site.crs))
        for sid, options in model.barriers.items()
    )
    contacts = contacts_of(mesh, model, raster_grid(site), loaded)
    return Structures(
        found.lakes,
        found.cutoff_walls,
        barriers,
        contacts,
        found.walls,
        found.footprints,
        well_points(model, raster_grid(site)),
        "stream" in model.boundaries,
    )


def well_points(model: ModelOptions, grid: RasterGrid) -> tuple[tuple[float, float], ...]:
    """The (x, y) of each well of [model.wells], resolved on the DEM grid.

    A [row, col] address reads on the DEM grid, row 0 at the north; on a regular
    mesh that is not the DEM grid itself, the disk may sit one cell off.

    Parameters
    ----------
    model : ModelOptions
        Section `[model]`, read for its wells. From `Prepared.project`.
    grid : RasterGrid
        DEM grid of the site, from `pipeline.mesh.raster_grid`.

    Returns
    -------
    tuple[tuple[float, float], ...]
        Point (x, y) in m of each well.
    """
    points = []
    for options in model.wells.values():
        point = well_point(options, grid.xmin, grid.ymin, grid.xmax, grid.ymax)
        if point is None:
            row, col = options.cell
            point = (grid.xmin + (col + 0.5) * grid.dx, grid.ymax - (row + 0.5) * grid.dy)
        points.append(point)
    return tuple(points)


def follows_rivers(mesh: MeshOptions, synthetic: bool, *, stream_boundary: bool = False) -> bool:
    """Whether the mesh step needs the river network traced from the DEM.

    A graded engine that follows rivers on cells, or a refinement zone drawn by height
    above the stream, needs the traced network. A triangulation read from a file needs it
    only when the model carries a `stream` boundary, to match the lines when the file has
    no `river::` groups. A regular or lumped mesh does not.

    Parameters
    ----------
    mesh : MeshOptions
        Section `[mesh]`. From `Prepared.project`.
    synthetic : bool
        True for a synthetic site. Set in `pipeline.mesh.mesh_inputs`.
    stream_boundary : bool, optional
        True when the model has a `stream` boundary. From `Structures.stream_boundary`.

    Returns
    -------
    bool
        True when the mesh step needs the traced rivers.
    """
    if synthetic or mesh.engine == "regular" or mesh.engine in LUMPED:
        return False
    if mesh.path is not None:
        return stream_boundary
    above = any(zone.above_stream is not None for zone in mesh.zones)
    return mesh.families.rivers == "cell" or above


def largest_part(geometry: object) -> object:
    """Keep the largest part of a multipolygon.

    A polygon is returned as it is. The domain is meshed as its largest piece.

    Parameters
    ----------
    geometry : object
        Polygon or multipolygon, None for none. Set in `pipeline.mesh.domain_of` or
        `pipeline.mesh.mesh_inputs`.

    Returns
    -------
    object
        Polygon, None when there is none.
    """
    if geometry is None or geometry.geom_type == "Polygon":
        return geometry
    return max(getattr(geometry, "geoms", ()), key=lambda part: part.area, default=None)


# %% the domain
# The polygon of the site that each `extent` of [site] meshes.
EXTENT_POLYGONS = {"catchment": "watershed", "buffered_catchment": "watershed_buff"}


def domain_of(options: SiteOptions, site: Site, grid: RasterGrid) -> object:
    """The polygon of the active extent: the DEM rectangle, or the catchment, buffered or not.

    Parameters
    ----------
    options : SiteOptions
        Section `[site]`. From `Prepared.project`.
    site : Site
        Site whose polygons give the catchment. From `pipeline.ground.ground_of`.
    grid : RasterGrid
        DEM grid of the site, from `pipeline.mesh.raster_grid`.

    Returns
    -------
    object
        Polygon of the active extent.

    Raises
    ------
    MeshError
        When the extent needs a catchment that the site does not have.
    """
    from shapely.geometry import box

    if options.synthetic is not None or options.extent == "box":
        return box(grid.xmin, grid.ymin, grid.xmax, grid.ymax)
    polygon = site.polygons.get(EXTENT_POLYGONS[options.extent])
    if polygon is None:
        raise MeshError(
            f"site.extent = {options.extent!r} needs a delineated catchment and the site has "
            "none: give site.outlet or site.polygon, or use extent = 'box'",
            code="E303",
        )
    return largest_part(polygon)


# %% the inputs of the planner
# The field a `run` zone reads in the stored fields of the run, by zone field name.
RUN_FIELDS = {"water_table_depth": "water_table_depth", "seepage": "drain_outflow"}


def run_field_of(run: Run, field: str) -> RunField:
    """The least and the largest value of a field over a previous run, per cell of its mesh.

    The seepage is the drain outflow over the area of the cell, in m/s.

    Parameters
    ----------
    run : Run
        Previous run that is read. From `runs.restart.run_named`.
    field : str
        Name of the zone field: "water_table_depth" or "seepage". Set in
        `pipeline.mesh.mesh_inputs`.

    Returns
    -------
    RunField
        Least and largest value per cell of the mesh of the run.
    """
    grid = run.grid()
    values = np.atleast_2d(np.asarray(run.field(RUN_FIELDS[field]).values, dtype=float))
    if field == "seepage":
        values = values / grid.area
    return RunField(
        run=run.name,
        vertices=grid.vertices,
        cells=grid.cells,
        minimum=np.fmin.reduce(values, axis=0),
        maximum=np.fmax.reduce(values, axis=0),
    )


def triangulation_of(path: Path) -> Triangulation:
    """The triangulation of a `.msh` file, or of the `.msh` a bundle folder names.

    Parameters
    ----------
    path : Path
        A `.msh` file or a bundle folder, from `[mesh] path`.

    Returns
    -------
    Triangulation
        Triangulation read from the file.
    """
    if path.is_dir():
        from hydromodpy.mesh.msh import read_bundle

        return read_msh(read_bundle(path)["mesh_path"])
    return read_msh(path)


def mesh_inputs(
    mesh: MeshOptions,
    options: SiteOptions,
    site: Site,
    call: Call,
    structures: Structures = Structures(),
) -> tuple[MeshInputs, object]:
    """The inputs of the planner and the declared outlet (a shapely Point or None).

    Parameters
    ----------
    mesh : MeshOptions
        Section `[mesh]`. From `Prepared.project`.
    options : SiteOptions
        Section `[site]`. From `Prepared.project`.
    site : Site
        Site of the run. From `pipeline.ground.ground_of`.
    call : Call
        Project folder and bounds of the run. From `Prepared.call`.
    structures : Structures, optional
        Lines and well points of the model, from `pipeline.mesh.structures_of`.

    Returns
    -------
    inputs : MeshInputs
        Inputs of the planner.
    outlet : object
        Declared outlet as a shapely Point, None without one.

    Raises
    ------
    MeshError
        When the mesh follows rivers and none was traced.
    """
    from shapely.geometry import Point

    synthetic = options.synthetic is not None
    grid = raster_grid(site)
    domain = domain_of(options, site, grid)
    graded, lumped = mesh.engine in GRADED, mesh.engine in LUMPED
    read = mesh.path is not None
    reads_catchment = graded or lumped or mesh.families.watershed_boundary == "face"
    catchment = None
    if reads_catchment and not synthetic:
        catchment = largest_part(site.polygons.get("watershed"))
    elif lumped:
        catchment = domain
    rivers: tuple = ()
    if follows_rivers(mesh, synthetic, stream_boundary=structures.stream_boundary):
        rivers = river_trace(site.network)
        if not rivers:
            raise MeshError(
                f'mesh.engine = "{mesh.engine}" follows the rivers, and no river network was '
                "traced from the DEM. Write [site] streams with a threshold, or "
                'set [mesh.families] rivers = "none"',
                code="E303",
            )
    outlet = None if options.outlet is None else Point(*options.outlet)
    zones: tuple = ()
    zone_notes: tuple[str, ...] = ()
    if graded and not read and (mesh.zones or mesh.wells is not None):
        run_fields: dict[tuple[str, str], RunField] = {}
        for zone in mesh.zones:
            if zone.run is not None:
                run_fields[(zone.run, zone.field)] = run_field_of(
                    run_named(zone.run, Path(call.root), "[[mesh.zones]] run"), zone.field
                )
        layered = [
            zone.model_copy(
                update={"polygon": project_file(zone.polygon, call, "mesh.zones.polygon")}
            )
            if zone.polygon is not None
            else zone
            for zone in mesh.zones
        ]
        regions, zone_notes = refinement_regions(
            layered, grid, dem=site.dem, streams=rivers, run_fields=run_fields
        )
        regions = list(regions)
        if mesh.wells is not None and structures.wells:
            import shapely
            from shapely.geometry import Point

            radius = (
                mesh.wells.radius if mesh.wells.radius is not None else 2.0 * mesh.wells.cell_size
            )
            disks = shapely.union_all([Point(x, y).buffer(radius) for x, y in structures.wells])
            regions.append(ZoneRegion(disks, mesh.wells.cell_size, radius))
        zones = tuple(regions)
    inputs = MeshInputs(
        domain=domain,
        grid=grid,
        catchment=catchment,
        rivers=rivers,
        river_orders=(
            window_of(site.rasters[ORDER_FULL], site)
            if rivers and mesh.rivers is not None and mesh.rivers.by_order is not None
            else None
        ),
        zones=zones,
        lakes=structures.lakes,
        cutoff_walls=structures.cutoff_walls,
        barriers=structures.barriers,
        geology=structures.contacts,
        lake_structures=lake_structures(
            structures.walls, structures.footprints, outlet, mesh.lakes
        ),
        triangulation=triangulation_of(project_file(mesh.path, call, "mesh.path"))
        if read
        else None,
        notes=zone_notes,
    )
    return inputs, outlet


# %% the mesh step
def mesh_of(
    mesh: MeshOptions,
    options: SiteOptions,
    site: Site,
    call: Call,
    structures: Structures = Structures(),
) -> Grid:
    """The grid of the mesh engine the section names, on the plan of the site.

    `structures` holds the lines and well points of the model sections; a mesh without
    them follows the site alone.

    Parameters
    ----------
    mesh : MeshOptions
        Section `[mesh]`. From `Prepared.project`.
    options : SiteOptions
        Section `[site]`. From `Prepared.project`.
    site : Site
        Site of the run. From `pipeline.ground.ground_of`.
    call : Call
        Project folder and bounds of the run. From `Prepared.call`.
    structures : Structures, optional
        Lines and well points of the model, from `pipeline.mesh.structures_of`.

    Returns
    -------
    Grid
        Grid of the run.

    Raises
    ------
    ConfigError
        When the engine is not known.
    """
    engines = with_plugins("mesh.engine", ENGINES)
    if mesh.engine not in engines:
        raise ConfigError(
            f"[mesh] engine {mesh.engine!r} is not one of {sorted(engines)}", code="E101"
        )
    engine = engines[mesh.engine]
    inputs, outlet = mesh_inputs(mesh, options, site, call, structures)
    mesh_plan = plan(mesh, inputs, outlet=outlet)
    grid = engine(mesh, mesh_plan)
    missing = tuple(note for note in mesh_plan.notes if note not in grid.notes)
    if missing:
        grid = amend(grid, notes=(*grid.notes, *missing))
    for note in note_warnings(grid.notes):
        warn(f"mesh: {note}")
    # A mesh is never refused for its quality, but a cell crossing a threshold is said.
    declarations = getattr(engine, "declarations", None)
    numbers = mesh.quality
    found = quality(grid, domain=inputs.domain, declarations=declarations, numbers=numbers)
    for sentence in quality_warnings(found, numbers):
        warn(f"mesh quality: {sentence}")
    return grid
