"""The lines of a mesh plan: the families, the cleanup, the resampling, the outline smoothing.

These are the v2 `mesh/planning` and `mesh/resample` functions the planner of `plan.py`
calls. They read the dataclasses of `plan.py` and never the other way round at import time.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace

import numpy as np

from hydromodpy.errors import MeshError
from hydromodpy.grid import polygon_rings
from hydromodpy.mesh.options import MeshOptions
from hydromodpy.mesh.plan import (
    BARRIERS,
    CLEANUP_PIXEL_SHARE,
    FAMILY_NAMES,
    KINK_MIN_SHARE,
    KINK_TURN_RAD,
    LUMPED,
    MIN_SEGMENT_SHARE,
    OUTLINE_CUT_SHARE,
    OUTLINE_SIMPLIFY_SHARE,
    RIVER_MARGIN_SHARE,
    RIVER_STUB_SHARE,
    RIVERS,
    STAIR_EDGE_SHARE,
    STUB_TOLERANCES,
    Cleanup,
    GeologyLines,
    LineFamily,
    MeshInputs,
    SizeField,
    sample,
)

_RING_SEGMENTS = 3
_NODE_TOL_REL = 1.0e-9
_SAMPLES_PER_CELL = 4
_SAME_OUTLINE_TOL = 1.0e-6
_SIDE_PROBE_REL = 1.0e-7
_SIDE_PROBE_GRIDS = 2.0
_RING_QUAD_SEGS = 64


# -- geometry tools --------------------------------------------------------------


def node_tolerance(domain) -> float:
    """Distance [m] under which a fixed node lies on a line: 1e-9 of the domain extent."""
    minx, miny, maxx, maxy = domain.bounds
    return max(_NODE_TOL_REL * max(maxx - minx, maxy - miny), 1.0e-9)


def _lake_polygons(inputs: MeshInputs) -> list:
    return [polygon for _, polygon in inputs.lakes]


def _barrier_lines(inputs: MeshInputs) -> list:
    return [line for _, line in inputs.barriers]


# -- geology contacts --------------------------------------------------------------


def contact_lines(zones: Iterable[tuple[str, object]], *, grid: float = 0.0) -> GeologyLines:
    """The shared boundaries between polygons of different zone keys, as oriented lines."""
    import shapely
    from shapely.geometry import LineString
    from shapely.strtree import STRtree

    by_zone: dict[str, list] = {}
    for key, geometry in zones:
        if geometry is None or geometry.is_empty:
            continue
        if geometry.geom_type not in ("Polygon", "MultiPolygon"):
            raise MeshError(f"geology zone {key!r} holds a {geometry.geom_type}", code="E303")
        by_zone.setdefault(str(key), []).append(geometry)
    keys = sorted(by_zone)
    merged = [shapely.union_all(by_zone[key]) for key in keys]
    if not merged:
        return GeologyLines(lines=(), zone_left=(), zone_right=())
    minx, miny, maxx, maxy = shapely.total_bounds(merged)
    probe = max(_SIDE_PROBE_REL * max(maxx - minx, maxy - miny), _SIDE_PROBE_GRIDS * grid)
    tree = STRtree(merged)
    pairs = tree.query(merged, predicate="dwithin", distance=grid)
    rows = []
    for first, second in sorted((int(a), int(b)) for a, b in pairs.T if a < b):
        shared = shapely.intersection(
            merged[first].boundary, merged[second].boundary, grid_size=grid or None
        )
        for line in _merged_lines(shared):
            if not _left_is(merged[first], line, probe):
                line = LineString(line.coords[::-1])
            rows.append((keys[first], keys[second], _canonical_start(line)))
    rows.sort(key=lambda row: (row[0], row[1], row[2].coords[0], row[2].coords[-1]))
    return GeologyLines(
        lines=tuple(row[2] for row in rows),
        zone_left=tuple(row[0] for row in rows),
        zone_right=tuple(row[1] for row in rows),
    )


def band_zones(
    axis: str,
    breaks: Sequence[float],
    labels: Sequence[str],
    bounds: tuple[float, float, float, float],
    *,
    relative: bool,
) -> list[tuple[str, object]]:
    """The bands of an analytical support, as slices of `bounds` cut at `breaks` along `axis`.

    A relative break is a share of the extent along the axis. Feed the result to
    `contact_lines` with the default exact grid.
    """
    from shapely.geometry import box

    xmin, ymin, xmax, ymax = bounds
    along_x = axis == "x"
    low, high = (xmin, xmax) if along_x else (ymin, ymax)
    cuts = (
        [low + float(v) * (high - low) for v in breaks] if relative else [float(v) for v in breaks]
    )
    if any(v <= low or v >= high for v in cuts):
        raise MeshError(
            f"the breaks of the generated_bands support lie outside ({low}, {high})", code="E303"
        )
    edges = [low, *cuts, high]
    return [
        (label, box(a, ymin, b, ymax) if along_x else box(xmin, a, xmax, b))
        for label, a, b in zip(labels, edges[:-1], edges[1:], strict=True)
    ]


def ring_zones(
    radii: Sequence[float],
    labels: Sequence[str],
    bounds: tuple[float, float, float, float],
    *,
    centre: tuple[float | None, float | None] = (None, None),
    relative: bool,
) -> list[tuple[str, object]]:
    """The concentric zones of an analytical support: a disc and annuli inside `bounds`.

    A relative radius is a share of the largest circle around the centre that stays inside
    `bounds`. A centre left at None is the middle of `bounds`.
    """
    from shapely.geometry import Point, Polygon, box

    xmin, ymin, xmax, ymax = bounds
    x = 0.5 * (xmin + xmax) if centre[0] is None else float(centre[0])
    y = 0.5 * (ymin + ymax) if centre[1] is None else float(centre[1])
    inscribed = min(x - xmin, xmax - x, y - ymin, ymax - y)
    if inscribed <= 0.0:
        raise MeshError(
            "the centre of the generated_rings support lies outside its domain", code="E303"
        )
    values = [float(v) * inscribed for v in radii] if relative else [float(v) for v in radii]
    if any(v >= inscribed for v in values):
        raise MeshError(
            "the radii of the generated_rings support must lie inside the largest circle "
            "around its centre",
            code="E303",
        )
    discs = [Point(x, y).buffer(radius, quad_segs=_RING_QUAD_SEGS) for radius in values]
    inner = [Polygon(), *discs]
    outer = [*discs, box(xmin, ymin, xmax, ymax)]
    return [
        (label, out.difference(inn)) for label, inn, out in zip(labels, inner, outer, strict=True)
    ]


def _merged_lines(shared) -> list:
    """The line parts of a boundary intersection, merged node to node; points dropped."""
    import shapely
    from shapely.geometry import LineString

    if shared.is_empty:
        return []
    return [
        part
        for part in shapely.get_parts(shapely.line_merge(shared))
        if isinstance(part, LineString) and part.length > 0.0
    ]


def _left_is(zone, line, probe: float) -> bool:
    """Whether `zone` lies left of the longest segment of `line`."""
    from shapely.geometry import Point

    coords = np.asarray(line.coords, dtype=float)
    steps = np.diff(coords, axis=0)
    longest = int(np.argmax(np.hypot(steps[:, 0], steps[:, 1])))
    middle = coords[longest] + 0.5 * steps[longest]
    direction = steps[longest]
    normal = np.array([-direction[1], direction[0]]) / np.hypot(*direction)
    return bool(zone.contains(Point(middle + probe * normal)))


def _canonical_start(line):
    """A closed contact starts at its smallest vertex; an open one is left as is."""
    from shapely.geometry import LineString

    if not line.is_closed:
        return line
    coords = [tuple(xy) for xy in line.coords[:-1]]
    start = coords.index(min(coords))
    ring = coords[start:] + coords[:start]
    return LineString([*ring, ring[0]])


# -- line families -----------------------------------------------------------------


def requested_families(
    options: MeshOptions, inputs: MeshInputs, domain, *, pixel: float
) -> tuple[tuple[LineFamily, ...], tuple[str, ...]]:
    """The line families `[mesh.families]` asks for, clipped to `domain`, and the notes."""
    ignored = frozenset(FAMILY_NAMES) if options.engine in LUMPED else frozenset()
    wanted = options.families
    notes: list[str] = []
    families: list[LineFamily] = []
    if _skipped(RIVERS, wanted.rivers, ignored, notes, options.engine):
        pass
    elif wanted.rivers == "cell" and inputs.rivers:
        if follows_shores_by_pairs(options, inputs):
            margin = river_margin(options, pixel)
            lines = _rivers_off_lakes(inputs.rivers, _lake_polygons(inputs), domain, margin)
        else:
            lines, _ = _clipped(inputs.rivers, domain)
        if lines:
            families.append(LineFamily(RIVERS, "cell", lines))
    if _skipped("geology", wanted.geology, ignored, notes, options.engine):
        pass
    elif wanted.geology == "face" and inputs.geology is not None:
        lines, zones = _clipped(
            inputs.geology.lines,
            domain,
            zip(inputs.geology.zone_left, inputs.geology.zone_right, strict=True),
        )
        if lines:
            families.append(
                LineFamily(
                    "geology",
                    "face",
                    lines,
                    zone_left=tuple(left for left, _ in zones),
                    zone_right=tuple(right for _, right in zones),
                )
            )
    if _skipped("lakes", wanted.lakes, ignored, notes, options.engine):
        pass
    elif wanted.lakes == "face" and inputs.lakes:
        lines, _ = _clipped(_rings(_lake_polygons(inputs)), domain)
        if lines:
            families.append(LineFamily("lakes", "face", lines, closed=True))
    if _skipped(BARRIERS, wanted.barriers, ignored, notes, options.engine):
        pass
    elif wanted.barriers == "face" and inputs.barriers:
        lines, _ = _clipped(_barrier_lines(inputs), domain)
        if lines:
            families.append(LineFamily(BARRIERS, "face", lines))
    if _skipped("watershed_boundary", wanted.watershed_boundary, ignored, notes, options.engine):
        pass
    elif wanted.watershed_boundary == "face" and inputs.catchment is not None:
        lines, _ = _clipped(_rings((inputs.catchment,)), domain)
        if lines:
            families.append(LineFamily("watershed_boundary", "face", lines, closed=True))
    return tuple(families), tuple(notes)


def _skipped(name: str, value: str, ignored: frozenset[str], notes: list[str], engine: str) -> bool:
    """Whether the engine ignores the family and the file builds it anyway, with a note."""
    if value == "none" or name not in ignored:
        return False
    notes.append(
        f"[mesh.families] {name} = '{value}' is skipped: the mesh engine "
        f"'{engine}' ignores the {name.replace('_', ' ')}."
    )
    return True


def river_margin(options: MeshOptions, pixel: float) -> float:
    """How far [m] a river of a generated Voronoi mesh stays off the lake outlines."""
    return RIVER_MARGIN_SHARE * max(options.river_cell_size or pixel, pixel)


def follows_shores_by_pairs(options: MeshOptions, inputs: MeshInputs) -> bool:
    """Whether the engine lays mirror pairs on lake shores: a generated Voronoi mesh with lakes."""
    return (
        options.engine == "voronoi"
        and options.families.lakes == "face"
        and inputs.triangulation is None
        and bool(inputs.lakes)
    )


def with_shore_rings(
    families: tuple[LineFamily, ...],
    inputs: MeshInputs,
    domain,
    size_field: SizeField,
    *,
    margin: float,
) -> tuple[tuple[LineFamily, ...], tuple[str, ...]]:
    """The families with the lake rings a generated Voronoi mesh can follow, and the notes.

    The rivers also stay `margin` off the outlines the mesh follows: a river that crossed
    a ring would bend it at the crossing.
    """
    from hydromodpy.mesh.sizing import shore_rings

    shores = shore_rings(
        _lake_polygons(inputs),
        lambda xy: sample(size_field, xy),
        barriers=tuple(_barrier_lines(inputs)),
        rivers=tuple(inputs.rivers),
        finest=float(size_field.values.min()),
    )
    lines, _ = _clipped(_rings(shores.polygons), domain)
    if not lines:
        return families, ()
    rivers: tuple = ()
    if inputs.rivers:
        lakes = (*_lake_polygons(inputs), *shores.polygons)
        rivers = _rivers_off_lakes(inputs.rivers, lakes, domain, margin)
    out = []
    for family in families:
        if family.name == "lakes":
            out.append(replace(family, lines=lines))
        elif family.name == RIVERS:
            if rivers:
                out.append(replace(family, lines=rivers))
        else:
            out.append(family)
    return tuple(out), shores.notes()


def _rivers_off_lakes(lines: Iterable, lakes: Iterable, domain, margin: float) -> tuple:
    """The parts of `lines` in `domain` off the `lakes`, each end on a lake cut back."""
    import shapely
    from shapely.ops import substring

    union = shapely.union_all(list(lakes))
    parts, _ = _clipped(lines, domain.difference(union))
    touch = 1.0e-6 * max(margin, 1.0)
    kept = []
    for part in parts:
        length = part.length
        cut = min(margin, RIVER_STUB_SHARE * length)
        head = cut if union.distance(shapely.Point(part.coords[0])) <= touch else 0.0
        tail = cut if union.distance(shapely.Point(part.coords[-1])) <= touch else 0.0
        if length - head - tail > 0.0:
            kept.append(substring(part, head, length - tail))
    return tuple(kept)


def _rings(polygons: Iterable) -> list:
    """Every ring of `polygons` in normalized form, sorted, so their order never counts."""
    import shapely

    parts = shapely.get_parts(list(polygons))
    rings = polygon_rings(*(shapely.normalize(polygon) for polygon in parts))
    return sorted(rings, key=lambda ring: tuple(map(tuple, ring.coords)))


def _clipped(lines: Iterable, domain, tags: Iterable | None = None) -> tuple[tuple, list]:
    """The parts of `lines` inside `domain`, each oriented as its source, with its tag."""
    import shapely
    from shapely.geometry import LineString

    tag_list = list(tags) if tags is not None else None
    parts_out: list = []
    tags_out: list = []
    for index, line in enumerate(lines):
        pieces = []
        for part in shapely.get_parts(shapely.line_merge(line.intersection(domain))):
            if not isinstance(part, LineString) or part.length <= 0.0:
                continue
            if _runs_backwards(part, line):
                part = LineString(part.coords[::-1])
            pieces.append((line.project(shapely.Point(part.coords[0])), part))
        for _, part in sorted(pieces, key=lambda piece: piece[0]):
            parts_out.append(part)
            tags_out.append(tag_list[index] if tag_list is not None else None)
    return tuple(parts_out), tags_out


def _runs_backwards(part, source) -> bool:
    """Whether `part`, a piece of `source`, runs against it; a ring wraps at its start."""
    import shapely

    head = source.project(shapely.Point(part.coords[0]))
    ahead = source.project(part.interpolate(min(0.5 * part.length, 1.0e-3 * source.length)))
    advance = ahead - head
    if source.is_closed:
        advance %= source.length
        return advance > 0.5 * source.length
    return advance < 0.0


# -- barrier lines along a lake ring -------------------------------------------------


@dataclass(frozen=True)
class _Stretch:
    """A part of a barrier line on ring `ring` from `start` to `end`."""

    ring: int
    start: np.ndarray
    end: np.ndarray
    middle: np.ndarray


@dataclass(frozen=True)
class BarrierSplit:
    """The families with each barrier line cut off the rings, and how to weld it back."""

    families: tuple[LineFamily, ...]
    fixed_points: np.ndarray
    layout: tuple[tuple, ...] = ()
    barrier: LineFamily | None = None
    tolerance: float = 0.0

    def welded(self, resampled: Sequence[LineFamily]) -> tuple[LineFamily, ...]:
        """The resampled families with each barrier line made whole again."""
        import shapely
        from shapely.geometry import LineString

        if self.barrier is None or not self.layout:
            return tuple(resampled)
        pieces = next((family.lines for family in resampled if family.name == BARRIERS), ())
        rings = next(family for family in resampled if family.name == "lakes").lines
        lines = []
        for parts in self.layout:
            coords: list[np.ndarray] = []
            for part in parts:
                if isinstance(part, _Stretch):
                    run = _ring_run(rings[part.ring], part, self.tolerance)
                    if coords:
                        coords[-1] = coords[-1][:-1]
                    coords.append(run)
                    continue
                piece = shapely.get_coordinates(pieces[part])
                if coords:
                    piece = piece[1:]
                coords.append(piece)
            lines.append(LineString(np.vstack(coords)))
        others = tuple(family for family in resampled if family.name != BARRIERS)
        return (*others, replace(self.barrier, lines=tuple(lines)))


def split_barriers(
    families: Sequence[LineFamily],
    tolerance: float,
    *,
    shortest: Callable[[np.ndarray], np.ndarray] | None = None,
) -> BarrierSplit:
    """Cut each barrier line where it leaves a ring of the lake family.

    A segment runs along a ring when its two ends and its middle lie within `tolerance` [m]
    of it. A wing shorter than `shortest(xy)` [m] where it leaves a stretch is left out: no
    cell resolves it. The stretch ends become fixed nodes, and `welded` puts the line back
    together with the resampled ring vertices, so an engine meshes the stretch once.
    """
    import shapely
    from shapely.geometry import LineString

    families = tuple(families)
    barrier = next((family for family in families if family.name == BARRIERS), None)
    ring_family = next((family for family in families if family.name == "lakes"), None)
    if barrier is None or ring_family is None:
        return BarrierSplit(families, np.empty((0, 2)))
    rings = ring_family.lines
    pieces: list = []
    layout: list[tuple] = []
    ends: list[np.ndarray] = []
    for line in barrier.lines:
        parts: list = []
        for ring, coords in _runs(shapely.get_coordinates(line), rings, tolerance):
            if ring < 0:
                parts.append(len(pieces))
                pieces.append(LineString(coords))
                continue
            middle = shapely.get_coordinates(LineString(coords).interpolate(0.5, normalized=True))[
                0
            ]
            parts.append(_Stretch(ring, coords[0], coords[-1], middle))
            ends.extend([coords[0], coords[-1]])
        layout.append(_without_short_wings(parts, pieces, shortest))
    if not ends:
        return BarrierSplit(families, np.empty((0, 2)))
    kept = sorted({part for parts in layout for part in parts if isinstance(part, int)})
    renumber = {old: new for new, old in enumerate(kept)}
    layout = [
        tuple(renumber[part] if isinstance(part, int) else part for part in parts)
        for parts in layout
    ]
    split = tuple(family for family in families if family.name != BARRIERS)
    if kept:
        split = (*split, replace(barrier, lines=tuple(pieces[index] for index in kept)))
    return BarrierSplit(split, np.vstack(ends), tuple(layout), barrier, tolerance)


def _without_short_wings(parts: list, pieces: Sequence, shortest) -> tuple:
    """`parts` without a first or last piece next to a stretch shorter than `shortest` there."""
    kept = list(parts)
    if shortest is None:
        return tuple(kept)
    if len(kept) > 1 and isinstance(kept[-1], int) and isinstance(kept[-2], _Stretch):
        wing = pieces[kept[-1]]
        if wing.length < shortest(np.asarray(wing.coords[:1]))[0]:
            kept.pop()
    if len(kept) > 1 and isinstance(kept[0], int) and isinstance(kept[1], _Stretch):
        wing = pieces[kept[0]]
        if wing.length < shortest(np.asarray(wing.coords[-1:]))[0]:
            kept.pop(0)
    return tuple(kept)


def _runs(coords: np.ndarray, rings: Sequence, tolerance: float) -> list[tuple[int, np.ndarray]]:
    """The parts of a line in order: `(ring, coords)` on a ring, `(-1, coords)` off them."""
    import shapely

    start, stop = coords[:-1], coords[1:]
    probes = shapely.points(np.vstack([start, stop, 0.5 * (start + stop)]))
    count = len(start)
    on = np.full(count, -1, dtype=np.int64)
    for index, ring in enumerate(rings):
        near = shapely.distance(probes, ring) <= tolerance
        hit = near[:count] & near[count : 2 * count] & near[2 * count :] & (on < 0)
        on[hit] = index
    parts: list[tuple[int, np.ndarray]] = []
    first = 0
    for k in range(1, count + 1):
        if k == count or on[k] != on[first]:
            parts.append((int(on[first]), coords[first : k + 1]))
            first = k
    return parts


def _ring_run(ring, stretch: _Stretch, tolerance: float) -> np.ndarray:
    """The ring vertices from the start of `stretch` to its end, in its direction."""
    import shapely
    from shapely.geometry import LineString

    coords = shapely.get_coordinates(ring)
    closed = ring.is_closed
    vertices = coords[:-1] if closed else coords
    first = _vertex_at(vertices, stretch.start, tolerance)
    last = _vertex_at(vertices, stretch.end, tolerance)
    n = len(vertices)
    if not closed:
        step = 1 if last >= first else -1
        return vertices[first : last + step : step]
    forward = vertices[(first + np.arange((last - first) % n + 1)) % n]
    backward = vertices[(first - np.arange((first - last) % n + 1)) % n]
    gap = [
        float(shapely.distance(shapely.Point(stretch.middle), LineString(path)))
        if len(path) > 1
        else np.inf
        for path in (forward, backward)
    ]
    return forward if gap[0] <= gap[1] else backward


def _vertex_at(vertices: np.ndarray, point: np.ndarray, tolerance: float) -> int:
    """The index of the ring vertex on `point`, which resampling made a fixed node."""
    gap = np.hypot(*(vertices - point).T)
    index = int(np.argmin(gap))
    if gap[index] > tolerance:
        raise MeshError(
            f"the barrier stretch end ({point[0]:.3f}, {point[1]:.3f}) is {gap[index]:.3e} m "
            "from the nearest vertex of the resampled lake ring, rebuild the plan",
            code="E303",
        )
    return index


# -- resampling at the local size ----------------------------------------------------


@dataclass(frozen=True)
class Resampled:
    """The resampled families, and how many fixed edges stayed shorter than 0.8 cell."""

    families: tuple[LineFamily, ...]
    short_fixed_edges: int


def resample_families(
    families: Sequence[LineFamily],
    *,
    domain,
    size_field: SizeField,
    fixed_points: np.ndarray | None = None,
) -> Resampled:
    """Resample every line of `families` on `size_field`; names, zones and orientation kept.

    The fixed nodes are the line ends, the confluences, the crossings between any two
    lines, the contacts with the domain boundary and the corners of a barrier line, so a
    barrier keeps its exact course. `fixed_points` (k, 2) are fixed nodes besides those: a
    line that passes on one keeps it as a vertex. Between two fixed nodes a line is cut
    into n segments of equal integral ds / h, none shorter than 0.8 local cell, except a
    whole edge between two fixed nodes that is shorter than that: it is kept whole and
    counted.
    """
    import shapely
    from shapely.strtree import STRtree

    lines = [line for family in families for line in family.lines]
    if not lines:
        return Resampled(families=tuple(families), short_fixed_edges=0)
    tol = node_tolerance(domain)
    extra = (
        [np.asarray(fixed_points, dtype=float).reshape(-1, 2)] if fixed_points is not None else []
    )
    finest = float(size_field.values.min())
    shortest = KINK_MIN_SHARE * finest
    extra += [
        _kinks(line, shortest)
        for family in families
        if family.name == BARRIERS
        for line in family.lines
    ]
    nodes = np.unique(np.vstack([_fixed_nodes(lines, domain), *extra]), axis=0)
    tree = STRtree(shapely.points(nodes))
    cover = domain.buffer(tol)
    shapely.prepare(cover)
    step = finest / _SAMPLES_PER_CELL

    def size_at(xy: np.ndarray) -> np.ndarray:
        return sample(size_field, xy)

    short = 0
    resampled: list[LineFamily] = []
    for family in families:
        new_lines = []
        for line in family.lines:
            new_line, line_short = _resample_line(line, nodes, tree, tol, step, size_at, cover)
            new_lines.append(new_line)
            short += line_short
        resampled.append(replace(family, lines=tuple(new_lines)))
    return Resampled(families=tuple(resampled), short_fixed_edges=short)


def _fixed_nodes(lines: list, domain) -> np.ndarray:
    """Coordinates (k, 2) of the ends of the noded union of the lines and the boundary."""
    import shapely

    rings = polygon_rings(domain)
    noded = shapely.get_parts(shapely.node(shapely.multilinestrings([*lines, *rings])))
    ends = np.concatenate(
        [
            shapely.get_coordinates(shapely.get_point(noded, 0)),
            shapely.get_coordinates(shapely.get_point(noded, -1)),
        ]
    )
    return np.unique(ends, axis=0)


def kink_pieces(line) -> list:
    """`line` cut at the vertices where it turns by more than `KINK_TURN_RAD`."""
    import shapely
    from shapely.geometry import LineString

    coords = shapely.get_coordinates(line)
    cuts = [0, *(_kink_indices(coords) + 1).tolist(), len(coords) - 1]
    return [LineString(coords[a : b + 1]) for a, b in zip(cuts[:-1], cuts[1:], strict=True)]


def _kinks(line, shortest: float) -> np.ndarray:
    """The inner vertices (k, 2) where `line` turns by more than `KINK_TURN_RAD`."""
    import shapely

    coords = shapely.get_coordinates(line)
    kinks = _kink_indices(coords)
    length = np.hypot(*np.diff(coords, axis=0).T)
    kept = (length[kinks] >= shortest) & (length[kinks + 1] >= shortest)
    return coords[1:-1][kinks[kept]]


def _kink_indices(coords: np.ndarray) -> np.ndarray:
    """Indices into `coords[1:-1]` of the inner vertices that turn by more than the kink angle."""
    if len(coords) < 3:
        return np.empty(0, dtype=np.int64)
    step = np.diff(coords, axis=0)
    heading = np.arctan2(step[:, 1], step[:, 0])
    turn = np.abs(np.mod(np.diff(heading) + np.pi, 2.0 * np.pi) - np.pi)
    return np.flatnonzero(turn > KINK_TURN_RAD)


def _resample_line(line, nodes, tree, tol, step, size_at, cover) -> tuple:
    """One line cut at its fixed nodes, each piece resampled; returns the short piece count."""
    from shapely.geometry import LineString
    from shapely.ops import substring

    stops = _stops(line, nodes, tree, tol)
    ring = line.is_closed and len(stops) == 2
    distances: list[float] = [stops[0][0]]
    coords: list = [stops[0][1]]
    short = 0
    for (start, _), (end, end_xy) in zip(stops[:-1], stops[1:], strict=True):
        inner, positions, piece_short = positions_at_local_size(
            substring(line, start, end), step, size_at, ring=ring
        )
        distances.extend(start + positions)
        coords.extend(inner)
        distances.append(end)
        coords.append(end_xy)
        short += piece_short
    xy = _keep_inside(line, np.asarray(distances), np.vstack(coords), cover, tol)
    return LineString(xy), short


def _keep_inside(line, distances: np.ndarray, xy: np.ndarray, cover, tol: float) -> np.ndarray:
    """Add original vertices to every chord of the new line that leaves `cover`."""
    import shapely

    original = shapely.get_coordinates(line)
    along = np.concatenate(([0.0], np.cumsum(np.hypot(*np.diff(original, axis=0).T))))
    while True:
        chords = shapely.linestrings(np.stack([xy[:-1], xy[1:]], axis=1))
        outside = np.flatnonzero(~shapely.covers(cover, chords))
        picks: list[tuple[int, int]] = []
        for index in outside:
            low = np.searchsorted(along, distances[index] + tol, side="left")
            high = np.searchsorted(along, distances[index + 1] - tol, side="right")
            if high <= low:
                continue
            offsets = shapely.distance(chords[index], shapely.points(original[low:high]))
            picks.append((index + 1, low + int(np.argmax(offsets))))
        if not picks:
            return xy
        at = [position for position, _ in picks]
        vertex = [vertex for _, vertex in picks]
        distances = np.insert(distances, at, along[vertex])
        xy = np.insert(xy, at, original[vertex], axis=0)


def _stops(line, nodes: np.ndarray, tree, tol: float) -> list[tuple[float, np.ndarray]]:
    """Fixed nodes on `line` as (distance along, xy), both ends included, in line order."""
    import shapely

    length = line.length
    first = np.asarray(line.coords[0], dtype=float)
    last = np.asarray(line.coords[-1], dtype=float)
    if length <= tol:
        return [(0.0, first), (length, last)]
    entries = [(0.0, first, False), (length, last, False)]
    for index in tree.query(line, predicate="dwithin", distance=tol):
        xy = nodes[index]
        entries.append((float(line.project(shapely.Point(xy))), xy, True))
    entries.sort(key=lambda entry: entry[0])
    clusters: list[list] = []
    for entry in entries:
        if clusters and entry[0] - clusters[-1][-1][0] <= tol:
            clusters[-1].append(entry)
        else:
            clusters.append([entry])
    stops = []
    for cluster in clusters:
        distance = cluster[0][0]
        if distance <= tol:
            distance = 0.0
        elif cluster[-1][0] >= length - tol:
            distance = length
        xy = next((entry[1] for entry in cluster if entry[2]), cluster[0][1])
        stops.append((distance, xy))
    if line.is_closed:
        stops[-1] = (length, stops[0][1])
    return stops


def positions_at_local_size(
    piece, step: float, size_at: Callable[[np.ndarray], np.ndarray], *, ring: bool
) -> tuple[list, np.ndarray, int]:
    """New vertices strictly inside `piece`, their distances along it, and the short flag."""
    import shapely

    length = piece.length
    count = max(2, math.ceil(length / step) + 1)
    along = np.linspace(0.0, length, count)
    xy = shapely.get_coordinates(shapely.line_interpolate_point(piece, along))
    inverse = 1.0 / size_at(xy)
    cumulative = np.concatenate(
        ([0.0], np.cumsum(0.5 * (inverse[1:] + inverse[:-1]) * np.diff(along)))
    )
    total = float(cumulative[-1])
    segments = max(1, round(total))
    if segments > 1 and total / segments < MIN_SEGMENT_SHARE:
        segments -= 1
    if ring:
        segments = max(segments, _RING_SEGMENTS)
    short = int(total / segments < MIN_SEGMENT_SHARE)
    if segments == 1:
        return [], np.empty(0), short
    targets = total * np.arange(1, segments) / segments
    positions = np.interp(targets, cumulative, along)
    points = shapely.get_coordinates(shapely.line_interpolate_point(piece, positions))
    return list(points), positions, short


# -- cleanup of the geometry -----------------------------------------------------------


def drop_small_holes(
    inputs: MeshInputs, size_at: Callable[[np.ndarray], np.ndarray], cleanup: Cleanup
) -> MeshInputs:
    """The inputs without the holes whose area is under the squared local size."""
    from shapely.geometry import Polygon

    dropped = 0

    def cleaned(polygon):
        nonlocal dropped
        if polygon is None or polygon.geom_type != "Polygon" or not polygon.interiors:
            return polygon
        kept = []
        for ring in polygon.interiors:
            hole = Polygon(ring)
            size = float(size_at(np.asarray(hole.representative_point().coords))[0])
            if hole.area < size * size:
                dropped += 1
            else:
                kept.append(ring)
        return polygon if len(kept) == len(polygon.interiors) else Polygon(polygon.exterior, kept)

    domain = cleaned(inputs.domain)
    lakes = tuple((lake_id, cleaned(polygon)) for lake_id, polygon in inputs.lakes)
    catchment = cleaned(inputs.catchment)
    if not dropped:
        return inputs
    cleanup.dropped_holes += dropped
    return replace(inputs, domain=domain, lakes=lakes, catchment=catchment)


def clean_lines(inputs: MeshInputs, options: MeshOptions, cleanup: Cleanup) -> MeshInputs:
    """The inputs with close vertices merged and loose line ends cut back and snapped.

    Only the domain and the families of `[mesh.families]` are cleaned. A vertex that two
    geometries share stays, so a wall laid on a shore stays on it. A river or contact end
    is cut back first when it ran along the line it is snapped onto. A barrier keeps its
    length, which its flow barrier carries.
    """
    families = options.families
    tol = cleanup.tolerance
    lakes_on = families.lakes == "face"
    catchment_on = families.watershed_boundary == "face" and inputs.catchment is not None
    river_lines = tuple(inputs.rivers) if families.rivers == "cell" else ()
    barrier_lines = _barrier_lines(inputs) if families.barriers == "face" else []
    contact_lines_ = (
        inputs.geology.lines if families.geology == "face" and inputs.geology is not None else ()
    )
    lake_polygons = _lake_polygons(inputs)
    polygons = [inputs.domain, *(lake_polygons if lakes_on else ())]
    if catchment_on:
        polygons.append(inputs.catchment)
    pinned = _shared_vertices([*polygons, *river_lines, *barrier_lines, *contact_lines_])

    domain = _merged_polygon(inputs.domain, tol, pinned, cleanup)
    lakes = lake_polygons
    if lakes_on:
        lakes = [_merged_polygon(lake, tol, pinned, cleanup) for lake in lake_polygons]
    catchment = inputs.catchment
    if catchment_on:
        catchment = _merged_polygon(catchment, tol, pinned, cleanup)
    rivers = [_merged_line(line, tol, pinned, cleanup) for line in river_lines]
    barriers = [_merged_line(line, tol, pinned, cleanup) for line in barrier_lines]
    contacts = [_merged_line(line, tol, pinned, cleanup) for line in contact_lines_]

    rings = polygon_rings(
        domain, *(lakes if lakes_on else ()), *([catchment] if catchment_on else [])
    )
    open_lines = _ends_cleaned(
        [*rivers, *barriers, *contacts],
        [True] * len(rivers) + [False] * len(barriers) + [True] * len(contacts),
        rings,
        tol,
        node_tolerance(domain),
        cleanup,
    )
    rivers = open_lines[: len(rivers)]
    barriers = open_lines[len(rivers) : len(rivers) + len(barriers)]
    contacts = open_lines[len(rivers) + len(barriers) :]

    changes: dict[str, object] = {}
    if domain is not inputs.domain:
        changes["domain"] = domain
    if _changed(lakes, lake_polygons):
        changes["lakes"] = tuple(zip((i for i, _ in inputs.lakes), lakes, strict=True))
    if catchment is not inputs.catchment:
        changes["catchment"] = catchment
    if rivers and _changed(rivers, inputs.rivers):
        changes["rivers"] = tuple(rivers)
    if barriers and _changed(barriers, barrier_lines):
        changes["barriers"] = tuple(zip((i for i, _ in inputs.barriers), barriers, strict=True))
    if contacts and inputs.geology is not None and _changed(contacts, inputs.geology.lines):
        changes["geology"] = replace(inputs.geology, lines=tuple(contacts))
    return replace(inputs, **changes) if changes else inputs


def _changed(new: Iterable, old: Iterable) -> bool:
    """Whether any geometry of `new` is another object than its source."""
    return any(a is not b for a, b in zip(new, old, strict=True))


def _shared_vertices(geometries: Iterable) -> frozenset[tuple[float, float]]:
    """The vertices that two or more of `geometries` have, at the same coordinates."""
    import shapely

    seen: set[tuple[float, float]] = set()
    shared: set[tuple[float, float]] = set()
    for geometry in geometries:
        own = {(float(x), float(y)) for x, y in shapely.get_coordinates(geometry)}
        shared |= own & seen
        seen |= own
    return frozenset(shared)


def _merged_coords(coords: np.ndarray, tol: float, pinned) -> np.ndarray:
    """`coords` without the vertices closer than `tol` to the last one kept."""
    last = len(coords) - 1
    fixed = [
        index in (0, last) or (float(x), float(y)) in pinned for index, (x, y) in enumerate(coords)
    ]
    keep = [0]
    for index in range(1, len(coords)):
        if fixed[index]:
            while (
                len(keep) > 1
                and not fixed[keep[-1]]
                and np.hypot(*(coords[index] - coords[keep[-1]])) < tol
            ):
                keep.pop()
            keep.append(index)
        elif np.hypot(*(coords[index] - coords[keep[-1]])) >= tol:
            keep.append(index)
    return coords[keep]


def _merged_line(line, tol: float, pinned, cleanup: Cleanup):
    """`line` with its close vertices merged, or `line` itself when none is."""
    from shapely.geometry import LineString

    coords = np.asarray(line.coords)[:, :2]
    merged = _merged_coords(coords, tol, pinned)
    if len(merged) == len(coords):
        return line
    cleanup.merged_vertices += len(coords) - len(merged)
    return LineString(merged)


def _merged_polygon(polygon, tol: float, pinned, cleanup: Cleanup):
    """`polygon` with the close vertices of its rings merged, or `polygon` when none is."""
    from shapely.geometry import Polygon

    if polygon.geom_type != "Polygon":
        return polygon
    rings = [np.asarray(polygon.exterior.coords)[:, :2]]
    rings += [np.asarray(ring.coords)[:, :2] for ring in polygon.interiors]
    merged = [_merged_coords(ring, tol, pinned) for ring in rings]
    merged = [new if len(new) >= 4 else old for old, new in zip(rings, merged, strict=True)]
    removed = sum(len(old) - len(new) for old, new in zip(rings, merged, strict=True))
    if not removed:
        return polygon
    candidate = Polygon(merged[0], merged[1:])
    if not candidate.is_valid:
        return polygon
    cleanup.merged_vertices += removed
    return candidate


def _ends_cleaned(
    lines: list, cuttable: list[bool], rings: list, tol: float, touch: float, cleanup: Cleanup
) -> list:
    """`lines` with each end near another line or ring snapped onto it."""
    import shapely
    from shapely.geometry import Point

    current = [*lines, *rings]
    if not lines:
        return lines
    tree = shapely.STRtree(current)
    for index in range(len(lines)):
        for head in (True, False):
            line = current[index]
            end = Point(line.coords[0] if head else line.coords[-1])
            near = [
                int(other)
                for other in tree.query(end, predicate="dwithin", distance=2.0 * tol)
                if other != index
            ]
            if not near:
                continue
            distances = shapely.distance(end, [current[other] for other in near])
            closest = int(np.argmin(distances))
            if distances[closest] <= touch or distances[closest] > tol:
                continue
            target = current[near[closest]]
            if cuttable[index]:
                line = _cut_stub(line, target, tol, touch, head=head, cleanup=cleanup)
            current[index] = _snapped(line, target, tol, head=head, cleanup=cleanup)
    return current[: len(lines)]


def _cut_stub(line, target, tol: float, touch: float, *, head: bool, cleanup: Cleanup):
    """`line` without its end stretch in the `tol` band of `target`, when that runs along it."""
    import shapely
    from shapely.geometry import LineString, Point
    from shapely.ops import substring

    end = Point(line.coords[0] if head else line.coords[-1])
    stretch = 0.0
    for part in shapely.get_parts(line.intersection(target.buffer(tol))):
        if isinstance(part, LineString) and part.distance(end) <= touch:
            stretch = part.length
    if stretch <= STUB_TOLERANCES * tol or stretch >= line.length - touch:
        return line
    cleanup.cut_ends += 1
    if head:
        return substring(line, stretch, line.length)
    return substring(line, 0.0, line.length - stretch)


def _snapped(line, target, tol: float, *, head: bool, cleanup: Cleanup):
    """`line` with one end moved onto `target`: its nearest vertex within `tol`, else its nearest point."""
    from shapely.geometry import LineString, Point

    coords = np.asarray(line.coords)[:, :2].copy()
    end = coords[0] if head else coords[-1]
    vertices = np.asarray(target.coords)[:, :2]
    gaps = np.hypot(*(vertices - end).T)
    if gaps.min() <= tol:
        new_end = vertices[int(np.argmin(gaps))]
    else:
        new_end = np.asarray(target.interpolate(target.project(Point(end))).coords)[0, :2]
    coords[0 if head else -1] = new_end
    neighbour = coords[1] if head else coords[-2]
    if len(coords) == 2 and np.array_equal(neighbour, new_end):
        return line
    if np.array_equal(neighbour, new_end):
        coords = coords[1:] if head else coords[:-1]
    cleanup.snapped_ends += 1
    return LineString(coords)


# -- smoothing of the catchment outline ----------------------------------------------------


def smooth_catchment(
    inputs: MeshInputs, options: MeshOptions, cleanup: Cleanup, pixel: float, outlet=None
) -> MeshInputs:
    """The inputs with the staircase of the catchment outline smoothed where the mesh follows it.

    A raster delineation gives a staircase of pixels, which cells would follow step by step.
    Each corner of a step is cut at half a pixel, then the line is simplified at half a
    pixel. A corner between two edges longer than two pixels belongs to the shape and stays.
    So does every vertex that a river end, a barrier end, a lake shore or the outlet touches.
    The mesh follows the catchment when `watershed_boundary` is `face` or when the domain is
    the catchment. A domain that is a buffer of it is smoothed on its own.
    """
    catchment = inputs.catchment
    if catchment is None:
        return inputs
    domain = inputs.domain
    lines = _followed_geometries(inputs, options, outlet)
    changes: dict[str, object] = {}
    if _same_outline(domain, catchment):
        smooth = _smoothed(catchment, pixel, lines, "catchment and domain", cleanup)
        if smooth is not catchment:
            changes = {"catchment": smooth, "domain": smooth}
    else:
        outlines = [("domain", "domain", domain, catchment)]
        if options.families.watershed_boundary == "face":
            outlines.insert(0, ("catchment", "catchment", catchment, domain))
        for key, name, polygon, other in outlines:
            smooth = _smoothed(polygon, pixel, [*lines, *_lines_of(other.boundary)], name, cleanup)
            if smooth is not polygon:
                changes[key] = smooth
    return replace(inputs, **changes) if changes else inputs


def smooth_polygon(polygon, pixel: float, touching: Sequence = ()):
    """`polygon` with the staircase of its rings smoothed, or None when that leaves it invalid."""
    import shapely
    from shapely.geometry import Polygon

    if polygon.geom_type != "Polygon" or polygon.is_empty:
        return polygon
    others = shapely.GeometryCollection(list(touching)) if touching else None
    if others is not None:
        shapely.prepare(others)
    rings = []
    changed = False
    for ring in polygon_rings(polygon):
        coords = np.asarray(ring.coords)[:, :2]
        smooth = _smoothed_ring(coords, pixel, others)
        changed = changed or smooth is not None
        rings.append(coords if smooth is None else smooth)
    if not changed:
        return polygon
    candidate = Polygon(rings[0], rings[1:])
    if candidate.is_empty or not candidate.is_valid:
        return None
    return candidate


def _smoothed(polygon, pixel: float, touching: Sequence, name: str, cleanup: Cleanup):
    """The smoothed `polygon`, counted in `cleanup`; `polygon` itself when nothing changes."""
    import shapely

    smooth = smooth_polygon(polygon, pixel, touching)
    if smooth is None:
        cleanup.unsmoothed.append(name)
        return polygon
    if smooth is not polygon:
        before, after = len(shapely.get_coordinates(polygon)), len(shapely.get_coordinates(smooth))
        cleanup.smoothed.append(
            f"geometry cleanup: the {name} outline was smoothed, each corner of its pixel steps "
            f"cut at {OUTLINE_CUT_SHARE * pixel:g} m and the line simplified at "
            f"{OUTLINE_SIMPLIFY_SHARE * pixel:g} m: {before} vertices became {after}, its area "
            f"moved by {100.0 * abs(smooth.area - polygon.area) / polygon.area:.2f} %"
        )
    return smooth


def _same_outline(domain, catchment) -> bool:
    """Whether the domain is the catchment: same rings, up to float noise."""
    import shapely

    return bool(shapely.equals_exact(domain, catchment, tolerance=_SAME_OUTLINE_TOL))


def _followed_geometries(inputs: MeshInputs, options: MeshOptions, outlet) -> list:
    """What may touch the catchment outline: the lines the mesh follows and the outlet."""
    families = options.families
    geometries: list = []
    if families.rivers == "cell":
        geometries.extend(inputs.rivers)
    if families.barriers == "face":
        geometries.extend(_barrier_lines(inputs))
    if families.geology == "face" and inputs.geology is not None:
        geometries.extend(inputs.geology.lines)
    if families.lakes == "face":
        geometries.extend(lake.boundary for lake in _lake_polygons(inputs))
    touching = [line for geometry in geometries for line in _lines_of(geometry)]
    if outlet is not None:
        touching.append(outlet)
    return touching


def _lines_of(geometry) -> list:
    """The line parts of `geometry`; the rings of a polygon, not its area."""
    import shapely
    from shapely.geometry import LineString

    if geometry.geom_type in ("Polygon", "MultiPolygon"):
        geometry = geometry.boundary
    return [
        part
        for part in shapely.get_parts(geometry)
        if isinstance(part, LineString) and not part.is_empty
    ]


def _smoothed_ring(coords: np.ndarray, pixel: float, touching) -> np.ndarray | None:
    """The closed ring `coords` smoothed, or None when it has no corner of a step."""
    points = coords[:-1]
    points = points[np.hypot(*(points - np.roll(points, 1, axis=0)).T) > 0.0]
    if len(points) < 4:
        return None
    tol = CLEANUP_PIXEL_SHARE * pixel
    points, pinned = _with_contacts(points, touching, tol)
    free = _step_corners(points, pixel) & ~pinned
    if not free.any():
        return None
    cut, anchors = _cut_corners(points, free, OUTLINE_CUT_SHARE * pixel)
    ring = _simplified(cut, anchors, OUTLINE_SIMPLIFY_SHARE * pixel)
    return ring if len(ring) >= 4 else None


def _with_contacts(points: np.ndarray, touching, tol: float) -> tuple[np.ndarray, np.ndarray]:
    """The ring `points` with a vertex where `touching` meets it, and the vertices to keep."""
    import shapely
    from shapely.geometry import LineString

    if touching is None:
        return points, np.zeros(len(points), dtype=bool)
    ring = LineString(np.vstack([points, points[:1]]))
    shapely.prepare(ring)
    vertices = np.unique(shapely.get_coordinates(touching), axis=0)
    near = vertices[shapely.dwithin(ring, shapely.points(vertices), tol)]
    if len(near):
        points = _with_projections(points, ring, near, tol)
    pinned = shapely.dwithin(touching, shapely.points(points), tol)
    return points, np.asarray(pinned, dtype=bool)


def _with_projections(points: np.ndarray, ring, near: np.ndarray, tol: float) -> np.ndarray:
    """`points` with the projection of each point of `near` that no vertex lies within `tol` of."""
    import shapely

    tree = shapely.STRtree(shapely.points(points))
    served = set(tree.query(shapely.points(near), predicate="dwithin", distance=tol)[0].tolist())
    kept: list[np.ndarray] = []
    for index in sorted(set(range(len(near))) - served):
        if not any(np.hypot(*(near[index] - other)) <= tol for other in kept):
            kept.append(near[index])
    if not kept:
        return points
    along = np.array([ring.project(shapely.Point(xy)) for xy in kept])
    along.sort()
    edge_ends = np.concatenate(([0.0], np.cumsum(np.hypot(*np.diff(ring.coords, axis=0).T))))
    positions = np.searchsorted(edge_ends, along, side="right")
    new = shapely.get_coordinates(shapely.line_interpolate_point(ring, along))
    return np.insert(points, positions, new, axis=0)


def _step_corners(points: np.ndarray, pixel: float) -> np.ndarray:
    """Vertices of the ring with an edge no longer than `STAIR_EDGE_SHARE` pixels."""
    before = np.hypot(*(points - np.roll(points, 1, axis=0)).T)
    after = np.hypot(*(np.roll(points, -1, axis=0) - points).T)
    return np.minimum(before, after) <= STAIR_EDGE_SHARE * pixel * (1.0 + 1.0e-9)


def _cut_corners(
    points: np.ndarray, free: np.ndarray, distance: float
) -> tuple[np.ndarray, np.ndarray]:
    """The ring with each `free` vertex cut into two, and the positions of the vertices not cut."""
    back = np.roll(points, 1, axis=0) - points
    ahead = np.roll(points, -1, axis=0) - points
    back_len = np.hypot(*back.T)
    ahead_len = np.hypot(*ahead.T)
    first = points + back * (np.minimum(distance, 0.5 * back_len) / back_len)[:, None]
    second = points + ahead * (np.minimum(distance, 0.5 * ahead_len) / ahead_len)[:, None]
    both = np.empty((2 * len(points), 2))
    both[0::2] = np.where(free[:, None], first, points)
    both[1::2] = np.where(free[:, None], second, points)
    keep = np.ones(2 * len(points), dtype=bool)
    keep[1::2] = free
    sizes = 1 + free.astype(int)
    starts = np.cumsum(sizes) - sizes
    return both[keep], starts[~free]


def _simplified(cut: np.ndarray, anchors: np.ndarray, tolerance: float) -> np.ndarray:
    """The closed ring of `cut` simplified between its `anchors`, which stay."""
    if len(anchors) == 0:
        return _simplified_line(np.vstack([cut, cut[:1]]), tolerance)
    rolled = np.vstack([np.roll(cut, -int(anchors[0]), axis=0), cut[int(anchors[0])][None]])
    stops = np.append(anchors - anchors[0], len(cut))
    stretches = [
        _simplified_line(rolled[start : stop + 1], tolerance)
        for start, stop in zip(stops[:-1], stops[1:], strict=True)
    ]
    return np.vstack([stretches[0], *(stretch[1:] for stretch in stretches[1:])])


def _simplified_line(line: np.ndarray, tolerance: float) -> np.ndarray:
    """`line` simplified at `tolerance` with its ends kept and no repeated vertex."""
    import shapely

    if len(line) > 2:
        line = shapely.get_coordinates(
            shapely.simplify(shapely.linestrings(line), tolerance, preserve_topology=True)
        )
    apart = np.hypot(*np.diff(line, axis=0).T) > 1.0e-9 * max(tolerance, 1.0)
    keep = np.concatenate(([True], apart))
    if not keep[-1] and len(line) > 2:
        keep[-2:] = (False, True)
    return line[keep]
