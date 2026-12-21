"""The site step of a run: the DEM of [data.dem], the terrain engine, the river network.

The DEM is asked over the box the catchment declares, the
engine conditions it and delineates the domain, then the network is traced on it. A second
pass on a corrected ground (`pipeline/ground.py`) rebuilds the site the same way, through
`site_on`.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from hydromodpy.call import Call, OutOfBounds, require_path
from hydromodpy.data import SOURCES
from hydromodpy.data.dem import DemRgeAlti
from hydromodpy.data.source import Request
from hydromodpy.errors import ConfigError, NotFoundError
from hydromodpy.registry import with_plugins
from hydromodpy.terrain import TERRAIN_ENGINES, streams
from hydromodpy.terrain.delineate import build_site, polygon_catchment, raw_buffer_distance
from hydromodpy.terrain.dem import Raster, Site
from hydromodpy.terrain.site import GeographicOptions

EDGE_MARGIN_M = 500.0
"""Margin around a declared box or polygon, so its edges fall inside the DEM asked."""
BOOTSTRAP_HALF_SIDE_M = 30_000.0
"""Half side of the square asked around an outlet, whose catchment is not known yet."""
DOWNLOAD_CRS = "EPSG:2154"


def dem_extent(geographic: GeographicOptions, source: str, resolution_m: float | None) -> tuple:
    """`(bbox, crs)` a DEM download is asked over, from the catchment the project declares."""
    catch = geographic.catchment
    crs = geographic.crs_project or DOWNLOAD_CRS
    if catch.kind == "bbox":
        m = EDGE_MARGIN_M
        return (catch.xmin - m, catch.ymin - m, catch.xmax + m, catch.ymax + m), crs
    if catch.kind == "from_polyg_shp":
        shape, _ = polygon_catchment(catch, crs)
        margin = EDGE_MARGIN_M + raw_buffer_distance(shape, catch.buff_area)
        x0, y0, x1, y1 = (float(v) for v in shape.bounds)
        return (x0 - margin, y0 - margin, x1 + margin, y1 + margin), crs
    if catch.kind != "from_outlet_coord":
        raise ConfigError(
            f"[data.dem] source {source!r} downloads the DEM over the domain, and "
            f"geographic.catchment.kind = {catch.kind!r} gives none. Give an outlet "
            '(kind = "from_outlet_coord"), a polygon (kind = "from_polyg_shp") or a '
            'rectangle (kind = "bbox"), or a file source for kind = "dem"',
            code="E101",
        )
    if source == "rgealti" and resolution_m == 1.0:
        raise ConfigError(
            "[data.dem] rgealti at resolution_m = 1 cannot bootstrap the project: the "
            f"{2 * BOOTSTRAP_HALF_SIDE_M / 1000:.0f} km box around the outlet would need "
            "billions of pixels. Give a polygon or a rectangle in [geographic.catchment], "
            "use resolution_m = 5, or give a file source",
            code="E101",
        )
    h, x, y = BOOTSTRAP_HALF_SIDE_M, float(catch.x_outlet), float(catch.y_outlet)
    return (x - h, y - h, x + h, y + h), DOWNLOAD_CRS


def dem_of(data, geographic: GeographicOptions, call: Call) -> tuple[Raster, str] | None:
    """The DEM raster of the first source of [data.dem] and its state, None without the section."""
    if data.dem is None:
        return None
    spec = data.dem.sources[0]
    # only the RGE ALTI source asks a resolution; the other DEM sources read what they find
    resolution_m = spec.resolution_m if isinstance(spec, DemRgeAlti) else None
    bbox, crs = (None, None)
    if spec.source not in ("file", "url"):
        bbox, crs = dem_extent(geographic, spec.source, resolution_m)
    request = Request(variable="dem", folder=call.data_root / "data" / "dem", bbox=bbox, crs=crs)
    loaded = with_plugins("data.source", SOURCES)[f"dem_{spec.source}"](spec, request, call)
    return loaded.rasters[0], loaded.state


def project_file(path: Path | str, call: Call, key: str) -> Path:
    """A file the project names, read from the project folder when relative, inside the roots."""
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


def with_polygon_file(geographic: GeographicOptions, call: Call) -> GeographicOptions:
    """The options with the polygon file of the catchment read from the project folder."""
    catch = geographic.catchment
    if catch is None or catch.kind != "from_polyg_shp":
        return geographic
    path = project_file(catch.polyg_shp_path, call, "geographic.catchment.polyg_shp_path")
    catch = catch.model_copy(update={"polyg_shp_path": path})
    return geographic.model_copy(update={"catchment": catch})


def work_of(call: Call) -> Path:
    """The terrain work folder of the project, where the engine writes its products."""
    work = call.root / ".hmp" / "terrain"
    work.mkdir(parents=True, exist_ok=True)
    return work


def site_on(geographic: GeographicOptions, dem: Raster | None, state: str, call: Call) -> Site:
    """The site built on one DEM (`state` = "raw" or "conditioned"), with its river network."""
    engines = with_plugins("terrain.engine", TERRAIN_ENGINES)
    if geographic.terrain_engine not in engines:
        raise ConfigError(
            f"[geographic] terrain_engine {geographic.terrain_engine!r} is not one of "
            f"{sorted(engines)}, pick one or install its plugin",
            code="E101",
        )
    site = build_site(
        geographic, dem, engines[geographic.terrain_engine], work_of(call), state, store=call.root
    )
    # the ground step re-delineates on a corrected DEM with the state of the first pass
    site = replace(site, metadata={**site.metadata, "dem_state": state})
    if geographic.source_mode == "synthetic" or not geographic.river_network.enabled:
        return site
    rasters, lines, summary = streams.network(site, geographic.river_network, work_of(call))
    meta = {**site.metadata, **{f"river_network_{k}": str(v) for k, v in summary.items()}}
    return replace(site, rasters={**site.rasters, **rasters}, network=lines, metadata=meta)


def site_of(geographic: GeographicOptions, data, call: Call) -> Site:
    """The site of the run, its terrain products kept in the product store of the project."""
    geographic = with_polygon_file(geographic, call)
    dem, state = None, "raw"
    if geographic.source_mode == "standard":
        dem, state = dem_of(data, geographic, call) or (None, "raw")
    return site_on(geographic, dem, state, call)
