"""The heads rule: drawing a mapped stream network down the model's receiver graph.

Below a stream head, mapped lines follow ditches, field borders and rectified channels that a
DEM-based groundwater model cannot reproduce. Projecting those lines cell by cell turns path
noise into false error in the downslope-distance criterion of Abherve et al. (2023). The heads
rule keeps only where the map says each stream starts and traces the rest along the model's
own single-flow-direction receiver graph, so the drawn network connects to the outlet by
construction.

Method, in calculation order:

1. Free ends (`network_head_candidates`): reproject mapped lines to the mesh CRS, node them at
   every intersection, merge between junctions and free ends, and drop free ends lying on the
   catchment cut outline.
2. Upstream selection (`trace_from_heads`): accumulate drained area down the receiver graph,

       A_d(n) = a_n + sum_{m : r(m) = n} A_d(m),

   where `a_n` is the cell area in m2 and `r(m)` is the receiver of cell `m`. For each free
   end and the opposite end of its merged reach, read the largest drained area within
   `snap_radius_m` (or at the nearest active cell when the mesh is coarser). Keep the free end
   as a head when `A_d(free_end) <= A_d(reach_end)`: drainage area decides, never line
   digitization direction.
3. Landing: snap each kept head to the nearest active cell within `snap_radius_m` satisfying
   `A_d(n) >= min_drained_area_m2`. A head with no such cell is marked lost (`-1`, `NaN`).
4. Tracing: walk the receivers `r(n)` from each landed head cell and each active forced cell
   (such as a dam foot where a stream leaves a reservoir) until the descent ends or meets an
   already traced cell. Forced cells augment a map that draws; they never rescue one whose
   heads all fail to land.

Assumptions and units: planar projected mesh coordinates in metres, cell areas in m2, single
flow direction on `DownslopeMetric`.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

from hydromodpy.errors import TerrainError
from hydromodpy.terrain.routing import DownslopeMetric, accumulate_on_downhill_graph
from hydromodpy.terrain.streams import line_parts

# Endpoints within 1 cm are treated as one junction or one head: far above floating-point
# noding noise and far below hydrographic map precision.
ENDPOINT_MATCH_DECIMALS = 2
CUT_END_TOLERANCE_M = 0.01
# Mean length of one degree of latitude on the WGS84 ellipsoid (110 574 m at the equator to
# 111 694 m at the poles); the 1 cm cut tolerance only needs this order of magnitude when
# the cut CRS is geographic.
METRES_PER_DEGREE_LATITUDE = 111_320.0


def _xy_points(values: np.ndarray, name: str) -> np.ndarray:
    """Validate and return an ``(n, 2)`` float array of planar coordinates in metres."""
    array = np.asarray(values, dtype=float)
    if array.size == 0:
        return np.empty((0, 2), dtype=float)
    if array.ndim != 2 or array.shape[1] != 2:
        raise TerrainError(
            f"{name} has shape {array.shape}, expected (n, 2); pass planar (x, y) rows",
            code="E1003",
        )
    return array


@dataclass(frozen=True, slots=True)
class HeadCandidates:
    """Free ends of a mapped stream network in the mesh CRS, paired with their reach ends.

    `head_xy` holds each candidate free end (m), `reach_end_xy` the other end of its merged
    reach (m), row for row. `map_points_xy` samples the mapped lines (m) for measuring trace
    proximity to the map. `forced_cells` are model cell indices traced directly as heads (such
    as dam feet). `n_cut_ends` counts free ends discarded because they lie on the cut outline.
    """

    head_xy: np.ndarray
    reach_end_xy: np.ndarray
    map_points_xy: np.ndarray
    forced_cells: np.ndarray | None = None
    n_cut_ends: int = 0

    def __post_init__(self) -> None:
        heads = _xy_points(self.head_xy, "head_xy")
        ends = _xy_points(self.reach_end_xy, "reach_end_xy")
        if heads.shape != ends.shape:
            raise TerrainError(
                f"head_xy {heads.shape} and reach_end_xy {ends.shape} must match row for row",
                code="E1003",
            )
        object.__setattr__(self, "head_xy", heads)
        object.__setattr__(self, "reach_end_xy", ends)
        object.__setattr__(self, "map_points_xy", _xy_points(self.map_points_xy, "map_points_xy"))
        forced = (
            np.empty(0, dtype=np.int64)
            if self.forced_cells is None
            else np.asarray(self.forced_cells, dtype=np.int64)
        )
        if forced.ndim != 1:
            raise TerrainError(
                f"forced_cells has shape {forced.shape}, expected 1-D cell indices", code="E1003"
            )
        object.__setattr__(self, "forced_cells", np.unique(forced))

    @property
    def n_candidates(self) -> int:
        """Number of candidate free ends examined from the mapped lines."""
        return int(self.head_xy.shape[0])


@dataclass(frozen=True, slots=True)
class HeadsSettings:
    """Landing rule for channel heads: search radius (m) and minimum drained area (m2)."""

    snap_radius_m: float
    min_drained_area_m2: float

    def __post_init__(self) -> None:
        radius = float(self.snap_radius_m)
        min_area = float(self.min_drained_area_m2)
        if not np.isfinite(radius) or radius < 0.0:
            raise TerrainError(
                f"snap_radius_m is {radius}, must be finite and non-negative; give a length in m",
                code="E1003",
            )
        if not np.isfinite(min_area) or min_area < 0.0:
            raise TerrainError(
                f"min_drained_area_m2 is {min_area}, must be finite and non-negative; give m2",
                code="E1003",
            )
        object.__setattr__(self, "snap_radius_m", radius)
        object.__setattr__(self, "min_drained_area_m2", min_area)


@dataclass(frozen=True, slots=True)
class HeadTrace:
    """Mapped stream network traced downslope from its channel heads.

    `traced` is the `(n_cells,)` boolean mask of the drawn map. `head_xy` holds the kept
    upstream heads (m), `head_cell` the landing cell index (-1 when lost), and
    `snap_distance_m` the planar snap distance in m (NaN when lost). `forced_cell` lists the
    active forced cells traced as heads. `near_map_share` is the fraction of traced cells
    within `settings.snap_radius_m` of `map_points_xy` (NaN if no map samples were given).
    """

    traced: np.ndarray
    head_xy: np.ndarray
    head_cell: np.ndarray
    snap_distance_m: np.ndarray
    forced_cell: np.ndarray
    n_candidates: int
    near_map_share: float
    settings: HeadsSettings
    n_cut_ends: int = 0

    @property
    def n_lost(self) -> int:
        """Number of kept heads that found no eligible landing cell within the snap radius."""
        return int(np.count_nonzero(self.head_cell < 0))


def _window_max_drained_area(
    tree, drained_m2: np.ndarray, points_xy: np.ndarray, radius_m: float
) -> np.ndarray:
    """Largest drained area (m2) within `radius_m` of each point, falling back to nearest cell.

    A mapped confluence often lies beside the model talweg, so reading the maximum drained area
    in the snap window avoids picking a neighbouring hillslope cell.
    """
    nearest = tree.query(points_xy)[1]
    area = drained_m2[nearest].astype(float)
    for row, cells in enumerate(tree.query_ball_point(points_xy, r=radius_m)):
        if cells:
            area[row] = float(drained_m2[cells].max())
    return area


def _land_heads(
    centres_xy: np.ndarray, landing_cells: np.ndarray, head_xy: np.ndarray, radius_bound_m: float
) -> tuple[np.ndarray, np.ndarray]:
    """Snap each head to the nearest eligible cell within `radius_bound_m` (-1 and NaN if lost)."""
    from scipy.spatial import cKDTree

    head_cell = np.full(head_xy.shape[0], -1, dtype=np.int64)
    snap_distance = np.full(head_xy.shape[0], np.nan, dtype=float)
    if landing_cells.size:
        distance, slot = cKDTree(centres_xy[landing_cells]).query(
            head_xy, distance_upper_bound=radius_bound_m
        )
        landed = np.isfinite(distance)
        head_cell[landed] = landing_cells[slot[landed]]
        snap_distance[landed] = distance[landed]
    return head_cell, snap_distance


def _trace_down(downstream: np.ndarray, starts: list[int]) -> np.ndarray:
    """Follow single-flow receivers from every start cell until the graph ends or merges."""
    traced = np.zeros(downstream.size, dtype=bool)
    for start in starts:
        cell = int(start)
        while cell >= 0 and not traced[cell]:
            traced[cell] = True
            cell = int(downstream[cell])
    return traced


def trace_from_heads(
    metric: DownslopeMetric,
    candidates: HeadCandidates,
    *,
    cell_area_m2: np.ndarray,
    settings: HeadsSettings,
) -> HeadTrace:
    """Trace a mapped stream network down `metric.graph` from its upstream channel heads.

    A free end is kept when its window maximum drained area does not exceed that of the other
    end of its reach (ties kept). Each kept head lands on the nearest active cell within
    `settings.snap_radius_m` draining at least `settings.min_drained_area_m2`, else is lost.
    Receivers are walked from every landed head and every active forced cell without stopping
    at the outlet; cutting to the scored catchment happens downstream.
    """
    from scipy.spatial import cKDTree

    graph = metric.graph
    areas = np.asarray(cell_area_m2, dtype=float).reshape(-1)
    if areas.size != graph.active.size:
        raise TerrainError(
            f"cell_area_m2 has {areas.size} cells, expected {graph.active.size} to match the graph",
            code="E1003",
        )
    drained = accumulate_on_downhill_graph(graph, np.where(np.isfinite(areas), areas, 0.0))
    usable = np.flatnonzero(graph.active & np.isfinite(drained))
    radius = settings.snap_radius_m
    # "Within snap_radius_m" means distance <= snap_radius_m, in one place for every test
    # below. cKDTree.query applies a strict `<` on distance_upper_bound, so nudge the bound by
    # one ulp: a cell exactly at snap_radius_m counts as near, when landing a head and when
    # measuring near_map_share.
    bound = float(np.nextafter(radius, np.inf))
    min_area = settings.min_drained_area_m2

    def refuse(reason: str) -> TerrainError:
        return TerrainError(
            f"heads rule draws no stream ({reason}); "
            "widen snap_radius_m or lower min_drained_area_m2",
            code="E1002",
        )

    if candidates.n_candidates == 0 or usable.size == 0:
        cut_note = f", {candidates.n_cut_ends} cut" if candidates.n_cut_ends else ""
        raise refuse(f"no free end on an active cell{cut_note}")

    centres = np.asarray(metric.centroids, dtype=float)[:, :2]
    tree = cKDTree(centres[usable])
    head_area = _window_max_drained_area(tree, drained[usable], candidates.head_xy, radius)
    end_area = _window_max_drained_area(tree, drained[usable], candidates.reach_end_xy, radius)
    head_xy = candidates.head_xy[head_area <= end_area]
    if head_xy.shape[0] == 0:
        raise refuse("every free end drains more than its reach end")

    landing = usable[drained[usable] >= min_area]
    head_cell, snap_distance = _land_heads(centres, landing, head_xy, bound)
    if not np.any(head_cell >= 0):
        raise refuse(f"all {head_xy.shape[0]} head(s) lost")

    asked = candidates.forced_cells
    forced = asked[(asked >= 0) & (asked < graph.active.size)]
    forced = forced[graph.active[forced]]
    traced = _trace_down(graph.downstream, [*head_cell[head_cell >= 0].tolist(), *forced.tolist()])

    near_share = float("nan")
    if candidates.map_points_xy.shape[0]:
        gap, _ = cKDTree(candidates.map_points_xy).query(
            centres[traced], distance_upper_bound=bound
        )
        near_share = float(np.mean(np.isfinite(gap)))

    return HeadTrace(
        traced=traced,
        head_xy=head_xy,
        head_cell=head_cell,
        snap_distance_m=snap_distance,
        forced_cell=forced,
        n_candidates=candidates.n_candidates,
        near_map_share=near_share,
        settings=settings,
        n_cut_ends=candidates.n_cut_ends,
    )


def concat_candidates(first: HeadCandidates, second: HeadCandidates) -> HeadCandidates:
    """Combine candidates from two maps (for example permanent and complete networks).

    Free ends closer than 1 cm are deduplicated so a head shared by both maps counts once.
    Forced cells are merged without duplicates and cut-end counts are summed.
    """
    head_xy = np.concatenate([first.head_xy, second.head_xy])
    reach_end_xy = np.concatenate([first.reach_end_xy, second.reach_end_xy])
    if head_xy.shape[0]:
        _, idx = np.unique(np.round(head_xy, ENDPOINT_MATCH_DECIMALS), axis=0, return_index=True)
        keep = np.sort(idx)
        head_xy = head_xy[keep]
        reach_end_xy = reach_end_xy[keep]
    return HeadCandidates(
        head_xy=head_xy,
        reach_end_xy=reach_end_xy,
        map_points_xy=np.concatenate([first.map_points_xy, second.map_points_xy]),
        forced_cells=np.concatenate([first.forced_cells, second.forced_cells]),
        n_cut_ends=first.n_cut_ends + second.n_cut_ends,
    )


def head_indices(trace: HeadTrace) -> dict[str, float]:
    """Diagnostic indices published for a heads-rule trace."""
    landed = trace.snap_distance_m[np.isfinite(trace.snap_distance_m)]
    return {
        "n_heads": float(trace.head_cell.size),
        "n_heads_lost": float(trace.n_lost),
        "n_cut_ends": float(trace.n_cut_ends),
        "n_forced_heads": float(trace.forced_cell.size),
        "head_snap_p90_m": float(np.percentile(landed, 90.0)) if landed.size else float("nan"),
        "heads_trace_near_map_share": float(trace.near_map_share),
    }


def _reproject_geometries(geometries: Sequence, source_crs, target_crs) -> list:
    """Reproject non-empty geometries from `source_crs` to `target_crs`."""
    from pyproj import CRS, Transformer
    from shapely.ops import transform

    def require_crs(label, name: str):
        if label is None or (isinstance(label, str) and not label.strip()):
            raise TerrainError(
                f"{name} is missing; declare the CRS of the lines and the mesh", code="E1003"
            )
        return CRS.from_user_input(label)

    origin = require_crs(source_crs, "geometry_crs")
    target = require_crs(target_crs, "mesh_crs")
    parts = [geom for geom in geometries if geom is not None and not geom.is_empty]
    if not parts or origin.equals(target):
        return parts
    project = Transformer.from_crs(origin, target, always_xy=True).transform
    return [transform(project, geom) for geom in parts]


def _distance_to_outline(points_xy: np.ndarray, outline, mesh_crs, cut_crs) -> np.ndarray:
    """Distance from mesh-CRS points to `outline.boundary`, evaluated in `cut_crs`."""
    import shapely
    from pyproj import CRS, Transformer

    mesh = CRS.from_user_input(mesh_crs)
    cut = CRS.from_user_input(cut_crs)
    coords = points_xy
    if not mesh.equals(cut):
        x, y = Transformer.from_crs(mesh, cut, always_xy=True).transform(
            points_xy[:, 0], points_xy[:, 1]
        )
        coords = np.column_stack([x, y])
    return np.asarray(shapely.distance(shapely.points(coords), outline.boundary), dtype=float)


def _cut_tolerance(cut_crs) -> float:
    """Convert `CUT_END_TOLERANCE_M` (m) into the units of `cut_crs`."""
    from pyproj import CRS

    cut = CRS.from_user_input(cut_crs)
    if cut.is_geographic:
        return CUT_END_TOLERANCE_M / METRES_PER_DEGREE_LATITUDE
    return CUT_END_TOLERANCE_M / float(cut.axis_info[0].unit_conversion_factor)


def network_head_candidates(
    lines: Sequence,
    *,
    mesh_crs,
    geometry_crs,
    sample_step_m: float = 10.0,
    cut_outline=None,
    cut_crs=None,
    forced_cells: np.ndarray | None = None,
) -> HeadCandidates:
    """Extract free ends and reach ends from mapped stream lines in the mesh CRS.

    Lines are reprojected to `mesh_crs`, noded at every intersection (including T-junctions
    without a shared vertex) and merged between junctions and free ends. A free end is an
    endpoint met once; closed rings have none, and a reach meeting a ring ends at a junction.
    `cut_outline` (in `cut_crs`) discards free ends created by clipping the map to the
    catchment and counts them in `n_cut_ends`. Lines are sampled every `sample_step_m` m.
    """
    import shapely

    if not sample_step_m > 0.0:
        raise TerrainError(
            f"sample_step_m is {sample_step_m!r}, must be positive; give a step in m", code="E1003"
        )
    reprojected = _reproject_geometries(list(lines), geometry_crs, mesh_crs)
    parts = [
        line
        for line in line_parts(reprojected, refusal="heads extraction expects line geometries")
        if line.length > 0.0
    ]
    if not parts:
        empty = np.empty((0, 2), dtype=float)
        return HeadCandidates(
            head_xy=empty,
            reach_end_xy=empty,
            map_points_xy=empty,
            forced_cells=forced_cells,
        )

    noded = shapely.union_all(np.asarray(parts, dtype=object))
    merged = [
        part
        for part in shapely.get_parts(shapely.line_merge(noded))
        if part.geom_type == "LineString" and part.length > 0.0
    ]
    # Closed rings carry no free end, yet their closing point counts twice so a reach meeting
    # the ring there is recognized as a junction rather than a free end.
    ends: list[tuple[np.ndarray, np.ndarray]] = []
    ring_points: list[np.ndarray] = []
    for line in merged:
        coords = np.asarray(line.coords, dtype=float)[:, :2]
        if line.is_ring:
            ring_points.extend((coords[0], coords[-1]))
            continue
        ends.append((coords[0], coords[-1]))

    counts = Counter(
        tuple(np.round(point, ENDPOINT_MATCH_DECIMALS))
        for point in [*(point for pair in ends for point in pair), *ring_points]
    )
    head_xy: list[np.ndarray] = []
    reach_end_xy: list[np.ndarray] = []
    for first, last in ends:
        for point, other in ((first, last), (last, first)):
            if counts[tuple(np.round(point, ENDPOINT_MATCH_DECIMALS))] == 1:
                head_xy.append(point)
                reach_end_xy.append(other)

    heads = np.asarray(head_xy, dtype=float).reshape(-1, 2)
    reach_ends = np.asarray(reach_end_xy, dtype=float).reshape(-1, 2)
    n_cut_ends = 0
    if cut_outline is not None and heads.shape[0]:
        outline_crs = mesh_crs if cut_crs is None else cut_crs
        gap = _distance_to_outline(heads, cut_outline, mesh_crs, outline_crs)
        kept = gap > _cut_tolerance(outline_crs)
        n_cut_ends = int(np.count_nonzero(~kept))
        heads, reach_ends = heads[kept], reach_ends[kept]

    samples: list[np.ndarray] = []
    for line in merged:
        steps = np.append(np.arange(0.0, line.length, float(sample_step_m)), line.length)
        samples.append(shapely.get_coordinates(shapely.line_interpolate_point(line, steps)))

    return HeadCandidates(
        head_xy=heads,
        reach_end_xy=reach_ends,
        map_points_xy=np.concatenate(samples).reshape(-1, 2),
        forced_cells=forced_cells,
        n_cut_ends=n_cut_ends,
    )
