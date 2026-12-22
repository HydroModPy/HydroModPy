"""Vertical column of every mesh cell: ground, top, layer bottoms (m) and idomain.

The aquifer base is built on the DEM raster from `[model] thickness` (one value or a scaled map)
or `[model] bottom` (a flat altitude or a map). Regular meshes matching the
DEM use or resample those surfaces directly; unstructured meshes sample bilinearly at cell
centres, lowering river-crossing cells to their minimum DEM pixel so the thalweg is not
perched on a bank and letting the bottom track downward when the remaining column thins.

The top of a cell may instead reduce every DEM pixel it covers (`[model.top]`),
with one statistic on the channel pixels and one on the hillslope pixels.

Solvers pick `modflow_column` (multi-layer, any mesh) or `centre_column` (one-layer
depth-averaged formulation).
"""

from __future__ import annotations

import warnings
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np
from pydantic import Field

from hydromodpy.errors import MeshError
from hydromodpy.grid import Grid
from hydromodpy.model import surface
from hydromodpy.model.layers import (
    NODATA_M,
    Layers,
    assert_bottom_below_top,
    check_interfaces,
    layer_stack,
)
from hydromodpy.options import Options
from hydromodpy.terrain.dem import Site
from hydromodpy.terrain.streams import active_channel
from hydromodpy.units import Length

DEFAULT_THICKNESS_M = 50.0  # aquifer thickness of a model that gives none, weathered bedrock
FLAT_MIN_GAP = 1.0  # min aquifer thickness (m) where terrain approaches a flat substratum
MIN_PIXELS_PER_CELL = 2.0  # under it a zonal top on a regular grid is a checkerboard of pixels
COLUMN_SHARE = 0.1  # min fraction of centre column kept before bottom tracks a lowered top
GRID_MATCH_RTOL = 1e-9  # relative tolerance on bounds and step sizes vs DEM


@dataclass(frozen=True)
class Column:
    """Ground and top `(n,)`, layer bottoms and activity `(nlay, n)` in metres."""

    ground: np.ndarray
    top: np.ndarray
    botm: np.ndarray
    idomain: np.ndarray

    @property
    def thickness(self) -> np.ndarray:
        """Layer thickness `(nlay, n)` in m."""
        return np.vstack([self.top[None, :], self.botm[:-1]]) - self.botm


def top_active_layer(idomain: np.ndarray) -> np.ndarray:
    """First active layer (`idomain > 0`) of each cell, or -1 if the column is inactive."""
    active = np.asarray(idomain) > 0
    return np.where(active.any(axis=0), np.argmax(active, axis=0), -1).astype(np.int64)


def bottom_of(
    top: np.ndarray, options: ColumnOptions, nodata: float, maps: Mapping[str, np.ndarray]
) -> np.ndarray:
    """Aquifer base altitude (m) on the DEM grid; nodata cells keep the sentinel."""
    rule = options.bottom or options.thickness or Thickness(value=DEFAULT_THICKNESS_M)
    if rule.map is None:
        if isinstance(rule, Thickness):
            return surface.shifted_down(top, rule.value, nodata)
        return surface.flat_like(top, rule.value, FLAT_MIN_GAP, nodata)
    return surface.raster_bottom(
        top,
        maps[rule.map],
        nodata=nodata,
        offset=rule.offset,
        min_thickness=rule.min_thickness,
        scale=rule.scale if isinstance(rule, Thickness) else None,
        hint=": the catchment for extent = 'catchment', the buffered box for 'box'",
    )


def bottom_under_lowered_top(
    top: np.ndarray,
    centroid_top: np.ndarray,
    bottom: np.ndarray,
    min_thickness: float,
    nodata: float,
) -> np.ndarray:
    """Lower `bottom` to keep the centre-sampled thickness when a lowered top squeezes the column."""
    valid = (
        np.isfinite(top)
        & np.isfinite(bottom)
        & np.isfinite(centroid_top)
        & (top > nodata)
        & (bottom > nodata)
        & (centroid_top > nodata)
    )
    column = np.maximum(centroid_top - bottom, float(min_thickness))
    floor = np.maximum(float(min_thickness), COLUMN_SHARE * column)
    follows = valid & (top < centroid_top) & (top - bottom < floor)
    return np.where(follows, top - column, bottom) if follows.any() else bottom


def channel_pixels(site: Site, buffer_px: int) -> np.ndarray | None:
    """DEM pixels on the stream network drawn from the DEM, None when the site has none.

    The full-extent network is read, so the cells outside the catchment keep their channels.
    Each DEM pixel takes the stream pixel that holds its centre, then the mask is dilated by
    `buffer_px` pixels.
    """
    stream = active_channel(site)
    if stream is None:
        return None
    rows, cols = site.dem.shape
    a, _, c, _, e, f = stream.transform
    col = np.floor((site.xmin + (np.arange(cols) + 0.5) * site.dx - c) / a).astype(int)
    row = np.floor((site.ymax - (np.arange(rows) + 0.5) * site.dy - f) / e).astype(int)
    on_row = (row >= 0) & (row < stream.shape[0])
    on_col = (col >= 0) & (col < stream.shape[1])
    values = np.zeros((rows, cols))
    values[np.ix_(on_row, on_col)] = stream.values[np.ix_(row[on_row], col[on_col])]
    mask = values > 0.0
    if stream.nodata is not None:
        mask &= values != stream.nodata
    if buffer_px > 0:
        from scipy import ndimage

        mask = ndimage.binary_dilation(mask, iterations=buffer_px)
    return mask


def _zonal_top(
    grid: Grid,
    site: Site,
    centroid_top: np.ndarray,
    sampling: TopOptions,
    *,
    labels: np.ndarray | None = None,
    active: np.ndarray | None = None,
    bottom: np.ndarray | None = None,
) -> np.ndarray:
    """Top (m) of each cell from the DEM pixels it covers, by the statistics of `sampling`.

    With `bottom`, a top is kept `min_thickness_m` above it.
    """
    from hydromodpy.mesh.cells import zonal_top

    channels = None
    if sampling.channel != "none":
        channels = channel_pixels(site, sampling.channel_buffer)
        if channels is None:
            warnings.warn(
                "[model.top]: no stream network was drawn from the DEM, every pixel is "
                "hillslope; write [site] streams",
                stacklevel=2,
            )
    dem = np.asarray(site.dem, dtype=float)
    return zonal_top(
        grid=grid,
        labels=labels,
        active=active,
        dem=dem,
        transform=site.transform,
        out_shape=dem.shape,
        centroid_top=centroid_top,
        nodata=site.nodata,
        channel_mask=channels,
        hillslope_stat=sampling.statistic,
        channel_stat="min" if sampling.channel == "none" else sampling.channel,
        min_pixels=sampling.min_pixels,
        spike_guard_tol_m=sampling.spike_guard,
        bottom=bottom,
        min_thickness_m=sampling.min_thickness,
    ).top


def regular_pixel_cells(frame: surface.Frame, nrow: int, ncol: int) -> np.ndarray:
    """Cell id `row * ncol + col` of every DEM pixel, on a regular grid over the DEM extent.

    A pixel belongs to the cell whose box holds its centre.
    """
    x = frame.xmin + (np.arange(frame.ncols) + 0.5) * frame.dx
    y = frame.ymax - (np.arange(frame.nrows) + 0.5) * frame.dy
    col = np.floor((x - frame.xmin) / ((frame.xmax - frame.xmin) / ncol)).astype(int)
    row = np.floor((frame.ymax - y) / ((frame.ymax - frame.ymin) / nrow)).astype(int)
    return row[:, None] * ncol + col[None, :]


def _zonal_regular_top(
    grid: Grid,
    site: Site,
    top: np.ndarray,
    bottom: np.ndarray,
    sampling: TopOptions,
    nodata: float,
) -> np.ndarray:
    """Zonal top (m) of a regular grid coarser than the DEM, `top` being its bilinear resample.

    A cell the resample left without data stays so, hence `idomain` does not move. A lowered
    top is raised back `min_thickness_m` above the bottom, which keeps the resample.
    """
    if site.dem.size < MIN_PIXELS_PER_CELL * grid.n_cells * (1.0 - GRID_MATCH_RTOL):
        warnings.warn(
            f"[model.top]: a grid cell covers fewer than {MIN_PIXELS_PER_CELL:g} DEM pixels, "
            "the resampled top is kept; coarsen [mesh] cell_size",
            stacklevel=2,
        )
        return top
    live = np.isfinite(top) & (top > nodata)
    zonal = _zonal_top(
        grid,
        site,
        top,
        sampling,
        labels=regular_pixel_cells(surface.frame_of(site), *grid.shape),
        active=live,
        bottom=bottom,
    )
    return np.where(live, zonal, top)


def _lower_crossing_cells(
    grid: Grid, site: Site, centroid_top: np.ndarray, bottom: np.ndarray, nodata: float
) -> np.ndarray:
    """Lower off-centre river-crossing cells to their lowest DEM pixel (m)."""
    from hydromodpy.mesh.cells import zonal_top

    crossing = np.zeros(grid.n_cells, dtype=bool)
    for chain in grid.chains:
        if chain.family == "rivers" and chain.offset_m is not None:
            crossing[chain.cells[chain.offset_m > 0.0]] = True
    valid = (
        np.isfinite(centroid_top)
        & np.isfinite(bottom)
        & (centroid_top > nodata)
        & (bottom > nodata)
    )
    crossing &= valid
    if not crossing.any():
        return centroid_top
    dem = np.asarray(site.dem, dtype=float)
    return zonal_top(
        grid=grid,
        active=crossing,
        dem=dem,
        transform=site.transform,
        out_shape=dem.shape,
        centroid_top=centroid_top,
        nodata=site.nodata,
        channel_mask=np.ones(dem.shape, dtype=bool),
        channel_stat="min",
    ).top


def check_grid_matches_dem(grid: Grid, frame: surface.Frame) -> None:
    """Refuse a regular mesh whose bounds or cell spacing deviate from the source DEM."""
    nrow, ncol = grid.shape
    x, y = grid.vertices[:, 0], grid.vertices[:, 1]
    mesh = (float(x.min()), float(x.max()), float(y.min()), float(y.max()))
    dem = (frame.xmin, frame.xmax, frame.ymin, frame.ymax)
    extent = (abs(dem[1] - dem[0]), abs(dem[3] - dem[2]))
    steps = ((mesh[1] - mesh[0]) / ncol, (mesh[3] - mesh[2]) / nrow)
    wanted = (extent[0] / ncol, extent[1] / nrow)
    gaps = [abs(mesh[i] - dem[i]) / extent[i // 2] for i in range(4)] + [
        abs(steps[0] - wanted[0]) / wanted[0],
        abs(steps[1] - wanted[1]) / wanted[1],
    ]
    if max(gaps) > GRID_MATCH_RTOL:
        raise MeshError(
            f"Regular mesh bounds {mesh} differ from DEM bounds {dem} beyond {GRID_MATCH_RTOL:g}.",
            code="E303",
        )


def _surfaces_on_cells(
    grid: Grid,
    site: Site,
    options: ColumnOptions,
    maps: Mapping[str, np.ndarray],
) -> tuple[np.ndarray, np.ndarray, dict[str, np.ndarray]]:
    nodata, sampling = NODATA_M, options.top
    frame = surface.frame_of(site)
    dem = np.asarray(site.dem, dtype=float)
    bottom = bottom_of(dem, options, frame.nodata, maps)
    bases = {
        name: surface.layer_base_on_top(dem, maps[name], name, frame.nodata)
        for name in options.layers.map_names
    }
    if grid.shape is not None:
        check_grid_matches_dem(grid, frame)
        if tuple(grid.shape) != dem.shape:
            nrow, ncol = grid.shape
            dem = surface.resample_to_shape(dem, frame, nrow, ncol, nodata)
            bottom = surface.resample_to_shape(bottom, frame, nrow, ncol, nodata)
            bases = {
                name: surface.resample_to_shape(val, frame, nrow, ncol, nodata)
                for name, val in bases.items()
            }
        top, bottom = dem.reshape(-1), bottom.reshape(-1)
        # cells that are the DEM pixels already hold the pixel values
        if sampling.zonal and tuple(grid.shape) != site.dem.shape:
            top = _zonal_regular_top(grid, site, top, bottom, sampling, nodata)
        return top, bottom, {k: v.reshape(-1) for k, v in bases.items()}
    x, y = grid.centres[:, 0], grid.centres[:, 1]
    centroid_top = surface.sample_bilinear(dem, frame, x, y)
    bottom = surface.sample_bilinear(bottom, frame, x, y)
    if sampling.zonal:
        top = _zonal_top(grid, site, centroid_top, sampling)
    else:
        top = _lower_crossing_cells(grid, site, centroid_top, bottom, nodata)
    bottom = bottom_under_lowered_top(top, centroid_top, bottom, sampling.min_thickness, nodata)
    return top, bottom, {name: surface.sample_bilinear(v, frame, x, y) for name, v in bases.items()}


def modflow_column(
    grid: Grid, site: Site, options: ColumnOptions, maps: Mapping[str, np.ndarray] | None = None
) -> Column:
    """Build the layered `Column` (m) on any mesh; inactive cells get nodata and `idomain = 0`.

    `maps` holds the maps of `[data.maps]` the options name, on the DEM grid of the site.
    """
    top, bottom, bases = _surfaces_on_cells(grid, site, options, maps or {})
    invalid = ~np.isfinite(top) | ~np.isfinite(bottom) | (top <= NODATA_M) | (bottom <= NODATA_M)
    top, bottom = np.where(invalid, NODATA_M, top), np.where(invalid, NODATA_M, bottom)
    assert_bottom_below_top(top, bottom)
    stack = layer_stack(top, bottom, invalid, options.layers, bases)
    check_interfaces(top, stack.botm, stack.idomain)
    return Column(ground=top, top=top, botm=stack.botm, idomain=stack.idomain.astype(np.int32))


def centre_column(
    grid: Grid, site: Site, options: ColumnOptions, maps: Mapping[str, np.ndarray] | None = None
) -> Column:
    """Build a one-layer `Column` (m) sampled at cell centres, falling back to finite corners."""
    frame = surface.frame_of(site)
    dem = np.asarray(site.dem, dtype=float)
    bottom = bottom_of(dem, options, frame.nodata, maps or {})
    x, y = grid.centres[:, 0], grid.centres[:, 1]
    sampled = []
    for raster in (dem, bottom):
        vals = surface.sample_bilinear(raster, frame, x, y)
        for cell in np.flatnonzero(~np.isfinite(vals)).tolist():
            nodes = grid.cells[cell][grid.cells[cell] >= 0]
            corners = surface.sample_bilinear(
                raster, frame, grid.vertices[nodes, 0], grid.vertices[nodes, 1]
            )
            finite = corners[np.isfinite(corners)]
            vals[cell] = float(np.nanmean(finite)) if finite.size else np.nan
        sampled.append(vals)
    top, bottom = sampled
    active = np.isfinite(top) & np.isfinite(bottom)
    return Column(
        ground=top,
        top=top,
        botm=bottom[None, :],
        idomain=np.where(active, 1, 0).astype(np.int32)[None, :],
    )


# -- options, registries and rules -------------------------------------------------------


class Thickness(Options):
    """[model.thickness] the aquifer thickness under the ground: one value, or a map."""

    shorthand = "value"
    choices = ({"value": (), "map": ("scale", "offset", "min_thickness")},)

    value: Length | None = Field(None, gt=0, description="Uniform thickness, m.")
    map: str | None = Field(None, description="Name of a map of [data.maps], thickness in m.")
    scale: float = Field(1.0, gt=0, description="Factor on the map.")
    offset: Length = Field(0.0, description="Added to the scaled map, m.")
    min_thickness: Length = Field(
        1.0, gt=0, description="Least thickness kept under the ground, m."
    )


class Bottom(Options):
    """[model.bottom] the altitude of the aquifer bottom: one value, or a map."""

    shorthand = "value"
    choices = ({"value": (), "map": ("offset", "min_thickness")},)

    value: Length | None = Field(None, description="Flat bottom, m, kept 1 m under low ground.")
    map: str | None = Field(None, description="Name of a map of [data.maps], altitude in m.")
    offset: Length = Field(0.0, description="Added to the map, m.")
    min_thickness: Length = Field(
        1.0, gt=0, description="Least thickness kept under the ground, m."
    )


class TopOptions(Options):
    """[model.top] how the top of a cell is read from the DEM.

    `"cell_centre"` samples the DEM at the centre. A `statistic` reduces every pixel of the
    cell instead, and `channel` the stream pixels of a cell that holds some.
    """

    statistic: Literal["mean", "median", "min", "max", "p10", "p25"] | None = Field(
        None, description="Statistic of the pixels of a cell without stream. Unset: the centre."
    )
    channel: Literal["min", "p10", "p25", "median", "mean", "none"] = Field(
        "min", description="Statistic of the stream pixels of a cell, or none to ignore them."
    )
    channel_buffer: int = Field(0, ge=0, description="Dilation of the stream pixels, in pixels.")
    spike_guard: Length = Field(
        2.0, ge=0, description="Gap to the centre that reverts a cell to it, m; 0 is off."
    )
    min_pixels: int = Field(3, ge=1, description="Pixels a statistic needs.")
    min_thickness: Length = Field(0.1, ge=0, description="Thickness kept under a lowered top, m.")

    @classmethod
    def expand(cls, value: Any) -> Any:
        """`"cell_centre"` is the table without a statistic."""
        return {} if value == "cell_centre" else value

    @property
    def zonal(self) -> bool:
        """Whether the pixels of the cell are reduced by a statistic."""
        return self.statistic is not None


class ColumnOptions(Options):
    """The keys of [model] that place the column of a cell: its top, its bottom, its layers."""

    choices = ({"thickness": (), "bottom": ()},)

    thickness: Thickness | None = Field(
        None, description="Aquifer thickness, 50 m when neither it nor a bottom is written."
    )
    bottom: Bottom | None = Field(None, description="Altitude of the aquifer bottom.")
    layers: Layers = Field(default_factory=Layers, description="Layers of the column.")
    top: TopOptions = Field(default_factory=TopOptions, description="Top of a cell.")

    @property
    def map_names(self) -> tuple[str, ...]:
        """The maps of [data.maps] the column reads."""
        depth = [
            rule.map for rule in (self.thickness, self.bottom) if rule is not None and rule.map
        ]
        return (*depth, *self.layers.map_names)


COLUMNS = {"modflow_column": modflow_column, "centre_column": centre_column}
