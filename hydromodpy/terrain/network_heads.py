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
from hydromodpy.options import Numbers, dev
from hydromodpy.terrain.routing import DownslopeMetric, accumulate_on_downhill_graph
from hydromodpy.terrain.streams import line_parts
from hydromodpy.units import Length


# %% options
class MapLineNumbers(Numbers):
    """[calibration.targets.<name>.map_lines] how the free ends are read on the mapped lines."""

    junction_decimals: int = dev(
        2,
        ge=0,
        le=9,
        unit="-",
        description="Line ends whose coordinates agree to this number of decimals of a metre are "
        "one junction. 2 joins ends 1 cm apart. A smaller value joins ends farther apart.",
    )
    cut_tolerance: Length = dev(
        0.01,
        ge=0.0,
        description="A free end this close to the catchment outline was made by clipping the map "
        "and is no stream head.",
    )
    sample_step: Length = dev(
        10.0,
        gt=0.0,
        description="Spacing of the points taken along the mapped lines, which measure the share "
        "of the traced network that runs near the map.",
    )


# Mean length of one degree of latitude on the WGS84 ellipsoid (110 574 m at the equator to
# 111 694 m at the poles); the 1 cm cut tolerance only needs this order of magnitude when
# the cut CRS is geographic.
METRES_PER_DEGREE_LATITUDE = 111_320.0


def _xy_points(values: np.ndarray, name: str) -> np.ndarray:
    """Validate and return an ``(n, 2)`` float array of planar coordinates in metres.

    Parameters
    ----------
    values : np.ndarray
        Points (x, y) in m, (n, 2), or an empty array.
    name : str
        Name of the array in the refusal.

    Returns
    -------
    np.ndarray
        Float array (n, 2), (0, 2) when empty.

    Raises
    ------
    TerrainError
        When the array is not (n, 2).
    """
    array = np.asarray(values, dtype=float)
    if array.size == 0:
        return np.empty((0, 2), dtype=float)
    if array.ndim != 2 or array.shape[1] != 2:
        raise TerrainError(
            f"{name} has shape {array.shape}, expected (n, 2); pass planar (x, y) rows",
            code="E1003",
        )
    return array


# %% heads and traces
@dataclass(frozen=True, slots=True)
class HeadCandidates:
    """Free ends of a mapped stream network in the mesh CRS, paired with their reach ends.

    Parameters
    ----------
    head_xy : np.ndarray
        Candidate free ends, (n, 2), in m in the mesh CRS.
    reach_end_xy : np.ndarray
        Other end of the merged reach of each free end, (n, 2), in m, row for row.
    map_points_xy : np.ndarray
        Points sampled along the mapped lines, (m, 2), in m, used to measure how near the trace runs
        to the map.
    forced_cells : np.ndarray | None, optional
        Indices of model cells traced directly as heads, such as dam feet, None for none.
    n_cut_ends : int, optional
        Number of free ends dropped because they lie on the cut outline.
    n_untraced : int, optional
        Number of reaches no kept free end draws, because the only one lies on the cut outline.
    """

    head_xy: np.ndarray
    reach_end_xy: np.ndarray
    map_points_xy: np.ndarray
    forced_cells: np.ndarray | None = None
    n_cut_ends: int = 0
    n_untraced: int = 0

    def __post_init__(self) -> None:
        """Check the point arrays and sort the forced cells without duplicates.

        Raises
        ------
        TerrainError
            When an array has the wrong shape or heads and reach ends do not match row for row.
        """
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
    """Landing rule for channel heads: search radius (m) and minimum drained area (m2).

    Parameters
    ----------
    snap_radius_m : float
        Search radius around a channel head, in m.
    min_drained_area_m2 : float
        Smallest drained area of the cell a head lands on, in m2.
    """

    snap_radius_m: float
    min_drained_area_m2: float

    def __post_init__(self) -> None:
        """Refuse a radius or an area that is negative or not finite.

        Raises
        ------
        TerrainError
            When a value is negative or not finite.
        """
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

    Parameters
    ----------
    traced : np.ndarray
        Drawn map, boolean (n_cells,).
    head_xy : np.ndarray
        Kept upstream heads, (n, 2), in m.
    head_cell : np.ndarray
        Cell index where each head lands, -1 when the head is lost.
    snap_distance_m : np.ndarray
        Planar distance from each head to its cell, in m, NaN when lost.
    forced_cell : np.ndarray
        Active forced cells traced as heads.
    n_candidates : int
        Number of free ends examined.
    near_map_share : float
        Fraction of traced cells within `settings.snap_radius_m` of the map points, NaN without map
        points.
    settings : HeadsSettings
        Landing rule used for the trace.
    n_cut_ends : int, optional
        Number of free ends dropped on the cut outline.
    n_untraced : int, optional
        Number of reaches that no head draws, from `HeadCandidates.n_untraced`.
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
    n_untraced: int = 0

    @property
    def n_lost(self) -> int:
        """Number of kept heads that found no eligible landing cell within the snap radius."""
        return int(np.count_nonzero(self.head_cell < 0))


# %% tracing from the heads
def _window_max_drained_area(
    tree, drained_m2: np.ndarray, points_xy: np.ndarray, radius_m: float
) -> np.ndarray:
    """Largest drained area (m2) within `radius_m` of each point, falling back to nearest cell.

    A mapped confluence often lies beside the model talweg, so reading the maximum drained area
    in the snap window avoids picking a neighbouring hillslope cell.

    Parameters
    ----------
    tree : scipy.spatial.cKDTree
        Search tree of the centres of the usable cells. Set in
        `terrain.network_heads.trace_from_heads`.
    drained_m2 : np.ndarray
        Drained area of each cell of the tree, in m2. From
        `terrain.routing.accumulate_on_downhill_graph`.
    points_xy : np.ndarray
        Query points, (n, 2), in m. From `HeadCandidates.head_xy` or `HeadCandidates.reach_end_xy`.
    radius_m : float
        Radius of the search window, in m. From `HeadsSettings.snap_radius_m`.

    Returns
    -------
    np.ndarray
        Largest drained area of each point, in m2.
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
    """Snap each head to the nearest eligible cell within `radius_bound_m` (-1 and NaN if lost).

    Parameters
    ----------
    centres_xy : np.ndarray
        Cell centres, (n_cells, 2), in m. From `DownslopeMetric.centroids`.
    landing_cells : np.ndarray
        Indices of the cells a head may land on. Set in `terrain.network_heads.trace_from_heads`.
    head_xy : np.ndarray
        Channel heads, (n, 2), in m. From `HeadCandidates.head_xy`.
    radius_bound_m : float
        Exclusive upper bound of the snap distance, in m. Set in
        `terrain.network_heads.trace_from_heads`.

    Returns
    -------
    head_cell : np.ndarray
        Cell index of each head, -1 when lost.
    snap_distance : np.ndarray
        Distance from each head to its cell, in m, NaN when lost.
    """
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
    """Follow single-flow receivers from every start cell until the graph ends or merges.

    Parameters
    ----------
    downstream : np.ndarray
        Receiver of each cell, -1 where the descent ends. From `DownslopeMetric.graph`.
    starts : list[int]
        Indices of the cells the walks start from. Set in `terrain.network_heads.trace_from_heads`.

    Returns
    -------
    np.ndarray
        Boolean mask (n_cells,) of the cells on the walks.
    """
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

    Parameters
    ----------
    metric : DownslopeMetric
        Receiver graph of the mesh, with the cell centres in m. From
        `terrain.network._conditioned_receiver_graph`.
    candidates : HeadCandidates
        Free ends and map points, from `terrain.network_heads.network_head_candidates`.
    cell_area_m2 : np.ndarray
        Area of each cell, in m2. Set in `terrain.network.build_network_geometry`.
    settings : HeadsSettings
        Snap radius and smallest drained area of a head. Set in
        `terrain.network.build_network_geometry`.

    Returns
    -------
    HeadTrace
        Traced network with its heads and diagnostics.

    Raises
    ------
    TerrainError
        When the areas do not match the graph or no head can draw a stream.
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
        """Build the refusal of a heads rule that draws no stream.

        Parameters
        ----------
        reason : str
            Why no stream is drawn.

        Returns
        -------
        TerrainError
            Error to raise.
        """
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
        n_untraced=candidates.n_untraced,
    )


def head_indices(trace: HeadTrace) -> dict[str, float]:
    """Diagnostic indices published for a heads-rule trace.

    Parameters
    ----------
    trace : HeadTrace
        Traced network, from `terrain.network_heads.trace_from_heads`.

    Returns
    -------
    dict[str, float]
        Head counts, 90th percentile of the snap distance in m and share of the trace near the map.
    """
    landed = trace.snap_distance_m[np.isfinite(trace.snap_distance_m)]
    return {
        "n_heads": float(trace.head_cell.size),
        "n_heads_lost": float(trace.n_lost),
        "n_cut_ends": float(trace.n_cut_ends),
        "n_forced_heads": float(trace.forced_cell.size),
        "head_snap_p90_m": float(np.percentile(landed, 90.0)) if landed.size else float("nan"),
        "heads_trace_near_map_share": float(trace.near_map_share),
    }


# %% the heads of a mapped network
def _reproject_geometries(geometries: Sequence, source_crs, target_crs) -> list:
    """Reproject non-empty geometries from `source_crs` to `target_crs`.

    Parameters
    ----------
    geometries : Sequence
        Shapely geometries in `source_crs`, None and empty ones allowed. Set in
        `runs.network.prepare_network`.
    source_crs : str or pyproj.CRS
        CRS of the geometries. Set in `runs.network.prepare_network`.
    target_crs : str or pyproj.CRS
        CRS of the result. From `NetworkGround.grid`.

    Returns
    -------
    list
        Non-empty geometries in the target CRS.
    """
    from pyproj import CRS, Transformer
    from shapely.ops import transform

    def require_crs(label, name: str):
        """Read a CRS label and refuse a missing one.

        Parameters
        ----------
        label : str or pyproj.CRS
            CRS to read, None or blank when missing. From `NetworkGround.grid` or set in
            `runs.network.prepare_network`.
        name : str
            Name of the CRS in the refusal.

        Returns
        -------
        pyproj.CRS
            The parsed CRS.

        Raises
        ------
        TerrainError
            When the CRS is missing.
        """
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
    """Distance from mesh-CRS points to `outline.boundary`, evaluated in `cut_crs`.

    Parameters
    ----------
    points_xy : np.ndarray
        Points (n, 2) in the mesh CRS. Set in `terrain.network_heads.network_head_candidates`.
    outline : shapely geometry
        Polygon whose boundary is measured, in `cut_crs`. Set in `runs.network.prepare_network`.
    mesh_crs : str or pyproj.CRS
        CRS of the points. From `NetworkGround.grid`.
    cut_crs : str or pyproj.CRS
        CRS of the outline, in which the distance is evaluated. Set in
        `terrain.network_heads.network_head_candidates`.

    Returns
    -------
    np.ndarray
        Distance of each point to the boundary, in the unit of `cut_crs`.
    """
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


def _cut_tolerance(cut_crs, tolerance_m: float) -> float:
    """Convert a tolerance in m into the units of `cut_crs`.

    Parameters
    ----------
    cut_crs : str or pyproj.CRS
        CRS the tolerance is expressed in. Set in `terrain.network_heads.network_head_candidates`.
    tolerance_m : float
        Tolerance, in m. From `MapLineNumbers.cut_tolerance`.

    Returns
    -------
    float
        Tolerance in the unit of `cut_crs`, degrees for a geographic CRS.
    """
    from pyproj import CRS

    cut = CRS.from_user_input(cut_crs)
    if cut.is_geographic:
        return tolerance_m / METRES_PER_DEGREE_LATITUDE
    return tolerance_m / float(cut.axis_info[0].unit_conversion_factor)


def _untraced_reaches(
    ends: np.ndarray,
    others: np.ndarray,
    kept: np.ndarray,
    map_lines: MapLineNumbers,
    outlet_xy: tuple[float, float] | None,
) -> int:
    """The number of reaches whose only free ends are on the cut outline, but for the outlet.

    The stream comes from outside the catchment, so no head draws the reach. The cut end nearest to
    the outlet is where the catchment ends, and the heads above draw its reach.

    Parameters
    ----------
    ends : np.ndarray
        Free ends (x, y) of the map. Set in `terrain.network_heads.network_head_candidates`.
    others : np.ndarray
        Other end of the reach of each free end. Set in
        `terrain.network_heads.network_head_candidates`.
    kept : np.ndarray
        True on the free ends off the outline. Set in
        `terrain.network_heads.network_head_candidates`.
    map_lines : MapLineNumbers
        Rounding under which two points are one.
    outlet_xy : tuple[float, float] | None
        Outlet (x, y) of the catchment, None when unknown.

    Returns
    -------
    int
        Number of these reaches.
    """
    cut = np.flatnonzero(~kept)
    if cut.size and outlet_xy is not None:
        cut = np.delete(cut, np.argmin(np.hypot(*(ends[cut] - np.asarray(outlet_xy)).T)))

    def key(point: np.ndarray) -> tuple:
        """Round a point.

        Parameters
        ----------
        point : np.ndarray
            Point (x, y).

        Returns
        -------
        tuple
            Rounded coordinates.
        """
        return tuple(np.round(point, map_lines.junction_decimals))

    drawn = {key(point) for point in ends[kept]}
    return len(
        {frozenset((key(ends[i]), key(others[i]))) for i in cut if key(others[i]) not in drawn}
    )


def network_head_candidates(
    lines: Sequence,
    *,
    mesh_crs,
    geometry_crs,
    map_lines: MapLineNumbers = MapLineNumbers(),
    cut_outline=None,
    cut_crs=None,
    forced_cells: np.ndarray | None = None,
    outlet_xy: tuple[float, float] | None = None,
) -> HeadCandidates:
    """Extract free ends and reach ends from mapped stream lines in the mesh CRS.

    Lines are reprojected to `mesh_crs`, noded at every intersection (including T-junctions
    without a shared vertex) and merged between junctions and free ends. A free end is an
    endpoint met once; closed rings have none, and a reach meeting a ring ends at a junction.
    `cut_outline` (in `cut_crs`) discards free ends created by clipping the map to the
    catchment and counts them in `n_cut_ends`. `map_lines` holds the tolerances of this reading.

    Parameters
    ----------
    lines : Sequence
        Mapped stream lines in `geometry_crs`. Set in `runs.network.prepare_network`.
    mesh_crs : str or pyproj.CRS
        CRS of the mesh, in which the ends are returned. From `NetworkGround.grid`.
    geometry_crs : str or pyproj.CRS
        CRS of the lines. Set in `runs.network.prepare_network`.
    map_lines : MapLineNumbers, optional
        Tolerances that read the free ends, from `[calibration.targets.<name>.map_lines]`.
    cut_outline : shapely geometry, optional
        Catchment polygon that clipped the map, in `cut_crs`, None to keep every free end. Set in
        `runs.network.prepare_network`.
    cut_crs : str or pyproj.CRS, optional
        CRS of `cut_outline`, the mesh CRS when None. From `NetworkGround.grid`.
    forced_cells : np.ndarray | None, optional
        Indices of model cells to trace as heads, None for none. From `NetworkGround.dam_foot`.
    outlet_xy : tuple[float, float] | None, optional
        Outlet (x, y) of the catchment in `mesh_crs`, None when unknown. Set in
        `runs.network.prepare_network`.

    Returns
    -------
    HeadCandidates
        Free ends, their reach ends and the map points.
    """
    import shapely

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
        tuple(np.round(point, map_lines.junction_decimals))
        for point in [*(point for pair in ends for point in pair), *ring_points]
    )
    head_xy: list[np.ndarray] = []
    reach_end_xy: list[np.ndarray] = []
    for first, last in ends:
        for point, other in ((first, last), (last, first)):
            if counts[tuple(np.round(point, map_lines.junction_decimals))] == 1:
                head_xy.append(point)
                reach_end_xy.append(other)

    heads = np.asarray(head_xy, dtype=float).reshape(-1, 2)
    reach_ends = np.asarray(reach_end_xy, dtype=float).reshape(-1, 2)
    n_cut_ends = n_untraced = 0
    if cut_outline is not None and heads.shape[0]:
        outline_crs = mesh_crs if cut_crs is None else cut_crs
        gap = _distance_to_outline(heads, cut_outline, mesh_crs, outline_crs)
        kept = gap > _cut_tolerance(outline_crs, map_lines.cut_tolerance)
        n_cut_ends = int(np.count_nonzero(~kept))
        n_untraced = _untraced_reaches(heads, reach_ends, kept, map_lines, outlet_xy)
        heads, reach_ends = heads[kept], reach_ends[kept]

    samples: list[np.ndarray] = []
    for line in merged:
        steps = np.append(np.arange(0.0, line.length, map_lines.sample_step), line.length)
        samples.append(shapely.get_coordinates(shapely.line_interpolate_point(line, steps)))

    return HeadCandidates(
        head_xy=heads,
        reach_end_xy=reach_ends,
        map_points_xy=np.concatenate(samples).reshape(-1, 2),
        forced_cells=forced_cells,
        n_cut_ends=n_cut_ends,
        n_untraced=n_untraced,
    )
