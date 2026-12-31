"""The shared state of the constraint stage: local frame, size sampler, lines, seed table, chains.

The constraint stage of the Voronoi engine (in `voronoi_constraints.py`) places the
seeds that force the mesh to conform to the constraint lines. It works in a local
frame, a translation of the world frame on a multiple of 1 km (`local_frame`), so
the coordinates handed to the geometry kernel stay near 1e3 m and the 1 mm vertex
merge of `voronoi.py` keeps its full double precision even for Lambert-93
coordinates. All lengths are in metres, in the local frame.

The steps are numbered as in `voronoi_constraints.py`, in the order `place_constraints`
calls them. This file provides the frame and the size sampler (`local_frame`,
`SizeSampler`, `h(x)` is the target cell size at `x`), the canonical lines of the
plan (step 1, `canonical_lines`, with `family_sort_key`), the chain seeds on the
`cell` lines (step 2, `place_chain_seeds`), the river crossings of the `face` lines
(step 3, `open_river_crossings`, and their pairs into the chains, step 6,
`join_crossing_pairs`), and the seed table (`SeedTable`) with the edit rules that
keep it consistent (`drop_segment_pair`, `remove_seed`, `remap_chain`,
`conformal_vertices`), all on `ConstraintState`, whose arrays are documented there.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from enum import IntEnum

import numpy as np

from hydromodpy.errors import MeshError
from hydromodpy.events import warn
from hydromodpy.grid import TouchNumbers, vertex_keys
from hydromodpy.mesh.inputs import LineFamily, SizeField, sample
from hydromodpy.mesh.numbers import LineNumbers, PairNumbers

# %% the local frame and the size field
# The local frame sits on a multiple of 1 km: at Lambert-93 coordinates (~1e6 m)
# a double still resolves 1e-10 m, but the geometry kernel's own tolerances are
# absolute, so the frame keeps the coordinates it sees near 1e3 m where the
# 1 mm vertex merge is exact.
ORIGIN_STEP_M = 1000.0


@dataclass(frozen=True)
class LocalFrame:
    """A translation of the world frame: `local = world - origin`, lengths in metres.

    Parameters
    ----------
    origin : tuple[float, float]
        World coordinates (x, y) of the local origin, in m, from `mesh.voronoi_lines.local_frame`.
    """

    origin: tuple[float, float]

    def to_local(self, value: np.ndarray | object) -> np.ndarray | object:
        """Points ``(n, 2)`` or a shapely geometry, moved to the local frame.

        Parameters
        ----------
        value : np.ndarray | object
            Points (n, 2) in world coordinates, in m, or a shapely geometry.

        Returns
        -------
        np.ndarray | object
            Same points or geometry in the local frame.
        """
        return self._shift(value, -np.asarray(self.origin, dtype=np.float64))

    def to_world(self, value: np.ndarray | object) -> np.ndarray | object:
        """Points ``(n, 2)`` or a shapely geometry, moved back to the world frame.

        Parameters
        ----------
        value : np.ndarray | object
            Points (n, 2) in local coordinates, in m, or a shapely geometry.

        Returns
        -------
        np.ndarray | object
            Same points or geometry in the world frame.
        """
        return self._shift(value, np.asarray(self.origin, dtype=np.float64))

    @staticmethod
    def _shift(value, delta: np.ndarray):
        """`value` moved by `delta`, as an array or through shapely.

        Parameters
        ----------
        value : np.ndarray | object
            Points (n, 2), in m, or a shapely geometry.
        delta : np.ndarray
            Translation (x, y) added to every point, in m, plus or minus `LocalFrame.origin`.

        Returns
        -------
        np.ndarray | object
            Shifted array or geometry.
        """
        import shapely

        if isinstance(value, np.ndarray):
            return value + delta
        return shapely.transform(value, lambda xy: xy + delta)


def local_frame(domain: object) -> LocalFrame:
    """The frame centred on the multiple of 1 km nearest the centre of the domain box.

    Parameters
    ----------
    domain : object
        Domain polygon in world coordinates, from `MeshPlan.domain`.

    Returns
    -------
    LocalFrame
        Frame whose origin is a multiple of 1 km on each axis.
    """
    xmin, ymin, xmax, ymax = domain.bounds
    x = round(0.5 * (xmin + xmax) / ORIGIN_STEP_M) * ORIGIN_STEP_M
    y = round(0.5 * (ymin + ymax) / ORIGIN_STEP_M) * ORIGIN_STEP_M
    return LocalFrame((float(x), float(y)))


class SizeSampler:
    """The target cell size ``h(x)`` [m] at local points, bilinear on the size field grid."""

    def __init__(self, field: SizeField, frame: LocalFrame) -> None:
        """The sampler of a size `field` on the grid, read in the world `frame`.

        Parameters
        ----------
        field : SizeField
            Target cell size in m on the raster grid, from `mesh.plan.plan`, or uniform at
            `nominal_size` when the plan has no size field.
        frame : LocalFrame
            Local frame of the points to sample, from `mesh.voronoi_lines.local_frame`.
        """
        self.field = field
        self.frame = frame
        self.h_min = float(field.values.min())
        self.h_max = float(field.values.max())

    def __call__(self, xy: np.ndarray) -> np.ndarray:
        """The size ``h`` [m] at each local point ``xy`` ``(n, 2)``.

        Parameters
        ----------
        xy : np.ndarray
            Points (n, 2) in local coordinates, in m.

        Returns
        -------
        np.ndarray
            Target cell size at each point, (n,), in m.
        """
        return sample(self.field, self.frame.to_world(np.reshape(xy, (-1, 2))))

    def pixel_centres(self) -> tuple[np.ndarray, float]:
        """Local centres of the field pixels, row 0 north, and one pixel area [m^2].

        Returns
        -------
        centres : np.ndarray
            Pixel centres (nrow * ncol, 2) in local coordinates, in m, row by row from the north.
        area : float
            Area of one pixel, in m2.
        """
        grid = self.field.grid
        x = grid.xmin + (np.arange(grid.ncol) + 0.5) * grid.dx
        y = grid.ymax - (np.arange(grid.nrow) + 0.5) * grid.dy
        gx, gy = np.meshgrid(x, y)
        world = np.column_stack([gx.ravel(), gy.ravel()])
        return self.frame.to_local(world), grid.dx * grid.dy


# %% step 1: the canonical lines
# A face line of a higher-priority family keeps its mirror pair against a lower
# one: a lake shore or a barrier does not yield to a geology contact.
FACE_PRIORITY = ("lakes", "barriers", "geology", "watershed_boundary")


def family_sort_key(spec: LineFamily) -> tuple[int, int, str]:
    """Cell families first, by name; face families by priority, then by name.

    Parameters
    ----------
    spec : LineFamily
        Line family of the mesh plan, from `mesh.plan.plan`.

    Returns
    -------
    group : int
        0 for a cell family, 1 for a face family.
    priority : int
        Rank of a face family in `FACE_PRIORITY`, its length when the name is not listed, 0 for a
        cell family.
    name : str
        Family name, empty for a family listed in `FACE_PRIORITY` among the face families.
    """
    if spec.intent == "cell":
        return (0, 0, spec.name)
    if spec.name in FACE_PRIORITY:
        return (1, FACE_PRIORITY.index(spec.name), "")
    return (1, len(FACE_PRIORITY), spec.name)


@dataclass
class CanonicalLine:
    """One canonical line of the request, in the local frame.

    Parameters
    ----------
    line_id : int
        Rank of the line in `ConstraintState.lines`, the id that segments and seeds refer to.
    family : int
        Index of the line family in `ConstraintState.family_names`.
    coords : np.ndarray
        Points (n, 2) of the line in the local frame, in m.
    closed : bool
        True when the line is a ring.
    zone_left : int
        Zone id on the left side of the line, -1 when the line carries no zone.
    zone_right : int
        Zone id on the right side of the line, -1 when the line carries no zone.
    source : np.ndarray, optional
        Line as read, before canonicalisation, (n, 2). A copy of `coords` when none is given.
    """

    line_id: int
    family: int
    coords: np.ndarray
    closed: bool
    zone_left: int
    zone_right: int
    source: np.ndarray = field(default_factory=lambda: np.empty((0, 2)))

    def __post_init__(self) -> None:
        """Take the line as read as the source when none was given."""
        if not len(self.source):
            self.source = self.coords.copy()


@dataclass(frozen=True)
class SharedStretch:
    """A stretch of a face line of family ``family`` that runs on the line ``owner_line_id``.

    Parameters
    ----------
    family : int
        Index of the face family in `ConstraintState.family_names`.
    owner_line_id : int
        Id of the earlier canonical line the stretch runs on.
    coords : np.ndarray
        Points (n, 2) of the stretch in the local frame, in m.
    """

    family: int
    owner_line_id: int
    coords: np.ndarray


def _key_counts(arrays: list[np.ndarray]) -> dict[int, int]:
    """How many times each vertex key occurs over the arrays.

    Parameters
    ----------
    arrays : list[np.ndarray]
        Vertex keys of each line, from `grid.vertex_keys`.

    Returns
    -------
    dict[int, int]
        Number of occurrences of each key.
    """
    if not arrays:
        return {}
    values, counts = np.unique(np.concatenate(arrays), return_counts=True)
    return dict(zip(values.tolist(), counts.tolist(), strict=True))


def _line_key(coords: np.ndarray) -> tuple[float, ...]:
    """The sort key of a line: its two ends and its length first, then its coordinates.

    Parameters
    ----------
    coords : np.ndarray
        Points (n, 2) of the line, in m. Set in `mesh.voronoi_lines.canonical_lines`.

    Returns
    -------
    tuple[float, ...]
        Both ends and the length rounded to 6 decimals, followed by every coordinate.
    """
    length = float(np.hypot(*np.diff(coords, axis=0).T).sum())
    head = np.round([*coords[0], *coords[-1], length], 6).tolist()
    return (*head, *coords.ravel().tolist())


def _clip_line_to_domain(line: object, domain: object, step: float) -> list:
    """Return the in-domain LineString pieces of `line`, preserving its original orientation.

    `step` is the share of the line followed to compare the direction of a piece.

    Parameters
    ----------
    line : object
        LineString to clip, one line of a `LineFamily`. Set in
        `mesh.voronoi_lines.clip_families_to_domain`.
    domain : object
        Domain polygon in the same frame as `line`. From `MeshPlan.domain`.
    step : float
        Share of the line length followed to compare the direction of a piece, from `[mesh.lines]`.

    Returns
    -------
    list
        Pieces ordered by their position along `line`.
    """
    import shapely
    from shapely.geometry import LineString

    if shapely.covers(domain, line):
        return [line]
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
    return [part for _, part in sorted(pieces, key=lambda item: item[0])]


def _first_cut_place(line: object, removed: object, domain: object) -> tuple[float, float]:
    """The first place (x, y) [m] along `line` where the domain boundary cuts it.

    Parameters
    ----------
    line : object
        LineString that was cut. Set in `mesh.voronoi_lines.clip_families_to_domain`.
    removed : object
        Part of `line` outside the buffered domain. Set in
        `mesh.voronoi_lines.clip_families_to_domain`.
    domain : object
        Domain polygon in the same frame as `line`. From `MeshPlan.domain`.

    Returns
    -------
    x : float
        Coordinate x of the first cut along `line`, in m.
    y : float
        Coordinate y of the first cut along `line`, in m.
    """
    import shapely

    best = math.inf
    for part in shapely.get_parts(removed):
        xy = shapely.get_coordinates(part)
        nearest = int(np.argmin(shapely.distance(shapely.points(xy), domain)))
        best = min(best, float(line.project(shapely.Point(xy[nearest]))))
    pt = line.interpolate(best if math.isfinite(best) else 0.0)
    return float(pt.x), float(pt.y)


def clip_families_to_domain(
    families: Sequence[LineFamily],
    domain: object,
    boundary_tol: float,
    numbers: LineNumbers = LineNumbers(),
) -> tuple[LineFamily, ...]:
    """Clip every line that extends outside the domain.

    The clip preserves the orientation and the zones of the lines.

    A line covered by `domain` buffered by `boundary_tol` is kept whole: a line within the
    tolerance outside the domain, a DEM stream cut on the catchment ring, stays one line,
    never dropped or cut in pieces. The other lines are cut at the domain boundary; a cut
    longer than `cut_warning` of the line warns (`UserWarning`) with its share and its
    first place. A family that has lines and keeps none after the clip is refused (E301)
    with the place: check the CRS and the outline. This is the only clip of the build.

    Parameters
    ----------
    families : Sequence[LineFamily]
        Line families in world coordinates, from `MeshPlan.lines`.
    domain : object
        Domain polygon in world coordinates, from `MeshPlan.domain`.
    boundary_tol : float
        Distance outside the domain within which a line is kept whole, in m, `outline` of
        `[mesh.voronoi]` times the domain extent. Set in `mesh.voronoi._prepared`.
    numbers : LineNumbers, optional
        Numbers of `[mesh.lines]`. From `MeshOptions.lines`.

    Returns
    -------
    tuple[LineFamily, ...]
        Clipped families with their zones. A family that had no line is omitted.

    Raises
    ------
    MeshError
        When every line of a family lies outside the domain (E301).
    """
    import shapely

    cover = domain.buffer(boundary_tol)
    shapely.prepare(cover)
    out: list[LineFamily] = []
    for family in families:
        kept_lines = []
        kept_left: list[str] = []
        kept_right: list[str] = []
        for index, line in enumerate(family.lines):
            if shapely.covers(cover, line):
                parts = [line]
            else:
                parts = _clip_line_to_domain(line, domain, numbers.direction_step)
                cut_share = 1.0 - sum(part.length for part in parts) / line.length
                if cut_share > numbers.cut_warning:
                    x, y = _first_cut_place(line, line.difference(cover), domain)
                    warn(
                        f"{family.name!r}: {100.0 * cut_share:.2f}% of a {line.length:.1f} m "
                        f"line lies outside the domain and was cut, first at ({x:.3f}, {y:.3f}): "
                        "check the CRS and the outline",
                    )
            for part in parts:
                kept_lines.append(part)
                if family.zone_left:
                    kept_left.append(family.zone_left[index])
                if family.zone_right:
                    kept_right.append(family.zone_right[index])
        if not kept_lines:
            if not family.lines:
                continue
            pt = family.lines[0].interpolate(0.5, normalized=True)
            raise MeshError(
                f"{family.name!r}: all {len(family.lines)} line(s) lie outside the domain, "
                f"first at ({pt.x:.3f}, {pt.y:.3f}): check the CRS and the outline",
                code="E301",
            )
        out.append(
            replace(
                family,
                lines=tuple(kept_lines),
                zone_left=tuple(kept_left),
                zone_right=tuple(kept_right),
            )
        )
    return tuple(out)


def canonical_lines(
    specs: Sequence[LineFamily],
    frame: LocalFrame,
    domain: object,
    boundary_tol: float,
    zone_names: tuple[str, ...],
    merge: float = TouchNumbers().vertex_merge,
) -> tuple[list[CanonicalLine], list[SharedStretch], tuple[str, ...]]:
    """Step 1: every line in the local frame, families in priority order, sorted in each.

    The lines must already lie in `domain` within `boundary_tol`: the caller clips them
    once in the world frame (`clip_families_to_domain`), this step does not clip again.
    Returns the canonical lines, the stretches of face lines that run on an earlier
    line, and a note per family that lost length along the domain boundary.

    Parameters
    ----------
    specs : Sequence[LineFamily]
        Line families in world coordinates, sorted in priority order by
        `mesh.voronoi_lines.family_sort_key`. Set in `mesh.voronoi_constraints.place_constraints`.
    frame : LocalFrame
        Local frame, from `mesh.voronoi_lines.local_frame`.
    domain : object
        Domain polygon in the local frame. Set in `mesh.voronoi_constraints.place_constraints`.
    boundary_tol : float
        Distance under which a face segment lies on the domain boundary, in m, `outline` of
        `[mesh.voronoi]` times the domain extent. Set in
        `mesh.voronoi_constraints.place_constraints`.
    zone_names : tuple[str, ...]
        Zone names, whose index is the zone id, from `mesh.families.zone_names`.
    merge : float, optional
        Distance under which two vertices are one, in m, from `[mesh.touch]`.

    Returns
    -------
    lines : list[CanonicalLine]
        Canonical lines in the local frame.
    shared : list[SharedStretch]
        Stretches of face lines that run on an earlier line.
    notes : tuple[str, ...]
        One note per family that lost length along the domain boundary.
    """
    import shapely

    boundary = domain.boundary
    lines: list[CanonicalLine] = []
    shared: list[SharedStretch] = []
    segment_owner: dict[tuple[int, int], int] = {}
    notes: list[str] = []
    for index, spec in enumerate(specs):
        entries = []
        for k, line in enumerate(spec.lines):
            local_line = frame.to_local(line)
            parts = [local_line]
            left = zone_names.index(spec.zone_left[k]) if spec.zone_left else -1
            right = zone_names.index(spec.zone_right[k]) if spec.zone_right else -1
            for part in parts:
                coords = shapely.get_coordinates(part)
                closed = bool(spec.closed and np.array_equal(coords[0], coords[-1]))
                entries.append((_line_key(coords), coords, closed, left, right))
        entries.sort(key=lambda entry: entry[0])
        removed = 0.0
        for _, coords, closed, left, right in entries:
            pieces = [(coords, closed)]
            if spec.intent == "face":
                pieces, gone = _off_boundary(coords, closed, boundary, boundary_tol)
                removed += gone
            for piece, piece_closed in pieces:
                if spec.intent == "cell":
                    lines.append(CanonicalLine(len(lines), index, piece, piece_closed, left, right))
                    continue
                for owner_id, run, run_closed in _own_runs(
                    piece, piece_closed, segment_owner, merge
                ):
                    if owner_id >= 0:
                        shared.append(SharedStretch(index, owner_id, run))
                        continue
                    lines.append(CanonicalLine(len(lines), index, run, run_closed, left, right))
                    _claim_segments(segment_owner, run, len(lines) - 1, merge)
        if removed > 0.0:
            notes.append(
                f"{spec.name}: {removed:.1f} m of face line along the domain boundary "
                "left to the boundary"
            )
    return lines, shared, tuple(notes)


def _segment_keys(coords: np.ndarray, merge: float) -> list[tuple[int, int]]:
    """The unordered vertex-key pair of each segment of a line.

    Parameters
    ----------
    coords : np.ndarray
        Points (n, 2) of the line, in m. Set in `mesh.voronoi_lines.canonical_lines`.
    merge : float
        Distance under which two vertices are one, in m. From `TouchNumbers.vertex_merge`.

    Returns
    -------
    list[tuple[int, int]]
        One sorted pair of vertex keys per segment.
    """
    keys = vertex_keys(coords, merge).tolist()
    return [(min(a, b), max(a, b)) for a, b in zip(keys[:-1], keys[1:], strict=True)]


def _claim_segments(
    segment_owner: dict[tuple[int, int], int], coords: np.ndarray, line_id: int, merge: float
) -> None:
    """Give each segment of `coords` to `line_id` unless another line claimed it first.

    Parameters
    ----------
    segment_owner : dict[tuple[int, int], int]
        Owning line id of each segment, keyed by its vertex keys, updated in place. Set in
        `mesh.voronoi_lines.canonical_lines`.
    coords : np.ndarray
        Points (n, 2) of the line, in m. Set in `mesh.voronoi_lines.canonical_lines`.
    line_id : int
        Rank of the line in the canonical lines. Set in `mesh.voronoi_lines.canonical_lines`.
    merge : float
        Distance under which two vertices are one, in m. From `TouchNumbers.vertex_merge`.
    """
    for pair in _segment_keys(coords, merge):
        segment_owner.setdefault(pair, line_id)


def _own_runs(
    coords: np.ndarray, closed: bool, segment_owner: dict[tuple[int, int], int], merge: float
) -> list[tuple[int, np.ndarray, bool]]:
    """Split a line into the runs that follow segments already claimed, with their owner.

    Parameters
    ----------
    coords : np.ndarray
        Points (n, 2) of the line, in m. Set in `mesh.voronoi_lines.canonical_lines`.
    closed : bool
        True when the line is a ring. Set in `mesh.voronoi_lines.canonical_lines`.
    segment_owner : dict[tuple[int, int], int]
        Owning line id of each segment, keyed by its vertex keys. Set in
        `mesh.voronoi_lines.canonical_lines`.
    merge : float
        Distance under which two vertices are one, in m. From `TouchNumbers.vertex_merge`.

    Returns
    -------
    list[tuple[int, np.ndarray, bool]]
        One (owner id, points, closed) per run, owner id -1 for segments not yet claimed.
    """
    owner_id = np.asarray(
        [segment_owner.get(pair, -1) for pair in _segment_keys(coords, merge)], dtype=np.int64
    )
    if (owner_id < 0).all():
        return [(-1, coords, closed)]
    count = owner_id.size
    order = np.arange(count)
    if closed:
        starts = np.flatnonzero(owner_id != np.roll(owner_id, 1))
        order = np.roll(order, -int(starts[0])) if starts.size else order
    runs: list[tuple[int, list[int]]] = []
    for k in order.tolist():
        if runs and runs[-1][0] == owner_id[k]:
            runs[-1][1].append(k)
        else:
            runs.append((int(owner_id[k]), [k]))
    return [
        (line_id, np.vstack([coords[run], coords[run[-1] + 1]]), False) for line_id, run in runs
    ]


def _off_boundary(coords: np.ndarray, closed: bool, boundary: object, boundary_tol: float):
    """Cut a face line at the domain boundary; returns the pieces and the removed length [m].

    Parameters
    ----------
    coords : np.ndarray
        Points (n, 2) of the face line in the local frame, in m. Set in
        `mesh.voronoi_lines.canonical_lines`.
    closed : bool
        True when the line is a ring. Set in `mesh.voronoi_lines.canonical_lines`.
    boundary : object
        Boundary of the domain polygon in the local frame. Set in
        `mesh.voronoi_constraints.place_constraints`.
    boundary_tol : float
        Distance to the boundary under which a segment is removed, in m. Set in
        `mesh.voronoi_constraints.place_constraints`.

    Returns
    -------
    tuple
        List of (points, closed) pieces and the removed length in m.
    """
    import shapely

    start, stop = coords[:-1], coords[1:]
    probe = np.vstack([start, stop, 0.5 * (start + stop)])
    near = shapely.distance(shapely.points(probe), boundary) <= boundary_tol
    count = len(start)
    on = near[:count] & near[count : 2 * count] & near[2 * count :]
    if not on.any():
        return [(coords, closed)], 0.0
    removed = float(np.hypot(*(stop - start)[on].T).sum())
    order = np.arange(count)
    if closed:
        order = np.roll(order, -(int(np.argmax(on)) + 1))
    runs: list[tuple[np.ndarray, bool]] = []
    current: list[int] = []
    for segment in [*order.tolist(), -1]:
        if segment >= 0 and not on[segment]:
            current.append(segment)
            continue
        if current:
            runs.append((np.vstack([coords[current], coords[current[-1] + 1]]), False))
        current = []
    return runs, removed


# %% the state of the constraint stage
# A seed exactly on the empty circle of a vertex is the mirror partner of the
# segment itself, not an intruder: the test radius is shrunk by this relative
# share so the circle boundary stays outside.
CIRCLE_SHRINK = 1.0e-9
# Relative tolerance of the coincidence tests (equal radii, a point on a
# circle, a gap to a pair position): far above the double rounding of
# metre-scale local coordinates, far below any mesh feature.
REL_TOL = 1.0e-9


class SeedRole(IntEnum):
    """What a constraint seed is for."""

    CHAIN = 0
    MIRROR = 1
    FREE_END = 2
    BOUNDARY = 3


class SeedTable:
    """The constraint seeds as they are placed, in the local frame; removed ones stay, `alive` false.

    One row per seed: `xy` ``(n, 2)`` position [m]; `role` ``(n,)`` SeedRole;
    `line` ``(n,)`` line id the seed belongs to (-1 for boundary ring seeds);
    `vertex` ``(n,)`` vertex id for free-end and end-of-line seeds, else -1;
    `family` ``(n,)`` family id; `size` ``(n,)`` local cell size at the seed [m];
    `sort` ``(n, 4)`` canonical sort key, its lex order gives the cell ids;
    `alive` ``(n,)`` false once removed; `successor` ``(n,)`` the seed that
    took the cell of a removed chain or boundary seed.
    """

    def __init__(self) -> None:
        """An empty table; `add` fills the arrays row by row."""
        self.xy = np.empty((0, 2))
        self.role = np.empty(0, dtype=np.int8)
        self.line = np.empty(0, dtype=np.int64)
        self.vertex = np.empty(0, dtype=np.int64)
        self.family = np.empty(0, dtype=np.int64)
        self.size = np.empty(0)
        self.sort = np.empty((0, 4))
        self.alive = np.empty(0, dtype=bool)
        self.successor = np.empty(0, dtype=np.int64)

    def add(
        self,
        xy: np.ndarray,
        role: SeedRole,
        size: np.ndarray,
        *,
        line: np.ndarray | int,
        family: np.ndarray | int,
        key: tuple,
        vertex: np.ndarray | int = -1,
    ) -> np.ndarray:
        """Append seeds, return their ids; `key` is the 4-column canonical sort key.

        Parameters
        ----------
        xy : np.ndarray
            Positions (n, 2) of the new seeds in the local frame, in m.
        role : SeedRole
            Role shared by these seeds.
        size : np.ndarray
            Local cell size at each seed, (n,), in m.
        line : np.ndarray | int
            Line id of each seed, -1 for boundary ring seeds.
        family : np.ndarray | int
            Family id of each seed.
        key : tuple
            Four columns of the canonical sort key, whose lexical order gives the cell ids.
        vertex : np.ndarray | int, optional
            Vertex id of free-end and end-of-line seeds, else -1.

        Returns
        -------
        np.ndarray
            Ids of the new seeds, (n,).
        """
        points = np.asarray(xy, dtype=float).reshape(-1, 2)
        n = len(points)
        first = len(self.xy)
        self.xy = np.vstack([self.xy, points])
        self.role = np.concatenate([self.role, np.full(n, int(role), dtype=np.int8)])
        self.line = np.concatenate([self.line, np.broadcast_to(line, n).astype(np.int64)])
        self.vertex = np.concatenate([self.vertex, np.broadcast_to(vertex, n).astype(np.int64)])
        self.family = np.concatenate([self.family, np.broadcast_to(family, n).astype(np.int64)])
        self.size = np.concatenate([self.size, np.asarray(size, dtype=float).reshape(n)])
        self.sort = np.vstack(
            [self.sort, np.column_stack([np.broadcast_to(c, n) for c in key]).astype(float)]
        )
        self.alive = np.concatenate([self.alive, np.ones(n, dtype=bool)])
        self.successor = np.concatenate(
            [self.successor, np.arange(first, first + n, dtype=np.int64)]
        )
        return np.arange(first, first + n, dtype=np.int64)

    def resolved(self, ids: np.ndarray) -> np.ndarray:
        """Follow the replacements of dropped chain seeds to the seed that took their cell.

        Parameters
        ----------
        ids : np.ndarray
            Seed ids, from `SeedTable.add`.

        Returns
        -------
        np.ndarray
            Id of the seed that now holds the cell of each input seed.
        """
        out = np.asarray(ids, dtype=np.int64)
        while True:
            nxt = self.successor[out]
            if np.array_equal(nxt, out):
                return out
            out = nxt


@dataclass
class RiverChain:
    """The seeds of one cell line.

    Parameters
    ----------
    line : CanonicalLine
        Cell line the seeds follow.
    ids : np.ndarray
        Seed ids in line order.
    own : np.ndarray
        True where the seed is a vertex of the line.
    """

    line: CanonicalLine
    ids: np.ndarray
    own: np.ndarray


@dataclass
class RiverCrossing:
    """A river through a face line: the chain, the river seed, the segment opened across it.

    Parameters
    ----------
    chain : int
        Index of the river chain in `ConstraintState.chains`.
    seed : int
        Id of the river seed at the crossing.
    upstream_left : bool
        True when the upstream side lies on the left of the face line direction.
    end_keys : tuple[int, int]
        Vertex keys of the two new ends of the opened segment.
    segment : int, optional
        Face segment that carries the crossing, -1 until joined.
    active : bool, optional
        True once the pair of the segment is in the chain.
    before_ids : np.ndarray, optional
        Seed ids of the chain before the join, to undo it.
    before_own : np.ndarray, optional
        Own flags of the chain before the join, to undo it.
    absorbed : np.ndarray, optional
        Chain seeds that the crossing replaced.
    """

    chain: int
    seed: int
    upstream_left: bool
    end_keys: tuple[int, int]
    segment: int = -1
    active: bool = False
    before_ids: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int64))
    before_own: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=bool))
    absorbed: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int64))


@dataclass
class ConstraintState:
    """The working state of the constraint stage, all in the local frame, lengths in metres.

    Parameters
    ----------
    domain : object
        Domain polygon.
    boundary_tol : float
        Absolute tolerance in m to be on the domain boundary, `outline` of `[mesh.voronoi]` times
        the domain extent.
    h : SizeSampler
        Target cell size sampler.
    family_names : tuple[str, ...]
        Family name of each family id.
    merge : float, optional
        Distance in m under which two vertices are one, from `[mesh.touch]`.
    pairs : PairNumbers
        Numbers of `[mesh.mirror_pairs]`.
    line_numbers : LineNumbers
        Numbers of `[mesh.lines]`.
    cover : object
        Domain buffered by `boundary_tol`, for the chord tests.
    lines : list[CanonicalLine], optional
        Canonical lines.
    seeds : SeedTable, optional
        Table of the constraint seeds.
    chains : list[RiverChain], optional
        River chains.
    vertices : np.ndarray, optional
        Face line vertices, (n, 2), in m.
    radius : np.ndarray, optional
        Radius R_v of each vertex, (n,), in m.
    vertex_intact : np.ndarray, optional
        False once a seed at the vertex was removed, (n,).
    segment_nodes : np.ndarray, optional
        Two vertex ids of each face segment, (m, 2).
    segment_line : np.ndarray, optional
        Line of each segment, (m,).
    segment_index : np.ndarray, optional
        Position of each segment in its line, (m,).
    segment_family : np.ndarray, optional
        Family of each segment, (m,).
    segment_length : np.ndarray, optional
        Length of each segment, (m,), in m.
    segment_conformal : np.ndarray, optional
        False once the segment lost its mirror pair, (m,).
    segment_seeds : np.ndarray, optional
        Seed ids of the pair of each segment, (m, 2), side 0 left of the segment direction, -1 when
        none.
    crossings : list[RiverCrossing], optional
        River crossings.
    boundary_end_vertices : list[int], optional
        Free line ends that lie on the domain boundary.
    shared : list[SharedStretch], optional
        Shared stretches.
    shared_segment : np.ndarray, optional
        Segments of the shared stretches, (k,).
    shared_family : np.ndarray, optional
        Family of each shared segment, (k,).
    shared_reversed : np.ndarray, optional
        True where the stretch runs against the segment direction, (k,).
    ring_areas : dict[int, object], optional
        Cache of the closed line polygons by line id.
    """

    domain: object
    boundary_tol: float
    h: SizeSampler
    family_names: tuple[str, ...]
    merge: float = TouchNumbers().vertex_merge
    pairs: PairNumbers = PairNumbers()
    line_numbers: LineNumbers = LineNumbers()
    cover: object = field(init=False)
    lines: list[CanonicalLine] = field(default_factory=list)
    seeds: SeedTable = field(default_factory=SeedTable)
    chains: list[RiverChain] = field(default_factory=list)
    vertices: np.ndarray = field(default_factory=lambda: np.empty((0, 2)))
    radius: np.ndarray = field(default_factory=lambda: np.empty(0))
    vertex_intact: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=bool))
    segment_nodes: np.ndarray = field(default_factory=lambda: np.empty((0, 2), dtype=np.int64))
    segment_line: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int64))
    segment_index: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int64))
    segment_family: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int64))
    segment_length: np.ndarray = field(default_factory=lambda: np.empty(0))
    segment_conformal: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=bool))
    segment_seeds: np.ndarray = field(default_factory=lambda: np.empty((0, 2), dtype=np.int64))
    crossings: list[RiverCrossing] = field(default_factory=list)
    boundary_end_vertices: list[int] = field(default_factory=list)
    shared: list[SharedStretch] = field(default_factory=list)
    shared_segment: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int64))
    shared_family: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int64))
    shared_reversed: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=bool))
    ring_areas: dict[int, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Buffer the domain by `boundary_tol` once, for the chord tests."""
        import shapely

        self.cover = self.domain.buffer(self.boundary_tol)
        shapely.prepare(self.cover)

    def incident(self, vertex: int) -> np.ndarray:
        """The segments of one face vertex.

        Parameters
        ----------
        vertex : int
            Id of a face vertex, its index in the vertex array.

        Returns
        -------
        np.ndarray
            Ids of the segments that touch the vertex.
        """
        return np.flatnonzero(
            (self.segment_nodes[:, 0] == vertex) | (self.segment_nodes[:, 1] == vertex)
        )

    def degree(self) -> np.ndarray:
        """Number of face segments at each face vertex.

        Returns
        -------
        np.ndarray
            Number of segments of each vertex, (n,).
        """
        return np.bincount(self.segment_nodes.ravel(), minlength=len(self.vertices))

    def crossing_of(self, segment: int) -> RiverCrossing | None:
        """The active crossing a face segment carries, if any.

        Parameters
        ----------
        segment : int
            Id of a face segment, its index in the segment arrays.

        Returns
        -------
        RiverCrossing | None
            Active crossing on the segment, None when there is none.
        """
        return next((c for c in self.crossings if c.active and c.segment == segment), None)


# %% editing chains and seeds
def chords_inside_domain(state: ConstraintState, start: np.ndarray, stop: np.ndarray) -> np.ndarray:
    """Whether each chord ``start[i] -> stop[i]`` lies in the domain.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, built by
        `mesh.voronoi_constraints.place_constraints`. Set in
        `mesh.voronoi_constraints.place_constraints`.
    start : np.ndarray
        Start points (n, 2) of the chords in the local frame, in m. From `ConstraintState.seeds`.
    stop : np.ndarray
        End points (n, 2) of the chords in the local frame, in m. From `ConstraintState.seeds`.

    Returns
    -------
    np.ndarray
        One flag per chord, (n,), tested against the domain buffered by `boundary_tol`.
    """
    import shapely

    chords = shapely.linestrings(np.stack([start, stop], axis=1))
    return shapely.covers(state.cover, chords)


def remap_chain(state: ConstraintState, chain: RiverChain) -> None:
    """Map the chain on the seeds that hold its cells, without removed seeds or repeats.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, built by
        `mesh.voronoi_constraints.place_constraints`. Set in
        `mesh.voronoi_constraints.place_constraints`.
    chain : RiverChain
        River chain updated in place.
    """
    resolved = state.seeds.resolved(chain.ids)
    own = chain.own & (resolved == chain.ids)
    alive = state.seeds.alive[resolved]
    resolved, own = resolved[alive], own[alive]
    keep = np.concatenate([[True], resolved[1:] != resolved[:-1]])[: resolved.size]
    chain.ids, chain.own = resolved[keep], own[keep]


def unit_vector(vector: np.ndarray) -> np.ndarray:
    """The vector over its length.

    Parameters
    ----------
    vector : np.ndarray
        Plane vector (x, y), not zero. Set in `mesh.voronoi_constraints._end_neighbours` or
        `mesh.voronoi_lines._open_crossing`.

    Returns
    -------
    np.ndarray
        Vector of length 1 with the same direction.
    """
    return vector / np.hypot(*vector)


def cross_product_z(a: np.ndarray, b: np.ndarray) -> float:
    """z of the cross product of two plane vectors.

    Parameters
    ----------
    a : np.ndarray
        First plane vector (x, y).
    b : np.ndarray
        Second plane vector (x, y).

    Returns
    -------
    float
        Value a_x b_y - a_y b_x, positive when `b` lies counterclockwise from `a`.
    """
    return float(a[0] * b[1] - a[1] * b[0])


def _undo_crossing(state: ConstraintState, crossing: RiverCrossing) -> None:
    """Put a crossing back: the chain and the seeds it absorbed return.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, built by
        `mesh.voronoi_constraints.place_constraints`. Set in
        `mesh.voronoi_constraints.place_constraints`.
    crossing : RiverCrossing
        Active crossing, set inactive in place. From `ConstraintState.crossing_of`.
    """
    chain = state.chains[crossing.chain]
    chain.ids, chain.own = crossing.before_ids, crossing.before_own
    state.seeds.alive[crossing.absorbed] = True
    crossing.active = False


def drop_segment_pair(state: ConstraintState, segment: int) -> bool:
    """A segment loses its pair (a shared sector seed stays for its other segment).

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, built by
        `mesh.voronoi_constraints.place_constraints`. Set in
        `mesh.voronoi_constraints.place_constraints`.
    segment : int
        Id of a face segment, its index in the segment arrays.

    Returns
    -------
    bool
        True when the state changed.
    """
    crossing = state.crossing_of(segment)
    if crossing is not None:
        _undo_crossing(state, crossing)
    changed = bool(state.segment_conformal[segment])
    state.segment_conformal[segment] = False
    for side in (0, 1):
        seed = int(state.segment_seeds[segment, side])
        if seed < 0:
            continue
        state.segment_seeds[segment, side] = -1
        changed = True
        if not (state.segment_seeds == seed).any():
            state.seeds.alive[seed] = False
    return changed


def remove_seed(state: ConstraintState, seed: int, winner: int) -> bool:
    """Remove one constraint seed after a conflict; a chain seed hands its cell to `winner`.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, built by
        `mesh.voronoi_constraints.place_constraints`. Set in
        `mesh.voronoi_constraints.place_constraints`.
    seed : int
        Id of the seed to remove.
    winner : int
        Id of the seed that takes the cell of a chain or boundary seed, -1 for none.

    Returns
    -------
    bool
        True when the state changed. A mirror seed removes the pairs of its segments.
    """
    seeds = state.seeds
    role = SeedRole(int(seeds.role[seed]))
    if role is SeedRole.MIRROR:
        owners = np.flatnonzero((state.segment_seeds == seed).any(axis=1))
        return any([drop_segment_pair(state, int(s)) for s in owners.tolist()])
    seeds.alive[seed] = False
    vertex = int(seeds.vertex[seed])
    if role in (SeedRole.CHAIN, SeedRole.BOUNDARY) and winner >= 0:
        seeds.successor[seed] = winner
    if vertex >= 0:
        state.vertex_intact[vertex] = False
    return True


def conformal_vertices(state: ConstraintState) -> np.ndarray:
    """Face vertices whose segments all keep their pair and whose circle is complete.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, built by
        `mesh.voronoi_constraints.place_constraints`. Set in
        `mesh.voronoi_constraints.place_constraints`.

    Returns
    -------
    np.ndarray
        Ids of these face vertices.
    """
    if not len(state.segment_nodes):
        return np.empty(0, dtype=np.int64)
    broken = np.zeros(len(state.vertices), dtype=bool)
    loose = ~state.segment_conformal
    broken[state.segment_nodes[loose, 0]] = True
    broken[state.segment_nodes[loose, 1]] = True
    return np.flatnonzero(state.vertex_intact & ~broken & (state.degree() > 0))


# %% step 2: the seeds of the cell lines
def place_chain_seeds(state: ConstraintState, cell_lines: list[CanonicalLine]) -> None:
    """Step 2: one seed per node of the cell lines; thalwegs closer than `shared_river` share one.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, built by
        `mesh.voronoi_constraints.place_constraints`. Set in
        `mesh.voronoi_constraints.place_constraints`.
    cell_lines : list[CanonicalLine]
        Canonical lines of the `cell` families, from `mesh.voronoi_lines.canonical_lines`.
    """
    if not cell_lines:
        return
    coords = np.vstack([line.coords for line in cell_lines])
    keys = vertex_keys(coords, state.merge)
    _, first, inverse = np.unique(keys, return_index=True, return_inverse=True)
    order = np.argsort(first, kind="stable")
    rank = np.empty(first.size, dtype=np.int64)
    rank[order] = np.arange(first.size)
    by_rank = first[order]
    owner = np.repeat(np.arange(len(cell_lines)), [len(line.coords) for line in cell_lines])
    xy = coords[by_rank]
    ids = state.seeds.add(
        xy,
        SeedRole.CHAIN,
        state.h(xy),
        line=np.asarray([cell_lines[o].line_id for o in owner[by_rank]]),
        family=np.asarray([cell_lines[o].family for o in owner[by_rank]]),
        key=(0.0, np.arange(xy.shape[0]), 0.0, 0.0),
    )
    vertex_seed = ids[rank[inverse.ravel()]]
    bounds = np.cumsum([0] + [len(line.coords) for line in cell_lines])
    for k, line in enumerate(cell_lines):
        seq = vertex_seed[bounds[k] : bounds[k + 1]]
        keep = np.concatenate([[True], seq[1:] != seq[:-1]])
        state.chains.append(
            RiverChain(line=line, ids=seq[keep], own=np.ones(int(keep.sum()), bool))
        )
    _share_thalwegs(state, ids)


def _share_thalwegs(state: ConstraintState, ids: np.ndarray) -> None:
    """Merge the chain seeds that lie closer than `shared_river` of the size, along a domain chord.

    The thalweg is one line there, and two lines half a cell apart would cross their cells.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, built by
        `mesh.voronoi_constraints.place_constraints`. Set in
        `mesh.voronoi_constraints.place_constraints`.
    ids : np.ndarray
        Contiguous ids of the chain seeds just added, from `SeedTable.add`.
    """
    from scipy.spatial import cKDTree

    seeds = state.seeds
    xy = seeds.xy[ids]
    size = seeds.size[ids]
    linked = set()
    for chain in state.chains:
        local = chain.ids - ids[0]
        linked.update(
            zip(
                np.minimum(local[:-1], local[1:]).tolist(),
                np.maximum(local[:-1], local[1:]).tolist(),
                strict=True,
            )
        )
    tree = cKDTree(xy)
    share = state.pairs.shared_river
    near = tree.query_ball_point(xy, share * size)
    alive = np.ones(len(ids), dtype=bool)
    for j in range(len(ids)):
        best, best_gap = -1, math.inf
        for i in near[j]:
            if i >= j or not alive[i] or (i, j) in linked:
                continue
            gap = float(np.hypot(*(xy[i] - xy[j])))
            if gap < share * min(size[i], size[j]) and gap < best_gap:
                if chords_inside_domain(state, xy[i][None, :], xy[j][None, :]).all():
                    best, best_gap = i, gap
        if best >= 0:
            alive[j] = False
            seeds.alive[ids[j]] = False
            seeds.successor[ids[j]] = ids[best]
    for chain in state.chains:
        remap_chain(state, chain)


# %% step 3: opening the river crossings
@dataclass
class _FaceLine:
    """A face line being edited by a river crossing.

    `fixed` marks the vertices a crossing cannot absorb: shared with another
    line, on a river, on the domain boundary, or an end of an open line.

    Parameters
    ----------
    line : CanonicalLine
        Canonical face line being edited.
    points : list[np.ndarray]
        Vertices of the line, without the closing repeat.
    fixed : list[bool]
        True for a vertex a crossing cannot absorb, shared with another line, on a river, on the
        domain boundary or end of an open line.
    """

    line: CanonicalLine
    points: list[np.ndarray]
    fixed: list[bool]


def open_river_crossings(
    state: ConstraintState, face_lines: list[CanonicalLine]
) -> list[RiverCrossing]:
    """Step 3: open each river crossing of a face line into a short segment across the river.

    A river node that lies on exactly one face line (not on the boundary, not
    shared) splits its face line: the node is replaced by two new vertices one
    local size apart, at `x ± 0.5 h t̂` with `t̂` the mean unit tangent of the
    line at the node, so the river crosses the line through a face segment of
    its own. Returns the crossings found.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, built by
        `mesh.voronoi_constraints.place_constraints`. Set in
        `mesh.voronoi_constraints.place_constraints`.
    face_lines : list[CanonicalLine]
        Canonical lines of the `face` families, from `mesh.voronoi_lines.canonical_lines`. Their
        `coords` are edited in place.

    Returns
    -------
    list[RiverCrossing]
        Crossings found, not yet joined to their chains.
    """
    import shapely

    editable = []
    river_keys = _key_counts([vertex_keys(c.line.coords, state.merge) for c in state.chains])
    occurrences = _key_counts(
        [
            vertex_keys(line.coords[:-1] if line.closed else line.coords, state.merge)
            for line in face_lines
        ]
    )
    boundary = state.domain.boundary
    for line in face_lines:
        points = line.coords[:-1] if line.closed else line.coords
        keys = vertex_keys(points, state.merge).tolist()
        on_boundary = shapely.distance(shapely.points(points), boundary) <= state.boundary_tol
        fixed = [
            occurrences[key] > 1 or key in river_keys or bool(on_boundary[i])
            for i, key in enumerate(keys)
        ]
        if not line.closed:
            fixed[0] = fixed[-1] = True
        editable.append(_FaceLine(line, list(points), fixed))
    found: list[RiverCrossing] = []
    face_by_key = {}
    for index, face in enumerate(editable):
        for key in vertex_keys(np.asarray(face.points), state.merge).tolist():
            face_by_key.setdefault(key, index)
    for chain_index, chain in enumerate(state.chains):
        coords = chain.line.coords
        keys = vertex_keys(coords, state.merge).tolist()
        for pos in range(1, len(coords) - 1):
            key = keys[pos]
            if occurrences.get(key) != 1 or river_keys.get(key) != 1:
                continue
            seed = _seed_of(state, chain, coords[pos])
            if seed < 0:
                continue
            crossing = _open_crossing(
                state, editable[face_by_key[key]], key, coords[pos - 1], coords[pos + 1]
            )
            if crossing is not None:
                found.append(
                    RiverCrossing(
                        chain=chain_index,
                        seed=seed,
                        upstream_left=crossing[0],
                        end_keys=crossing[1],
                    )
                )
    for face in editable:
        points = np.asarray(face.points)
        face.line.coords = np.vstack([points, points[:1]]) if face.line.closed else points
    return found


def _seed_of(state: ConstraintState, chain: RiverChain, xy: np.ndarray) -> int:
    """The own chain seed at the vertex key of `xy`, -1 when the chain has none there.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, built by
        `mesh.voronoi_constraints.place_constraints`. Set in
        `mesh.voronoi_constraints.place_constraints`.
    chain : RiverChain
        River chain to search. Set in `mesh.voronoi_lines.open_river_crossings`.
    xy : np.ndarray
        Point (x, y) in the local frame, in m. Set in `mesh.voronoi_lines.open_river_crossings`.

    Returns
    -------
    int
        Seed id, or -1.
    """
    key = int(vertex_keys(xy, state.merge)[0])
    keys = vertex_keys(state.seeds.xy[chain.ids], state.merge)
    match = np.flatnonzero((keys == key) & chain.own)
    return int(chain.ids[match[0]]) if match.size else -1


def _open_crossing(
    state: ConstraintState, face: _FaceLine, key: int, before: np.ndarray, after: np.ndarray
) -> tuple[bool, tuple[int, int]] | None:
    """Open one crossing in `face`; returns (upstream on the left, the two new vertex keys).

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, built by
        `mesh.voronoi_constraints.place_constraints`. Set in
        `mesh.voronoi_constraints.place_constraints`.
    face : _FaceLine
        Face line to edit in place. Set in `mesh.voronoi_lines.open_river_crossings`.
    key : int
        Vertex key of the river node, from `grid.vertex_keys`.
    before : np.ndarray
        River point before the node, (x, y) in m. Set in `mesh.voronoi_lines.open_river_crossings`.
    after : np.ndarray
        River point after the node, (x, y) in m. Set in `mesh.voronoi_lines.open_river_crossings`.

    Returns
    -------
    tuple[bool, tuple[int, int]] | None
        Flag and keys of the two new vertices, None when the crossing cannot be opened.
    """
    import shapely

    points = face.points
    n = len(points)
    found = [i for i, p in enumerate(points) if int(vertex_keys(p, state.merge)[0]) == key]
    if not found:
        return None
    index = found[0]
    if not face.line.closed and index in (0, n - 1):
        return None
    if face.line.closed and n < 4:
        return None
    x = points[index]
    prev_pt, next_pt = points[(index - 1) % n], points[(index + 1) % n]
    tangent = unit_vector(x - prev_pt) + unit_vector(next_pt - x)
    if np.hypot(*tangent) == 0.0:
        return None
    tangent = unit_vector(tangent)
    side_before = cross_product_z(tangent, before - x)
    side_after = cross_product_z(tangent, after - x)
    size = float(state.h(x)[0])
    if side_before * side_after >= 0.0 or min(abs(side_before), abs(side_after)) <= REL_TOL * size:
        return None
    low, high = x - 0.5 * size * tangent, x + 0.5 * size * tangent
    if not shapely.intersects_xy(state.domain, *np.vstack([low, high]).T).all():
        return None
    removed: set[int] = set()
    for step, end, sign in ((-1, low, -1.0), (1, high, 1.0)):
        j = index
        while True:
            j = j + step
            if face.line.closed:
                j %= n
            elif not 0 <= j < n:
                return None
            if j == index:
                return None
            v = points[j]
            close = np.hypot(*(v - end)) < state.pairs.crossing_absorb * size
            inside = sign * float(np.dot(v - x, tangent)) < 0.5 * size
            if not (close or inside):
                break
            if face.fixed[j] or j in removed:
                return None
            removed.add(j)
    if face.line.closed and n - len(removed) + 1 < 3:
        return None
    new_points, new_fixed = [], []
    for i, (p, f) in enumerate(zip(points, face.fixed, strict=True)):
        if i in removed:
            continue
        if i == index:
            new_points += [low, high]
            new_fixed += [True, True]
            continue
        new_points.append(p)
        new_fixed.append(f)
    face.points, face.fixed = new_points, new_fixed
    keys = vertex_keys(np.vstack([low, high]), state.merge)
    return side_before > 0.0, (int(keys[0]), int(keys[1]))


# %% step 6: the pairs of a crossing
def join_crossing_pairs(state: ConstraintState, crossings: list[RiverCrossing]) -> None:
    """Step 6: put the pair of each crossing segment into its river chain, upstream side first.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, built by
        `mesh.voronoi_constraints.place_constraints`. Set in
        `mesh.voronoi_constraints.place_constraints`.
    crossings : list[RiverCrossing]
        Crossings to join, from `mesh.voronoi_lines.open_river_crossings`.
    """
    if not crossings:
        return
    node_of = {int(k): i for i, k in enumerate(vertex_keys(state.vertices, state.merge).tolist())}
    for crossing in crossings:
        a, b = node_of.get(crossing.end_keys[0]), node_of.get(crossing.end_keys[1])
        if a is None or b is None:
            continue
        match = np.flatnonzero((state.segment_nodes[:, 0] == a) & (state.segment_nodes[:, 1] == b))
        if not match.size:
            continue
        segment = int(match[0])
        if not state.segment_conformal[segment] or (state.segment_seeds[segment] < 0).any():
            continue
        chain = state.chains[crossing.chain]
        xy = state.seeds.xy[chain.ids]
        inside = (np.hypot(*(xy - state.vertices[a]).T) < state.radius[a] * (1.0 + REL_TOL)) | (
            np.hypot(*(xy - state.vertices[b]).T) < state.radius[b] * (1.0 + REL_TOL)
        )
        where = np.flatnonzero(inside)
        at = np.flatnonzero(chain.ids == crossing.seed)
        if not at.size or not where.size or at[0] not in where:
            continue
        lo, hi = int(where[0]), int(where[-1])
        if hi - lo + 1 != where.size or lo == 0 or hi == len(chain.ids) - 1:
            continue
        span = chain.ids[lo : hi + 1]
        if not chain.own[lo : hi + 1].all() or any(
            _count_in_chains(state, s) != 1 for s in span.tolist()
        ):
            continue
        plus, minus = state.segment_seeds[segment]
        pair = [plus, minus] if crossing.upstream_left else [minus, plus]
        crossing.before_ids, crossing.before_own = chain.ids.copy(), chain.own.copy()
        crossing.absorbed = span.copy()
        crossing.segment = segment
        crossing.active = True
        chain.ids = np.concatenate([chain.ids[:lo], pair, chain.ids[hi + 1 :]]).astype(np.int64)
        chain.own = np.concatenate([chain.own[:lo], [False, False], chain.own[hi + 1 :]])
        state.seeds.alive[span] = False
    state.crossings = crossings


def _count_in_chains(state: ConstraintState, seed: int) -> int:
    """How many chains hold the seed.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, built by
        `mesh.voronoi_constraints.place_constraints`. Set in
        `mesh.voronoi_constraints.place_constraints`.
    seed : int
        Id of a constraint seed. Set in `mesh.voronoi_lines.join_crossing_pairs`.

    Returns
    -------
    int
        Total number of occurrences in all chains.
    """
    return sum(int(np.count_nonzero(chain.ids == seed)) for chain in state.chains)
