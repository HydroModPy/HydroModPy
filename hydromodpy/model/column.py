"""Vertical column of every mesh cell: ground, top, layer bottoms (m) and idomain.

The aquifer base is built on the DEM raster from `[model] thickness` (one value or a scaled map)
or `[model] bottom` (a flat altitude or a map). Regular meshes matching the
DEM use or resample those surfaces directly; unstructured meshes sample bilinearly at cell
centres, lowering river-crossing cells to their minimum DEM pixel so the thalweg is not
perched on a bank and letting the bottom track downward when the remaining column thins.

The top of a cell may instead reduce every DEM pixel it covers (`[model.top]`),
with one statistic on the channel pixels and one on the hillslope pixels.

Solvers pick `layered_column` (multi-layer, any mesh) or `centre_column` (one-layer
depth-averaged formulation).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np

from hydromodpy.errors import MeshError
from hydromodpy.events import warn
from hydromodpy.grid import Grid
from hydromodpy.model import surface
from hydromodpy.model.layers import (
    NODATA_M,
    Layers,
    assert_bottom_below_top,
    check_interfaces,
    layer_stack,
)
from hydromodpy.options import Options, dev, expert, needs_one, user
from hydromodpy.terrain.dem import Site
from hydromodpy.terrain.streams import active_channel
from hydromodpy.units import Length

GRID_MATCH_RTOL = 1e-9  # relative tolerance on bounds and step sizes vs DEM


# %% the column
@dataclass(frozen=True)
class Column:
    """Ground, top, layer bottoms and activity of each cell.

    Altitudes are in m.

    Parameters
    ----------
    ground : np.ndarray
        Ground altitude of each cell, (n,), in m.
    top : np.ndarray
        Top altitude of each cell, (n,), in m.
    botm : np.ndarray
        Bottom altitude of each layer, (nlay, n), in m.
    idomain : np.ndarray
        Activity of each layer and cell, (nlay, n), positive where active.
    """

    ground: np.ndarray
    top: np.ndarray
    botm: np.ndarray
    idomain: np.ndarray

    @property
    def thickness(self) -> np.ndarray:
        """Layer thickness `(nlay, n)` in m."""
        return np.vstack([self.top[None, :], self.botm[:-1]]) - self.botm


def top_active_layer(idomain: np.ndarray) -> np.ndarray:
    """First active layer (`idomain > 0`) of each cell, or -1 if the column is inactive.

    Parameters
    ----------
    idomain : np.ndarray
        Activity (nlay, n), positive where active, from `Column.idomain`.

    Returns
    -------
    np.ndarray
        Layer index of each cell, (n,).
    """
    active = np.asarray(idomain) > 0
    return np.where(active.any(axis=0), np.argmax(active, axis=0), -1).astype(np.int64)


def bottom_of(
    top: np.ndarray, options: ColumnOptions, nodata: float, maps: Mapping[str, np.ndarray]
) -> np.ndarray:
    """Aquifer base altitude (m) on the DEM grid; nodata cells keep the sentinel.

    Parameters
    ----------
    top : np.ndarray
        Ground altitude on the DEM grid, in m, from `Site.dem`.
    options : ColumnOptions
        Keys of `[model]` that place the bottom of the column.
    nodata : float
        Value that marks a cell without data. From `Frame.nodata`.
    maps : Mapping[str, np.ndarray]
        Maps of `[data.maps]` on the DEM grid, by name. Set in `model.column.centre_column` or
        `model.column.layered_column`.

    Returns
    -------
    np.ndarray
        Bottom altitude on the DEM grid, in m.
    """
    rule = options.bottom or options.thickness or Thickness(value=options.assumed_thickness)
    if rule.map is None:
        if isinstance(rule, Thickness):
            return surface.shifted_down(top, rule.value, nodata)
        return surface.flat_like(top, rule.value, rule.min_thickness, nodata)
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
    kept_share: float,
) -> np.ndarray:
    """Lower `bottom` to keep the centre-sampled thickness when a lowered top squeezes the column.

    It does so where less than `kept_share` of that thickness, or `min_thickness` (m), is left.

    Parameters
    ----------
    top : np.ndarray
        Lowered top of each cell, in m. Set in `model.column._surfaces_on_cells`.
    centroid_top : np.ndarray
        Top sampled at the cell centre, in m. From `model.surface.sample_bilinear`.
    bottom : np.ndarray
        Bottom of each cell before the correction, in m. Set in `model.column._surfaces_on_cells`.
    min_thickness : float
        Least thickness of the column, in m, from `[model.top]`.
    nodata : float
        Value that marks a cell without data.
    kept_share : float
        Share of the centre-sampled thickness under which the bottom moves down, from `[model.top]`.

    Returns
    -------
    np.ndarray
        Bottom of each cell, in m.
    """
    valid = (
        np.isfinite(top)
        & np.isfinite(bottom)
        & np.isfinite(centroid_top)
        & (top > nodata)
        & (bottom > nodata)
        & (centroid_top > nodata)
    )
    column = np.maximum(centroid_top - bottom, float(min_thickness))
    floor = np.maximum(float(min_thickness), kept_share * column)
    follows = valid & (top < centroid_top) & (top - bottom < floor)
    return np.where(follows, top - column, bottom) if follows.any() else bottom


# %% the top of the cells
def channel_pixels(site: Site, buffer_px: int) -> np.ndarray | None:
    """DEM pixels on the stream network drawn from the DEM, None when the site has none.

    The full-extent network is read, so the cells outside the catchment keep their channels.
    Each DEM pixel takes the stream pixel that holds its centre, then the mask is dilated by
    `buffer_px` pixels.

    Parameters
    ----------
    site : Site
        Site with its DEM and stream rasters.
    buffer_px : int
        Pixels added on each side of the streams, from `[model.top]`.

    Returns
    -------
    np.ndarray | None
        Boolean mask on the DEM grid, or None.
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

    Parameters
    ----------
    grid : Grid
        Mesh of the model.
    site : Site
        Site with its DEM and stream rasters.
    centroid_top : np.ndarray
        Top sampled at the cell centres, in m. From `model.surface.sample_bilinear` or set in
        `model.column._surfaces_on_cells`.
    sampling : TopOptions
        Statistics of `[model.top]`. From `ColumnOptions.top`.
    labels : np.ndarray | None, optional
        Cell id of each DEM pixel, None to let `mesh.cells.zonal_top` find them. From
        `model.column.regular_pixel_cells`.
    active : np.ndarray | None, optional
        Cells to reduce, None for all of them. Set in `model.column._zonal_regular_top`.
    bottom : np.ndarray | None, optional
        Bottom of each cell in m, None for no minimum thickness. Set in
        `model.column._surfaces_on_cells`.

    Returns
    -------
    np.ndarray
        Top of each cell, in m.
    """
    from hydromodpy.mesh.cells import zonal_top

    channels = None
    if sampling.channel != "none":
        channels = channel_pixels(site, sampling.channel_buffer)
        if channels is None:
            warn(
                "[model.top]: no stream network was drawn from the DEM, every pixel is "
                "hillslope; write [site] streams",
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


def active_groups(
    grid: Grid, idomain: np.ndarray, lakes: Iterable[Iterable[int]] = ()
) -> np.ndarray:
    """The size of each group of active cells the water can cross, largest first.

    Two cells are joined by a face in one layer, or one above the other with only pass-through
    cells between them. The level of a lake joins the active cells it touches.

    Parameters
    ----------
    grid : Grid
        Mesh of the model.
    idomain : np.ndarray
        Activity of each layer and cell, (nlay, n), 0 off the model and -1 for a pass-through.
    lakes : Iterable[Iterable[int]], optional
        Cells of each lake. From `LakesOnMesh.cells`.

    Returns
    -------
    np.ndarray
        Number of active cells of each group, empty without an active cell.
    """
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components

    idomain = np.atleast_2d(idomain)
    nlay, n = idomain.shape
    active, crossed = idomain > 0, idomain != 0
    node = np.arange(nlay * n).reshape(nlay, n)
    a, b = grid.face_cells.T
    beside = active[:, a] & active[:, b]
    above = crossed[:-1] & crossed[1:]
    links = [(node[:, a][beside], node[:, b][beside]), (node[:-1][above], node[1:][above])]
    size = nlay * n
    for cells in lakes:
        inside = np.zeros(n, dtype=bool)
        inside[np.fromiter(cells, dtype=np.int64)] = True
        touched = active & inside
        for lake_side, bank in ((a, b), (b, a)):
            shore = inside[lake_side] & ~inside[bank]
            facing = (idomain[:, lake_side[shore]] == 0) & active[:, bank[shore]]
            touched[:, bank[shore]] |= facing
        links.append((np.full(int(touched.sum()), size), node[touched]))
        size += 1
    head, tail = (np.concatenate(ends) for ends in zip(*links, strict=True))
    graph = coo_matrix((np.ones(head.size, dtype=np.int8), (head, tail)), shape=(size, size))
    labels = connected_components(graph, directed=False)[1][: nlay * n]
    sizes = np.bincount(labels[active.ravel()])
    return np.sort(sizes[sizes > 0])[::-1]


def warn_of_cells_cut_off(
    grid: Grid, idomain: np.ndarray, lakes: Iterable[Iterable[int]] = ()
) -> None:
    """Warn when the active cells form several groups that no water joins.

    Parameters
    ----------
    grid : Grid
        Mesh of the model. From `Given.grid`.
    idomain : np.ndarray
        Activity of each layer and cell, (nlay, n), once the lakes are dug. From `Column.idomain`.
    lakes : Iterable[Iterable[int]], optional
        Cells of each lake. From `LakesOnMesh.cells`.
    """
    sizes = active_groups(grid, idomain, lakes)
    if sizes.size > 1:
        warn(
            f"the active cells form {sizes.size} groups that no water joins, the largest of "
            f"{sizes[0]} cells and the others of {sizes[1:].sum()} cells in all. A group cut off "
            "takes its heads from its own boundaries only, and has none without one: check the "
            "extent of the site and the maps of [model]"
        )


def regular_pixel_cells(frame: surface.Frame, nrow: int, ncol: int) -> np.ndarray:
    """Cell id `row * ncol + col` of every DEM pixel, on a regular grid over the DEM extent.

    A pixel belongs to the cell whose box holds its centre.

    Parameters
    ----------
    frame : surface.Frame
        Extent and pixel size of the DEM, from `model.surface.frame_of`.
    nrow : int
        Number of rows of the regular grid.
    ncol : int
        Number of columns of the regular grid.

    Returns
    -------
    np.ndarray
        Cell ids on the DEM grid, (rows, columns).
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

    Parameters
    ----------
    grid : Grid
        Regular mesh of the model.
    site : Site
        Site with its DEM and stream rasters.
    top : np.ndarray
        Top of each cell resampled from the DEM, in m. Set in `model.column._surfaces_on_cells`.
    bottom : np.ndarray
        Bottom of each cell, in m. Set in `model.column._surfaces_on_cells`.
    sampling : TopOptions
        Statistics of `[model.top]`. From `ColumnOptions.top`.
    nodata : float
        Value that marks a cell without data.

    Returns
    -------
    np.ndarray
        Top of each cell, in m.
    """
    if site.dem.size < sampling.pixels_per_cell * grid.n_cells * (1.0 - GRID_MATCH_RTOL):
        warn(
            f"[model.top]: a grid cell covers fewer than {sampling.pixels_per_cell:g} DEM pixels, "
            "the resampled top is kept; coarsen [mesh] cell_size",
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
    """Lower off-centre river-crossing cells to their lowest DEM pixel (m).

    Parameters
    ----------
    grid : Grid
        Unstructured mesh of the model, with its river chains.
    site : Site
        Site with its DEM.
    centroid_top : np.ndarray
        Top sampled at the cell centres, in m. From `model.surface.sample_bilinear`.
    bottom : np.ndarray
        Bottom of each cell, in m. Set in `model.column._surfaces_on_cells`.
    nodata : float
        Value that marks a cell without data.

    Returns
    -------
    np.ndarray
        Top of each cell, in m.
    """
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


# %% the layers
def check_grid_matches_dem(grid: Grid, frame: surface.Frame) -> None:
    """Refuse a regular mesh whose bounds or cell spacing deviate from the source DEM.

    Parameters
    ----------
    grid : Grid
        Regular mesh of the model.
    frame : surface.Frame
        Extent and pixel size of the DEM, from `model.surface.frame_of`.

    Raises
    ------
    MeshError
        When bounds or spacing differ from the DEM beyond the relative tolerance (E303).
    """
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
    """Sample the top, the bottom and the layer bases on the mesh cells.

    Parameters
    ----------
    grid : Grid
        Mesh of the model.
    site : Site
        Site with its DEM.
    options : ColumnOptions
        Keys of `[model]` that place the column.
    maps : Mapping[str, np.ndarray]
        Maps of `[data.maps]` on the DEM grid, by name. Set in `model.column.layered_column`.

    Returns
    -------
    top : np.ndarray
        Top of each cell, in m.
    bottom : np.ndarray
        Bottom of each cell, in m.
    bases : dict[str, np.ndarray]
        Base of each mapped layer on the cells, by map name.
    """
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
    bottom = bottom_under_lowered_top(
        top, centroid_top, bottom, sampling.min_thickness, nodata, sampling.kept_share
    )
    return top, bottom, {name: surface.sample_bilinear(v, frame, x, y) for name, v in bases.items()}


def layered_column(
    grid: Grid, site: Site, options: ColumnOptions, maps: Mapping[str, np.ndarray] | None = None
) -> Column:
    """Build the layered `Column` (m) on any mesh; inactive cells get nodata and `idomain = 0`.

    `maps` holds the maps of `[data.maps]` the options name, on the DEM grid of the site.

    Parameters
    ----------
    grid : Grid
        Mesh of the model.
    site : Site
        Site with its DEM.
    options : ColumnOptions
        Keys of `[model]` that place the column.
    maps : Mapping[str, np.ndarray] | None, optional
        Maps of `[data.maps]` the options name, on the DEM grid of the site, None for none.

    Returns
    -------
    Column
        Column with the layers of `[model]`.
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
    """Build a one-layer `Column` (m) sampled at cell centres, falling back to finite corners.

    Parameters
    ----------
    grid : Grid
        Mesh of the model.
    site : Site
        Site with its DEM.
    options : ColumnOptions
        Keys of `[model]` that place the column.
    maps : Mapping[str, np.ndarray] | None, optional
        Maps of `[data.maps]` the options name, on the DEM grid of the site, None for none.

    Returns
    -------
    Column
        One-layer column.
    """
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


# %% options, registries and rules


class Thickness(Options):
    """[model.thickness] the aquifer thickness under the ground: one value, or a map."""

    shorthand = "value"
    choices = ({"value": (), "map": ("scale", "offset", "min_thickness")},)
    ties = (needs_one(None, "value", "map"),)

    value: Length | None = user(
        None,
        gt=0,
        unit="m",
        unset="the thickness comes from map",
        examples=["30 m"],
        description="Thickness of the aquifer, the same under every point of the ground.",
    )
    map: str | None = user(
        None,
        unset="the thickness is value",
        examples=["weathered_thickness"],
        description="Name of a map of [data.maps] that gives the thickness, in m.",
    )
    scale: float = user(
        1.0,
        gt=0,
        unit="-",
        description="Factor on the map, one number to calibrate.",
        fit="log",
    )
    offset: Length = user(
        0.0, unit="m", description="Thickness added to the map once it is scaled."
    )
    min_thickness: Length = expert(
        1.0,
        gt=0,
        unit="m",
        description="Least thickness of the aquifer, where the map gives less.",
    )


class Bottom(Options):
    """[model.bottom] the altitude of the aquifer bottom: one value, or a map."""

    shorthand = "value"
    choices = ({"value": ("min_thickness",), "map": ("offset", "min_thickness")},)
    ties = (needs_one(None, "value", "map"),)

    value: Length | None = user(
        None,
        unit="m",
        unset="the altitude comes from map",
        examples=["-20 m"],
        description="Altitude of a flat bottom.",
    )
    map: str | None = user(
        None,
        unset="the altitude is value",
        examples=["substratum"],
        description="Name of a map of [data.maps] that gives the altitude of the bottom, in m.",
    )
    offset: Length = user(
        0.0,
        unit="m",
        description="Height added to the map.",
        fit="linear",
    )
    min_thickness: Length = expert(
        1.0,
        gt=0,
        unit="m",
        description="Least thickness of the aquifer. Where the ground comes closer to the bottom, "
        "the bottom goes down.",
    )


class TopOptions(Options):
    """[model.top] how the top of a cell is read from the DEM.

    `"cell_centre"` samples the DEM at the centre. A `statistic` reduces every pixel of the
    cell instead, and `channel` the stream pixels of a cell that holds some.
    """

    statistic: Literal["mean", "median", "min", "max", "p10", "p25"] | None = expert(
        None,
        unset="the altitude of the DEM at the centre of the cell",
        examples=["median"],
        description="Statistic of the DEM pixels of a cell without a stream. p10 and p25 are the "
        "10 % and 25 % lowest altitudes.",
    )
    channel: Literal["min", "p10", "p25", "median", "mean", "none"] = expert(
        "min",
        description="Statistic of the stream pixels of a cell that holds some, read with a "
        "statistic. none treats them as the other pixels.",
    )
    channel_buffer: int = expert(
        0, ge=0, unit="pixels", description="Width added on each side of the stream pixels."
    )
    spike_guard: Length = expert(
        2.0,
        ge=0,
        unit="m",
        description="A cell whose statistic is further than this from the altitude at its centre "
        "takes the altitude at its centre. 0 keeps every statistic.",
    )
    min_pixels: int = dev(
        3,
        ge=1,
        unit="pixels",
        description="Fewest pixels a cell needs for a statistic. With fewer it takes the altitude "
        "at its centre.",
    )
    pixels_per_cell: float = dev(
        2.0,
        gt=0,
        unit="-",
        description="Fewest DEM pixels per cell, on average, for a statistic on a regular grid. "
        "Under it some cells hold one pixel and others two, and the top looks like a checkerboard.",
    )
    min_thickness: Length = expert(
        0.1,
        ge=0,
        unit="m",
        description="Thickness kept under a top that a statistic or a stream lowered.",
    )
    kept_share: float = dev(
        0.1,
        ge=0,
        le=1,
        unit="-",
        description="A lowered top moves the bottom down with it when less than this share of the "
        "thickness is left. 0 moves the bottom only to keep min_thickness.",
    )

    short_form = {"const": "cell_centre"}

    @classmethod
    def expand(cls, value: Any) -> Any:
        """`"cell_centre"` is the table without a statistic.

        Parameters
        ----------
        value : Any
            Value written for `[model.top]`, a table or `"cell_centre"`.

        Returns
        -------
        Any
            Empty table for `"cell_centre"`, else the value unchanged.
        """
        return {} if value == "cell_centre" else value

    @property
    def zonal(self) -> bool:
        """Whether the pixels of the cell are reduced by a statistic."""
        return self.statistic is not None


class ColumnOptions(Options):
    """The keys of [model] that place the column of a cell: its top, its bottom, its layers."""

    choices = ({"thickness": (), "bottom": ()},)

    thickness: Thickness | None = user(
        None,
        unset="the bottom is written, else assumed_thickness",
        examples=["30 m", {"map": "weathered_thickness"}],
        description="Thickness of the aquifer under the ground.",
        fit="log",
    )
    bottom: Bottom | None = user(
        None,
        unset="the bottom is the ground less the thickness",
        examples=["-20 m", {"map": "substratum"}],
        description="Altitude of the bottom of the aquifer.",
        fit="linear",
    )
    assumed_thickness: Length = expert(
        50.0,
        gt=0,
        unit="m",
        description="Thickness of the aquifer when neither thickness nor bottom is written. 50 m "
        "is the order of a weathered bedrock.",
    )
    outlier_ratio: float = dev(
        10.0,
        gt=1.0,
        unit="-",
        description="A warning says when a cell is this many times thicker than the median, and "
        "thicker than `outlier_thickness`. A missing value read as an altitude does this.",
    )
    outlier_thickness: Length = dev(
        500.0,
        gt=0,
        unit="m",
        description="Thickness under which no cell is reported as an outlier. An aquifer may be "
        "thin nearly everywhere and deeper in a few places.",
    )
    layers: Layers = user(
        default_factory=Layers,
        examples=[3, {"n": 5, "growth": 1.5}],
        description="Layers the aquifer is cut in, from the ground to the bottom.",
    )
    top: TopOptions = expert(
        default_factory=TopOptions, description="How the top of a cell is read from the DEM."
    )

    @property
    def map_names(self) -> tuple[str, ...]:
        """The maps of [data.maps] the column reads."""
        depth = [
            rule.map for rule in (self.thickness, self.bottom) if rule is not None and rule.map
        ]
        return (*depth, *self.layers.map_names)
