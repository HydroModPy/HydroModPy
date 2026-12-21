"""Cells of a grid: sides, rivers, labels, rasters, polygons, lines, barriers, regions.

Every consumer reads the cells that carry a side, a stream or a named family through these
functions, whatever the mesh engine. A cell is a row of `Grid.cells`, a family comes from
the face table and the chains of the grid. A vector layer (a watershed, a lake, a
geology polygon) reaches the cells through `vector_cell_mask`, `watershed_cell_mask` or
`cell_area_fraction`, by touch, by centre or by shared area.

A head fixed on a side is applied to the cells `side_cells` names. They are not at the
same distance from the side on every engine: half a cell on a regular grid, a third of a
triangle height on triangles, nothing on a mesh centred on its generators. The grid keeps
that position and `annotate_side_cells` states it.
"""

from __future__ import annotations

import warnings
from dataclasses import dataclass

import numpy as np

from hydromodpy.errors import MeshError
from hydromodpy.grid import (
    Geometry,
    Grid,
    amend,
    cell_polygons,
    edge_between,
    edge_ids,
    geometry,
)
from hydromodpy.mesh.inputs import BARRIERS, RIVERS

SIDE_IDS = ("west_side", "east_side", "south_side", "north_side")
"""Side ids, as the flow configuration names them."""

_RIVER_LABELS = frozenset({"stream", "river"})
"""The support labels that mean the river cells."""

_CENTRE_TOLERANCE_REL = 1.0e-6
"""Share of the cell size within which a centre lies on a box side."""

_CENTRE_TOLERANCE_ABS_M = 1.0e-9
"""Smallest distance [m] at which a centre still lies on a box side."""

ON_LINE_SHARE = 0.5
"""A family face lies on a barrier line when its midpoint is within this share of its
length from the line: the faces along a lake shore follow the resampled ring."""

ON_CENTRE_SHARE = 1.0e-9
"""A cell centre lies on a barrier line when it is closer than this share of the median
centre-to-centre link."""

SIDE_SHIFT_SHARE = 1.0e-6
"""How far left a line through cell centres is tested, as a share of the median link."""

_TIE_TOLERANCE_M = 1.0e-6
"""Distance under which a crossing point counts as lying on a cell edge. A crossing found
in floating point lands a few ulps off the edge it should sit on, about 1e-9 m at
Lambert-93 magnitudes."""

ZONAL_LOWERED_TOL_M = 1.0e-6
"""A zonal top this far below the centre sample counts as lowered: a real incision,
not the float noise of the zonal mean."""

_PERCENTILE = {"p10": 10.0, "p25": 25.0}
_STATS = ("mean", "median", "min", "max", "p10", "p25")


# Sides, rivers and labels.


def face_rows(grid: Grid, family: str) -> np.ndarray:
    """Boolean mask over the rows of the face table that belong to one family."""
    table = grid.faces
    if table is None:
        return np.zeros(0, dtype=bool)
    if family not in table.names:
        return np.zeros(table.family.size, dtype=bool)
    return table.family == table.names.index(family)


def side_cells(grid: Grid, side: str) -> np.ndarray:
    """Sorted ids of the cells that carry one outer side (`west_side`, ...).

    The cells are those with a face in the family `boundary:<side>`. On a mesh centred on
    its generators a fixed head belongs on the boundary, so the side takes the cells whose
    centre lies on it, within 1e-6 of the cell size, and falls back to the cells with a
    face on the side, with a warning, when no centre lies there.
    """
    if side not in SIDE_IDS:
        raise MeshError(f"unsupported side id {side!r}, use one of {SIDE_IDS}", code="E303")
    touching = grid.family(f"boundary:{side.removesuffix('_side')}")
    if grid.center_kind != "generator":
        return touching
    centred = _cells_centred_on_side(grid, side)
    if centred.size:
        return centred
    if touching.size:
        warnings.warn(
            f"no cell of the mesh is centred on {side}, the {touching.size} cells with a "
            "face on it carry it instead",
            stacklevel=2,
        )
    return touching


def _box_edge(grid: Grid, side: str) -> tuple[int, float]:
    axis = 0 if side in ("west_side", "east_side") else 1
    column = np.asarray(grid.vertices, dtype=float)[:, axis]
    return axis, float(column.min() if side in ("west_side", "south_side") else column.max())


def _cells_centred_on_side(grid: Grid, side: str) -> np.ndarray:
    axis, edge = _box_edge(grid, side)
    size = np.sqrt(geometry(grid).areas)
    tolerance = np.maximum(_CENTRE_TOLERANCE_ABS_M, _CENTRE_TOLERANCE_REL * size)
    return np.flatnonzero(np.abs(grid.centres[:, axis] - edge) <= tolerance)


def stream_cells(grid: Grid) -> np.ndarray:
    """Sorted ids of the river cells: both sides of every `rivers` face, else its chains."""
    rows = face_rows(grid, RIVERS)
    if rows.any():
        cells = np.concatenate([grid.faces.cell_a[rows], grid.faces.cell_b[rows]])
        return np.unique(cells[cells >= 0])
    parts = [chain.cells for chain in grid.chains if chain.family == RIVERS]
    return np.unique(np.concatenate(parts)) if parts else np.empty(0, dtype=np.int64)


def label_cells(grid: Grid, label: str) -> np.ndarray:
    """Sorted ids of the cells one support label selects, empty when it matches nothing.

    `stream` and `river` give the river cells, a side id the cells of that side, and
    `boundary:<name>` every cell with a face in that boundary family.
    """
    text = str(label).strip()
    if text in _RIVER_LABELS:
        return stream_cells(grid)
    if text in SIDE_IDS:
        return side_cells(grid, text)
    if text.startswith("boundary:"):
        return grid.family(text)
    return np.empty(0, dtype=np.int64)


def side_center_offset_m(grid: Grid) -> np.ndarray:
    """Distance [m] from the centre of each side cell to its side, on the four box sides."""
    distances = []
    for side in SIDE_IDS:
        cells = side_cells(grid, side)
        if cells.size == 0:
            continue
        axis, edge = _box_edge(grid, side)
        distances.append(np.abs(grid.centres[cells, axis] - edge))
    return np.concatenate(distances) if distances else np.empty(0, dtype=float)


def annotate_side_cells(grid: Grid, statement: str) -> Grid:
    """The grid with the engine's side statement added to its notes."""
    return amend(grid, notes=(*grid.notes, statement))


# Raster on cells.


@dataclass(frozen=True)
class ZonalTop:
    """Per-cell top from a DEM, with its provenance."""

    top: np.ndarray  # (n_cells,) zonal where trusted, centroid sample elsewhere
    n_pixels: np.ndarray  # (n_cells,) finite DEM pixels inside each cell
    n_channel_pixels: np.ndarray  # (n_cells,) finite channel pixels inside each cell
    is_channel: np.ndarray  # (n_cells,) bool, the cell holds a channel pixel
    used_zonal: np.ndarray  # (n_cells,) bool, the cell took a zonal value
    info: dict[str, float]


def rasterize_cell_ids(grid: Grid, *, transform, out_shape: tuple[int, int]) -> np.ndarray:
    """Burn each cell polygon id into a raster (fill -1, int32).

    A pixel belongs to the cell whose polygon contains its centre. `transform` is the
    rasterio order (a, b, c, d, e, f).
    """
    from rasterio import Affine
    from rasterio.features import rasterize

    polygons = cell_polygons(grid.vertices, grid.cells, keep_invalid=True)
    shapes = [(polygon, cid) for cid, polygon in enumerate(polygons) if polygon is not None]
    if not shapes:
        return np.full(out_shape, -1, dtype=np.int32)
    return rasterize(
        shapes,
        out_shape=out_shape,
        transform=Affine(*tuple(transform)[:6]),
        fill=-1,
        all_touched=False,
        dtype=np.int32,
    )


def _grouped_reduce(labels: np.ndarray, values: np.ndarray, *, n_cells: int, stat: str):
    """Per-cell statistic over the pixels whose label is the cell id (NaN if empty).

    Only pixels with a finite value and `0 <= label < n_cells` contribute.
    """
    if stat not in _STATS:
        raise MeshError(f"unsupported zonal stat {stat!r}, use one of {_STATS}", code="E303")
    from scipy import ndimage

    lab = np.asarray(labels, dtype=np.int64)
    vals = np.asarray(values, dtype=float)
    keep = np.isfinite(vals) & (lab >= 0) & (lab < n_cells)
    lab = np.where(keep, lab, -1)
    index = np.arange(n_cells)
    if stat == "mean":
        out = ndimage.mean(vals, lab, index)
    elif stat == "min":
        out = ndimage.minimum(vals, lab, index)
    elif stat == "max":
        out = ndimage.maximum(vals, lab, index)
    elif stat == "median":
        out = ndimage.median(vals, lab, index)
    else:
        pct = _PERCENTILE[stat]
        out = ndimage.labeled_comprehension(
            vals, lab, index, lambda a: float(np.percentile(a, pct)), float, np.nan
        )
    return np.asarray(out, dtype=float)


def _pixel_counts(labels: np.ndarray, n_cells: int) -> np.ndarray:
    lab = np.asarray(labels, dtype=np.int64).reshape(-1)
    keep = (lab >= 0) & (lab < n_cells)
    return np.bincount(lab[keep], minlength=n_cells)[:n_cells]


def zonal_top(
    *,
    grid: Grid | None = None,
    labels: np.ndarray | None = None,
    active: np.ndarray | None = None,
    dem: np.ndarray,
    transform,
    out_shape: tuple[int, int],
    centroid_top: np.ndarray,
    nodata: float = -9999.0,
    channel_mask: np.ndarray | None = None,
    hillslope_stat: str = "median",
    channel_stat: str = "min",
    min_pixels: int = 3,
    spike_guard_tol_m: float = 2.0,
    bottom: np.ndarray | None = None,
    min_thickness_m: float = 0.1,
) -> ZonalTop:
    """Zonal per-cell top from the DEM, thalweg-preserving on channel cells.

    A single bilinear sample at the cell centre aliases an incised channel, since the centre
    often lands on a bank. This reduces every DEM pixel whose centre falls inside a cell,
    with `channel_stat` on a cell that holds a channel pixel and `hillslope_stat` on the
    others. `centroid_top` is the single-sample projection, kept for cells finer than
    `min_pixels` pixels, for cells the raster does not cover and as the reference of the
    spike guard on hillslope cells. `active` leaves the other cells on `centroid_top`.
    `min_thickness_m` keeps a lowered top above `bottom`. Pixels come from `labels`, or
    from `grid` burned on the DEM grid.
    """
    dem = np.asarray(dem, dtype=float)
    centroid_top = np.asarray(centroid_top, dtype=float).reshape(-1)
    n_cells = int(centroid_top.shape[0])
    live = (
        np.ones(n_cells, dtype=bool)
        if active is None
        else np.asarray(active, dtype=bool).reshape(-1)
    )
    if labels is None:
        if grid is None:
            raise MeshError("zonal_top needs a grid or the pixel labels", code="E303")
        labels = rasterize_cell_ids(grid, transform=transform, out_shape=out_shape)
    finite = np.isfinite(dem) & (dem != float(nodata))
    labels = np.asarray(labels)
    in_live = (labels >= 0) & (labels < n_cells)
    labels = np.where(in_live & live[np.clip(labels, 0, n_cells - 1)], labels, -1)
    lab_all = np.where(finite, labels, -1)
    counts = _pixel_counts(lab_all, n_cells)
    hill_val = _grouped_reduce(lab_all, dem, n_cells=n_cells, stat=hillslope_stat)

    if channel_mask is not None:
        chan = np.asarray(channel_mask, dtype=bool)
        lab_chan = np.where(finite & chan, labels, -1)
        ch_counts = _pixel_counts(lab_chan, n_cells)
        ch_val = _grouped_reduce(lab_chan, dem, n_cells=n_cells, stat=channel_stat)
        is_channel = (ch_counts >= 1) & live
    else:
        ch_counts = np.zeros(n_cells, dtype=int)
        ch_val = np.full(n_cells, np.nan)
        is_channel = np.zeros(n_cells, dtype=bool)

    enough = counts >= int(min_pixels)
    use_channel = is_channel & np.isfinite(ch_val) & (counts >= 1)
    use_hill = (~use_channel) & enough & np.isfinite(hill_val)
    top = np.where(use_channel, ch_val, np.where(use_hill, hill_val, centroid_top))
    used_zonal = use_channel | use_hill

    # A zonal value far from the centre sample on a hillslope cell signals nodata or edge
    # contamination. Channel cells are lowered on purpose, so they are exempt.
    n_spike = 0
    if spike_guard_tol_m > 0:
        bad = (
            use_hill & np.isfinite(centroid_top) & (np.abs(top - centroid_top) > spike_guard_tol_m)
        )
        n_spike = int(np.count_nonzero(bad))
        top = np.where(bad, centroid_top, top)
        used_zonal = used_zonal & ~bad

    n_thickness_clamped = 0
    if bottom is not None and min_thickness_m > 0:
        floor = np.asarray(bottom, dtype=float).reshape(-1) + float(min_thickness_m)
        clamp = live & np.isfinite(floor) & np.isfinite(top) & (top < floor)
        n_thickness_clamped = int(np.count_nonzero(clamp))
        top = np.where(clamp, floor, top)

    delta = top - centroid_top
    lowered = used_zonal & (delta < -ZONAL_LOWERED_TOL_M)
    info = {
        "n_cells": float(int(live.sum())),
        "n_zonal": float(int(used_zonal.sum())),
        "n_channel_cells": float(int(is_channel.sum())),
        "n_centroid_fallback": float(int((live & ~used_zonal).sum())),
        "n_spike_reverted": float(n_spike),
        "n_thickness_clamped": float(n_thickness_clamped),
        "n_lowered": float(int(lowered.sum())),
        "max_lowered_m": float(-delta[lowered].min()) if lowered.any() else 0.0,
        "mean_lowered_m": float(-delta[lowered].mean()) if lowered.any() else 0.0,
    }
    return ZonalTop(
        top=top,
        n_pixels=counts,
        n_channel_pixels=ch_counts,
        is_channel=is_channel,
        used_zonal=used_zonal,
        info=info,
    )


# Vector layers on cells.


def _in_grid_crs(geometries, grid_crs: str | None, geometry_crs) -> list:
    """The non-empty geometries in the CRS of the grid, both CRS being mandatory."""
    from pyproj import CRS, Transformer
    from shapely.ops import transform

    for name, value in (("grid", grid_crs), ("geometry", geometry_crs)):
        if value is None or (isinstance(value, str) and not value.strip()):
            raise MeshError(
                f"the overlay needs the {name} CRS, a mesh keeps bare coordinates: "
                "give both frames",
                code="E303",
            )
    target, source = CRS.from_user_input(grid_crs), CRS.from_user_input(geometry_crs)
    parts = [g for g in geometries if g is not None and not g.is_empty]
    if not parts or source.equals(target):
        return parts
    project = Transformer.from_crs(source, target, always_xy=True).transform
    return [transform(project, g) for g in parts]


def vector_cell_mask(
    grid: Grid,
    geometries,
    *,
    geometry_crs,
    distance_m: float = 0.0,
    rule: str = "touch",
    polygons: np.ndarray | None = None,
) -> np.ndarray:
    """Boolean per-cell mask of the cells one vector layer reaches.

    `rule="touch"` keeps every cell the geometry intersects; `rule="centroid"` keeps the
    cells whose centre the geometry contains. `distance_m` widens the touch test to every
    cell within that distance, and is refused with the centroid rule. `polygons` is
    `cell_polygons(grid.vertices, grid.cells)` when the caller already holds it.
    """
    from shapely.strtree import STRtree

    if rule not in ("touch", "centroid"):
        raise MeshError(f"rule must be 'touch' or 'centroid', got {rule!r}", code="E303")
    if rule == "centroid" and float(distance_m) > 0.0:
        raise MeshError(
            "distance_m widens a touch rule and cannot go with rule='centroid': pick one",
            code="E303",
        )
    if polygons is None:
        polygons = cell_polygons(grid.vertices, grid.cells)
    mask = np.zeros(polygons.shape[0], dtype=bool)
    parts = _in_grid_crs(geometries, grid.crs, geometry_crs)
    if not parts:
        return mask
    usable = np.array([polygon is not None for polygon in polygons], dtype=bool)
    if not usable.any():
        return mask
    kept = list(polygons[usable])
    query = np.empty(len(parts), dtype=object)
    query[:] = parts
    if rule == "centroid":
        # The tree holds the cell centroids, so "the geometry contains the cell" is the
        # raster all_touched=False rule.
        hits = STRtree([polygon.centroid for polygon in kept]).query(query, predicate="contains")
    elif float(distance_m) > 0.0:
        hits = STRtree(kept).query(query, predicate="dwithin", distance=float(distance_m))
    else:
        hits = STRtree(kept).query(query, predicate="intersects")
    if hits.size:
        mask[np.flatnonzero(usable)[np.unique(hits[1])]] = True
    return mask


def watershed_cell_mask(grid: Grid, watershed, *, geometry_crs) -> np.ndarray:
    """Boolean per-cell mask of the cells whose centre the watershed polygon covers.

    The catchment series of a run and the discharge of its calibration trial are summed
    over these cells, so a run and its trial read one support. `watershed` is the polygon
    (or polygons) of the delineated catchment, in `geometry_crs`.
    """
    return vector_cell_mask(grid, watershed, geometry_crs=geometry_crs, rule="centroid")


def cell_area_fraction(
    grid: Grid, geometries, *, geometry_crs, polygons: np.ndarray | None = None
) -> np.ndarray:
    """Share of each cell's area inside an areal layer, in [0, 1].

    A cell the layer contains gets 1, a cell it misses gets 0, and a cell its outline
    crosses gets the area of the intersection over the area of the cell.
    """
    import shapely

    if polygons is None:
        polygons = cell_polygons(grid.vertices, grid.cells)
    fraction = np.zeros(polygons.shape[0], dtype=float)
    parts = _in_grid_crs(geometries, grid.crs, geometry_crs)
    if not parts:
        return fraction
    region = shapely.union_all(parts)
    if region.is_empty:
        return fraction
    usable = np.flatnonzero(np.array([polygon is not None for polygon in polygons], dtype=bool))
    if not usable.size:
        return fraction
    cells = np.asarray(polygons[usable], dtype=object)
    shapely.prepare(region)
    inside = shapely.contains(region, cells)
    crossed = ~inside & shapely.intersects(region, cells)
    fraction[usable[inside]] = 1.0
    if np.any(crossed):
        cut = cells[crossed]
        area = shapely.area(cut)
        shared = shapely.area(shapely.intersection(cut, region))
        with np.errstate(divide="ignore", invalid="ignore"):
            share = np.where(area > 0.0, shared / area, 0.0)
        fraction[usable[crossed]] = np.clip(share, 0.0, 1.0)
    return fraction


# Lines on cells.


@dataclass(frozen=True)
class LineCrossingMask:
    """The cells a linework crosses, and how many line parts needed the fallback."""

    mask: np.ndarray
    n_fallback_parts: int
    n_outside_parts: int


def _line_parts(geometries) -> list:
    """The lines of non-zero length of geometries, multi-part ones opened. A non-line is refused."""
    from shapely.geometry import LineString
    from shapely.geometry.base import BaseMultipartGeometry

    def open_up(items):
        for item in items:
            if item is None:
                continue
            if isinstance(item, LineString):
                if not item.is_empty:
                    yield item
            elif isinstance(item, BaseMultipartGeometry):
                yield from open_up(item.geoms)
            else:
                raise MeshError(
                    f"the crossing rule rasterizes lines, got a {item.geom_type}: give lines",
                    code="E303",
                )

    return [line for line in open_up(geometries) if line.length > 0.0]


def line_crossing_cell_mask(
    grid: Grid,
    geometries,
    *,
    geometry_crs,
    active: np.ndarray | None = None,
    polygons: np.ndarray | None = None,
) -> LineCrossingMask:
    """Mask of the cells holding a point where a line crosses the face graph.

    The face graph joins the centres of every two cells that share an edge; a boundary
    cell also joins its centre to the midpoint of each unshared edge. The result is thin,
    neither Bresenham nor all-touched. Ties are conservative: a crossing on an edge marks
    both cells. A line part that crosses no segment marks the cell holding its midpoint,
    and a part that enters no usable cell marks nothing. `active` is applied last.
    """
    import shapely
    from shapely.strtree import STRtree

    if polygons is None:
        polygons = cell_polygons(grid.vertices, grid.cells)
    n_cells = int(polygons.shape[0])
    mask = np.zeros(n_cells, dtype=bool)
    points = np.asarray(grid.centres, dtype=float)[:, :2]
    parts = _line_parts(_in_grid_crs(geometries, grid.crs, geometry_crs))
    usable = np.array([polygon is not None for polygon in polygons], dtype=bool)
    usable &= np.isfinite(points).all(axis=1)
    if not parts or not usable.any():
        return LineCrossingMask(mask=mask, n_fallback_parts=0, n_outside_parts=len(parts))

    graph = _face_graph_segments(grid, points, usable=usable)
    cell_index = np.flatnonzero(usable)
    cell_tree = STRtree(polygons[usable])

    coords, owner = shapely.get_coordinates(np.asarray(parts, dtype=object), return_index=True)
    same_part = owner[:-1] == owner[1:]
    pieces = shapely.linestrings(np.stack([coords[:-1][same_part], coords[1:][same_part]], axis=1))
    piece_part = owner[:-1][same_part]

    marked_parts = np.zeros(len(parts), dtype=bool)
    if graph.size and pieces.size:
        piece_hit, graph_hit = STRtree(graph).query(pieces, predicate="intersects")
        crossings = shapely.intersection(pieces[piece_hit], graph[graph_hit])
        # A Point stays a point, a MultiPoint splits, a line lying on a segment keeps its ends.
        xy, which = shapely.get_coordinates(crossings, return_index=True)
        if xy.size:
            point_hit, cell_hit = cell_tree.query(
                shapely.points(xy), predicate="dwithin", distance=_TIE_TOLERANCE_M
            )
            mask[cell_index[cell_hit]] = True
            marked_parts[piece_part[piece_hit[which[point_hit]]]] = True

    missing = np.flatnonzero(~marked_parts)
    n_fallback = 0
    n_outside = 0
    if missing.size:
        missing_parts = np.asarray(parts, dtype=object)[missing]
        midpoints = shapely.line_interpolate_point(missing_parts, 0.5, normalized=True)
        point_hit, cell_hit = cell_tree.query(
            midpoints, predicate="dwithin", distance=_TIE_TOLERANCE_M
        )
        mask[cell_index[cell_hit]] = True
        held = np.zeros(missing.size, dtype=bool)
        held[point_hit] = True
        stray = np.flatnonzero(~held)
        if stray.size:
            part_hit, polygon_hit = cell_tree.query(missing_parts[stray], predicate="intersects")
            if part_hit.size:
                distance = shapely.distance(
                    cell_tree.geometries[polygon_hit], midpoints[stray][part_hit]
                )
                order = np.lexsort((distance, part_hit))
                first = np.ones(order.size, dtype=bool)
                first[1:] = part_hit[order][1:] != part_hit[order][:-1]
                mask[cell_index[polygon_hit[order][first]]] = True
                held[stray[np.unique(part_hit)]] = True
        n_fallback = int(held.sum())
        n_outside = int(missing.size - n_fallback)

    if active is not None:
        mask &= np.asarray(active, dtype=bool).reshape(-1)
    return LineCrossingMask(mask=mask, n_fallback_parts=n_fallback, n_outside_parts=n_outside)


def _face_graph_segments(grid: Grid, centres: np.ndarray, *, usable: np.ndarray) -> np.ndarray:
    """The centre-to-centre segments of the face graph as shapely lines.

    One segment per pair of usable cells sharing an edge, plus, for an edge no other usable
    cell shares, the half segment from the centre to the edge midpoint.
    """
    import shapely

    vertices = np.asarray(grid.vertices, dtype=float)[:, :2]
    rows = geometry(grid).padded.astype(np.int64)
    n_cells = min(rows.shape[0], usable.size)
    rows = rows[:n_cells]
    present = rows >= 0
    ring = np.take_along_axis(rows, np.argsort(~present, axis=1, kind="stable"), axis=1)
    arity = present.sum(axis=1)
    slots = np.arange(rows.shape[1])
    following = np.take_along_axis(
        ring, np.mod(slots[None, :] + 1, np.maximum(arity, 1)[:, None]), axis=1
    )
    low = np.minimum(ring, following)
    high = np.maximum(ring, following)
    drawn = (slots[None, :] < arity[:, None]) & usable[:n_cells, None] & (low != high)

    owner = np.broadcast_to(np.arange(n_cells)[:, None], rows.shape)[drawn]
    low, high = low[drawn], high[drawn]
    order = np.lexsort((owner, high, low))
    owner, low, high = owner[order], low[order], high[order]
    same_edge = (low[1:] == low[:-1]) & (high[1:] == high[:-1])
    first, second = owner[:-1][same_edge], owner[1:][same_edge]
    pairs = np.unique(np.column_stack([first, second]), axis=0) if first.size else first
    shared = np.zeros(owner.size, dtype=bool)
    shared[1:] |= same_edge
    shared[:-1] |= same_edge

    starts: list[np.ndarray] = []
    ends: list[np.ndarray] = []
    if len(pairs):
        pairs = pairs[pairs[:, 0] != pairs[:, 1]]
        starts.append(centres[pairs[:, 0]])
        ends.append(centres[pairs[:, 1]])
    if (~shared).any():
        starts.append(centres[owner[~shared]])
        ends.append(0.5 * (vertices[low[~shared]] + vertices[high[~shared]]))
    if not starts:
        return np.empty(0, dtype=object)
    return shapely.linestrings(np.stack([np.concatenate(starts), np.concatenate(ends)], axis=1))


# Barriers.


@dataclass(frozen=True)
class BarrierFace:
    """One mesh face crossed by a barrier line.

    `cell_a < cell_b` are the two cells sharing the face, `s` is the normalised position
    [0, 1] of the crossing along the line and `length` the face length [m].
    """

    cell_a: int
    cell_b: int
    s: float
    length: float = 0.0


def barrier_faces_from_line(grid: Grid, line, *, exact_faces: bool) -> list[BarrierFace]:
    """The interior faces that make a continuous cut along a barrier line, ordered along it.

    They are the faces of `barrier_edges`. `s` is the edge midpoint's normalised position
    along the line, ties in edge order.
    """
    import shapely

    geo = geometry(grid)
    edges = barrier_edges(grid, line, exact_faces=exact_faces)
    if edges.size == 0:
        return []
    total_length = float(shapely.length(shapely.linestrings(shapely.get_coordinates(line)))) or 1.0
    along = shapely.line_locate_point(line, shapely.points(geo.edge_midpoint[edges]))
    stations = along / total_length
    order = np.argsort(stations, kind="stable")
    cells = geo.edge_cells[edges]
    return [
        BarrierFace(
            cell_a=int(cells[k, 0]),
            cell_b=int(cells[k, 1]),
            s=float(stations[k]),
            length=float(geo.edge_length[edges[k]]),
        )
        for k in order
    ]


def barrier_edges(grid: Grid, line, *, exact_faces: bool) -> np.ndarray:
    """Interior edge ids a barrier line bars, sorted.

    `exact_faces` says the engine cuts the mesh along its lines (triangle, voronoi). Then
    they are the faces of the `barriers` family that lie on `line`, plus the faces `line`
    crosses where no family face covers it. On a staircase engine they are the faces `line`
    crosses.
    """
    import shapely

    geo = geometry(grid)
    crossed = crossed_edges(grid, line)
    on_line = _family_edges_on_line(grid, line, exact_faces)
    if not on_line.size:
        return crossed
    gaps = _uncovered(grid, line, on_line)
    if not gaps:
        return on_line
    crossing = shapely.intersection(
        shapely.linestrings(
            np.stack(
                [
                    grid.centres[geo.edge_cells[crossed, 0]],
                    grid.centres[geo.edge_cells[crossed, 1]],
                ],
                axis=1,
            )
        ),
        line,
    )
    station = shapely.line_locate_point(line, shapely.point_on_surface(crossing))
    margin = float(np.median(geo.edge_length[on_line]))
    in_gap = np.zeros(crossed.size, dtype=bool)
    for low, high in gaps:
        in_gap |= (station >= low - margin) & (station <= high + margin)
    return np.union1d(on_line, crossed[in_gap])


def _family_edges_on_line(grid: Grid, line, exact_faces: bool) -> np.ndarray:
    """Interior edge ids of the barrier family faces that lie on `line`, sorted."""
    import shapely

    table = grid.faces
    if table is None or not exact_faces:
        return np.empty(0, dtype=np.int64)
    rows = face_rows(grid, BARRIERS) & (table.cell_b >= 0)
    if not rows.any():
        return np.empty(0, dtype=np.int64)
    geo = geometry(grid)
    edges = edge_between(grid, table.cell_a[rows], table.cell_b[rows])
    edges = np.unique(edges[edges >= 0])
    gap = shapely.distance(shapely.points(geo.edge_midpoint[edges]), line)
    return edges[gap <= ON_LINE_SHARE * geo.edge_length[edges]]


def _uncovered(grid: Grid, line, edges: np.ndarray) -> list[tuple[float, float]]:
    """The stretches (start, end) [m along `line`] that no face of `edges` covers.

    A face covers the stretch between the projections of its two nodes on the line.
    Stretches shorter than a thousandth of the median face are dropped.
    """
    import shapely

    geo = geometry(grid)
    vertices = np.asarray(grid.vertices, dtype=float)[:, :2]
    nodes = geo.edge_nodes[edges]
    ends = shapely.line_locate_point(line, shapely.points(vertices[nodes.ravel()])).reshape(-1, 2)
    spans = np.sort(ends, axis=1)
    spans = spans[np.argsort(spans[:, 0], kind="stable")]
    slack = 1.0e-3 * float(np.median(geo.edge_length[edges]))
    gaps: list[tuple[float, float]] = []
    reached = 0.0
    for low, high in spans.tolist():
        if low - reached > slack:
            gaps.append((reached, low))
        reached = max(reached, high)
    if line.length - reached > slack:
        gaps.append((reached, float(line.length)))
    return gaps


def crossed_edges(grid: Grid, line) -> np.ndarray:
    """Interior edge ids whose centre-to-centre segment `line` crosses, in edge order.

    A line through cell centres lies along their segments and crosses none there, so it
    would bar nothing. It is then tested `SIDE_SHIFT_SHARE` of a link to its left, which
    bars the faces on that side of the centres.
    """
    import shapely
    from shapely.strtree import STRtree

    geo = geometry(grid)
    centres = grid.centres
    interior = np.flatnonzero(geo.edge_cells[:, 1] >= 0)
    if not interior.size:
        return interior
    pairs = geo.edge_cells[interior]
    ends = np.stack([centres[pairs[:, 0]], centres[pairs[:, 1]]], axis=1)
    segments = shapely.linestrings(ends)
    link = float(np.median(np.linalg.norm(ends[:, 1] - ends[:, 0], axis=1)))
    on_line = shapely.dwithin(shapely.points(centres), line, ON_CENTRE_SHARE * link)
    probe = line
    if on_line.any():
        probe = shapely.offset_curve(line, SIDE_SHIFT_SHARE * link)
    return interior[np.sort(STRtree(segments).query(probe, predicate="crosses"))]


# Regions.


def components_without(geo: Geometry, cut_a: np.ndarray, cut_b: np.ndarray) -> np.ndarray:
    """Connected components of the cells once the faces `cut_a | cut_b` are cut.

    The cut goes by cell pair: two cells that share several edges are split when their
    pair is cut, whatever edge the pair came from. Labels number the regions in the order
    of their first cell.
    """
    n_cells = geo.n_cells
    interior = geo.edge_cells[:, 1] >= 0
    inside = cut_b >= 0
    keys = np.minimum(cut_a, cut_b)[inside] * n_cells + np.maximum(cut_a, cut_b)[inside]
    cut = np.zeros(geo.edge_cells.shape[0], dtype=bool)
    cut[interior] = np.isin(
        geo.edge_cells[interior, 0] * n_cells + geo.edge_cells[interior, 1], keys
    )
    return _components_across(geo, cut)


def family_regions(grid: Grid, family: str) -> np.ndarray:
    """The region label of every cell once the faces of `family` are cut.

    The cut goes by edge: two cells that share an edge outside the family stay in one region.
    """
    geo = geometry(grid)
    cut = np.zeros(geo.edge_nodes.shape[0], dtype=bool)
    rows = face_rows(grid, family)
    if rows.any():
        edges = edge_ids(grid, grid.faces.node_a[rows], grid.faces.node_b[rows])
        cut[edges[edges >= 0]] = True
    return _components_across(geo, cut).astype(np.int64)


def _components_across(geo: Geometry, cut: np.ndarray) -> np.ndarray:
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components

    n_cells = geo.n_cells
    joined = (geo.edge_cells[:, 1] >= 0) & ~cut
    first, second = geo.edge_cells[joined, 0], geo.edge_cells[joined, 1]
    graph = coo_matrix(
        (np.ones(first.size, dtype=np.int8), (first, second)), shape=(n_cells, n_cells)
    )
    return connected_components(graph, directed=False)[1]
