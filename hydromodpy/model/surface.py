"""Raster surfaces of the domain: the bilinear sampler, the resample and the substratum shapes.

A surface is a float array on the grid of the DEM, row 0 at the north. Its `Frame` says
where it sits. A cell without data holds the nodata sentinel of the frame, or NaN.
"""

from __future__ import annotations

import warnings
from dataclasses import dataclass

import numpy as np

from hydromodpy.errors import ConfigError, DataError
from hydromodpy.terrain.dem import Site


@dataclass(frozen=True)
class Frame:
    """Where a raster sits: west edge, north edge, pixel size, shape, CRS and nodata."""

    xmin: float
    ymax: float
    dx: float
    dy: float
    nrows: int
    ncols: int
    crs: str
    nodata: float

    @property
    def xmax(self) -> float:
        return self.xmin + self.ncols * self.dx

    @property
    def ymin(self) -> float:
        return self.ymax - self.nrows * self.dy


def frame_of(site: Site) -> Frame:
    """The frame of the DEM of a site."""
    rows, cols = site.dem.shape
    return Frame(site.xmin, site.ymax, site.dx, site.dy, rows, cols, site.crs, site.nodata)


def has_data(values: np.ndarray, nodata: float) -> np.ndarray:
    """Cells that are finite and differ from the nodata sentinel."""
    return np.isfinite(values) & (values != nodata)


def sample_bilinear(values: np.ndarray, frame: Frame, x: np.ndarray, y: np.ndarray) -> np.ndarray:
    """Values of a raster at points, by bilinear weights of the four nearest pixel centres.

    A nodata neighbour takes weight 0 and the others are renormalised. A point outside the
    raster, or with no valid neighbour, gives NaN.
    """
    grid = np.asarray(values, dtype=float)
    grid = np.where(grid == frame.nodata, np.nan, grid)
    x = np.asarray(x, dtype=float).reshape(-1)
    y = np.asarray(y, dtype=float).reshape(-1)
    inside = (x >= frame.xmin) & (x <= frame.xmax) & (y >= frame.ymin) & (y <= frame.ymax)
    col_float = (x - frame.xmin) / frame.dx - 0.5
    row_float = (frame.ymax - y) / frame.dy - 0.5
    col0 = np.floor(col_float).astype(int)
    row0 = np.floor(row_float).astype(int)
    wc = col_float - np.floor(col_float)
    wr = row_float - np.floor(row_float)
    r0 = np.clip(row0, 0, frame.nrows - 1)
    r1 = np.clip(row0 + 1, 0, frame.nrows - 1)
    c0 = np.clip(col0, 0, frame.ncols - 1)
    c1 = np.clip(col0 + 1, 0, frame.ncols - 1)
    stack = np.vstack((grid[r0, c0], grid[r0, c1], grid[r1, c0], grid[r1, c1]))
    weights = np.vstack(((1.0 - wr) * (1.0 - wc), (1.0 - wr) * wc, wr * (1.0 - wc), wr * wc))
    weights = np.where(np.isfinite(stack), weights, 0.0)
    numerator = np.nansum(stack * weights, axis=0)
    denominator = np.sum(weights, axis=0)
    out = np.full(x.shape, np.nan)
    np.divide(numerator, denominator, out=out, where=denominator > 0.0)
    return np.where(inside, out, np.nan)


def resample_to_shape(
    values: np.ndarray, frame: Frame, nrows: int, ncols: int, nodata: float
) -> np.ndarray:
    """A raster resampled bilinearly to (nrows, ncols) over the same extent, empty cells at nodata."""
    from rasterio.enums import Resampling
    from rasterio.transform import Affine
    from rasterio.warp import reproject

    def transform(rows: int, cols: int):
        width, height = frame.xmax - frame.xmin, frame.ymax - frame.ymin
        return Affine(width / cols, 0.0, frame.xmin, 0.0, -height / rows, frame.ymax)

    out = np.full((nrows, ncols), float(nodata), dtype=float)
    reproject(
        source=np.asarray(values, dtype=float),
        destination=out,
        src_transform=transform(frame.nrows, frame.ncols),
        src_crs=frame.crs,
        dst_transform=transform(nrows, ncols),
        dst_crs=frame.crs,
        src_nodata=float(nodata),
        dst_nodata=float(nodata),
        resampling=Resampling.bilinear,
    )
    return out


def shifted_down(top: np.ndarray, offset: float, nodata: float) -> np.ndarray:
    """The top lowered by a constant. A nodata cell stays at the sentinel, never shifted."""
    return np.where(top == nodata, nodata, top - float(offset))


def flat_like(top: np.ndarray, elevation: float, min_gap: float, nodata: float) -> np.ndarray:
    """A flat bottom at `elevation`, kept `min_gap` under a low ground. Nodata stays at the sentinel."""
    masked = top == nodata
    finite = np.isfinite(top) & ~masked
    if np.any(finite) and not np.any(top[finite] > elevation + min_gap):
        raise ConfigError(
            f"flat substratum {elevation} m sits at or above the top on every finite cell, "
            "no aquifer would remain: lower [model] bottom",
            code="E101",
        )
    bottom = np.where(top > elevation + min_gap, float(elevation), top - float(min_gap))
    return np.where(masked, nodata, bottom)


def raster_bottom(
    top: np.ndarray,
    raster: np.ndarray,
    *,
    nodata: float,
    offset: float,
    min_thickness: float,
    scale: float | None,
    hint: str,
) -> np.ndarray:
    """The bottom a substratum raster or a thickness raster gives, capped at top - min_thickness.

    `raster` sits on the grid of `top` and is NaN where it has no data. With `scale` it is a
    thickness, else an elevation.
    """
    cells = has_data(top, nodata)
    n_cells = int(np.count_nonzero(cells))
    if n_cells == 0:
        raise DataError("the domain holds no cell with a top elevation", code="E201")
    values = np.asarray(raster, dtype=float)
    n_missing = int(np.count_nonzero(cells & ~np.isfinite(values)))
    if n_missing:
        raise DataError(
            f"the substratum raster leaves {n_missing} of the {n_cells} cells of the domain "
            f"without a value, it must cover the whole extent the domain is built on{hint}",
            code="E201",
        )
    offset = float(offset)
    bottom = values + offset if scale is None else top - float(scale) * values + offset
    ceiling = top - float(min_thickness)
    capped = cells & (bottom > ceiling)
    n_capped = int(np.count_nonzero(capped))
    if n_capped == n_cells:
        raise ConfigError(
            "the substratum raster sits within min_thickness of the top on every cell of the "
            "domain, no aquifer would remain: lower min_thickness or change the raster",
            code="E101",
        )
    if n_capped:
        worst = float(np.max((bottom - ceiling)[capped]))
        warnings.warn(
            f"the substratum raster sits within min_thickness={float(min_thickness):g} m of the "
            f"top on {n_capped} of the {n_cells} cells of the domain, up to {worst:.3g} m above "
            "top - min_thickness, so those cells are lowered to top - min_thickness",
            stacklevel=2,
        )
    bottom = np.where(np.isfinite(bottom), np.minimum(bottom, ceiling), ceiling)
    return np.where(cells, bottom, nodata)


def layer_base_on_top(top: np.ndarray, raster: np.ndarray, name: str, nodata: float) -> np.ndarray:
    """A layer base raster on the grid of the top, nodata where the top has none.

    The raster is NaN where it has no data. It must hold a value on every cell of the top.
    """
    cells = has_data(top, nodata)
    values = np.asarray(raster, dtype=float)
    n_missing = int(np.count_nonzero(cells & ~np.isfinite(values)))
    if n_missing:
        raise DataError(
            f"the layer base raster {name!r} leaves {n_missing} of the "
            f"{int(np.count_nonzero(cells))} cells of the domain without a value, "
            "it must cover the whole extent the domain is built on",
            code="E201",
        )
    return np.where(cells, values, nodata)
