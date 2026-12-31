"""Raster surfaces of the domain: the bilinear sampler, the resample and the substratum shapes.

A surface is a float array on the grid of the DEM, row 0 at the north. Its `Frame` says
where it sits. A cell without data holds the nodata sentinel of the frame, or NaN.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from hydromodpy.errors import ConfigError, DataError
from hydromodpy.events import warn
from hydromodpy.terrain.dem import Site


# %% sampling a raster
@dataclass(frozen=True)
class Frame:
    """Where a raster sits: west edge, north edge, pixel size, shape, CRS and nodata.

    Parameters
    ----------
    xmin : float
        West edge of the raster, in m.
    ymax : float
        North edge of the raster, in m.
    dx : float
        Width of a pixel along x, in m.
    dy : float
        Height of a pixel along y, in m.
    nrows : int
        Number of rows of the raster.
    ncols : int
        Number of columns of the raster.
    crs : str
        Projected CRS of the raster.
    nodata : float
        Value that marks a cell without data.
    """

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
        """East edge of the raster, in m."""
        return self.xmin + self.ncols * self.dx

    @property
    def ymin(self) -> float:
        """South edge of the raster, in m."""
        return self.ymax - self.nrows * self.dy


def frame_of(site: Site) -> Frame:
    """The frame of the DEM of a site.

    Parameters
    ----------
    site : Site
        Site whose DEM gives the edges, pixel size, shape, CRS and no-data value.

    Returns
    -------
    Frame
        Frame of the DEM of the site.
    """
    rows, cols = site.dem.shape
    return Frame(site.xmin, site.ymax, site.dx, site.dy, rows, cols, site.crs, site.nodata)


def has_data(values: np.ndarray, nodata: float) -> np.ndarray:
    """Cells that are finite and differ from the nodata sentinel.

    Parameters
    ----------
    values : np.ndarray
        Raster values to test. From `Site.dem` or set in `model.column._surfaces_on_cells`.
    nodata : float
        Value that marks a cell without data. From `Frame.nodata`.

    Returns
    -------
    np.ndarray
        Boolean mask with the shape of `values`, True on the cells with data.
    """
    return np.isfinite(values) & (values != nodata)


def sample_bilinear(values: np.ndarray, frame: Frame, x: np.ndarray, y: np.ndarray) -> np.ndarray:
    """Values of a raster at points, by bilinear weights of the four nearest pixel centres.

    A nodata neighbour takes weight 0 and the others are renormalised. A point outside the
    raster, or with no valid neighbour, gives NaN.

    Parameters
    ----------
    values : np.ndarray
        Raster values, (rows, columns), row 0 at the north. Set in `model.column._surfaces_on_cells`
        or `model.column.centre_column`.
    frame : Frame
        Position of the raster, from `model.surface.frame_of`.
    x : np.ndarray
        x coordinate of each point, in the CRS of the frame. From `Grid.centres` or `Grid.vertices`.
    y : np.ndarray
        y coordinate of each point, in the CRS of the frame. From `Grid.centres` or `Grid.vertices`.

    Returns
    -------
    np.ndarray
        Value at each point, 1-D float array.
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
    """A raster resampled bilinearly to (nrows, ncols) over the same extent, empty cells at nodata.

    Parameters
    ----------
    values : np.ndarray
        Raster values, (rows, columns), row 0 at the north. Set in
        `model.column._surfaces_on_cells`.
    frame : Frame
        Position of the raster, from `model.surface.frame_of`.
    nrows : int
        Number of rows of the result. Set in `model.column._surfaces_on_cells`.
    ncols : int
        Number of columns of the result. Set in `model.column._surfaces_on_cells`.
    nodata : float
        Value that marks a cell without data, in the input and in the result.

    Returns
    -------
    np.ndarray
        Resampled raster, (nrows, ncols) float64, over the extent of `frame`.
    """
    from rasterio.enums import Resampling
    from rasterio.transform import Affine
    from rasterio.warp import reproject

    def transform(rows: int, cols: int):
        """Give the affine transform of the frame extent cut into cells.

        Parameters
        ----------
        rows : int
            Number of rows that divide the height of the extent. From `Frame.nrows` or set in
            `model.column._surfaces_on_cells`.
        cols : int
            Number of columns that divide the width of the extent. From `Frame.ncols` or set in
            `model.column._surfaces_on_cells`.

        Returns
        -------
        Affine
            North-up affine transform in rasterio order.
        """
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


# %% bottoms and layers
def shifted_down(top: np.ndarray, offset: float, nodata: float) -> np.ndarray:
    """The top lowered by a constant. A nodata cell stays at the sentinel, never shifted.

    Parameters
    ----------
    top : np.ndarray
        Elevations of the top, in m. From `Site.dem` or set in `model.column._surfaces_on_cells`.
    offset : float
        Depth of the bottom under the top, in m, from `[model.thickness]` or `[model]
        assumed_thickness`.
    nodata : float
        Value that marks a cell without data. From `Frame.nodata`.

    Returns
    -------
    np.ndarray
        Bottom elevations in m, with the shape of `top`.
    """
    return np.where(top == nodata, nodata, top - float(offset))


def flat_like(top: np.ndarray, elevation: float, min_gap: float, nodata: float) -> np.ndarray:
    """Build a flat bottom at `elevation`, kept `min_gap` under a low ground.

    Nodata stays at the sentinel.

    Parameters
    ----------
    top : np.ndarray
        Elevations of the top, in m. From `Site.dem` or set in `model.column._surfaces_on_cells`.
    elevation : float
        Elevation of the flat bottom, in m, from `[model.bottom]`.
    min_gap : float
        Least thickness kept under a low ground, in m, from `[model.bottom]`.
    nodata : float
        Value that marks a cell without data. From `Frame.nodata`.

    Returns
    -------
    np.ndarray
        Bottom elevations in m, with the shape of `top`.

    Raises
    ------
    ConfigError
        When the elevation leaves no aquifer on any finite cell.
    """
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

    Parameters
    ----------
    top : np.ndarray
        Elevations of the top, in m. From `Site.dem` or set in `model.column._surfaces_on_cells`.
    raster : np.ndarray
        Substratum elevation or thickness map on the grid of `top`, NaN where it has no data, from
        `[data.maps]`.
    nodata : float
        Value that marks a cell without data. From `Frame.nodata`.
    offset : float
        Height added to the bottom, in m. Set in `model.column.bottom_of`.
    min_thickness : float
        Least thickness kept between the top and the bottom, in m. Set in `model.column.bottom_of`.
    scale : float | None
        Factor on a thickness map, None when the map holds elevations. Set in
        `model.column.bottom_of`.
    hint : str
        Text added at the end of the refusal of a map that does not cover the domain.

    Returns
    -------
    np.ndarray
        Bottom elevations in m, `nodata` on the cells without top.

    Raises
    ------
    ConfigError
        When the bottom is within `min_thickness` of the top on every cell.
    DataError
        When the domain holds no cell with a top, or the map has no value on some cells.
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
        warn(
            f"the substratum raster sits within min_thickness={float(min_thickness):g} m of the "
            f"top on {n_capped} of the {n_cells} cells of the domain, up to {worst:.3g} m above "
            "top - min_thickness, so those cells are lowered to top - min_thickness",
        )
    bottom = np.where(np.isfinite(bottom), np.minimum(bottom, ceiling), ceiling)
    return np.where(cells, bottom, nodata)


def layer_base_on_top(top: np.ndarray, raster: np.ndarray, name: str, nodata: float) -> np.ndarray:
    """A layer base raster on the grid of the top, nodata where the top has none.

    The raster is NaN where it has no data. It must hold a value on every cell of the top.

    Parameters
    ----------
    top : np.ndarray
        Elevations of the top, in m. Set in `model.column._surfaces_on_cells`.
    raster : np.ndarray
        Layer base map on the grid of `top`, NaN where it has no data, from `[data.maps]`.
    name : str
        Name of the map in `[data.maps]`, read by the refusal. Set in
        `model.column._surfaces_on_cells`.
    nodata : float
        Value that marks a cell without data. From `Frame.nodata`.

    Returns
    -------
    np.ndarray
        Layer base on the cells with a top, `nodata` elsewhere.

    Raises
    ------
    DataError
        When the map has no value on some cells of the top.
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
