"""Build domain artifacts directly from a DEM extent.

Purpose
-------
Support ``catch_def='dem'`` mode, where the DEM itself defines the model
domain and no watershed delineation is required, and ``catch_def='bbox'``,
where the domain is a rectangle cut from the DEM by :func:`crop_dem_to_bbox`.

Produced artifacts
------------------
Canonical watershed/domain polygons plus copied DEM support, all aligned with
the same path contracts as delineated workflows.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

import geopandas as gpd
import numpy as np
import rasterio
from rasterio.features import shapes
from shapely.geometry import box, shape
from shapely.ops import unary_union

from hydromodpy.catchment.algorithms.geographic_paths import GeographicPaths
from hydromodpy.core.fields.nodata import valid_cells
from hydromodpy.core.io.crs import crs_text, ensure_crs
from hydromodpy.core.io.raster_io import write_band

BBOX_DEM_FILENAME = "dem_bbox.tif"
"""Name of the DEM cut to the rectangle of ``kind = "bbox"``, in the folder of the flow products."""

POLYGON_DEM_FILENAME = "dem_polygon_box.tif"
"""Name of the DEM cut to the domain box of ``kind = "from_polyg_shp"``, in the same folder."""


def crop_dem_to_bbox(
    dem_path: str | Path,
    bbox: tuple[float, float, float, float],
    out_path: str | Path,
    *,
    bbox_crs: str | None,
    within_dem: bool = False,
) -> str:
    """Cut the DEM to a rectangle and return the path of the cut.

    The rectangle is ``(xmin, ymin, xmax, ymax)`` in *bbox_crs*, the CRS of the
    project, read in the CRS of the DEM when the two differ. Its edges move out
    to the nearest pixel edge, so the cut keeps the pixels of the DEM as they
    are. A rectangle that reaches past the DEM is refused, because the domain
    would then be smaller than the one the document asks for. With
    *within_dem*, the rectangle is a working box: it is cut back to the DEM,
    and a box that holds the whole DEM returns the DEM path unchanged.
    """
    from rasterio.crs import CRS
    from rasterio.warp import transform_bounds
    from rasterio.windows import Window

    with rasterio.open(str(dem_path)) as src:
        xmin, ymin, xmax, ymax = bbox
        if (
            bbox_crs is not None
            and src.crs is not None
            and src.crs != CRS.from_user_input(bbox_crs)
        ):
            xmin, ymin, xmax, ymax = transform_bounds(bbox_crs, src.crs, xmin, ymin, xmax, ymax)
        transform = src.transform
        res_x, res_y = float(transform.a), float(-transform.e)
        col_off = math.floor((xmin - transform.c) / res_x + 1e-9)
        col_end = math.ceil((xmax - transform.c) / res_x - 1e-9)
        row_off = math.floor((transform.f - ymax) / res_y + 1e-9)
        row_end = math.ceil((transform.f - ymin) / res_y - 1e-9)
        if within_dem:
            col_off, row_off = max(col_off, 0), max(row_off, 0)
            col_end, row_end = min(col_end, src.width), min(row_end, src.height)
            if (col_off, row_off, col_end, row_end) == (0, 0, src.width, src.height):
                return str(dem_path)
        if (
            col_off < 0
            or row_off < 0
            or col_end > src.width
            or row_end > src.height
            or col_end <= col_off
            or row_end <= row_off
        ):
            left, bottom, right, top = src.bounds
            raise ValueError(
                f"geographic.catchment: the rectangle ({xmin:.0f}, {ymin:.0f}, {xmax:.0f}, "
                f"{ymax:.0f}) reaches past the DEM {Path(dem_path).name}, which covers "
                f"({left:.0f}, {bottom:.0f}, {right:.0f}, {top:.0f}). Give a rectangle "
                "inside the DEM, or a larger DEM."
            )
        window = Window(col_off, row_off, col_end - col_off, row_end - row_off)
        values = src.read(1, window=window)
        profile = src.profile.copy()
        profile.update(
            width=int(window.width),
            height=int(window.height),
            transform=src.window_transform(window),
        )
        # A tiled profile needs blocks that fit the cut; the cut is small.
        for key in ("blockxsize", "blockysize", "tiled"):
            profile.pop(key, None)
    write_band(out_path, values, profile)
    return str(out_path)


@dataclass(frozen=True)
class DirectDemDomainProducts:
    """Artifacts produced when the model domain comes directly from a DEM."""

    watershed_shp: str
    watershed_buff_shp: str
    watershed_box_shp: str
    watershed_box_buff_shp: str
    watershed_box_buff_dem: str
    domain_area_km2: float


def _write_raster_copy(
    *,
    src_path: str | Path,
    dst_path: str | Path,
    crs_project: str | None,
) -> None:
    """Copy one raster to the canonical output location and normalize CRS metadata."""
    with rasterio.open(str(src_path)) as src:
        profile = src.profile.copy()
        data = src.read(1)
    write_band(dst_path, data, profile, crs=crs_project)


def build_direct_dem_domain(
    *,
    dem_path: str | Path,
    paths: GeographicPaths,
    crs_project: str | None = None,
) -> DirectDemDomainProducts:
    """Build canonical domain artifacts directly from one DEM input.

    Outputs are intentionally compatible with the V2 domain runner:
    - ``watershed.shp`` is the polygonized raster footprint of valid DEM cells,
    - ``watershed_buff.shp`` is identical in ``dem`` mode,
    - ``watershed_box.shp`` and ``watershed_box_buff.shp`` are the raster bounds,
    - ``watershed_box_buff_dem.tif`` is the normalized DEM copy used by domain code.
    """
    dem_path = Path(dem_path)
    with rasterio.open(str(dem_path)) as src:
        values = np.asarray(src.read(1), dtype=float)
        nodata = src.nodata
        transform = src.transform
        raster_bounds = src.bounds
        src_crs = crs_text(src.crs)

    valid_mask = valid_cells(values, nodata)
    if not np.any(valid_mask):
        raise ValueError("DEM mode requires at least one valid cell in dem_path")

    footprint_parts = [
        shape(geom)
        for geom, value in shapes(
            valid_mask.astype(np.uint8),
            mask=valid_mask,
            transform=transform,
        )
        if int(value) == 1
    ]
    if not footprint_parts:
        raise ValueError("Unable to build domain footprint from DEM valid cells")

    footprint = unary_union(footprint_parts)
    target_crs = crs_project or src_crs

    watershed_gdf = gpd.GeoDataFrame(
        data={"id": [1]},
        geometry=[footprint],
        crs=src_crs,
    )
    watershed_gdf.to_file(paths.watershed_shp)
    ensure_crs(paths.watershed_shp, target_crs)

    watershed_buff_path = Path(paths.geographic_path) / "watershed_buff.shp"
    watershed_gdf.to_file(str(watershed_buff_path))
    ensure_crs(watershed_buff_path, target_crs)

    raster_box = box(
        float(raster_bounds.left),
        float(raster_bounds.bottom),
        float(raster_bounds.right),
        float(raster_bounds.top),
    )
    box_gdf = gpd.GeoDataFrame(
        data={"id": [1]},
        geometry=[raster_box],
        crs=src_crs,
    )
    box_gdf.to_file(paths.watershed_box_shp)
    ensure_crs(paths.watershed_box_shp, target_crs)
    box_gdf.to_file(paths.box_buff)
    ensure_crs(paths.box_buff, target_crs)

    _write_raster_copy(
        src_path=dem_path,
        dst_path=paths.watershed_box_buff_dem,
        crs_project=target_crs,
    )

    return DirectDemDomainProducts(
        watershed_shp=paths.watershed_shp,
        watershed_buff_shp=str(watershed_buff_path),
        watershed_box_shp=paths.watershed_box_shp,
        watershed_box_buff_shp=paths.box_buff,
        watershed_box_buff_dem=paths.watershed_box_buff_dem,
        domain_area_km2=float(footprint.area / 1_000_000.0),
    )
