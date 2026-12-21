"""The mask file of a source entry: its polygon and the CRS it is written in.

A vector mask gives the union of its features. A raster mask gives the convex hull of its
valid cells, because the footprint of a catchment raster is a box around the catchment.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np

from hydromodpy.errors import DataError, NotFoundError


def read_mask(path: Path | str) -> tuple[Any, str]:
    """The polygon of a mask file and its CRS: the union of its features for a vector, the
    convex hull of its valid cells for a raster."""
    file = Path(path)
    if not file.is_file():
        raise NotFoundError(f"mask file {file} does not exist. Give an existing file", code="E211")
    suffix = file.suffix.lower()
    if suffix in (".shp", ".gpkg", ".geojson"):
        import geopandas as gpd

        frame = gpd.read_file(file)
        if frame.empty:
            raise DataError(f"mask file {file} holds no polygon. Give a mask with one", code="E201")
        shape, crs = frame.geometry.union_all(), frame.crs
    elif suffix in (".tif", ".tiff"):
        shape, crs = _raster_hull(file)
    else:
        raise DataError(
            f"mask format {suffix!r} is not a vector (shp, gpkg, geojson) or raster (tif) format. "
            "Give a vector or raster mask",
            code="E201",
        )
    if crs is None:
        raise DataError(f"mask {file} declares no CRS, so its shape means nothing", code="E201")
    return shape, str(crs)


def _raster_hull(path: Path) -> tuple[Any, Any]:
    """The convex hull of the valid cells of a raster mask, and its CRS.

    A catchment mask is 1 on the catchment and no-data elsewhere, so its footprint and its
    catchment are not the same box: on a 10x10 mask whose valid region is the central 4x4,
    the hull is the central 4x4, not the whole raster.
    """
    import rasterio
    from rasterio.features import shapes
    from shapely.geometry import shape
    from shapely.ops import unary_union

    with rasterio.open(str(path)) as src:
        data = src.read(1)
        # The GDAL mask knows a NaN no-data value. Without a no-data value, 0 is outside.
        valid = src.read_masks(1) > 0 if src.nodata is not None else np.isfinite(data) & (data != 0)
        geoms = [
            shape(geom)
            for geom, value in shapes(valid.astype("uint8"), transform=src.transform)
            if value == 1
        ]
        crs = src.crs
    if not geoms:
        raise DataError(
            f"raster mask {path} holds no valid cell. Give a mask with one", code="E201"
        )
    return unary_union(geoms).convex_hull, crs
