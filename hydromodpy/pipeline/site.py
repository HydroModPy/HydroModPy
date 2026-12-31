"""The site step of a run: the DEM of [data.dem], the terrain engine, the river network.

The DEM is asked over the box the domain declares, the
engine conditions it and delineates the domain, then the network is traced on it. A second
pass on a corrected ground (`pipeline/ground.py`) rebuilds the site the same way, through
`site_on`.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from hydromodpy.call import Call, OutOfBounds, require_path
from hydromodpy.data import SOURCES
from hydromodpy.data.dem import DemFile, DemLoaded, DemRgeAlti, check_file
from hydromodpy.data.source import Request
from hydromodpy.errors import ConfigError, NotFoundError
from hydromodpy.events import note, warn
from hydromodpy.registry import with_plugins
from hydromodpy.terrain import TERRAIN_ENGINES, streams
from hydromodpy.terrain.delineate import (
    bare_box,
    build_site,
    polygon_catchment,
    raw_buffer_distance,
)
from hydromodpy.terrain.dem import Raster, Site
from hydromodpy.terrain.site import SiteOptions

DOWNLOAD_CRS = "EPSG:2154"


# %% the DEM
def dem_extent(site: SiteOptions, source: str, resolution_m: float | None) -> tuple:
    """`(bbox, crs)` a DEM download is asked over, from the domain the project declares.

    Parameters
    ----------
    site : SiteOptions
        Options of the domain, from `[site]`.
    source : str
        Name of the first source of [data.dem].
    resolution_m : float | None
        Resolution asked to the source, in m, None for a source that asks none. Set in
        `pipeline.site.dem_of`.

    Returns
    -------
    tuple
        `(bbox, crs)`, with bbox as (xmin, ymin, xmax, ymax).

    Raises
    ------
    ConfigError
        When [site] declares no outlet, polygon nor bbox, or rgealti at 1 m has only an outlet.
    """
    crs = site.crs or DOWNLOAD_CRS
    m = site.dem_window.margin  # so the edges of the domain fall inside the DEM asked
    if site.bbox is not None:
        return (site.bbox[0] - m, site.bbox[1] - m, site.bbox[2] + m, site.bbox[3] + m), crs
    if site.polygon is not None:
        shape, _ = polygon_catchment(site, crs)
        margin = m + raw_buffer_distance(shape, site.buffer, site.buffer_outline)
        x0, y0, x1, y1 = (float(v) for v in shape.bounds)
        return (x0 - margin, y0 - margin, x1 + margin, y1 + margin), crs
    if site.outlet is None:
        raise ConfigError(
            f"[data.dem] source {source!r} downloads the DEM over the domain, and [site] "
            "declares none. Give an outlet, a polygon or a bbox, or a file source",
            code="E101",
        )
    h = site.dem_window.outlet_reach  # the catchment of the outlet is not known yet
    if source == "rgealti" and resolution_m == 1.0:
        raise ConfigError(
            '[data.dem] rgealti at resolution = "1 m" cannot bootstrap the project: the '
            f"{2 * h / 1000:.0f} km box around the outlet would need "
            "billions of pixels. Give a polygon or a bbox in [site], "
            'use resolution = "5 m", or give a file source',
            code="E101",
        )
    x, y = float(site.outlet[0]), float(site.outlet[1])
    return (x - h, y - h, x + h, y + h), DOWNLOAD_CRS


def dem_of(data, site: SiteOptions, call: Call) -> DemLoaded | None:
    """What the first source of [data.dem] gives, None without the section.

    Parameters
    ----------
    data : DataOptions
        Data of the project, from `[data]`.
    site : SiteOptions
        Options of the domain, from `[site]`.
    call : Call
        Bounds of the run.

    Returns
    -------
    DemLoaded | None
        What the source loaded, None without [data.dem].
    """
    if data.dem is None:
        return None
    spec = data.dem.sources[0]
    call = replace(call, network=data.network)
    # only the RGE ALTI source asks a resolution; the other DEM sources read what they find
    resolution_m = spec.resolution if isinstance(spec, DemRgeAlti) else None
    bbox, crs = (None, None)
    if spec.source not in ("file", "url"):
        bbox, crs = dem_extent(site, spec.source, resolution_m)
    request = Request(variable="dem", folder=call.downloads / "dem", bbox=bbox, crs=crs)
    return with_plugins("data.source", SOURCES)[f"dem_{spec.source}"](spec, request, call)


def check_dem_file(project, call: Call) -> None:
    """Refuse a DEM file that is not there, and an outlet outside it, before any step is played.

    A project with [sites] is left out: the table of the sites gives their outlets.

    Parameters
    ----------
    project : ProjectBase
        Project to check. From `api.verbs.project_of`.
    call : Call
        Bounds of the run. From `ProjectBase.call`.
    """
    dem, site = project.data.dem, project.site
    if dem is None or site.synthetic is not None or project.sites is not None:
        return
    if isinstance(dem.sources[0], DemFile):
        check_file(dem.sources[0], site.outlet, call)


def refuse_no_dem(project) -> None:
    """Refuse a real site without a DEM, except a rectangle whose data alone are asked.

    Parameters
    ----------
    project : ProjectBase
        Project to prepare or to check.

    Raises
    ------
    ConfigError
        When the DEM is missing, or when the rectangle has no CRS in metres.
    """
    site = project.site
    if project.data.dem is not None or site.synthetic is not None:
        return
    if site.bbox is None or project.run.last_step != "data":
        raise ConfigError(
            "[site] without a synthetic site needs a DEM in [data.dem]. Only the data of a rectangle "
            'are loaded without one: [site] bbox, with mode = "prepare" and until = "data" in [run]',
            code="E102",
        )
    from pyproj import CRS

    if site.crs is None:
        raise ConfigError(
            '[site] bbox without a DEM needs its crs, for example crs = "EPSG:2154"', code="E102"
        )
    if not CRS.from_user_input(site.crs).is_projected:
        raise ConfigError(
            f"[site] crs {site.crs!r} is in degrees, write bbox in a CRS in metres", code="E101"
        )


# %% files of the project
def project_file(path: Path | str, call: Call, key: str) -> Path:
    """A file the project names, read from the project folder when relative, inside the roots.

    Parameters
    ----------
    path : Path | str
        File named by the project, absolute or relative to the project folder.
    call : Call
        Bounds of the run, whose root and roots apply.
    key : str
        Project key that names the file, used in the refusal.

    Returns
    -------
    Path
        Path of the existing file.

    Raises
    ------
    ConfigError
        When the path is outside the roots of the call.
    NotFoundError
        When the path does not exist.
    """
    path = Path(path) if Path(path).is_absolute() else call.root / path
    try:
        require_path(call.bounds, path, key)
    except OutOfBounds as error:
        raise ConfigError(str(error), code="E107") from error
    if not path.exists():
        raise NotFoundError(
            f"{key} {path} is not a file. Give the path of an existing file", code="E211"
        )
    return path


def with_polygon_file(site: SiteOptions, call: Call) -> SiteOptions:
    """The options with the polygon file of the domain read from the project folder.

    Parameters
    ----------
    site : SiteOptions
        Options of the domain, from `[site]`.
    call : Call
        Bounds of the run.

    Returns
    -------
    SiteOptions
        Options whose polygon is the file found from the project folder.
    """
    if site.polygon is None:
        return site
    path = project_file(site.polygon, call, "site.polygon")
    return site.model_copy(update={"polygon": path})


def work_of(call: Call) -> Path:
    """The terrain work folder of the project, where the engine writes its products.

    Parameters
    ----------
    call : Call
        Bounds of the run.

    Returns
    -------
    Path
        `<root>/.hmp/terrain`, created when missing.
    """
    work = call.root / ".hmp" / "terrain"
    work.mkdir(parents=True, exist_ok=True)
    return work


# %% the site step
def site_on(site: SiteOptions, dem: Raster | None, state: str, call: Call) -> Site:
    """The site built on one DEM (`state` = "raw" or "conditioned"), with its river network.

    Parameters
    ----------
    site : SiteOptions
        Options of the domain, from `[site]`.
    dem : Raster | None
        DEM to build the site on, from `pipeline.site.dem_of` or `terrain.corrections.notch`, None
        for a synthetic site.
    state : str
        State of the DEM, "raw" or "conditioned", from `pipeline.site.dem_of`.
    call : Call
        Bounds of the run.

    Returns
    -------
    Site
        Site with its river network when [site] asks streams on a real DEM.

    Raises
    ------
    ConfigError
        When the terrain engine of [site] is unknown.
    """
    engines = with_plugins("terrain.engine", TERRAIN_ENGINES)
    if site.terrain_engine not in engines:
        raise ConfigError(
            f"[site] terrain_engine {site.terrain_engine!r} is not one of "
            f"{sorted(engines)}, pick one or install its plugin",
            code="E101",
        )
    if dem is not None and state == "raw":
        note(f"{dem.values.size} DEM cells, depressions: {site.conditioning}")
    built = build_site(
        site, dem, engines[site.terrain_engine], work_of(call), state, store=call.root
    )
    # the ground step re-delineates on a corrected DEM with the state of the first pass
    built = replace(built, metadata={**built.metadata, "dem_state": state})
    if site.synthetic is not None or site.streams is None:
        return built
    rasters, lines, summary = streams.network(built, site.streams, work_of(call))
    meta = {**built.metadata, **{f"river_network_{k}": str(v) for k, v in summary.items()}}
    return replace(built, rasters={**built.rasters, **rasters}, network=lines, metadata=meta)


def _warn_cut_catchment(site: SiteOptions, built: Site, source: str) -> None:
    """Warn when ground outside the DEM may drain to the outlet.

    Parameters
    ----------
    site : SiteOptions
        Options of the domain, from `[site]`.
    built : Site
        Site built on the DEM, from `pipeline.site.site_on`.
    source : str
        Name of the first source of [data.dem].
    """
    inflow = built.metadata.get("catch_edge_inflow")
    sill = float(built.metadata.get("catch_edge_sill_m", "inf"))
    if inflow is not None:
        why = f"the catchment reaches the edge of the DEM (cells per side: {inflow})"
    elif sill <= site.dem_limits.edge_sill:
        why = f"a stream leaves the DEM behind a divide of {sill:.1f} m and may be of the catchment"
    else:
        return
    if site.bbox is not None:
        remedy = "Widen site.bbox"
    elif source in ("file", "url"):
        remedy = "Give a larger DEM"
    else:
        remedy = "Raise site.dem_window.outlet_reach"
    area = float(built.metadata["catch_area"])
    warn(f"{why}, so its area, {area:.2f} km2, may be too small. {remedy}")


def site_of(site: SiteOptions, data, call: Call) -> Site:
    """The site of the run, its terrain products kept in the product store of the project.

    Parameters
    ----------
    site : SiteOptions
        Options of the domain, from `[site]`.
    data : DataOptions
        Data of the project, from `[data]`.
    call : Call
        Bounds of the run.

    Returns
    -------
    Site
        Site of the run, a bare rectangle without a DEM, see `refuse_no_dem`.
    """
    site = with_polygon_file(site, call)
    dem = None if site.synthetic is not None else dem_of(data, site, call)
    if dem is None and site.synthetic is None:
        built = bare_box(site)
    elif dem is None:
        built = site_on(site, None, "raw", call)
    else:
        built = site_on(site, dem.rasters[0], dem.state, call)
        built = replace(built, files=dem.files, provenance=dem.provenance)
        _warn_cut_catchment(site, built, data.dem.sources[0].source)
    return replace(built, name=site.name or built.name)
