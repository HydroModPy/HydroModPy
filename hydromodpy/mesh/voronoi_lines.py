"""The first half of the constraint seeds of the generated Voronoi mesh.

The local frame, the size sampler, the canonical face lines, the seed table, the river chains
and their crossings. `voronoi_constraints.py` adds the face lines, the mirror seeds, the
conflicts and the boundary seeds on top of the state built here.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import IntEnum

import numpy as np

from hydromodpy.grid import vertex_keys
from hydromodpy.mesh.plan import LineFamily, SizeField, sample

ORIGIN_STEP_M = 1000.0
"""The origin of the local frame is a multiple of this length [m]."""


@dataclass(frozen=True)
class LocalFrame:
    """A translation of the world frame: `local = world - origin`."""

    origin: tuple[float, float]

    def to_local(self, value):
        """Points (n, 2) or a shapely geometry moved to the local frame."""
        return self._shift(value, -np.asarray(self.origin, dtype=np.float64))

    def to_world(self, value):
        """Points (n, 2) or a shapely geometry moved back to the world frame."""
        return self._shift(value, np.asarray(self.origin, dtype=np.float64))

    @staticmethod
    def _shift(value, delta: np.ndarray):
        import shapely

        if isinstance(value, np.ndarray):
            return value + delta
        return shapely.transform(value, lambda xy: xy + delta)


def local_frame(domain) -> LocalFrame:
    """The frame centred on the multiple of 1 km nearest the centre of the domain box."""
    xmin, ymin, xmax, ymax = domain.bounds
    x = round(0.5 * (xmin + xmax) / ORIGIN_STEP_M) * ORIGIN_STEP_M
    y = round(0.5 * (ymin + ymax) / ORIGIN_STEP_M) * ORIGIN_STEP_M
    return LocalFrame((float(x), float(y)))


class SizeSampler:
    """The target cell size [m] at local points, bilinear on the size field grid."""

    def __init__(self, field: SizeField, frame: LocalFrame) -> None:
        self.field = field
        self.frame = frame
        self.h_min = float(field.values.min())
        self.h_max = float(field.values.max())

    def __call__(self, xy: np.ndarray) -> np.ndarray:
        """Size [m] at local points (n, 2)."""
        return sample(self.field, self.frame.to_world(np.reshape(xy, (-1, 2))))

    def pixel_centres(self) -> tuple[np.ndarray, float]:
        """Local centres of the field pixels, row 0 north, and one pixel area."""
        grid = self.field.grid
        x = grid.xmin + (np.arange(grid.ncol) + 0.5) * grid.dx
        y = grid.ymax - (np.arange(grid.nrow) + 0.5) * grid.dy
        gx, gy = np.meshgrid(x, y)
        world = np.column_stack([gx.ravel(), gy.ravel()])
        return self.frame.to_local(world), grid.dx * grid.dy


FACE_PRIORITY = ("lakes", "barriers", "geology", "watershed_boundary")
"""Face families from the highest priority to the lowest; a family
not named here comes after them, by name. A river wins over the others,
except a barrier or a lake shore (``RIVER_PROOF_FAMILIES``). A barrier outranks
a geology contact: a barrier segment that yields leaves a cell across the
barrier."""


def family_sort_key(spec: LineFamily) -> tuple[int, int, str]:
    """Cell families first, by name; face families by priority, then by name."""
    if spec.intent == "cell":
        return (0, 0, spec.name)
    if spec.name in FACE_PRIORITY:
        return (1, FACE_PRIORITY.index(spec.name), "")
    return (1, len(FACE_PRIORITY), spec.name)


@dataclass
class CanonicalLine:
    """One canonical line of the request, in the local frame."""

    gid: int
    family: int
    coords: np.ndarray
    closed: bool
    zone_left: int
    zone_right: int
    source: np.ndarray = field(default_factory=lambda: np.empty((0, 2)))

    def __post_init__(self) -> None:
        """Keep the coordinates as given: a crossing rewrites ``coords``, not ``source``."""
        if not len(self.source):
            self.source = self.coords.copy()


@dataclass(frozen=True)
class SharedStretch:
    """A stretch of a face line of family ``family`` that runs on line ``owner``."""

    family: int
    owner: int
    coords: np.ndarray


def _line_key(coords: np.ndarray) -> tuple[float, ...]:
    """Sort key of a line: first vertex, last vertex, length, then every coordinate."""
    length = float(np.hypot(*np.diff(coords, axis=0).T).sum())
    head = np.round([*coords[0], *coords[-1], length], 6).tolist()
    return (*head, *coords.ravel().tolist())


def canonical_lines(
    specs: Sequence[LineFamily],
    frame: LocalFrame,
    domain: object,
    tol: float,
    zone_names: tuple[str, ...],
) -> tuple[list[CanonicalLine], list[SharedStretch], tuple[str, ...]]:
    """Every line in the local frame, families in priority order, lines sorted in each."""
    import shapely

    boundary = domain.boundary
    lines: list[CanonicalLine] = []
    shared: list[SharedStretch] = []
    segment_owner: dict[tuple[int, int], int] = {}
    notes: list[str] = []
    for index, spec in enumerate(specs):
        entries = []
        for k, line in enumerate(spec.lines):
            coords = shapely.get_coordinates(frame.to_local(line))
            left = zone_names.index(spec.zone_left[k]) if spec.zone_left else -1
            right = zone_names.index(spec.zone_right[k]) if spec.zone_right else -1
            closed = bool(spec.closed and np.array_equal(coords[0], coords[-1]))
            entries.append((_line_key(coords), coords, closed, left, right))
        entries.sort(key=lambda entry: entry[0])
        removed = 0.0
        for _, coords, closed, left, right in entries:
            pieces = [(coords, closed)]
            if spec.intent == "face":
                pieces, gone = _off_boundary(coords, closed, boundary, tol)
                removed += gone
            for piece, piece_closed in pieces:
                if spec.intent == "cell":
                    lines.append(CanonicalLine(len(lines), index, piece, piece_closed, left, right))
                    continue
                for owner, run, run_closed in _own_runs(piece, piece_closed, segment_owner):
                    if owner >= 0:
                        shared.append(SharedStretch(index, owner, run))
                        continue
                    lines.append(CanonicalLine(len(lines), index, run, run_closed, left, right))
                    _claim_segments(segment_owner, run, len(lines) - 1)
        if removed > 0.0:
            notes.append(
                f"{spec.name}: {removed:.1f} m of face line along the domain boundary "
                "left to the boundary"
            )
    return lines, shared, tuple(notes)


def _segment_keys(coords: np.ndarray) -> list[tuple[int, int]]:
    """The node keys of each segment, smaller first: one key pair per undirected segment."""
    keys = vertex_keys(coords).tolist()
    return [(min(a, b), max(a, b)) for a, b in zip(keys[:-1], keys[1:], strict=True)]


def _claim_segments(
    segment_owner: dict[tuple[int, int], int], coords: np.ndarray, gid: int
) -> None:
    """Record the segments of line *gid*, so a later face line leaves them to it."""
    for pair in _segment_keys(coords):
        segment_owner.setdefault(pair, gid)


def _own_runs(
    coords: np.ndarray, closed: bool, segment_owner: dict[tuple[int, int], int]
) -> list[tuple[int, np.ndarray, bool]]:
    """The runs of a face line: ``(owner, coords, closed)``, owner ``-1`` where it is its own."""
    owner = np.asarray(
        [segment_owner.get(pair, -1) for pair in _segment_keys(coords)], dtype=np.int64
    )
    if (owner < 0).all():
        return [(-1, coords, closed)]
    count = owner.size
    order = np.arange(count)
    if closed:
        starts = np.flatnonzero(owner != np.roll(owner, 1))
        order = np.roll(order, -int(starts[0])) if starts.size else order
    runs: list[tuple[int, list[int]]] = []
    for k in order.tolist():
        if runs and runs[-1][0] == owner[k]:
            runs[-1][1].append(k)
        else:
            runs.append((int(owner[k]), [k]))
    return [(gid, np.vstack([coords[run], coords[run[-1] + 1]]), False) for gid, run in runs]


def _off_boundary(
    coords: np.ndarray, closed: bool, boundary: object, tol: float
) -> tuple[list[tuple[np.ndarray, bool]], float]:
    """The runs of a line off the domain boundary, and the length removed."""
    import shapely

    start, stop = coords[:-1], coords[1:]
    probe = np.vstack([start, stop, 0.5 * (start + stop)])
    near = shapely.distance(shapely.points(probe), boundary) <= tol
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


CIRCLE_SHRINK = 1.0e-9
"""Definition 2 tests the open disk (Berge's ball) ``R_v (1 - CIRCLE_SHRINK)``: the sphere seeds
lie on its edge."""

LOST_BY_MERGE = 1
"""A segment lost its pair in a Berge fusion of its circles."""

LOST_BY_CONFLICT = 2
"""A segment lost its pair to another seed in a conflict (QA ``yielded_segments``)."""


class SeedRole(IntEnum):
    """What a constraint seed is for."""

    CHAIN = 0
    MIRROR = 1
    FREE_END = 2
    BOUNDARY = 3


class _Seeds:
    """Seeds as they are placed; removed ones stay with ``alive`` false."""

    def __init__(self) -> None:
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
        sort: np.ndarray,
        vertex: np.ndarray | int = -1,
    ) -> np.ndarray:
        """Append seeds and return their ids."""
        points = np.asarray(xy, dtype=float).reshape(-1, 2)
        n = len(points)
        first = len(self.xy)
        self.xy = np.vstack([self.xy, points])
        self.role = np.concatenate([self.role, np.full(n, int(role), dtype=np.int8)])
        self.line = np.concatenate([self.line, np.broadcast_to(line, n).astype(np.int64)])
        self.vertex = np.concatenate([self.vertex, np.broadcast_to(vertex, n).astype(np.int64)])
        self.family = np.concatenate([self.family, np.broadcast_to(family, n).astype(np.int64)])
        self.size = np.concatenate([self.size, np.asarray(size, dtype=float).reshape(n)])
        self.sort = np.vstack([self.sort, np.asarray(sort, dtype=float).reshape(n, 4)])
        self.alive = np.concatenate([self.alive, np.ones(n, dtype=bool)])
        self.successor = np.concatenate(
            [self.successor, np.arange(first, first + n, dtype=np.int64)]
        )
        return np.arange(first, first + n, dtype=np.int64)

    def resolved(self, ids: np.ndarray) -> np.ndarray:
        """Follow the replacements of dropped chain seeds to the seed that took their cell."""
        out = np.asarray(ids, dtype=np.int64)
        while True:
            nxt = self.successor[out]
            if np.array_equal(nxt, out):
                return out
            out = nxt


@dataclass
class RiverChain:
    """The seeds of one cell line; ``own`` marks the seeds that are vertices of the line."""

    line: CanonicalLine
    ids: np.ndarray
    own: np.ndarray


@dataclass
class RiverCrossing:
    """A river through a face line: the river, its vertex, the new face segment ends."""

    chain: int
    seed: int
    upstream_left: bool
    keys: tuple[int, int]
    segment: int = -1
    active: bool = False
    before_ids: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int64))
    before_own: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=bool))
    removed: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int64))


@dataclass
class ConstraintState:
    """The working state of the constraint stage."""

    domain: object
    tol: float
    h: SizeSampler
    family_names: tuple[str, ...]
    cover: object = field(init=False)
    lines: list[CanonicalLine] = field(default_factory=list)
    seeds: _Seeds = field(default_factory=_Seeds)
    chains: list[RiverChain] = field(default_factory=list)
    shared_cells: int = 0
    vertices: np.ndarray = field(default_factory=lambda: np.empty((0, 2)))
    radius: np.ndarray = field(default_factory=lambda: np.empty(0))
    shrunk: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=bool))
    vertex_ok: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=bool))
    free_end_seed: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int64))
    seg_nodes: np.ndarray = field(default_factory=lambda: np.empty((0, 2), dtype=np.int64))
    seg_line: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int64))
    seg_index: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int64))
    seg_family: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int64))
    seg_length: np.ndarray = field(default_factory=lambda: np.empty(0))
    conformal: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=bool))
    reason: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int8))
    segment_seeds: np.ndarray = field(default_factory=lambda: np.empty((0, 2), dtype=np.int64))
    crossings: list[RiverCrossing] = field(default_factory=list)
    end_vertices: list[int] = field(default_factory=list)
    shared: list[SharedStretch] = field(default_factory=list)
    shared_segment: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int64))
    shared_family: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int64))
    shared_reversed: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=bool))
    ring_areas: dict[int, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """The domain widened by the boundary tolerance, for the chord tests."""
        import shapely

        self.cover = self.domain.buffer(self.tol)
        shapely.prepare(self.cover)

    def incident(self, vertex: int) -> np.ndarray:
        """The segments of one face vertex."""
        return np.flatnonzero((self.seg_nodes[:, 0] == vertex) | (self.seg_nodes[:, 1] == vertex))

    def degree(self) -> np.ndarray:
        """Number of face segments at each face vertex."""
        return np.bincount(self.seg_nodes.ravel(), minlength=len(self.vertices))

    def crossing_of(self, segment: int) -> RiverCrossing | None:
        """The active crossing a face segment carries, if any."""
        return next((c for c in self.crossings if c.active and c.segment == segment), None)


def chords_inside_domain(state: ConstraintState, start: np.ndarray, stop: np.ndarray) -> np.ndarray:
    """Whether each chord ``start[i] -> stop[i]`` lies in the domain."""
    import shapely

    chords = shapely.linestrings(np.stack([start, stop], axis=1))
    return shapely.covers(state.cover, chords)


def remap_chain(state: ConstraintState, chain: RiverChain) -> None:
    """Map the chain on the seeds that hold its cells, without removed seeds or repeats."""
    resolved = state.seeds.resolved(chain.ids)
    own = chain.own & (resolved == chain.ids)
    alive = state.seeds.alive[resolved]
    resolved, own = resolved[alive], own[alive]
    keep = np.concatenate([[True], resolved[1:] != resolved[:-1]])[: resolved.size]
    chain.ids, chain.own = resolved[keep], own[keep]


def unit_vector(vector: np.ndarray) -> np.ndarray:
    """The vector over its length."""
    return vector / np.hypot(*vector)


def cross_product_z(a: np.ndarray, b: np.ndarray) -> float:
    """z of the cross product of two plane vectors."""
    return float(a[0] * b[1] - a[1] * b[0])


def _undo_crossing(state: ConstraintState, crossing: RiverCrossing) -> None:
    """Give the river its own seeds back; the crossing segment then yields to them."""
    chain = state.chains[crossing.chain]
    chain.ids, chain.own = crossing.before_ids, crossing.before_own
    state.seeds.alive[crossing.removed] = True
    crossing.active = False


def drop_segment_pair(state: ConstraintState, segment: int, reason: int) -> bool:
    """A segment loses its pair (a shared sector seed stays for its other segment)."""
    crossing = state.crossing_of(segment)
    if crossing is not None:
        _undo_crossing(state, crossing)
    changed = bool(state.conformal[segment])
    if state.conformal[segment]:
        state.conformal[segment] = False
        state.reason[segment] = reason
    for side in (0, 1):
        seed = int(state.segment_seeds[segment, side])
        if seed < 0:
            continue
        state.segment_seeds[segment, side] = -1
        changed = True
        if not (state.segment_seeds == seed).any():
            state.seeds.alive[seed] = False
    return changed


def remove_seed(state: ConstraintState, seed: int, winner: int, reason: int) -> bool:
    """Remove one constraint seed after a conflict; a chain seed hands its cell to *winner*."""
    seeds = state.seeds
    role = SeedRole(int(seeds.role[seed]))
    if role is SeedRole.MIRROR:
        owners = np.flatnonzero((state.segment_seeds == seed).any(axis=1))
        return any([drop_segment_pair(state, int(s), reason) for s in owners.tolist()])
    seeds.alive[seed] = False
    vertex = int(seeds.vertex[seed])
    if role in (SeedRole.CHAIN, SeedRole.BOUNDARY) and winner >= 0:
        seeds.successor[seed] = winner
    if vertex >= 0:
        state.vertex_ok[vertex] = False
        if role is SeedRole.FREE_END:
            state.free_end_seed[vertex] = -1
    return True


def conformal_vertices(state: ConstraintState) -> np.ndarray:
    """Face vertices whose segments all keep their pair and whose sphere is complete."""
    if not len(state.seg_nodes):
        return np.empty(0, dtype=np.int64)
    broken = np.zeros(len(state.vertices), dtype=bool)
    loose = ~state.conformal
    broken[state.seg_nodes[loose, 0]] = True
    broken[state.seg_nodes[loose, 1]] = True
    return np.flatnonzero(state.vertex_ok & ~broken & (state.degree() > 0))


THALWEG_SHARE = 0.5
"""Two chain seeds of different lines closer than this share of the smaller size share a cell."""

CROSSING_ABSORB_SHARE = 0.4
"""Face vertices closer than this share of the local size to a crossing end are absorbed."""


def place_chain_seeds(state: ConstraintState, cell_lines: list[CanonicalLine]) -> None:
    """One seed per node of the cell lines; thalwegs closer than half a cell share one."""
    if not cell_lines:
        return
    coords = np.vstack([line.coords for line in cell_lines])
    keys = vertex_keys(coords)
    _, first, inverse = np.unique(keys, return_index=True, return_inverse=True)
    rank = np.empty(first.size, dtype=np.int64)
    rank[np.argsort(first, kind="stable")] = np.arange(first.size)
    by_rank = first[np.argsort(first, kind="stable")]
    owner = np.repeat(np.arange(len(cell_lines)), [len(line.coords) for line in cell_lines])
    xy = coords[by_rank]
    ids = state.seeds.add(
        xy,
        SeedRole.CHAIN,
        state.h(xy),
        line=np.asarray([cell_lines[o].gid for o in owner[by_rank]]),
        family=np.asarray([cell_lines[o].family for o in owner[by_rank]]),
        sort=np.column_stack(
            [np.zeros(xy.shape[0]), np.arange(xy.shape[0]), np.zeros((len(xy), 2))]
        ),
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
    """Drop the later of two chain seeds of different lines closer than half a cell."""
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
    near = tree.query_ball_point(xy, THALWEG_SHARE * size)
    alive = np.ones(len(ids), dtype=bool)
    for j in range(len(ids)):
        best, best_gap = -1, math.inf
        for i in near[j]:
            if i >= j or not alive[i] or (i, j) in linked:
                continue
            gap = float(np.hypot(*(xy[i] - xy[j])))
            if gap < THALWEG_SHARE * min(size[i], size[j]) and gap < best_gap:
                if chords_inside_domain(state, xy[i][None, :], xy[j][None, :]).all():
                    best, best_gap = i, gap
        if best >= 0:
            alive[j] = False
            seeds.alive[ids[j]] = False
            seeds.successor[ids[j]] = ids[best]
            state.shared_cells += 1
    for chain in state.chains:
        remap_chain(state, chain)


@dataclass
class _FaceLine:
    """A face line being edited: its vertices (no closing repeat) and which are fixed."""

    line: CanonicalLine
    points: list[np.ndarray]
    fixed: list[bool]


def open_river_crossings(
    state: ConstraintState, face_lines: list[CanonicalLine]
) -> list[RiverCrossing]:
    """Open each river crossing of a face line into a short segment across the river."""
    import shapely

    editable = []
    river_keys: dict[int, int] = {}
    for chain in state.chains:
        for key in vertex_keys(chain.line.coords).tolist():
            river_keys[key] = river_keys.get(key, 0) + 1
    occurrences: dict[int, int] = {}
    for line in face_lines:
        points = line.coords[:-1] if line.closed else line.coords
        for key in vertex_keys(points).tolist():
            occurrences[key] = occurrences.get(key, 0) + 1
    boundary = state.domain.boundary
    for line in face_lines:
        points = line.coords[:-1] if line.closed else line.coords
        keys = vertex_keys(points).tolist()
        on_boundary = shapely.distance(shapely.points(points), boundary) <= state.tol
        fixed = [
            occurrences[key] > 1 or key in river_keys or bool(on_boundary[i])
            for i, key in enumerate(keys)
        ]
        if not line.closed:
            fixed[0] = fixed[-1] = True
        editable.append(_FaceLine(line, list(points), fixed))
    found: list[RiverCrossing] = []
    face_by_key: dict[int, int] = {}
    for index, face in enumerate(editable):
        for key in vertex_keys(np.asarray(face.points)).tolist():
            face_by_key.setdefault(key, index)
    for chain_index, chain in enumerate(state.chains):
        coords = chain.line.coords
        keys = vertex_keys(coords).tolist()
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
                        chain=chain_index, seed=seed, upstream_left=crossing[0], keys=crossing[1]
                    )
                )
    for face in editable:
        points = np.asarray(face.points)
        face.line.coords = np.vstack([points, points[:1]]) if face.line.closed else points
    return found


def _seed_of(state: ConstraintState, chain: RiverChain, xy: np.ndarray) -> int:
    """The seed of a vertex of a chain line, ``-1`` when the vertex lost its seed."""
    key = int(vertex_keys(xy)[0])
    keys = vertex_keys(state.seeds.xy[chain.ids])
    match = np.flatnonzero((keys == key) & chain.own)
    return int(chain.ids[match[0]]) if match.size else -1


def _open_crossing(
    state: ConstraintState, face: _FaceLine, key: int, before: np.ndarray, after: np.ndarray
) -> tuple[bool, tuple[int, int]] | None:
    """Replace the crossing vertex of *face* by two ends across the river, or ``None``."""
    import shapely

    points = face.points
    n = len(points)
    found = [i for i, p in enumerate(points) if int(vertex_keys(p)[0]) == key]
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
    if side_before * side_after >= 0.0 or min(abs(side_before), abs(side_after)) <= 1.0e-9 * size:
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
            close = np.hypot(*(v - end)) < CROSSING_ABSORB_SHARE * size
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
    keys = vertex_keys(np.vstack([low, high]))
    return side_before > 0.0, (int(keys[0]), int(keys[1]))


def join_crossing_pairs(state: ConstraintState, crossings: list[RiverCrossing]) -> None:
    """Put the pair of each crossing segment into its river chain, upstream side first."""
    if not crossings:
        return
    node_of = {int(k): i for i, k in enumerate(vertex_keys(state.vertices).tolist())}
    for crossing in crossings:
        a, b = node_of.get(crossing.keys[0]), node_of.get(crossing.keys[1])
        if a is None or b is None:
            continue
        match = np.flatnonzero((state.seg_nodes[:, 0] == a) & (state.seg_nodes[:, 1] == b))
        if not match.size:
            continue
        segment = int(match[0])
        if not state.conformal[segment] or (state.segment_seeds[segment] < 0).any():
            continue
        chain = state.chains[crossing.chain]
        xy = state.seeds.xy[chain.ids]
        inside = (np.hypot(*(xy - state.vertices[a]).T) < state.radius[a] * (1.0 + 1.0e-9)) | (
            np.hypot(*(xy - state.vertices[b]).T) < state.radius[b] * (1.0 + 1.0e-9)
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
        crossing.removed = span.copy()
        crossing.segment = segment
        crossing.active = True
        chain.ids = np.concatenate([chain.ids[:lo], pair, chain.ids[hi + 1 :]]).astype(np.int64)
        chain.own = np.concatenate([chain.own[:lo], [False, False], chain.own[hi + 1 :]])
        state.seeds.alive[span] = False
    state.crossings = crossings


def _count_in_chains(state: ConstraintState, seed: int) -> int:
    """How many chain entries hold *seed*."""
    return sum(int(np.count_nonzero(chain.ids == seed)) for chain in state.chains)
