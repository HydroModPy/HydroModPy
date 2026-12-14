"""Resolve the DEM raster file from ``[[data.dem.sources]]``.

The geographic delineation pipeline needs a concrete DEM file path before any
data variable runs. A user declares the DEM under ``[[data.dem.sources]]``
(with source = "file", source = "url", or an API provider such as
"bdalti" or "rgealti").

Resolution order:
- The first source in ``[[data.dem.sources]]`` that yields a valid DEM file wins.
- A ``file`` source resolves ``path`` against the project root.
- A ``url`` source downloads and caches the remote raster.
- An API source (e.g. ``bdalti``) is asked over the domain the catchment gives:
  the rectangle of ``kind = "bbox"``, the polygon of ``kind = "from_polyg_shp"``
  grown by its buffer, or a square 60 km wide around the outlet of
  ``kind = "from_outlet_coord"``.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from hydromodpy.core.exceptions import ConfigError
from hydromodpy.core.runtime.bounds import Bounds
from hydromodpy.data.common.geometry import require_declared_crs
from hydromodpy.data.contracts.file_record import FileRecord
from hydromodpy.data.source.port import Extent, FetchRequest, fetch_within
from hydromodpy.data.source.registry import build_from_section, data_sources
from hydromodpy.schema.job.inputset import InputState

_BOOTSTRAP_BUFFER_M = 30_000
"""Half width of the square asked around an outlet, whose catchment is not known yet."""

_EDGE_MARGIN_M = 500.0
"""Margin added around a polygon or a rectangle, so the domain edges fall inside the download."""

_DOWNLOAD_CRS = "EPSG:2154"
"""CRS of the outlet coordinates when the document names no crs_project."""


def resolve_dem(
    cfg: Any,
    *,
    data_dir: Path | str | None = None,
    bounds: Bounds | None = None,
) -> FileRecord | None:
    """Resolve a concrete DEM raster as a :class:`FileRecord` from ``[[data.dem.sources]]``.

    The first declared DEM source that yields a usable raster is returned.
    ``None`` when the configuration declares no source at all: the caller then
    resolves the DEM through the geographic runtime instead. Does not mutate
    the configuration.
    """
    data_cfg = getattr(cfg, "data", None) if not isinstance(cfg, Mapping) else cfg.get("data")
    if data_cfg is None:
        return None
    dem_cfg = (
        getattr(data_cfg, "dem", None) if not isinstance(data_cfg, Mapping) else data_cfg.get("dem")
    )
    if dem_cfg is None:
        return None

    sources = (
        getattr(dem_cfg, "sources", None)
        if not isinstance(dem_cfg, Mapping)
        else dem_cfg.get("sources")
    )
    if not sources:
        return None

    config_dir: Path | None = None
    if hasattr(cfg, "workspace") and getattr(cfg.workspace, "project_root", None):
        config_dir = Path(cfg.workspace.project_root)
    elif isinstance(cfg, Mapping) and cfg.get("workspace", {}).get("project_root"):
        config_dir = Path(cfg["workspace"]["project_root"])
    elif hasattr(cfg, "source_path") and cfg.source_path:
        config_dir = Path(cfg.source_path).resolve().parent
    else:
        config_dir = Path.cwd()

    output_dir = Path(data_dir) / "dem" if data_dir is not None else None

    for source_cfg in sources:
        source_kind = str(
            getattr(source_cfg, "source", "")
            or (source_cfg.get("source", "") if isinstance(source_cfg, Mapping) else "")
        ).strip()

        if source_kind == "file":
            record = _resolve_file_source(source_cfg, config_dir=config_dir, bounds=bounds)
            if record is not None:
                require_dem_crs(record.path)
                return record
        elif source_kind in data_sources.names("dem"):
            record = _resolve_registered_source(
                source_cfg,
                source_kind=source_kind,
                cfg=cfg,
                output_dir=output_dir,
                bounds=bounds,
            )
            if record is not None:
                require_dem_crs(record.path)
                return record

    raise ConfigError("[data.dem.sources] did not resolve to a DEM file.")


def _resolve_file_source(
    source_cfg: Any,
    *,
    config_dir: Path,
    bounds: Bounds | None,
) -> FileRecord | None:
    raw_path = (
        getattr(source_cfg, "path", None)
        if not isinstance(source_cfg, Mapping)
        else source_cfg.get("path")
    )
    if not raw_path:
        return None
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = (config_dir / candidate).resolve()
    if not candidate.exists():
        raise FileNotFoundError(f"[data.dem] file source path not found: {candidate}")
    if candidate.is_dir():
        from hydromodpy.data.variables.dem.custom import _find_dem_file_in_dir

        candidate = _find_dem_file_in_dir(candidate)
    if bounds is not None:
        bounds.require_path(candidate, why="the DEM the [data.dem.sources] entry names")
    return FileRecord.of(candidate, state=_state_of(source_cfg), origin="file")


def _resolve_registered_source(
    source_cfg: Any,
    *,
    source_kind: str,
    cfg: Any,
    output_dir: Path | None,
    bounds: Bounds | None,
) -> FileRecord:
    if output_dir is None:
        raise ConfigError(
            f"[data.dem] source {source_kind!r} downloads a DEM and has no data folder to put "
            "it in. Run it from a workspace or a project, whose data/ folder holds the cache."
        )
    source_cls = data_sources.get("dem", source_kind)
    source = build_from_section(source_cls, source_cfg)

    selectors = getattr(source, "selectors", ())
    extent: Extent | None = None
    if "extent" in selectors or getattr(source, "requires_extent", False):
        extent = _download_extent(cfg, source_kind=source_kind, source_cfg=source_cfg)

    output_dir.mkdir(parents=True, exist_ok=True)
    request = FetchRequest(
        out_dir=Path(output_dir),
        extent=extent,
        bounds=bounds if bounds is not None else Bounds(),
    )
    result = fetch_within(source, request)
    if not result.files:
        raise ConfigError(f"[data.dem] source {source_kind!r} did not produce any DEM file.")
    record = result.files[0]
    state = "raw" if source_kind != "url" else _state_of(source_cfg)
    return FileRecord(
        record.path,
        record.sha256,
        state=state,
        nodata=record.nodata,
        origin=record.origin,
    )


def _field(section: Any, name: str) -> Any:
    """Read *name* off a section given as a model or as a mapping."""
    if section is None:
        return None
    if isinstance(section, Mapping):
        return section.get(name)
    return getattr(section, name, None)


def _download_extent(cfg: Any, *, source_kind: str, source_cfg: Any) -> Extent:
    """Return the extent a DEM provider is asked over, from the catchment the document gives.

    A rectangle (``kind = "bbox"``) is asked as it is, plus a margin of
    :data:`_EDGE_MARGIN_M` so its edges fall inside the download. A polygon
    (``kind = "from_polyg_shp"``) is asked over its box plus the buffer the
    domain draws around it (``buff_area``) and the same margin, because the
    domain box is the polygon box grown by that buffer. An outlet keeps the
    square of :data:`_BOOTSTRAP_BUFFER_M` around it, since its catchment is not
    known before the DEM is.
    """
    geo_cfg = _field(cfg, "geographic")
    catchment = _field(geo_cfg, "catchment")
    kind = _field(catchment, "kind")
    crs = str(_field(geo_cfg, "crs_project") or _DOWNLOAD_CRS)
    if kind == "bbox":
        return Extent(
            xmin=float(_field(catchment, "xmin")) - _EDGE_MARGIN_M,
            ymin=float(_field(catchment, "ymin")) - _EDGE_MARGIN_M,
            xmax=float(_field(catchment, "xmax")) + _EDGE_MARGIN_M,
            ymax=float(_field(catchment, "ymax")) + _EDGE_MARGIN_M,
            crs=crs,
        )
    if kind == "from_polyg_shp":
        return _polygon_extent(
            Path(_field(catchment, "polyg_shp_path")),
            buff_area=_field(catchment, "buff_area"),
            crs=crs,
        )
    x_out = _field(geo_cfg, "x_outlet") or _field(catchment, "x_outlet")
    y_out = _field(geo_cfg, "y_outlet") or _field(catchment, "y_outlet")
    if x_out is None or y_out is None:
        raise ConfigError(
            f"[data.dem] source {source_kind!r} downloads the DEM over the domain, and "
            f"geographic.catchment.kind = {kind!r} gives none. Give an outlet "
            '(kind = "from_outlet_coord"), a polygon (kind = "from_polyg_shp") or a '
            'rectangle (kind = "bbox"), or a file source for kind = "dem".'
        )
    resolution_m = _field(source_cfg, "resolution_m")
    if source_kind == "rgealti" and resolution_m is not None and float(resolution_m) == 1.0:
        raise ValueError(
            "[data.dem] rgealti at resolution_m = 1 cannot bootstrap the project: the "
            f"{2 * _BOOTSTRAP_BUFFER_M / 1000:.0f} km box around the outlet would need "
            "billions of pixels. The 1 m grid is for an explicit extent (a polygon or a "
            "rectangle in [geographic.catchment], or `hmp data get`). Use resolution_m = 5, "
            "or give a file source."
        )
    return Extent(
        xmin=float(x_out) - _BOOTSTRAP_BUFFER_M,
        ymin=float(y_out) - _BOOTSTRAP_BUFFER_M,
        xmax=float(x_out) + _BOOTSTRAP_BUFFER_M,
        ymax=float(y_out) + _BOOTSTRAP_BUFFER_M,
        crs=_DOWNLOAD_CRS,
    )


def _polygon_extent(path: Path, *, buff_area: Any, crs: str) -> Extent:
    """Return the box of the polygon in *crs*, grown by its domain buffer and the edge margin."""
    import geopandas as gpd

    from hydromodpy.catchment.algorithms.catchment_domain import buffer_distance_m
    from hydromodpy.data.common.source_extent import mask_geometry

    geometry, mask_crs = mask_geometry(path)
    projected = gpd.GeoSeries([geometry], crs=mask_crs).to_crs(crs).iloc[0]
    margin = _EDGE_MARGIN_M
    if buff_area is not None:
        margin += buffer_distance_m(projected, buff_area)
    xmin, ymin, xmax, ymax = (float(v) for v in projected.bounds)
    return Extent(
        xmin=xmin - margin, ymin=ymin - margin, xmax=xmax + margin, ymax=ymax + margin, crs=crs
    )


def _state_of(source_cfg: Any) -> InputState:
    """Read the declared input state of a DEM source, raw when it says none."""
    if isinstance(source_cfg, Mapping):
        value = source_cfg.get("state")
    else:
        value = getattr(source_cfg, "state", None)
    return value if value is not None else "raw"


def require_dem_crs(path: Path | str) -> None:
    """Refuse a DEM raster that declares no CRS, before the terrain tools read it.

    The catchment is cut out of the DEM file before any data variable runs,
    and the terrain engine stops on such a file with no word on the cause.
    Only the formats rasterio opens as a georeferenced grid are looked at;
    any other file is left to the step that reads it.
    """
    path = Path(path)
    if path.suffix.strip().lower() not in (".tif", ".tiff", ".asc") or not path.is_file():
        return
    import rasterio

    try:
        with rasterio.open(str(path)) as src:
            crs = src.crs
    except rasterio.errors.RasterioError:
        return
    require_declared_crs(crs, path=path, variable="dem")
