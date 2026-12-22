"""How fine the mesh is at each place: the target cell size in m, on the DEM grid.

The size is `h0`, the cell size of `[mesh]`, where nothing asks for less. A river, a lake shore,
a dam, a zone or a narrow gap between two lines asks for a smaller size on a region. Each is a
term: the size on the region, which then grows with the distance d to it,

    h(x) = min( background(x), min over the terms of [ size + slope * d(x) ] )

The slope never exceeds `max_slope`, so two neighbouring cells never differ too much (Persson
2006, mesh size functions). The size is kept between the DEM pixel, because the ground is not
known any finer, and the size outside the catchment, where `outside_factor` coarsens it. The
engines `triangle` and `voronoi` follow this field. The regular grid does not read it.

The file has one section per question, and each can be read alone:

    the size field          how the terms become one size at each pixel     build_size_field
    rivers, lakes, walls    the terms the options ask for                   refinement_terms
    gaps between lines      enough cells between two close lines            line_gap_terms
    zones of the user       `[[mesh.zones]]`, by polygon, height or run     refinement_regions
    structures of a lake    its walls, the sill to the next lake, its dam   lake_structures
    shores to follow        the lake outline without arms under a cell      shore_rings

Distances and sizes are in m. They come from an exact Euclidean distance transform between
pixel centres. A region is a geometry, which marks every pixel it touches, or a
`PixelRegion`, the pixels a threshold selected.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from itertools import combinations

import numpy as np

from hydromodpy.errors import MeshError
from hydromodpy.grid import cell_polygons, polygon_rings
from hydromodpy.mesh.inputs import (
    BARRIERS,
    LineFamily,
    MeshInputs,
    RasterGrid,
    SizeField,
    grid_transform,
)
from hydromodpy.mesh.linework import CLEANUP_PIXEL_SHARE, kink_pieces
from hydromodpy.mesh.options import LakesOptions, MeshOptions, ZoneOptions
from hydromodpy.terrain.hand import height_above_stream

# --- the size field ---------------------------------------------------------------------------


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
                code="E303",
            )
        mask.setflags(write=False)
        object.__setattr__(self, "mask", mask)

    @property
    def is_empty(self) -> bool:
        """Whether no pixel is selected."""
        return not bool(self.mask.any())


@dataclass(frozen=True)
class SizeTerm:
    """A size on a region, growing back to the background outside it."""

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
    """The size field of the head of the file, kept between `h_floor` and `factor * h0`.

    Outside the catchment the background grows from `h0` to `factor * h0` over the transition,
    which is lengthened when it would be steeper than `max_slope`. A term of ramp `ramp_m` reaches
    `h0` at that distance, or further when `max_slope` holds it back.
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
    return _size_field(values, grid)


def _distance_to(region: object, grid: RasterGrid) -> np.ndarray | None:
    """The distance in m of each pixel centre to `region`, None when it touches no pixel."""
    from rasterio.features import rasterize
    from scipy.ndimage import distance_transform_edt

    if isinstance(region, PixelRegion):
        if region.grid != grid:
            raise MeshError(
                "a pixel region lies on another grid than the size field: "
                "draw it on the grid of the DEM",
                code="E303",
            )
        if region.is_empty:
            return None
        mask = region.mask
    else:
        mask = rasterize(
            [(region, 1)],
            out_shape=(grid.nrow, grid.ncol),
            transform=grid_transform(grid),
            fill=0,
            all_touched=True,
            dtype="uint8",
        ).astype(bool)
    if not mask.any():
        return None
    return distance_transform_edt(~mask, sampling=(grid.dy, grid.dx))


def _size_field(values: np.ndarray, grid: RasterGrid) -> SizeField:
    """The field of the checked values: one per pixel, finite and above 0 m."""
    values = np.array(values, dtype="<f8", copy=True, order="C")
    if values.shape != (grid.nrow, grid.ncol):
        raise MeshError(
            f"size field values have shape {values.shape}, the grid is "
            f"{(grid.nrow, grid.ncol)}: build them on the grid of the DEM",
            code="E303",
        )
    if not np.all(np.isfinite(values)) or np.any(values <= 0.0):
        raise MeshError(
            "size field values must be finite and above 0 m: check the cell sizes of [mesh]",
            code="E303",
        )
    values.setflags(write=False)
    return SizeField(values=values, grid=grid)


def floor_notes(terms: Sequence[SizeTerm], h0: float, h_floor: float) -> tuple[str, ...]:
    """One note per term that asks a size finer than the floor, which clips it."""
    return tuple(
        f"size term {term.name!r} asks {term.size_m:.2f} m, finer than the {h_floor:.2f} m "
        f"floor (DEM pixel): the cells there are {h_floor:.2f} m at best"
        for term in terms
        if term.size_m < h0 and term.size_m < h_floor
    )


# --- rivers, lakes, walls: the terms the options ask for --------------------------------------


def refinement_terms(
    options: MeshOptions,
    inputs: MeshInputs,
    families: Sequence[LineFamily],
    h0: float,
    pixel: float,
) -> list[SizeTerm]:
    """The refinement terms: barrier corners, rivers, lake shore and interior, structures, zones."""
    import shapely

    terms = barrier_corner_terms(families, h0, pixel)
    terms += river_terms(options, families, h0, pixel)
    lake = options.lakes
    if lake is not None:
        band = lake.shoreline_band if lake.shoreline_band is not None else 2.0 * lake.cell_size
        if inputs.lakes:
            lakes = shapely.union_all([polygon for _, polygon in inputs.lakes])
            terms.append(SizeTerm("lake_shore", lakes.boundary, lake.cell_size, band))
            if lake.interior_size is not None:
                terms.append(SizeTerm("lake_interior", lakes, lake.interior_size, lake.buffer))
        for structure in inputs.lake_structures:
            geometry = structure.geometry
            if geometry.geom_type not in ("Polygon", "MultiPolygon") and structure.buffer_m > 0.0:
                geometry = geometry.buffer(structure.buffer_m)
            terms.append(
                SizeTerm(
                    name=f"structure:{structure.label}",
                    region=geometry,
                    size_m=float(structure.size_m),
                    ramp_m=float(structure.buffer_m),
                )
            )
    for index, zone in enumerate(inputs.zones):
        if zone.region.is_empty:
            continue
        terms.append(SizeTerm(f"zone:{index}", zone.region, zone.cell_size_m, zone.ramp_m))
    return terms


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


def river_size_m(options: MeshOptions, pixel: float) -> float:
    """Cell size along the rivers: `rivers.cell_size`, else the pixel, never finer."""
    size = options.rivers.cell_size if options.rivers is not None else None
    return max(size or pixel, pixel)


def river_band_m(options: MeshOptions, h0: float) -> float:
    """Distance over which the size grows back from a river: `rivers.band`, else `2 * h0`."""
    band = options.rivers.band if options.rivers is not None else None
    return band if band is not None else 2.0 * h0


def barrier_corner_terms(families: Sequence[LineFamily], h0: float, pixel: float) -> list[SizeTerm]:
    """One term per barrier line with a stretch between two corners shorter than `h0`."""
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


def outside_coarsening(options: MeshOptions, inputs: MeshInputs) -> OutsideCoarsening | None:
    """The outside coarsening, when a catchment is known and the factor coarsens."""
    if inputs.catchment is None or options.outside_factor <= 1.0:
        return None
    return OutsideCoarsening(
        region=inputs.catchment,
        factor=options.outside_factor,
        transition_m=options.transition_distance,
    )


# --- gaps between lines -----------------------------------------------------------------------


# A point of the same line, or of a line it touches, counts as across a gap only when
# the way along the lines is more than this many times the straight distance.
GAP_DETOUR = 2.0

# Ratio of two size levels: a gap size is rounded down to its level, so a gap holds
# between `cells_across` and 1.19 times as many cells, or fewer where that takes cells under
# the DEM pixel.
GAP_LEVEL_RATIO = 2.0**0.25

# The gap lines are simplified at this share of the pixel first: a pixel staircase
# holds many short segments and a gap is only read to the pixel.
_SIMPLIFY_SHARE = 0.25

# Samples per tree query, which bounds the memory of the pair blocks.
_BLOCK = 20_000


def line_gap_terms(
    options: MeshOptions, families: Sequence[LineFamily], domain, h0: float, pixel: float
) -> list[SizeTerm]:
    """The terms of the gaps between the face lines and the domain outline."""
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


def gap_terms(
    lines: Sequence, *, domain, h0: float, pixel: float, cells_across: float, touch: float
) -> list[SizeTerm]:
    """The size terms of the gaps between `lines` and the rings of `domain`.

    A point is taken every half pixel along each line. Its gap is the distance to the nearest
    other line, or to a far part of its own line. The size there is the gap over `cells_across`,
    never under a pixel, laid on the chord that crosses the gap. The sizes are grouped by
    levels, one term per level. `touch` is the distance in m under which two lines touch.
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
    # the nearest line across, one block of points at a time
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
    # the size of each point, and one term per level of size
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
    """The lines without the ones that lie along an earlier line, within `touch` m."""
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
    """The segments of all the lines, laid end to end, without the ones of zero length."""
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


def _samples(lines: Sequence, step: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """A point at least every `step` m along each line: its place, its line and its arc length."""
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
    points: np.ndarray, line: np.ndarray, arc: np.ndarray, segment: np.ndarray, segments: _Segments
) -> _Pairs:
    """Each point with a segment near it: the nearest point of the segment and how far it is.

    `along` is the way from one to the other along the line, for a segment of the same line. On a
    closed line it is the shorter of the two ways.
    """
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


def _touching_places(lines: Sequence, touch: float) -> Callable:
    """A function that gives where two lines touch, None when they are more than `touch` m apart.

    Each pair of lines is worked out once.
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


def _across(
    pairs: _Pairs, sample: np.ndarray, touch: float, place_of: Callable, room
) -> np.ndarray:
    """The rows of `pairs` that look at each other across a gap, and not along one same line.

    Two points on one line, or on two lines that touch, are close to each other near a bend or a
    junction, where there is no gap. They count only when the way along the lines is more than
    `GAP_DETOUR` times the straight distance. On two lines, that way goes straight to the place
    where they touch, then straight to the other point. The chord must also stay in the domain (`room`).
    """
    import shapely

    apart = pairs.distance > touch
    same = pairs.line == pairs.other
    touching = np.zeros(len(same), dtype=bool)
    links = np.stack([pairs.line, pairs.other], axis=1)
    for first, second in np.unique(links[apart & ~same], axis=0):
        if place_of(int(first), int(second)) is not None:
            touching |= (links[:, 0] == first) & (links[:, 1] == second)
    # on one same line, or on two lines that do not touch
    plain = apart & ((same & (pairs.along > GAP_DETOUR * pairs.distance)) | (~same & ~touching))
    rows = np.flatnonzero(plain)
    chords = shapely.linestrings(np.stack([pairs.points[rows], pairs.nearest[rows]], axis=1))
    found = rows[shapely.covers(room, chords)]
    # on two lines that touch, only where it can beat the nearest found above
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
    rows = near[way > GAP_DETOUR * pairs.distance[near]]
    chords = shapely.linestrings(np.stack([pairs.points[rows], pairs.nearest[rows]], axis=1))
    near = rows[shapely.covers(room, chords)]
    return np.concatenate([found, near])


def gap_notes(terms: Sequence[SizeTerm], gap_cells: float) -> tuple[str, ...]:
    """One note when the size follows a gap: at how many points, down to which size."""
    import shapely

    if not terms:
        return ()
    chords = sum(len(shapely.get_parts(term.region)) for term in terms)
    finest = min(term.size_m for term in terms)
    return (
        f"gaps: the cell size follows the gaps between face lines or the domain outline, at "
        f"{chords} points, {gap_cells:g} cells across, down to {finest:.1f} m",
    )


# --- zones of the user ------------------------------------------------------------------------


# A seepage rate of one m/s reads better in mm/d, the unit of the field it comes from.
MM_PER_DAY_PER_M_PER_S = 1000.0 * 86400.0


@dataclass(frozen=True)
class ZoneRegion:
    """A region meshed at `cell_size_m`, the size ramping back over `ramp_m` outside it."""

    region: object  # shapely geometry or PixelRegion
    cell_size_m: float
    ramp_m: float


@dataclass(frozen=True, eq=False)
class RunField:
    """The extremes over time of one field of an earlier run, per cell of its mesh."""

    run: str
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


def refinement_regions(
    zones: Sequence[ZoneOptions],
    grid: RasterGrid,
    dem: np.ndarray | None = None,
    streams: Sequence | None = None,
    run_fields: Mapping[tuple[str, str], RunField] | None = None,
) -> tuple[tuple[ZoneRegion, ...], tuple[str, ...]]:
    """Each zone as a region with a cell size, in the order of `zones`, and the notes.

    A `polygon` zone reads its vector layer, an `above_stream` zone the pixels of the DEM
    low above the traced rivers, a `run` zone the cells of the run where its field passes
    the threshold, outlined in polygons. Without a DEM an `above_stream` zone is left out.
    """
    regions: list[ZoneRegion] = []
    notes: list[str] = []
    height: np.ndarray | None = None
    for zone in zones:
        width = float(zone.buffer if zone.buffer is not None else 2.0 * zone.cell_size)
        if zone.above_stream is not None:
            if dem is None:
                continue
            if height is None:
                height = _height_from_streams(dem, streams, grid)
            region, note = _low_ground_zone(zone, height, grid)
        elif zone.run is not None:
            region, note = _run_zone(zone, run_fields or {})
        else:
            region, note = _polygon_zone(zone, grid, width)
        regions.append(ZoneRegion(region, float(zone.cell_size), width))
        notes.extend(note)
    return tuple(regions), tuple(notes)


def _polygon_zone(zone: ZoneOptions, grid: RasterGrid, width: float):
    """The polygons of the layer of the zone. A line or a point is widened by `width` m."""
    import geopandas as gpd
    import shapely

    notes: tuple[str, ...] = ()
    frame = gpd.read_file(zone.polygon)
    frame = frame[frame.geometry.notna() & ~frame.geometry.is_empty]
    if frame.empty:
        raise MeshError(
            f"[[mesh.zones]] polygon = {zone.polygon} has no usable geometry: fix the layer",
            code="E303",
        )
    if frame.crs is None:
        notes = (f"zone {zone.polygon} has no CRS, read in the project CRS",)
    elif grid.crs is not None:
        frame = frame.to_crs(grid.crs)
    region = shapely.union_all(
        [
            geometry
            if geometry.geom_type in ("Polygon", "MultiPolygon")
            else geometry.buffer(width)
            for geometry in frame.geometry
        ]
    )
    if region.is_empty:
        raise MeshError(
            f"[[mesh.zones]] polygon = {zone.polygon} gives an empty region: fix the layer",
            code="E303",
        )
    return region, notes


def _low_ground_zone(
    zone: ZoneOptions, height: np.ndarray, grid: RasterGrid
) -> tuple[PixelRegion, tuple[str, ...]]:
    """The pixels less than `above_stream` m above the stream they drain to."""
    with np.errstate(invalid="ignore"):
        mask = np.isfinite(height) & (height < zone.above_stream)
    label = _zone_label(zone)
    notes = () if mask.any() else (f"zone {label} selects no pixel: it refines nothing",)
    return PixelRegion(mask, grid), notes


def _height_from_streams(dem: np.ndarray, streams: Sequence | None, grid: RasterGrid) -> np.ndarray:
    """The height in m of each pixel above the stream it drains to, NaN where it reaches none."""
    if not streams:
        raise MeshError(
            "[[mesh.zones]] above_stream measures the ground against the river network "
            "traced from the DEM, and none was traced: enable the river network with a threshold",
            code="E303",
        )
    return height_above_stream(dem, stream_pixels(streams, grid), grid.dx, grid.dy)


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


def _run_zone(
    zone: ZoneOptions,
    run_fields: Mapping[tuple[str, str], RunField],
):
    """The cells of the run where its field passes the threshold, outlined in polygons.

    The minimum over time says whether the field ever went below `below`, the maximum
    whether it ever went above `above`, so the seepage front of a wet winter counts even
    when the run ends in a dry summer.
    """
    import shapely

    field = run_fields.get((zone.run, zone.field))
    if field is None:
        raise MeshError(
            f"[[mesh.zones]] run = {zone.run!r} field = {zone.field!r}: the mesh step read no "
            "such field of that run: name a sealed run that holds it",
            code="E303",
        )
    selected = field.passing(zone.below, zone.above)
    polygons = cell_polygons(field.vertices, field.cells)
    chosen = [
        polygon
        for polygon, keep in zip(polygons, np.asarray(selected, dtype=bool), strict=True)
        if keep and polygon is not None
    ]
    region = shapely.union_all(chosen) if chosen else shapely.Polygon()
    label = _zone_label(zone)
    notes = () if chosen else (f"zone {label} selects no cell: it refines nothing",)
    return region, notes


def _zone_label(zone: ZoneOptions) -> str:
    """The zone in a few words, for a note of the plan."""
    if zone.above_stream is not None:
        return f"height above the stream below {zone.above_stream:g} m"
    side, value = ("below", zone.below) if zone.below is not None else ("above", zone.above)
    unit = "m" if zone.field == "water_table_depth" else "mm/d"
    shown = value if unit == "m" else value * MM_PER_DAY_PER_M_PER_S
    return f"{zone.field} {side} {shown:g} {unit} in run {zone.run}"


# --- structures of a lake: walls, sills and dams ----------------------------------------------


# Smallest cell size of a sill, in m.
MIN_SILL_SIZE_M = 5.0

# Cell size of a sill as a share of the gap between the two lakes.
SILL_SIZE_PER_GAP = 0.4

# Dilation of each lake for its sill zone, as a multiple of the gap, at least the dam size.
SILL_MARGIN_PER_GAP = 1.5

# Tolerance of the sill outlines, as a share of the sill cell, too small to move a node.
_SILL_SIMPLIFY_SHARE = 0.1


@dataclass(frozen=True)
class LakeStructure:
    """A hydraulic structure of a lake that the mesh refines around."""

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
    lake: LakesOptions | None,
) -> tuple[LakeStructure, ...]:
    """The structures to refine, none without a `[mesh.lakes]` table.

    A cutoff wall takes `dam_cell_size`. For each pair of lakes, the land between them (the sill)
    takes a share of the gap, so it holds a few cells, and `dam_cell_size` at most. The outlet takes a disk of
    `dam_cell_size`, unless a wall already refines it.
    """
    if lake is None:
        return ()
    dam_cell_size = float(lake.dam_cell_size)
    dam_buffer = float(lake.dam_buffer)
    wall_width = float(lake.hfb_buffer if lake.hfb_buffer is not None else 2.0 * lake.dam_buffer)
    kept_walls = {lake_id: line for lake_id, line in walls.items() if not line.is_empty}
    structures = [
        LakeStructure("cutoff_wall", lake_id, line, dam_cell_size, wall_width)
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
    """The overlap of the two lakes dilated by `margin`, from simplified outlines."""
    tolerance = _SILL_SIMPLIFY_SHARE * float(sill_size)
    dilated = [
        geometry.simplify(tolerance, preserve_topology=True).buffer(margin)
        for geometry in (first, second)
    ]
    zone = dilated[0].intersection(dilated[1])
    return zone.simplify(tolerance, preserve_topology=True)


# --- shores the mesh follows ------------------------------------------------------------------


# Radius of the opening and closing of a lake, as a share of its largest shore cell.
LAKE_SHORE_SHARE = 0.6

# A change of the outline counts above this share of the squared radius.
SIGNIFICANT_SHARE = 0.5

# Tolerance of the outline simplification before the buffers, as a share of the radius.
_SHORE_SIMPLIFY_SHARE = 0.1

# Segments per quarter circle of the buffers, since the resampling cuts the arcs anyway.
_QUAD_SEGS = 4

# Spacing of the size samples along a shore, as a share of the finest size.
_SAMPLE_SHARE = 0.25


@dataclass(frozen=True)
class FollowedShores:
    """The lake outlines the mesh follows, one per lake, and a note per lake that moved."""

    polygons: tuple
    notes: tuple[str, ...]


def shore_rings(
    lakes: Sequence,
    size_at: Callable[[np.ndarray], np.ndarray],
    finest: float,
    barriers: Sequence = (),
    rivers: Sequence = (),
) -> FollowedShores:
    """The outlines of `lakes` that a generated Voronoi mesh follows.

    The Voronoi engine puts a pair of cell centres on each segment of a face line, one on each
    side as in a mirror, and a segment is about one cell long. Where two stretches of shore come
    closer than about a cell, pairs are dropped and the shore is followed in part. Each lake is opened, closed and opened
    again by `LAKE_SHORE_SHARE` times the largest cell size along its shore, so arms,
    necks and gaps narrower than twice that radius go. Only the changes larger than a
    rounded corner are kept. Near a barrier line laid on the shore the outline is the
    lake's own. Where two lakes come closer than about a cell, the later one
    gives up the strip next to the other. Land a river runs on stays land, a radius wide on each side. A
    lake whose smoothed outline vanishes keeps its own.

    `size_at` maps points (k, 2) to the local cell size in m. `finest` is the finest
    size of the field: the shores are sampled every quarter of it.
    """
    import shapely

    step = _SAMPLE_SHARE * float(finest)
    radii = [LAKE_SHORE_SHARE * _shore_size(lake, size_at, step) for lake in lakes]
    on_land = shapely.union_all(list(rivers)) if rivers else None
    shaped = []
    for lake, radius in zip(lakes, radii, strict=True):
        around = None if on_land is None else on_land.difference(lake)
        shaped.append(_smoothed(lake, radius, barriers, around))
    for later in range(len(shaped)):
        for earlier in range(later):
            shaped[later] = _apart(shaped[later], shaped[earlier], size_at, radius=radii[later])
    kept = [
        smooth if not smooth.is_empty else lake for lake, smooth in zip(lakes, shaped, strict=True)
    ]
    notes = tuple(
        f"lakes: the faces follow lake {index} smoothed at {radius:.1f} m, the cell scale: "
        f"{float(lake.difference(smooth).area):.0f} m2 of arms left out, "
        f"{float(smooth.difference(lake).area):.0f} m2 of land as narrow taken in; a cell "
        "the lake covers for most of its area stays a lake cell"
        for index, (lake, smooth, radius) in enumerate(zip(lakes, kept, radii, strict=True))
        if not (lake.difference(smooth).area <= 0.0 and smooth.difference(lake).area <= 0.0)
    )
    return FollowedShores(polygons=tuple(kept), notes=notes)


def _shore_size(lake, size_at: Callable[[np.ndarray], np.ndarray], step: float) -> float:
    """The largest local cell size along the rings of `lake`, sampled every `step` m."""
    import shapely

    samples = []
    for line in polygon_rings(lake):
        count = max(4, int(np.ceil(line.length / step)))
        along = np.linspace(0.0, line.length, count, endpoint=False)
        samples.append(shapely.get_coordinates(shapely.line_interpolate_point(line, along)))
    return float(np.max(size_at(np.vstack(samples))))


def _smoothed(lake, radius: float, barriers: Sequence, rivers):
    """One lake without what is narrower than twice `radius`, the river banks around it kept."""
    simple = lake.simplify(_SHORE_SIMPLIFY_SHARE * radius, preserve_topology=True)
    shaped = _opened(_closed(_opened(simple, radius), radius), radius)
    if rivers is not None and not rivers.is_empty:
        shaped = _opened(shaped.difference(rivers.buffer(radius, quad_segs=_QUAD_SEGS)), radius)
    shaped = _parts_apart(shaped, radius)
    kept = _with_barrier_outline(_changes_that_count(lake, shaped, radius), lake, radius, barriers)
    return _without_crumbs(kept, radius)


def _opened(geometry, radius: float):
    """Shrunk by `radius` then grown back: an arm narrower than twice `radius` goes."""
    eroded = geometry.buffer(-radius, quad_segs=_QUAD_SEGS)
    return _polygonal(eroded.buffer(radius, quad_segs=_QUAD_SEGS))


def _closed(geometry, radius: float):
    """Grown by `radius` then shrunk back: a gap narrower than twice `radius` fills."""
    grown = geometry.buffer(radius, quad_segs=_QUAD_SEGS)
    return _polygonal(grown.buffer(-radius, quad_segs=_QUAD_SEGS))


def _changes_that_count(lake, shaped, radius: float):
    """The lake with only the changes of `shaped` larger than a rounded corner."""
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


def _parts_apart(geometry, radius: float):
    """The parts of a lake at least twice `radius` apart: the smaller part gives up the strip."""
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
    """The `later` lake without the strip closer than about a cell to the `earlier` one."""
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
    """`shaped` with the outline of the lake itself, within `radius` of a wall laid on the shore."""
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
    """The geometry without its parts and its holes smaller than the square of `radius`."""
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
    """The polygons of a geometry, without the lines and points an intersection can leave."""
    import shapely
    from shapely.geometry import MultiPolygon, Polygon

    parts = [part for part in shapely.get_parts(geometry) if isinstance(part, Polygon)]
    parts = [part for part in parts if not part.is_empty and part.area > 0.0]
    if not parts:
        return Polygon()
    return parts[0] if len(parts) == 1 else MultiPolygon(parts)
