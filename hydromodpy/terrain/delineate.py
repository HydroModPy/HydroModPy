"""Cut the catchment of an outlet from a DEM, the way HydroModPy 2 did.

The DEM is corrected (breach or fill), drained with D8 and accumulated on the whole raster.
The outlet moves onto the largest accumulation of its window, the watershed is cut from the
pointer, and the site is the raw DEM cropped to the box of the watershed plus a buffer.
Stream network, Strahler order and the other products belong to a later step.
"""

from __future__ import annotations

import math
import re
from pathlib import Path

import numpy as np

from hydromodpy.errors import TerrainError
from hydromodpy.terrain import whitebox
from hydromodpy.terrain.dem import Site, read_dem
from hydromodpy.terrain.site import CatchmentOptions
from hydromodpy.units import read_si

# First cell count whose float32 natural log equals its successor's. A snap window that
# reaches it is ranked on the raw counts, because the log cannot tell neighbours apart.
LN_FLOAT32_COLLISION_COUNT = 1_049_558
BUFFER_QUAD_SEGS = 16  # segments per quarter circle of a buffer
SQRT_AREA_FORM = re.compile(r"^\s*([0-9]*\.?[0-9]+)\s*%\s*of\s*sqrt\(\s*area\s*\)\s*$", re.I)


def buffer_distance(outline: object, buff_area: str | float, resolution: float) -> float:
    """Buffer distance in m, on a multiple of the DEM resolution (at least one cell).

    "10% of sqrt(area)" is 10 % of the square root of the area in km2, in km. "10%" is an
    area increase of 10 %. A number or a text with a length unit is a distance.
    """
    if isinstance(buff_area, str) and (form := SQRT_AREA_FORM.match(buff_area)):
        area_km2 = float(outline.area) / 1e6  # type: ignore[attr-defined]
        raw = float(int(round(math.sqrt(area_km2) * float(form.group(1)) / 100.0 * 1000.0)))
    elif isinstance(buff_area, str) and buff_area.strip().endswith("%"):
        raw = _distance_for_area_increase(outline, float(buff_area.strip()[:-1]) / 100.0)
    else:
        raw = read_si(buff_area, "length")
    if not raw > 0.0:
        raise TerrainError(
            f"buff_area {buff_area!r} gives a distance of {raw} m. Use a positive one", code="E1003"
        )
    lower = math.floor(raw / resolution) * resolution
    upper = math.ceil(raw / resolution) * resolution
    nearest = lower if abs(lower - raw) <= abs(upper - raw) else upper  # a tie goes down
    return max(nearest, resolution)


def _distance_for_area_increase(outline: object, fraction: float) -> float:
    """Distance whose buffer covers (1 + fraction) times the area of the outline."""
    from scipy.optimize import brentq

    area = float(outline.area)  # type: ignore[attr-defined]
    if not area > 0.0 or not fraction > 0.0:
        raise TerrainError(
            "an area increase needs a catchment area and a share above 0", code="E1003"
        )

    def excess(distance: float) -> float:
        buffered = outline.buffer(distance, quad_segs=BUFFER_QUAD_SEGS)  # type: ignore[attr-defined]
        return float(buffered.area) / area - 1.0 - fraction

    # The disk is the worst case of the Brunn-Minkowski bound, so this brackets the root.
    upper = math.sqrt((1.0 + fraction) * area / math.pi) - math.sqrt(area / math.pi)
    for _ in range(10):
        if excess(upper) >= 0.0:
            return float(brentq(excess, 0.0, upper, xtol=0.01))
        upper *= 1.01
    raise TerrainError("no buffer distance gives the area increase asked for", code="E1002")


def outline_of(mask: np.ndarray, transform: tuple[float, ...]) -> object:
    """The polygon of the True cells of a mask, pixel edges, holes kept."""
    from rasterio import features
    from rasterio.transform import Affine
    from shapely.geometry import shape
    from shapely.ops import unary_union

    parts = features.shapes(mask.astype(np.uint8), mask=mask, transform=Affine(*transform))
    return unary_union([shape(geometry) for geometry, _ in parts])


def snap_window_needs_counts(
    accum: np.ndarray, transform: tuple[float, ...], xy: tuple[float, float], distance: float
) -> bool:
    """True when the window of the snap holds an accumulation the float32 log cannot rank."""
    from rasterio.transform import Affine
    from rasterio.windows import Window, from_bounds

    dx = abs(transform[0])
    pad = max(dx, abs(transform[4]))
    x, y = xy
    window = from_bounds(
        x - distance - pad,
        y - distance - pad,
        x + distance + pad,
        y + distance + pad,
        transform=Affine(*transform),
    )
    window = window.round_offsets().round_lengths()
    rows, cols = accum.shape
    window = window.intersection(Window(0, 0, cols, rows))
    rs, cs = window.toslices()
    values = accum[rs, cs]
    values = values[values != whitebox.NODATA]
    return bool(values.size) and float(values.max()) >= math.log(LN_FLOAT32_COLLISION_COUNT)


def catchment_site(dem_path: Path, options: CatchmentOptions, correction: str, work: Path) -> Site:
    """The site of the catchment of an outlet, or of the whole DEM."""
    import rasterio
    from shapely.geometry import box

    dem, transform, crs, nodata = read_dem(dem_path)
    dx, dy = transform[0], -transform[4]
    rows, cols = dem.shape
    xmin, ymax = transform[2], transform[5]
    name = dem_path.stem
    if options.kind == "whole_dem":
        outline = box(xmin, ymax - rows * dy, xmin + cols * dx, ymax)
        return Site(dem, xmin, ymax, dx, dy, crs, nodata, outline, None, name)
    if options.x_outlet is None or options.y_outlet is None:
        raise TerrainError(
            "[geographic.catchment] x_outlet and y_outlet are needed for kind = 'from_outlet_coord'. "
            "Give both",
            code="E1003",
        )
    with rasterio.open(dem_path) as src:
        dtype = src.dtypes[0]
    engine = {"breach": whitebox.breach, "fill": whitebox.fill}
    if correction not in engine:
        raise TerrainError(
            f"dem_correc_type {correction!r} is not breach or fill. Pick one", code="E1003"
        )
    corrected = engine[correction](dem, transform, nodata, work, dtype)
    pointer = whitebox.d8_pointer(corrected, transform, nodata, work)
    accum = whitebox.accumulation(pointer, transform, work)
    outlet = (float(options.x_outlet), float(options.y_outlet))
    if snap_window_needs_counts(accum, transform, outlet, options.snap_dist):
        accum = whitebox.accumulation(pointer, transform, work, log=False)
    snapped = whitebox.snap(accum, transform, outlet, options.snap_dist, work)
    mask = whitebox.watershed(pointer, transform, snapped, work)

    shed = outline_of(mask, transform)
    distance = buffer_distance(shed, options.buff_area, dx)
    x0, y0, x1, y1 = shed.bounds
    # The box is on the DEM grid, so the crop keeps the pixels of the DEM as they are.
    c0 = max(0, round((x0 - distance - xmin) / dx))
    c1 = min(cols, round((x1 + distance - xmin) / dx))
    r0 = max(0, round((ymax - (y1 + distance)) / dy))
    r1 = min(rows, round((ymax - (y0 - distance)) / dy))
    return Site(
        dem=dem[r0:r1, c0:c1].copy(),
        xmin=xmin + c0 * dx,
        ymax=ymax - r0 * dy,
        dx=dx,
        dy=dy,
        crs=crs,
        nodata=nodata,
        outline=shed,
        outlet=snapped,
        name=name,
    )
