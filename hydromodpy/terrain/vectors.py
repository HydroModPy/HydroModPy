"""Vector and raster exchange on a grid, on rasterio and shapely alone."""

from __future__ import annotations

import math

import numpy as np

from hydromodpy.errors import TerrainError
from hydromodpy.terrain.dem import DEM_NODATA, Raster

BURNABLE = ("Point", "MultiPoint", "LineString", "MultiLineString", "Polygon", "MultiPolygon")
"""The geometry kinds a burn accepts."""

LINE_KINDS = ("LineString", "MultiLineString")
"""The kinds burned with the all-touched rule."""


def rasterize(features, field: str | None, base: Raster) -> Raster:
    """Burn the features on the grid of `base`: `field` values, or 1..n when None, as
    float64 with NaN where no feature falls. Other geometry kinds are refused, and so is
    a mix of lines with points or polygons, which would burn them all-touched.
    """
    from rasterio.features import rasterize as burn
    from rasterio.transform import Affine

    kinds = set(features.geometry.geom_type)
    if not kinds <= set(BURNABLE):
        raise TerrainError(
            f"cannot rasterize a {sorted(kinds - set(BURNABLE))[0]}. Give points, lines or polygons",
            code="E1003",
        )
    lines = kinds.intersection(LINE_KINDS)
    if lines and kinds != lines:
        raise TerrainError(
            "cannot burn lines together with points or polygons in one raster: a line "
            "burns every cell it crosses and the others only the cells whose centre they "
            "cover. Burn them in two rasters",
            code="E1003",
        )
    if field is None:
        values = np.arange(1, len(features) + 1, dtype=np.float64)
    else:
        values = np.asarray(features[field], dtype=np.float64)
    shapes = list(zip(features.geometry, values, strict=True))
    # a cell is a river cell when the line crosses it, not only when its centre is on it;
    # polygons and points keep the cell-centre rule
    out = burn(
        shapes,
        out_shape=base.shape,
        transform=Affine(*base.transform),
        fill=np.nan,
        all_touched=bool(lines),
    )
    return Raster(out, base.transform, base.crs, None)


def clip_raster(raster: Raster, polygon, maintain_dimensions: bool) -> Raster:
    """The raster cut by a shapely polygon: no value outside it."""
    from rasterio.features import geometry_mask
    from rasterio.transform import Affine

    a, _, c, _, e, f = raster.transform
    rows, cols = raster.shape
    if maintain_dimensions:
        r0, r1, c0, c1 = 0, rows, 0, cols
    else:
        xmin, ymin, xmax, ymax = polygon.bounds
        c0 = max(math.floor((xmin - c) / a), 0)
        c1 = min(math.ceil((xmax - c) / a), cols)
        r0 = max(math.floor((f - ymax) / -e), 0)
        r1 = min(math.ceil((f - ymin) / -e), rows)
    window = Affine(a, 0.0, c + c0 * a, 0.0, e, f + r0 * e)
    inside = geometry_mask([polygon], out_shape=(r1 - r0, c1 - c0), transform=window, invert=True)
    values = raster.values[r0:r1, c0:c1]
    valid = np.isfinite(values) if values.dtype.kind == "f" else np.ones(values.shape, bool)
    if raster.nodata is not None:
        valid &= values != raster.nodata
    nodata = raster.nodata if raster.nodata is not None else DEM_NODATA
    out = np.where(inside & valid, values, nodata).astype(values.dtype)
    return Raster(out, tuple(window)[:6], raster.crs, nodata)


def clip_lines(lines, polygon):
    """The lines cut by a shapely polygon, empties dropped, CRS kept."""
    import geopandas as gpd

    cut = lines.geometry.intersection(polygon)
    frame = gpd.GeoDataFrame(geometry=cut[~cut.is_empty], crs=lines.crs)
    return frame.reset_index(drop=True)


def polygon_to_lines(polygon, crs):
    """The outline of a shapely polygon as lines, one row per ring, in `crs`."""
    import geopandas as gpd

    if polygon.geom_type == "Polygon":
        rings = [polygon.boundary]
    else:
        rings = [part.boundary for part in polygon.geoms]
    return gpd.GeoDataFrame(geometry=[r for r in rings if not r.is_empty], crs=crs)
