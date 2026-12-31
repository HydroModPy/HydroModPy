"""The lines of a mesh plan: families, cleanup, resampling at the local size, outline smoothing.

All lengths are in metres, in the CRS of the project. A line family carries its lines as
shapely LineStrings with the zone on each side for the face families. Resampling cuts a
line at its fixed nodes (ends, crossings, contacts with the outline, barrier corners) and
places new vertices between them so that each segment holds an equal share of the
integral of ds / h, the gradation rule of Persson (2006), with no segment shorter than
`shortest_segment` of the local size unless the whole edge between two fixed nodes is.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace

import numpy as np

from hydromodpy.errors import MeshError
from hydromodpy.grid import polygon_rings
from hydromodpy.mesh.inputs import (
    BARRIERS,
    FAMILY_NAMES,
    LUMPED,
    RIVERS,
    GeologyLines,
    LineFamily,
    MeshInputs,
    SizeField,
    sample,
)
from hydromodpy.mesh.numbers import LineNumbers, OutlineNumbers
from hydromodpy.mesh.options import MeshOptions

# %% constants
_NODE_TOL_REL = 1.0e-9
"""A fixed node lies on a line within this share of the domain extent."""

_SAME_VERTEX_REL = 1.0e-9
"""Two points of the smoothed outline closer than this share of the tolerance are one."""


# %% lakes, barriers and contacts
def node_tolerance(domain) -> float:
    """Distance [m] under which a fixed node lies on a line: 1e-9 of the domain extent.

    Parameters
    ----------
    domain : shapely.geometry.Polygon
        Area to mesh.

    Returns
    -------
    float
        Tolerance in m, at least 1e-9 m.
    """
    minx, miny, maxx, maxy = domain.bounds
    return max(_NODE_TOL_REL * max(maxx - minx, maxy - miny), 1.0e-9)


def lake_shapes(inputs: MeshInputs) -> list:
    """The outline of each lake of `inputs`, without its id.

    Parameters
    ----------
    inputs : MeshInputs
        Mesh inputs. Set in `mesh.plan.plan`.

    Returns
    -------
    list
        Polygon of each lake, in the order of `MeshInputs.lakes`.
    """
    return [polygon for _, polygon in inputs.lakes]


def barrier_shapes(inputs: MeshInputs) -> list:
    """The line of each barrier of `inputs`, cutoff walls included once prepared.

    Parameters
    ----------
    inputs : MeshInputs
        Mesh inputs. Set in `mesh.plan.plan`.

    Returns
    -------
    list
        LineString of each barrier.
    """
    return [line for _, line in inputs.barriers]


def contact_lines(
    zones: Iterable[tuple[str, object]],
    *,
    grid: float = 0.0,
    numbers: LineNumbers = LineNumbers(),
) -> GeologyLines:
    """The shared boundaries between polygons of different zone keys, as oriented lines.

    The outlines are rounded on a grid of `grid` m first, 0 for none.

    Parameters
    ----------
    zones : Iterable[tuple[str, object]]
        Pairs of zone key and polygon or multipolygon.
    grid : float, optional
        Grid on which the outlines are rounded, in m, 0 for none. From `LineNumbers.map_grid`.
    numbers : LineNumbers, optional
        Line cleanup numbers, from `[mesh.lines]`.

    Returns
    -------
    GeologyLines
        Contact lines with the zone on each side.

    Raises
    ------
    MeshError
        When a zone holds a geometry that is not a polygon.
    """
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
        return GeologyLines((), (), ())
    minx, miny, maxx, maxy = shapely.total_bounds(merged)
    extent = max(maxx - minx, maxy - miny)
    probe = max(numbers.contact_probe * extent, numbers.contact_probe_grids * grid)
    pairs = STRtree(merged).query(merged, predicate="dwithin", distance=grid)
    rows = []
    for first, second in sorted((int(a), int(b)) for a, b in pairs.T if a < b):
        shared = shapely.intersection(
            merged[first].boundary, merged[second].boundary, grid_size=grid or None
        )
        if shared.is_empty:
            continue
        for line in shapely.get_parts(shapely.line_merge(shared)):
            if not isinstance(line, LineString) or line.length <= 0.0:
                continue
            coords = np.asarray(line.coords, dtype=float)
            steps = np.diff(coords, axis=0)
            longest = int(np.argmax(np.hypot(steps[:, 0], steps[:, 1])))
            middle = coords[longest] + 0.5 * steps[longest]
            direction = steps[longest]
            normal = np.array([-direction[1], direction[0]]) / np.hypot(*direction)
            if not merged[first].contains(shapely.Point(middle + probe * normal)):
                line = LineString(line.coords[::-1])
            if line.is_closed:
                ring = [tuple(xy) for xy in line.coords[:-1]]
                start = ring.index(min(ring))
                line = LineString([*ring[start:], *ring[:start], ring[start]])
            rows.append((keys[first], keys[second], line))
    rows.sort(key=lambda row: (row[0], row[1], row[2].coords[0], row[2].coords[-1]))
    return GeologyLines(
        tuple(row[2] for row in rows), tuple(row[0] for row in rows), tuple(row[1] for row in rows)
    )


# %% zones of an analytical support
def band_zones(
    axis: str,
    breaks: Sequence[float],
    labels: Sequence[str],
    bounds: tuple[float, float, float, float],
    *,
    relative: bool,
) -> list[tuple[str, object]]:
    """The bands of an analytical support: slices of `bounds` cut at `breaks` along `axis`.

    Parameters
    ----------
    axis : str
        Axis the breaks cut, "x" or else y. From `model.supports.build_support`.
    breaks : Sequence[float]
        Positions of the cuts, in m, or as shares of the extent when `relative` is True. From
        `model.supports.build_support`.
    labels : Sequence[str]
        Zone key of each band, one more than the breaks, from low to high. From
        `model.supports.build_support`.
    bounds : tuple[float, float, float, float]
        Extent (xmin, ymin, xmax, ymax) of the support, in m. Set in `pipeline.mesh.contacts_of`.
    relative : bool
        Whether `breaks` are shares of the extent.

    Returns
    -------
    list[tuple[str, object]]
        Pairs of label and box.

    Raises
    ------
    MeshError
        When a break lies outside the extent.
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
    circle_segments: int = LineNumbers().circle_segments,
) -> list[tuple[str, object]]:
    """The concentric zones of an analytical support: a disc and annuli inside `bounds`.

    Parameters
    ----------
    radii : Sequence[float]
        Radius of each circle, in m, or as a share of the largest circle around the centre when
        `relative` is True. From `model.supports.build_support`.
    labels : Sequence[str]
        Zone key of the disc, of each annulus and of the outside, from the centre. From
        `model.supports.build_support`.
    bounds : tuple[float, float, float, float]
        Extent (xmin, ymin, xmax, ymax) of the support, in m. Set in `pipeline.mesh.contacts_of`.
    centre : tuple[float | None, float | None], optional
        Centre (x, y) in m, None in a coordinate to take the middle of the extent. From
        `model.supports.build_support`.
    relative : bool
        Whether `radii` are shares.
    circle_segments : int, optional
        Segments per quarter circle. From `LineNumbers.circle_segments`.

    Returns
    -------
    list[tuple[str, object]]
        Pairs of label and polygon.

    Raises
    ------
    MeshError
        When the centre lies outside the domain or a radius reaches its border.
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
    discs = [Point(x, y).buffer(radius, quad_segs=circle_segments) for radius in values]
    inner = [Polygon(), *discs]
    outer = [*discs, box(xmin, ymin, xmax, ymax)]
    return [
        (label, out.difference(inn)) for label, inn, out in zip(labels, inner, outer, strict=True)
    ]


# %% the families asked
def requested_families(
    options: MeshOptions, inputs: MeshInputs, domain, *, pixel: float
) -> tuple[tuple[LineFamily, ...], tuple[str, ...]]:
    """The line families `[mesh.families]` asks for, clipped to `domain`, and the notes.

    Parameters
    ----------
    options : MeshOptions
        Mesh options, from `[mesh]`.
    inputs : MeshInputs
        Mesh inputs, prepared by `mesh.plan.prepare_inputs`. Set in `mesh.plan.plan`.
    domain : shapely.geometry.Polygon
        Area to mesh. Set in `mesh.plan.plan`.
    pixel : float
        DEM pixel size in m, from `mesh.inputs.pixel_size`.

    Returns
    -------
    families : tuple[LineFamily, ...]
        Line families asked for by `[mesh.families]`.
    notes : tuple[str, ...]
        One note per family the engine ignores.
    """
    ignored = frozenset(FAMILY_NAMES) if options.engine in LUMPED else frozenset()
    wanted = options.families
    step = options.lines.direction_step
    notes: list[str] = []
    families: list[LineFamily] = []

    def take(name: str, value: str, lines, intent: str, closed: bool = False, zones=()):
        """Add one family when its option asks for its intent and it has lines.

        Parameters
        ----------
        name : str
            Name of the family.
        value : str
            Option of `[mesh.families]` for this family. From `MeshOptions.families`.
        lines : sequence of shapely.geometry.LineString
            Lines of the family. Set in `mesh.linework.requested_families`.
        intent : str
            What the lines shape, "cell" or "face".
        closed : bool, optional
            Whether the lines are closed rings.
        zones : sequence of tuple, optional
            Zones (left, right) of each line, empty without zones. Set in
            `mesh.linework.requested_families`.
        """
        if value == "none":
            return
        if name in ignored:
            notes.append(
                f"[mesh.families] {name} = '{value}' is skipped: the mesh engine "
                f"'{options.engine}' ignores the {name.replace('_', ' ')}."
            )
            return
        if value == intent and lines:
            left = tuple(zone[0] for zone in zones)
            right = tuple(zone[1] for zone in zones)
            families.append(LineFamily(name, intent, lines, left, right, closed))

    rivers: tuple = ()
    if wanted.rivers == "cell" and inputs.rivers:
        if follows_shores_by_pairs(options, inputs):
            rivers = _rivers_off_lakes(
                inputs.rivers,
                lake_shapes(inputs),
                domain,
                river_margin(options, pixel),
                options.lines,
            )
        else:
            rivers, _ = _clipped(inputs.rivers, domain, step)
    take(RIVERS, wanted.rivers, rivers, "cell")
    geology = inputs.geology
    if wanted.geology == "face" and geology is not None:
        lines, zones = _clipped(
            geology.lines, domain, step, zip(geology.zone_left, geology.zone_right, strict=True)
        )
    else:
        lines, zones = (), ()
    take("geology", wanted.geology, lines, "face", zones=zones)
    lakes = (
        _clipped(_rings(lake_shapes(inputs)), domain, step)[0]
        if wanted.lakes == "face" and inputs.lakes
        else ()
    )
    take("lakes", wanted.lakes, lakes, "face", closed=True)
    barriers = (
        _clipped(barrier_shapes(inputs), domain, step)[0]
        if wanted.barriers == "face" and inputs.barriers
        else ()
    )
    take(BARRIERS, wanted.barriers, barriers, "face")
    boundary = (
        _clipped(_rings((inputs.catchment,)), domain, step)[0]
        if wanted.watershed_boundary == "face" and inputs.catchment is not None
        else ()
    )
    take("watershed_boundary", wanted.watershed_boundary, boundary, "face", closed=True)
    return tuple(families), tuple(notes)


def river_margin(options: MeshOptions, pixel: float) -> float:
    """How far [m] a river of a generated Voronoi mesh stays off the lake outlines.

    With sizes by order, the largest one sets the margin.

    Parameters
    ----------
    options : MeshOptions
        Mesh options, from `[mesh]`.
    pixel : float
        DEM pixel size in m, from `mesh.inputs.pixel_size`.

    Returns
    -------
    float
        Margin in m.
    """
    rivers = options.rivers
    if rivers is not None and rivers.by_order is not None:
        size = max(rivers.by_order.values())
    else:
        size = rivers.cell_size if rivers is not None else None
    return options.lines.river_margin * max(size or pixel, pixel)


def follows_shores_by_pairs(options: MeshOptions, inputs: MeshInputs) -> bool:
    """Whether the engine lays mirror pairs on lake shores: a generated Voronoi mesh with lakes.

    Parameters
    ----------
    options : MeshOptions
        Mesh options, from `[mesh]`.
    inputs : MeshInputs
        Mesh inputs. Set in `mesh.plan.plan`.

    Returns
    -------
    bool
        True for a generated Voronoi mesh with lakes.
    """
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
    shores,
    *,
    margin: float,
    numbers: LineNumbers = LineNumbers(),
) -> tuple[tuple[LineFamily, ...], tuple[str, ...]]:
    """The families with the lake rings a generated Voronoi mesh can follow, and the notes.

    `shores` is the `FollowedShores` of the lakes at the local cell size.

    Parameters
    ----------
    families : tuple[LineFamily, ...]
        Line families, from `mesh.linework.requested_families`.
    inputs : MeshInputs
        Mesh inputs, prepared by `mesh.plan.prepare_inputs`. Set in `mesh.plan.plan`.
    domain : shapely.geometry.Polygon
        Area to mesh. Set in `mesh.plan.plan`.
    shores : mesh.sizing.FollowedShores
        Lake outlines at the local cell size, from `mesh.sizing.shore_rings`.
    margin : float
        Distance of the rivers from the lakes, in m, from `mesh.linework.river_margin`.
    numbers : LineNumbers, optional
        Line cleanup numbers, from `[mesh.lines]`.

    Returns
    -------
    families : tuple[LineFamily, ...]
        Families with the new lake rings and rivers.
    notes : tuple[str, ...]
        Notes of the shores, empty when no ring is left.
    """
    lines, _ = _clipped(_rings(shores.polygons), domain, numbers.direction_step)
    if not lines:
        return families, ()
    rivers: tuple = ()
    if inputs.rivers:
        rivers = _rivers_off_lakes(
            inputs.rivers, (*lake_shapes(inputs), *shores.polygons), domain, margin, numbers
        )
    out = []
    for family in families:
        if family.name == "lakes":
            out.append(replace(family, lines=lines))
        elif family.name == RIVERS and rivers:
            out.append(replace(family, lines=rivers))
        else:
            out.append(family)
    return tuple(out), shores.notes


def _rivers_off_lakes(
    lines: Iterable, lakes: Iterable, domain, margin: float, numbers: LineNumbers
) -> tuple:
    """The river parts outside the lakes, each cut back by `margin` m where it meets a lake.

    Parameters
    ----------
    lines : Iterable
        River lines. From `MeshInputs.rivers`.
    lakes : Iterable
        Lake polygons the rivers keep off. From `mesh.linework.lake_shapes` or set in
        `mesh.linework.with_shore_rings`.
    domain : shapely.geometry.Polygon
        Area to mesh. Set in `mesh.plan.plan`.
    margin : float
        Length cut from a river end at a lake, in m. From `mesh.linework.river_margin`.
    numbers : LineNumbers
        Line cleanup numbers, from `[mesh.lines]`.

    Returns
    -------
    tuple
        River parts.
    """
    import shapely
    from shapely.ops import substring

    union = shapely.union_all(list(lakes))
    parts, _ = _clipped(lines, domain.difference(union), numbers.direction_step)
    touch = numbers.lake_touch * max(margin, 1.0)
    kept = []
    for part in parts:
        length = part.length
        cut = min(margin, numbers.river_stub * length)
        head = cut if union.distance(shapely.Point(part.coords[0])) <= touch else 0.0
        tail = cut if union.distance(shapely.Point(part.coords[-1])) <= touch else 0.0
        if length - head - tail > 0.0:
            kept.append(substring(part, head, length - tail))
    return tuple(kept)


def _rings(polygons: Iterable) -> list:
    """List the rings of polygons in a fixed order.

    Parameters
    ----------
    polygons : Iterable
        Shapely polygons.

    Returns
    -------
    list
        Rings, normalized and sorted by their coordinates.
    """
    import shapely

    parts = shapely.get_parts(list(polygons))
    rings = polygon_rings(*(shapely.normalize(polygon) for polygon in parts))
    return sorted(rings, key=lambda ring: tuple(map(tuple, ring.coords)))


def _clipped(
    lines: Iterable, domain, step: float, tags: Iterable | None = None
) -> tuple[tuple, list]:
    """The parts of `lines` inside `domain`, in line order and direction, each with its tag.

    `step` is the share of the line followed to compare the direction of a part.

    Parameters
    ----------
    lines : Iterable
        Lines to clip.
    domain : shapely.geometry.Polygon or MultiPolygon
        Area to mesh, outside which the lines are cut. Set in `mesh.linework._rivers_off_lakes` or
        `mesh.plan.plan`.
    step : float
        Share of a line followed to compare the direction of a part. From
        `LineNumbers.direction_step`.
    tags : Iterable | None, optional
        One value per line, carried to its parts, None for none. Set in
        `mesh.linework.requested_families`.

    Returns
    -------
    parts : tuple
        Clipped LineStrings.
    tags : list
        Tag of each part, None without tags.
    """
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
            head = line.project(shapely.Point(part.coords[0]))
            ahead = line.project(part.interpolate(min(0.5 * part.length, step * line.length)))
            advance = ahead - head
            if line.is_closed:
                advance %= line.length
                backwards = advance > 0.5 * line.length
            else:
                backwards = advance < 0.0
            if backwards:
                part = LineString(part.coords[::-1])
            pieces.append((head, part))
        for _, part in sorted(pieces, key=lambda piece: piece[0]):
            parts_out.append(part)
            tags_out.append(tag_list[index] if tag_list is not None else None)
    return tuple(parts_out), tags_out


# %% barriers that run on a ring
@dataclass(frozen=True)
class _Stretch:
    """A part of a barrier line on ring `ring` from `start` to `end`.

    Parameters
    ----------
    ring : int
        Index of the lake ring.
    start : np.ndarray
        Start point (x, y), in m.
    end : np.ndarray
        End point (x, y), in m.
    middle : np.ndarray
        Middle point of the stretch, in m.
    """

    ring: int
    start: np.ndarray
    end: np.ndarray
    middle: np.ndarray


@dataclass(frozen=True)
class BarrierSplit:
    """The families with each barrier line cut off the rings, and how to weld it back.

    Parameters
    ----------
    families : tuple[LineFamily, ...]
        Line families with the barrier lines cut off the rings.
    fixed_points : np.ndarray
        Ends (k, 2) of the stretches, in m.
    layout : tuple[tuple, ...], optional
        Ordered pieces and stretches of each barrier line.
    barrier : LineFamily | None, optional
        Barrier family before the cut, None when nothing was cut.
    tolerance : float, optional
        Distance within which a barrier lies on a ring, in m.
    """

    families: tuple[LineFamily, ...]
    fixed_points: np.ndarray
    layout: tuple[tuple, ...] = ()
    barrier: LineFamily | None = None
    tolerance: float = 0.0

    def welded(self, resampled: Sequence[LineFamily]) -> tuple[LineFamily, ...]:
        """The resampled families with each barrier line made whole again.

        Each barrier line is rebuilt from its layout in order: a plain piece keeps its
        resampled vertices, a stretch that ran on a ring takes the vertices of the
        resampled ring between its two ends, on the side that passes near the stretch
        middle, so the welded barrier follows the resampled ring exactly.

        Parameters
        ----------
        resampled : Sequence[LineFamily]
            Families after resampling, from `mesh.linework.resample_families`.

        Returns
        -------
        tuple[LineFamily, ...]
            Families with whole barrier lines.
        """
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
                else:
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
    """Cut each barrier line where it runs on a ring of the lake family.

    A barrier laid on a shore must share its nodes with the ring, so each barrier line is
    cut at the ends of the stretches that lie on a ring within `tolerance` (m). The parts
    between two such stretches become plain line pieces; the stretches themselves are
    kept as `_Stretch` and are rebuilt from the resampled ring by `welded`. A dangling
    wing at a line end shorter than `shortest` is dropped, so it does not force a cell
    finer than the finest size. The layout remembers the ordered pieces of each barrier
    line, so `welded` can put the line back whole after resampling.

    Parameters
    ----------
    families : Sequence[LineFamily]
        Line families of the plan. Set in `mesh.plan._sizing`.
    tolerance : float
        Distance within which a barrier lies on a ring, in m, from `mesh.linework.node_tolerance`.
    shortest : Callable[[np.ndarray], np.ndarray] | None, optional
        Length in m, at points (n, 2), under which a dangling wing is dropped, None to keep all.

    Returns
    -------
    BarrierSplit
        Split families with what welds them back.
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
        if shortest is not None:
            if len(parts) > 1 and isinstance(parts[-1], int) and isinstance(parts[-2], _Stretch):
                wing = pieces[parts[-1]]
                if wing.length < shortest(np.asarray(wing.coords[:1]))[0]:
                    parts.pop()
            if len(parts) > 1 and isinstance(parts[0], int) and isinstance(parts[1], _Stretch):
                wing = pieces[parts[0]]
                if wing.length < shortest(np.asarray(wing.coords[-1:]))[0]:
                    parts.pop(0)
        layout.append(tuple(parts))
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


def _runs(coords: np.ndarray, rings: Sequence, tolerance: float) -> list[tuple[int, np.ndarray]]:
    """Cut a line into runs of segments on one ring, as (ring index, points); -1 is off all rings.

    Parameters
    ----------
    coords : np.ndarray
        Vertices (n, 2) of a barrier line, in m. Set in `mesh.linework.split_barriers`.
    rings : Sequence
        Lake rings. Set in `mesh.linework.split_barriers`.
    tolerance : float
        Distance within which a segment lies on a ring, in m. From `mesh.linework.node_tolerance`.

    Returns
    -------
    list[tuple[int, np.ndarray]]
        Runs as (ring index, points), -1 off all rings.
    """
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
    """The vertices of `ring` from the start to the end of `stretch`, by the side of its middle.

    Parameters
    ----------
    ring : shapely LineString
        Resampled lake ring.
    stretch : _Stretch
        Stretch of a barrier on this ring, from `mesh.linework.split_barriers`.
    tolerance : float
        Largest distance of a stretch end from a ring vertex, in m.

    Returns
    -------
    np.ndarray
        Ring vertices (k, 2) from the start to the end of the stretch.
    """
    import shapely
    from shapely.geometry import LineString

    coords = shapely.get_coordinates(ring)
    closed = ring.is_closed
    vertices = coords[:-1] if closed else coords
    first = _nearest_vertex(vertices, stretch.start, tolerance)
    last = _nearest_vertex(vertices, stretch.end, tolerance)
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


def _nearest_vertex(vertices: np.ndarray, point: np.ndarray, tolerance: float) -> int:
    """Find the ring vertex nearest to a stretch end.

    Parameters
    ----------
    vertices : np.ndarray
        Ring vertices (n, 2), in m. Set in `mesh.linework._ring_run`.
    point : np.ndarray
        Stretch end (x, y), in m. From `_Stretch.end` or `_Stretch.start`.
    tolerance : float
        Largest distance accepted, in m.

    Returns
    -------
    int
        Index of the vertex.

    Raises
    ------
    MeshError
        When the nearest vertex is farther than `tolerance`.
    """
    gap = np.hypot(*(vertices - point).T)
    index = int(np.argmin(gap))
    if gap[index] > tolerance:
        raise MeshError(
            f"the barrier stretch end ({point[0]:.3f}, {point[1]:.3f}) is {gap[index]:.3e} m "
            "from the nearest vertex of the resampled lake ring, rebuild the plan",
            code="E303",
        )
    return index


# %% resampling on the size field
@dataclass(frozen=True)
class Resampled:
    """The resampled families, and how many fixed edges stayed shorter than the share.

    Parameters
    ----------
    families : tuple[LineFamily, ...]
        Resampled line families.
    short_fixed_edges : int
        Number of edges between fixed nodes shorter than the shortest segment, kept whole.
    """

    families: tuple[LineFamily, ...]
    short_fixed_edges: int


def resample_families(
    families: Sequence[LineFamily],
    *,
    domain,
    size_field: SizeField,
    fixed_points: np.ndarray | None = None,
    numbers: LineNumbers = LineNumbers(),
) -> Resampled:
    """Resample every line of `families` on `size_field`; names, zones and orientation kept.

    The fixed nodes are the line ends, the crossings between any two lines, the contacts
    with the domain outline and the corners of a barrier line, so a barrier keeps its
    exact course. `fixed_points` (k, 2) are fixed nodes besides those. Between two fixed
    nodes a line is cut into segments of equal share of the integral of ds / h, none
    shorter than `shortest_segment` of the local size, except a whole edge between two
    fixed nodes that is shorter: it is kept whole and counted.

    Parameters
    ----------
    families : Sequence[LineFamily]
        Line families to resample.
    domain : shapely.geometry.Polygon
        Area to mesh, whose outline fixes nodes. From `MeshPlan.domain` or set in `mesh.plan.plan`.
    size_field : SizeField
        Target cell size on the DEM grid.
    fixed_points : np.ndarray | None, optional
        Other fixed nodes (k, 2) in m, None for none. From `BarrierSplit.fixed_points` or set in
        `mesh.triangle.embedded_lines`.
    numbers : LineNumbers, optional
        Line cleanup numbers, from `[mesh.lines]`.

    Returns
    -------
    Resampled
        Resampled families with the count of short edges.
    """
    import shapely
    from shapely.strtree import STRtree

    lines = [line for family in families for line in family.lines]
    if not lines:
        return Resampled(families=tuple(families), short_fixed_edges=0)
    tol = node_tolerance(domain)
    finest = float(size_field.values.min())
    extra = (
        [np.asarray(fixed_points, dtype=float).reshape(-1, 2)] if fixed_points is not None else []
    )
    extra += [
        _kinks(line, numbers.corner_segment * finest, numbers.corner_angle)
        for family in families
        if family.name == BARRIERS
        for line in family.lines
    ]
    nodes = np.unique(np.vstack([_fixed_nodes(lines, domain), *extra]), axis=0)
    tree = STRtree(shapely.points(nodes))
    cover = domain.buffer(tol)
    shapely.prepare(cover)
    step = finest / numbers.samples_per_cell

    def size_at(xy: np.ndarray) -> np.ndarray:
        """Sample the size field at points.

        Parameters
        ----------
        xy : np.ndarray
            Points (n, 2) of x and y in m.

        Returns
        -------
        np.ndarray
            Size at each point, in m.
        """
        return sample(size_field, xy)

    short = 0
    resampled: list[LineFamily] = []
    for family in families:
        new_lines = []
        for line in family.lines:
            new_line, line_short = _resample_line(
                line, nodes, tree, tol, step, size_at, cover, numbers
            )
            new_lines.append(new_line)
            short += line_short
        resampled.append(replace(family, lines=tuple(new_lines)))
    return Resampled(families=tuple(resampled), short_fixed_edges=short)


def _fixed_nodes(lines: list, domain) -> np.ndarray:
    """Coordinates (k, 2) of the ends of the noded union of the lines and the outline.

    Parameters
    ----------
    lines : list
        Lines of all families. Set in `mesh.linework.resample_families`.
    domain : shapely.geometry.Polygon
        Area to mesh. From `MeshPlan.domain` or set in `mesh.plan.plan`.

    Returns
    -------
    np.ndarray
        Coordinates (k, 2).
    """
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


def _kinks(line, shortest: float, corner_angle: float) -> np.ndarray:
    """Find the inner corners of a line between long enough segments.

    A kept vertex turns by more than `corner_angle` and both adjacent segments are at least
    `shortest` long.

    Parameters
    ----------
    line : shapely.geometry.LineString
        Line to read. Set in `mesh.linework.resample_families`.
    shortest : float
        Least length of the two segments, in m. Set in `mesh.linework.resample_families`.
    corner_angle : float
        Least turn of a corner, in degrees. From `LineNumbers.corner_angle`.

    Returns
    -------
    np.ndarray
        Vertices (k, 2).
    """
    import shapely

    coords = shapely.get_coordinates(line)
    kinks = _kink_indices(coords, corner_angle)
    length = np.hypot(*np.diff(coords, axis=0).T)
    kept = (length[kinks] >= shortest) & (length[kinks + 1] >= shortest)
    return coords[1:-1][kinks[kept]]


def kink_pieces(line, corner_angle: float = LineNumbers().corner_angle) -> list:
    """`line` cut at the vertices where it turns by more than `corner_angle` degrees.

    Parameters
    ----------
    line : shapely.geometry.LineString
        Line to cut. Set in `mesh.sizing.barrier_corner_terms` or `mesh.triangle.embedded_lines`.
    corner_angle : float, optional
        Turn above which the line is cut, in degrees. From `LineNumbers.corner_angle`.

    Returns
    -------
    list
        LineStrings.
    """
    import shapely
    from shapely.geometry import LineString

    coords = shapely.get_coordinates(line)
    cuts = [0, *(_kink_indices(coords, corner_angle) + 1).tolist(), len(coords) - 1]
    return [LineString(coords[a : b + 1]) for a, b in zip(cuts[:-1], cuts[1:], strict=True)]


def _kink_indices(coords: np.ndarray, corner_angle: float) -> np.ndarray:
    """Find the inner vertices where a line turns sharply.

    Parameters
    ----------
    coords : np.ndarray
        Vertices (n, 2) of the line. Set in `mesh.linework._kinks` or `mesh.linework.kink_pieces`.
    corner_angle : float
        Turn above which a vertex is a corner, in degrees. From `LineNumbers.corner_angle`.

    Returns
    -------
    np.ndarray
        Indices among the inner vertices, 0 for the second vertex.
    """
    if len(coords) < 3:
        return np.empty(0, dtype=np.int64)
    step = np.diff(coords, axis=0)
    heading = np.arctan2(step[:, 1], step[:, 0])
    turn = np.abs(np.mod(np.diff(heading) + np.pi, 2.0 * np.pi) - np.pi)
    return np.flatnonzero(turn > math.radians(corner_angle))


def _resample_line(line, nodes, tree, tol, step, size_at, cover, numbers: LineNumbers) -> tuple:
    """One line cut at its fixed nodes, each piece resampled; returns the short piece count.

    Parameters
    ----------
    line : shapely.geometry.LineString
        Line to resample. Set in `mesh.linework.resample_families`.
    nodes : numpy.ndarray
        Fixed nodes (k, 2), in m. Set in `mesh.linework.resample_families`.
    tree : shapely.STRtree
        Index of the fixed nodes. Set in `mesh.linework.resample_families`.
    tol : float
        Distance within which a node lies on the line, in m. From `mesh.linework.node_tolerance`.
    step : float
        Spacing of the size samples along the line, in m. Set in `mesh.linework.resample_families`.
    size_at : callable
        Target size in m at points (n, 2).
    cover : shapely geometry
        Domain buffered by `tol`, which the chords must stay in. Set in
        `mesh.linework.resample_families`.
    numbers : LineNumbers
        Line cleanup numbers, from `[mesh.lines]`.

    Returns
    -------
    tuple
        Resampled LineString and number of pieces shorter than the shortest segment.
    """
    from shapely.geometry import LineString
    from shapely.ops import substring

    stops = _stops(line, nodes, tree, tol)
    ring = line.is_closed and len(stops) == 2
    distances: list[float] = [stops[0][0]]
    coords: list = [stops[0][1]]
    short = 0
    for (start, _), (end, end_xy) in zip(stops[:-1], stops[1:], strict=True):
        inner, positions, piece_short = positions_at_local_size(
            substring(line, start, end), step, size_at, ring=ring, numbers=numbers
        )
        distances.extend(start + positions)
        coords.extend(inner)
        distances.append(end)
        coords.append(end_xy)
        short += piece_short
    xy = _keep_inside(line, np.asarray(distances), np.vstack(coords), cover, tol)
    return LineString(xy), short


def _keep_inside(line, distances: np.ndarray, xy: np.ndarray, cover, tol: float) -> np.ndarray:
    """Put back the original vertices a resampled chord needs to stay inside `cover`.

    A straight chord can cut across a concave bend of the outline (a curved shore), so
    the original vertex farthest from the chord is re-inserted at its arc position. Each
    pass re-inserts at least one original vertex and there are only `len(original)` of
    them, which bounds the loop.

    Parameters
    ----------
    line : shapely.geometry.LineString
        Original line. Set in `mesh.linework.resample_families`.
    distances : np.ndarray
        Distance of each new vertex along the line, in m. Set in `mesh.linework._resample_line`.
    xy : np.ndarray
        New vertices (n, 2), in m. Set in `mesh.linework._resample_line`.
    cover : shapely geometry
        Area the chords must stay in. Set in `mesh.linework.resample_families`.
    tol : float
        Distance along the line under which two positions are one, in m. From
        `mesh.linework.node_tolerance`.

    Returns
    -------
    np.ndarray
        New vertices with the restored original ones.
    """
    import shapely

    original = shapely.get_coordinates(line)
    along = np.concatenate(([0.0], np.cumsum(np.hypot(*np.diff(original, axis=0).T))))
    for _ in range(len(original) + 1):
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
    return xy


def _stops(line, nodes: np.ndarray, tree, tol: float) -> list[tuple[float, np.ndarray]]:
    """Fixed nodes on `line` as (distance along, xy), both ends included, in line order.

    Parameters
    ----------
    line : shapely.geometry.LineString
        Line to cut. Set in `mesh.linework.resample_families`.
    nodes : np.ndarray
        Fixed nodes (k, 2), in m. Set in `mesh.linework.resample_families`.
    tree : shapely.STRtree
        Index of the fixed nodes. Set in `mesh.linework.resample_families`.
    tol : float
        Distance within which a node lies on the line, in m. From `mesh.linework.node_tolerance`.

    Returns
    -------
    list[tuple[float, np.ndarray]]
        Pairs of distance along the line and point.
    """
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
    piece,
    step: float,
    size_at: Callable[[np.ndarray], np.ndarray],
    *,
    ring: bool,
    numbers: LineNumbers = LineNumbers(),
) -> tuple[list, np.ndarray, int]:
    """New vertices strictly inside `piece`, their distances along it, and the short flag.

    Parameters
    ----------
    piece : shapely.geometry.LineString
        Part of a line between two fixed nodes. From `mesh.voronoi_constraints._ring_piece` or set
        in `mesh.linework._resample_line`.
    step : float
        Spacing of the size samples, in m. Set in `mesh.linework.resample_families` or
        `mesh.voronoi_constraints.place_constraints`.
    size_at : Callable[[np.ndarray], np.ndarray]
        Target size in m at points (n, 2).
    ring : bool
        Whether the piece is a closed line, which keeps at least `ring_segments` segments. Set in
        `mesh.linework._resample_line` or `mesh.voronoi_constraints._ring_seeds`.
    numbers : LineNumbers, optional
        Line cleanup numbers, from `[mesh.lines]`.

    Returns
    -------
    points : list
        New vertices.
    positions : np.ndarray
        Their distances along the piece, in m.
    short : int
        1 when a segment is shorter than the shortest share of the local size, else 0.
    """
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
    if segments > 1 and total / segments < numbers.shortest_segment:
        segments -= 1
    if ring:
        segments = max(segments, numbers.ring_segments)
    short = int(total / segments < numbers.shortest_segment)
    if segments == 1:
        return [], np.empty(0), short
    targets = total * np.arange(1, segments) / segments
    positions = np.interp(targets, cumulative, along)
    points = shapely.get_coordinates(shapely.line_interpolate_point(piece, positions))
    return list(points), positions, short


# %% cleaning the lines
def drop_small_holes(inputs: MeshInputs, size_at: Callable[[np.ndarray], np.ndarray]) -> MeshInputs:
    """The inputs without the holes whose area is under the squared local size.

    Parameters
    ----------
    inputs : MeshInputs
        Mesh inputs. Set in `mesh.plan.plan`.
    size_at : Callable[[np.ndarray], np.ndarray]
        Target size in m at points (n, 2).

    Returns
    -------
    MeshInputs
        Inputs without the small holes, the same object when none is dropped.
    """
    from shapely.geometry import Polygon

    def cleaned(polygon):
        """Drop the small holes of one polygon.

        Parameters
        ----------
        polygon : shapely geometry or None
            Polygon to clean.

        Returns
        -------
        shapely geometry or None
            Polygon without the small holes.
        """
        if polygon is None or polygon.geom_type != "Polygon" or not polygon.interiors:
            return polygon
        kept = []
        for ring in polygon.interiors:
            hole = Polygon(ring)
            size = float(size_at(np.asarray(hole.representative_point().coords))[0])
            if hole.area >= size * size:
                kept.append(ring)
        return polygon if len(kept) == len(polygon.interiors) else Polygon(polygon.exterior, kept)

    domain = cleaned(inputs.domain)
    lakes = tuple((lake_id, cleaned(polygon)) for lake_id, polygon in inputs.lakes)
    catchment = cleaned(inputs.catchment)
    if (
        domain is inputs.domain
        and all(a is b for a, (_, b) in zip(inputs.lakes, lakes, strict=True))
        and catchment is inputs.catchment
    ):
        return inputs
    return replace(inputs, domain=domain, lakes=lakes, catchment=catchment)


def clean_lines(inputs: MeshInputs, options: MeshOptions, tol: float) -> MeshInputs:
    """The inputs with their lines cleaned at the tolerance `tol` (m), in two steps.

    Vertices closer than `tol` merge on every geometry, except the line ends and the
    vertices shared with another geometry, which stay so lines that meet keep meeting.
    Then each loose end lying within `tol` of another line or ring is treated: a cuttable
    line (river, contact) that runs along the other line has its stub cut back, and the end
    is snapped onto the other line, so the noded union gets one shared vertex instead of a
    gap or a sliver between the two.

    Parameters
    ----------
    inputs : MeshInputs
        Mesh inputs. Set in `mesh.plan.plan`.
    options : MeshOptions
        Mesh options, from `[mesh]`.
    tol : float
        Cleanup tolerance in m, `cleanup` of `[mesh.lines]` times the DEM pixel size. Set in
        `mesh.plan.plan`.

    Returns
    -------
    MeshInputs
        Inputs with cleaned geometries, the same object when nothing changes.
    """
    families = options.families
    lakes_on = families.lakes == "face"
    catchment_on = families.watershed_boundary == "face" and inputs.catchment is not None
    river_lines = tuple(inputs.rivers) if families.rivers == "cell" else ()
    barrier_lines = barrier_shapes(inputs) if families.barriers == "face" else []
    contact_lines_ = (
        inputs.geology.lines if families.geology == "face" and inputs.geology is not None else ()
    )
    lake_polygons = lake_shapes(inputs)
    polygons = [inputs.domain, *(lake_polygons if lakes_on else ())]
    if catchment_on:
        polygons.append(inputs.catchment)
    pinned = _shared_vertices([*polygons, *river_lines, *barrier_lines, *contact_lines_])

    domain = _merged(inputs.domain, tol, pinned)
    lakes = [_merged(lake, tol, pinned) for lake in lake_polygons] if lakes_on else lake_polygons
    catchment = _merged(inputs.catchment, tol, pinned) if catchment_on else inputs.catchment
    rivers = [_merged(line, tol, pinned) for line in river_lines]
    barriers = [_merged(line, tol, pinned) for line in barrier_lines]
    contacts = [_merged(line, tol, pinned) for line in contact_lines_]

    rings = polygon_rings(
        domain, *(lakes if lakes_on else ()), *([catchment] if catchment_on else [])
    )
    open_lines = _ends_cleaned(
        [*rivers, *barriers, *contacts],
        [True] * len(rivers) + [False] * len(barriers) + [True] * len(contacts),
        rings,
        tol,
        node_tolerance(domain),
        options.lines.stub_length,
    )
    rivers = open_lines[: len(rivers)]
    barriers = open_lines[len(rivers) : len(rivers) + len(barriers)]
    contacts = open_lines[len(rivers) + len(barriers) :]

    def changed(new, old):
        """Tell whether cleaning replaced any geometry.

        Parameters
        ----------
        new : sequence
            Cleaned geometries. Set in `mesh.linework.clean_lines`.
        old : sequence
            Geometries before cleaning.

        Returns
        -------
        bool
            True when one object differs.
        """
        return any(a is not b for a, b in zip(new, old, strict=True))

    changes: dict[str, object] = {}
    if domain is not inputs.domain:
        changes["domain"] = domain
    if changed(lakes, lake_polygons):
        changes["lakes"] = tuple(zip((i for i, _ in inputs.lakes), lakes, strict=True))
    if catchment is not inputs.catchment:
        changes["catchment"] = catchment
    if rivers and changed(rivers, inputs.rivers):
        changes["rivers"] = tuple(rivers)
    if barriers and changed(barriers, barrier_lines):
        changes["barriers"] = tuple(zip((i for i, _ in inputs.barriers), barriers, strict=True))
    if contacts and inputs.geology is not None and changed(contacts, inputs.geology.lines):
        changes["geology"] = replace(inputs.geology, lines=tuple(contacts))
    return replace(inputs, **changes) if changes else inputs


def _shared_vertices(geometries: Iterable) -> frozenset[tuple[float, float]]:
    """Find the vertices that two geometries or more share.

    Parameters
    ----------
    geometries : Iterable
        Shapely geometries. Set in `mesh.linework.clean_lines`.

    Returns
    -------
    frozenset[tuple[float, float]]
        Points (x, y).
    """
    import shapely

    seen: set[tuple[float, float]] = set()
    shared: set[tuple[float, float]] = set()
    for geometry in geometries:
        own = {(float(x), float(y)) for x, y in shapely.get_coordinates(geometry)}
        shared |= own & seen
        seen |= own
    return frozenset(shared)


def _merged(geometry, tol: float, pinned):
    """`geometry` with vertices closer than `tol` m merged; ends and `pinned` points stay.

    Parameters
    ----------
    geometry : shapely.geometry.Polygon or LineString
        Geometry to merge.
    tol : float
        Distance under which two vertices merge, in m. Set in `mesh.plan.plan`.
    pinned : set of tuple
        Points (x, y) that stay, from `mesh.linework._shared_vertices`.

    Returns
    -------
    shapely geometry
        Merged geometry, the same object when nothing changes.
    """
    from shapely.geometry import LineString, Polygon

    def drop_close(coords: np.ndarray) -> np.ndarray:
        """Drop the vertices closer than the tolerance to the last kept one.

        Parameters
        ----------
        coords : np.ndarray
            Vertices (n, 2), in m.

        Returns
        -------
        np.ndarray
            Kept vertices.
        """
        last = len(coords) - 1
        fixed = [
            i in (0, last) or (float(x), float(y)) in pinned for i, (x, y) in enumerate(coords)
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

    if geometry.geom_type == "Polygon":
        rings = [np.asarray(geometry.exterior.coords)[:, :2]]
        rings += [np.asarray(ring.coords)[:, :2] for ring in geometry.interiors]
        merged = [drop_close(ring) for ring in rings]
        merged = [new if len(new) >= 4 else old for old, new in zip(rings, merged, strict=True)]
        if not any(len(new) != len(old) for old, new in zip(rings, merged, strict=True)):
            return geometry
        candidate = Polygon(merged[0], merged[1:])
        return candidate if candidate.is_valid else geometry
    coords = np.asarray(geometry.coords)[:, :2]
    merged = drop_close(coords)
    if len(merged) == len(coords):
        return geometry
    return LineString(merged)


def _ends_cleaned(
    lines: list, cuttable: list[bool], rings: list, tol: float, touch: float, stub_length: float
) -> list:
    """`lines` with each loose end within `tol` m of a line or ring cut back and snapped on it.

    An end closer than `touch` m is already connected and stays. A stub is cut when it runs over
    more than `stub_length` times `tol`.

    Parameters
    ----------
    lines : list
        Open lines to clean. Set in `mesh.linework.clean_lines`.
    cuttable : list[bool]
        Whether the stub of each line may be cut. Set in `mesh.linework.clean_lines`.
    rings : list
        Rings a loose end may snap on. From `grid.polygon_rings`.
    tol : float
        Distance under which a loose end is snapped, in m. Set in `mesh.plan.plan`.
    touch : float
        Distance under which an end is already connected, in m. From `mesh.linework.node_tolerance`.
    stub_length : float
        Least length of a cut stub, as a multiple of `tol`, from `[mesh.lines]`.

    Returns
    -------
    list
        Lines in the same order.
    """
    import shapely
    from shapely.geometry import LineString, Point
    from shapely.ops import substring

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
                # A loose end running along the other line within the tolerance would
                # leave a sliver between the two: cut the stub back to where the line
                # leaves the buffer of the other line.
                stretch = 0.0
                for part in shapely.get_parts(line.intersection(target.buffer(tol))):
                    if isinstance(part, LineString) and part.distance(end) <= touch:
                        stretch = part.length
                if stub_length * tol < stretch < line.length - touch:
                    line = (
                        substring(line, stretch, line.length)
                        if head
                        else substring(line, 0.0, line.length - stretch)
                    )
            # Snap the end onto the other line: at its nearest vertex when one lies
            # within the tolerance, else at the projected point, so the noded union
            # gets one shared vertex.
            coords = np.asarray(line.coords)[:, :2].copy()
            end_xy = coords[0] if head else coords[-1]
            vertices = np.asarray(target.coords)[:, :2]
            gaps = np.hypot(*(vertices - end_xy).T)
            if gaps.min() <= tol:
                new_end = vertices[int(np.argmin(gaps))]
            else:
                new_end = np.asarray(target.interpolate(target.project(Point(end_xy))).coords)[
                    0, :2
                ]
            coords[0 if head else -1] = new_end
            neighbour = coords[1] if head else coords[-2]
            if len(coords) == 2 and np.array_equal(neighbour, new_end):
                current[index] = line
                continue
            if np.array_equal(neighbour, new_end):
                coords = coords[1:] if head else coords[:-1]
            current[index] = LineString(coords)
    return current[: len(lines)]


# %% smoothing the outline of the catchment
def smooth_catchment(
    inputs: MeshInputs, options: MeshOptions, pixel: float, outlet=None
) -> MeshInputs:
    """The inputs with the staircase of the catchment outline smoothed where the mesh follows it.

    Parameters
    ----------
    inputs : MeshInputs
        Mesh inputs, prepared by `mesh.plan.prepare_inputs`. Set in `mesh.plan.plan`.
    options : MeshOptions
        Mesh options, from `[mesh]`.
    pixel : float
        DEM pixel size in m, from `mesh.inputs.pixel_size`.
    outlet : shapely.geometry.Point, optional
        Declared outlet, where the outline stays, from `pipeline.mesh.mesh_inputs`.

    Returns
    -------
    MeshInputs
        Inputs with the smoothed catchment and domain.
    """
    import shapely

    catchment = inputs.catchment
    if catchment is None:
        return inputs
    domain = inputs.domain
    f = options.families
    geometries: list = []
    if f.rivers == "cell":
        geometries.extend(inputs.rivers)
    if f.barriers == "face":
        geometries.extend(barrier_shapes(inputs))
    if f.geology == "face" and inputs.geology is not None:
        geometries.extend(inputs.geology.lines)
    if f.lakes == "face":
        geometries.extend(lake.boundary for lake in lake_shapes(inputs))
    touching = [line for geometry in geometries for line in _lines_of(geometry)]
    if outlet is not None:
        touching.append(outlet)
    cleanup, numbers = options.lines.cleanup, options.outline
    changes: dict[str, object] = {}
    if shapely.equals_exact(domain, catchment, tolerance=options.outline.same_outline):
        smooth = smooth_polygon(catchment, pixel, touching, cleanup=cleanup, outline=numbers)
        if smooth is not None and smooth is not catchment:
            changes = {"catchment": smooth, "domain": smooth}
    else:
        outlines = [("domain", domain, catchment)]
        if options.families.watershed_boundary == "face":
            outlines.insert(0, ("catchment", catchment, domain))
        for key, polygon, other in outlines:
            smooth = smooth_polygon(
                polygon,
                pixel,
                [*touching, *_lines_of(other.boundary)],
                cleanup=cleanup,
                outline=numbers,
            )
            if smooth is not None and smooth is not polygon:
                changes[key] = smooth
    return replace(inputs, **changes) if changes else inputs


def smooth_polygon(
    polygon,
    pixel: float,
    touching: Sequence = (),
    *,
    cleanup: float = LineNumbers().cleanup,
    outline: OutlineNumbers = OutlineNumbers(),
):
    """`polygon` with the staircase of its rings smoothed, or None when that leaves it invalid.

    A corner within `cleanup` pixels of one of the `touching` lines stays.

    Parameters
    ----------
    polygon : shapely.geometry.Polygon
        Outline on the DEM staircase. From `MeshInputs.catchment` or set in
        `mesh.linework.smooth_catchment`.
    pixel : float
        DEM pixel size in m. From `mesh.inputs.pixel_size`.
    touching : Sequence, optional
        Geometries whose contact with the outline stays. Set in `mesh.linework.smooth_catchment`.
    cleanup : float, optional
        Distance within which a corner touches them, in DEM pixels. From `LineNumbers.cleanup`.
    outline : OutlineNumbers, optional
        Smoothing numbers, from `[mesh.outline]`.

    Returns
    -------
    shapely.geometry.Polygon or None
        Smoothed polygon, the input when nothing changes, None when invalid.
    """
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
        smooth = _smoothed_ring(coords, pixel, others, cleanup * pixel, outline)
        changed = changed or smooth is not None
        rings.append(coords if smooth is None else smooth)
    if not changed:
        return polygon
    candidate = Polygon(rings[0], rings[1:])
    if candidate.is_empty or not candidate.is_valid:
        return None
    return candidate


def _lines_of(geometry) -> list:
    """List the lines of a geometry, the boundary for a polygon.

    Parameters
    ----------
    geometry : shapely geometry
        Geometry to open. Set in `mesh.linework.smooth_catchment`.

    Returns
    -------
    list
        Non-empty LineStrings.
    """
    import shapely
    from shapely.geometry import LineString

    if geometry.geom_type in ("Polygon", "MultiPolygon"):
        geometry = geometry.boundary
    return [
        part
        for part in shapely.get_parts(geometry)
        if isinstance(part, LineString) and not part.is_empty
    ]


def _smoothed_ring(
    coords: np.ndarray, pixel: float, touching, tol: float, outline: OutlineNumbers
) -> np.ndarray | None:
    """Smooth the staircase corners of one ring.

    Parameters
    ----------
    coords : np.ndarray
        Vertices (n, 2) of the closed ring, the first repeated at the end. Set in
        `mesh.linework.smooth_polygon`.
    pixel : float
        DEM pixel size in m. From `mesh.inputs.pixel_size`.
    touching : shapely geometry or None
        Lines whose contact with the ring stays. Set in `mesh.linework.smooth_polygon`.
    tol : float
        Distance within which a corner touches them, in m. Set in `mesh.linework.smooth_polygon`.
    outline : OutlineNumbers
        Smoothing numbers, from `[mesh.outline]`.

    Returns
    -------
    np.ndarray | None
        Smoothed vertices, None when nothing is smoothed.
    """
    points = coords[:-1]
    points = points[np.hypot(*(points - np.roll(points, 1, axis=0)).T) > 0.0]
    if len(points) < 4:
        return None
    points, pinned = _with_contacts(points, touching, tol)
    free = _step_corners(points, outline.stair_edge * pixel) & ~pinned
    if not free.any():
        return None
    cut, anchors = _cut_corners(points, free, outline.corner_cut * pixel)
    ring = _simplified(cut, anchors, outline.simplify * pixel)
    return ring if len(ring) >= 4 else None


def _with_contacts(points: np.ndarray, touching, tol: float) -> tuple[np.ndarray, np.ndarray]:
    """Insert the contact points into a ring and mark the pinned corners.

    Parameters
    ----------
    points : np.ndarray
        Ring vertices (n, 2), in m, without a repeated end. Set in `mesh.linework._smoothed_ring`.
    touching : shapely geometry or None
        Lines that touch the ring. Set in `mesh.linework.smooth_polygon`.
    tol : float
        Distance within which a point touches them, in m. Set in `mesh.linework.smooth_polygon`.

    Returns
    -------
    points : np.ndarray
        Vertices with the inserted contacts.
    pinned : np.ndarray
        Boolean per vertex.
    """
    import shapely
    from shapely.geometry import LineString

    if touching is None:
        return points, np.zeros(len(points), dtype=bool)
    ring = LineString(np.vstack([points, points[:1]]))
    shapely.prepare(ring)
    vertices = np.unique(shapely.get_coordinates(touching), axis=0)
    near = vertices[shapely.dwithin(ring, shapely.points(vertices), tol)]
    if len(near):
        tree = shapely.STRtree(shapely.points(points))
        served = set(
            tree.query(shapely.points(near), predicate="dwithin", distance=tol)[0].tolist()
        )
        kept: list[np.ndarray] = []
        for index in sorted(set(range(len(near))) - served):
            if not any(np.hypot(*(near[index] - other)) <= tol for other in kept):
                kept.append(near[index])
        if kept:
            along = np.array([ring.project(shapely.Point(xy)) for xy in kept])
            along.sort()
            edge_ends = np.concatenate(
                ([0.0], np.cumsum(np.hypot(*np.diff(ring.coords, axis=0).T)))
            )
            positions = np.searchsorted(edge_ends, along, side="right")
            points = np.insert(
                points,
                positions,
                shapely.get_coordinates(shapely.line_interpolate_point(ring, along)),
                axis=0,
            )
    pinned = shapely.dwithin(touching, shapely.points(points), tol)
    return points, np.asarray(pinned, dtype=bool)


def _step_corners(points: np.ndarray, longest: float) -> np.ndarray:
    """Whether each corner of a ring is beside an edge of at most `longest` m.

    Parameters
    ----------
    points : np.ndarray
        Ring vertices (n, 2), in m. Set in `mesh.linework._smoothed_ring`.
    longest : float
        Longest edge of a staircase step, in m. Set in `mesh.linework._smoothed_ring`.

    Returns
    -------
    np.ndarray
        Boolean per corner.
    """
    before = np.hypot(*(points - np.roll(points, 1, axis=0)).T)
    after = np.hypot(*(np.roll(points, -1, axis=0) - points).T)
    return np.minimum(before, after) <= longest * (1.0 + 1.0e-9)


def _cut_corners(
    points: np.ndarray, free: np.ndarray, distance: float
) -> tuple[np.ndarray, np.ndarray]:
    """Cut each free corner into two points.

    Parameters
    ----------
    points : np.ndarray
        Ring vertices (n, 2), in m. Set in `mesh.linework._smoothed_ring`.
    free : np.ndarray
        Boolean per vertex, True where the corner is cut. Set in `mesh.linework._smoothed_ring`.
    distance : float
        Length cut along each edge, in m, at most half the edge. Set in
        `mesh.linework._smoothed_ring`.

    Returns
    -------
    points : np.ndarray
        New ring vertices.
    anchors : np.ndarray
        Indices of the vertices that were not cut.
    """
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
    """Simplify a cut ring between its anchors.

    Parameters
    ----------
    cut : np.ndarray
        Ring vertices (n, 2) after the corner cut, in m. From `mesh.linework._cut_corners`.
    anchors : np.ndarray
        Indices of the vertices that stay. From `mesh.linework._cut_corners`.
    tolerance : float
        Simplification distance, in m. Set in `mesh.linework._smoothed_ring`.

    Returns
    -------
    np.ndarray
        Closed ring, its first vertex repeated.
    """
    import shapely

    def one(line: np.ndarray) -> np.ndarray:
        """Simplify one open stretch of the ring.

        Parameters
        ----------
        line : np.ndarray
            Vertices (n, 2), in m. Set in `mesh.linework._simplified`.

        Returns
        -------
        np.ndarray
            Simplified vertices without repeats.
        """
        if len(line) > 2:
            line = shapely.get_coordinates(
                shapely.simplify(shapely.linestrings(line), tolerance, preserve_topology=True)
            )
        apart = np.hypot(*np.diff(line, axis=0).T) > _SAME_VERTEX_REL * max(tolerance, 1.0)
        keep = np.concatenate(([True], apart))
        if not keep[-1] and len(line) > 2:
            keep[-2:] = (False, True)
        return line[keep]

    if len(anchors) == 0:
        return one(np.vstack([cut, cut[:1]]))
    rolled = np.vstack([np.roll(cut, -int(anchors[0]), axis=0), cut[int(anchors[0])][None]])
    stops = np.append(anchors - anchors[0], len(cut))
    stretches = [
        one(rolled[start : stop + 1]) for start, stop in zip(stops[:-1], stops[1:], strict=True)
    ]
    return np.vstack([stretches[0], *(stretch[1:] for stretch in stretches[1:])])
