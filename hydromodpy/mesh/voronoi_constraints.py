"""The constraint seeds of the generated Voronoi mesh, read only by `voronoi.py`.

The mesh must conform to the constraint lines (rivers, lake shores, contacts,
barriers): a cell face lies on each line. The method is the mirror-pair
construction of Berge 2019: along every segment `vw` of a face line, two seeds
symmetric about the line (def. 2) whose cells share a face on the line, and the
circle of radius `R_v` around each vertex `v` stays empty of other seeds.
With `d = |vw|`, `t̂` the unit vector v->w and `n̂` its left normal:

    foot_along = (d^2 + R_v^2 - R_w^2) / (2 d)     projection of the pair on vw
    height     = sqrt(R_v^2 - foot_along^2)       half distance between the pair
    p±         = v + foot_along t̂ ± height n̂      the mirror pair (Berge 2019, def. 2)

so `|p± - v| = R_v` and `|p± - w| = R_w`: the Voronoi face between the two cells
is the perpendicular bisector of `p+ p-`, which is the line itself. The pair is
real when the two end circles meet, that is when both bounds of eq. (1) hold on
the segment:

    |R_v - R_w| <= d <= R_v + R_w              (Berge 2019, eq. 1)

`enforce_lipschitz_radii` lowers the radii until the lower bound holds on every
segment. The angle at `v` between the segment and the seed of its pair is `β` with
`cos β = foot_along / R_v` (`seed_angle`).

In canonical order (the rank of a seed is its cell id): one chain seed per node
of each `cell` family line (rivers, thalwegs closer than `shared_river` share
one), the mirror pair of each segment of a `face` family line with the tip of a
free end, then the boundary seeds along each domain ring at the local size. A
segment that cannot keep its pair (an acute sector, a river, a higher-priority
family in the way) yields: its pair is dropped and the cells around it are
mixed. A barrier or a lake shore does not yield to a river.

The steps, in the order `place_constraints` calls them:

1. the canonical lines: `canonical_lines` (in `voronoi_lines.py`);
2. the chain seeds on the cell lines: `place_chain_seeds`;
3. the river crossings of the face lines: `open_river_crossings`;
4. the face graph (vertices, oriented segments): `build_face_graph`,
   `locate_shared_segments`;
5. the mirror pairs: `place_mirror_seeds` (radii, sectors, pairs, free ends);
6. the crossing pairs into the river chains: `join_crossing_pairs`;
7. the conflicts: `resolve_conflicts`;
8. the boundary seeds along the domain rings: `place_boundary_seeds`, then
   `resolve_conflicts` again;
9. the plan handed to the generator: `_assemble`.

`voronoi_lines.py` builds the frame, the size sampler, the seed table and the
river chains this file works on. Every step works in the local frame, lengths in
metres.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

from hydromodpy.grid import Chain, polygon_rings, vertex_keys
from hydromodpy.mesh.inputs import BARRIERS, LineFamily
from hydromodpy.mesh.linework import positions_at_local_size
from hydromodpy.mesh.numbers import PairNumbers
from hydromodpy.mesh.options import MeshOptions
from hydromodpy.mesh.voronoi_lines import (
    CIRCLE_SHRINK,
    REL_TOL,
    CanonicalLine,
    ConstraintState,
    LocalFrame,
    RiverChain,
    SeedRole,
    SizeSampler,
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


# %% step 4: the face graph
def build_face_graph(state: ConstraintState, face_lines: list[CanonicalLine]) -> None:
    """Step 4: the vertices (one per vertex key) and the oriented segments of every face line.

    Fills `state.vertices`, `segment_nodes`, `segment_line`, `segment_index`,
    `segment_family`, `segment_length`, marks every segment conformal and every
    vertex intact, and empties `segment_seeds`.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.
    face_lines : list[CanonicalLine]
        Canonical lines of the `face` families, from `mesh.voronoi_lines.canonical_lines`.
    """
    if not face_lines:
        state.segment_seeds = np.empty((0, 2), dtype=np.int64)
        return
    coords = np.vstack([line.coords for line in face_lines])
    keys = vertex_keys(coords, state.merge)
    _, first, inverse = np.unique(keys, return_index=True, return_inverse=True)
    order = np.argsort(first, kind="stable")
    rank = np.empty(first.size, dtype=np.int64)
    rank[order] = np.arange(first.size)
    vertex = rank[inverse.ravel()]
    state.vertices = coords[first[order]]
    starts, stops, lines, index = [], [], [], []
    offset = 0
    for line in face_lines:
        ids = vertex[offset : offset + len(line.coords)]
        offset += len(line.coords)
        keep = ids[:-1] != ids[1:]
        starts.append(ids[:-1][keep])
        stops.append(ids[1:][keep])
        lines.append(np.full(int(keep.sum()), line.line_id))
        index.append(np.flatnonzero(keep))
    state.segment_nodes = np.column_stack([np.concatenate(starts), np.concatenate(stops)])
    state.segment_line = np.concatenate(lines).astype(np.int64)
    state.segment_index = np.concatenate(index).astype(np.int64)
    line_by_id = {line.line_id: line for line in state.lines}
    state.segment_family = np.asarray(
        [line_by_id[line_id].family for line_id in state.segment_line.tolist()], dtype=np.int64
    )
    step = state.vertices[state.segment_nodes[:, 1]] - state.vertices[state.segment_nodes[:, 0]]
    state.segment_length = np.hypot(step[:, 0], step[:, 1])
    n_seg = len(state.segment_nodes)
    state.segment_conformal = np.ones(n_seg, dtype=bool)
    state.segment_seeds = np.full((n_seg, 2), -1, dtype=np.int64)
    n_vertices = len(state.vertices)
    state.vertex_intact = np.ones(n_vertices, dtype=bool)


def locate_shared_segments(state: ConstraintState) -> None:
    """Find the segments of each shared stretch on its owner line.

    This is the second half of step 4, run after the crossings.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.
    """
    if not state.shared or not len(state.segment_nodes):
        return
    line_by_id = {line.line_id: line for line in state.lines}
    node_of = {
        int(key): i for i, key in enumerate(vertex_keys(state.vertices, state.merge).tolist())
    }
    segment_of = {(int(a), int(b)): k for k, (a, b) in enumerate(state.segment_nodes.tolist())}
    segments, families, reversed_ = [], [], []
    for stretch in state.shared:
        owner = line_by_id[stretch.owner_line_id]
        coords = owner.coords[:-1] if owner.closed else owner.coords
        path = _owner_path(coords, stretch.coords, owner.closed)
        nodes = [node_of[int(key)] for key in vertex_keys(coords[path], state.merge).tolist()]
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
    """The indices of `coords` that run along `stretch`, the shorter way round when closed.

    Parameters
    ----------
    coords : np.ndarray
        Vertices of the owner line, (n, 2), without the closing repeat of a ring. Set in
        `mesh.voronoi_constraints.locate_shared_segments`.
    stretch : np.ndarray
        Vertices of the shared stretch, (k, 2). Set in
        `mesh.voronoi_constraints.locate_shared_segments`.
    closed : bool
        Whether the owner line is a ring. Set in `mesh.voronoi_constraints.locate_shared_segments`.

    Returns
    -------
    np.ndarray
        Indices into `coords`.
    """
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


# %% step 5: the mirror seeds
def place_mirror_seeds(state: ConstraintState) -> None:
    """Step 5: the radii, the sector rules, the pairs of the segments that keep them, the tips.

    The radii start from `initial_radii` and are lowered until eq. (1) holds on
    every segment (`enforce_lipschitz_radii`); `_resolve_sectors` settles the
    sectors at the vertices of degree two or more and may lower a radius again
    where a shared sector seed fits; `_place_segment_pairs` then adds the pair of
    every segment that is still conformal, and `_place_free_end_seeds` the tip of
    every free line end.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.
    """
    if not len(state.segment_nodes):
        state.radius = np.empty(0)
        return
    segment_nodes, length = state.segment_nodes, state.segment_length
    start_radius = initial_radii(len(state.vertices), segment_nodes, length, state.pairs.radius)
    radius = enforce_lipschitz_radii(start_radius, segment_nodes, length, state.pairs.radius_sweeps)
    sectors = _Sectors.of(state.vertices, segment_nodes)
    shared = _resolve_sectors(state, sectors, radius)
    state.radius = radius
    _place_segment_pairs(state, radius, shared)
    _place_free_end_seeds(state)


def _place_segment_pairs(state: ConstraintState, radius: np.ndarray, shared: list) -> None:
    """The pair of each segment that keeps it: shared sector seeds first, then one seed per side.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.
    radius : np.ndarray
        Circle radius of each vertex, in m. From `mesh.voronoi_constraints.enforce_lipschitz_radii`.
    shared : list
        Shared sector seeds as (xy, [(segment, side), ...]), from
        `mesh.voronoi_constraints._resolve_sectors`.
    """
    segment_nodes = state.segment_nodes
    plus, minus, _, circles_meet = _mirror_pairs(state.vertices, segment_nodes, radius)
    _drop_pairs(state, np.flatnonzero(~circles_meet))
    for candidate_seed, owners in shared:
        if not all(state.segment_conformal[s] for s, _ in owners):
            continue
        seed = _add_face_seeds(
            state, candidate_seed[None, :], np.asarray([owners[0][0]]), owners[0][1]
        )[0]
        for segment, side in owners:
            state.segment_seeds[segment, side] = seed
    for side, points in ((0, plus), (1, minus)):
        missing = np.flatnonzero(state.segment_conformal & (state.segment_seeds[:, side] < 0))
        if not missing.size:
            continue
        state.segment_seeds[missing, side] = _add_face_seeds(state, points[missing], missing, side)


def _add_face_seeds(
    state: ConstraintState, xy: np.ndarray, segments: np.ndarray, side: int
) -> np.ndarray:
    """Add the mirror seeds `xy` of `segments` on `side` (0 left, 1 right of the segment direction).

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.
    xy : np.ndarray
        Positions of the seeds, (k, 2), in m. Set in
        `mesh.voronoi_constraints._place_segment_pairs`.
    segments : np.ndarray
        Segment id of each seed. Set in `mesh.voronoi_constraints._place_segment_pairs`.
    side : int
        Side of the segment direction, 0 left and 1 right. Set in
        `mesh.voronoi_constraints._place_segment_pairs`.

    Returns
    -------
    np.ndarray
        Ids of the new seeds.
    """
    return state.seeds.add(
        xy,
        SeedRole.MIRROR,
        state.h(xy),
        line=state.segment_line[segments],
        family=state.segment_family[segments],
        key=(1.0, state.segment_line[segments], 0.0, 2.0 * state.segment_index[segments] + side),
    )


@dataclass(frozen=True)
class _Sectors:
    """The angular sectors at the face vertices of degree two or more.

    One sector between two consecutive half-edges around a vertex: `vertex` is the
    apex, `other_end` the far end of each half-edge, `segment` its segment,
    `outgoing` True when the half-edge leaves the vertex, `direction_angle` the
    angle of the half-edge, `first_edge`/`second_edge` the two half-edges that
    bound the sector, `sector_angle` the angle from the first to the second.

    Parameters
    ----------
    vertex : np.ndarray
        Apex vertex of each half-edge.
    other_end : np.ndarray
        Far vertex of each half-edge.
    segment : np.ndarray
        Segment of each half-edge.
    outgoing : np.ndarray
        True when the half-edge leaves the vertex.
    direction_angle : np.ndarray
        Angle of each half-edge, in rad.
    first_edge : np.ndarray
        First half-edge of each sector.
    second_edge : np.ndarray
        Second half-edge of each sector.
    sector_angle : np.ndarray
        Angle of each sector from the first half-edge to the second, in rad.
    """

    vertex: np.ndarray
    other_end: np.ndarray
    segment: np.ndarray
    outgoing: np.ndarray
    direction_angle: np.ndarray
    first_edge: np.ndarray
    second_edge: np.ndarray
    sector_angle: np.ndarray

    @classmethod
    def of(cls, vertices: np.ndarray, segment_nodes: np.ndarray) -> _Sectors:
        """The half-edges sorted by angle around each vertex, and the sectors between them.

        Parameters
        ----------
        vertices : np.ndarray
            Face line vertices, (n, 2), in m.
        segment_nodes : np.ndarray
            The two vertex ids of each segment, (m, 2).

        Returns
        -------
        _Sectors
            Sectors of the vertices.
        """
        n_seg = len(segment_nodes)
        vertex = np.concatenate([segment_nodes[:, 0], segment_nodes[:, 1]])
        other_end = np.concatenate([segment_nodes[:, 1], segment_nodes[:, 0]])
        segment = np.concatenate([np.arange(n_seg), np.arange(n_seg)])
        outgoing = np.concatenate([np.ones(n_seg, bool), np.zeros(n_seg, bool)])
        step = vertices[other_end] - vertices[vertex]
        direction_angle = np.arctan2(step[:, 1], step[:, 0])
        order = np.lexsort((direction_angle, vertex))
        sorted_vertex = vertex[order]
        starts = np.flatnonzero(np.concatenate([[True], sorted_vertex[1:] != sorted_vertex[:-1]]))
        counts = np.diff(np.concatenate([starts, [len(order)]]))
        group_start = np.repeat(starts, counts)
        group_size = np.repeat(counts, counts)
        position = np.arange(len(order)) - group_start
        following = order[group_start + (position + 1) % group_size]
        multi = group_size >= 2
        first_edge, second_edge = order[multi], following[multi]
        sector_angle = np.mod(
            direction_angle[second_edge] - direction_angle[first_edge], 2.0 * np.pi
        )
        return cls(
            vertex,
            other_end,
            segment,
            outgoing,
            direction_angle,
            first_edge,
            second_edge,
            sector_angle,
        )

    def sector_sides(
        self, radius: np.ndarray, foot_along: np.ndarray, length: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """Give the sides and seed angles of the two segments of each sector.

        For each sector, the side is that of the segment of each half-edge facing it, with the seed
        angle there.

        The side is 0 (left) or 1 (right) of the segment direction; the seed
        angle is `β` at the apex with `cos β = foot_along / R_apex`
        (`seed_angle`), measured on the half-edge's own segment.

        Parameters
        ----------
        radius : np.ndarray
            Circle radius of each vertex, in m.
        foot_along : np.ndarray
            Distance from the start of each segment to the foot of its pair, in m, from
            `mesh.voronoi_constraints.pair_seeds`.
        length : np.ndarray
            Length of each segment, in m.

        Returns
        -------
        side_first : np.ndarray
            Side of the first segment that faces the sector, 0 left and 1 right.
        side_second : np.ndarray
            Side of the second segment that faces the sector.
        angle_first : np.ndarray
            Seed angle on the first half-edge, in rad.
        angle_second : np.ndarray
            Seed angle on the second half-edge, in rad.
        """
        first_edge, second_edge = self.first_edge, self.second_edge
        side_first = np.where(self.outgoing[first_edge], 0, 1)
        side_second = np.where(self.outgoing[second_edge], 1, 0)
        at_first = np.where(
            self.outgoing[first_edge],
            foot_along[self.segment[first_edge]],
            length[self.segment[first_edge]] - foot_along[self.segment[first_edge]],
        )
        at_second = np.where(
            self.outgoing[second_edge],
            foot_along[self.segment[second_edge]],
            length[self.segment[second_edge]] - foot_along[self.segment[second_edge]],
        )
        apex_radius = radius[self.vertex[first_edge]]
        return (
            side_first,
            side_second,
            seed_angle(at_first, apex_radius),
            seed_angle(at_second, apex_radius),
        )


def _resolve_sectors(state: ConstraintState, sectors: _Sectors, radius: np.ndarray):
    """Settle the sectors at the multi-segment vertices.

    A sector wider than the two seed angles plus `sector_margin` keeps the
    own mirror pair of each of its two segments. A sector whose chord is under
    `narrow_sector` of the shorter segment has no room beside the vertex circle:
    both segments yield (drop their pairs). The sectors in between hold one
    shared sector seed for both segments, unless it clashes at a shared far
    vertex or sits too far from the pair positions, in which case both segments
    yield as well. The radius at each far vertex is set from the shared seed
    distance, and a sector whose seed angles no longer fit after that yields
    too. Returns the shared seeds as ``(xy, [(segment, side), ...])``.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.
    sectors : _Sectors
        Sectors of the vertices, from `_Sectors.of`.
    radius : np.ndarray
        Circle radius of each vertex in m, modified in place. From
        `mesh.voronoi_constraints.enforce_lipschitz_radii`.

    Returns
    -------
    list
        Shared seeds as (xy, [(segment, side), ...]).
    """
    vertices, segment_nodes, length = state.vertices, state.segment_nodes, state.segment_length
    margin = math.radians(state.pairs.sector_margin)
    if not len(sectors.first_edge):
        return []
    _, _, foot_along, _ = _mirror_pairs(vertices, segment_nodes, radius)
    side_first, side_second, seed_angle_first, seed_angle_second = sectors.sector_sides(
        radius, foot_along, length
    )
    sector_angle = sectors.sector_angle
    keep = seed_angle_first + seed_angle_second <= sector_angle - margin
    seg_first, seg_second = (
        sectors.segment[sectors.first_edge],
        sectors.segment[sectors.second_edge],
    )
    apex = sectors.vertex[sectors.first_edge]
    shortest = np.minimum(length[seg_first], length[seg_second])
    merge = ~keep & (
        radius[apex] * np.sin(0.5 * sector_angle) < state.pairs.narrow_sector * shortest
    )
    _drop_pairs(state, np.concatenate([seg_first[merge], seg_second[merge]]))
    assigned: dict[int, float] = {}
    candidates = []
    for k in np.flatnonzero(~keep & ~merge).tolist():
        v = int(apex[k])
        angle = sectors.direction_angle[sectors.first_edge[k]] + 0.5 * sector_angle[k]
        candidate_seed = vertices[v] + radius[v] * np.array([math.cos(angle), math.sin(angle)])
        far_vertices = (
            int(sectors.other_end[sectors.first_edge[k]]),
            int(sectors.other_end[sectors.second_edge[k]]),
        )
        wanted_radius = [float(np.hypot(*(candidate_seed - vertices[w]))) for w in far_vertices]
        clash = far_vertices[0] == far_vertices[1] or any(
            w in assigned and abs(assigned[w] - r) > REL_TOL * r
            for w, r in zip(far_vertices, wanted_radius, strict=True)
        )
        if clash:
            _drop_pairs(state, np.asarray([seg_first[k], seg_second[k]]))
            continue
        assigned.update(zip(far_vertices, wanted_radius, strict=True))
        candidates.append((k, v, candidate_seed))
    for w, r in assigned.items():
        radius[w] = r
    plus, minus, foot_along, circles_meet = _mirror_pairs(vertices, segment_nodes, radius)
    pairs = np.stack([plus, minus], axis=1)
    shared = []
    used: set[tuple[int, int]] = set()
    for k, v, candidate_seed in candidates:
        owners = [
            (int(seg_first[k]), int(side_first[k])),
            (int(seg_second[k]), int(side_second[k])),
        ]
        gap = max(float(np.hypot(*(pairs[s, side] - candidate_seed))) for s, side in owners)
        if (
            gap > REL_TOL * radius[v]
            or not all(circles_meet[s] for s, _ in owners)
            or any(o in used for o in owners)
        ):
            _drop_pairs(state, np.asarray([s for s, _ in owners]))
            continue
        used.update(owners)
        shared.append((candidate_seed, owners))
    side_first, side_second, seed_angle_first, seed_angle_second = sectors.sector_sides(
        radius, foot_along, length
    )
    late = keep & (seed_angle_first + seed_angle_second > sector_angle - margin)
    _drop_pairs(state, np.concatenate([seg_first[late], seg_second[late]]))
    return shared


def _drop_pairs(state: ConstraintState, segments: np.ndarray) -> None:
    """Drop the mirror pair of each segment in `segments` (a set, so each once).

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.
    segments : np.ndarray
        Ids of the segments, repeats allowed. Set in `mesh.voronoi_constraints._place_segment_pairs`
        or `mesh.voronoi_constraints._resolve_sectors`.
    """
    for segment in np.unique(np.asarray(segments, dtype=np.int64)).tolist():
        drop_segment_pair(state, segment)


def _place_free_end_seeds(state: ConstraintState) -> None:
    """The tip of each free line end: one seed on the outgoing tangent, at R_end from the end.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.
    """
    import shapely

    degree = state.degree()
    ends = np.flatnonzero(degree == 1)
    if not ends.size:
        return
    on_boundary = (
        shapely.distance(shapely.points(state.vertices[ends]), state.domain.boundary)
        <= state.boundary_tol
    )
    state.boundary_end_vertices = ends[on_boundary].tolist()
    free = ends[~on_boundary]
    segments = np.asarray([state.incident(int(v))[0] for v in free.tolist()], dtype=np.int64)
    if not segments.size:
        return
    keep = state.segment_conformal[segments]
    state.vertex_intact[free[~keep]] = False
    free, segments = free[keep], segments[keep]
    nodes = state.segment_nodes[segments]
    before = np.where(nodes[:, 0] == free, nodes[:, 1], nodes[:, 0])
    xy = free_end_seeds(state.vertices[free], state.vertices[before], state.radius[free])
    state.seeds.add(
        xy,
        SeedRole.FREE_END,
        state.h(xy),
        line=state.segment_line[segments],
        family=state.segment_family[segments],
        key=(1.0, state.segment_line[segments], 1.0, np.where(nodes[:, 0] == free, 0.0, 1.0)),
        vertex=free,
    )


# %% step 5: radii and pairs
def initial_radii(
    n_nodes: int,
    segment_nodes: np.ndarray,
    length: np.ndarray,
    share: float = PairNumbers().radius,
) -> np.ndarray:
    """`R_v = share * max(d)` over the segments incident to each vertex [m].

    Parameters
    ----------
    n_nodes : int
        Number of vertices. Set in `mesh.voronoi_constraints.place_mirror_seeds`.
    segment_nodes : np.ndarray
        The two vertex ids of each segment, (m, 2). From `ConstraintState.segment_nodes`.
    length : np.ndarray
        Length of each segment, in m. From `ConstraintState.segment_length`.
    share : float, optional
        Radius as a share of the longest segment at the vertex, from `[mesh.mirror_pairs]` radius.

    Returns
    -------
    np.ndarray
        Radius of each vertex, in m.
    """
    longest = np.zeros(n_nodes)
    np.maximum.at(longest, segment_nodes[:, 0], length)
    np.maximum.at(longest, segment_nodes[:, 1], length)
    return share * longest


def enforce_lipschitz_radii(
    radius: np.ndarray,
    segment_nodes: np.ndarray,
    length: np.ndarray,
    sweeps: int = PairNumbers().radius_sweeps,
) -> np.ndarray:
    """Lower the radii until the lower bound of eq. (1) holds.

    The bound is ``|R_v - R_w| <= d`` on every segment.

    One sweep lowers each radius to `min(R_v, R_w + d)` over its segments; the
    sweeps stop when nothing moves, or after `sweeps` of them. Lengths [m]. Returns the lowered radii.

    Parameters
    ----------
    radius : np.ndarray
        Radius of each vertex in m, from `mesh.voronoi_constraints.initial_radii`.
    segment_nodes : np.ndarray
        The two vertex ids of each segment, (m, 2). From `ConstraintState.segment_nodes`.
    length : np.ndarray
        Length of each segment, in m. From `ConstraintState.segment_length`.
    sweeps : int, optional
        Largest number of passes, from `[mesh.mirror_pairs]` radius_sweeps.

    Returns
    -------
    np.ndarray
        Lowered radii, in m.
    """
    current = np.array(radius, dtype=float)
    a, b = segment_nodes[:, 0], segment_nodes[:, 1]
    for _ in range(sweeps):
        lowered = current.copy()
        np.minimum.at(lowered, a, current[b] + length)
        np.minimum.at(lowered, b, current[a] + length)
        if np.array_equal(lowered, current):
            break
        current = lowered
    return current


def _mirror_pairs(vertices: np.ndarray, segment_nodes: np.ndarray, radius: np.ndarray):
    """The mirror pair of every segment of `segment_nodes` between `vertices`, with radii `radius`.

    Parameters
    ----------
    vertices : np.ndarray
        Face line vertices, (n, 2), in m. From `ConstraintState.vertices`.
    segment_nodes : np.ndarray
        The two vertex ids of each segment, (m, 2). From `ConstraintState.segment_nodes`.
    radius : np.ndarray
        Circle radius of each vertex, in m. From `mesh.voronoi_constraints.enforce_lipschitz_radii`.

    Returns
    -------
    tuple
        Left seeds, right seeds, foot distances and the flags of the circles that meet.
    """
    return pair_seeds(
        vertices[segment_nodes[:, 0]],
        vertices[segment_nodes[:, 1]],
        radius[segment_nodes[:, 0]],
        radius[segment_nodes[:, 1]],
    )


def pair_seeds(
    start: np.ndarray,
    stop: np.ndarray,
    radius_start: np.ndarray,
    radius_stop: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """The mirror pair of each segment (Berge 2019, def. 2), one row per segment.

    With `d` the segment length, `t̂ = (stop - start)/d` and `n̂` its left
    normal, the pair is `p± = start + foot_along t̂ ± height n̂` with

        foot_along = (d^2 + R_start^2 - R_stop^2) / (2 d)
        height     = sqrt(R_start^2 - foot_along^2)

    so `|p± - start| = R_start` and `|p± - stop| = R_stop`: the two seeds are
    symmetric about the segment line and their Voronoi face lies on it.
    `circles_meet` is False when `R_start^2 - foot_along^2 < 0`, that is when
    eq. (1) fails and the pair is imaginary. Lengths [m]. Returns
    ``(plus, minus, foot_along, circles_meet)``.

    Parameters
    ----------
    start : np.ndarray
        Start point of each segment, (m, 2), in m. From `ConstraintState.vertices`.
    stop : np.ndarray
        End point of each segment, (m, 2), in m. From `ConstraintState.vertices`.
    radius_start : np.ndarray
        Circle radius at the start of each segment, in m. From `ConstraintState.radius` or
        `mesh.voronoi_constraints.enforce_lipschitz_radii`.
    radius_stop : np.ndarray
        Circle radius at the end of each segment, in m. From `ConstraintState.radius` or
        `mesh.voronoi_constraints.enforce_lipschitz_radii`.

    Returns
    -------
    plus : np.ndarray
        Seed left of each segment, (m, 2).
    minus : np.ndarray
        Seed right of each segment, (m, 2).
    foot_along : np.ndarray
        Distance from `start` to the foot of the pair, in m.
    circles_meet : np.ndarray
        True where the two circles meet.
    """
    tangent = stop - start
    length = np.hypot(tangent[:, 0], tangent[:, 1])
    unit = tangent / length[:, None]
    normal = np.column_stack([-unit[:, 1], unit[:, 0]])
    foot_along = (length**2 + radius_start**2 - radius_stop**2) / (2.0 * length)
    height2 = radius_start**2 - foot_along**2
    circles_meet = height2 > (REL_TOL * length) ** 2
    height = np.sqrt(np.where(circles_meet, height2, 0.0))
    foot = start + foot_along[:, None] * unit
    return (
        foot + height[:, None] * normal,
        foot - height[:, None] * normal,
        foot_along,
        circles_meet,
    )


def seed_angle(foot_along: np.ndarray, radius: np.ndarray) -> np.ndarray:
    """Compute the angle between a segment and the seed of its pair.

    The angle `β` is taken at a vertex, with `cos β = foot_along / R_v`.

    Parameters
    ----------
    foot_along : np.ndarray
        Distance from the vertex to the foot of the pair along the segment, in m. Set in
        `mesh.voronoi_constraints._Sectors.sector_sides` or
        `mesh.voronoi_constraints._end_neighbours`.
    radius : np.ndarray
        Circle radius of the vertex, in m.

    Returns
    -------
    np.ndarray
        Angles in rad.
    """
    return np.arccos(np.clip(foot_along / radius, -1.0, 1.0))


def free_end_seeds(end: np.ndarray, before: np.ndarray, radius: np.ndarray) -> np.ndarray:
    """The tip seed of a free line end: on the outgoing tangent, at `radius` [m] from the end.

    Parameters
    ----------
    end : np.ndarray
        Free end of each line, (k, 2), in m. From `ConstraintState.vertices`.
    before : np.ndarray
        Vertex before each end, (k, 2), in m. From `ConstraintState.vertices`.
    radius : np.ndarray
        Circle radius of each end, in m. From `ConstraintState.radius`.

    Returns
    -------
    np.ndarray
        Tip seeds, (k, 2).
    """
    out = end - before
    out /= np.hypot(out[:, 0], out[:, 1])[:, None]
    return end + radius[:, None] * out


def circle_segment_crossings(
    center: np.ndarray, radius: float, coords: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Where the circle of `radius` [m] around `center` cuts the polyline `coords`.

    Returns the crossing points and their arclength along the polyline [m], in
    polyline order.

    Parameters
    ----------
    center : np.ndarray
        Centre (x, y) of the circle, in m. From `ConstraintState.vertices`.
    radius : float
        Radius of the circle, in m. From `ConstraintState.radius`.
    coords : np.ndarray
        Vertices of the polyline, (n, 2), in m. Set in
        `mesh.voronoi_constraints.place_boundary_seeds`.

    Returns
    -------
    points : np.ndarray
        Crossing points, (k, 2).
    along : np.ndarray
        Arc length of each crossing along the polyline, in m.
    """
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


# %% step 7: the conflict rules
LAKE_FAMILY = "lakes"
# Families whose mirror seeds a river must not displace: a lake shore or a
# barrier keeps its pair against a river.
RIVER_PROOF_FAMILIES = (LAKE_FAMILY, BARRIERS)
# Role order when two seeds conflict: boundary, then chain, then mirror, then free end.
_KEEP_PRIORITY = {
    SeedRole.BOUNDARY: 0,
    SeedRole.CHAIN: 1,
    SeedRole.MIRROR: 2,
    SeedRole.FREE_END: 3,
}


def resolve_conflicts(state: ConstraintState) -> None:
    """Step 7: apply the conflict rules until none fires, then remap the chains.

    The rules, in this order: mirror and free-end seeds must lie inside the
    domain; two seeds closer than `conflict` of the smaller size drop the
    lower-priority one; a mirror seed near a chain seed yields, unless it is
    river-proof; a chain link keeps its chord empty of other seeds; the empty
    circle of a conformal vertex keeps no seed (Berge 2019).

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.
    """
    while _clear_once(state):
        pass
    for chain in state.chains:
        remap_chain(state, chain)


def _clear_once(state: ConstraintState) -> bool:
    """One pass of the conflict rules; True when a seed or a pair was dropped.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.

    Returns
    -------
    bool
        Whether the state changed.
    """
    return (
        _drop_outside(state)
        or _drop_close(state)
        or _clear_around_chain_seeds(state)
        or _clear_chain_links(state)
        or _clear_vertex_circles(state)
    )


def _drop_outside(state: ConstraintState) -> bool:
    """Drop the mirror and free-end seeds that left the domain.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.

    Returns
    -------
    bool
        Whether a seed was removed.
    """
    import shapely

    seeds = state.seeds
    face_seeds = np.flatnonzero(
        seeds.alive & ((seeds.role == SeedRole.MIRROR) | (seeds.role == SeedRole.FREE_END))
    )
    if not face_seeds.size:
        return False
    outside = face_seeds[
        ~shapely.intersects_xy(state.domain, seeds.xy[face_seeds, 0], seeds.xy[face_seeds, 1])
    ]
    return any([remove_seed(state, int(s), -1) for s in outside.tolist()])


def _drop_close(state: ConstraintState) -> bool:
    """Drop the lower-priority seed of each pair closer than `conflict` of the smaller size.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.

    Returns
    -------
    bool
        Whether a seed was removed.
    """
    from scipy.spatial import cKDTree

    seeds = state.seeds
    alive = np.flatnonzero(seeds.alive)
    if alive.size < 2:
        return False
    size = seeds.size[alive]
    share = state.pairs.conflict
    pairs = cKDTree(seeds.xy[alive]).query_pairs(share * float(size.max()), output_type="ndarray")
    if not len(pairs):
        return False
    gap = np.hypot(*(seeds.xy[alive[pairs[:, 0]]] - seeds.xy[alive[pairs[:, 1]]]).T)
    pairs = pairs[gap < share * np.minimum(size[pairs[:, 0]], size[pairs[:, 1]])]
    changed = False
    for i, j in sorted(map(tuple, alive[pairs].tolist())):
        if not (seeds.alive[i] and seeds.alive[j]):
            continue
        rank_i = (_KEEP_PRIORITY[SeedRole(int(seeds.role[i]))], i)
        rank_j = (_KEEP_PRIORITY[SeedRole(int(seeds.role[j]))], j)
        winner, loser = (i, j) if rank_i < rank_j else (j, i)
        changed |= remove_seed(state, loser, winner)
    return changed


def _clear_around_chain_seeds(state: ConstraintState) -> bool:
    """Make the mirror seeds near a chain seed yield to it, unless river-proof.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.

    Returns
    -------
    bool
        Whether a seed was removed.
    """
    from scipy.spatial import cKDTree

    seeds = state.seeds
    chain = np.flatnonzero(seeds.alive & (seeds.role == SeedRole.CHAIN))
    mirror = np.flatnonzero(seeds.alive & (seeds.role == SeedRole.MIRROR))
    mirror = mirror[~np.isin(mirror, sorted(_protected_seeds(state)))]
    if not chain.size or not mirror.size:
        return False
    beside = _beside_crossings(state)
    near = cKDTree(seeds.xy[mirror]).query_ball_point(
        seeds.xy[chain], state.pairs.river_clearance * seeds.size[chain]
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
    changed = [remove_seed(state, c, m) for c, m in sorted(taken.items())]
    return any(changed + [remove_seed(state, m, -1) for m in sorted(losers)])


# %% step 7: around a river crossing
def _is_river_proof(state: ConstraintState, seed: int) -> bool:
    """Whether the seed belongs to a family a river does not displace (lake shore, barrier).

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.
    seed : int
        Id of the seed. Set in `mesh.voronoi_constraints._clear_around_chain_seeds` or
        `mesh.voronoi_constraints._clear_chain_links`.

    Returns
    -------
    bool
        True for a seed of a lake shore or a barrier.
    """
    family = int(state.seeds.family[seed])
    return family >= 0 and state.family_names[family] in RIVER_PROOF_FAMILIES


def _on_its_side(state: ConstraintState, seed: int, xy: np.ndarray) -> bool:
    """Test whether a point lies on the same side as a mirror seed.

    The side is that of the line of the seed, inside or outside for a lake ring.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.
    seed : int
        Id of the mirror seed. Set in `mesh.voronoi_constraints._clear_chain_links` or
        `mesh.voronoi_constraints._mirror_seed_for_river`.
    xy : np.ndarray
        Point (x, y) to test, in m. From `ConstraintState.seeds` or set in
        `mesh.voronoi_constraints._joins_chain`.

    Returns
    -------
    bool
        True on the same side, and always for a seed of another family than the lakes.
    """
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
    start, stop = state.vertices[state.segment_nodes[rows[0]]]
    left = cross_product_z(stop - start, point - start) > 0.0
    return left == (int(sides[0]) == 0)


def _ring_area(state: ConstraintState, line_id: int) -> object | None:
    """The polygon of a closed line, cached by line id; None for an open line.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.
    line_id : int
        Id of the canonical line. From `ConstraintState.seeds`.

    Returns
    -------
    object | None
        Polygon of the line, or None.
    """
    import shapely

    if line_id not in state.ring_areas:
        line = next((line for line in state.lines if line.line_id == line_id), None)
        area = None
        if line is not None and line.closed and len(line.coords) >= 4:
            area = shapely.Polygon(line.coords)
            shapely.prepare(area)
        state.ring_areas[line_id] = area
    return state.ring_areas[line_id]


def _mirror_seed_for_river(
    state: ConstraintState, candidates: Sequence[int], xy: np.ndarray
) -> int:
    """The river-proof mirror seed nearest to `xy` that keeps `xy` on its side.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.
    candidates : Sequence[int]
        Ids of the river-proof mirror seeds to choose from. Set in
        `mesh.voronoi_constraints._clear_around_chain_seeds` or
        `mesh.voronoi_constraints._vertex_seed_for_river`.
    xy : np.ndarray
        Point (x, y) of the seed that gives up its cell, in m. From `ConstraintState.seeds`.

    Returns
    -------
    int
        Id of the chosen seed.
    """
    seeds = state.seeds
    own = [seed for seed in candidates if _on_its_side(state, seed, xy)]
    pool = own or list(candidates)
    gap = [float(np.hypot(*(seeds.xy[seed] - xy))) for seed in pool]
    return int(pool[int(np.argmin(gap))])


def _protected_seeds(state: ConstraintState) -> set[int]:
    """List the mirror seeds a river crossing holds.

    They are the pairs of the active crossings and of the joined chains.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.

    Returns
    -------
    set[int]
        Seed ids.
    """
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
    """Whether a river-proof mirror seed may join the chain between `ends` instead of being dropped.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.
    seed : int
        Id of the intruding seed. Set in `mesh.voronoi_constraints._clear_chain_links`.
    chain : RiverChain
        River chain the seed would join. Set in `mesh.voronoi_constraints._clear_chain_links`.
    ends : np.ndarray
        The two seeds of the chain link, (2, 2), in m. From `ConstraintState.seeds`.

    Returns
    -------
    bool
        Whether it may join.
    """
    return (
        int(state.seeds.role[seed]) == SeedRole.MIRROR
        and _is_river_proof(state, seed)
        and all(_on_its_side(state, seed, end) for end in ends)
        and not np.isin(seed, state.seeds.resolved(chain.ids))
    )


def _beside_crossings(state: ConstraintState) -> dict[int, set[int]]:
    """Per chain seed, the line ids of the crossings its neighbours carry.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.

    Returns
    -------
    dict[int, set[int]]
        Line ids keyed by chain seed id.
    """
    beside: dict[int, set[int]] = {}
    for crossing in state.crossings:
        if not crossing.active:
            continue
        ids = state.chains[crossing.chain].ids
        pair = state.segment_seeds[crossing.segment]
        for k in np.flatnonzero(np.isin(ids, pair)).tolist():
            for j in (k - 1, k + 1):
                if 0 <= j < len(ids) and ids[j] not in pair:
                    beside.setdefault(int(ids[j]), set()).add(
                        int(state.segment_line[crossing.segment])
                    )
    return beside


def _clear_chain_links(state: ConstraintState) -> bool:
    """Keep the chord of each chain link empty of other seeds.

    A river-proof intruder joins the chain when it fits.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.

    Returns
    -------
    bool
        Whether a seed was removed or joined a chain.
    """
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
        found = tree.query_ball_point(middle, reach * (1.0 + REL_TOL))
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
                changed |= remove_seed(state, intruder, -1)
            break
    return changed


def _clear_vertex_circles(state: ConstraintState) -> bool:
    """The empty circle of a conformal vertex keeps no seed (Berge 2019).

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.

    Returns
    -------
    bool
        Whether a seed or a pair was dropped.
    """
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
        if not state.segment_conformal[mine].all():
            continue
        intruder = int(alive[min(found)])
        if not seeds.alive[intruder]:
            continue
        successor = _vertex_seed_for_river(state, mine, intruder)
        if successor >= 0:
            changed |= remove_seed(state, intruder, successor)
        elif _vertex_loses_pairs(state, mine, intruder, protected):
            changed |= any([drop_segment_pair(state, int(s)) for s in mine.tolist()])
        else:
            changed |= remove_seed(state, intruder, -1)
    return changed


def _vertex_seed_for_river(state: ConstraintState, mine: np.ndarray, intruder: int):
    """Find the mirror seed that takes the cell of an intruder.

    It applies when the intruder is a chain seed and the vertex is river-proof.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.
    mine : np.ndarray
        Ids of the segments at the vertex. From `ConstraintState.incident`.
    intruder : int
        Id of the seed inside the vertex circle. Set in
        `mesh.voronoi_constraints._clear_vertex_circles`.

    Returns
    -------
    int
        Id of the mirror seed, -1 when the rule does not apply.
    """
    seeds = state.seeds
    if int(seeds.role[intruder]) != SeedRole.CHAIN:
        return -1
    if any(
        state.family_names[int(f)] not in RIVER_PROOF_FAMILIES for f in state.segment_family[mine]
    ):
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
    """Whether the segments at the vertex drop their pairs against the intruder, by family priority.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.
    mine : np.ndarray
        Ids of the segments at the vertex. From `ConstraintState.incident`.
    intruder : int
        Id of the seed inside the vertex circle. Set in
        `mesh.voronoi_constraints._clear_vertex_circles`.
    protected : set[int]
        Ids of the segments that carry an active river crossing. Set in
        `mesh.voronoi_constraints._clear_vertex_circles`.

    Returns
    -------
    bool
        True when the segments at the vertex give up.
    """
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
        zip(state.segment_family[mine].tolist(), state.segment_line[mine].tolist(), strict=True)
    )
    rank_theirs = min(
        zip(state.segment_family[owners].tolist(), state.segment_line[owners].tolist(), strict=True)
    )
    return rank_mine >= rank_theirs


# %% step 8: the seeds of the boundary
def place_boundary_seeds(state: ConstraintState, *, step: float, pixel: float) -> None:
    """Step 8: seeds along every domain ring, between corners, river ends and line ends.

    `step` [m] is the sampling step of `positions_at_local_size` along each ring
    piece (the seeds themselves are placed at the local size), `pixel` [m] the
    raster pixel used to find the corners. The ends of the face lines that reach
    the boundary get their two seeds on the end circle first (`_line_end_seeds`),
    so the ring is seeded between fixed positions.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.
    step : float
        Sampling step along each ring piece in m, the smallest cell size times `[mesh.mirror_pairs]`
        outline_sample. Set in `mesh.voronoi_constraints.place_constraints`.
    pixel : float
        DEM pixel size in m, the larger of the two steps of the grid. Set in
        `mesh.voronoi._generated`.
    """
    import shapely

    river_ends = _river_ends(state)
    for ring_index, line in enumerate(polygon_rings(state.domain)):
        coords = np.asarray(line.coords)
        total = line.length
        start = int(np.lexsort((coords[:-1, 1], coords[:-1, 0]))[0])
        start_s = float(
            np.concatenate([[0.0], np.cumsum(np.hypot(*np.diff(coords, axis=0).T))])[start]
        )
        on_ring = shapely.distance(shapely.points(river_ends), line) <= state.boundary_tol
        fixed: list[tuple[float, np.ndarray | None]] = [
            (float(line.project(shapely.Point(xy))), None) for xy in river_ends[on_ring]
        ]
        for xy in _corners(line, pixel, state.pairs):
            s = float(line.project(shapely.Point(xy)))
            if all(_ring_gap(s, other, total) > state.boundary_tol for other, _ in fixed):
                fixed.append((s, xy))
        gaps = _line_end_seeds(state, line, coords, fixed, total)
        _ring_seeds(state, line, ring_index, fixed, gaps, total, start_s, step)


def _river_ends(state: ConstraintState) -> np.ndarray:
    """The first and last seed positions of every chain.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.

    Returns
    -------
    np.ndarray
        Positions (k, 2) in m.
    """
    ends = [state.seeds.xy[chain.ids[[0, -1]]] for chain in state.chains if chain.ids.size]
    return np.vstack(ends) if ends else np.empty((0, 2))


def _corners(line: object, pixel: float, pairs: PairNumbers) -> np.ndarray:
    """The vertices of the simplified ring whose direction change exceeds `outline_corner`.

    Parameters
    ----------
    line : object
        Ring of the domain (shapely LineString), from `grid.polygon_rings`.
    pixel : float
        DEM pixel size in m, the larger of the two steps of the grid. Set in
        `mesh.voronoi._generated`.
    pairs : PairNumbers
        Mirror pair numbers, from `[mesh.mirror_pairs]`.

    Returns
    -------
    np.ndarray
        Corner points, (k, 2).
    """
    import shapely

    tolerance = pairs.outline_simplify * pixel
    simple = shapely.get_coordinates(shapely.simplify(line, tolerance, preserve_topology=False))
    simple = simple[:-1]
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
    return simple[turn > math.radians(pairs.outline_corner)]


def _ring_gap(a: float, b: float, total: float) -> float:
    """The shorter distance from `a` to `b` along a ring of length `total`.

    Parameters
    ----------
    a : float
        Arc position on the ring, in m. Set in `mesh.voronoi_constraints._ring_seeds` or
        `mesh.voronoi_constraints.place_boundary_seeds`.
    b : float
        Other arc position, in m. Set in `mesh.voronoi_constraints._ring_seeds` or
        `mesh.voronoi_constraints.place_boundary_seeds`.
    total : float
        Length of the ring, in m. Set in `mesh.voronoi_constraints.place_boundary_seeds`.

    Returns
    -------
    float
        Distance in m.
    """
    gap = abs(a - b) % total
    return min(gap, total - gap)


def _line_end_seeds(
    state: ConstraintState,
    line: object,
    coords: np.ndarray,
    fixed: list[tuple[float, np.ndarray | None]],
    total: float,
) -> list[tuple[float, float]]:
    """The two boundary seeds at each face-line end that lies on the ring; returns their arcs.

    The seeds are where the end circle of radius `R_v` cuts the ring, on both
    sides of the end, far enough from the inward direction
    (`outline_angle`). A segment whose end cannot hold them loses its pair.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.
    line : object
        Ring of the domain (shapely LineString), from `grid.polygon_rings`.
    coords : np.ndarray
        Vertices of the ring, (n, 2), in m. Set in `mesh.voronoi_constraints.place_boundary_seeds`.
    fixed : list[tuple[float, np.ndarray | None]]
        Fixed positions as (arc length in m, point or None), extended in place. Set in
        `mesh.voronoi_constraints.place_boundary_seeds`.
    total : float
        Length of the ring, in m. Set in `mesh.voronoi_constraints.place_boundary_seeds`.

    Returns
    -------
    list[tuple[float, float]]
        Arc positions (before, after) of each pair of seeds.
    """
    import shapely

    gaps: list[tuple[float, float]] = []
    taken = [s for s, _ in fixed]
    for vertex in state.boundary_end_vertices:
        segments = state.incident(vertex)
        if (
            segments.size != 1
            or not state.segment_conformal[segments[0]]
            or not state.vertex_intact[vertex]
        ):
            continue
        v = state.vertices[vertex]
        if line.distance(shapely.Point(v)) > state.boundary_tol:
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
            drop_segment_pair(state, segment)
            continue
        s_before, s_after, xy = placed
        state.seeds.add(
            xy,
            SeedRole.BOUNDARY,
            state.h(xy),
            line=int(state.segment_line[segment]),
            family=int(state.segment_family[segment]),
            key=(1.0, int(state.segment_line[segment]), 1.0, [2.0, 3.0]),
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
    """The ring positions of the two end-circle crossings around the end, and their points.

    `along` are the arclengths of `points` along the ring. None when the two
    crossings are not on both sides of the end, or too close to the inward
    direction or to the segment's own pair.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.
    vertex : int
        Id of the line end vertex. Set in `mesh.voronoi_constraints._line_end_seeds`.
    segment : int
        Id of the segment that ends there. From `ConstraintState.incident`.
    points : np.ndarray
        Crossings of the end circle with the ring, (k, 2), from
        `mesh.voronoi_constraints.circle_segment_crossings`.
    along : np.ndarray
        Arc length of each crossing on the ring, in m. From
        `mesh.voronoi_constraints.circle_segment_crossings`.
    s_v : float
        Arc length of the line end on the ring, in m. Set in
        `mesh.voronoi_constraints._line_end_seeds`.
    total : float
        Length of the ring, in m. Set in `mesh.voronoi_constraints.place_boundary_seeds`.

    Returns
    -------
    tuple[float, float, np.ndarray] | None
        Arc positions before and after the end, and the two points (2, 2), or None.
    """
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
    nodes = state.segment_nodes[segment]
    w = state.vertices[nodes[1] if nodes[0] == vertex else nodes[0]]
    inward = unit_vector(w - v)
    radius = state.radius
    _, _, foot_of_pair, _ = pair_seeds(
        state.vertices[nodes[:1]], state.vertices[nodes[1:]], radius[nodes[:1]], radius[nodes[1:]]
    )
    at_vertex = (
        foot_of_pair[0] if nodes[0] == vertex else state.segment_length[segment] - foot_of_pair[0]
    )
    beta = float(seed_angle(np.asarray([at_vertex]), np.asarray([radius[vertex]]))[0])
    least = math.radians(state.pairs.outline_angle)
    margin = math.radians(state.pairs.sector_margin)
    sides = []
    for xy in (points[i_before], points[i_after]):
        direction = unit_vector(xy - v)
        alpha = math.acos(max(-1.0, min(1.0, float(np.dot(inward, direction)))))
        if alpha < least or alpha - beta < margin:
            return None
        sides.append(cross_product_z(inward, direction) > 0.0)
    if sides[0] == sides[1]:
        return None
    return s_before % total, s_after % total, np.vstack([points[i_before], points[i_after]])


def _inside_arc(s: float, low: float, high: float, total: float) -> bool:
    """Test whether a ring position lies on the arc from low to high.

    Parameters
    ----------
    s : float
        Arc position to test, in m. From `mesh.voronoi_constraints._end_neighbours` or set in
        `mesh.voronoi_constraints._line_end_seeds`.
    low : float
        Start of the arc, in m. From `mesh.voronoi_constraints._end_neighbours` or set in
        `mesh.voronoi_constraints._line_end_seeds`.
    high : float
        End of the arc, in m. From `mesh.voronoi_constraints._end_neighbours` or set in
        `mesh.voronoi_constraints._line_end_seeds`.
    total : float
        Length of the ring, in m. Set in `mesh.voronoi_constraints.place_boundary_seeds`.

    Returns
    -------
    bool
        Whether `s` is on the arc.
    """
    return (s - low) % total <= (high - low) % total


def _arcs_meet(a0: float, a1: float, b0: float, b1: float, total: float) -> bool:
    """Whether the ring arcs [a0, a1] and [b0, b1] share a point.

    Parameters
    ----------
    a0 : float
        Start of the first arc, in m. From `mesh.voronoi_constraints._end_neighbours`.
    a1 : float
        End of the first arc, in m. From `mesh.voronoi_constraints._end_neighbours`.
    b0 : float
        Start of the second arc, in m. Set in `mesh.voronoi_constraints._line_end_seeds`.
    b1 : float
        End of the second arc, in m. Set in `mesh.voronoi_constraints._line_end_seeds`.
    total : float
        Length of the ring, in m. Set in `mesh.voronoi_constraints.place_boundary_seeds`.

    Returns
    -------
    bool
        Whether the arcs meet.
    """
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
    """The boundary seeds of one ring, spaced at the local size between the fixed positions.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.
    line : object
        Ring of the domain (shapely LineString), from `grid.polygon_rings`.
    ring_index : int
        Rank of the ring in the domain. Set in `mesh.voronoi_constraints.place_boundary_seeds`.
    fixed : list[tuple[float, np.ndarray | None]]
        Fixed positions as (arc length in m, point or None). Set in
        `mesh.voronoi_constraints.place_boundary_seeds`.
    gaps : list[tuple[float, float]]
        Arcs that stay without seeds, from `mesh.voronoi_constraints._line_end_seeds`.
    total : float
        Length of the ring, in m. Set in `mesh.voronoi_constraints.place_boundary_seeds`.
    start_s : float
        Arc length of the lowest ring vertex in (x, y), in m. Set in
        `mesh.voronoi_constraints.place_boundary_seeds`.
    step : float
        Sampling step along each ring piece, in m. Set in
        `mesh.voronoi_constraints.place_constraints`.
    """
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
            abs(g0 - s0) <= state.boundary_tol and _ring_gap(g1, s1, total) <= state.boundary_tol
            for g0, g1 in gaps
        ):
            continue
        piece = _ring_piece(line, s0, span, total)
        inner, along, _ = positions_at_local_size(
            piece, step, state.h, ring=len(stops) == 1, numbers=state.line_numbers
        )
        points.extend(inner)
        positions.extend(((s0 + along) % total).tolist())
    if not points:
        return
    xy = np.vstack(points)
    rel = (np.asarray(positions) - start_s) % total
    state.seeds.add(
        xy, SeedRole.BOUNDARY, state.h(xy), line=-1, family=-1, key=(2.0, ring_index, rel, 0.0)
    )


def _ring_piece(line: object, start: float, span: float, total: float) -> object:
    """The piece of the ring from `start` over `span`, wrapping past the end when needed.

    Parameters
    ----------
    line : object
        Ring (shapely LineString). Set in `mesh.voronoi_constraints.place_boundary_seeds`.
    start : float
        Arc length where the piece starts, in m. Set in `mesh.voronoi_constraints._ring_seeds`.
    span : float
        Length of the piece, in m. Set in `mesh.voronoi_constraints._ring_seeds`.
    total : float
        Length of the ring, in m. Set in `mesh.voronoi_constraints.place_boundary_seeds`.

    Returns
    -------
    object
        LineString of the piece.
    """
    import shapely
    import shapely.ops

    stop = start + span
    if stop <= total:
        return shapely.ops.substring(line, start, stop)
    head = shapely.get_coordinates(shapely.ops.substring(line, start, total))
    tail = shapely.get_coordinates(shapely.ops.substring(line, 0.0, stop - total))
    return shapely.LineString(np.vstack([head, tail[1:]]))


# %% the plan the rest of the generator reads


@dataclass(frozen=True, eq=False)
class ConstraintSeeds:
    """The constraint seeds in canonical order, local frame: seed `i` becomes cell `i`.

    `xy` ``(n, 2)`` [m]; `size` ``(n,)`` local cell size at the seed [m].

    Parameters
    ----------
    xy : np.ndarray
        Seed positions, (n, 2), in m, local frame.
    size : np.ndarray
        Local cell size at each seed, in m.
    """

    xy: np.ndarray
    size: np.ndarray


@dataclass(frozen=True, eq=False)
class FaceLineState:
    """The face lines after the Berge rules, local frame.

    `vertices` ``(n, 2)`` [m] and `radius` ``(n,)`` [m] per vertex;
    `vertex_conformal` ``(n,)``: the vertices whose circle is complete;
    `segment_nodes` ``(m, 2)``; `segment_seeds` ``(m, 2)`` seed ids of the pair,
    -1 when the segment yielded; `segment_conformal` ``(m,)``; `segment_family`
    ``(m,)``; `zone_left`/`zone_right` ``(m,)`` per segment;
    `shared_segment` ``(k,)``, `shared_family` ``(k,)``, `shared_reversed`
    ``(k,)``: the segments of the shared stretches, their family, and whether
    the stretch runs against the segment direction.

    Parameters
    ----------
    vertices : np.ndarray
        Face line vertices, (n, 2), in m, local frame.
    radius : np.ndarray
        Circle radius of each vertex, in m.
    vertex_conformal : np.ndarray
        True for the vertices whose circle is complete.
    segment_nodes : np.ndarray
        The two vertex ids of each segment, (m, 2).
    segment_seeds : np.ndarray
        Seed ids of the pair of each segment, (m, 2), -1 when the segment yielded.
    segment_conformal : np.ndarray
        True for the segments that keep their pair.
    segment_family : np.ndarray
        Family index of each segment.
    zone_left : np.ndarray
        Zone index on the left of each segment, -1 without a zone.
    zone_right : np.ndarray
        Zone index on the right of each segment, -1 without a zone.
    shared_segment : np.ndarray
        Segments of the shared stretches.
    shared_family : np.ndarray
        Family of each shared segment.
    shared_reversed : np.ndarray
        True where the stretch runs against the segment direction.
    """

    vertices: np.ndarray
    radius: np.ndarray
    vertex_conformal: np.ndarray
    segment_nodes: np.ndarray
    segment_seeds: np.ndarray
    segment_conformal: np.ndarray
    segment_family: np.ndarray
    zone_left: np.ndarray
    zone_right: np.ndarray
    shared_segment: np.ndarray
    shared_family: np.ndarray
    shared_reversed: np.ndarray


@dataclass(frozen=True, eq=False)
class ConstraintPlan:
    """What the constraint stage hands to the rest of the generator.

    Parameters
    ----------
    seeds : ConstraintSeeds
        Constraint seeds in canonical order.
    faces : FaceLineState
        Face lines after the rules of Berge 2019.
    chains : tuple[Chain, ...]
        Cell chains of the river lines.
    family_names : tuple[str, ...]
        Name of each family index.
    source_lines : dict[str, tuple]
        Source geometry of each family name, in the local frame.
    notes : tuple[str, ...], optional
        Notes of the stage.
    """

    seeds: ConstraintSeeds
    faces: FaceLineState
    chains: tuple[Chain, ...]
    family_names: tuple[str, ...]
    source_lines: dict[str, tuple]
    notes: tuple[str, ...] = ()


def place_constraints(
    domain: object,
    specs: Sequence[LineFamily],
    zone_names: tuple[str, ...],
    pixel: float,
    frame: LocalFrame,
    h: SizeSampler,
    options: MeshOptions | None = None,
) -> ConstraintPlan:
    """Place the constraint seeds of the lines `specs` in the local `frame`, sizes from `h`.

    The steps of the module docstring, in order; `pixel` [m] is the raster pixel
    of the plan. `options` gives the numbers of `[mesh]`, the defaults without it. Returns the
    `ConstraintPlan` in canonical seed order.

    Parameters
    ----------
    domain : object
        Domain to mesh in the world frame, from `MeshPlan.domain`.
    specs : Sequence[LineFamily]
        Line families, clipped and resampled. From `mesh.voronoi._prepared`.
    zone_names : tuple[str, ...]
        Zone names of the lines, from `mesh.families.zone_names`.
    pixel : float
        DEM pixel size in m, the larger of the two steps of the grid. Set in
        `mesh.voronoi._generated`.
    frame : LocalFrame
        Local frame, from `mesh.voronoi_lines.local_frame`.
    h : SizeSampler
        Cell size at any local point, from `mesh.voronoi_lines.SizeSampler`.
    options : MeshOptions | None, optional
        Mesh options, from `[mesh]`, the defaults when None.

    Returns
    -------
    ConstraintPlan
        Constraint plan.
    """
    import shapely

    options = options or MeshOptions()
    pairs, merge = options.mirror_pairs, options.touch.vertex_merge
    domain = shapely.normalize(frame.to_local(domain))
    shapely.prepare(domain)
    xmin, ymin, xmax, ymax = domain.bounds
    boundary_tol = options.voronoi.outline * max(xmax - xmin, ymax - ymin)
    specs = sorted(specs, key=family_sort_key)
    family_names = tuple(spec.name for spec in specs)
    state = ConstraintState(
        domain=domain,
        boundary_tol=boundary_tol,
        h=h,
        family_names=family_names,
        merge=merge,
        pairs=pairs,
        line_numbers=options.lines,
    )
    lines, shared, notes = canonical_lines(specs, frame, domain, boundary_tol, zone_names, merge)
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
    place_boundary_seeds(state, step=h.h_min * pairs.outline_sample, pixel=pixel)
    resolve_conflicts(state)
    return _assemble(state, specs, notes)


# %% step 9: the constraint plan
def _assemble(
    state: ConstraintState, specs: Sequence[LineFamily], notes: tuple[str, ...]
) -> ConstraintPlan:
    """Step 9: the constraint plan in canonical order, seed `i` becoming cell `i`.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.
    specs : Sequence[LineFamily]
        Line families in the order of the family indices. Set in
        `mesh.voronoi_constraints.place_constraints`.
    notes : tuple[str, ...]
        Notes of the canonical lines, from `mesh.voronoi_lines.canonical_lines`.

    Returns
    -------
    ConstraintPlan
        Constraint plan.
    """
    seeds = state.seeds
    alive = np.flatnonzero(seeds.alive)
    key = seeds.sort[alive]
    order = alive[np.lexsort((key[:, 3], key[:, 2], key[:, 1], key[:, 0]))]
    final = np.full(len(seeds.xy), -1, dtype=np.int64)
    final[order] = np.arange(order.size)
    segment_seeds = np.where(
        state.segment_seeds >= 0, final[np.maximum(state.segment_seeds, 0)], -1
    )
    constraint = ConstraintSeeds(
        xy=seeds.xy[order],
        size=seeds.size[order],
    )
    vertex_conformal = np.zeros(len(state.vertices), dtype=bool)
    vertex_conformal[conformal_vertices(state)] = True
    line_by_id = {line.line_id: line for line in state.lines}
    line_of_segment = [line_by_id[line_id] for line_id in state.segment_line.tolist()]
    faces = FaceLineState(
        vertices=state.vertices,
        radius=state.radius,
        vertex_conformal=vertex_conformal,
        segment_nodes=state.segment_nodes,
        segment_seeds=segment_seeds,
        segment_conformal=state.segment_conformal.copy(),
        segment_family=state.segment_family,
        zone_left=np.asarray([line.zone_left for line in line_of_segment], dtype=np.int32),
        zone_right=np.asarray([line.zone_right for line in line_of_segment], dtype=np.int32),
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
    """Build the chains of the cell lines on their final cell ids.

    Each chain carries the offset in m of its joined seeds.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.
    specs : Sequence[LineFamily]
        Line families in the order of the family indices. Set in
        `mesh.voronoi_constraints.place_constraints`.
    final : np.ndarray
        Cell id of each seed, -1 for a removed seed. Set in `mesh.voronoi_constraints._assemble`.
    order : np.ndarray
        Seed id of each cell. Set in `mesh.voronoi_constraints._assemble`.

    Returns
    -------
    tuple[Chain, ...]
        Chains.
    """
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
            Chain(family=specs[chain.line.family].name, chain_id=rank, cells=ids, offset_m=offset)
        )
    return tuple(chains)


def _source_lines(state: ConstraintState, specs: Sequence[LineFamily]):
    """The source geometry of each family: chains, face lines and shared stretches.

    Parameters
    ----------
    state : ConstraintState
        Working state of the constraint stage, from `mesh.voronoi_constraints.place_constraints`.
    specs : Sequence[LineFamily]
        Line families in the order of the family indices. Set in
        `mesh.voronoi_constraints.place_constraints`.

    Returns
    -------
    dict
        Shapely lines of each family name.
    """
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
