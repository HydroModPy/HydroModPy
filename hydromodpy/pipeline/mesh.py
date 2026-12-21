"""The mesh step of a run: from the site and the flow sections to the grid.

`structures_of` gathers the lines of the model sections the mesh follows (lakes, cutoff
walls, flow barriers, geology contacts), because the engines draw them on the mesh.
`mesh_inputs` then turns the site into the inputs of the planner: the DEM grid, the
domain of `domain_extent`, the watershed, the traced rivers, the refinement zones drawn by
a layer. A triangulation read from a `.msh` file replaces the generated one. `mesh_of`
runs the engine the `[mesh]` section names on the plan of those inputs.
"""

from __future__ import annotations

import warnings
from dataclasses import dataclass, field
from pathlib import Path

from hydromodpy.call import Call
from hydromodpy.data.lakes import lake_polygons
from hydromodpy.data.source import Loaded
from hydromodpy.errors import ConfigError, MeshError
from hydromodpy.grid import Grid
from hydromodpy.mesh import ENGINES, MeshOptions
from hydromodpy.mesh.inputs import GRADED, LUMPED, MeshInputs, RasterGrid
from hydromodpy.mesh.msh import read_msh
from hydromodpy.mesh.plan import plan
from hydromodpy.mesh.quality import quality, quality_warnings
from hydromodpy.mesh.sizing import lake_structures, refinement_regions
from hydromodpy.model import DomainOptions, FlowOptions
from hydromodpy.model.barriers import barrier_line
from hydromodpy.model.flow import requested_supports
from hydromodpy.model.lake_wall import mesh_lines
from hydromodpy.model.supports import (
    GeologyOptions,
    VectorZones,
    geology_zones,
    support_contacts,
    vector_contacts,
)
from hydromodpy.pipeline.site import project_file
from hydromodpy.registry import with_plugins
from hydromodpy.terrain.dem import Site
from hydromodpy.terrain.site import GeographicOptions
from hydromodpy.terrain.streams import river_trace


def raster_grid(site: Site) -> RasterGrid:
    """The DEM grid of the site, row 0 at the north."""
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
    """The lines of the model sections that the mesh follows, by id in table order."""

    lakes: tuple = ()  # (lake id, Polygon), cut along the wall when the lake has one
    cutoff_walls: tuple = ()  # (lake id, LineString)
    barriers: tuple = ()  # (barrier id, LineString)
    contacts: object | None = None  # the shared edges between the zones of a support
    walls: dict = field(default_factory=dict)  # lake id -> wall LineString, for the lake sizes
    footprints: dict = field(default_factory=dict)  # lake id -> Polygon, for the lake sizes


def contacts_of(
    mesh: MeshOptions,
    flow: FlowOptions,
    domain: DomainOptions,
    grid: RasterGrid,
    loaded: dict[str, Loaded],
) -> object | None:
    """The contacts a parameter reads, for an engine that follows face lines exactly.

    The bands and rings of a `[domain.supports]` entry give their cut lines; the vector
    geology file of the user gives the shared edges of its polygons. A raster map and the
    national maps give none, their zones are sampled on the cells: the hundreds of small
    outcrops of a 1:50 000 map would set the size of the mesh.
    """
    if mesh.families.geology != "face" or mesh.engine not in GRADED:
        return None
    if mesh.triangle is not None and mesh.triangle.path is not None:
        return None
    bounds = (grid.xmin, grid.ymin, grid.xmax, grid.ymax)
    wants_geology = False
    for sid in requested_supports(flow):
        options = domain.supports.get(sid)
        if options is None:
            continue
        if isinstance(options, GeologyOptions):
            wants_geology = True
            continue
        contacts = support_contacts(options, bounds)
        if contacts is not None:
            return contacts
    if not wants_geology:
        return None
    geology = loaded.get("geology")
    if geology is None or any(p.source.startswith("geology_brgm") for p in geology.provenance):
        return None
    zones = geology_zones(geology)
    return vector_contacts(zones) if isinstance(zones, VectorZones) else None


def structures_of(
    mesh: MeshOptions,
    flow: FlowOptions,
    domain: DomainOptions,
    loaded: dict[str, Loaded],
    site: Site,
    folder: Path,
) -> Structures:
    """The lakes, walls, barriers and support contacts the mesh step follows.

    `loaded` is the data the run loaded (the lake footprints of `lake_geometry`), `folder`
    the project folder a wall or barrier file resolves against.
    """
    ss = flow.sinks_sources
    lakes = [lid for lid, options in ss.lakes.items() if options.enabled]
    found = Structures()
    if lakes:
        loaded_lakes = [loaded["lake_geometry"]] if "lake_geometry" in loaded else []
        polygons = lake_polygons(loaded_lakes, lakes)
        lines = mesh_lines(ss.lakes, polygons, folder, site.outlet, crs=site.crs)
        found = Structures(
            lakes=lines.lakes,
            cutoff_walls=lines.cutoff_walls,
            walls={lid: wall.line for lid, wall in lines.walls.items()},
            footprints=lines.polygons,
        )
    barriers = tuple(
        (sid, barrier_line(options, folder, crs=site.crs))
        for sid, options in ss.flow_barriers.items()
        if options.enabled
    )
    contacts = contacts_of(mesh, flow, domain, raster_grid(site), loaded)
    return Structures(
        found.lakes, found.cutoff_walls, barriers, contacts, found.walls, found.footprints
    )


def follows_rivers(mesh: MeshOptions, synthetic: bool) -> bool:
    """Whether the mesh step needs the river network traced from the DEM.

    A graded engine that follows rivers on cells, or a refinement zone drawn by height
    above the stream, needs the traced network. A regular or lumped mesh does not, and
    neither does a triangulation read from a file, which carries its own lines.
    """
    if synthetic or mesh.engine == "regular" or mesh.engine in LUMPED:
        return False
    if mesh.triangle is not None and mesh.triangle.path is not None:
        return False
    above = any(zone.where == "height_above_stream" for zone in mesh.refinement_zone)
    return mesh.families.rivers == "cell" or above


def largest_part(geometry: object) -> object:
    """A polygon as it is, or the largest part of a multipolygon: the domain is meshed as
    its largest piece."""
    if geometry is None or geometry.geom_type == "Polygon":
        return geometry
    return max(getattr(geometry, "geoms", ()), key=lambda part: part.area, default=None)


def domain_of(geographic: GeographicOptions, site: Site, grid: RasterGrid) -> object:
    """The polygon of the active extent: the DEM rectangle, or the catchment, buffered or not."""
    from shapely.geometry import box

    extent = geographic.domain_extent
    if geographic.source_mode == "synthetic" or extent == "box":
        return box(grid.xmin, grid.ymin, grid.xmax, grid.ymax)
    polygon = site.polygons.get(extent)
    if polygon is None:
        raise MeshError(
            f"geographic.domain_extent = {extent!r} needs the {extent} polygon of the site, "
            "and the site has none. Delineate a catchment or use domain_extent = 'box'",
            code="E303",
        )
    return largest_part(polygon)


def mesh_inputs(
    mesh: MeshOptions,
    geographic: GeographicOptions,
    site: Site,
    call: Call,
    structures: Structures = Structures(),
) -> tuple[MeshInputs, object]:
    """The inputs of the planner and the declared outlet (a shapely Point or None)."""
    from shapely.geometry import Point

    synthetic = geographic.source_mode == "synthetic"
    grid = raster_grid(site)
    domain = domain_of(geographic, site, grid)
    graded, lumped = mesh.engine in GRADED, mesh.engine in LUMPED
    read = mesh.triangle is not None and mesh.triangle.path is not None
    reads_catchment = graded or lumped or mesh.families.watershed_boundary == "face"
    catchment = None
    if reads_catchment and not synthetic:
        catchment = largest_part(site.polygons.get("watershed"))
    elif lumped:
        catchment = domain
    rivers: tuple = ()
    if follows_rivers(mesh, synthetic):
        rivers = river_trace(site.network)
        if not rivers:
            raise MeshError(
                f'mesh.engine = "{mesh.engine}" follows the rivers, and no river network was '
                "traced from the DEM. Enable [geographic.river_network] with a threshold, or "
                'set [mesh.families] rivers = "none"',
                code="E303",
            )
    catch = geographic.catchment
    outlet = None
    if catch is not None and catch.kind == "from_outlet_coord":
        outlet = Point(float(catch.x_outlet), float(catch.y_outlet))
    zones: tuple = ()
    if graded and not read and mesh.refinement_zone:
        if any(zone.run is not None for zone in mesh.refinement_zone):
            raise ConfigError(
                "[[mesh.refinement_zone]] run names an earlier run whose fields no step reads "
                'yet: draw the zone with path = "..." or with where = "height_above_stream"',
                code="E101",
            )
        layered = [
            zone.model_copy(
                update={"path": project_file(zone.path, call, "mesh.refinement_zone.path")}
            )
            if zone.path is not None
            else zone
            for zone in mesh.refinement_zone
        ]
        zones, _ = refinement_regions(layered, grid, dem=site.dem, streams=rivers)
    inputs = MeshInputs(
        domain=domain,
        grid=grid,
        catchment=catchment,
        rivers=rivers,
        zones=zones,
        lakes=structures.lakes,
        cutoff_walls=structures.cutoff_walls,
        barriers=structures.barriers,
        geology=structures.contacts,
        lake_structures=lake_structures(
            structures.walls, structures.footprints, outlet, mesh.lake_refinement
        ),
        triangulation=read_msh(project_file(mesh.triangle.path, call, "mesh.triangle.path"))
        if read
        else None,
        dem=site.dem,
    )
    return inputs, outlet


def mesh_of(
    mesh: MeshOptions,
    geographic: GeographicOptions,
    site: Site,
    call: Call,
    structures: Structures = Structures(),
) -> Grid:
    """The grid of the mesh engine the section names, on the plan of the site.

    `structures` holds the lines of the flow and domain sections; a mesh without them
    follows the site alone.
    """
    engines = with_plugins("mesh.engine", ENGINES)
    if mesh.engine not in engines:
        raise ConfigError(
            f"[mesh] engine {mesh.engine!r} is not one of {sorted(engines)}", code="E101"
        )
    inputs, outlet = mesh_inputs(mesh, geographic, site, call, structures)
    grid = engines[mesh.engine](mesh, plan(mesh, inputs, outlet=outlet))
    # A mesh is never refused for its quality, but a cell crossing a threshold is said.
    for sentence in quality_warnings(quality(grid, domain=inputs.domain)):
        warnings.warn(f"mesh quality: {sentence}", UserWarning, stacklevel=2)
    return grid
