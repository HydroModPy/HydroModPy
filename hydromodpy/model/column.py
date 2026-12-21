"""Vertical column of every mesh cell: ground, top, layer bottoms (m) and idomain.

The aquifer base is built on the DEM raster from `[domain.depth_model]` (constant thickness,
flat substratum, raster substratum, or scaled thickness raster). Regular meshes matching the
DEM use or resample those surfaces directly; unstructured meshes sample bilinearly at cell
centres, lowering river-crossing cells to their minimum DEM pixel so the thalweg is not
perched on a bank and letting the bottom track downward when the remaining column thins.

The top of a cell may instead reduce every DEM pixel it covers (`TopSampling` mode zonal),
with one statistic on the channel pixels and one on the hillslope pixels.

Solvers pick `modflow_column` (multi-layer, any mesh) or `centre_column` (one-layer
depth-averaged formulation).
"""

from __future__ import annotations

import warnings
from dataclasses import dataclass
from typing import Annotated, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from hydromodpy.errors import ConfigError, MeshError
from hydromodpy.grid import Grid
from hydromodpy.model import surface
from hydromodpy.model.layers import (
    Layers,
    assert_bottom_below_top,
    check_interfaces,
    layer_stack,
)
from hydromodpy.model.supports import SupportOptions
from hydromodpy.terrain.dem import Site
from hydromodpy.terrain.streams import active_channel
from hydromodpy.units import Length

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


def substratum_of(
    top: np.ndarray, domain: DomainOptions, nodata: float, raster: np.ndarray | None = None
) -> np.ndarray:
    """Aquifer base elevation (m) on the DEM grid; nodata cells keep the sentinel."""
    d = domain.depth_model
    reads_raster = d.kind in ("raster_substratum", "raster_thickness")
    if raster is not None and not reads_raster:
        raise ConfigError(
            f"Substratum raster provided, but depth_model kind={d.kind!r} does not use one.",
            code="E101",
        )
    if raster is None and reads_raster:
        raise ConfigError(
            f"depth_model kind={d.kind!r} requires a raster under [data.substratum].", code="E101"
        )
    if d.kind == "constant_thickness":
        return surface.shifted_down(top, d.thickness, nodata)
    if d.kind == "flat_substratum":
        return surface.flat_like(top, d.substratum_elevation, FLAT_MIN_GAP, nodata)
    hint = ": the catchment for domain_extent='watershed', the buffered box for 'box'"
    return surface.raster_bottom(
        top,
        raster,
        nodata=nodata,
        offset=d.offset,
        min_thickness=d.min_thickness,
        scale=d.scale if d.kind == "raster_thickness" else None,
        hint=hint,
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
    sampling: TopSampling,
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
    if sampling.channel_source == "streams_raster":
        channels = channel_pixels(site, sampling.channel_buffer_px)
        if channels is None:
            warnings.warn(
                "top_sampling: no stream network was drawn from the DEM, every pixel is "
                "hillslope; set [geographic.river_network] enabled = true",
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
        hillslope_stat=sampling.hillslope_stat,
        channel_stat=sampling.channel_stat,
        min_pixels=sampling.min_pixels,
        spike_guard_tol_m=sampling.spike_guard_tol_m,
        bottom=bottom,
        min_thickness_m=sampling.min_thickness_m,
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
    sampling: TopSampling,
    nodata: float,
) -> np.ndarray:
    """Zonal top (m) of a regular grid coarser than the DEM, `top` being its bilinear resample.

    A cell the resample left without data stays so, hence `idomain` does not move. A lowered
    top is raised back `min_thickness_m` above the bottom, which keeps the resample.
    """
    if site.dem.size < MIN_PIXELS_PER_CELL * grid.n_cells * (1.0 - GRID_MATCH_RTOL):
        warnings.warn(
            f"top_sampling: a grid cell covers fewer than {MIN_PIXELS_PER_CELL:g} DEM pixels, "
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
    domain: DomainOptions,
    substratum: np.ndarray | None,
    layer_bases: dict[str, np.ndarray] | None,
    top_sampling: TopSampling,
) -> tuple[np.ndarray, np.ndarray, dict[str, np.ndarray]]:
    nodata = float(domain.layers.nodata)
    frame = surface.frame_of(site)
    dem = np.asarray(site.dem, dtype=float)
    bottom = substratum_of(dem, domain, frame.nodata, substratum)
    read, given = set(domain.layers.base_names), set(layer_bases or {})
    if read != given:
        raise ConfigError(
            f"[domain.layers] expects base rasters {sorted(read)}, got {sorted(given)}.",
            code="E101",
        )
    bases = {
        name: surface.layer_base_on_top(dem, raster, name, frame.nodata)
        for name, raster in (layer_bases or {}).items()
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
        if top_sampling.mode == "zonal" and tuple(grid.shape) != site.dem.shape:
            top = _zonal_regular_top(grid, site, top, bottom, top_sampling, nodata)
        return top, bottom, {k: v.reshape(-1) for k, v in bases.items()}
    x, y = grid.centres[:, 0], grid.centres[:, 1]
    centroid_top = surface.sample_bilinear(dem, frame, x, y)
    bottom = surface.sample_bilinear(bottom, frame, x, y)
    if top_sampling.mode == "zonal":
        top = _zonal_top(grid, site, centroid_top, top_sampling)
    else:
        top = _lower_crossing_cells(grid, site, centroid_top, bottom, nodata)
    bottom = bottom_under_lowered_top(
        top, centroid_top, bottom, top_sampling.min_thickness_m, nodata
    )
    return top, bottom, {name: surface.sample_bilinear(v, frame, x, y) for name, v in bases.items()}


def modflow_column(
    grid: Grid,
    site: Site,
    domain: DomainOptions,
    *,
    substratum: np.ndarray | None = None,
    layer_bases: dict[str, np.ndarray] | None = None,
    top_sampling: TopSampling | None = None,
) -> Column:
    """Build the layered `Column` (m) on any mesh; inactive cells get nodata and `idomain = 0`."""
    nodata = float(domain.layers.nodata)
    top, bottom, bases = _surfaces_on_cells(
        grid, site, domain, substratum, layer_bases, top_sampling or TopSampling()
    )
    invalid = ~np.isfinite(top) | ~np.isfinite(bottom) | (top <= nodata) | (bottom <= nodata)
    top, bottom = np.where(invalid, nodata, top), np.where(invalid, nodata, bottom)
    assert_bottom_below_top(top, bottom, nodata)
    stack = layer_stack(top, bottom, invalid, domain.layers, bases)
    check_interfaces(top, stack.botm, stack.idomain)
    return Column(ground=top, top=top, botm=stack.botm, idomain=stack.idomain.astype(np.int32))


def centre_column(
    grid: Grid,
    site: Site,
    domain: DomainOptions,
    *,
    substratum: np.ndarray | None = None,
    layer_bases: dict[str, np.ndarray] | None = None,
) -> Column:
    """Build a one-layer `Column` (m) sampled at cell centres, falling back to finite corners."""
    del layer_bases
    frame = surface.frame_of(site)
    dem = np.asarray(site.dem, dtype=float)
    bottom = substratum_of(dem, domain, frame.nodata, substratum)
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


class ConstantThickness(BaseModel):
    """Aquifer bottom at a uniform depth below terrain."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["constant_thickness"] = "constant_thickness"
    thickness: Length = Field(50.0, gt=0, description="Uniform aquifer thickness, m.")


class FlatSubstratum(BaseModel):
    """Horizontal aquifer bottom, clamped at least 1 m below low terrain."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["flat_substratum"] = "flat_substratum"
    substratum_elevation: Length = Field(0.0, description="Flat bottom elevation, m.")


class RasterSubstratum(BaseModel):
    """Aquifer bottom from `[data.substratum]` elevation raster plus `offset`."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["raster_substratum"] = "raster_substratum"
    offset: Length = Field(0.0, description="Vertical shift, m.")
    min_thickness: Length = Field(1.0, gt=0, description="Minimum column thickness, m.")


class RasterThickness(BaseModel):
    """Aquifer thickness from `[data.substratum]` raster, scaled and shifted."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["raster_thickness"] = "raster_thickness"
    offset: Length = Field(0.0, description="Vertical shift, m.")
    min_thickness: Length = Field(1.0, gt=0, description="Minimum column thickness, m.")
    scale: float = Field(1.0, gt=0, description="Thickness multiplier, -.")


DepthModel = Annotated[
    ConstantThickness | FlatSubstratum | RasterSubstratum | RasterThickness,
    Field(discriminator="kind"),
]


class TopSampling(BaseModel):
    """[solver.<name>.sgrid.top_sampling] how the top of a cell is read from the DEM."""

    model_config = ConfigDict(extra="forbid")
    mode: Literal["centroid", "zonal"] = Field(
        "centroid",
        description="Sample the DEM at the cell centre, or reduce every pixel of the cell.",
    )
    hillslope_stat: Literal["mean", "median", "min", "max", "p10", "p25"] = Field(
        "median", description="Zonal statistic of a cell without channel pixel."
    )
    channel_stat: Literal["min", "p10", "p25", "median", "mean"] = Field(
        "min", description="Zonal statistic over the channel pixels of a cell."
    )
    channel_source: Literal["none", "streams_raster"] = Field(
        "streams_raster",
        description="Channel pixels: the stream network drawn from the DEM, or none.",
    )
    channel_buffer_px: int = Field(
        0, ge=0, description="Dilation of the channel pixels, in DEM pixels."
    )
    spike_guard_tol_m: Length = Field(
        2.0, ge=0, description="Hillslope gap to the centre sample that reverts to it, m; 0 is off."
    )
    min_pixels: int = Field(3, ge=1, description="DEM pixels a hillslope statistic needs, -.")
    min_thickness_m: Length = Field(0.1, ge=0, description="Thickness kept under a lowered top, m.")


class SgridOptions(BaseModel):
    """[solver.<name>.sgrid] the solver grid, read from the DEM."""

    model_config = ConfigDict(extra="forbid")
    top_sampling: TopSampling = Field(
        default_factory=TopSampling, description="How the top of a cell is read from the DEM."
    )


class DomainOptions(BaseModel):
    """[domain] vertical geometry and named spatial supports."""

    model_config = ConfigDict(extra="forbid")
    zone_ids: list[str] = Field(default_factory=list)
    supports: dict[str, SupportOptions] = Field(default_factory=dict)
    depth_model: DepthModel = Field(default_factory=ConstantThickness)
    layers: Layers = Field(default_factory=Layers)


def raster_depth_has_its_raster(domain, data) -> str | None:
    """Require `[data.substratum]` when `depth_model` reads a raster."""
    kind = domain.depth_model.kind
    if kind in ("raster_substratum", "raster_thickness") and data.substratum is None:
        return f"domain.depth_model kind={kind!r} requires [data.substratum] with a raster source."
    return None


COLUMNS = {"modflow_column": modflow_column, "centre_column": centre_column}

RULES = {
    "refuse_a_raster_depth_without_its_substratum": (
        ("domain", "data"),
        raster_depth_has_its_raster,
    ),
}
