"""The target cell size of a graded mesh, on the DEM grid, and what draws it.

Each refinement target is a term: a size on a region, then a ramp outward whose slope
never exceeds `max_slope`. The field is the minimum of the background and of every term,
clipped between the DEM pixel and the outside size. Distances come from an exact Euclidean
distance transform between pixel centres, so each term is Lipschitz with its own slope, and
so is the minimum. A region is a geometry, burnt with every pixel it touches, or a
`PixelRegion`, the pixels of the grid a threshold selected.

The file reads top to bottom. The field, the terms of the sizes of `[mesh]`, the gaps
between face lines, the refinement zones, the height above the streams, the lake structures
and the lake shores a generated Voronoi mesh can follow. The functions return notes, they
never log. The order of every floating operation is the v2 one: the gmsh and Voronoi
meshes read this field and must stay identical.
"""

from __future__ import annotations

import heapq
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from itertools import combinations

import numpy as np

from hydromodpy.errors import MeshError
from hydromodpy.grid import cell_polygons, polygon_rings
from hydromodpy.mesh.linework import kink_pieces
from hydromodpy.mesh.options import LakeRefinement, MeshOptions, RefinementZone
from hydromodpy.mesh.plan import (
    BARRIERS,
    CLEANUP_PIXEL_SHARE,
    LineFamily,
    MeshInputs,
    RasterGrid,
    SizeField,
    grid_transform,
)
from hydromodpy.terrain.engine import D8_WBT

MAX_SIZE_FIELD_PIXELS = 4_000_000
"""Above this pixel count the field is reduced by an integer factor, minimum per block."""

_REFUSED = "E303"


# --- the field ---------------------------------------------------------------------------


@dataclass(frozen=True, eq=False)
class PixelRegion:
    """The pixels of `grid` a threshold selected, as a boolean array, row 0 at the north."""

    mask: np.ndarray
    grid: RasterGrid

    def __post_init__(self) -> None:
        mask = np.array(self.mask, dtype=bool, copy=True)
        if mask.shape != (self.grid.nrow, self.grid.ncol):
            raise MeshError(
                f"a pixel region has shape {mask.shape}, the grid is "
                f"{(self.grid.nrow, self.grid.ncol)}: draw it on the grid of the DEM",
                code=_REFUSED,
            )
        mask.setflags(write=False)
        object.__setattr__(self, "mask", mask)

    @property
    def is_empty(self) -> bool:
        """Whether no pixel is selected."""
        return not bool(self.mask.any())


@dataclass(frozen=True)
class SizeTerm:
    """A size on a region, growing back to the background outside it.

    Outside the region the size grows by `(h0 - size_m) / ramp_m` per metre, never faster
    than `max_slope`. A pixel region that selects no pixel refines nothing.
    """

    name: str
    region: object  # shapely geometry or PixelRegion
    size_m: float
    ramp_m: float


@dataclass(frozen=True)
class OutsideCoarsening:
    """Coarser cells outside the catchment: `factor` times `h0` past the transition."""

    region: object  # shapely geometry
    factor: float
    transition_m: float


def build_size_field(
    grid: RasterGrid,
    h0: float,
    h_floor: float,
    terms: Sequence[SizeTerm],
    outside: OutsideCoarsening | None,
    max_slope: float,
) -> SizeField:
    """Return `h = clip(min(background, terms), h_floor, factor * h0)` on `grid`.

    The background is `h0` inside the catchment and ramps to `factor * h0` outside it over
    `max(transition, (factor - 1) h0 / max_slope)`. A term whose size is not finer than `h0`
    refines nothing and is skipped. Above `MAX_SIZE_FIELD_PIXELS` the field is reduced by an
    integer factor, each coarse pixel taking the minimum of its block.
    """
    factor = 1.0 if outside is None else float(outside.factor)
    values = np.full((grid.nrow, grid.ncol), float(h0))
    if outside is not None and factor > 1.0:
        transition = max(outside.transition_m, (factor - 1.0) * h0 / max_slope)
        distance = _distance_to(outside.region, grid)
        if distance is not None:
            values = h0 * (1.0 + (factor - 1.0) * np.clip(distance / transition, 0.0, 1.0))
    for term in terms:
        if term.size_m >= h0:
            continue
        distance = _distance_to(term.region, grid)
        if distance is None:
            continue
        slope = (
            max_slope if term.ramp_m == 0.0 else min((h0 - term.size_m) / term.ramp_m, max_slope)
        )
        np.minimum(values, term.size_m + slope * distance, out=values)
    np.clip(values, h_floor, factor * h0, out=values)
    return _reduced(_size_field(values, grid))


def floor_notes(terms: Sequence[SizeTerm], h0: float, h_floor: float) -> tuple[str, ...]:
    """One note per term that asks a size finer than the floor, which clips it."""
    return tuple(
        f"size term {term.name!r} asks {term.size_m:.2f} m, finer than the {h_floor:.2f} m "
        f"floor (DEM pixel): the cells there are {h_floor:.2f} m at best"
        for term in terms
        if term.size_m < h0 and term.size_m < h_floor
    )


def _size_field(values: np.ndarray, grid: RasterGrid) -> SizeField:
    """A read-only little-endian copy of `values`, refused unless finite and above 0."""
    values = np.array(values, dtype="<f8", copy=True, order="C")
    if values.shape != (grid.nrow, grid.ncol):
        raise MeshError(
            f"size field values have shape {values.shape}, the grid is "
            f"{(grid.nrow, grid.ncol)}: build them on the grid of the DEM",
            code=_REFUSED,
        )
    if not np.all(np.isfinite(values)) or np.any(values <= 0.0):
        raise MeshError(
            "size field values must be finite and above 0 m: check the cell sizes of [mesh]",
            code=_REFUSED,
        )
    values.setflags(write=False)
    return SizeField(values=values, grid=grid)


def _distance_to(region: object, grid: RasterGrid) -> np.ndarray | None:
    """Distance in metres from each pixel centre to the pixels `region` touches, or None."""
    from scipy.ndimage import distance_transform_edt

    if isinstance(region, PixelRegion):
        if region.grid != grid:
            raise MeshError(
                "a pixel region lies on another grid than the size field: "
                "draw it on the grid of the DEM",
                code=_REFUSED,
            )
        if region.is_empty:
            return None
        return distance_transform_edt(~region.mask, sampling=(grid.dy, grid.dx))
    mask = _burnt(region, grid, all_touched=True)
    if not mask.any():
        return None
    return distance_transform_edt(~mask, sampling=(grid.dy, grid.dx))


def _burnt(geometry: object, grid: RasterGrid, *, all_touched: bool) -> np.ndarray:
    from rasterio.features import rasterize

    return rasterize(
        [(geometry, 1)],
        out_shape=(grid.nrow, grid.ncol),
        transform=grid_transform(grid),
        fill=0,
        all_touched=all_touched,
        dtype="uint8",
    ).astype(bool)


def _reduced(field: SizeField) -> SizeField:
    """The field itself, or its block minimum when it holds too many pixels."""
    grid = field.grid
    if grid.nrow * grid.ncol <= MAX_SIZE_FIELD_PIXELS:
        return field
    block = math.ceil(math.sqrt(grid.nrow * grid.ncol / MAX_SIZE_FIELD_PIXELS))
    while math.ceil(grid.nrow / block) * math.ceil(grid.ncol / block) > MAX_SIZE_FIELD_PIXELS:
        block += 1
    nrow = math.ceil(grid.nrow / block)
    ncol = math.ceil(grid.ncol / block)
    # Edge padding keeps the block minimum Lipschitz: a padded pixel copies its nearest pixel.
    padded = np.pad(
        field.values,
        ((0, nrow * block - grid.nrow), (0, ncol * block - grid.ncol)),
        mode="edge",
    )
    values = padded.reshape(nrow, block, ncol, block).min(axis=(1, 3))
    coarse = RasterGrid(
        xmin=grid.xmin,
        xmax=grid.xmin + ncol * block * grid.dx,
        ymin=grid.ymax - nrow * block * grid.dy,
        ymax=grid.ymax,
        dx=block * grid.dx,
        dy=block * grid.dy,
        nrow=nrow,
        ncol=ncol,
        crs=grid.crs,
    )
    return _size_field(values, coarse)


# --- the terms of [mesh] -----------------------------------------------------------------


def river_size_m(options: MeshOptions, pixel: float) -> float:
    """Cell size along the rivers: `river_cell_size`, else the pixel, never finer."""
    return max(options.river_cell_size or pixel, pixel)


def river_band_m(options: MeshOptions, h0: float) -> float:
    """Distance over which the size grows back from a river: `river_band`, else `2 * h0`."""
    return options.river_band if options.river_band is not None else 2.0 * h0


def shoreline_band_m(lake: LakeRefinement) -> float:
    """Half-width of the shoreline band: `shoreline_band`, else `2 * cell_size`."""
    return lake.shoreline_band if lake.shoreline_band is not None else 2.0 * lake.cell_size


def hfb_buffer_m(lake: LakeRefinement) -> float:
    """Half-width of the cutoff wall zone: `hfb_buffer`, else `2 * dam_buffer`."""
    return lake.hfb_buffer if lake.hfb_buffer is not None else 2.0 * lake.dam_buffer


def _lake_table(options: MeshOptions) -> LakeRefinement | None:
    lake = options.lake_refinement
    return lake if lake is not None and lake.enabled else None


def river_terms(
    options: MeshOptions, families: Sequence[LineFamily], h0: float, pixel: float
) -> list[SizeTerm]:
    """The term of the rivers, none when no river family is planned."""
    import shapely

    rivers = next((family for family in families if family.name == "rivers"), None)
    if rivers is None:
        return []
    return [
        SizeTerm(
            name="rivers",
            region=shapely.multilinestrings(rivers.lines),
            size_m=river_size_m(options, pixel),
            ramp_m=river_band_m(options, h0),
        )
    ]


def refinement_terms(
    options: MeshOptions,
    inputs: MeshInputs,
    families: Sequence[LineFamily],
    h0: float,
    pixel: float,
) -> list[SizeTerm]:
    """The refinement terms: barrier corners, rivers, lake shore and interior, structures, zones.

    A zone drawn by a threshold that selected no pixel adds no term. The structures come
    from `lake_structures`, which drops an empty one.
    """
    import shapely

    terms = barrier_corner_terms(families, h0, pixel)
    terms += river_terms(options, families, h0, pixel)
    lake = _lake_table(options)
    if lake is not None:
        if inputs.lakes:
            lakes = shapely.union_all([polygon for _, polygon in inputs.lakes])
            terms.append(
                SizeTerm("lake_shore", lakes.boundary, lake.cell_size, shoreline_band_m(lake))
            )
            if lake.interior_size is not None:
                terms.append(SizeTerm("lake_interior", lakes, lake.interior_size, lake.buffer))
        for structure in inputs.lake_structures:
            terms.append(
                SizeTerm(
                    name=f"structure:{structure.label}",
                    region=_dilated(structure.geometry, structure.buffer_m),
                    size_m=float(structure.size_m),
                    ramp_m=float(structure.buffer_m),
                )
            )
    for index, zone in enumerate(inputs.zones):
        if zone.region.is_empty:
            continue
        terms.append(SizeTerm(f"zone:{index}", zone.region, zone.cell_size_m, zone.ramp_m))
    return terms


def barrier_corner_terms(families: Sequence[LineFamily], h0: float, pixel: float) -> list[SizeTerm]:
    """One term per barrier line with a stretch between two corners shorter than `h0`.

    A barrier keeps its corners, so such a stretch is one segment. The cells within one
    stretch length of it are sized to that length and grow back at the largest slope. A
    stretch shorter than the pixel is left out, since no cell can resolve it.
    """
    import shapely

    barrier = next((family for family in families if family.name == BARRIERS), None)
    terms = []
    for index, line in enumerate(barrier.lines if barrier is not None else ()):
        short = [piece for piece in kink_pieces(line) if pixel <= piece.length < h0]
        if short:
            size = min(piece.length for piece in short)
            region = shapely.union_all([piece.buffer(piece.length) for piece in short])
            terms.append(SizeTerm(f"barrier_corner:{index}", region, size, 0.0))
    return terms


def _dilated(geometry, width: float):
    """A polygon as it is, a point or a line widened by `width` into a zone."""
    if geometry.geom_type in ("Polygon", "MultiPolygon") or width <= 0.0:
        return geometry
    return geometry.buffer(width)


def outside_coarsening(options: MeshOptions, inputs: MeshInputs) -> OutsideCoarsening | None:
    """The outside coarsening, when a catchment is known and the factor coarsens.

    A synthetic site has no catchment, so it is never coarsened.
    """
    if inputs.catchment is None or options.outside_factor <= 1.0:
        return None
    return OutsideCoarsening(
        region=inputs.catchment,
        factor=options.outside_factor,
        transition_m=options.transition_distance,
    )


def line_gap_terms(
    options: MeshOptions,
    families: Sequence[LineFamily],
    domain,
    h0: float,
    pixel: float,
) -> list[SizeTerm]:
    """The terms of the gaps between the face lines and the domain outline.

    Lines closer than the cleanup tolerance of the planner touch: no cell fits between them.
    """

    if options.gap_cells == 0.0:
        return []
    lines = [line for family in families if family.intent == "face" for line in family.lines]
    return gap_terms(
        lines,
        domain=domain,
        h0=h0,
        pixel=pixel,
        cells_across=options.gap_cells,
        touch=CLEANUP_PIXEL_SHARE * pixel,
    )


def gap_notes(terms: Sequence[SizeTerm], gap_cells: float) -> tuple[str, ...]:
    """One note when the size follows a gap: how many chords, down to which size."""
    import shapely

    if not terms:
        return ()
    chords = sum(len(shapely.get_parts(term.region)) for term in terms)
    finest = min(term.size_m for term in terms)
    return (
        f"gaps: the cell size follows {chords} gaps between face lines or the domain "
        f"outline, {gap_cells:g} cells across, down to {finest:.1f} m",
    )


# --- the gaps between face lines ---------------------------------------------------------

GAP_DETOUR = 2.0
"""A point of the same line, or of a line it touches, is across a gap only when the way
along the lines is more than this many times the straight distance. A corner sharper than
53 degrees qualifies, a right angle does not."""

GAP_LEVEL_RATIO = 2.0**0.25
"""Ratio of two size levels. A gap size is rounded down to its level, so a gap holds between
`cells_across` and 1.19 times as many cells."""

_SIMPLIFY_SHARE = 0.25
"""The lines are simplified at this share of the pixel first, since a pixel staircase holds
many short segments and a gap is only read to the pixel."""

_BLOCK = 20_000
"""Samples per tree query, which bounds the memory of the pairs."""


def gap_terms(
    lines: Sequence,
    *,
    domain,
    h0: float,
    pixel: float,
    cells_across: float,
    touch: float,
) -> list[SizeTerm]:
    """The size terms of the gaps between `lines` and the rings of `domain`.

    Each line is sampled every half pixel. At a sample the gap is the distance to the nearest
    point of another line, or of the same line far enough along it, when the chord lies in
    the domain. A gap of `e` sizes its chord `max(e / cells_across, pixel)`, and only the
    gaps finer than `cells_across * h0` refine anything. Two lines closer than `touch` touch
    there, and the way between two of their points goes through the place they touch. The
    sizes are rounded down to levels of ratio `GAP_LEVEL_RATIO`, one term per level.
    """
    import shapely

    rings = polygon_rings(domain)
    simple = shapely.simplify(np.asarray([*lines, *rings], dtype=object), _SIMPLIFY_SHARE * pixel)
    kept = _distinct([line for line in simple if line.length > 0.0], touch)
    if not kept:
        return []
    radius = cells_across * h0
    segments = _segments(kept)
    tree = shapely.STRtree(segments.geoms)
    samples, sample_line, sample_arc = _samples(kept, 0.5 * pixel)
    place_of = _touching_places(kept, touch)
    room = domain.buffer(touch)
    shapely.prepare(room)
    gap = np.full(len(samples), np.inf)
    far = np.zeros((len(samples), 2))
    for start in range(0, len(samples), _BLOCK):
        block = slice(start, start + _BLOCK)
        pairs = tree.query(shapely.points(samples[block]), predicate="dwithin", distance=radius)
        index = pairs[0] + start
        pair = _pairs(samples[index], sample_line[index], sample_arc[index], pairs[1], segments)
        where = _across(pair, index, touch, place_of, room)
        if where.size == 0:
            continue
        index, distance, nearest = index[where], pair.distance[where], pair.nearest[where]
        order = np.lexsort((distance, index))
        chosen = order[np.unique(index[order], return_index=True)[1]]
        gap[index[chosen]] = distance[chosen]
        far[index[chosen]] = nearest[chosen]
    sizes = np.maximum(gap / cells_across, pixel)
    refined = np.flatnonzero(sizes < h0)
    if refined.size == 0:
        return []
    levels = np.floor(np.log(sizes[refined] / pixel) / math.log(GAP_LEVEL_RATIO) + 1.0e-9)
    terms = []
    for level in np.unique(levels):
        chosen = refined[levels == level]
        chords = shapely.linestrings(np.stack([samples[chosen], far[chosen]], axis=1))
        terms.append(
            SizeTerm(
                name=f"gap:{int(level)}",
                region=shapely.multilinestrings(chords),
                size_m=float(pixel * GAP_LEVEL_RATIO**level),
                ramp_m=0.0,
            )
        )
    return terms


def _distinct(lines: list, touch: float) -> list:
    """`lines` without one that lies within `touch` of a line kept before it.

    A catchment boundary that is the domain outline is one line, not two lines that touch
    all along.
    """
    kept: list = []
    for line in lines:
        if not any(
            other.envelope.buffer(touch).covers(line.envelope) and other.buffer(touch).covers(line)
            for other in kept
        ):
            kept.append(line)
    return kept


@dataclass(frozen=True, eq=False)
class _Segments:
    """Every segment of the lines, with its line and the arc length at its start."""

    start: np.ndarray
    end: np.ndarray
    line: np.ndarray
    arc: np.ndarray
    length: np.ndarray
    closed: np.ndarray
    geoms: np.ndarray


def _segments(lines: Sequence) -> _Segments:
    import shapely

    starts, ends, owner, arc = [], [], [], []
    length = np.array([line.length for line in lines])
    closed = np.array([line.is_closed for line in lines])
    for index, line in enumerate(lines):
        coords = np.asarray(line.coords, dtype=float)[:, :2]
        steps = np.hypot(*np.diff(coords, axis=0).T)
        keep = steps > 0.0
        starts.append(coords[:-1][keep])
        ends.append(coords[1:][keep])
        owner.append(np.full(int(keep.sum()), index))
        arc.append(np.concatenate([[0.0], np.cumsum(steps)[:-1]])[keep])
    start, end = np.concatenate(starts), np.concatenate(ends)
    return _Segments(
        start=start,
        end=end,
        line=np.concatenate(owner),
        arc=np.concatenate(arc),
        length=length,
        closed=closed,
        geoms=shapely.linestrings(np.stack([start, end], axis=1)),
    )


def _touching_places(lines: Sequence, touch: float) -> Callable:
    """`place(first, second)`: the stretch of one line within `touch` of the other, or None.

    Computed once per pair of lines.
    """
    places: dict[tuple[int, int], object] = {}

    def place(first: int, second: int):
        key = (min(first, second), max(first, second))
        if key not in places:
            one, two = (lines[index] for index in key)
            found = None
            if one.distance(two) <= touch:
                found = one.intersection(two.buffer(touch))
                found = None if found.is_empty else found
            places[key] = found
        return places[key]

    return place


def _samples(lines: Sequence, step: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Points every `step` at most along each line, with their line and arc length."""
    import shapely

    points, owner, arcs = [], [], []
    for index, line in enumerate(lines):
        count = max(math.ceil(line.length / step), 1)
        arc = np.linspace(0.0, line.length, count + 1)
        if line.is_closed:
            arc = arc[:-1]
        points.append(shapely.get_coordinates(shapely.line_interpolate_point(line, arc)))
        owner.append(np.full(len(arc), index))
        arcs.append(arc)
    return np.concatenate(points), np.concatenate(owner), np.concatenate(arcs)


@dataclass(frozen=True, eq=False)
class _Pairs:
    """Sample and segment pairs: the nearest point of the segment, its distance, the way."""

    points: np.ndarray
    line: np.ndarray
    other: np.ndarray
    nearest: np.ndarray
    distance: np.ndarray
    along: np.ndarray


def _pairs(
    points: np.ndarray,
    line: np.ndarray,
    arc: np.ndarray,
    segment: np.ndarray,
    segments: _Segments,
) -> _Pairs:
    start = segments.start[segment]
    step = segments.end[segment] - start
    span = np.einsum("ij,ij->i", step, step)
    t = np.clip(np.einsum("ij,ij->i", points - start, step) / span, 0.0, 1.0)
    nearest = start + t[:, None] * step
    along = np.abs(segments.arc[segment] + t * np.sqrt(span) - arc)
    total = segments.length[line]
    return _Pairs(
        points=points,
        line=line,
        other=segments.line[segment],
        nearest=nearest,
        distance=np.hypot(*(nearest - points).T),
        along=np.where(segments.closed[line], np.minimum(along, total - along), along),
    )


def _across(
    pairs: _Pairs, sample: np.ndarray, touch: float, place_of: Callable, room
) -> np.ndarray:
    """The positions of the pairs that span a gap.

    A pair spans a gap when it is farther apart than `touch`, the way along the lines is
    more than `GAP_DETOUR` times the distance, and the chord lies in `room`, the domain
    grown by `touch`. The way through the place two lines touch is only measured for a pair
    nearer than the best gap its sample already has.
    """
    import shapely

    apart = pairs.distance > touch
    same = pairs.line == pairs.other
    touching = np.zeros(len(same), dtype=bool)
    links = np.stack([pairs.line, pairs.other], axis=1)
    for first, second in np.unique(links[apart & ~same], axis=0):
        if place_of(int(first), int(second)) is not None:
            touching |= (links[:, 0] == first) & (links[:, 1] == second)
    plain = apart & ((same & (pairs.along > GAP_DETOUR * pairs.distance)) | (~same & ~touching))
    found = _in_room(pairs, np.flatnonzero(plain), room)
    best = np.full(sample.max() + 1, np.inf)
    np.minimum.at(best, sample[found], pairs.distance[found])
    near = np.flatnonzero(apart & touching & (pairs.distance < best[sample]))
    way = np.empty(len(near))
    for first, second in np.unique(links[near], axis=0):
        place = place_of(int(first), int(second))
        group = (links[near, 0] == first) & (links[near, 1] == second)
        rows = near[group]
        way[group] = shapely.distance(shapely.points(pairs.points[rows]), place) + shapely.distance(
            shapely.points(pairs.nearest[rows]), place
        )
    near = _in_room(pairs, near[way > GAP_DETOUR * pairs.distance[near]], room)
    return np.concatenate([found, near])


def _in_room(pairs: _Pairs, rows: np.ndarray, room) -> np.ndarray:
    """The `rows` whose chord lies in `room`."""
    import shapely

    chords = shapely.linestrings(np.stack([pairs.points[rows], pairs.nearest[rows]], axis=1))
    return rows[shapely.covers(room, chords)]


# --- the refinement zones ----------------------------------------------------------------


@dataclass(frozen=True)
class ZoneRegion:
    """A region meshed at `cell_size_m`, the size ramping back over `ramp_m` outside it.

    `label` says in a few words what drew the region. `source_run` is the run id of the
    earlier run whose field drew it, None otherwise. A region drawn by a threshold may be
    empty when nothing passed it.
    """

    region: object  # shapely geometry or PixelRegion
    cell_size_m: float
    ramp_m: float
    label: str = ""
    source_run: str | None = None


@dataclass(frozen=True, eq=False)
class RunField:
    """The extremes over time of one field of an earlier run, per cell of its mesh.

    The pipeline reads the run and hands the arrays over, this file reads no run folder.
    `cells` is the padded cell table of that run's mesh (-1 pads). `minimum` and `maximum`
    are NaN where the field was never defined, as a dry cell has no water table.
    """

    sim_id: str
    vertices: np.ndarray
    cells: np.ndarray
    minimum: np.ndarray
    maximum: np.ndarray

    def passing(self, below: float | None, above: float | None) -> np.ndarray:
        """The cells whose field went below `below`, or above `above`, at some time step."""
        minimum = np.asarray(self.minimum, dtype=float).reshape(-1)
        maximum = np.asarray(self.maximum, dtype=float).reshape(-1)
        with np.errstate(invalid="ignore"):
            if below is not None:
                return np.isfinite(minimum) & (minimum < below)
            return np.isfinite(maximum) & (maximum > above)


def describe_zone(zone: RefinementZone) -> str:
    """The zone in a few words, for a note."""
    if zone.path is not None:
        return f"layer {zone.path}"
    unit = "mm/d" if zone.where == "seepage" else "m"
    side, value = ("below", zone.below) if zone.below is not None else ("above", zone.above)
    text = f"{zone.where} {side} {value:g} {unit}"
    return text if zone.run is None else f"{text} in run {zone.run}"


def refinement_regions(
    zones: Sequence[RefinementZone],
    grid: RasterGrid,
    dem: np.ndarray | None = None,
    streams: Sequence | None = None,
    run_fields: Mapping[tuple[str, str], RunField] | None = None,
) -> tuple[tuple[ZoneRegion, ...], tuple[str, ...]]:
    """Each zone as a region with a cell size, in the order of `zones`, and the notes.

    A layer zone: polygons refine as they are, points and lines are dilated by `buffer`
    (2 cell sizes by default) into corridors. The layer is read in the CRS of `grid`. An
    unreadable or empty layer raises, so a misconfigured zone never meshes coarse in
    silence. A zone drawn by a threshold reads `dem` (on `grid`, NaN where none), the traced
    `streams` (lines, None when no network was traced) or the `run_fields` of an earlier
    run by `(run, field)`. Without `dem` such a zone is left out, as the regular engine does
    not grade its cells.
    """
    import geopandas as gpd
    import shapely

    regions: list[ZoneRegion] = []
    notes: list[str] = []
    height: np.ndarray | None = None
    for zone in zones:
        width = float(zone.buffer if zone.buffer is not None else 2.0 * zone.cell_size)
        if zone.where is not None:
            if dem is None:
                continue
            if zone.where == "height_above_stream" and height is None:
                height = _height_from_streams(dem, streams, grid)
            region, note = _threshold_zone(zone, grid, height, run_fields or {}, width)
            regions.append(region)
            notes.extend(note)
            continue
        frame = gpd.read_file(zone.path)
        frame = frame[frame.geometry.notna() & ~frame.geometry.is_empty]
        if frame.empty:
            raise MeshError(
                f"refinement zone {zone.path} has no usable geometry: fix the layer", code=_REFUSED
            )
        if frame.crs is None:
            notes.append(f"refinement zone {zone.path} has no CRS, read in the project CRS")
        elif grid.crs is not None:
            frame = frame.to_crs(grid.crs)
        parts = [
            geometry
            if geometry.geom_type in ("Polygon", "MultiPolygon")
            else geometry.buffer(width)
            for geometry in frame.geometry
        ]
        region = shapely.union_all(parts)
        if region.is_empty:
            raise MeshError(
                f"refinement zone {zone.path} gives an empty region: fix the layer", code=_REFUSED
            )
        regions.append(ZoneRegion(region, float(zone.cell_size), width, describe_zone(zone)))
    return tuple(regions), tuple(notes)


def cells_on_grid(
    vertices: np.ndarray, cells: np.ndarray, selected: np.ndarray, grid: RasterGrid
) -> np.ndarray:
    """The pixels of `grid` inside the `selected` cells, row 0 at the north.

    A pixel is inside a cell when its centre is. The pixel under the centroid of each
    selected cell is taken too, so a cell smaller than a pixel still marks one.
    """
    import shapely

    polygons = cell_polygons(vertices, cells)
    chosen = [
        polygon
        for polygon, keep in zip(polygons, np.asarray(selected, dtype=bool), strict=True)
        if keep and polygon is not None
    ]
    mask = np.zeros((grid.nrow, grid.ncol), dtype=bool)
    if not chosen:
        return mask
    from rasterio.features import rasterize

    mask |= rasterize(
        [(polygon, 1) for polygon in chosen],
        out_shape=(grid.nrow, grid.ncol),
        transform=grid_transform(grid),
        fill=0,
        all_touched=False,
        dtype="uint8",
    ).astype(bool)
    centres = shapely.get_coordinates(shapely.centroid(np.asarray(chosen, dtype=object)))
    cols = np.floor((centres[:, 0] - grid.xmin) / grid.dx).astype(np.int64)
    rows = np.floor((grid.ymax - centres[:, 1]) / grid.dy).astype(np.int64)
    inside = (rows >= 0) & (rows < grid.nrow) & (cols >= 0) & (cols < grid.ncol)
    mask[rows[inside], cols[inside]] = True
    return mask


def _height_from_streams(dem: np.ndarray, streams: Sequence | None, grid: RasterGrid) -> np.ndarray:
    """The height above the stream of every pixel of the grid, from the traced network."""
    if not streams:
        raise MeshError(
            "[[mesh.refinement_zone]] where = 'height_above_stream' measures the ground "
            "against the river network traced from the DEM, and none was traced: enable "
            "the river network with a threshold",
            code=_REFUSED,
        )
    return height_above_stream(dem, stream_pixels(streams, grid), grid.dx, grid.dy)


def _threshold_zone(
    zone: RefinementZone,
    grid: RasterGrid,
    height: np.ndarray | None,
    run_fields: Mapping[tuple[str, str], RunField],
    ramp: float,
) -> tuple[ZoneRegion, tuple[str, ...]]:
    """The pixels where the field of `zone` passes its threshold, and a note if none does."""
    source_run = None
    if zone.where == "height_above_stream":
        with np.errstate(invalid="ignore"):
            mask = np.isfinite(height) & (height < zone.below)
    else:
        field = run_fields.get((zone.run, zone.where))
        if field is None:
            raise MeshError(
                f"[[mesh.refinement_zone]] where = {zone.where!r} names run {zone.run!r}, "
                "and the mesh step read no such field: name a sealed run of the project",
                code=_REFUSED,
            )
        selected = field.passing(zone.below, zone.above)
        mask = cells_on_grid(field.vertices, field.cells, selected, grid)
        source_run = field.sim_id
    label = describe_zone(zone)
    notes = () if mask.any() else (f"refinement zone {label} selects no pixel: it refines nothing",)
    region = ZoneRegion(PixelRegion(mask, grid), float(zone.cell_size), ramp, label, source_run)
    return region, notes


# --- the height above the streams --------------------------------------------------------

_EIGHT = tuple(sorted(D8_WBT.values()))
"""The eight D8 offsets in row-major order, the order in which a tie goes to the first."""

_FILL_EPSILON_M = 1.0e-3
"""A flooded pixel is raised a millimetre above the level it is reached from."""


def stream_pixels(lines: Sequence, grid: RasterGrid) -> np.ndarray:
    """The pixels of `grid` the stream `lines` run through, row 0 at the north."""
    from rasterio.features import rasterize

    shapes = [(line, 1) for line in lines if not line.is_empty]
    if not shapes:
        return np.zeros((grid.nrow, grid.ncol), dtype=bool)
    return rasterize(
        shapes,
        out_shape=(grid.nrow, grid.ncol),
        transform=grid_transform(grid),
        fill=0,
        all_touched=False,
        dtype="uint8",
    ).astype(bool)


def height_above_stream(
    elevation: np.ndarray, streams: np.ndarray, dx: float, dy: float
) -> np.ndarray:
    """The height in m of each pixel above the first stream pixel it drains to.

    This is the height above the nearest drainage of Nobre et al. (2011). A pixel drains
    along the steepest descent of a copy of the DEM whose depressions are filled by a
    priority flood (Barnes, Lehman and Mulla 2014) seeded on the stream pixels and on the
    edge of the valid pixels. The heights are read on the DEM itself, and a pixel below the
    stream it drains to gets 0. `elevation` is row 0 north, NaN or below -9000 where it has
    none. A pixel that reaches no stream, or has no elevation, is NaN.
    """
    from scipy.ndimage import binary_dilation

    z = np.asarray(elevation, dtype=float)
    stream = np.asarray(streams, dtype=bool)
    if z.ndim != 2 or stream.shape != z.shape:
        raise MeshError(
            f"the elevation {z.shape} and the stream pixels {stream.shape} differ in shape: "
            "give both on the grid of the DEM",
            code=_REFUSED,
        )
    valid = np.isfinite(z) & (z > -9000.0)
    stream = stream & valid
    if not stream.any():
        raise MeshError(
            "no stream pixel lies on the DEM, so the height above it is undefined: "
            "check the traced river network",
            code=_REFUSED,
        )
    edge = (
        valid
        & binary_dilation(
            np.pad(~valid, 1, constant_values=True), structure=np.ones((3, 3), dtype=bool)
        )[1:-1, 1:-1]
    )
    filled = _filled(z, valid, stream | edge)
    receiver = _steepest_receiver(filled, valid, float(dx), float(dy))
    root = _first_stream(receiver, stream.ravel())
    reached = np.flatnonzero(valid.ravel() & stream.ravel()[root])
    height = np.full(z.size, np.nan)
    flat = z.ravel()
    height[reached] = np.maximum(flat[reached] - flat[root[reached]], 0.0)
    return height.reshape(z.shape)


def _filled(z: np.ndarray, valid: np.ndarray, seeds: np.ndarray) -> np.ndarray:
    """`z` with every pixel raised so it holds a strictly lower path to a seed.

    The flood runs on a grid padded by one closed ring, so a neighbour is a fixed offset of
    the flat index. A pixel flooded at or below the level it is reached from is raised a
    millimetre above it.
    """
    nrow, ncol = z.shape
    width = ncol + 2
    padded = np.zeros((nrow + 2, width))
    padded[1:-1, 1:-1] = np.where(valid, z, 0.0)
    level = padded.ravel().tolist()
    closed_mask = np.ones((nrow + 2, width), dtype=bool)
    closed_mask[1:-1, 1:-1] = ~valid
    closed = bytearray(closed_mask.ravel().astype(np.uint8).tobytes())
    seed_mask = np.zeros((nrow + 2, width), dtype=bool)
    seed_mask[1:-1, 1:-1] = seeds
    heap = []
    for index in np.flatnonzero(seed_mask).tolist():
        heap.append((level[index], index))
        closed[index] = 1
    heapq.heapify(heap)
    offsets = [dr * width + dc for dr, dc in _EIGHT]
    pop, push = heapq.heappop, heapq.heappush
    while heap:
        height, index = pop(heap)
        for offset in offsets:
            neighbour = index + offset
            if closed[neighbour]:
                continue
            closed[neighbour] = 1
            if level[neighbour] <= height:
                level[neighbour] = height + _FILL_EPSILON_M
            push(heap, (level[neighbour], neighbour))
    return np.asarray(level).reshape(nrow + 2, width)[1:-1, 1:-1]


def _steepest_receiver(filled: np.ndarray, valid: np.ndarray, dx: float, dy: float) -> np.ndarray:
    """Flat index of the steepest strictly lower neighbour of each pixel, -1 where none is."""
    nrow, ncol = filled.shape
    surface = np.where(valid, filled, np.inf)
    padded = np.pad(surface, 1, constant_values=np.inf)
    index = np.arange(nrow * ncol).reshape(nrow, ncol)
    receiver = np.full((nrow, ncol), -1, dtype=np.int64)
    best = np.zeros((nrow, ncol))
    for dr, dc in _EIGHT:
        neighbour = padded[1 + dr : 1 + dr + nrow, 1 + dc : 1 + dc + ncol]
        with np.errstate(invalid="ignore"):
            slope = (surface - neighbour) / math.hypot(dr * dy, dc * dx)
        steeper = valid & (slope > best)
        receiver[steeper] = index[steeper] + dr * ncol + dc
        best[steeper] = slope[steeper]
    return receiver.ravel()


def _first_stream(receiver: np.ndarray, stream: np.ndarray) -> np.ndarray:
    """The first stream pixel on the path of each pixel, or the pixel where its path ends.

    Pointer doubling: each pass doubles the length of path a pixel jumps.
    """
    step = np.where(stream | (receiver < 0), np.arange(receiver.size), receiver)
    while True:
        jumped = step[step]
        if np.array_equal(jumped, step):
            return step
        step = jumped


# --- the lake structures -----------------------------------------------------------------

MIN_SILL_SIZE_M = 5.0
"""Smallest cell size of a sill, in metres."""

SILL_SIZE_PER_GAP = 0.4
"""Cell size of a sill as a share of the gap between the two lakes."""

SILL_MARGIN_PER_GAP = 1.5
"""Dilation of each lake for its sill zone, as a multiple of the gap, at least the dam size."""


@dataclass(frozen=True)
class LakeStructure:
    """A hydraulic structure of a lake that the mesh refines around.

    `kind` is `voile` (a cutoff wall), `sill` (the zone between two lakes) or `dam_outlet`.
    `name` is the lake id of a wall, the pair `<a>-<b>` of a sill, and None for the outlet.
    The planner refines `geometry` dilated by `buffer_m` at `size_m`.
    """

    kind: str
    name: str | None
    geometry: object  # shapely geometry
    size_m: float
    buffer_m: float

    @property
    def label(self) -> str:
        """`<kind>:<name>`, or the kind alone when the structure has no name."""
        return self.kind if self.name is None else f"{self.kind}:{self.name}"


def lake_structures(
    walls: Mapping[str, object],
    footprints: Mapping[str, object],
    outlet,
    lake: LakeRefinement | None,
) -> tuple[LakeStructure, ...]:
    """The structures to refine, none without an enabled `[mesh.lake_refinement]`.

    `walls` holds the cutoff wall line of each lake that has one and `footprints` the polygon
    of each lake, both by lake id in the order of the lake table. `outlet` is the declared
    outlet point, None without one. The walls come first, then the sill of each pair of
    lakes, then the outlet disk. A wall zone is `hfb_buffer` wide, `2 * dam_buffer` without
    it. A sill sizes under the gap of two lakes apart, so no cell straddles both. The outlet
    disk is left out when a wall zone already reaches it, unless `dam_outlet_disk` asks for
    it.
    """
    if lake is None or not lake.enabled:
        return ()
    dam_cell_size = float(lake.dam_cell_size)
    dam_buffer = float(lake.dam_buffer)
    wall_width = float(hfb_buffer_m(lake))
    kept_walls = {lake_id: line for lake_id, line in walls.items() if not line.is_empty}
    structures: list[LakeStructure] = [
        LakeStructure("voile", f"{lake_id}", line, dam_cell_size, wall_width)
        for lake_id, line in kept_walls.items()
    ]
    for (first_id, first), (second_id, second) in combinations(footprints.items(), 2):
        gap = float(first.distance(second))
        if gap <= 0.0:
            continue
        sill_size = max(MIN_SILL_SIZE_M, min(dam_cell_size, SILL_SIZE_PER_GAP * gap))
        margin = max(SILL_MARGIN_PER_GAP * gap, dam_cell_size)
        zone = sill_zone(first, second, margin, sill_size)
        if not zone.is_empty:
            structures.append(
                LakeStructure("sill", f"{first_id}-{second_id}", zone, sill_size, margin)
            )
    if outlet is not None:
        wall_reaches_the_outlet = any(
            float(line.distance(outlet)) <= wall_width + dam_buffer for line in kept_walls.values()
        )
        if lake.dam_outlet_disk is True or (
            lake.dam_outlet_disk is None and not wall_reaches_the_outlet
        ):
            structures.append(LakeStructure("dam_outlet", None, outlet, dam_cell_size, dam_buffer))
    return tuple(structures)


def sill_zone(first, second, margin: float, sill_size: float):
    """The overlap of the two lakes dilated by `margin`, from simplified outlines.

    A traced reservoir can hold some 17 000 vertices, and its raw buffer costs seconds. The
    outlines are simplified first at a tenth of the sill size, far below the cells placed
    there, so the zone moves by less than that tolerance.
    """
    tolerance = 0.1 * float(sill_size)
    dilated = [
        geometry.simplify(tolerance, preserve_topology=True).buffer(margin)
        for geometry in (first, second)
    ]
    zone = dilated[0].intersection(dilated[1])
    return zone.simplify(tolerance, preserve_topology=True)


# --- the lake shores a generated Voronoi mesh can follow ---------------------------------

LAKE_SHORE_SHARE = 0.6
"""Radius of the opening and closing of a lake, as a share of its largest shore cell.

A vertex circle reaches 0.55 segment and a mirror pair sits 0.23 segment off its line, so
the opposite shore must stay more than about 0.8 segment away, and around a lobe of that
radius a segment turns by less than 100 degrees.
"""

SIGNIFICANT_SHARE = 0.5
"""A change of the outline counts above this share of the squared radius. A right corner
rounded by the radius moves 0.21 of it, a corner of 60 degrees 0.69."""

_SHORE_SIMPLIFY_SHARE = 0.1
"""Tolerance of the outline simplification before the buffers, as a share of the radius."""

_QUAD_SEGS = 4
"""Segments per quarter circle of the buffers, since the resampling cuts the arcs anyway."""

_SAMPLE_SHARE = 0.25
"""Spacing of the size samples along a shore, as a share of the finest size."""


@dataclass(frozen=True)
class FollowedShores:
    """The lake outlines the mesh follows, one per lake, and what the change moved.

    `polygons` keeps the order of the lakes. `radius_m`, `left_out_m2` and `taken_in_m2`
    give, per lake, the radius of the smoothing, the area of the lake left out of the
    outline and the area of land taken in.
    """

    polygons: tuple
    radius_m: tuple[float, ...]
    left_out_m2: tuple[float, ...]
    taken_in_m2: tuple[float, ...]

    def notes(self) -> tuple[str, ...]:
        """One note per lake whose outline moved."""
        out = []
        for index, (radius, out_m2, in_m2) in enumerate(
            zip(self.radius_m, self.left_out_m2, self.taken_in_m2, strict=True)
        ):
            if out_m2 <= 0.0 and in_m2 <= 0.0:
                continue
            out.append(
                f"lakes: the faces follow lake {index} smoothed at {radius:.1f} m, the "
                f"cell scale: {out_m2:.0f} m2 of arms narrower than {2.0 * radius:.0f} m "
                f"left out, {in_m2:.0f} m2 of land as narrow taken in; a cell the lake "
                "covers for most of its area stays a lake cell"
            )
        return tuple(out)


def shore_rings(
    lakes: Sequence,
    size_at: Callable[[np.ndarray], np.ndarray],
    finest: float,
    barriers: Sequence = (),
    rivers: Sequence = (),
) -> FollowedShores:
    """The outlines of `lakes` that a generated Voronoi mesh follows.

    The mesh lays one mirror pair of generators on each segment of a face line, about one
    cell long. Where two stretches of shore come closer than about a cell, the pairs yield
    and the shore is followed in part. Each lake is opened, closed and opened again by
    `LAKE_SHORE_SHARE` times the largest cell size along its shore, so arms, necks and gaps
    narrower than twice that radius go. Only the changes larger than a rounded corner are
    kept. Near a barrier line laid on the shore the outline is the lake's own. A later lake
    closer to an earlier one than twice the radius gives up the strip next to it. Land a
    river runs on stays land, a radius wide on each side. A lake whose smoothed outline
    vanishes keeps its own.

    `size_at` maps points (k, 2) to the local cell size in m. `finest` is the finest size of
    the field, the sample spacing along the shores.
    """
    import shapely

    step = _SAMPLE_SHARE * float(finest)
    radii = [LAKE_SHORE_SHARE * _shore_size(lake, size_at, step) for lake in lakes]
    on_land = shapely.union_all(list(rivers)) if rivers else None
    shaped = [
        _smoothed(lake, radius, barriers, _off_the_lake(on_land, lake))
        for lake, radius in zip(lakes, radii, strict=True)
    ]
    for later in range(len(shaped)):
        for earlier in range(later):
            shaped[later] = _apart(shaped[later], shaped[earlier], size_at, radius=radii[later])
    kept = [
        smooth if not smooth.is_empty else lake for lake, smooth in zip(lakes, shaped, strict=True)
    ]
    return FollowedShores(
        polygons=tuple(kept),
        radius_m=tuple(radii),
        left_out_m2=tuple(
            float(lake.difference(smooth).area) for lake, smooth in zip(lakes, kept, strict=True)
        ),
        taken_in_m2=tuple(
            float(smooth.difference(lake).area) for lake, smooth in zip(lakes, kept, strict=True)
        ),
    )


def _shore_size(lake, size_at: Callable[[np.ndarray], np.ndarray], step: float) -> float:
    """The largest cell size in m along the rings of `lake`: its longest shore segment."""
    import shapely

    samples = []
    for line in polygon_rings(lake):
        count = max(4, int(np.ceil(line.length / step)))
        along = np.linspace(0.0, line.length, count, endpoint=False)
        samples.append(shapely.get_coordinates(shapely.line_interpolate_point(line, along)))
    return float(np.max(size_at(np.vstack(samples))))


def _smoothed(lake, radius: float, barriers: Sequence, rivers):
    """`lake` with no part, neck or gap narrower than `2 radius`, its outline kept at barriers.

    The lake is opened, closed and opened again: arms go, narrow land is taken in, and a neck
    the closing drew between two lobes goes. The land along the `rivers` off the lake is
    given back. Two parts left closer than `2 radius` are then drawn apart, the smaller giving
    way.
    """
    simple = lake.simplify(_SHORE_SIMPLIFY_SHARE * radius, preserve_topology=True)
    shaped = _opened(_closed(_opened(simple, radius), radius), radius)
    if rivers is not None and not rivers.is_empty:
        corridor = rivers.buffer(radius, quad_segs=_QUAD_SEGS)
        shaped = _opened(shaped.difference(corridor), radius)
    shaped = _parts_apart(shaped, radius)
    kept = _with_barrier_outline(_changes_that_count(lake, shaped, radius), lake, radius, barriers)
    return _without_crumbs(kept, radius)


def _changes_that_count(lake, shaped, radius: float):
    """`lake` with only the changes of `shaped` larger than `SIGNIFICANT_SHARE radius**2`.

    A rounded right corner or the simplification of a pixel staircase moves less than that,
    and the engine follows it as it is. An arm, a spit, a neck or an acute corner moves more.
    """
    import shapely

    if shaped.is_empty:
        return shaped
    floor = SIGNIFICANT_SHARE * radius * radius
    left_out = [part for part in shapely.get_parts(lake.difference(shaped)) if part.area > floor]
    taken_in = [part for part in shapely.get_parts(shaped.difference(lake)) if part.area > floor]
    if not left_out and not taken_in:
        return lake
    kept = lake.difference(shapely.union_all(left_out)) if left_out else lake
    return _polygonal(kept.union(shapely.union_all(taken_in)) if taken_in else kept)


def _off_the_lake(rivers, lake):
    """The parts of `rivers` that run outside `lake`, or None."""
    if rivers is None:
        return None
    outside = rivers.difference(lake)
    return None if outside.is_empty else outside


def _opened(geometry, radius: float):
    """The union of the discs of `radius` inside `geometry`."""
    eroded = geometry.buffer(-radius, quad_segs=_QUAD_SEGS)
    return _polygonal(eroded.buffer(radius, quad_segs=_QUAD_SEGS))


def _closed(geometry, radius: float):
    """`geometry` with every gap narrower than `2 radius` filled."""
    grown = geometry.buffer(radius, quad_segs=_QUAD_SEGS)
    return _polygonal(grown.buffer(-radius, quad_segs=_QUAD_SEGS))


def _parts_apart(geometry, radius: float):
    """The parts of `geometry` at least `2 radius` apart, the larger first."""
    import shapely
    from shapely.geometry import Polygon

    gap = 2.0 * radius
    kept: list = []
    for part in sorted(shapely.get_parts(geometry), key=lambda part: -part.area):
        for other in kept:
            if part.is_empty:
                break
            if part.distance(other) < gap:
                part = _opened(part.difference(other.buffer(gap, quad_segs=_QUAD_SEGS)), radius)
        kept.extend(p for p in shapely.get_parts(part) if not p.is_empty)
    return _polygonal(shapely.union_all(kept)) if kept else Polygon()


def _apart(later, earlier, size_at: Callable[[np.ndarray], np.ndarray], *, radius: float):
    """`later` less the strip closer to `earlier` than `2 LAKE_SHORE_SHARE` local cells."""
    from shapely.ops import nearest_points

    if later.is_empty or earlier.is_empty:
        return later
    near = np.vstack([np.asarray(point.coords) for point in nearest_points(later, earlier)])
    gap = 2.0 * LAKE_SHORE_SHARE * float(np.max(size_at(near)))
    if later.distance(earlier) >= gap:
        return later
    cut = _opened(later.difference(earlier.buffer(gap, quad_segs=_QUAD_SEGS)), radius)
    return _without_crumbs(cut, radius)


def _with_barrier_outline(shaped, lake, radius: float, barriers: Sequence):
    """`shaped` with the outline of `lake` put back within `radius` of each barrier stretch.

    A stretch is a part of a barrier line laid on the shore of `lake`. Across the band along
    it, flat at its ends, the outline is the lake's own, so the stretch stays on the ring.
    """
    import shapely
    from shapely.geometry import LineString

    if shaped.is_empty:
        return shaped
    stretches = [
        part
        for line in barriers
        for part in shapely.get_parts(shapely.line_merge(line.intersection(lake.boundary)))
        if isinstance(part, LineString) and part.length > 0.0
    ]
    if not stretches:
        return shaped
    band = shapely.union_all(
        [stretch.buffer(radius, cap_style="flat", quad_segs=_QUAD_SEGS) for stretch in stretches]
    )
    return _polygonal(shaped.difference(band).union(lake.intersection(band)))


def _without_crumbs(geometry, radius: float):
    """`geometry` without the parts and holes smaller than `radius**2`.

    The overlays leave crumbs where two outlines meet, a hole of a few square metres whose
    ring the mesh would follow in segments of a few metres.
    """
    import shapely
    from shapely.geometry import Polygon

    floor = radius * radius
    parts = []
    for part in shapely.get_parts(geometry):
        if part.area < floor:
            continue
        holes = [ring for ring in part.interiors if Polygon(ring).area >= floor]
        parts.append(Polygon(part.exterior, holes))
    return _polygonal(shapely.union_all(parts)) if parts else Polygon()


def _polygonal(geometry):
    """The polygons of `geometry`: a Polygon, a MultiPolygon, or an empty Polygon."""
    import shapely
    from shapely.geometry import MultiPolygon, Polygon

    parts = [part for part in shapely.get_parts(geometry) if isinstance(part, Polygon)]
    parts = [part for part in parts if not part.is_empty and part.area > 0.0]
    if not parts:
        return Polygon()
    return parts[0] if len(parts) == 1 else MultiPolygon(parts)
