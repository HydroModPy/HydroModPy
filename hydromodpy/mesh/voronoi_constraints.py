"""The constraint seeds of the generated Voronoi mesh, read only by `voronoi.py`, the second half of them (the first is `voronoi_lines.py`).

The constraint seeds are fixed before the free seeds are drawn and never move in Lloyd.
They are, in canonical order (the rank of a seed is its cell id):

1. chain seeds: every vertex of a `cell` family line (rivers), one seed per shared node,
   two thalwegs closer than half a cell share a seed;
2. face seeds, line by line: the mirror pair of each segment of a `face` family line
   (Berge 2019), then the tip of a free end and the two seeds of a line end on the domain
   boundary;
3. boundary seeds along each domain ring, between its corners and its fixed nodes, at the
   local size.

A face segment keeps its pair while Berge's definition 2 holds at both its ends: no other
seed inside the circle of the vertex. A segment that cannot (an acute sector, a river, the
boundary, a family of higher priority in the way) yields: its pair is removed and the cells
around it are mixed. A barrier or a lake shore does not yield to a river, the river passes
through the cell of one of its mirror seeds. Where a river crosses a contact, the river
wins: the crossing vertex becomes a short segment whose pair joins the river chain. A face
line that runs on the segments of an earlier face line (a lake cutoff wall along the lake
shore) leaves that stretch to it. Every step works in the local frame of the mesh, a
translation of the world frame that keeps the digits Qhull and GEOS would lose on Lambert-93
coordinates.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

from hydromodpy.grid import Chain, polygon_rings, vertex_keys
from hydromodpy.mesh.linework import positions_at_local_size
from hydromodpy.mesh.plan import BARRIERS, LineFamily
from hydromodpy.mesh.voronoi_lines import (
    CIRCLE_SHRINK,
    LOST_BY_CONFLICT,
    LOST_BY_MERGE,
    CanonicalLine,
    ConstraintState,
    RiverChain,
    SeedRole,
    canonical_lines,
    chords_inside_domain,
    conformal_vertices,
    cross_product_z,
    drop_segment_pair,
    family_sort_key,
    join_crossing_pairs,
    open_river_crossings,
    place_chain_seeds,
    remap_chain,
    remove_seed,
    unit_vector,
)


def build_face_graph(state: ConstraintState, face_lines: list[CanonicalLine]) -> None:
    """Vertices (one per millimeter key) and oriented segments of every face line."""
    if not face_lines:
        state.segment_seeds = np.empty((0, 2), dtype=np.int64)
        return
    coords = np.vstack([line.coords for line in face_lines])
    keys = vertex_keys(coords)
    _, first, inverse = np.unique(keys, return_index=True, return_inverse=True)
    order = np.argsort(first, kind="stable")
    rank = np.empty(first.size, dtype=np.int64)
    rank[order] = np.arange(first.size)
    node = rank[inverse.ravel()]
    state.vertices = coords[first[order]]
    starts, stops, lines, index = [], [], [], []
    offset = 0
    for line in face_lines:
        ids = node[offset : offset + len(line.coords)]
        offset += len(line.coords)
        keep = ids[:-1] != ids[1:]
        starts.append(ids[:-1][keep])
        stops.append(ids[1:][keep])
        lines.append(np.full(int(keep.sum()), line.gid))
        index.append(np.flatnonzero(keep))
    state.seg_nodes = np.column_stack([np.concatenate(starts), np.concatenate(stops)])
    state.seg_line = np.concatenate(lines).astype(np.int64)
    state.seg_index = np.concatenate(index).astype(np.int64)
    by_gid = {line.gid: line for line in state.lines}
    state.seg_family = np.asarray(
        [by_gid[g].family for g in state.seg_line.tolist()], dtype=np.int64
    )
    step = state.vertices[state.seg_nodes[:, 1]] - state.vertices[state.seg_nodes[:, 0]]
    state.seg_length = np.hypot(step[:, 0], step[:, 1])
    n_seg = len(state.seg_nodes)
    state.conformal = np.ones(n_seg, dtype=bool)
    state.reason = np.zeros(n_seg, dtype=np.int8)
    state.segment_seeds = np.full((n_seg, 2), -1, dtype=np.int64)
    n_vertices = len(state.vertices)
    state.vertex_ok = np.ones(n_vertices, dtype=bool)
    state.free_end_seed = np.full(n_vertices, -1, dtype=np.int64)


def locate_shared_segments(state: ConstraintState) -> None:
    """The segments of each shared stretch, found on its owner line after the crossings."""
    if not state.shared or not len(state.seg_nodes):
        return
    by_gid = {line.gid: line for line in state.lines}
    node_of = {int(key): i for i, key in enumerate(vertex_keys(state.vertices).tolist())}
    segment_of = {(int(a), int(b)): k for k, (a, b) in enumerate(state.seg_nodes.tolist())}
    segments, families, reversed_ = [], [], []
    for stretch in state.shared:
        owner = by_gid[stretch.owner]
        coords = owner.coords[:-1] if owner.closed else owner.coords
        path = _owner_path(coords, stretch.coords, owner.closed)
        nodes = [node_of[int(key)] for key in vertex_keys(coords[path]).tolist()]
        for a, b in zip(nodes[:-1], nodes[1:], strict=True):
            forward = segment_of.get((a, b), -1)
            segment = forward if forward >= 0 else segment_of.get((b, a), -1)
            if segment < 0:
                continue
            segments.append(segment)
            families.append(stretch.family)
            reversed_.append(forward < 0)
    state.shared_segment = np.asarray(segments, dtype=np.int64)
    state.shared_family = np.asarray(families, dtype=np.int64)
    state.shared_reversed = np.asarray(reversed_, dtype=bool)


def _owner_path(coords: np.ndarray, stretch: np.ndarray, closed: bool) -> np.ndarray:
    """Indices of the owner vertices from the start of *stretch* to its end."""
    import shapely

    first = int(np.argmin(np.hypot(*(coords - stretch[0]).T)))
    last = int(np.argmin(np.hypot(*(coords - stretch[-1]).T)))
    n = len(coords)
    if not closed:
        step = 1 if last >= first else -1
        return np.arange(first, last + step, step)
    forward = (first + np.arange((last - first) % n + 1)) % n
    backward = (first - np.arange((first - last) % n + 1)) % n
    line = shapely.LineString(stretch)
    gap = [
        float(shapely.distance(shapely.points(coords[path]), line).max())
        for path in (forward, backward)
    ]
    return forward if gap[0] <= gap[1] else backward


def place_mirror_seeds(state: ConstraintState) -> None:
    """Radii, sector rules, then the pairs of the segments that keep them and the tips."""
    if not len(state.seg_nodes):
        state.radius = np.empty(0)
        state.shrunk = np.empty(0, dtype=bool)
        return
    nodes, length = state.seg_nodes, state.seg_length
    start_radius = initial_radii(len(state.vertices), nodes, length)
    radius, _ = enforce_eq1(start_radius, nodes, length)
    sectors = _Sectors.of(state.vertices, nodes)
    shared = _resolve_sectors(state, sectors, radius)
    state.radius = radius
    state.shrunk = radius < start_radius
    plus, minus, _, ok = pair_seeds(
        state.vertices[nodes[:, 0]],
        state.vertices[nodes[:, 1]],
        radius[nodes[:, 0]],
        radius[nodes[:, 1]],
    )
    _merge(state, np.flatnonzero(~ok))
    for q, owners in shared:
        if not all(state.conformal[s] for s, _ in owners):
            continue
        seed = _add_face_seeds(state, q[None, :], np.asarray([owners[0][0]]), owners[0][1])[0]
        for segment, side in owners:
            state.segment_seeds[segment, side] = seed
    for side, points in ((0, plus), (1, minus)):
        missing = np.flatnonzero(state.conformal & (state.segment_seeds[:, side] < 0))
        if not missing.size:
            continue
        state.segment_seeds[missing, side] = _add_face_seeds(state, points[missing], missing, side)
    _place_free_end_seeds(state)


def _add_face_seeds(
    state: ConstraintState, xy: np.ndarray, segments: np.ndarray, side: int
) -> np.ndarray:
    """Mirror seeds of *segments* on one side, sorted by line, segment, side."""
    sort = np.column_stack(
        [
            np.ones(len(segments)),
            state.seg_line[segments],
            np.zeros(len(segments)),
            2.0 * state.seg_index[segments] + side,
        ]
    )
    return state.seeds.add(
        xy,
        SeedRole.MIRROR,
        state.h(xy),
        line=state.seg_line[segments],
        family=state.seg_family[segments],
        sort=sort,
    )


@dataclass(frozen=True)
class _Sectors:
    """The angular sectors at the face vertices of degree two or more."""

    node: np.ndarray
    other: np.ndarray
    segment: np.ndarray
    outgoing: np.ndarray
    theta: np.ndarray
    first: np.ndarray
    second: np.ndarray
    phi: np.ndarray

    @classmethod
    def of(cls, vertices: np.ndarray, nodes: np.ndarray) -> _Sectors:
        """Half-edges sorted by angle around each vertex, and the sectors between them."""
        n_seg = len(nodes)
        node = np.concatenate([nodes[:, 0], nodes[:, 1]])
        other = np.concatenate([nodes[:, 1], nodes[:, 0]])
        segment = np.concatenate([np.arange(n_seg), np.arange(n_seg)])
        outgoing = np.concatenate([np.ones(n_seg, bool), np.zeros(n_seg, bool)])
        step = vertices[other] - vertices[node]
        theta = np.arctan2(step[:, 1], step[:, 0])
        order = np.lexsort((theta, node))
        sorted_node = node[order]
        starts = np.flatnonzero(np.concatenate([[True], sorted_node[1:] != sorted_node[:-1]]))
        counts = np.diff(np.concatenate([starts, [len(order)]]))
        group_start = np.repeat(starts, counts)
        group_size = np.repeat(counts, counts)
        position = np.arange(len(order)) - group_start
        following = order[group_start + (position + 1) % group_size]
        multi = group_size >= 2
        first, second = order[multi], following[multi]
        phi = np.mod(theta[second] - theta[first], 2.0 * np.pi)
        return cls(node, other, segment, outgoing, theta, first, second, phi)

    def facing(
        self, radius: np.ndarray, along: np.ndarray, length: np.ndarray
    ) -> tuple[np.ndarray, ...]:
        """For each sector: the side of each segment facing it and the seed angles there."""
        first, second = self.first, self.second
        side_first = np.where(self.outgoing[first], 0, 1)
        side_second = np.where(self.outgoing[second], 1, 0)
        at_first = np.where(
            self.outgoing[first],
            along[self.segment[first]],
            length[self.segment[first]] - along[self.segment[first]],
        )
        at_second = np.where(
            self.outgoing[second],
            along[self.segment[second]],
            length[self.segment[second]] - along[self.segment[second]],
        )
        vertex_radius = radius[self.node[first]]
        return (
            side_first,
            side_second,
            seed_angle(at_first, vertex_radius),
            seed_angle(at_second, vertex_radius),
        )


def _resolve_sectors(
    state: ConstraintState, sectors: _Sectors, radius: np.ndarray
) -> list[tuple[np.ndarray, list[tuple[int, int]]]]:
    """Keep, share or merge the seeds of every sector; adjusts *radius* in place."""
    vertices, nodes, length = state.vertices, state.seg_nodes, state.seg_length
    if not len(sectors.first):
        return []
    _, _, along, _ = pair_seeds(
        vertices[nodes[:, 0]], vertices[nodes[:, 1]], radius[nodes[:, 0]], radius[nodes[:, 1]]
    )
    side_first, side_second, beta_first, beta_second = sectors.facing(radius, along, length)
    phi = sectors.phi
    keep = beta_first + beta_second <= phi - SECTOR_MARGIN_RAD
    seg_first, seg_second = sectors.segment[sectors.first], sectors.segment[sectors.second]
    vertex = sectors.node[sectors.first]
    shortest = np.minimum(length[seg_first], length[seg_second])
    merge = ~keep & (radius[vertex] * np.sin(0.5 * phi) < MERGE_SHARE * shortest)
    _merge(state, np.concatenate([seg_first[merge], seg_second[merge]]))
    assigned: dict[int, float] = {}
    candidates = []
    for k in np.flatnonzero(~keep & ~merge).tolist():
        v = int(vertex[k])
        angle = sectors.theta[sectors.first[k]] + 0.5 * phi[k]
        q = vertices[v] + radius[v] * np.array([math.cos(angle), math.sin(angle)])
        far = (int(sectors.other[sectors.first[k]]), int(sectors.other[sectors.second[k]]))
        wanted = [float(np.hypot(*(q - vertices[w]))) for w in far]
        clash = far[0] == far[1] or any(
            w in assigned and abs(assigned[w] - r) > 1.0e-9 * r
            for w, r in zip(far, wanted, strict=True)
        )
        if clash:
            _merge(state, np.asarray([seg_first[k], seg_second[k]]))
            continue
        assigned.update(zip(far, wanted, strict=True))
        candidates.append((k, v, q))
    for w, r in assigned.items():
        radius[w] = r
    plus, minus, along, ok = pair_seeds(
        vertices[nodes[:, 0]], vertices[nodes[:, 1]], radius[nodes[:, 0]], radius[nodes[:, 1]]
    )
    pairs = np.stack([plus, minus], axis=1)
    shared = []
    used: set[tuple[int, int]] = set()
    for k, v, q in candidates:
        owners = [
            (int(seg_first[k]), int(side_first[k])),
            (int(seg_second[k]), int(side_second[k])),
        ]
        gap = max(float(np.hypot(*(pairs[s, side] - q))) for s, side in owners)
        if (
            gap > 1.0e-9 * radius[v]
            or not all(ok[s] for s, _ in owners)
            or any(o in used for o in owners)
        ):
            _merge(state, np.asarray([s for s, _ in owners]))
            continue
        used.update(owners)
        shared.append((q, owners))
    side_first, side_second, beta_first, beta_second = sectors.facing(radius, along, length)
    late = keep & (beta_first + beta_second > phi - SECTOR_MARGIN_RAD)
    _merge(state, np.concatenate([seg_first[late], seg_second[late]]))
    return shared


def _merge(state: ConstraintState, segments: np.ndarray) -> None:
    """Berge fusion: the segments lose their pairs, their cells become mixed."""
    for segment in np.unique(np.asarray(segments, dtype=np.int64)).tolist():
        drop_segment_pair(state, segment, LOST_BY_MERGE)


def _place_free_end_seeds(state: ConstraintState) -> None:
    """A tip seed past each free line end inside the domain."""
    import shapely

    degree = state.degree()
    ends = np.flatnonzero(degree == 1)
    if not ends.size:
        return
    on_boundary = (
        shapely.distance(shapely.points(state.vertices[ends]), state.domain.boundary) <= state.tol
    )
    state.end_vertices = ends[on_boundary].tolist()
    free = ends[~on_boundary]
    segments = np.asarray([state.incident(int(v))[0] for v in free.tolist()], dtype=np.int64)
    if not segments.size:
        return
    keep = state.conformal[segments]
    state.vertex_ok[free[~keep]] = False
    free, segments = free[keep], segments[keep]
    nodes = state.seg_nodes[segments]
    before = np.where(nodes[:, 0] == free, nodes[:, 1], nodes[:, 0])
    xy = free_end_seeds(state.vertices[free], state.vertices[before], state.radius[free])
    sort = np.column_stack(
        [
            np.ones(len(free)),
            state.seg_line[segments],
            np.ones(len(free)),
            np.where(nodes[:, 0] == free, 0.0, 1.0),
        ]
    )
    state.free_end_seed[free] = state.seeds.add(
        xy,
        SeedRole.FREE_END,
        state.h(xy),
        line=state.seg_line[segments],
        family=state.seg_family[segments],
        sort=sort,
        vertex=free,
    )


RADIUS_SHARE = 0.55
"""Circle radius over the longer incident segment. At 0.55 no seed of a raster
staircase ring falls inside another vertex circle (measured on the Flume domain)."""

SECTOR_MARGIN_RAD = math.radians(10.0)
"""Smallest angle at a vertex between two seeds of a sector that keeps both."""

MERGE_SHARE = 0.15
"""A sector whose shared seed would sit closer than this share of the shorter
segment to both lines is merged instead (Berge fusion)."""

_EQ1_SWEEPS = 64
"""Sweeps of the eq. 1 upper bound before giving up; a line converges in a few."""


def initial_radii(n_nodes: int, segment_nodes: np.ndarray, length: np.ndarray) -> np.ndarray:
    """``R_v = RADIUS_SHARE * max(d)`` over the segments incident to each vertex."""
    longest = np.zeros(n_nodes)
    np.maximum.at(longest, segment_nodes[:, 0], length)
    np.maximum.at(longest, segment_nodes[:, 1], length)
    return RADIUS_SHARE * longest


def enforce_eq1(
    radius: np.ndarray, segment_nodes: np.ndarray, length: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Lower radii until ``|R_i - R_j| <= d_ij`` holds on every segment."""
    current = np.array(radius, dtype=float)
    a, b = segment_nodes[:, 0], segment_nodes[:, 1]
    for _ in range(_EQ1_SWEEPS):
        lowered = current.copy()
        np.minimum.at(lowered, a, current[b] + length)
        np.minimum.at(lowered, b, current[a] + length)
        if np.array_equal(lowered, current):
            break
        current = lowered
    return current, current < np.asarray(radius, dtype=float)


def pair_seeds(
    start: np.ndarray, stop: np.ndarray, radius_start: np.ndarray, radius_stop: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """The mirror pair of each segment: ``(plus, minus, along, ok)``."""
    tangent = stop - start
    length = np.hypot(tangent[:, 0], tangent[:, 1])
    unit = tangent / length[:, None]
    normal = np.column_stack([-unit[:, 1], unit[:, 0]])
    along = (length**2 + radius_start**2 - radius_stop**2) / (2.0 * length)
    height2 = radius_start**2 - along**2
    ok = height2 > (1.0e-9 * length) ** 2
    height = np.sqrt(np.where(ok, height2, 0.0))
    foot = start + along[:, None] * unit
    return foot + height[:, None] * normal, foot - height[:, None] * normal, along, ok


def seed_angle(along: np.ndarray, radius: np.ndarray) -> np.ndarray:
    """Angle [rad] at a vertex between a segment and the seeds of its pair."""
    return np.arccos(np.clip(along / radius, -1.0, 1.0))


def free_end_seeds(end: np.ndarray, before: np.ndarray, radius: np.ndarray) -> np.ndarray:
    """The third seed of a free line end: on the outgoing tangent, on the end circle."""
    out = end - before
    out /= np.hypot(out[:, 0], out[:, 1])[:, None]
    return end + radius[:, None] * out


def circle_segment_crossings(
    center: np.ndarray, radius: float, coords: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Points where a circle cuts a polyline, with their distance along the polyline."""
    start, stop = coords[:-1], coords[1:]
    step = stop - start
    seg_length = np.hypot(step[:, 0], step[:, 1])
    offset = np.concatenate([[0.0], np.cumsum(seg_length)])
    rel = start - center
    qa = (step**2).sum(axis=1)
    qb = 2.0 * (rel * step).sum(axis=1)
    qc = (rel**2).sum(axis=1) - radius**2
    disc = qb**2 - 4.0 * qa * qc
    valid = (disc >= 0.0) & (qa > 0.0)
    root = np.sqrt(np.where(valid, disc, 0.0))
    params = []
    for sign in (-1.0, 1.0):
        t = (-qb + sign * root) / (2.0 * np.where(qa > 0.0, qa, 1.0))
        keep = valid & (t >= 0.0) & (t < 1.0)
        params.append((np.flatnonzero(keep), t[keep]))
    index = np.concatenate([p[0] for p in params])
    t = np.concatenate([p[1] for p in params])
    points = start[index] + t[:, None] * step[index]
    along = offset[index] + t * seg_length[index]
    order = np.argsort(along, kind="stable")
    return points[order], along[order]


LAKE_FAMILY = "lakes"
"""The face family of the lake shores."""

RIVER_PROOF_FAMILIES = (LAKE_FAMILY, BARRIERS)
"""Face families that never yield to a river: a chain seed in their way goes,
and the river passes through the cell of one of their mirror seeds. The lake
regions stay closed, and a barrier face stays between two cells."""

CONFLICT_SHARE = 0.05
"""Two constraint seeds closer than this share of the smaller size: one is dropped."""

MIRROR_CHAIN_SHARE = 0.5
"""A mirror seed closer than this share of ``h(c)`` to a chain seed ``c`` yields."""

_KEEP_PRIORITY = {
    SeedRole.BOUNDARY: 0,
    SeedRole.CHAIN: 1,
    SeedRole.MIRROR: 2,
    SeedRole.FREE_END: 3,
}


def resolve_conflicts(state: ConstraintState) -> None:
    """Resolve conflicts until no constraint seed breaks a rule."""
    while (
        _drop_outside(state)
        or _drop_close(state)
        or _clear_around_chain_seeds(state)
        or _clear_chain_links(state)
        or _clear_vertex_circles(state)
    ):
        pass
    for chain in state.chains:
        remap_chain(state, chain)


def _drop_outside(state: ConstraintState) -> bool:
    """Mirror and tip seeds outside the domain go, with the segments they belong to."""
    import shapely

    seeds = state.seeds
    probe = np.flatnonzero(
        seeds.alive & ((seeds.role == SeedRole.MIRROR) | (seeds.role == SeedRole.FREE_END))
    )
    if not probe.size:
        return False
    outside = probe[~shapely.intersects_xy(state.domain, seeds.xy[probe, 0], seeds.xy[probe, 1])]
    return any([remove_seed(state, int(s), -1, LOST_BY_CONFLICT) for s in outside.tolist()])


def _drop_close(state: ConstraintState) -> bool:
    """Of two seeds closer than 0.05 size, keep boundary, then chain, then mirror, then tip."""
    from scipy.spatial import cKDTree

    seeds = state.seeds
    alive = np.flatnonzero(seeds.alive)
    if alive.size < 2:
        return False
    size = seeds.size[alive]
    pairs = cKDTree(seeds.xy[alive]).query_pairs(
        CONFLICT_SHARE * float(size.max()), output_type="ndarray"
    )
    if not len(pairs):
        return False
    gap = np.hypot(*(seeds.xy[alive[pairs[:, 0]]] - seeds.xy[alive[pairs[:, 1]]]).T)
    pairs = pairs[gap < CONFLICT_SHARE * np.minimum(size[pairs[:, 0]], size[pairs[:, 1]])]
    changed = False
    for i, j in sorted(map(tuple, alive[pairs].tolist())):
        if not (seeds.alive[i] and seeds.alive[j]):
            continue
        rank_i = (_KEEP_PRIORITY[SeedRole(int(seeds.role[i]))], i)
        rank_j = (_KEEP_PRIORITY[SeedRole(int(seeds.role[j]))], j)
        winner, loser = (i, j) if rank_i < rank_j else (j, i)
        changed |= remove_seed(state, loser, winner, LOST_BY_CONFLICT)
    return changed


def _clear_around_chain_seeds(state: ConstraintState) -> bool:
    """A mirror seed closer than ``0.5 h(c)`` to a chain seed ``c`` yields its segments."""
    from scipy.spatial import cKDTree

    seeds = state.seeds
    chain = np.flatnonzero(seeds.alive & (seeds.role == SeedRole.CHAIN))
    mirror = np.flatnonzero(seeds.alive & (seeds.role == SeedRole.MIRROR))
    mirror = mirror[~np.isin(mirror, sorted(_protected_seeds(state)))]
    if not chain.size or not mirror.size:
        return False
    beside = _beside_crossings(state)
    near = cKDTree(seeds.xy[mirror]).query_ball_point(
        seeds.xy[chain], MIRROR_CHAIN_SHARE * seeds.size[chain]
    )
    river_proof = np.asarray([_is_river_proof(state, int(m)) for m in mirror.tolist()], dtype=bool)
    losers: set[int] = set()
    taken: dict[int, int] = {}
    for c, found in zip(chain.tolist(), near, strict=True):
        found = [k for k in found if int(seeds.line[mirror[k]]) not in beside.get(c, ())]
        walls = [int(mirror[k]) for k in found if river_proof[k]]
        if walls:
            taken[c] = _mirror_seed_for_river(state, walls, seeds.xy[c])
            continue
        losers.update(int(mirror[k]) for k in found)
    changed = [remove_seed(state, c, m, LOST_BY_CONFLICT) for c, m in sorted(taken.items())]
    return any(changed + [remove_seed(state, m, -1, LOST_BY_CONFLICT) for m in sorted(losers)])


def _is_river_proof(state: ConstraintState, seed: int) -> bool:
    """Whether a face seed belongs to a family that never yields to a river."""
    family = int(state.seeds.family[seed])
    return family >= 0 and state.family_names[family] in RIVER_PROOF_FAMILIES


def _on_its_side(state: ConstraintState, seed: int, xy: np.ndarray) -> bool:
    """Whether *xy* lies on the same side of its lake shore as the mirror seed *seed*."""
    import shapely

    family = int(state.seeds.family[seed])
    if family < 0 or state.family_names[family] != LAKE_FAMILY:
        return True
    point = np.asarray(xy, dtype=float)
    ring = _ring_area(state, int(state.seeds.line[seed]))
    if ring is not None:
        inside = shapely.contains_xy(ring, *state.seeds.xy[seed])
        return bool(inside == shapely.contains_xy(ring, *point))
    rows, sides = np.nonzero(state.segment_seeds == seed)
    if not rows.size:
        return True
    start, stop = state.vertices[state.seg_nodes[rows[0]]]
    left = cross_product_z(stop - start, point - start) > 0.0
    return left == (int(sides[0]) == 0)


def _ring_area(state: ConstraintState, gid: int) -> object | None:
    """The area a closed face line encloses, or None for an open line."""
    import shapely

    if gid not in state.ring_areas:
        line = next((line for line in state.lines if line.gid == gid), None)
        area = None
        if line is not None and line.closed and len(line.coords) >= 4:
            area = shapely.Polygon(line.coords)
            shapely.prepare(area)
        state.ring_areas[gid] = area
    return state.ring_areas[gid]


def _mirror_seed_for_river(
    state: ConstraintState, candidates: Sequence[int], xy: np.ndarray
) -> int:
    """The mirror seed whose cell a river takes at *xy*: the nearest on its side, else the nearest."""
    seeds = state.seeds
    own = [seed for seed in candidates if _on_its_side(state, seed, xy)]
    pool = own or list(candidates)
    gap = [float(np.hypot(*(seeds.xy[seed] - xy))) for seed in pool]
    return int(pool[int(np.argmin(gap))])


def _protected_seeds(state: ConstraintState) -> set[int]:
    """The mirror seeds that belong to a river chain: crossing pairs, joined barrier seeds."""
    crossing = {int(s) for c in state.crossings if c.active for s in state.segment_seeds[c.segment]}
    mirror = state.seeds.role == SeedRole.MIRROR
    joined = {
        int(s)
        for chain in state.chains
        for s in state.seeds.resolved(chain.ids).tolist()
        if mirror[s]
    }
    return crossing | joined


def _joins_chain(state: ConstraintState, seed: int, chain: RiverChain, ends: np.ndarray) -> bool:
    """Whether a mirror seed in the disk of a chain link joins the chain."""
    return (
        int(state.seeds.role[seed]) == SeedRole.MIRROR
        and _is_river_proof(state, seed)
        and all(_on_its_side(state, seed, end) for end in ends)
        and not np.isin(seed, state.seeds.resolved(chain.ids))
    )


def _beside_crossings(state: ConstraintState) -> dict[int, set[int]]:
    """Chain seed next to a crossing pair in its chain -> the face lines crossed there."""
    beside: dict[int, set[int]] = {}
    for crossing in state.crossings:
        if not crossing.active:
            continue
        ids = state.chains[crossing.chain].ids
        pair = state.segment_seeds[crossing.segment]
        for k in np.flatnonzero(np.isin(ids, pair)).tolist():
            for j in (k - 1, k + 1):
                if 0 <= j < len(ids) and ids[j] not in pair:
                    beside.setdefault(int(ids[j]), set()).add(int(state.seg_line[crossing.segment]))
    return beside


def _clear_chain_links(state: ConstraintState) -> bool:
    """Keep the Gabriel disk of every chain link free of other constraint seeds."""
    from scipy.spatial import cKDTree

    seeds = state.seeds
    for chain in state.chains:
        remap_chain(state, chain)
    alive = np.flatnonzero(seeds.alive)
    if not alive.size:
        return False
    tree = cKDTree(seeds.xy[alive])
    protected = _protected_seeds(state)
    changed = False
    for chain in state.chains:
        ids = chain.ids
        if ids.size < 2:
            continue
        a, b = seeds.xy[ids[:-1]], seeds.xy[ids[1:]]
        middle = 0.5 * (a + b)
        reach = 0.5 * np.hypot(*(b - a).T)
        found = tree.query_ball_point(middle, reach * (1.0 + 1.0e-9))
        for k, near in enumerate(found):
            intruders = [int(alive[i]) for i in near if alive[i] not in (ids[k], ids[k + 1])]
            if not intruders:
                continue
            gap = [float(np.hypot(*(seeds.xy[i] - middle[k]))) for i in intruders]
            intruder = intruders[int(np.argmin(gap))]
            role = SeedRole(int(seeds.role[intruder]))
            if (
                role is SeedRole.CHAIN
                or intruder in protected
                or _joins_chain(state, intruder, chain, seeds.xy[[ids[k], ids[k + 1]]])
            ):
                ends = seeds.xy[[ids[k], ids[k + 1]]]
                if not chords_inside_domain(state, ends, seeds.xy[[intruder, intruder]]).all():
                    continue
                chain.ids = np.insert(ids, k + 1, intruder)
                chain.own = np.insert(chain.own, k + 1, False)
                changed = True
            else:
                changed |= remove_seed(state, intruder, -1, LOST_BY_CONFLICT)
            break
    return changed


def _clear_vertex_circles(state: ConstraintState) -> bool:
    """Definition 2: a seed inside the ball of a conformal vertex makes one side yield."""
    from scipy.spatial import cKDTree

    candidates = conformal_vertices(state)
    seeds = state.seeds
    alive = np.flatnonzero(seeds.alive)
    if not candidates.size or not alive.size:
        return False
    inside = cKDTree(seeds.xy[alive]).query_ball_point(
        state.vertices[candidates], state.radius[candidates] * (1.0 - CIRCLE_SHRINK)
    )
    protected = {c.segment for c in state.crossings if c.active}
    changed = False
    for vertex, found in zip(candidates.tolist(), inside, strict=True):
        if not found:
            continue
        mine = state.incident(vertex)
        if not state.conformal[mine].all():
            continue
        intruder = int(alive[min(found)])
        if not seeds.alive[intruder]:
            continue
        successor = _vertex_seed_for_river(state, mine, intruder)
        if successor >= 0:
            changed |= remove_seed(state, intruder, successor, LOST_BY_CONFLICT)
        elif _vertex_loses_pairs(state, mine, intruder, protected):
            changed |= any(
                [drop_segment_pair(state, int(s), LOST_BY_CONFLICT) for s in mine.tolist()]
            )
        else:
            changed |= remove_seed(state, intruder, -1, LOST_BY_CONFLICT)
    return changed


def _vertex_seed_for_river(state: ConstraintState, mine: np.ndarray, intruder: int) -> int:
    """The pair seed that takes the cell of a chain seed in the ball of a river-proof vertex."""
    seeds = state.seeds
    if int(seeds.role[intruder]) != SeedRole.CHAIN:
        return -1
    if any(state.family_names[int(f)] not in RIVER_PROOF_FAMILIES for f in state.seg_family[mine]):
        return -1
    pair = state.segment_seeds[mine].ravel()
    pair = pair[(pair >= 0)]
    pair = pair[seeds.alive[pair]]
    if not pair.size:
        return -1
    return _mirror_seed_for_river(state, pair.tolist(), seeds.xy[intruder])


def _vertex_loses_pairs(
    state: ConstraintState, mine: np.ndarray, intruder: int, protected: set[int]
) -> bool:
    """Whether the segments *mine* of a vertex yield to the seed *intruder*."""
    seeds = state.seeds
    role = SeedRole(int(seeds.role[intruder]))
    if role in (SeedRole.CHAIN, SeedRole.BOUNDARY):
        return True
    if role is SeedRole.FREE_END:
        owners = state.incident(int(seeds.vertex[intruder]))
    else:
        owners = np.flatnonzero((state.segment_seeds == intruder).any(axis=1))
    mine_protected = bool(protected.intersection(mine.tolist()))
    theirs_protected = bool(protected.intersection(owners.tolist()))
    if mine_protected != theirs_protected:
        return theirs_protected
    rank_mine = min(
        zip(state.seg_family[mine].tolist(), state.seg_line[mine].tolist(), strict=True)
    )
    rank_theirs = min(
        zip(state.seg_family[owners].tolist(), state.seg_line[owners].tolist(), strict=True)
    )
    return rank_mine >= rank_theirs


CORNER_TURN_RAD = math.radians(45.0)
"""A domain ring vertex turning more than this angle is a corner (a fixed boundary seed)."""

BOUNDARY_ANGLE_RAD = math.radians(30.0)
"""A line end on the boundary meeting it under this angle yields its last segment."""


def place_boundary_seeds(state: ConstraintState, *, step: float, pixel: float) -> None:
    """Seeds along every domain ring, between corners, river ends and line ends."""
    import shapely

    river_ends = _river_ends(state)
    for ring_index, line in enumerate(polygon_rings(state.domain)):
        coords = np.asarray(line.coords)
        total = line.length
        start = int(np.lexsort((coords[:-1, 1], coords[:-1, 0]))[0])
        start_s = float(
            np.concatenate([[0.0], np.cumsum(np.hypot(*np.diff(coords, axis=0).T))])[start]
        )
        on_ring = shapely.distance(shapely.points(river_ends), line) <= state.tol
        fixed: list[tuple[float, np.ndarray | None]] = [
            (float(line.project(shapely.Point(xy))), None) for xy in river_ends[on_ring]
        ]
        for xy in _corners(line, pixel):
            s = float(line.project(shapely.Point(xy)))
            if all(_ring_gap(s, other, total) > state.tol for other, _ in fixed):
                fixed.append((s, xy))
        gaps = _line_end_seeds(state, line, coords, fixed, total)
        _ring_seeds(state, line, ring_index, fixed, gaps, total, start_s, step)


def _river_ends(state: ConstraintState) -> np.ndarray:
    """The first and last seeds of each river chain."""
    ends = [state.seeds.xy[chain.ids[[0, -1]]] for chain in state.chains if chain.ids.size]
    return np.vstack(ends) if ends else np.empty((0, 2))


def _corners(line: object, pixel: float) -> np.ndarray:
    """Vertices of the ring simplified at one pixel that turn by more than 45 degrees."""
    import shapely

    simple = shapely.get_coordinates(shapely.simplify(line, pixel, preserve_topology=False))[:-1]
    if len(simple) < 3:
        return np.empty((0, 2))
    incoming = simple - np.roll(simple, 1, axis=0)
    outgoing = np.roll(simple, -1, axis=0) - simple
    turn = np.abs(
        np.mod(
            np.arctan2(outgoing[:, 1], outgoing[:, 0])
            - np.arctan2(incoming[:, 1], incoming[:, 0])
            + np.pi,
            2.0 * np.pi,
        )
        - np.pi
    )
    return simple[turn > CORNER_TURN_RAD]


def _ring_gap(a: float, b: float, total: float) -> float:
    """Distance along a ring of length *total* between two positions."""
    gap = abs(a - b) % total
    return min(gap, total - gap)


def _line_end_seeds(
    state: ConstraintState,
    line: object,
    coords: np.ndarray,
    fixed: list[tuple[float, np.ndarray | None]],
    total: float,
) -> list[tuple[float, float]]:
    """Seeds where the circle of a face line end on the ring cuts it; returns the gaps."""
    import shapely

    gaps: list[tuple[float, float]] = []
    taken = [s for s, _ in fixed]
    for vertex in state.end_vertices:
        segments = state.incident(vertex)
        if segments.size != 1 or not state.conformal[segments[0]] or not state.vertex_ok[vertex]:
            continue
        v = state.vertices[vertex]
        if line.distance(shapely.Point(v)) > state.tol:
            continue
        segment = int(segments[0])
        s_v = float(line.project(shapely.Point(v)))
        points, along = circle_segment_crossings(v, float(state.radius[vertex]), coords)
        placed = _end_neighbours(state, vertex, segment, points, along, s_v, total)
        if (
            placed is None
            or any(_inside_arc(s, placed[0], placed[1], total) for s in taken)
            or any(_arcs_meet(placed[0], placed[1], g[0], g[1], total) for g in gaps)
        ):
            drop_segment_pair(state, segment, LOST_BY_MERGE)
            continue
        s_before, s_after, xy = placed
        sort = np.column_stack(
            [np.ones(2), np.full(2, state.seg_line[segment]), np.ones(2), [2.0, 3.0]]
        )
        state.seeds.add(
            xy,
            SeedRole.BOUNDARY,
            state.h(xy),
            line=int(state.seg_line[segment]),
            family=int(state.seg_family[segment]),
            sort=sort,
            vertex=vertex,
        )
        fixed.extend([(s_before, None), (s_after, None)])
        gaps.append((s_before, s_after))
    return gaps


def _end_neighbours(
    state: ConstraintState,
    vertex: int,
    segment: int,
    points: np.ndarray,
    along: np.ndarray,
    s_v: float,
    total: float,
) -> tuple[float, float, np.ndarray] | None:
    """The circle crossings of the ring next to an end on both sides, or ``None``."""
    if len(points) < 2:
        return None
    after = np.flatnonzero(along > s_v)
    before = np.flatnonzero(along < s_v)
    i_after = int(after[0]) if after.size else 0
    i_before = int(before[-1]) if before.size else len(along) - 1
    if i_after == i_before:
        return None
    s_after = float(along[i_after]) + (0.0 if after.size else total)
    s_before = float(along[i_before]) - (0.0 if before.size else total)
    v = state.vertices[vertex]
    nodes = state.seg_nodes[segment]
    w = state.vertices[nodes[1] if nodes[0] == vertex else nodes[0]]
    inward = unit_vector(w - v)
    radius = state.radius
    _, _, along_pair, _ = pair_seeds(
        state.vertices[nodes[:1]], state.vertices[nodes[1:]], radius[nodes[:1]], radius[nodes[1:]]
    )
    at_vertex = along_pair[0] if nodes[0] == vertex else state.seg_length[segment] - along_pair[0]
    beta = float(seed_angle(np.asarray([at_vertex]), np.asarray([radius[vertex]]))[0])
    sides = []
    for xy in (points[i_before], points[i_after]):
        direction = unit_vector(xy - v)
        alpha = math.acos(max(-1.0, min(1.0, float(np.dot(inward, direction)))))
        if alpha < BOUNDARY_ANGLE_RAD or alpha - beta < SECTOR_MARGIN_RAD:
            return None
        sides.append(cross_product_z(inward, direction) > 0.0)
    if sides[0] == sides[1]:
        return None
    return s_before % total, s_after % total, np.vstack([points[i_before], points[i_after]])


def _inside_arc(s: float, low: float, high: float, total: float) -> bool:
    """Whether position *s* lies on the ring arc from *low* to *high* (counted forward)."""
    return (s - low) % total <= (high - low) % total


def _arcs_meet(a0: float, a1: float, b0: float, b1: float, total: float) -> bool:
    """Whether two forward ring arcs overlap."""
    return _inside_arc(b0, a0, a1, total) or _inside_arc(a0, b0, b1, total)


def _ring_seeds(
    state: ConstraintState,
    line: object,
    ring_index: int,
    fixed: list[tuple[float, np.ndarray | None]],
    gaps: list[tuple[float, float]],
    total: float,
    start_s: float,
    step: float,
) -> None:
    """Corner seeds and seeds at the local size between consecutive fixed positions."""
    stops = sorted(fixed, key=lambda item: item[0])
    points: list[np.ndarray] = []
    positions: list[float] = []
    if not stops:
        anchor = np.asarray(line.interpolate(start_s).coords[0])
        stops = [(start_s, anchor)]
    for s, xy in stops:
        if xy is not None:
            points.append(np.asarray(xy, dtype=float))
            positions.append(s)
    for k, (s0, _) in enumerate(stops):
        s1 = stops[(k + 1) % len(stops)][0]
        span = (s1 - s0) % total or total
        if any(
            abs(g0 - s0) <= state.tol and _ring_gap(g1, s1, total) <= state.tol for g0, g1 in gaps
        ):
            continue
        piece = _ring_piece(line, s0, span, total)
        inner, along, _ = positions_at_local_size(piece, step, state.h, ring=len(stops) == 1)
        points.extend(inner)
        positions.extend(((s0 + along) % total).tolist())
    if not points:
        return
    xy = np.vstack(points)
    rel = (np.asarray(positions) - start_s) % total
    sort = np.column_stack(
        [np.full(len(xy), 2.0), np.full(len(xy), ring_index), rel, np.zeros(len(xy))]
    )
    state.seeds.add(xy, SeedRole.BOUNDARY, state.h(xy), line=-1, family=-1, sort=sort)


def _ring_piece(line: object, start: float, span: float, total: float) -> object:
    """The part of a closed ring from *start* over *span* meters, across its seam if needed."""
    import shapely
    import shapely.ops

    stop = start + span
    if stop <= total:
        return shapely.ops.substring(line, start, stop)
    head = shapely.get_coordinates(shapely.ops.substring(line, start, total))
    tail = shapely.get_coordinates(shapely.ops.substring(line, 0.0, stop - total))
    return shapely.LineString(np.vstack([head, tail[1:]]))


# -- the plan the rest of the generator reads ----------------------------------------------

BOUNDARY_TOL_REL = 1.0e-6
"""Distance to the domain boundary, as a share of its extent, under which a point lies on it."""


@dataclass(frozen=True, eq=False)
class ConstraintSeeds:
    """The constraint seeds in canonical order, local frame, seed `i` becomes cell `i`.

    `vertex_id` is the face vertex of a tip or line end seed (-1 otherwise), `radius` the
    protection radius h(c) free seeds keep away from.
    """

    xy: np.ndarray
    role: np.ndarray
    line_id: np.ndarray
    pair_id: np.ndarray
    vertex_id: np.ndarray
    radius: np.ndarray
    family: np.ndarray


@dataclass(frozen=True, eq=False)
class FaceLineState:
    """The face lines after the Berge rules, local frame.

    `segment_seeds` is the pair `(plus, minus)` of each segment, plus on the left, -1 when it
    has none. A conformal vertex has every incident segment conformal and a complete sphere.
    Segment `shared_segment[k]` also belongs to family `shared_family[k]`, whose line runs
    against it where `shared_reversed[k]`.
    """

    vertices: np.ndarray
    radius: np.ndarray
    conformal: np.ndarray
    segment_nodes: np.ndarray
    segment_seeds: np.ndarray
    segment_conformal: np.ndarray
    segment_family: np.ndarray
    segment_line: np.ndarray
    zone_left: np.ndarray
    zone_right: np.ndarray
    shared_segment: np.ndarray
    shared_family: np.ndarray
    shared_reversed: np.ndarray


@dataclass(frozen=True, eq=False)
class ConstraintPlan:
    """What the constraint stage hands to the rest of the generator."""

    seeds: ConstraintSeeds
    faces: FaceLineState
    chains: tuple[Chain, ...]
    family_names: tuple[str, ...]
    source_lines: dict[str, tuple]
    notes: tuple[str, ...] = ()


def place_constraints(
    domain, specs: Sequence[LineFamily], zone_names: tuple[str, ...], pixel: float, frame, h
) -> ConstraintPlan:
    """Place the constraint seeds of the lines `specs` in the local `frame`, sizes from `h`."""
    import shapely

    domain = shapely.normalize(frame.to_local(domain))
    shapely.prepare(domain)
    xmin, ymin, xmax, ymax = domain.bounds
    tol = BOUNDARY_TOL_REL * max(xmax - xmin, ymax - ymin)
    specs = sorted(specs, key=family_sort_key)
    family_names = tuple(spec.name for spec in specs)
    state = ConstraintState(domain=domain, tol=tol, h=h, family_names=family_names)
    lines, shared, notes = canonical_lines(specs, frame, domain, tol, zone_names)
    state.lines = lines
    state.shared = shared
    cell_lines = [line for line in lines if specs[line.family].intent == "cell"]
    face_lines = [line for line in lines if specs[line.family].intent == "face"]
    place_chain_seeds(state, cell_lines)
    crossings = open_river_crossings(state, face_lines)
    build_face_graph(state, face_lines)
    locate_shared_segments(state)
    place_mirror_seeds(state)
    join_crossing_pairs(state, crossings)
    resolve_conflicts(state)
    place_boundary_seeds(state, step=h.h_min / 4.0, pixel=pixel)
    resolve_conflicts(state)
    return _assemble(state, specs, notes)


def _assemble(
    state: ConstraintState, specs: Sequence[LineFamily], notes: tuple[str, ...]
) -> ConstraintPlan:
    """Sort the surviving seeds canonically and build the plan."""
    seeds = state.seeds
    alive = np.flatnonzero(seeds.alive)
    key = seeds.sort[alive]
    order = alive[np.lexsort((key[:, 3], key[:, 2], key[:, 1], key[:, 0]))]
    final = np.full(len(seeds.xy), -1, dtype=np.int64)
    final[order] = np.arange(order.size)
    segment_seeds = np.where(
        state.segment_seeds >= 0, final[np.maximum(state.segment_seeds, 0)], -1
    )
    pair_id = np.full(order.size, -1, dtype=np.int64)
    for side in (1, 0):
        has = segment_seeds[:, side] >= 0
        segments = np.flatnonzero(has)[::-1]
        pair_id[segment_seeds[segments, side]] = segments
    vertex_id = np.where(
        np.isin(seeds.role[order], (SeedRole.FREE_END, SeedRole.BOUNDARY)), seeds.vertex[order], -1
    )
    constraint = ConstraintSeeds(
        xy=seeds.xy[order],
        role=seeds.role[order],
        line_id=seeds.line[order],
        pair_id=pair_id,
        vertex_id=vertex_id,
        radius=seeds.size[order],
        family=seeds.family[order].astype(np.int16),
    )
    conformal_vertex = np.zeros(len(state.vertices), dtype=bool)
    conformal_vertex[conformal_vertices(state)] = True
    by_gid = {line.gid: line for line in state.lines}
    zones = [by_gid[g] for g in state.seg_line.tolist()]
    faces = FaceLineState(
        vertices=state.vertices,
        radius=state.radius,
        conformal=conformal_vertex,
        segment_nodes=state.seg_nodes,
        segment_seeds=segment_seeds,
        segment_conformal=state.conformal.copy(),
        segment_family=state.seg_family,
        segment_line=state.seg_line,
        zone_left=np.asarray([line.zone_left for line in zones], dtype=np.int32),
        zone_right=np.asarray([line.zone_right for line in zones], dtype=np.int32),
        shared_segment=state.shared_segment,
        shared_family=state.shared_family,
        shared_reversed=state.shared_reversed,
    )
    return ConstraintPlan(
        seeds=constraint,
        faces=faces,
        chains=_cell_chains(state, specs, final, order),
        family_names=state.family_names,
        source_lines=_source_lines(state, specs),
        notes=notes,
    )


def _cell_chains(
    state: ConstraintState, specs: Sequence[LineFamily], final: np.ndarray, order: np.ndarray
) -> tuple[Chain, ...]:
    """Each river chain on the final seed ids, with the lateral offset of each cell."""
    import shapely

    chains = []
    for rank, chain in enumerate(state.chains):
        ids = state.seeds.resolved(chain.ids)
        own = chain.own & (ids == chain.ids)
        ids = final[ids]
        ids, own = ids[ids >= 0], own[ids >= 0]
        keep = np.concatenate([[True], ids[1:] != ids[:-1]])[: ids.size]
        ids, own = ids[keep], own[keep]
        offset = np.zeros(ids.size)
        off = np.flatnonzero(~own)
        if off.size:
            points = shapely.points(state.seeds.xy[order[ids[off]]])
            offset[off] = shapely.distance(points, shapely.LineString(chain.line.coords))
        chains.append(
            Chain(
                family=specs[chain.line.family].name,
                chain_id=rank,
                cells=ids,
                offset_m=offset,
            )
        )
    return tuple(chains)


def _source_lines(state: ConstraintState, specs: Sequence[LineFamily]) -> dict[str, tuple]:
    """The lines each family was meshed on, local frame (face lines without the crossings)."""
    import shapely

    out: dict[str, list] = {spec.name: [] for spec in specs}
    for chain in state.chains:
        out[specs[chain.line.family].name].append(shapely.LineString(chain.line.coords))
    for line in state.lines:
        if specs[line.family].intent == "face":
            out[specs[line.family].name].append(shapely.LineString(line.source))
    for stretch in state.shared:
        out[specs[stretch.family].name].append(shapely.LineString(stretch.coords))
    return {name: tuple(lines) for name, lines in out.items()}
