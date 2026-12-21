"""The Voronoi mesh engine: polygons around generators, orthogonal to their neighbours.

`seeds = "generated"` places the generators itself. River seeds, Berge mirror pairs on the
face lines and boundary seeds come first (`voronoi_constraints.py`), then free seeds drawn
from the plan seed and relaxed by a weighted Lloyd iteration. GEOS tessellates them, and
every face lies on the perpendicular bisector of its two generators. `seeds = "triangulation"`
takes the vertices of a triangulation read from a file as the generators. The engine takes the
second path exactly when the plan carries a triangulation.

The free seeds come from an explicit `numpy.random.Generator` and no global state, so one
plan gives one mesh on one platform and one GEOS version. Every step of a generated mesh
works in a local frame centred on a multiple of 1 km. The gates G0 to G6 stop the build with
a `MeshError` on any fault, they are never a warning.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

from hydromodpy.errors import MeshError
from hydromodpy.grid import (
    BOX_SIDES,
    VERTEX_MERGE_M,
    Chain,
    FaceTable,
    Geometry,
    Grid,
    amend,
    box_side_of_edges,
    edge_between,
    vertex_keys,
)
from hydromodpy.grid import (
    geometry as geometry_of,
)
from hydromodpy.mesh.cells import annotate_side_cells, components_without
from hydromodpy.mesh.families import (
    stack_faces,
)
from hydromodpy.mesh.families import (
    zone_names as zone_names_of,
)
from hydromodpy.mesh.linework import resample_families
from hydromodpy.mesh.options import MeshOptions
from hydromodpy.mesh.plan import MeshPlan, SizeField
from hydromodpy.mesh.quality import DEGENERATE_FACE_M, RELATIVE_FACE_TOLERANCE, mixed_cells
from hydromodpy.mesh.voronoi_constraints import ConstraintPlan, FaceLineState, place_constraints
from hydromodpy.mesh.voronoi_lines import CIRCLE_SHRINK, LocalFrame, SizeSampler, local_frame


def _generation_error(message: str) -> MeshError:
    """The error of a generation that cannot go on."""
    return MeshError(message, code="E301")


# -- free seeds -----------------------------------------------------------------------

DRAW_BLOCK = 1 << 20
"""Candidates ``(x, y, u)`` drawn per block. Fixed: the seeds depend on it."""

MAX_DRAW_BLOCKS = 1000
"""Blocks drawn before the domain is declared saturated by its constraint seeds."""

MORTON_STEP_M = 1.0
"""Cell of the fixed grid that orders the free seeds [m]."""

_NEAREST_DISKS = 8
"""Nearest disk centers a point is tested against."""

_MIN_SLICE = 4096
"""Fewest candidates tested at once."""

_MORTON_BITS = 32


def free_seed_count(h: SizeSampler, domain: object, n_constraint: int) -> int:
    """Number of free seeds: ``round(sum of A_pixel / h_pixel^2) - n_constraint``, at least 0."""
    import shapely

    centres, pixel_area = h.pixel_centres()
    inside = shapely.contains_xy(domain, centres[:, 0], centres[:, 1])
    sizes = h.field.values.ravel()[inside]
    target = round(float(np.sum(pixel_area / sizes**2)))
    return max(0, target - int(n_constraint))


def sample_free_seeds(
    rng: np.random.Generator,
    h: SizeSampler,
    domain: object,
    constraint_xy: np.ndarray,
    constraint_radius: np.ndarray,
    n: int,
) -> np.ndarray:
    """Draw *n* free seeds ``(n, 2)`` in the local *domain*, in the order of the draw."""
    import shapely

    if n <= 0:
        return np.empty((0, 2))
    shapely.prepare(domain)
    protection = DiskSet(constraint_xy, constraint_radius)
    xmin, ymin, xmax, ymax = domain.bounds
    kept: list[np.ndarray] = []
    found = 0
    for _ in range(MAX_DRAW_BLOCKS):
        draw = rng.random((DRAW_BLOCK, 3))
        xy = np.column_stack([xmin + (xmax - xmin) * draw[:, 0], ymin + (ymax - ymin) * draw[:, 1]])
        xy = xy[draw[:, 2] < (h.h_min / h(xy)) ** 2]
        # Candidates are tested in slices sized on what is missing; the kept
        # seeds are the first ones of the draw that pass, whatever the slicing.
        start = 0
        while found < n and start < len(xy):
            stop = start + max(2 * (n - found), _MIN_SLICE)
            batch = xy[start:stop]
            batch = batch[shapely.contains_xy(domain, batch[:, 0], batch[:, 1])]
            batch = batch[~protection.contains(batch)][: n - found]
            kept.append(batch)
            found += len(batch)
            start = stop
        if found == n:
            return np.vstack(kept)
    raise MeshError(
        f"the constraint seeds saturate the domain: {found} of {n} free seeds found in "
        f"{MAX_DRAW_BLOCKS} blocks of {DRAW_BLOCK} candidates, use a coarser cell_size",
        code="E301",
    )


class DiskSet:
    """Disks ``(center, radius)`` in the local frame, tested against their nearest centers."""

    def __init__(self, center: np.ndarray, radius: np.ndarray) -> None:
        """Index the centers ``(k, 2)``; one radius [m] per center."""
        from scipy.spatial import cKDTree

        self.center = np.asarray(center, dtype=np.float64).reshape(-1, 2)
        radius = np.asarray(radius, dtype=np.float64).ravel()
        if radius.size != len(self.center):
            raise ValueError("a disk set needs one radius per centre")
        self.radius = radius
        self._k = min(_NEAREST_DISKS, len(self.center))
        self._tree = cKDTree(self.center) if self._k else None
        self._reach = float(radius.max(initial=0.0))
        self.padded = np.r_[radius, 0.0]

    def _inside(self, points: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Mask and ids ``(n, k)`` of the nearest disks that strictly hold each point."""
        if self._tree is None or not len(points):
            empty = np.zeros((len(points), max(self._k, 1)), dtype=bool)
            return empty, np.zeros(empty.shape, dtype=np.int64)
        distance, index = self._tree.query(points, k=self._k, distance_upper_bound=self._reach)
        distance = distance.reshape(len(points), self._k)
        index = index.reshape(len(points), self._k)
        return distance < self.padded[index], index

    def contains(self, points: np.ndarray) -> np.ndarray:
        """Mask of the points ``(n, 2)`` strictly inside a disk."""
        return self._inside(points)[0].any(axis=1)

    def project_out(self, points: np.ndarray, previous: np.ndarray) -> np.ndarray:
        """Move each point inside a disk radially onto the circle of the nearest such disk."""
        inside, index = self._inside(points)
        rows = np.flatnonzero(inside.any(axis=1))
        if not rows.size:
            return points
        disk = index[rows, np.argmax(inside[rows], axis=1)]
        centre = self.center[disk]
        offset = points[rows] - centre
        length = np.hypot(*offset.T)
        at_centre = length == 0.0
        offset[at_centre] = previous[rows][at_centre] - centre[at_centre]
        length[at_centre] = np.hypot(*offset[at_centre].T)
        moved = points.copy()
        stuck = length == 0.0
        length[stuck] = 1.0
        moved[rows] = centre + offset * (self.radius[disk] / length)[:, None]
        moved[rows[stuck]] = previous[rows[stuck]]
        return moved


def morton_order(xy: np.ndarray, step: float = MORTON_STEP_M) -> np.ndarray:
    """Permutation that sorts local points ``(n, 2)`` by Morton key, then by x and y."""
    points = np.asarray(xy, dtype=np.float64).reshape(-1, 2)
    if not len(points):
        return np.empty(0, dtype=np.int64)
    cells = np.floor(points / step).astype(np.int64)
    cells -= cells.min(axis=0)
    if cells.max() >= 1 << _MORTON_BITS:
        raise MeshError(
            f"the seeds span more than 2^{_MORTON_BITS} cells of {step} m along an axis, "
            "mesh a smaller domain",
            code="E301",
        )
    key = _spread(cells[:, 0].astype(np.uint64)) | (
        _spread(cells[:, 1].astype(np.uint64)) << np.uint64(1)
    )
    return np.lexsort((points[:, 1], points[:, 0], key))


def _spread(value: np.ndarray) -> np.ndarray:
    """Insert a zero bit after each of the 32 low bits of *value*."""
    v = value & np.uint64(0xFFFFFFFF)
    v = (v | (v << np.uint64(16))) & np.uint64(0x0000FFFF0000FFFF)
    v = (v | (v << np.uint64(8))) & np.uint64(0x00FF00FF00FF00FF)
    v = (v | (v << np.uint64(4))) & np.uint64(0x0F0F0F0F0F0F0F0F)
    v = (v | (v << np.uint64(2))) & np.uint64(0x3333333333333333)
    return (v | (v << np.uint64(1))) & np.uint64(0x5555555555555555)


# -- Lloyd relaxation -----------------------------------------------------------------

LLOYD_TOLERANCE = 0.01
"""Default stop of the Lloyd iterations: the move rms under this share of the size."""

LLOYD_CAP = 25
"""Most Lloyd iterations."""

BERGE_CIRCLE_SCALE = 1.02
"""Hard radius of a Berge ball, as a multiple of its radius ``R_v``."""

GABRIEL_SCALE = 0.51
"""Hard radius of the Gabriel disk of a chain segment, as a multiple of its length."""

PROTECTION_SHARE = 0.6
"""Protection radius in Lloyd, as a share of the size ``h(c)`` at the constraint seed."""


def constraint_disks(plan: ConstraintPlan) -> tuple[DiskSet, DiskSet]:
    """The hard and the protection disks of the relaxation, in the local frame of *plan*."""
    faces, seeds = plan.faces, plan.seeds
    conformal = np.flatnonzero(faces.conformal)
    start, end = _chain_links(plan)
    hard = DiskSet(
        np.vstack([np.asarray(faces.vertices[conformal], dtype=np.float64), 0.5 * (start + end)]),
        np.concatenate(
            [
                BERGE_CIRCLE_SCALE * np.asarray(faces.radius[conformal], dtype=np.float64),
                GABRIEL_SCALE * np.hypot(*(end - start).T),
            ]
        ),
    )
    protect = DiskSet(seeds.xy, PROTECTION_SHARE * np.asarray(seeds.radius, dtype=np.float64))
    return hard, protect


def _chain_links(plan: ConstraintPlan) -> tuple[np.ndarray, np.ndarray]:
    """Start and end ``(k, 2)`` of each link between two distinct chain seeds."""
    xy = np.asarray(plan.seeds.xy, dtype=np.float64)
    starts, ends = [], []
    for chain in plan.chains:
        ids = chain.cells
        link = ids[:-1] != ids[1:]
        starts.append(xy[ids[:-1][link]])
        ends.append(xy[ids[1:][link]])
    if not starts:
        return np.empty((0, 2)), np.empty((0, 2))
    return np.vstack(starts), np.vstack(ends)


def weighted_centroids(cells: np.ndarray, seeds: np.ndarray, h: SizeSampler) -> np.ndarray:
    """Centroid ``(n, 2)`` of each cell for the density ``h^-4``, one point per fan triangle."""
    import shapely

    rings = shapely.get_exterior_ring(cells)
    coords, owner = shapely.get_coordinates(rings, return_index=True)
    same = owner[1:] == owner[:-1]
    a, b, cell = coords[:-1][same], coords[1:][same], owner[:-1][same]
    s = seeds[cell]
    area = 0.5 * (
        (a[:, 0] - s[:, 0]) * (b[:, 1] - s[:, 1]) - (b[:, 0] - s[:, 0]) * (a[:, 1] - s[:, 1])
    )
    point = (a + b + s) / 3.0
    weight = area * (h.h_min / h(point)) ** 4
    total = np.bincount(cell, weights=weight, minlength=len(seeds))
    x = np.bincount(cell, weights=weight * point[:, 0], minlength=len(seeds))
    y = np.bincount(cell, weights=weight * point[:, 1], minlength=len(seeds))
    centroid = np.array(seeds, dtype=np.float64, copy=True)
    ok = total != 0.0
    centroid[ok] = np.column_stack([x[ok], y[ok]]) / total[ok, None]
    return centroid


def relax(
    seeds: np.ndarray,
    n_fixed: int,
    h: SizeSampler,
    domain: object,
    hard: DiskSet,
    protect: DiskSet,
    *,
    tolerance: float,
) -> np.ndarray:
    """Relax the seeds after the first `n_fixed`, all in the local frame.

    A free seed is projected out of the hard disks, then out of the protection disks, and
    never ends in a hard disk. Stops when the root mean square of the moves of an iteration,
    each as a share of the local size, is under `tolerance`, or after `LLOYD_CAP` iterations.
    """
    import shapely

    points = np.array(seeds, dtype=np.float64, copy=True)
    fixed = int(n_fixed)
    if len(points) - fixed <= 0:
        return points
    shapely.prepare(domain)
    envelope = voronoi_envelope(domain, h.h_max)
    for _ in range(LLOYD_CAP):
        cells = voronoi_cells(points, domain, envelope)
        previous = points[fixed:]
        target = weighted_centroids(cells[fixed:], previous, h)
        target = hard.project_out(target, previous)
        target = protect.project_out(target, previous)
        refused = hard.contains(target) | ~shapely.contains_xy(domain, target[:, 0], target[:, 1])
        target[refused] = previous[refused]
        move = np.hypot(*(target - previous).T) / h(target)
        rms = float(np.sqrt(np.mean(move**2)))
        points[fixed:] = target
        if rms < tolerance:
            break
    return points


# -- tessellation ---------------------------------------------------------------------

ORPHAN_AREA_SHARE = 1.0e-12
"""A clipped piece away from its seed counts as an orphan above this share of the domain area."""

BOUNDARY_SEED_ROUNDS = 3
"""Rounds of boundary seeds added for orphan pieces and holed cells."""

_ENVELOPE_SIZES = 10.0
"""The envelope extends at least this many largest cell sizes past the domain."""

MAX_LISTED = 20
"""Faulty cells named in an error message."""

_SEED_GAP_SHARE = 1.0e-9
"""An added boundary seed closer than this share of the domain extent to a seed is dropped."""

_POLYGON = 3


@dataclass(frozen=True, eq=False)
class Tessellation:
    """Clipped cells of the seeds; boundary seeds added for orphans sit at ``n_fixed``."""

    seeds: np.ndarray
    n_fixed: int
    cells: np.ndarray
    boundary_seeds_added: int


@dataclass(frozen=True, eq=False)
class CellTopology:
    """Shared vertices ``(m, 2)`` and one ring of vertex ids per cell, in seed order."""

    vertices: np.ndarray
    rings: tuple[np.ndarray, ...]


def voronoi_envelope(domain: object, h_max: float) -> object:
    """Box around the domain, larger than it by ``max(extent, 10 h_max)`` on each side."""
    import shapely

    xmin, ymin, xmax, ymax = domain.bounds
    margin = max(xmax - xmin, ymax - ymin, _ENVELOPE_SIZES * float(h_max))
    return shapely.box(xmin - margin, ymin - margin, xmax + margin, ymax + margin)


def voronoi_cells(seeds: np.ndarray, domain: object, envelope: object) -> np.ndarray:
    """One clipped polygon per seed ``(n, 2)``, in seed order, all in the local frame."""
    cells, _ = _clipped(np.asarray(seeds, dtype=np.float64), domain, envelope)
    return cells


def tessellate(
    seeds: np.ndarray,
    n_fixed: int,
    domain: object,
    envelope: object,
    *,
    rounds: int = BOUNDARY_SEED_ROUNDS,
) -> Tessellation:
    """Clip the cells; give each orphan piece and each hole inside one cell a boundary seed."""
    import shapely

    points = np.asarray(seeds, dtype=np.float64)
    fixed = int(n_fixed)
    shapely.prepare(domain)
    boundary = domain.boundary
    min_gap = _SEED_GAP_SHARE * max(_extent(domain), 1.0)
    added = 0
    cells, orphans = _clipped(points, domain, envelope)
    for _ in range(rounds):
        candidates = np.vstack([_orphan_seeds(orphans, boundary), _hole_seeds(cells, points)])
        candidates = _far_from(candidates, points, min_gap)
        if not len(candidates):
            break
        points = np.vstack([points[:fixed], candidates, points[fixed:]])
        fixed += len(candidates)
        added += len(candidates)
        cells, orphans = _clipped(points, domain, envelope)
    return Tessellation(seeds=points, n_fixed=fixed, cells=cells, boundary_seeds_added=added)


def cell_topology(cells: np.ndarray, frame: LocalFrame) -> CellTopology:
    """Shared vertices and rings of the exterior rings of *cells*, all in the local frame."""
    import shapely

    rings = shapely.get_exterior_ring(np.asarray(cells))
    coords, owner = shapely.get_coordinates(rings, return_index=True)
    closing = np.r_[owner[1:] != owner[:-1], True]
    coords, owner = coords[~closing], owner[~closing]
    vertex_of = _merged_vertices(coords)
    keep = _new_corner(vertex_of, owner)
    coords, vertex_of, owner = coords[keep], vertex_of[keep], owner[keep]
    counts = np.bincount(owner, minlength=len(cells))
    short = np.flatnonzero(counts < 3)
    if short.size:
        seeds = [shapely.get_coordinates(cells[i])[0] for i in short[:MAX_LISTED]]
        world = frame.to_world(np.asarray(seeds).reshape(-1, 2))
        listed = "; ".join(
            f"cell {int(i)} near ({x:.3f}, {y:.3f})"
            for i, (x, y) in zip(short[:MAX_LISTED], world, strict=True)
        )
        raise _generation_error(
            f"gate G5: {short.size} cells keep fewer than 3 corners after the 1 mm vertex "
            f"merge: {listed}"
        )
    _, compact = np.unique(vertex_of, return_inverse=True)
    first = np.full(int(compact.max()) + 1, len(coords), dtype=np.int64)
    np.minimum.at(first, compact, np.arange(len(compact)))
    vertices = coords[first]
    return CellTopology(
        vertices=vertices,
        rings=tuple(np.split(compact.astype(np.int64), np.cumsum(counts)[:-1])),
    )


def _extent(domain: object) -> float:
    """Largest side of the domain bounding box [m]."""
    xmin, ymin, xmax, ymax = domain.bounds
    return max(xmax - xmin, ymax - ymin)


def _clipped(seeds: np.ndarray, domain: object, envelope: object) -> tuple[np.ndarray, np.ndarray]:
    """The clipped cell of each seed, and the orphan pieces left by the clip."""
    import shapely
    import shapely.errors

    try:
        collection = shapely.voronoi_polygons(
            shapely.multipoints(seeds), extend_to=envelope, ordered=True
        )
    except shapely.errors.GEOSException as error:
        raise _generation_error(f"GEOS Voronoi failed, two seeds coincide: {error}") from error
    cells = np.asarray(shapely.get_parts(collection))
    if len(cells) != len(seeds):
        raise _generation_error(
            f"GEOS returned {len(cells)} Voronoi cells for {len(seeds)} seeds: two seeds coincide"
        )
    shapely.prepare(domain)
    cut = np.flatnonzero(~shapely.contains_properly(domain, cells))
    orphans = np.empty(0, dtype=object)
    if cut.size:
        clipped = shapely.intersection(cells[cut], domain)
        single = shapely.get_type_id(clipped) == _POLYGON
        cells[cut[single]] = clipped[single]
        split = np.flatnonzero(~single)
        if split.size:
            kept, orphans = _seed_pieces(clipped[split], seeds[cut[split]], cut[split])
            cells[cut[split]] = kept
            orphans = orphans[shapely.area(orphans) > ORPHAN_AREA_SHARE * domain.area]
    return cells, orphans


def _seed_pieces(
    clipped: np.ndarray, seeds: np.ndarray, ids: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """The piece of each multi-part clip nearest its seed, and the other polygonal pieces."""
    import shapely

    parts, owner = shapely.get_parts(clipped, return_index=True)
    polygonal = (shapely.get_type_id(parts) == _POLYGON) & (shapely.area(parts) > 0.0)
    parts, owner = parts[polygonal], owner[polygonal]
    missing = np.setdiff1d(np.arange(len(clipped)), owner)
    if missing.size:
        raise _generation_error(
            "gate G0: no part of the cell of seed(s) "
            f"{ids[missing][:MAX_LISTED].tolist()} lies inside the domain"
        )
    distance = shapely.distance(parts, shapely.points(seeds[owner]))
    order = np.lexsort((distance, owner))
    first = order[np.r_[True, owner[order][1:] != owner[order][:-1]]]
    is_kept = np.zeros(len(parts), dtype=bool)
    is_kept[first] = True
    return parts[first], parts[~is_kept]


def _orphan_seeds(orphans: np.ndarray, boundary: object) -> np.ndarray:
    """Boundary points nearest the centroids of the orphan pieces, ``(k, 2)``."""
    import shapely

    if not len(orphans):
        return np.empty((0, 2))
    lines = shapely.shortest_line(boundary, shapely.centroid(orphans))
    return shapely.get_coordinates(shapely.get_point(lines, 0))


def _hole_seeds(cells: np.ndarray, seeds: np.ndarray) -> np.ndarray:
    """A point of each hole ring that a cell wraps, the farthest from the cell seed."""
    import shapely

    holed = np.flatnonzero(shapely.get_num_interior_rings(cells) > 0)
    if not holed.size:
        return np.empty((0, 2))
    rings, owner = shapely.get_rings(cells[holed], return_index=True)
    interior = np.r_[False, owner[1:] == owner[:-1]]
    coords, ring_of = shapely.get_coordinates(rings[interior], return_index=True)
    cell_of = holed[owner[interior][ring_of]]
    distance = np.hypot(*(coords - seeds[cell_of]).T)
    order = np.lexsort((-distance, ring_of))
    first = order[np.r_[True, ring_of[order][1:] != ring_of[order][:-1]]]
    return coords[first]


def _far_from(candidates: np.ndarray, seeds: np.ndarray, gap: float) -> np.ndarray:
    """The distinct candidates farther than *gap* from every seed and from each other."""
    from scipy.spatial import cKDTree

    if not len(candidates):
        return candidates
    candidates = candidates[np.sort(np.unique(candidates, axis=0, return_index=True)[1])]
    distance, _ = cKDTree(seeds).query(candidates, k=1)
    candidates = candidates[distance > gap]
    if len(candidates) > 1:
        close = cKDTree(candidates).query_pairs(gap, output_type="ndarray")
        candidates = np.delete(candidates, np.unique(close.max(axis=1)), axis=0)
    return candidates


def _merged_vertices(coords: np.ndarray) -> np.ndarray:
    """Vertex id of each corner: 1 mm key, then keys closer than 1 mm merged."""
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components
    from scipy.spatial import cKDTree

    key = vertex_keys(coords)
    _, first, inverse = np.unique(key, return_index=True, return_inverse=True)
    rank = np.empty(len(first), dtype=np.int64)
    rank[np.argsort(first, kind="stable")] = np.arange(len(first))
    unique_xy = coords[np.sort(first)]
    vertex_of = rank[inverse.ravel()]
    pairs = cKDTree(unique_xy).query_pairs(VERTEX_MERGE_M, output_type="ndarray")
    if not len(pairs):
        return vertex_of
    n = len(unique_xy)
    graph = coo_matrix((np.ones(len(pairs)), (pairs[:, 0], pairs[:, 1])), shape=(n, n))
    _, label = connected_components(graph, directed=False)
    representative = np.full(label.max() + 1, n, dtype=np.int64)
    np.minimum.at(representative, label, np.arange(n))
    return representative[label][vertex_of]


def _new_corner(vertex_of: np.ndarray, owner: np.ndarray) -> np.ndarray:
    """Mask of the corners that differ from the previous corner of their ring, cyclically."""
    same_ring = np.r_[False, owner[1:] == owner[:-1]]
    keep = ~(same_ring & (vertex_of == np.r_[-1, vertex_of[:-1]]))
    starts = np.flatnonzero(~same_ring)
    ends = np.r_[starts[1:], len(owner)] - 1
    # After the run removal the last kept corner of a ring may repeat its first one.
    last_kept = _last_kept(keep, starts, ends)
    repeat = (last_kept != starts) & (vertex_of[last_kept] == vertex_of[starts])
    keep[last_kept[repeat]] = False
    return keep


def _last_kept(keep: np.ndarray, starts: np.ndarray, ends: np.ndarray) -> np.ndarray:
    """Index of the last kept corner of each ring ``[start, end]``."""
    position = np.where(keep, np.arange(len(keep)), -1)
    running = np.maximum.accumulate(position)
    return running[ends]


# -- gates ----------------------------------------------------------------------------

AREA_GATE_REL = 1.0e-9
"""G4: largest relative gap between the cell area sum and the domain area."""

FACE_ON_LINE_M = 1.0e-3
"""G2: largest distance [m] between a face node and its segment end."""

SEED_COVER_M = 1.0e-6
"""G0: largest distance [m] between a seed and its clipped cell (a seed on the boundary)."""


def gated_geometry(grid: Grid) -> Geometry:
    """The derived geometry, a topology error (an edge of three cells) raised as gate G5."""
    try:
        return geometry_of(grid)
    except MeshError as error:
        raise _generation_error(f"gate G5: {error.message}") from error


def check_gates(
    *,
    seeds: np.ndarray,
    cells: np.ndarray,
    local: Grid,
    domain_area: float,
    frame: LocalFrame,
    chains: Sequence[Chain] = (),
    plan: ConstraintPlan | None = None,
) -> None:
    """Run G0 to G6 and raise a `MeshError` naming the faults of every failed gate.

    `seeds`, the clipped `cells` and the mesh `local` are in the local frame. G1 and G2 run
    on the constraint `plan` of a generated mesh, without one they check nothing.
    """
    geometry = geometry_of(local)
    points = np.asarray(seeds, dtype=np.float64).reshape(-1, 2)
    xy = np.asarray(local.vertices, dtype=np.float64).reshape(-1, 2)
    faults: list[tuple[str, int, list[str]]] = []
    faults.append(_g0(points, np.asarray(cells), geometry, frame))
    if plan is not None:
        faults.append(_g1(points, plan, frame))
        faults.append(_g2(plan, xy, local, frame))
    faults.append(_g3(chains, local, points, frame))
    area_rel = abs(float(geometry.areas.sum()) - domain_area) / domain_area
    faults.append(
        (
            "G4",
            int(area_rel > AREA_GATE_REL),
            [_area_fault(float(geometry.areas.sum()), domain_area)]
            if area_rel > AREA_GATE_REL
            else [],
        )
    )
    faults.append(_g5(geometry, points, frame))
    faults.append(_g6(geometry, xy, frame))
    failed = [(gate, total, listed) for gate, total, listed in faults if total]
    if failed:
        totals = ", ".join(f"{gate}: {total}" for gate, total, _ in failed)
        named = [f"{gate} {item}" for gate, _, listed in failed for item in listed][:MAX_LISTED]
        raise _generation_error(
            f"Voronoi gates failed ({totals}); first faults: "
            + "; ".join(named)
            + ", change the cell size or the lines"
        )


def _area_fault(cells_area: float, domain_area: float) -> str:
    """The G4 fault; a missing area usually comes from a ring of the domain touching another."""
    fault = f"cell areas add up to {cells_area:.6f} m2 for {domain_area:.6f} m2"
    if cells_area < domain_area:
        fault += " (a hole touching another ring of the domain at one point leaves a sliver)"
    return fault


def _at(frame: LocalFrame, xy: np.ndarray) -> str:
    """Lambert-93 coordinates of one local point, for a message."""
    x, y = frame.to_world(np.reshape(xy, (1, 2)))[0]
    return f"({x:.3f}, {y:.3f})"


def _g0(
    seeds: np.ndarray, cells: np.ndarray, geometry: Geometry, frame: LocalFrame
) -> tuple[str, int, list[str]]:
    """One cell per seed, of positive area, covering its seed."""
    import shapely

    if geometry.n_cells != len(seeds) or len(cells) != len(seeds):
        return (
            "G0",
            1,
            [
                f"{geometry.n_cells} mesh cells and {len(cells)} clipped cells for {len(seeds)} seeds"
            ],
        )
    flat = geometry.areas <= 0.0
    far = ~shapely.dwithin(cells, shapely.points(seeds), SEED_COVER_M)
    bad = np.flatnonzero(flat | far)
    listed = [
        f"seed {int(i)} at {_at(frame, seeds[i])}: "
        + ("cell of zero area" if flat[i] else "outside its cell")
        for i in bad[:MAX_LISTED]
    ]
    return "G0", int(bad.size), listed


def _g1(seeds: np.ndarray, plan: ConstraintPlan, frame: LocalFrame) -> tuple[str, int, list[str]]:
    """No seed but its own sphere seeds in the open ball of each conformal vertex."""
    from scipy.spatial import cKDTree

    faces = plan.faces
    vertices = np.flatnonzero(faces.conformal)
    if not vertices.size:
        return "G1", 0, []
    owner, members = _sphere_members(plan, vertices)
    family, line = _first_line_of_vertices(faces)
    center = faces.vertices[vertices]
    tree = cKDTree(seeds)
    radius = faces.radius[vertices] * (1.0 - CIRCLE_SHRINK)
    found = np.asarray(tree.query_ball_point(center, radius, return_length=True))
    near = np.hypot(*(seeds[members] - center[owner]).T) < radius[owner]
    allowed = np.bincount(owner, weights=near, minlength=len(radius)).astype(np.int64)
    bad = np.flatnonzero(found > allowed)
    listed = []
    for i in bad[:MAX_LISTED].tolist():
        own = set(members[owner == i].tolist())
        intruders = [j for j in tree.query_ball_point(center[i], radius[i]) if j not in own]
        vertex = vertices[i]
        listed.append(
            f"family {plan.family_names[family[vertex]]!r} line {int(line[vertex])} vertex "
            f"{int(vertex)} at {_at(frame, center[i])}, ball radius "
            f"{faces.radius[vertex]:.3f} m: seed(s) "
            + ", ".join(f"{j} at {_at(frame, seeds[j])}" for j in sorted(intruders))
        )
    return "G1", int(bad.size), listed


def _sphere_members(plan: ConstraintPlan, vertices: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Rank in *vertices* and seed id of each seed allowed on the sphere of a conformal vertex."""
    faces = plan.faces
    rank = np.full(len(faces.vertices), -1, dtype=np.int64)
    rank[vertices] = np.arange(vertices.size)
    node = faces.segment_nodes.T.ravel()
    segment = np.tile(np.arange(len(faces.segment_nodes)), 2)
    sphere = np.flatnonzero(plan.seeds.vertex_id >= 0)
    owner = np.concatenate([np.repeat(node, 2), plan.seeds.vertex_id[sphere]])
    member = np.concatenate([faces.segment_seeds[segment].ravel(), sphere])
    keep = (member >= 0) & (rank[owner] >= 0)
    pairs = np.unique(np.column_stack([rank[owner[keep]], member[keep]]), axis=0)
    return pairs[:, 0], pairs[:, 1]


def _first_line_of_vertices(faces: FaceLineState) -> tuple[np.ndarray, np.ndarray]:
    """Family and line of each face vertex, from its segment of the lowest line id."""
    node = faces.segment_nodes.T.ravel()
    segment = np.tile(np.arange(len(faces.segment_nodes)), 2)
    primary = np.lexsort((faces.segment_line[segment], node))
    first = primary[np.unique(node[primary], return_index=True)[1]]
    family = np.full(len(faces.vertices), -1, dtype=np.int64)
    line = np.full(len(faces.vertices), -1, dtype=np.int64)
    family[node[first]] = faces.segment_family[segment[first]]
    line[node[first]] = faces.segment_line[segment[first]]
    return family, line


def mirror_face_runs(faces: FaceLineState) -> np.ndarray:
    """First and last segment ``(k, 2)`` of each face of a conformal pair (gate G2)."""
    nodes = faces.segment_nodes
    runs = _pair_runs(faces)
    keep = faces.conformal[nodes[runs[:, 0], 0]] & faces.conformal[nodes[runs[:, 1], 1]]
    return runs[keep]


def _pair_runs(faces: FaceLineState) -> np.ndarray:
    """First and last segment ``(k, 2)`` of each run of conformal segments sharing a pair."""
    segments = np.flatnonzero(faces.segment_conformal & (faces.segment_seeds >= 0).all(axis=1))
    pairs = faces.segment_seeds[segments]
    _, group, count = np.unique(pairs, axis=0, return_inverse=True, return_counts=True)
    group = group.ravel()
    runs = np.column_stack([segments, segments])
    single = count[group] == 1
    merged = []
    for g in np.unique(group[~single]).tolist():
        members = segments[group == g]
        starts = faces.segment_nodes[members, 0]
        stops = faces.segment_nodes[members, 1]
        head = members[~np.isin(starts, stops)]
        tail = members[~np.isin(stops, starts)]
        merged.append([head[0] if head.size else members[0], tail[0] if tail.size else members[-1]])
    if not merged:
        return runs[single]
    runs = np.vstack([runs[single], np.asarray(merged, dtype=np.int64)])
    return runs[np.argsort(runs[:, 0], kind="stable")]


def _g2(
    plan: ConstraintPlan, vertices: np.ndarray, local: Grid, frame: LocalFrame
) -> tuple[str, int, list[str]]:
    """The face of each pair exists and lies on its segment."""
    faces = plan.faces
    geometry = geometry_of(local)
    runs = mirror_face_runs(faces)
    if not len(runs):
        return "G2", 0, []
    first = runs[:, 0]
    plus, minus = faces.segment_seeds[first, 0], faces.segment_seeds[first, 1]
    start = faces.vertices[faces.segment_nodes[first, 0]]
    end = faces.vertices[faces.segment_nodes[runs[:, 1], 1]]
    edge = edge_between(local, plus, minus)
    exists = edge >= 0
    nodes = vertices[geometry.edge_nodes[np.maximum(edge, 0)]]
    gap = np.minimum(
        np.maximum(_dist(nodes[:, 0], start), _dist(nodes[:, 1], end)),
        np.maximum(_dist(nodes[:, 0], end), _dist(nodes[:, 1], start)),
    )
    on_line = exists & (gap <= FACE_ON_LINE_M)
    bad = np.flatnonzero(~on_line)
    listed = [
        f"family {plan.family_names[faces.segment_family[first[i]]]!r} line "
        f"{int(faces.segment_line[first[i]])} segment {int(first[i])} from "
        f"{_at(frame, start[i])} to {_at(frame, end[i])}: "
        + (
            f"face of seeds {int(plus[i])} and {int(minus[i])} is {gap[i]:.2e} m off the segment"
            if exists[i]
            else f"seeds {int(plus[i])} and {int(minus[i])} share no face"
        )
        for i in bad[:MAX_LISTED].tolist()
    ]
    return "G2", int(bad.size), listed


def _g3(
    chains: Sequence[Chain], local: Grid, seeds: np.ndarray, frame: LocalFrame
) -> tuple[str, int, list[str]]:
    """Two distinct consecutive cells of each chain are neighbours."""
    if not chains:
        return "G3", 0, []
    starts = np.concatenate([chain.cells[:-1] for chain in chains])
    stops = np.concatenate([chain.cells[1:] for chain in chains])
    chain_of = np.concatenate(
        [np.full(max(len(chain.cells) - 1, 0), k) for k, chain in enumerate(chains)]
    )
    link = starts != stops
    starts, stops, chain_of = starts[link], stops[link], chain_of[link]
    linked = edge_between(local, starts, stops) >= 0
    bad = np.flatnonzero(~linked)
    listed = [
        f"chain {chains[chain_of[i]].family!r} {chains[chain_of[i]].chain_id}: cells "
        f"{int(starts[i])} at {_at(frame, seeds[starts[i]])} and {int(stops[i])} at "
        f"{_at(frame, seeds[stops[i]])} are not neighbours"
        for i in bad[:MAX_LISTED].tolist()
    ]
    return "G3", int(bad.size), listed


def _g5(geometry: Geometry, seeds: np.ndarray, frame: LocalFrame) -> tuple[str, int, list[str]]:
    """No repeated vertex in a cell, at least three vertices per cell."""
    rows = np.asarray(geometry.padded, dtype=np.int64)
    corners = (rows >= 0).sum(axis=1)
    ordered = np.sort(np.where(rows >= 0, rows, -1 - np.arange(rows.shape[1])), axis=1)
    repeated = np.any((ordered[:, 1:] == ordered[:, :-1]) & (ordered[:, 1:] >= 0), axis=1)
    bad = np.flatnonzero(repeated | (corners < 3))
    listed = [
        f"cell {int(i)} at {_at(frame, seeds[i])}: "
        + ("a vertex repeats" if repeated[i] else f"{int(corners[i])} vertices")
        for i in bad[:MAX_LISTED].tolist()
    ]
    return "G5", int(bad.size), listed


def _g6(geometry: Geometry, vertices: np.ndarray, frame: LocalFrame) -> tuple[str, int, list[str]]:
    """No face shorter than :data:`DEGENERATE_FACE_M`."""
    bad = np.flatnonzero(geometry.edge_length < DEGENERATE_FACE_M)
    listed = [
        f"face of cells {geometry.edge_cells[i].tolist()} at "
        f"{_at(frame, vertices[geometry.edge_nodes[i, 0]])}: {geometry.edge_length[i]:.2e} m"
        for i in bad[:MAX_LISTED].tolist()
    ]
    return "G6", int(bad.size), listed


def _dist(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """Row-wise distance between two ``(n, 2)`` arrays."""
    return np.hypot(*(a - b).T)


# -- families of a generated mesh -----------------------------------------------------

GEOLOGY_FAMILY = "geology"
"""The face family whose two sides carry the zones of the cells."""


def face_family_table(plan: ConstraintPlan, local: Grid) -> FaceTable | None:
    """The faces of the mirror pairs and of the box sides, one row per mesh edge."""
    geometry, vertices = geometry_of(local), local.vertices
    families: list[tuple[str, dict[str, np.ndarray]]] = []
    segments, cells, nodes, edges = _mirror_faces(plan, local)
    faces = plan.faces
    for index, name in enumerate(plan.family_names):
        own = _first_per_edge(np.flatnonzero(faces.segment_family[segments] == index), edges)
        shared, flip = _shared_rows(faces, index, segments, edges, own)
        if not own.size and not shared.size:
            continue
        rows = np.concatenate([own, shared])
        flip = np.concatenate([np.zeros(own.size, dtype=bool), flip])[:, None]
        zones = np.column_stack([faces.zone_left[segments[rows]], faces.zone_right[segments[rows]]])
        zones[own.size :] = -1
        pair = np.where(flip, cells[rows][:, ::-1], cells[rows])
        ends = np.where(flip, nodes[rows][:, ::-1], nodes[rows])
        families.append(
            (
                name,
                {
                    "cell_a": pair[:, 0],
                    "cell_b": pair[:, 1],
                    "node_a": ends[:, 0],
                    "node_b": ends[:, 1],
                    "zone_left": zones[:, 0],
                    "zone_right": zones[:, 1],
                },
            )
        )
    families.extend(_side_faces(geometry, vertices))
    return stack_faces(families) if families else None


def cell_zones(
    plan: ConstraintPlan, local: Grid, table: FaceTable | None, zones_known: bool
) -> np.ndarray | None:
    """Zone of each cell from the geology pairs, -1 where it is not one zone."""
    if table is None or GEOLOGY_FAMILY not in table.names or not zones_known:
        return None
    geometry, vertices = geometry_of(local), local.vertices
    rows = table.family == table.names.index(GEOLOGY_FAMILY)
    cell_a, cell_b = table.cell_a[rows], table.cell_b[rows]
    inside = cell_b >= 0
    cell = np.concatenate([cell_a, cell_b[inside]])
    label = np.concatenate([table.zone_left[rows], table.zone_right[rows][inside]])
    known = label >= 0
    mixed = _mixed_cells(plan, geometry, vertices)
    cut = geometry.edge_cells[_lost_pair_edges(plan, geometry, vertices, mixed)]
    component = components_without(
        geometry, np.concatenate([cell_a, cut[:, 0]]), np.concatenate([cell_b, cut[:, 1]])
    )
    by_group = _single_label(component[cell[known]], label[known], int(component.max()) + 1)
    zones = by_group[component].astype(np.int32)
    by_cell = _single_label(cell[known], label[known], geometry.n_cells)
    labelled = np.zeros(geometry.n_cells, dtype=bool)
    labelled[cell[known]] = True
    zones[labelled] = by_cell[labelled]
    zones[mixed] = -1
    return zones


def _single_label(owner: np.ndarray, label: np.ndarray, size: int) -> np.ndarray:
    """The label of each owner when all its labels agree, ``-1`` otherwise or without one."""
    low = np.full(size, np.iinfo(np.int64).max, dtype=np.int64)
    high = np.full(size, -1, dtype=np.int64)
    np.minimum.at(low, owner, label)
    np.maximum.at(high, owner, label)
    return np.where((high >= 0) & (low == high), high, -1)


def _first_per_edge(rows: np.ndarray, edges: np.ndarray) -> np.ndarray:
    """The first of *rows* on each edge, in row order."""
    _, first = np.unique(edges[rows], return_index=True)
    return rows[np.sort(first)]


def _shared_rows(
    faces: FaceLineState,
    family: int,
    segments: np.ndarray,
    edges: np.ndarray,
    own: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Rows of the faces *family* shares with an earlier family, and whether to flip them."""
    picked = faces.shared_family == family
    row_of = {int(segment): k for k, segment in enumerate(segments.tolist())}
    found = [
        (row_of[segment], reverse)
        for segment, reverse in zip(
            faces.shared_segment[picked].tolist(),
            faces.shared_reversed[picked].tolist(),
            strict=True,
        )
        if segment in row_of
    ]
    if not found:
        return np.empty(0, dtype=np.int64), np.empty(0, dtype=bool)
    rows = np.asarray([row for row, _ in found], dtype=np.int64)
    flip = np.asarray([reverse for _, reverse in found], dtype=bool)
    _, first = np.unique(edges[rows], return_index=True)
    first = np.sort(first)
    keep = first[~np.isin(edges[rows[first]], edges[own])]
    return rows[keep], flip[keep]


def _mirror_faces(
    plan: ConstraintPlan, local: Grid
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Segment, cells (plus, minus), oriented nodes and edge row of each pair face found."""
    geometry, vertices = geometry_of(local), local.vertices
    faces = plan.faces
    segments = np.flatnonzero(faces.segment_conformal & (faces.segment_seeds >= 0).all(axis=1))
    cells = faces.segment_seeds[segments]
    edge = edge_between(local, cells[:, 0], cells[:, 1])
    found = edge >= 0
    segments, cells, edge = segments[found], cells[found], edge[found]
    nodes = geometry.edge_nodes[edge]
    start = faces.vertices[faces.segment_nodes[segments, 0]]
    forward = np.hypot(*(vertices[nodes[:, 0]] - start).T) <= np.hypot(
        *(vertices[nodes[:, 1]] - start).T
    )
    return segments, cells, np.where(forward[:, None], nodes, nodes[:, ::-1]), edge


def _side_faces(
    geometry: Geometry, vertices: np.ndarray
) -> list[tuple[str, dict[str, np.ndarray]]]:
    """The families ``boundary:<side>`` of the boundary edges on each side of the vertex box."""
    outer = np.flatnonzero(geometry.edge_cells[:, 1] < 0)
    pairs = geometry.edge_nodes[outer]
    side = box_side_of_edges(vertices, pairs[:, 0], pairs[:, 1])
    sides = []
    for index, name in enumerate(BOX_SIDES):
        on_side = side == index
        if not on_side.any():
            continue
        cell = geometry.edge_cells[outer[on_side], 0]
        nodes = pairs[on_side]
        tangent = vertices[nodes[:, 1]] - vertices[nodes[:, 0]]
        reach = geometry.area_centroids[cell] - vertices[nodes[:, 0]]
        left = tangent[:, 0] * reach[:, 1] - tangent[:, 1] * reach[:, 0] > 0.0
        nodes = np.where(left[:, None], nodes, nodes[:, ::-1])
        sides.append(
            (
                f"boundary:{name}",
                {
                    "cell_a": cell,
                    "cell_b": np.full(cell.size, -1),
                    "node_a": nodes[:, 0],
                    "node_b": nodes[:, 1],
                },
            )
        )
    return sides


def _loose_segments(plan: ConstraintPlan) -> np.ndarray:
    """The geology segments without their pair, as shapely lines in the local frame."""
    import shapely

    faces = plan.faces
    if GEOLOGY_FAMILY not in plan.family_names:
        return np.empty(0, dtype=object)
    loose = np.flatnonzero(
        ~faces.segment_conformal & (faces.segment_family == plan.family_names.index(GEOLOGY_FAMILY))
    )
    return shapely.linestrings(faces.vertices[faces.segment_nodes[loose]]).reshape(-1)


def _lost_pair_edges(
    plan: ConstraintPlan, geometry: Geometry, vertices: np.ndarray, mixed: np.ndarray
) -> np.ndarray:
    """Interior edges of a mixed cell or touched by a geology segment without its pair."""
    import shapely
    from shapely.strtree import STRtree

    inner = geometry.edge_cells[:, 1] >= 0
    hit = inner & np.isin(geometry.edge_cells, mixed).any(axis=1)
    segments = _loose_segments(plan)
    if segments.size:
        edges = shapely.linestrings(vertices[geometry.edge_nodes])
        touched = STRtree(edges).query(segments, predicate="intersects")[1]
        hit[touched] = True
    return np.flatnonzero(hit & inner)


def _mixed_cells(plan: ConstraintPlan, geometry: Geometry, vertices: np.ndarray) -> np.ndarray:
    """Cells whose interior a geology segment without its pair crosses."""
    import shapely

    segments = _loose_segments(plan)
    if not segments.size:
        return np.empty(0, dtype=np.int64)
    tolerance = RELATIVE_FACE_TOLERANCE * float(np.median(geometry.edge_length))
    return mixed_cells(shapely.multilinestrings(segments), geometry, vertices, tolerance)


# -- generated mesh -------------------------------------------------------------------

INWARD_M = 1.0e-7
"""A seed this close to the ring of its cell [m] is moved this far inside it.

A boundary seed lies on the ring of its clipped cell up to rounding, on the wrong
side of it in a part of the cases. The port wants every center inside its cell.
"""


CLOSED_SHORE_SHARE = 1.0 - 1.0e-6
"""Share of the lake shore the ``lakes`` faces must cover to enclose the lake regions."""


def padded(rings: Sequence[np.ndarray]) -> np.ndarray:
    """One row of vertex ids per cell, padded with -1, int32 as the v2 stores polygons."""
    width = max(len(ring) for ring in rings)
    rows = np.full((len(rings), width), -1, dtype=np.int32)
    for k, ring in enumerate(rings):
        rows[k, : len(ring)] = ring
    return rows


def _prepared(plan: MeshPlan) -> tuple[SizeField, tuple]:
    """The size field and the lines noded and resampled at the local size.

    A plan without a size field gets its nominal size as a constant one. The generator needs
    the crossings of the lines as vertices of both lines and one vertex per local cell along
    them. The planner did both, and a second pass moves a vertex by a few millimetres at
    most, so the second pass stays: the meshes are equal to the bit only with it.
    """
    size_field = plan.size_field
    if size_field is None:
        grid = plan.grid
        size_field = SizeField(np.full((grid.nrow, grid.ncol), plan.nominal_size), grid)
    lines = resample_families(plan.lines, domain=plan.domain, size_field=size_field).families
    return size_field, lines


def _generated(options: MeshOptions, plan: MeshPlan) -> Grid:
    """Place the seeds of `plan`, relax them and tessellate. The gates raise on any fault."""
    import shapely

    size_field, lines = _prepared(plan)
    frame = local_frame(plan.domain)
    h = SizeSampler(size_field, frame)
    zones = zone_names_of(lines)
    constraints = place_constraints(
        plan.domain, lines, zones, max(plan.grid.dx, plan.grid.dy), frame, h
    )
    domain = shapely.normalize(frame.to_local(plan.domain))
    shapely.prepare(domain)
    n_constraint = len(constraints.seeds.xy)
    rng = np.random.Generator(np.random.PCG64(plan.seed))
    free = sample_free_seeds(
        rng,
        h,
        domain,
        constraints.seeds.xy,
        constraints.seeds.radius,
        free_seed_count(h, domain, n_constraint),
    )
    free = free[morton_order(free)]
    tolerance = options.voronoi.lloyd_tolerance if options.voronoi else LLOYD_TOLERANCE
    relaxed = relax(
        np.vstack([constraints.seeds.xy, free]),
        n_constraint,
        h,
        domain,
        *constraint_disks(constraints),
        tolerance=float(tolerance),
    )
    tess = tessellate(relaxed, n_constraint, domain, voronoi_envelope(domain, h.h_max))
    topology = cell_topology(tess.cells, frame)
    rows = padded(topology.rings)
    local = Grid(vertices=topology.vertices, cells=rows, centres=tess.seeds, engine="voronoi")
    gated_geometry(local)
    check_gates(
        seeds=tess.seeds,
        cells=tess.cells,
        local=local,
        domain_area=domain.area,
        frame=frame,
        chains=constraints.chains,
        plan=constraints,
    )
    table = face_family_table(constraints, local)
    zone_of_cell = cell_zones(constraints, local, table, bool(zones))
    centres = frame.to_world(_inside_their_cells(tess.seeds, tess.cells))
    grid = Grid(
        vertices=frame.to_world(topology.vertices),
        cells=rows,
        centres=centres,
        engine="voronoi",
        crs=plan.grid.crs,
        center_kind="generator",
        faces=table,
        chains=constraints.chains,
        cell_zone=zone_of_cell,
        zone_names=zones,
        seed=plan.seed,
        notes=(*plan.notes, platform_note(), *constraints.notes),
    )
    return _with_open_shore_note(grid, constraints, frame, plan.domain)


def _with_open_shore_note(grid: Grid, constraints: ConstraintPlan, frame, domain) -> Grid:
    """The grid, with a note when its `lakes` faces leave part of a shore open.

    The lake builder then takes every cell a lake overlaps, with that overlap: the note says
    so where the mesh is built, not where the lake is.
    """
    if not constraints.source_lines.get("lakes"):
        return grid
    from hydromodpy.mesh.quality import quality

    lakes = {"lakes": tuple(frame.to_world(line) for line in constraints.source_lines["lakes"])}
    numbers = quality(grid, domain, lines=lakes).families.get("lakes")
    if not numbers or "covered_length_rel" not in numbers:
        return grid
    covered = float(numbers["covered_length_rel"])
    if covered >= CLOSED_SHORE_SHARE:
        return grid
    note = (
        f"lakes: the faces follow {100.0 * covered:.1f} % of the shore; where two stretches "
        "of shore, a river or a barrier come closer than about a cell the mirror pairs "
        "yield and the shore stays open there, so each lake keeps the cells it covers for "
        "most of their area. A finer lake shore ([mesh.lake_refinement] cell_size) closes "
        "an arm narrower than a cell"
    )
    return amend(grid, notes=(*grid.notes, note))


def platform_note() -> str:
    """The library builds this mesh is reproducible with, since GEOS and scipy can move a vertex."""
    import scipy
    import shapely

    return (
        f"the voronoi mesh is reproducible with scipy {scipy.__version__}, "
        f"shapely {shapely.__version__}, geos {shapely.geos_version_string}, "
        f"numpy {np.__version__}"
    )


def _inside_their_cells(seeds: np.ndarray, cells: np.ndarray) -> np.ndarray:
    """The seeds, those within :data:`INWARD_M` of the ring of their cell moved inside it."""
    import shapely

    on_ring = shapely.dwithin(shapely.get_exterior_ring(cells), shapely.points(seeds), INWARD_M)
    if not on_ring.any():
        return seeds
    inward = shapely.get_coordinates(shapely.centroid(cells[on_ring])) - seeds[on_ring]
    moved = np.array(seeds, copy=True)
    moved[on_ring] += INWARD_M * inward / np.hypot(*inward.T)[:, None]
    return moved


# -- the engine -----------------------------------------------------------------------

_SIDE_STATEMENT = (
    "a side head applies to the cells whose generator lies on the side, so the head sits on "
    "the boundary; when no generator lies there it applies to the cells that have a face on "
    "the side"
)


def voronoi(options: MeshOptions, plan: MeshPlan) -> Grid:
    """Voronoi cells around generated generators, or around the vertices of a read triangulation."""
    if plan.triangulation is not None:
        from hydromodpy.mesh.voronoi_dual import dual

        return annotate_side_cells(dual(plan), _SIDE_STATEMENT)
    grid = _generated(options, plan)
    return annotate_side_cells(grid, _SIDE_STATEMENT)


ENGINES = {"voronoi": voronoi}
