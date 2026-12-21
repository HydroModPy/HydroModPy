"""The mesh step of a run: the inputs of the planner from the site, the plan, the engine.

`mesh_inputs` does what the v2 `workflow/steps/mesh_inputs.py` did for the parts this lot
holds: the DEM grid, the domain of `domain_extent`, the watershed, the traced rivers, the
refinement zones drawn by a layer and a triangulation read from a `.msh` file. The lakes,
cutoff walls, flow barriers and geology contacts come from the flow and domain sections.
"""

from __future__ import annotations

from hydromodpy.call import Call
from hydromodpy.errors import ConfigError, MeshError
from hydromodpy.grid import Grid
from hydromodpy.mesh import ENGINES, MeshOptions
from hydromodpy.mesh.msh import read_msh
from hydromodpy.mesh.plan import GRADED, LUMPED, MeshInputs, RasterGrid, plan
from hydromodpy.mesh.sizing import lake_structures, refinement_regions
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


def follows_rivers(mesh: MeshOptions, synthetic: bool) -> bool:
    """Whether the mesh step needs the river network traced from the DEM (v2 rule).

    A triangulation read from a file traced it only for a stream boundary, which the flow
    lot wires; the engines here do not follow rivers on a read triangulation.
    """
    if synthetic or mesh.engine == "regular" or mesh.engine in LUMPED:
        return False
    if mesh.triangle is not None and mesh.triangle.path is not None:
        return False
    above = any(zone.where == "height_above_stream" for zone in mesh.refinement_zone)
    return mesh.families.rivers == "cell" or above


def largest_part(geometry: object) -> object:
    """A polygon as it is, the largest part of a multipolygon (v2 `_read_polygon`)."""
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
    mesh: MeshOptions, geographic: GeographicOptions, site: Site, call: Call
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
                "[[mesh.refinement_zone]] run: a zone drawn on the fields of an earlier run "
                "is not served yet. Draw the zone with a path or with height_above_stream",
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
        lake_structures=lake_structures({}, {}, outlet, mesh.lake_refinement),
        triangulation=read_msh(project_file(mesh.triangle.path, call, "mesh.triangle.path"))
        if read
        else None,
        dem=site.dem,
    )
    return inputs, outlet


def mesh_of(mesh: MeshOptions, geographic: GeographicOptions, site: Site, call: Call) -> Grid:
    """The grid of the mesh engine the section names, on the plan of the site."""
    engines = with_plugins("mesh.engine", ENGINES)
    if mesh.engine not in engines:
        raise ConfigError(
            f"[mesh] engine {mesh.engine!r} is not one of {sorted(engines)}", code="E101"
        )
    inputs, outlet = mesh_inputs(mesh, geographic, site, call)
    return engines[mesh.engine](mesh, plan(mesh, inputs, outlet=outlet))
