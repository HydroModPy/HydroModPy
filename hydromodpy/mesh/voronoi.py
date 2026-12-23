"""The Voronoi mesh engine: one polygonal cell per generator (seed), cut to the domain.

Why a Voronoi mesh: a finite-volume scheme puts the flux across a face on the
line joining the two cell centres, and in a Voronoi mesh every face is the
perpendicular bisector of that line, so the two-point flux of a MODFLOW 6 model
on a DISV grid is exact on every interior face. The mesh is the dual of a
Delaunay triangulation of the seeds (GEOS `voronoi_polygons`), the grid
MODFLOW 6 takes as DISV.

One segment `vw` of a constraint line with its mirror pair of seeds (Berge 2019,
def. 2): `p+` and `p-` are symmetric about the line, at `R_v` from `v` and `R_w`
from `w`:

    p+ *
      |
      |    p+ p- is perpendicular to vw
 v ---F------------------ w    F is the foot of the pair on the line
      |
      |
    p- *    the face between the cells of p+ and p- is the
            perpendicular bisector of p+ p-, which is the line
            vw itself: the two cells touch along the line

Any other seed `q` has its faces with `p+` and `p-` perpendicular to `q p+` and
`q p-`, so the two-point flux is exact there too.

The method, in the order `_generated` runs it (all lengths in metres, in the
local frame of `voronoi_lines.py`):

1. the constraint seeds that force the mesh onto the constraint lines (rivers,
   lake shores, contacts, barriers): `place_constraints` of
   `voronoi_constraints.py` — chain seeds on the cell lines, mirror pairs on the
   face lines, boundary seeds on the domain rings;
2. the free seeds at the h^-2 density of Persson and Strang 2004:
   `free_seed_count`, `sample_free_seeds`, ordered by `morton_order`;
3. the Lloyd relaxation of the free seeds toward the weighted centroids of
   their cells: `relax`, `weighted_centroids`, protected by `constraint_disks`;
4. the tessellation: `voronoi_envelope`, `tessellate` (the GEOS dual clipped to
   the domain, boundary seeds added for orphan pieces and holes), `cell_topology`
   (shared vertices merged at `vertex_merge` of `[mesh.touch]`, one ring per cell), `padded`;
5. the face families and the zones: `face_family_table`, `cell_zones`;
6. the `Grid` in world coordinates.

With ``plan.triangulation`` set, the generators are the vertices of the read
triangulation instead: `dual` runs the steps 4 and 5 on them and builds the
staircase of dual faces of each family (`dual_face_families`, `river_faces`,
`side_faces`).

The engine entry is `voronoi`, registered as ``"voronoi"`` in `ENGINES` at the
end of the file.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import numpy as np

from hydromodpy.errors import MeshError
from hydromodpy.grid import (
    BOX_SIDES,
    Chain,
    FaceTable,
    Geometry,
    Grid,
    TouchNumbers,
    amend,
    box_side_of_edges,
    edge_between,
    neighbours,
    vertex_keys,
)
from hydromodpy.grid import (
    geometry as geometry_of,
)
from hydromodpy.mesh.cells import annotate_side_cells, components_without
from hydromodpy.mesh.families import (
    LAKE_FAMILY_NAME,
    EdgeLookup,
    FamilyEdges,
    box_side_edges,
    edge_lookup,
    face_table,
    line_vertices,
    stack_faces,
)
from hydromodpy.mesh.families import zone_names as zone_names_of
from hydromodpy.mesh.inputs import RIVERS, MeshPlan, SizeField
from hydromodpy.mesh.linework import resample_families
from hydromodpy.mesh.numbers import LineNumbers, VoronoiNumbers
from hydromodpy.mesh.options import MeshOptions
from hydromodpy.mesh.quality import (
    check_domain_coverage,
    check_imposed_faces,
    check_stream_chains,
    mixed_cells,
)
from hydromodpy.mesh.triangle import families_from_labels, families_from_matching
from hydromodpy.mesh.voronoi_constraints import (
    ConstraintPlan,
    place_constraints,
)
from hydromodpy.mesh.voronoi_lines import (
    LocalFrame,
    SizeSampler,
    clip_families_to_domain,
    local_frame,
)


def _generation_error(message: str) -> MeshError:
    """The E301 refusal of the generation steps.

    Parameters
    ----------
    message : str
        Refusal sentence.

    Returns
    -------
    MeshError
        Error with code E301.
    """
    return MeshError(message, code="E301")


# -- step 2: the free seeds at the h^-2 density ----------------------------------------

# Candidates drawn per rejection block; 2^20 rows of 3 doubles stay in cache.
DRAW_BLOCK = 1 << 20
# Relative push past a disk circle during projection so floating-point rounding
# never leaves a projected seed strictly inside `DiskSet.contains`.
_DISK_PUSH_REL = 1.0e-9
# 32 bits per axis on 1 m cells spans 2^32 m, more than any domain; above that
# the Morton key overflows.
_MORTON_BITS = 32


def free_seed_count(h: SizeSampler, domain: object, n_constraint: int) -> int:
    """The number of free seeds: ``round(sum of A_pixel / h_pixel^2) - n_constraint``, at least 0.

    The h^-2 density of Persson and Strang 2004 integrated on the pixels of the
    size field that lie inside the domain [m^2 / m^2], minus the constraint seeds.

    Parameters
    ----------
    h : SizeSampler
        Cell size at any local point, from `mesh.voronoi_lines.SizeSampler`.
    domain : object
        Domain to mesh, in the local frame. Set in `mesh.voronoi._generated`.
    n_constraint : int
        Number of constraint seeds. Set in `mesh.voronoi._free_seeds`.

    Returns
    -------
    int
        Number of free seeds.
    """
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
    numbers: VoronoiNumbers = VoronoiNumbers(),
) -> np.ndarray:
    """Draw `n` free seeds ``(n, 2)`` [m] in the local `domain`, the first of the draw that pass.

    Rejection sampling: uniform in the bounding box, kept with probability
    ``(h_min / h)^2`` (the h^-2 density), inside the domain, and outside the
    protection disks of the constraint seeds.

    Parameters
    ----------
    rng : np.random.Generator
        Random generator of the draw. Set in `mesh.voronoi._free_seeds`.
    h : SizeSampler
        Cell size at any local point, from `mesh.voronoi_lines.SizeSampler`.
    domain : object
        Domain to mesh, in the local frame. Set in `mesh.voronoi._generated`.
    constraint_xy : np.ndarray
        Centres of the protection disks, (k, 2), in m. Set in `mesh.voronoi._free_seeds`.
    constraint_radius : np.ndarray
        Radius of each protection disk, (k,), in m. Set in `mesh.voronoi._free_seeds`.
    n : int
        Number of seeds to draw, from `mesh.voronoi.free_seed_count`.
    numbers : VoronoiNumbers, optional
        Numbers of the generator, from `[mesh.voronoi]`.

    Returns
    -------
    np.ndarray
        Free seeds (n, 2) in the local frame, in m.
    """
    import shapely

    if n <= 0:
        return np.empty((0, 2))
    shapely.prepare(domain)
    protection = DiskSet(constraint_xy, constraint_radius, numbers.nearest_circles)
    xmin, ymin, xmax, ymax = domain.bounds
    kept: list[np.ndarray] = []
    found = 0
    for _ in range(numbers.draw_rounds):
        draw = rng.random((DRAW_BLOCK, 3))
        xy = np.column_stack([xmin + (xmax - xmin) * draw[:, 0], ymin + (ymax - ymin) * draw[:, 1]])
        xy = xy[draw[:, 2] < (h.h_min / h(xy)) ** 2]
        xy = xy[shapely.contains_xy(domain, xy[:, 0], xy[:, 1])]
        xy = xy[~protection.contains(xy)][: n - found]
        kept.append(xy)
        found += len(xy)
        if found == n:
            return np.vstack(kept)
    raise _generation_error(
        f"the constraint seeds saturate the domain: {found} of {n} free seeds found in "
        f"{numbers.draw_rounds} blocks of {DRAW_BLOCK} candidates, use a coarser cell_size"
    )


class DiskSet:
    """Disks ``(center, radius)`` [m] in the local frame, tested against their nearest centres."""

    def __init__(
        self,
        center: np.ndarray,
        radius: np.ndarray,
        nearest: int = VoronoiNumbers().nearest_circles,
    ) -> None:
        """One disk per row of `center` ``(n, 2)`` [m], with its `radius` ``(n,)`` [m].

        A point is tested against its `nearest` disks.

        Parameters
        ----------
        center : np.ndarray
            Centre of each disk, (n, 2), in m, local frame.
        radius : np.ndarray
            Radius of each disk, (n,), in m.
        nearest : int, optional
            Number of nearest disks each point is tested against, from `[mesh.voronoi]`
            nearest_circles.
        """
        from scipy.spatial import cKDTree

        self.center = np.asarray(center, dtype=np.float64).reshape(-1, 2)
        radius = np.asarray(radius, dtype=np.float64).ravel()
        if radius.size != len(self.center):
            raise _generation_error(
                "a disk set needs one radius per centre: pass radius and center of one length"
            )
        self.radius = radius
        self._k = min(nearest, len(self.center))
        self._tree = cKDTree(self.center) if self._k else None
        self._reach = float(radius.max(initial=0.0))
        self.padded = np.r_[radius, 0.0]

    def _inside(self, points: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Test each point against its nearest disks.

        Parameters
        ----------
        points : np.ndarray
            Points to test, (n, 2), in m, local frame.

        Returns
        -------
        inside : np.ndarray
            Boolean array, True where the point is inside that disk.
        index : np.ndarray
            Index of each nearest disk.
        """
        if self._tree is None or not len(points):
            empty = np.zeros((len(points), max(self._k, 1)), dtype=bool)
            return empty, np.zeros(empty.shape, dtype=np.int64)
        distance, index = self._tree.query(points, k=self._k, distance_upper_bound=self._reach)
        distance = distance.reshape(len(points), self._k)
        index = index.reshape(len(points), self._k)
        return distance < self.padded[index], index

    def contains(self, points: np.ndarray) -> np.ndarray:
        """Mask of the points ``(n, 2)`` strictly inside a disk.

        Parameters
        ----------
        points : np.ndarray
            Points to test, (n, 2), in m, local frame.

        Returns
        -------
        np.ndarray
            Boolean mask, (n,).
        """
        return self._inside(points)[0].any(axis=1)

    def project_out(self, points: np.ndarray, previous: np.ndarray) -> np.ndarray:
        """Move each point inside a disk radially onto the circle of the nearest such disk.

        Parameters
        ----------
        points : np.ndarray
            Points to move, (n, 2), in m, local frame.
        previous : np.ndarray
            Former position of each point, used when a point sits on a disk centre.

        Returns
        -------
        np.ndarray
            Moved points, (n, 2).
        """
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
        moved[rows] = (
            centre + offset * (self.radius[disk] * (1.0 + _DISK_PUSH_REL) / length)[:, None]
        )
        moved[rows[stuck]] = previous[rows[stuck]]
        return moved


def morton_order(xy: np.ndarray, step: float = VoronoiNumbers().numbering_step) -> np.ndarray:
    """Sort local points by their Morton key, then by x and y.

    The order is deterministic and cache-friendly: neighbouring seeds get
    neighbouring ranks.

    Parameters
    ----------
    xy : np.ndarray
        Points to sort, (n, 2), in m, local frame. From `mesh.voronoi.sample_free_seeds`.
    step : float, optional
        Side in m of the squares of the Morton key, from `[mesh.voronoi]` numbering_step.

    Returns
    -------
    np.ndarray
        Indices that sort the points.
    """
    points = np.asarray(xy, dtype=np.float64).reshape(-1, 2)
    if not len(points):
        return np.empty(0, dtype=np.int64)
    cells = np.floor(points / step).astype(np.int64)
    cells -= cells.min(axis=0)
    if cells.max() >= 1 << _MORTON_BITS:
        raise _generation_error(
            f"the seeds span more than 2^{_MORTON_BITS} cells of {step} m along an axis, "
            "mesh a smaller domain"
        )
    key = _spread(cells[:, 0].astype(np.uint64)) | (
        _spread(cells[:, 1].astype(np.uint64)) << np.uint64(1)
    )
    return np.lexsort((points[:, 1], points[:, 0], key))


def _spread(value: np.ndarray) -> np.ndarray:
    """Interleave the 32 low bits of each integer with zeros, for the Morton key.

    Parameters
    ----------
    value : np.ndarray
        Unsigned integers (uint64). Set in `mesh.voronoi.morton_order`.

    Returns
    -------
    np.ndarray
        Integers with their bits spread to the even positions.
    """
    v = value & np.uint64(0xFFFFFFFF)
    v = (v | (v << np.uint64(16))) & np.uint64(0x0000FFFF0000FFFF)
    v = (v | (v << np.uint64(8))) & np.uint64(0x00FF00FF00FF00FF)
    v = (v | (v << np.uint64(4))) & np.uint64(0x0F0F0F0F0F0F0F0F)
    v = (v | (v << np.uint64(2))) & np.uint64(0x3333333333333333)
    return (v | (v << np.uint64(1))) & np.uint64(0x5555555555555555)


# -- step 3: the Lloyd relaxation of the free seeds ------------------------------------


def constraint_disks(
    plan: ConstraintPlan, numbers: VoronoiNumbers = VoronoiNumbers()
) -> tuple[DiskSet, DiskSet]:
    """Build the hard and protection disks, in the local frame.

    The hard disks sit on the conformal vertices and on the chain links.

    The hard disks are the empty circles of Berge 2019 and the Gabriel circle of each link,
    a little larger so they stay empty while the free seeds move.

    Parameters
    ----------
    plan : ConstraintPlan
        Constraint seeds, faces and chains, from `mesh.voronoi_constraints.place_constraints`.
    numbers : VoronoiNumbers, optional
        Numbers of the generator, from `[mesh.voronoi]`.

    Returns
    -------
    hard : DiskSet
        Disks of the conformal vertices and of the chain links.
    protect : DiskSet
        Protection disks of the constraint seeds.
    """
    faces, seeds = plan.faces, plan.seeds
    conformal = np.flatnonzero(faces.vertex_conformal)
    start, end = _chain_links(plan)
    hard = DiskSet(
        np.vstack([np.asarray(faces.vertices[conformal], dtype=np.float64), 0.5 * (start + end)]),
        np.concatenate(
            [
                numbers.corner_circle * np.asarray(faces.radius[conformal], dtype=np.float64),
                numbers.link_circle * np.hypot(*(end - start).T),
            ]
        ),
        numbers.nearest_circles,
    )
    protect = DiskSet(
        seeds.xy,
        numbers.line_distance * np.asarray(seeds.size, dtype=np.float64),
        numbers.nearest_circles,
    )
    return hard, protect


def _chain_links(plan: ConstraintPlan) -> tuple[np.ndarray, np.ndarray]:
    """The end points of every link of the chains, local frame [m].

    Parameters
    ----------
    plan : ConstraintPlan
        Constraint seeds and chains, from `mesh.voronoi_constraints.place_constraints`.

    Returns
    -------
    starts : np.ndarray
        Start point of each link, (k, 2).
    ends : np.ndarray
        End point of each link, (k, 2).
    """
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
    """The centroid ``(n, 2)`` [m] of each cell for the density h^-4, one point per fan triangle.

    Each cell is split into the fan of triangles around its seed; the centroid
    is the area-weighted mean of the triangle centroids, with weight
    ``area * (h_min / h)^4`` so the cells end at the local size `h`.

    Parameters
    ----------
    cells : np.ndarray
        Clipped cell polygons (shapely), from `mesh.voronoi.voronoi_cells`.
    seeds : np.ndarray
        Seed of each cell, (n, 2), in m, local frame.
    h : SizeSampler
        Cell size at any local point, from `mesh.voronoi_lines.SizeSampler`.

    Returns
    -------
    np.ndarray
        Centroid of each cell, (n, 2), in m, the seed itself for a cell of zero weight.
    """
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
    filled = total != 0.0
    centroid[filled] = np.column_stack([x[filled], y[filled]]) / total[filled, None]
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
    numbers: VoronoiNumbers = VoronoiNumbers(),
) -> np.ndarray:
    """Relax the free seeds by weighted Lloyd iteration.

    The free seeds are those after the first `n_fixed`. The work is in the local frame.

    Each iteration tessellates, moves the free seeds to the weighted centroid
    of their cell projected out of the hard and protection disks, and keeps the
    ones that would leave the domain; it stops when the rms move divided by
    the local size drops below `tolerance`, or after `lloyd_steps` iterations.

    Parameters
    ----------
    seeds : np.ndarray
        Constraint seeds followed by the free seeds, (n, 2), in m, local frame.
    n_fixed : int
        Number of leading seeds that do not move.
    h : SizeSampler
        Cell size at any local point, from `mesh.voronoi_lines.SizeSampler`.
    domain : object
        Domain to mesh, in the local frame.
    hard : DiskSet
        Disks no free seed may enter, from `mesh.voronoi.constraint_disks`.
    protect : DiskSet
        Protection disks of the constraint seeds, from `mesh.voronoi.constraint_disks`.
    tolerance : float
        Rms move over the local size under which the iteration stops, from `[mesh]` lloyd_tolerance.
    numbers : VoronoiNumbers, optional
        Numbers of the generator, from `[mesh.voronoi]`.

    Returns
    -------
    np.ndarray
        Relaxed seeds, (n, 2), in m.
    """
    import shapely

    points = np.array(seeds, dtype=np.float64, copy=True)
    fixed = int(n_fixed)
    if len(points) - fixed <= 0:
        return points
    shapely.prepare(domain)
    envelope = voronoi_envelope(domain, h.h_max, numbers.envelope)
    for _ in range(numbers.lloyd_steps):
        cells = voronoi_cells(points, domain, envelope)
        previous = points[fixed:]
        target = weighted_centroids(cells[fixed:], previous, h)
        target = protect.project_out(target, previous)
        for _ in range(numbers.push_passes):
            if not hard.contains(target).any():
                break
            target = hard.project_out(target, previous)
        refused = hard.contains(target) | ~shapely.contains_xy(domain, target[:, 0], target[:, 1])
        target[refused] = previous[refused]
        move = np.hypot(*(target - previous).T) / h(target)
        rms = float(np.sqrt(np.mean(move**2)))
        points[fixed:] = target
        if rms < tolerance:
            break
    return points


# -- step 4: the tessellation: the dual clipped to the domain ---------------------------

# Orphan pieces below this share of the domain area are rounding crumbs of the
# clipping, not real pieces.
ORPHAN_AREA_SHARE = 1.0e-12
# A refusal lists at most this many offending cells.
MAX_LISTED = 20
# New boundary seeds stay at least this share of the domain extent from the
# existing seeds, so no two seeds coincide.
_SEED_GAP_SHARE = 1.0e-9
# The shapely type id of a Polygon.
_POLYGON = 3


@dataclass(frozen=True, eq=False)
class Tessellation:
    """The clipped cells of the seeds; the boundary seeds added for orphans sit at `n_fixed`.

    Parameters
    ----------
    seeds : np.ndarray
        Seeds, (n, 2), in m, local frame.
    n_fixed : int
        Number of leading seeds that do not move, the added boundary seeds included.
    cells : np.ndarray
        Clipped polygon of each seed.
    """

    seeds: np.ndarray
    n_fixed: int
    cells: np.ndarray


@dataclass(frozen=True, eq=False)
class CellTopology:
    """The shared vertices ``(m, 2)`` [m] and one ring of vertex ids per cell, in seed order.

    Parameters
    ----------
    vertices : np.ndarray
        Shared vertices, (m, 2), in m.
    rings : tuple[np.ndarray, ...]
        Vertex ids of each cell, in seed order.
    """

    vertices: np.ndarray
    rings: tuple[np.ndarray, ...]


def voronoi_envelope(
    domain: object, h_max: float, sizes: float = VoronoiNumbers().envelope
) -> object:
    """The box around the domain, larger than it by ``max(extent, sizes * h_max)`` on each side.

    The outer cells are then cut by the domain, never by the box.

    Parameters
    ----------
    domain : object
        Domain to mesh, in the local frame.
    h_max : float
        Largest cell size in m.
    sizes : float, optional
        Least margin of the box, as a number of `h_max`, from `[mesh.voronoi]` envelope.

    Returns
    -------
    object
        Box around the domain.
    """
    import shapely

    xmin, ymin, xmax, ymax = domain.bounds
    margin = max(xmax - xmin, ymax - ymin, sizes * float(h_max))
    return shapely.box(xmin - margin, ymin - margin, xmax + margin, ymax + margin)


def voronoi_cells(seeds: np.ndarray, domain: object, envelope: object) -> np.ndarray:
    """One clipped polygon per seed ``(n, 2)`` [m], in seed order, all in the local frame.

    Parameters
    ----------
    seeds : np.ndarray
        Seeds, (n, 2), in m, local frame.
    domain : object
        Domain to mesh, in the local frame.
    envelope : object
        Box of the cells, from `mesh.voronoi.voronoi_envelope`.

    Returns
    -------
    np.ndarray
        Clipped polygon of each seed.
    """
    cells, _ = _clipped(np.asarray(seeds, dtype=np.float64), domain, envelope)
    return cells


def tessellate(
    seeds: np.ndarray,
    n_fixed: int,
    domain: object,
    envelope: object,
    *,
    rounds: int = VoronoiNumbers().outline_rounds,
) -> Tessellation:
    """Clip the Voronoi cells of the seeds to the domain.

    Each orphan piece and each hole inside one cell gets a boundary seed.

    The added boundary seeds are inserted between the fixed and the free seeds,
    so the first `n_fixed` seeds keep their cells. Up to `rounds` rounds. All in
    the local frame [m]. Returns the seeds, the new `n_fixed` and the cells.

    Parameters
    ----------
    seeds : np.ndarray
        Seeds, (n, 2), in m, local frame. From `LocalFrame.to_local` or
        `mesh.voronoi._relaxed_seeds`.
    n_fixed : int
        Number of leading seeds that do not move. Set in `mesh.voronoi._dual_tessellation` or
        `mesh.voronoi._grid_of_seeds`.
    domain : object
        Domain to mesh, in the local frame. Set in `mesh.voronoi._generated` or `mesh.voronoi.dual`.
    envelope : object
        Box of the cells, from `mesh.voronoi.voronoi_envelope`.
    rounds : int, optional
        Largest number of rounds that add boundary seeds, from `[mesh.voronoi]` outline_rounds.

    Returns
    -------
    Tessellation
        Seeds, new `n_fixed` and cells.
    """
    import shapely

    points = np.asarray(seeds, dtype=np.float64)
    fixed = int(n_fixed)
    shapely.prepare(domain)
    boundary = domain.boundary
    xmin, ymin, xmax, ymax = domain.bounds
    min_gap = _SEED_GAP_SHARE * max(max(xmax - xmin, ymax - ymin), 1.0)
    cells, orphans = _clipped(points, domain, envelope)
    for _ in range(rounds):
        candidates = np.vstack([_orphan_seeds(orphans, boundary), _hole_seeds(cells, points)])
        candidates = _far_from(candidates, points, min_gap)
        if not len(candidates):
            break
        points = np.vstack([points[:fixed], candidates, points[fixed:]])
        fixed += len(candidates)
        cells, orphans = _clipped(points, domain, envelope)
    return Tessellation(seeds=points, n_fixed=fixed, cells=cells)


def cell_topology(
    cells: np.ndarray,
    frame: LocalFrame,
    seeds: np.ndarray | None = None,
    merge: float = TouchNumbers().vertex_merge,
) -> CellTopology:
    """Build the shared vertices and the rings of the cells.

    The rings are the exterior rings of `cells`, in the local frame, in m.

    Vertices closer than `merge` m merge into one. Refuses a cell that
    keeps fewer than 3 corners after the merge, listing the position of its seed
    (world frame) when `seeds` is given, cell `i` being the cell of seed `i`:
    a sliver cannot carry a finite-volume cell.

    Parameters
    ----------
    cells : np.ndarray
        Clipped cell polygons in the local frame, from `mesh.voronoi.tessellate`.
    frame : LocalFrame
        Local frame of the cells, from `mesh.voronoi_lines.local_frame`.
    seeds : np.ndarray | None, optional
        Seed of each cell (n, 2) in the local frame, None to locate a refused cell by itself. From
        `Tessellation.seeds`.
    merge : float, optional
        Distance in m under which two vertices merge, from `[mesh.touch]` vertex_merge.

    Returns
    -------
    CellTopology
        Vertices and rings.
    """
    import shapely

    rings = shapely.get_exterior_ring(np.asarray(cells))
    coords, owner = shapely.get_coordinates(rings, return_index=True)
    closing = np.r_[owner[1:] != owner[:-1], True]
    coords, owner = coords[~closing], owner[~closing]
    vertex_of = _merged_vertices(coords, merge)
    keep = _new_corner(vertex_of, owner)
    coords, vertex_of, owner = coords[keep], vertex_of[keep], owner[keep]
    counts = np.bincount(owner, minlength=len(cells))
    short = np.flatnonzero(counts < 3)
    if short.size:
        raise _generation_error(
            f"{short.size} cells keep fewer than 3 corners after the {merge} m "
            f"vertex merge: {_short_cell_listing(cells, frame, seeds, short)}; "
            "raise the cell size there or move the constraint lines apart"
        )
    _, compact = np.unique(vertex_of, return_inverse=True)
    first = np.full(int(compact.max()) + 1, len(coords), dtype=np.int64)
    np.minimum.at(first, compact, np.arange(len(compact)))
    vertices = coords[first]
    return CellTopology(
        vertices=vertices, rings=tuple(np.split(compact.astype(np.int64), np.cumsum(counts)[:-1]))
    )


def _short_cell_listing(
    cells: np.ndarray, frame: LocalFrame, seeds: np.ndarray | None, short: np.ndarray
) -> str:
    """List one position per refused cell, from its seed or corner.

    Parameters
    ----------
    cells : np.ndarray
        Cell polygons in the local frame. From `Tessellation.cells`.
    frame : LocalFrame
        Local frame of the cells, from `mesh.voronoi_lines.local_frame`.
    seeds : np.ndarray | None
        Seed of each cell in the local frame, or None. From `Tessellation.seeds`.
    short : np.ndarray
        Indices of the cells with fewer than 3 corners. Set in `mesh.voronoi.cell_topology`.

    Returns
    -------
    str
        Text giving at most `MAX_LISTED` positions in world coordinates.
    """
    import shapely

    rows = short[:MAX_LISTED]
    if seeds is not None:
        world = frame.to_world(np.asarray(seeds, dtype=np.float64)[rows])
        return "; ".join(
            f"seed {int(i)} at ({x:.3f}, {y:.3f})" for i, (x, y) in zip(rows, world, strict=True)
        )
    parts = []
    for i in rows.tolist():
        corners = shapely.get_coordinates(cells[i])
        if len(corners):
            x, y = frame.to_world(corners[0])
            parts.append(f"cell {i} near ({x:.3f}, {y:.3f})")
        else:
            parts.append(f"cell {i} is empty")
    return "; ".join(parts)


def _clipped(seeds: np.ndarray, domain: object, envelope: object):
    """The GEOS Voronoi cells of the seeds clipped to the domain.

    Returns the cells (one per seed, in seed order) and the orphan pieces: parts
    of a split cell that kept no seed. Refuses coincident seeds.

    Parameters
    ----------
    seeds : np.ndarray
        Seeds, (n, 2), in m, local frame.
    domain : object
        Domain to mesh, in the local frame.
    envelope : object
        Box of the cells, from `mesh.voronoi.voronoi_envelope`.

    Returns
    -------
    tuple
        Cells in seed order, and the orphan pieces.
    """
    import shapely
    import shapely.errors

    try:
        collection = shapely.voronoi_polygons(
            shapely.multipoints(seeds), extend_to=envelope, ordered=True
        )
    except shapely.errors.GEOSException as error:
        raise _generation_error(
            f"GEOS Voronoi failed, two seeds coincide: {error}; raise the cell size so the seeds stay apart"
        ) from error
    cells = np.asarray(shapely.get_parts(collection))
    if len(cells) != len(seeds):
        raise _generation_error(
            f"GEOS returned {len(cells)} Voronoi cells for {len(seeds)} seeds: two seeds coincide, "
            "raise the cell size so the seeds stay apart"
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


def _seed_pieces(clipped: np.ndarray, seeds: np.ndarray, ids: np.ndarray):
    """Keep the piece of each split cell nearest its seed; return the kept pieces and the orphans.

    Parameters
    ----------
    clipped : np.ndarray
        Multi-part geometries of the split cells. Set in `mesh.voronoi._clipped`.
    seeds : np.ndarray
        Seed of each split cell, (k, 2), in m.
    ids : np.ndarray
        Index of the seed of each split cell. Set in `mesh.voronoi._clipped`.

    Returns
    -------
    tuple
        Kept piece of each cell, and the orphan pieces.
    """
    import shapely

    parts, owner = shapely.get_parts(clipped, return_index=True)
    polygonal = (shapely.get_type_id(parts) == _POLYGON) & (shapely.area(parts) > 0.0)
    parts, owner = parts[polygonal], owner[polygonal]
    missing = np.setdiff1d(np.arange(len(clipped)), owner)
    if missing.size:
        raise _generation_error(
            "no part of the cell of seed(s) "
            f"{ids[missing][:MAX_LISTED].tolist()} lies inside the domain: "
            "move the line inside the domain or raise the cell size"
        )
    distance = shapely.distance(parts, shapely.points(seeds[owner]))
    order = np.lexsort((distance, owner))
    first = order[np.r_[True, owner[order][1:] != owner[order][:-1]]]
    is_kept = np.zeros(len(parts), dtype=bool)
    is_kept[first] = True
    return parts[first], parts[~is_kept]


def _orphan_seeds(orphans: np.ndarray, boundary: object) -> np.ndarray:
    """The boundary point nearest each orphan piece, as seed candidates [m].

    Parameters
    ----------
    orphans : np.ndarray
        Orphan pieces, from `mesh.voronoi._clipped`.
    boundary : object
        Boundary of the domain. Set in `mesh.voronoi._generated` or `mesh.voronoi.dual`.

    Returns
    -------
    np.ndarray
        Seed candidates, (k, 2), in m.
    """
    import shapely

    if not len(orphans):
        return np.empty((0, 2))
    lines = shapely.shortest_line(boundary, shapely.centroid(orphans))
    return shapely.get_coordinates(shapely.get_point(lines, 0))


def _hole_seeds(cells: np.ndarray, seeds: np.ndarray) -> np.ndarray:
    """A point on each interior ring (hole) of a cell, the one farthest from its seed [m].

    Parameters
    ----------
    cells : np.ndarray
        Clipped cells, from `mesh.voronoi._clipped`.
    seeds : np.ndarray
        Seed of each cell, (n, 2), in m. Set in `mesh.voronoi.tessellate`.

    Returns
    -------
    np.ndarray
        One point per hole, (k, 2), in m.
    """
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
    """The candidates at more than `gap` [m] from every seed and from each other, deduplicated.

    Parameters
    ----------
    candidates : np.ndarray
        Seed candidates, (k, 2), in m. Set in `mesh.voronoi.tessellate`.
    seeds : np.ndarray
        Existing seeds, (n, 2), in m. Set in `mesh.voronoi.tessellate`.
    gap : float
        Least distance in m to a seed and between candidates. Set in `mesh.voronoi.tessellate`.

    Returns
    -------
    np.ndarray
        Candidates kept.
    """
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


def _merged_vertices(coords: np.ndarray, merge: float) -> np.ndarray:
    """One id per vertex, the vertices closer than `merge` m merged by connected components.

    Parameters
    ----------
    coords : np.ndarray
        Corner coordinates of the rings, (n, 2), in m. Set in `mesh.voronoi.cell_topology`.
    merge : float
        Distance in m under which two vertices merge, from `[mesh.touch]` vertex_merge.

    Returns
    -------
    np.ndarray
        Vertex id of each corner.
    """
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components
    from scipy.spatial import cKDTree

    key = vertex_keys(coords, merge)
    _, first, inverse = np.unique(key, return_index=True, return_inverse=True)
    rank = np.empty(len(first), dtype=np.int64)
    rank[np.argsort(first, kind="stable")] = np.arange(len(first))
    unique_xy = coords[np.sort(first)]
    vertex_of = rank[inverse.ravel()]
    pairs = cKDTree(unique_xy).query_pairs(merge, output_type="ndarray")
    if not len(pairs):
        return vertex_of
    n = len(unique_xy)
    graph = coo_matrix((np.ones(len(pairs)), (pairs[:, 0], pairs[:, 1])), shape=(n, n))
    _, label = connected_components(graph, directed=False)
    representative = np.full(label.max() + 1, n, dtype=np.int64)
    np.minimum.at(representative, label, np.arange(n))
    return representative[label][vertex_of]


def _new_corner(vertex_of: np.ndarray, owner: np.ndarray) -> np.ndarray:
    """Drop the repeated corners of the rings: a vertex kept twice in a row, and the closing repeat.

    Parameters
    ----------
    vertex_of : np.ndarray
        Vertex id of each corner, from `mesh.voronoi._merged_vertices`.
    owner : np.ndarray
        Ring index of each corner. Set in `mesh.voronoi.cell_topology`.

    Returns
    -------
    np.ndarray
        Boolean mask of the corners kept.
    """
    same_ring = np.r_[False, owner[1:] == owner[:-1]]
    keep = ~(same_ring & (vertex_of == np.r_[-1, vertex_of[:-1]]))
    starts = np.flatnonzero(~same_ring)
    ends = np.r_[starts[1:], len(owner)] - 1
    position = np.where(keep, np.arange(len(keep)), -1)
    last_kept = np.maximum.accumulate(position)[ends]
    repeat = (last_kept != starts) & (vertex_of[last_kept] == vertex_of[starts])
    keep[last_kept[repeat]] = False
    return keep


# -- step 5: the face families and the zones of a generated mesh -------------------------

GEOLOGY_FAMILY = "geology"


def face_family_table(plan: ConstraintPlan, local: Grid) -> FaceTable | None:
    """The faces of the mirror pairs and of the box sides, one row per mesh edge, per family.

    Parameters
    ----------
    plan : ConstraintPlan
        Constraint seeds and faces, from `mesh.voronoi_constraints.place_constraints`.
    local : Grid
        Voronoi grid in the local frame. Set in `mesh.voronoi._grid_of_seeds`.

    Returns
    -------
    FaceTable | None
        Face table, None when no family has a face.
    """
    geometry, vertices = geometry_of(local), local.vertices
    families: list[tuple[str, dict[str, np.ndarray]]] = []
    segments, cells, nodes, edges = _mirror_faces(plan, local)
    faces = plan.faces
    for index, name in enumerate(plan.family_names):
        rows_of_family = np.flatnonzero(faces.segment_family[segments] == index)
        _, first = np.unique(edges[rows_of_family], return_index=True)
        own = rows_of_family[np.sort(first)]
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
    """The zone of each cell from the geology pairs, -1 where it is not one zone.

    Parameters
    ----------
    plan : ConstraintPlan
        Constraint seeds and faces, from `mesh.voronoi_constraints.place_constraints`.
    local : Grid
        Voronoi grid in the local frame. Set in `mesh.voronoi._grid_of_seeds`.
    table : FaceTable | None
        Faces of the families, from `mesh.voronoi.face_family_table`.
    zones_known : bool
        Whether the lines carry zone names. Set in `mesh.voronoi._grid_of_seeds`.

    Returns
    -------
    np.ndarray | None
        Zone index of each cell, None without geology faces or zone names.
    """
    if table is None or GEOLOGY_FAMILY not in table.names or not zones_known:
        return None
    geometry, vertices = geometry_of(local), local.vertices
    rows = table.family == table.names.index(GEOLOGY_FAMILY)
    cell_a, cell_b = table.cell_a[rows], table.cell_b[rows]
    inside = cell_b >= 0
    cell = np.concatenate([cell_a, cell_b[inside]])
    label = np.concatenate([table.zone_left[rows], table.zone_right[rows][inside]])
    known = label >= 0
    loose = _loose_segments(plan)
    mixed = _mixed_cells(loose, geometry, vertices, local.touch)
    cut = geometry.edge_cells[_lost_pair_edges(loose, plan, geometry, vertices, mixed)]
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
    """The label of each owner when it has exactly one, -1 otherwise.

    Parameters
    ----------
    owner : np.ndarray
        Owner index of each label. From `mesh.cells.components_without` or set in
        `mesh.voronoi.cell_zones`.
    label : np.ndarray
        Labels, 0 or more. Set in `mesh.voronoi.cell_zones`.
    size : int
        Number of owners. From `Geometry.n_cells` or set in `mesh.voronoi.cell_zones`.

    Returns
    -------
    np.ndarray
        One label per owner.
    """
    low = np.full(size, np.iinfo(np.int64).max, dtype=np.int64)
    high = np.full(size, -1, dtype=np.int64)
    np.minimum.at(low, owner, label)
    np.maximum.at(high, owner, label)
    return np.where((high >= 0) & (low == high), high, -1)


def _shared_rows(
    faces, family: int, segments: np.ndarray, edges: np.ndarray, own: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Give the shared rows of a family that are not own rows.

    The rows are those of its shared stretches, each with its flip.

    Parameters
    ----------
    faces : FaceLineState
        Face segments of the plan, from `ConstraintPlan.faces`.
    family : int
        Index of the family in `ConstraintPlan.family_names`. Set in
        `mesh.voronoi.face_family_table`.
    segments : np.ndarray
        Segments that became mesh edges, from `mesh.voronoi._mirror_faces`.
    edges : np.ndarray
        Mesh edge id of each of these segments, from `mesh.voronoi._mirror_faces`.
    own : np.ndarray
        Rows of `segments` that the family owns. Set in `mesh.voronoi.face_family_table`.

    Returns
    -------
    rows : np.ndarray
        Rows of `segments` shared with the family.
    flip : np.ndarray
        True where a row runs against the family line.
    """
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


def _mirror_faces(plan: ConstraintPlan, local: Grid):
    """Find the conformal mirror segments that became a mesh edge.

    Parameters
    ----------
    plan : ConstraintPlan
        Constraint seeds and faces, from `mesh.voronoi_constraints.place_constraints`.
    local : Grid
        Voronoi grid in the local frame. Set in `mesh.voronoi._grid_of_seeds`.

    Returns
    -------
    tuple
        Segment ids, their two cells (k, 2), their two nodes (k, 2) and their mesh edge ids.
    """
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


def _side_faces(geometry: Geometry, vertices: np.ndarray):
    """The ``boundary:<side>`` families: the boundary faces on each side of the vertex box.

    Parameters
    ----------
    geometry : Geometry
        Edges and cells of the grid, from `grid.geometry`.
    vertices : np.ndarray
        Vertex coordinates of the grid, (m, 2), in m. From `Grid.vertices`.

    Returns
    -------
    list
        One (family name, columns) pair per side that has faces.
    """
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
    """The geology segments that yielded (lost their pair), as linestrings.

    Parameters
    ----------
    plan : ConstraintPlan
        Constraint seeds and faces, from `mesh.voronoi_constraints.place_constraints`.

    Returns
    -------
    np.ndarray
        Geology segments without a mirror pair, as shapely lines.
    """
    import shapely

    faces = plan.faces
    if GEOLOGY_FAMILY not in plan.family_names:
        return np.empty(0, dtype=object)
    loose = np.flatnonzero(
        ~faces.segment_conformal & (faces.segment_family == plan.family_names.index(GEOLOGY_FAMILY))
    )
    return shapely.linestrings(faces.vertices[faces.segment_nodes[loose]]).reshape(-1)


def _lost_pair_edges(
    loose: np.ndarray,
    plan: ConstraintPlan,
    geometry: Geometry,
    vertices: np.ndarray,
    mixed: np.ndarray,
) -> np.ndarray:
    """The interior edges that touch a mixed cell or a loose segment.

    Parameters
    ----------
    loose : np.ndarray
        Geology segments without a mirror pair, from `mesh.voronoi._loose_segments`.
    plan : ConstraintPlan
        Constraint seeds and faces, from `mesh.voronoi_constraints.place_constraints`.
    geometry : Geometry
        Edges and cells of the grid, from `grid.geometry`.
    vertices : np.ndarray
        Vertex coordinates of the grid, (m, 2), in m. From `Grid.vertices`.
    mixed : np.ndarray
        Ids of the mixed cells, from `mesh.voronoi._mixed_cells`.

    Returns
    -------
    np.ndarray
        Ids of the interior edges.
    """
    import shapely
    from shapely.strtree import STRtree

    inner = geometry.edge_cells[:, 1] >= 0
    hit = inner & np.isin(geometry.edge_cells, mixed).any(axis=1)
    if loose.size:
        edges = shapely.linestrings(vertices[geometry.edge_nodes])
        touched = STRtree(edges).query(loose, predicate="intersects")[1]
        hit[touched] = True
    return np.flatnonzero(hit & inner)


def _mixed_cells(loose: np.ndarray, geometry: Geometry, vertices: np.ndarray, touch: TouchNumbers):
    """The cells crossed by a loose segment, within a relative face tolerance.

    Parameters
    ----------
    loose : np.ndarray
        Geology segments without a mirror pair, from `mesh.voronoi._loose_segments`.
    geometry : Geometry
        Edges and cells of the grid, from `grid.geometry`.
    vertices : np.ndarray
        Vertex coordinates of the grid, (m, 2), in m. From `Grid.vertices`.
    touch : TouchNumbers
        Touch tolerances, from `[mesh.touch]`.

    Returns
    -------
    np.ndarray
        Ids of the cells crossed.
    """
    import shapely

    if not loose.size:
        return np.empty(0, dtype=np.int64)
    tolerance = touch.short_side * float(np.median(geometry.edge_length))
    return mixed_cells(
        shapely.multilinestrings(loose), geometry, vertices, tolerance, touch.crossed_cell
    )


# -- steps 1 to 6: the generated mesh ------------------------------------------------------


def padded(rings: Sequence[np.ndarray]) -> np.ndarray:
    """One int32 row of vertex ids per cell, padded with -1.

    Parameters
    ----------
    rings : Sequence[np.ndarray]
        Vertex ids of each cell, from `CellTopology.rings`.

    Returns
    -------
    np.ndarray
        Int32 array (cells, largest node count).
    """
    width = max(len(ring) for ring in rings)
    rows = np.full((len(rings), width), -1, dtype=np.int32)
    for k, ring in enumerate(rings):
        rows[k, : len(ring)] = ring
    return rows


def _prepared(plan: MeshPlan, outline: float, numbers: LineNumbers) -> tuple[SizeField, tuple]:
    """Give the size field of the plan and the resampled lines.

    A plan without a size field gets a constant one at `nominal_size`.

    The lines are clipped to the domain once here, in the world frame, within
    `outline` times the domain extent: a line within that tolerance outside the
    domain is kept whole.

    Parameters
    ----------
    plan : MeshPlan
        Domain, lines and cell sizes to mesh, from `mesh.plan.plan`.
    outline : float
        Tolerance to the domain outline, as a share of the domain extent, from `[mesh.voronoi]`
        outline.
    numbers : LineNumbers
        Line numbers, from `[mesh.lines]`.

    Returns
    -------
    size_field : SizeField
        Target cell sizes on the DEM grid.
    lines : tuple
        Line families clipped and resampled, in the world frame.
    """
    size_field = plan.size_field
    if size_field is None:
        grid = plan.grid
        size_field = SizeField(np.full((grid.nrow, grid.ncol), plan.nominal_size), grid)
    xmin, ymin, xmax, ymax = plan.domain.bounds
    boundary_tol = outline * max(xmax - xmin, ymax - ymin)
    clipped = clip_families_to_domain(plan.lines, plan.domain, boundary_tol, numbers)
    lines = resample_families(
        clipped, domain=plan.domain, size_field=size_field, numbers=numbers
    ).families
    return size_field, lines


def _generated(options: MeshOptions, plan: MeshPlan) -> Grid:
    """The generated mesh: the steps 1 to 6 of the module docstring.

    Parameters
    ----------
    options : MeshOptions
        Mesh options, from `[mesh]`.
    plan : MeshPlan
        Domain, lines and cell sizes to mesh, from `mesh.plan.plan`.

    Returns
    -------
    Grid
        Voronoi grid in world coordinates.
    """
    import shapely

    size_field, lines = _prepared(plan, options.voronoi.outline, options.lines)
    frame = local_frame(plan.domain)
    h = SizeSampler(size_field, frame)
    zones = zone_names_of(lines)
    constraints = place_constraints(
        plan.domain, lines, zones, max(plan.grid.dx, plan.grid.dy), frame, h, options
    )
    face_lines = {
        family.name: tuple(frame.to_local(line) for line in family.lines)
        for family in lines
        if family.intent == "face"
    }
    domain = shapely.normalize(frame.to_local(plan.domain))
    shapely.prepare(domain)
    free = _free_seeds(plan, domain, constraints, h, options.voronoi)
    seeds = _relaxed_seeds(options, constraints, free, h, domain)
    return _grid_of_seeds(options, plan, constraints, seeds, frame, h, domain, zones, face_lines)


def _free_seeds(
    plan: MeshPlan,
    domain: object,
    constraints: ConstraintPlan,
    h: SizeSampler,
    numbers: VoronoiNumbers,
) -> np.ndarray:
    """Step 2: the free seeds at the h^-2 density, in Morton order, local frame [m].

    Parameters
    ----------
    plan : MeshPlan
        Plan whose seed starts the draw, from `mesh.plan.plan`.
    domain : object
        Domain to mesh, in the local frame. Set in `mesh.voronoi._generated`.
    constraints : ConstraintPlan
        Constraint seeds, from `mesh.voronoi_constraints.place_constraints`.
    h : SizeSampler
        Cell size at any local point, from `mesh.voronoi_lines.SizeSampler`.
    numbers : VoronoiNumbers
        Numbers of the generator, from `[mesh.voronoi]`.

    Returns
    -------
    np.ndarray
        Free seeds (n, 2) in m.
    """
    n_constraint = len(constraints.seeds.xy)
    hard, _ = constraint_disks(constraints, numbers)
    if len(hard.center):
        excl_xy = np.vstack([constraints.seeds.xy, hard.center])
        excl_radius = np.concatenate([constraints.seeds.size, hard.radius])
    else:
        excl_xy = constraints.seeds.xy
        excl_radius = constraints.seeds.size
    rng = np.random.Generator(np.random.PCG64(plan.seed))
    free = sample_free_seeds(
        rng,
        h,
        domain,
        excl_xy,
        excl_radius,
        free_seed_count(h, domain, n_constraint),
        numbers,
    )
    return free[morton_order(free, numbers.numbering_step)]


def _relaxed_seeds(
    options: MeshOptions,
    constraints: ConstraintPlan,
    free: np.ndarray,
    h: SizeSampler,
    domain: object,
) -> np.ndarray:
    """Step 3: the constraint seeds followed by the relaxed free seeds, local frame [m].

    Parameters
    ----------
    options : MeshOptions
        Mesh options, from `[mesh]`.
    constraints : ConstraintPlan
        Constraint seeds, from `mesh.voronoi_constraints.place_constraints`.
    free : np.ndarray
        Free seeds (n, 2) in m, from `mesh.voronoi._free_seeds`.
    h : SizeSampler
        Cell size at any local point, from `mesh.voronoi_lines.SizeSampler`.
    domain : object
        Domain to mesh, in the local frame. Set in `mesh.voronoi._generated`.

    Returns
    -------
    np.ndarray
        All seeds (k, 2) in m.
    """
    n_constraint = len(constraints.seeds.xy)
    tolerance = options.lloyd_tolerance
    return relax(
        np.vstack([constraints.seeds.xy, free]),
        n_constraint,
        h,
        domain,
        *constraint_disks(constraints, options.voronoi),
        tolerance=float(tolerance),
        numbers=options.voronoi,
    )


def imposed_face_lines(plan: ConstraintPlan) -> dict[str, tuple[object, ...]]:
    """Per family of `plan`, the line stretches its mirror pairs must realise as faces, local frame.

    A run of consecutive conformal segments sharing one mirror pair is one face, from the
    start of its first segment to the end of its last; a run counts only when both its end
    vertices are conformal (Berge 2019, def. 2), because only there the face of the pair
    spans the run. Segments that yielded to a higher-priority line or a river are not part
    of the commitment. For the lake family every segment counts, because an open shore
    only warns. A line crossed by a river is checked like any other: its crossing segment
    keeps its pair.

    Parameters
    ----------
    plan : ConstraintPlan
        Constraint seeds and faces, from `mesh.voronoi_constraints.place_constraints`.

    Returns
    -------
    dict[str, tuple[object, ...]]
        Line stretches of each family name.
    """
    import shapely

    faces = plan.faces
    nodes = faces.segment_nodes
    out: dict[str, list] = {name: [] for name in plan.family_names}
    segments = np.flatnonzero(faces.segment_conformal & (faces.segment_seeds >= 0).all(axis=1))
    kept: np.ndarray = np.empty((0, 2), dtype=np.int64)
    if segments.size:
        pairs = faces.segment_seeds[segments]
        _, group, count = np.unique(pairs, axis=0, return_inverse=True, return_counts=True)
        group = group.ravel()
        runs = np.column_stack([segments, segments])
        single = count[group] == 1
        merged = []
        for g in np.unique(group[~single]).tolist():
            members = segments[group == g]
            starts, stops = nodes[members, 0], nodes[members, 1]
            head = members[~np.isin(starts, stops)]
            tail = members[~np.isin(stops, starts)]
            merged.append(
                [head[0] if head.size else members[0], tail[0] if tail.size else members[-1]]
            )
        if merged:
            runs = np.vstack([runs[single], np.asarray(merged, dtype=np.int64)])
            runs = runs[np.argsort(runs[:, 0], kind="stable")]
        else:
            runs = runs[single]
        keep = (
            faces.vertex_conformal[nodes[runs[:, 0], 0]]
            & faces.vertex_conformal[nodes[runs[:, 1], 1]]
        )
        kept = runs[keep]
        for first, last in kept.tolist():
            name = plan.family_names[int(faces.segment_family[first])]
            out[name].append(
                shapely.LineString(
                    [faces.vertices[nodes[first, 0]], faces.vertices[nodes[last, 1]]]
                )
            )
    in_kept_run = np.zeros(len(nodes), dtype=bool)
    for first, last in kept.tolist():
        in_kept_run[first : last + 1] = True
    for segment, family in zip(
        faces.shared_segment.tolist(), faces.shared_family.tolist(), strict=True
    ):
        if in_kept_run[segment]:
            a, b = nodes[segment]
            out[plan.family_names[int(family)]].append(
                shapely.LineString([faces.vertices[a], faces.vertices[b]])
            )
    if LAKE_FAMILY_NAME in out:
        lake = plan.family_names.index(LAKE_FAMILY_NAME)
        for segment in np.flatnonzero(faces.segment_family == lake).tolist():
            a, b = nodes[segment]
            out[LAKE_FAMILY_NAME].append(shapely.LineString([faces.vertices[a], faces.vertices[b]]))
    return {name: tuple(lines) for name, lines in out.items()}


def _check_voronoi_build(
    options: MeshOptions,
    plan: ConstraintPlan,
    local: Grid,
    domain: object,
    frame: LocalFrame,
    cells: np.ndarray,
    seeds: np.ndarray,
    face_lines: Mapping[str, tuple],
) -> None:
    """Cheap build checks: cell validity and coverage, generator containment, chains, imposed faces.

    Parameters
    ----------
    options : MeshOptions
        Mesh options, from `[mesh]`.
    plan : ConstraintPlan
        Constraint seeds and chains, from `mesh.voronoi_constraints.place_constraints`.
    local : Grid
        Voronoi grid in the local frame. Set in `mesh.voronoi._grid_of_seeds`.
    domain : object
        Domain to mesh, in the local frame. Set in `mesh.voronoi._generated`.
    frame : LocalFrame
        Local frame, from `mesh.voronoi_lines.local_frame`.
    cells : np.ndarray
        Clipped cell polygons, from `Tessellation.cells`.
    seeds : np.ndarray
        Seeds in the local frame, from `Tessellation.seeds`.
    face_lines : Mapping[str, tuple]
        Face lines of each family name, in the local frame. Set in `mesh.voronoi._generated`.
    """
    import shapely

    check_domain_coverage(local, domain, origin=frame.origin)
    # A generator within `boundary_tol` of the domain sits on the ring like the boundary
    # seeds; only a farther one lies outside its clipped cell.
    xmin, ymin, xmax, ymax = domain.bounds
    boundary_tol = options.voronoi.outline * max(xmax - xmin, ymax - ymin)
    points = shapely.points(seeds)
    far = ~shapely.dwithin(cells, points, options.voronoi.centre_in_cell)
    far &= ~shapely.dwithin(domain, points, boundary_tol)
    if far.any():
        idx = int(np.flatnonzero(far)[0])
        x, y = frame.to_world(seeds[idx])
        raise _generation_error(
            f"{int(far.sum())} generator(s) lie outside their clipped cell, first seed {idx} "
            f"at ({x:.3f}, {y:.3f}): clip constraint lines to the domain or raise cell_size"
        )
    check_stream_chains(
        local,
        chains=plan.chains,
        lines=plan.source_lines,
        origin=frame.origin,
        river_cover=options.quality.river_cover,
    )
    check_imposed_faces(
        local,
        face_lines,
        committed=imposed_face_lines(plan),
        origin=frame.origin,
        open_shore=options.quality.open_shore,
    )


def _grid_of_seeds(
    options: MeshOptions,
    plan: MeshPlan,
    constraints: ConstraintPlan,
    seeds: np.ndarray,
    frame: LocalFrame,
    h: SizeSampler,
    domain: object,
    zones: tuple[str, ...],
    face_lines: Mapping[str, tuple],
) -> Grid:
    """Steps 4 to 6: the tessellation, the topology, the families, the `Grid` in world coordinates.

    Parameters
    ----------
    options : MeshOptions
        Mesh options, from `[mesh]`.
    plan : MeshPlan
        Domain, lines and cell sizes to mesh, from `mesh.plan.plan`.
    constraints : ConstraintPlan
        Constraint seeds, faces and chains, from `mesh.voronoi_constraints.place_constraints`.
    seeds : np.ndarray
        Constraint then free seeds, (n, 2), in m, from `mesh.voronoi._relaxed_seeds`.
    frame : LocalFrame
        Local frame, from `mesh.voronoi_lines.local_frame`.
    h : SizeSampler
        Cell size at any local point, from `mesh.voronoi_lines.SizeSampler`.
    domain : object
        Domain to mesh, in the local frame. Set in `mesh.voronoi._generated`.
    zones : tuple[str, ...]
        Zone names of the lines, from `mesh.families.zone_names`.
    face_lines : Mapping[str, tuple]
        Face lines of each family name, in the local frame. Set in `mesh.voronoi._generated`.

    Returns
    -------
    Grid
        Voronoi grid in world coordinates.
    """
    n_constraint = len(constraints.seeds.xy)
    numbers, touch = options.voronoi, options.touch
    tess = tessellate(
        seeds,
        n_constraint,
        domain,
        voronoi_envelope(domain, h.h_max, numbers.envelope),
        rounds=numbers.outline_rounds,
    )
    topology = cell_topology(tess.cells, frame, seeds=tess.seeds, merge=touch.vertex_merge)
    rows = padded(topology.rings)
    local = Grid(
        vertices=topology.vertices,
        cells=rows,
        centres=tess.seeds,
        engine="voronoi",
        touch=touch,
    )
    geometry_of(local)
    table = face_family_table(constraints, local)
    zone_of_cell = cell_zones(constraints, local, table, bool(zones))
    local = amend(local, faces=table, cell_zone=zone_of_cell)
    _check_voronoi_build(
        options, constraints, local, domain, frame, tess.cells, tess.seeds, face_lines
    )
    return Grid(
        vertices=frame.to_world(topology.vertices),
        cells=rows,
        centres=frame.to_world(tess.seeds),
        engine="voronoi",
        crs=plan.grid.crs,
        center_kind="generator",
        faces=table,
        chains=constraints.chains,
        cell_zone=zone_of_cell,
        zone_names=zones,
        seed=plan.seed,
        notes=(*plan.notes, *constraints.notes),
        touch=touch,
    )


# -- the engine entry -----------------------------------------------------------------------

_SIDE_STATEMENT = (
    "a side head applies to the cells whose generator lies on the side, so the head sits on "
    "the boundary; when no generator lies there it applies to the cells that have a face on "
    "the side"
)


def voronoi(options: MeshOptions, plan: MeshPlan) -> Grid:
    """Build the Voronoi mesh of the plan.

    The generators are generated, or are the vertices of a read triangulation.

    Parameters
    ----------
    options : MeshOptions
        Mesh options, from `[mesh]`.
    plan : MeshPlan
        Domain, lines and cell sizes to mesh, from `mesh.plan.plan`.

    Returns
    -------
    Grid
        Voronoi grid.
    """
    if plan.triangulation is not None:
        return annotate_side_cells(dual(plan, options), _SIDE_STATEMENT)
    grid = _generated(options, plan)
    return annotate_side_cells(grid, _SIDE_STATEMENT)


# -- the dual of a read triangulation ----------------------------------------------------------

CENTRE_TOLERANCE_ABS_M = 1.0e-9
# Families that get no staircase of dual faces: a lake shore is a cell family.
NO_STAIRCASE_FAMILIES = ("lakes",)


def _bridged(cells: np.ndarray, grid: Grid, centers: np.ndarray) -> np.ndarray:
    """The chain with a bridge cell inserted where two consecutive cells are not neighbours.

    Parameters
    ----------
    cells : np.ndarray
        Cell ids of a chain, in order. Set in `mesh.voronoi.dual_chains`.
    grid : Grid
        Voronoi grid. From `mesh.voronoi._dual_tessellation`.
    centers : np.ndarray
        Centre of each cell, (n, 2), in m. From `mesh.voronoi._dual_tessellation`.

    Returns
    -------
    np.ndarray
        Cell ids of the chain.
    """
    out = [int(cells[0])]
    for nxt in cells[1:].tolist():
        last = out[-1]
        if nxt != last and nxt not in neighbours(grid, last):
            common = np.intersect1d(neighbours(grid, last), neighbours(grid, nxt))
            if common.size:
                gap = np.hypot(*(centers[common] - centers[last]).T) + np.hypot(
                    *(centers[common] - centers[nxt]).T
                )
                out.append(int(common[np.argmin(gap)]))
        out.append(int(nxt))
    return np.asarray(out, dtype=np.int64)


def dual_chains(tri: ReadTriangulation, grid: Grid, centers: np.ndarray) -> tuple[Chain, ...]:
    """One chain per line of each cell family: the dual cells of its vertices, in order.

    Parameters
    ----------
    tri : ReadTriangulation
        Read triangulation, from `mesh.voronoi.read_triangulation`.
    grid : Grid
        Dual Voronoi grid. From `mesh.voronoi._dual_tessellation`.
    centers : np.ndarray
        Centre of each cell, (n, 2), in m. From `mesh.voronoi._dual_tessellation`.

    Returns
    -------
    tuple[Chain, ...]
        Chains.
    """
    chains: list[Chain] = []
    for name in tri.cell_families:
        family = tri.get(name)
        if family is None:
            continue
        for line in np.unique(family.line[family.line >= 0]).tolist():
            cells = line_vertices(family, line)
            if cells.size == 0:
                continue
            cells = cells[np.concatenate([[True], cells[1:] != cells[:-1]])]
            chains.append(
                Chain(family=name, chain_id=len(chains), cells=_bridged(cells, grid, centers))
            )
    return tuple(chains)


def _vertex_votes(tri: ReadTriangulation, triangle_label: np.ndarray, n_labels: int):
    """The label each triangulation vertex votes for, by the area of its known triangles.

    Parameters
    ----------
    tri : ReadTriangulation
        Read triangulation, from `mesh.voronoi.read_triangulation`.
    triangle_label : np.ndarray
        Label of each triangle, -1 when unknown. From `mesh.cells.components_without`.
    n_labels : int
        Number of labels. Set in `mesh.voronoi._staircase`.

    Returns
    -------
    np.ndarray
        Label of each vertex, -1 when no triangle around it has one.
    """
    triangles = tri.grid.cells
    weights = np.zeros((len(tri.grid.vertices), n_labels))
    known = triangle_label >= 0
    for corner in range(3):
        np.add.at(
            weights,
            (triangles[known, corner], triangle_label[known]),
            geometry_of(tri.grid).areas[known],
        )
    return np.where(weights.sum(axis=1) > 0.0, weights.argmax(axis=1), -1)


def _staircase(
    family: FamilyEdges, tri: ReadTriangulation, geometry: Geometry, vertices: np.ndarray
) -> FamilyEdges | None:
    """Build the dual faces between the two sides of a family.

    The staircase is made of the faces whose two cells differ in side.

    Parameters
    ----------
    family : FamilyEdges
        Face rows of one family on the triangulation. Set in `mesh.voronoi.dual_face_families`.
    tri : ReadTriangulation
        Read triangulation, from `mesh.voronoi.read_triangulation`.
    geometry : Geometry
        Edges and cells of the dual grid, from `grid.geometry`.
    vertices : np.ndarray
        Vertex coordinates of the dual grid, (m, 2), in m. From `mesh.voronoi._dual_tessellation`.

    Returns
    -------
    FamilyEdges | None
        Rows of the dual faces, None when no face separates the sides.
    """
    import shapely
    from shapely.strtree import STRtree

    component = components_without(geometry_of(tri.grid), family.cell_a, family.cell_b)
    vertex_side = _vertex_votes(tri, component, int(component.max()) + 1)
    side = np.full(geometry.n_cells, -1, dtype=np.int64)
    side[: len(vertex_side)] = vertex_side
    pairs = geometry.edge_cells
    faces = np.flatnonzero(
        (pairs[:, 1] >= 0) & (side[pairs[:, 0]] != side[np.maximum(pairs[:, 1], 0)])
    )
    if faces.size == 0:
        return None
    tri_xy = tri.grid.vertices
    start, stop = tri_xy[family.node_a], tri_xy[family.node_b]
    segments = shapely.linestrings(np.stack([start, stop], axis=1))
    middle = geometry.edge_midpoint[faces]
    nearest = STRtree(segments).query_nearest(shapely.points(middle))
    _, first = np.unique(nearest[0], return_index=True)
    row = nearest[1][first]
    tangent = stop[row] - start[row]
    offset = geometry.area_centroids[pairs[faces, 0]] - middle
    left_side = component[family.cell_a[row]]
    first_left = np.where(
        (side[pairs[faces, 0]] == left_side) | (side[pairs[faces, 1]] == left_side),
        side[pairs[faces, 0]] == left_side,
        tangent[:, 0] * offset[:, 1] - tangent[:, 1] * offset[:, 0] > 0.0,
    )
    cell_a = np.where(first_left, pairs[faces, 0], pairs[faces, 1])
    cell_b = np.where(first_left, pairs[faces, 1], pairs[faces, 0])
    nodes = geometry.edge_nodes[faces]
    face = vertices[nodes[:, 1]] - vertices[nodes[:, 0]]
    reach = geometry.area_centroids[cell_a] - vertices[nodes[:, 0]]
    keep = face[:, 0] * reach[:, 1] - face[:, 1] * reach[:, 0] > 0.0
    return FamilyEdges(
        name=family.name,
        node_a=np.where(keep, nodes[:, 0], nodes[:, 1]),
        node_b=np.where(keep, nodes[:, 1], nodes[:, 0]),
        cell_a=cell_a,
        cell_b=cell_b,
        zone_left=family.zone_left[row],
        zone_right=family.zone_right[row],
        line=family.line[row],
        forward=family.forward[row],
    )


def dual_face_families(
    tri: ReadTriangulation, geometry: Geometry, vertices: np.ndarray
) -> tuple[FamilyEdges, ...]:
    """The staircase of every face family of the triangulation but sides, cell and lake shores.

    Parameters
    ----------
    tri : ReadTriangulation
        Read triangulation, from `mesh.voronoi.read_triangulation`.
    geometry : Geometry
        Edges and cells of the dual grid, from `grid.geometry`.
    vertices : np.ndarray
        Vertex coordinates of the dual grid, (m, 2), in m. From `mesh.voronoi._dual_tessellation`.

    Returns
    -------
    tuple[FamilyEdges, ...]
        Face rows of each family.
    """
    out = []
    for family in tri.families:
        if (
            family.name.startswith("boundary:")
            or family.name in tri.cell_families
            or family.name in NO_STAIRCASE_FAMILIES
        ):
            continue
        staircase = _staircase(family, tri, geometry, vertices)
        if staircase is not None:
            out.append(staircase)
    return tuple(out)


def _plain_rows(name: str, edges: np.ndarray, geometry: Geometry) -> FamilyEdges:
    """The family `name` on the mesh edges `edges`, zones and line unknown.

    Parameters
    ----------
    name : str
        Name of the family.
    edges : np.ndarray
        Ids of the mesh edges. Set in `mesh.voronoi.river_faces` or `mesh.voronoi.side_faces`.
    geometry : Geometry
        Edges and cells of the grid, from `grid.geometry`.

    Returns
    -------
    FamilyEdges
        Face rows.
    """
    unknown = np.full(edges.size, -1, dtype=np.int32)
    return FamilyEdges(
        name=name,
        node_a=geometry.edge_nodes[edges, 0],
        node_b=geometry.edge_nodes[edges, 1],
        cell_a=geometry.edge_cells[edges, 0],
        cell_b=geometry.edge_cells[edges, 1],
        zone_left=unknown,
        zone_right=unknown,
        line=np.full(edges.size, -1, dtype=np.int64),
        forward=np.ones(edges.size, dtype=bool),
    )


def river_faces(
    tri: ReadTriangulation, geometry: Geometry, vertices: np.ndarray
) -> FamilyEdges | None:
    """The dual faces a river edge of the triangulation crosses, so the river cells touch them.

    Parameters
    ----------
    tri : ReadTriangulation
        Read triangulation, from `mesh.voronoi.read_triangulation`.
    geometry : Geometry
        Edges and cells of the dual grid, from `grid.geometry`.
    vertices : np.ndarray
        Vertex coordinates of the dual grid, (m, 2), in m. From `mesh.voronoi._dual_tessellation`.

    Returns
    -------
    FamilyEdges | None
        River face rows, None without a river or a crossed face.
    """
    import shapely
    from shapely.strtree import STRtree

    rivers = tri.get(RIVERS)
    if rivers is None or rivers.node_a.size == 0:
        return None
    generators = tri.grid.vertices
    river_edges = shapely.linestrings(
        np.stack([generators[rivers.node_a], generators[rivers.node_b]], axis=1)
    )
    faces = shapely.linestrings(
        np.stack([vertices[geometry.edge_nodes[:, 0]], vertices[geometry.edge_nodes[:, 1]]], axis=1)
    )
    edges = np.unique(STRtree(faces).query(river_edges, predicate="intersects")[1])
    return _plain_rows(RIVERS, edges, geometry) if edges.size else None


def side_faces(
    geometry: Geometry,
    vertices: np.ndarray,
    centers: np.ndarray,
    side_centre: float = TouchNumbers().side_centre,
) -> tuple[FamilyEdges, ...]:
    """The families ``boundary:<side>``: the boundary faces on a side of the vertex box.

    Parameters
    ----------
    geometry : Geometry
        Edges and cells of the grid, from `grid.geometry`.
    vertices : np.ndarray
        Vertex coordinates of the grid, (m, 2), in m. From `mesh.voronoi._dual_tessellation`.
    centers : np.ndarray
        Centre of each cell, (n, 2), in m. From `mesh.voronoi._dual_tessellation`.
    side_centre : float, optional
        Distance of a centre to a side under which it lies on it, as a share of the cell size, from
        `[mesh.touch]` side_centre.

    Returns
    -------
    tuple[FamilyEdges, ...]
        Face rows of each side that has faces.
    """
    outer = np.flatnonzero(geometry.edge_cells[:, 1] < 0)
    pairs = geometry.edge_nodes[outer]
    side_of_face = box_side_of_edges(vertices, pairs[:, 0], pairs[:, 1])
    low = vertices.min(axis=0)
    high = vertices.max(axis=0)
    size = np.sqrt(geometry.areas)
    centre_tolerance = np.maximum(CENTRE_TOLERANCE_ABS_M, side_centre * size)
    sides = {}
    for index, (side, axis, value) in enumerate(
        zip(BOX_SIDES, (0, 0, 1, 1), (low[0], high[0], low[1], high[1]), strict=True)
    ):
        on_side = side_of_face == index
        centred = np.abs(centers[:, axis] - value) <= centre_tolerance
        if centred.any():
            on_side &= centred[geometry.edge_cells[outer, 0]]
        if on_side.any():
            sides[side] = outer[on_side]
    return tuple(_plain_rows(f"boundary:{side}", sides[side], geometry) for side in sorted(sides))


_FACES_NOTE = (
    "voronoi dual faces do not follow the face family lines: a face family is the "
    "staircase of dual faces between its two sides, rivers faces are the dual faces "
    "a river edge crosses"
)
_NOTE_READ = "voronoi generators are the vertices of the input triangulation"
_NOTE_TRIANGLES = "the triangulation was read, its family lines were not embedded"


@dataclass(frozen=True, eq=False)
class ReadTriangulation:
    """A read triangulation as a triangle grid, with its families and the zone names they index.

    Parameters
    ----------
    grid : Grid
        Triangle grid of the read triangulation.
    lookup : EdgeLookup
        Edge lookup of the triangles.
    families : tuple[FamilyEdges, ...]
        Face rows of each family, box sides included.
    zone_names : tuple[str, ...]
        Names that the zone indices point to.
    cell_families : tuple[str, ...]
        Names of the families meshed as cells.
    notes : tuple[str, ...]
        Notes of the reading.
    """

    grid: Grid
    lookup: EdgeLookup
    families: tuple[FamilyEdges, ...]
    zone_names: tuple[str, ...]
    cell_families: tuple[str, ...]
    notes: tuple[str, ...]

    def get(self, name: str) -> FamilyEdges | None:
        """The family named `name`, or None.

        Parameters
        ----------
        name : str
            Name of the family.

        Returns
        -------
        FamilyEdges | None
            Face rows of that family, or None.
        """
        return next((family for family in self.families if family.name == name), None)


def read_triangulation(
    plan: MeshPlan, edge_on_line: float = LineNumbers().edge_on_line
) -> ReadTriangulation:
    """The families of the triangulation of `plan`: physical line groups first, else the lines.

    Parameters
    ----------
    plan : MeshPlan
        Plan holding the read triangulation, from `mesh.plan.plan`.
    edge_on_line : float, optional
        Distance in m within which an edge lies on a line, from `[mesh.lines]`.

    Returns
    -------
    ReadTriangulation
        Triangulation with its families.
    """
    triangulation = plan.triangulation
    vertices = np.asarray(triangulation.vertices, dtype=np.float64)
    triangles = np.asarray(triangulation.triangles, dtype=np.int64)
    grid = Grid(
        vertices=vertices,
        cells=triangles,
        centres=vertices[triangles].mean(axis=1),
        engine="triangle",
        center_kind="vertex_mean",
    )
    lookup = edge_lookup(vertices, triangles)
    labelled, label_zones, notes = families_from_labels(triangulation.edge_labels, lookup, grid)
    from_labels = frozenset(family.name for family in labelled)
    matched = families_from_matching(
        plan, grid, lookup, skip=from_labels, edge_on_line=edge_on_line
    )
    cell_families = {family.name for family in plan.lines if family.intent == "cell"}
    if RIVERS in from_labels:
        cell_families.add(RIVERS)
    return ReadTriangulation(
        grid=grid,
        lookup=lookup,
        families=labelled + matched + box_side_edges(grid, lookup),
        zone_names=label_zones if "geology" in from_labels else zone_names_of(plan.lines),
        cell_families=tuple(sorted(cell_families)),
        notes=(_NOTE_TRIANGLES, *notes),
    )


def _dual_tessellation(
    options: MeshOptions,
    tri: ReadTriangulation,
    plan: MeshPlan,
    frame: LocalFrame,
    domain: object,
):
    """Step 4 on the triangulation vertices: the local and world Grids of the tessellation.

    Parameters
    ----------
    options : MeshOptions
        Mesh options, from `[mesh]`.
    tri : ReadTriangulation
        Read triangulation, from `mesh.voronoi.read_triangulation`.
    plan : MeshPlan
        Plan of the mesh, from `mesh.plan.plan`.
    frame : LocalFrame
        Local frame, from `mesh.voronoi_lines.local_frame`.
    domain : object
        Domain to mesh, in the local frame. Set in `mesh.voronoi.dual`.

    Returns
    -------
    tuple
        Voronoi grid in world coordinates, and its centres.
    """
    generators = tri.grid.vertices
    seeds = frame.to_local(generators)
    numbers, touch = options.voronoi, options.touch
    tess = tessellate(
        seeds,
        len(seeds),
        domain,
        voronoi_envelope(domain, plan.nominal_size, numbers.envelope),
        rounds=numbers.outline_rounds,
    )
    topology = cell_topology(tess.cells, frame, seeds=tess.seeds, merge=touch.vertex_merge)
    rows = padded(topology.rings)
    # The generators come first and unmoved. The boundary seeds the tessellation added follow.
    centres = np.vstack([generators, frame.to_world(tess.seeds[len(generators) :])])
    local = Grid(vertices=topology.vertices, cells=rows, centres=tess.seeds, engine="voronoi")
    geometry_of(local)
    check_domain_coverage(local, domain, origin=frame.origin)
    grid = Grid(
        vertices=frame.to_world(topology.vertices),
        cells=rows,
        centres=centres,
        engine="voronoi",
        crs=plan.grid.crs,
        center_kind="generator",
        touch=touch,
    )
    return grid, centres


def dual(plan: MeshPlan, options: MeshOptions | None = None) -> Grid:
    """Build the dual of the triangulation of the plan.

    Steps 4 and 5 run on its vertices, with the family staircases.

    Parameters
    ----------
    plan : MeshPlan
        Plan holding the read triangulation, from `mesh.plan.plan`.
    options : MeshOptions | None, optional
        Mesh options, from `[mesh]`, the defaults when None.

    Returns
    -------
    Grid
        Voronoi grid.
    """
    import shapely

    options = options or MeshOptions()
    tri = read_triangulation(plan, options.lines.edge_on_line)
    frame = local_frame(plan.domain)
    domain = shapely.normalize(frame.to_local(plan.domain))
    shapely.prepare(domain)
    grid, centres = _dual_tessellation(options, tri, plan, frame, domain)
    geometry = geometry_of(grid)
    chains = dual_chains(tri, grid, centres)
    vertices = grid.vertices
    families = (
        river_faces(tri, geometry, vertices),
        *side_faces(geometry, vertices, centres, options.touch.side_centre),
        *dual_face_families(tri, geometry, vertices),
    )
    return amend(
        grid,
        faces=face_table(tuple(family for family in families if family is not None)),
        chains=chains,
        zone_names=tri.zone_names,
        notes=(
            *plan.notes,
            *tri.notes,
            _NOTE_READ,
            _FACES_NOTE,
        ),
    )


ENGINES = {"voronoi": voronoi}
