"""Downslope-distance stream network criterion on mesh arrays (Abherve et al., 2023).

A groundwater model produces seepage sources rather than a connected river network. A cell
releases water when its upward flux exceeds a specific seepage threshold,

    tau_s(n) = ratio * R_mean * a_n,

where `R_mean` is mean basin recharge (m/s) and `a_n` is cell area (m2). The simulated stream
network S is the downslope closure of those sources along the flooded model top. It is
compared to a mapped network O through two mean descent lengths over the active catchment
excluding open water bodies:

    D_so      mean downslope distance from S to O U E U {outlet}, in m
    D_os      mean downslope distance from O to S, in m
    J_signed  = D_so - D_os,   J = |J_signed|
    D_optim   = (D_so + D_os) / 2,   r_optim = D_optim / h_obs

Unreachable cells take the saturation length L_cap, the longest descent to the outlet in the
catchment. Validity follows Eq. 4 of Abherve et al. (2023): D_optim <= 2 max(h_obs, sigma_o).

Assumptions and units: single-flow-direction descent on the priority-flooded model top, map
independent of the DEM, fluxes in m3/s (positive from aquifer to surface), areas in m2,
lengths in m. The file reads in calculation order: (1) simulated network, (2) static geometry,
(3) supports and signed-gap cost.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import numpy as np

from hydromodpy.errors import TerrainError
from hydromodpy.terrain.descent import active_surface_mask, fill_depressions_on_graph
from hydromodpy.terrain.network_heads import (
    HeadCandidates,
    HeadsSettings,
    HeadTrace,
    trace_from_heads,
)
from hydromodpy.terrain.routing import (
    DescentNumbers,
    DownslopeMetric,
    accumulate_on_downhill_graph,
    build_downslope_metric,
    cell_adjacency_from_face_connectivity,
    domain_edge_cells,
    downslope_distance_to_mask,
    longest_descent_length,
    mean_downslope_distance,
    resolve_diagonal_neighbors,
    resolve_outlet,
    shared_node_adjacency,
)

# %% constants
# Abherve et al. (2023), Eq. 4: two cell spacings, one budgeting map positional error.
VALIDITY_CELL_FACTOR = 2.0
# Codes a trial publishes in the stored float field `validity_length_provenance`; the
# calibration search record reads that field back and maps the code to its name to label the
# Eq. 4 verdict of the returned trial. 0 "auto": V = 2 * h_obs from the map spacing. 2
# "declared_accuracy": the map's declared positional accuracy exceeded h_obs and set V.
# 3 "user": a declared validity length. 1 stays unused so codes already stored in trial
# records keep their meaning.
VALIDITY_PROVENANCE_CODE: dict[str, float] = {"auto": 0.0, "declared_accuracy": 2.0, "user": 3.0}

Weighting = Literal["cell", "area"]


# 1. The simulated network.


# %% the simulated network
@dataclass(frozen=True, slots=True)
class SimulatedNetwork:
    """Seepage sources and the stream network they generate by downslope closure.

    `seepage` holds cells releasing strictly more than `threshold_m3_s` (m3/s); `network` is
    its downslope closure on the receiver graph.

    Parameters
    ----------
    seepage : np.ndarray
        Boolean mask of the cells that release more than the threshold.
    network : np.ndarray
        Downslope closure of `seepage` on the receiver graph.
    threshold_m3_s : np.ndarray
        Release threshold of each cell, in m3/s.
    """

    seepage: np.ndarray
    network: np.ndarray
    threshold_m3_s: np.ndarray

    @property
    def n_seepage(self) -> int:
        """Number of active cells releasing above threshold."""
        return int(self.seepage.sum())

    @property
    def n_network(self) -> int:
        """Number of active cells in the closed simulated stream network."""
        return int(self.network.sum())

    @property
    def continuity(self) -> float:
        """Fraction of network cells that seep directly (`n_seepage / n_network`, NaN if empty)."""
        n_network = self.n_network
        return float(self.n_seepage / n_network) if n_network else float("nan")


def specific_seepage_threshold(
    cell_area_m2: np.ndarray, mean_recharge_m_s: float, *, ratio: float
) -> np.ndarray:
    """Per-cell release threshold ``tau_s = ratio * mean_recharge_m_s * cell_area_m2``, in m3/s.

    Scaling by cell area keeps the physical threshold invariant under mesh refinement.
    ``ratio = 0`` gives the purely geometric criterion (any positive release seeds a stream).

    Parameters
    ----------
    cell_area_m2 : np.ndarray
        Area of each cell, in m2. From `PreparedNetwork.geometry` or set in
        `terrain.network.build_network_geometry`.
    mean_recharge_m_s : float
        Mean basin recharge, in m/s.
    ratio : float
        Share of the recharge of a cell that its release must exceed, 0 for any positive release.

    Returns
    -------
    np.ndarray
        Threshold of each cell, in m3/s.

    Raises
    ------
    TerrainError
        When `ratio` is negative or the recharge is negative or not finite.
    """
    area = np.asarray(cell_area_m2, dtype=float).reshape(-1)
    if float(ratio) < 0.0:
        raise TerrainError(
            f"threshold ratio is {ratio}, must be non-negative; give ratio >= 0", code="E1003"
        )
    recharge = float(mean_recharge_m_s)
    if not np.isfinite(recharge) or recharge < 0.0:
        raise TerrainError(
            f"mean_recharge_m_s is {recharge}, must be finite and non-negative; check forcing",
            code="E1003",
        )
    return float(ratio) * recharge * area


def downstream_closure(metric: DownslopeMetric, mask: np.ndarray) -> np.ndarray:
    """Active cells reached downslope from `mask` along `metric.graph`, `mask` included.

    Computed by one unit-weight accumulation on the receiver graph; inactive cells return NaN
    from accumulation and stay False.

    Parameters
    ----------
    metric : DownslopeMetric
        Downslope metric with the receiver graph.
    mask : np.ndarray
        Boolean mask of the source cells. Set in `terrain.network.build_network_geometry` or
        `terrain.network.build_simulated_network`.

    Returns
    -------
    np.ndarray
        Boolean mask of the active cells reached downslope, sources included.

    Raises
    ------
    TerrainError
        When the mask does not have one value per cell.
    """
    active = metric.graph.active
    seed = np.asarray(mask, dtype=bool).reshape(-1)
    if seed.size != active.size:
        raise TerrainError(
            f"mask has {seed.size} cells, expected {active.size} to match the graph", code="E1003"
        )
    accumulated = accumulate_on_downhill_graph(metric.graph, seed.astype(float))
    closed = np.zeros(seed.size, dtype=bool)
    finite = np.isfinite(accumulated)
    closed[finite] = accumulated[finite] > 0.0
    return closed & active


def build_simulated_network(
    release_flux: np.ndarray, *, threshold_m3_s: np.ndarray, metric: DownslopeMetric
) -> SimulatedNetwork:
    """Build seepage and closed stream masks from per-cell release flux (m3/s).

    `release_flux` has shape `(n_cells,)` or `(n_times, n_cells)`. For a stack, only the last
    row is read because a steady comparison evaluates a single state. The inequality
    `release_flux > threshold_m3_s` is strict.

    Parameters
    ----------
    release_flux : np.ndarray
        Release of each cell in m3/s, positive from aquifer to surface, (cells,) or (times, cells),
        of which the last row is read. From `figures.networks._read_release` or set in
        `runs.network.score_release`.
    threshold_m3_s : np.ndarray
        Release threshold of each cell in m3/s, from `terrain.network.specific_seepage_threshold`.
    metric : DownslopeMetric
        Downslope metric with the receiver graph.

    Returns
    -------
    SimulatedNetwork
        Seepage cells and their closed stream network.

    Raises
    ------
    TerrainError
        When the shape of the flux or of the threshold does not fit the mesh.
    """
    flux = np.asarray(release_flux, dtype=float)
    if flux.ndim == 2:
        flux = flux[-1, :]
    elif flux.ndim != 1:
        raise TerrainError(
            f"release_flux has shape {flux.shape}, expected (n_cells,) or 2-D stack", code="E1003"
        )
    threshold = np.asarray(threshold_m3_s, dtype=float).reshape(-1)
    active = metric.graph.active
    if flux.size != active.size:
        raise TerrainError(
            f"release_flux has {flux.size} cells, expected {active.size} for the mesh",
            code="E1003",
        )
    if threshold.size != active.size:
        raise TerrainError(
            f"threshold has {threshold.size} cells, expected {active.size}", code="E1003"
        )
    seepage = np.isfinite(flux) & (flux > threshold) & active
    return SimulatedNetwork(
        seepage=seepage, network=downstream_closure(metric, seepage), threshold_m3_s=threshold
    )


# 2. The static geometry of a comparison.


# %% the validity length
@dataclass(frozen=True, slots=True)
class ValidityLength:
    """Upper bound `V` on `D_optim` (m) from Eq. 4 of Abherve et al. (2023) and its provenance.

    Parameters
    ----------
    length_m : float
        Upper bound on `D_optim`, in m.
    provenance : Literal['auto', 'declared_accuracy', 'user']
        Way the bound was set.
    """

    length_m: float
    provenance: Literal["auto", "declared_accuracy", "user"]

    @property
    def code(self) -> float:
        """Numeric provenance code for scalar trial records."""
        return VALIDITY_PROVENANCE_CODE[self.provenance]


def resolve_validity_length(
    *, h_obs_m: float, accuracy_m: float | None = None, declared_m: float | None = None
) -> ValidityLength:
    """Compute the validity length ``V = 2 * max(h_obs_m, accuracy_m)`` in m, or ``declared_m``.

    Parameters
    ----------
    h_obs_m : float
        Characteristic cell size along the mapped network, in m. From `NetworkGeometry.h_obs_m`.
    accuracy_m : float | None, optional
        Declared positional accuracy of the map in m, None when not declared. From
        `NetworkGeometry.observed_position_accuracy_m`.
    declared_m : float | None, optional
        Validity length declared by the user in m, None to compute it. From
        `PreparedNetwork.options` or set in `runs.network.prepare_network`.

    Returns
    -------
    ValidityLength
        Validity length and its provenance.
    """
    if declared_m is not None:
        return ValidityLength(float(declared_m), "user")
    h_obs = float(h_obs_m)
    if accuracy_m is not None and float(accuracy_m) > h_obs:
        return ValidityLength(VALIDITY_CELL_FACTOR * float(accuracy_m), "declared_accuracy")
    return ValidityLength(VALIDITY_CELL_FACTOR * h_obs, "auto")


@dataclass(frozen=True, slots=True)
class NetworkGeometry:
    """Trial-invariant quantities of the downslope-distance criterion on one mesh.

    `catchment` is the scored support draining to `outlet` on `metric.graph`. `catchment_mismatch`
    and `basin_mismatch` are area-weighted symmetric differences against the delineated outline and
    basin polygon (dimensionless, NaN without a reference). `distance_to_observed` seals the outlet
    into the target (m). `distance_to_observed_raw` leaves it unsealed (m). `h_obs_m` is the median
    neighbour spacing along the mapped network (m), and `heads` carries the `HeadTrace` when the map
    was drawn by the heads rule.

    Parameters
    ----------
    metric : DownslopeMetric
        Downslope metric of the filled top.
    observed : np.ndarray
        Boolean mask of the mapped network on the cells.
    outlet : int
        Index of the outlet cell.
    catchment : np.ndarray
        Boolean mask of the scored support that drains to the outlet.
    catchment_mismatch : float
        Area of the difference from the delineated outline over its area.
    distance_to_observed : np.ndarray
        Downslope distance of each cell to the mapped network, open water and outlet, in m.
    distance_to_observed_raw : np.ndarray
        Same distance without the outlet as target, in m.
    cell_area_m2 : np.ndarray
        Area of each cell, in m2.
    threshold_m3_s : np.ndarray
        Release threshold of each cell, in m3/s.
    mean_recharge_m_s : float
        Mean basin recharge, in m/s.
    saturation_cap_m : float
        Longest descent to the outlet in the catchment, in m.
    excluded : np.ndarray | None
        Boolean mask of the open water cells, None without one.
    alpha_obs_closure : float
        Number of mapped cells over the number of cells of their downslope closure.
    alpha_obs_closure_catchment : float
        Same ratio inside the catchment.
    frac_obs_outside_catchment : float
        Share of the mapped cells outside the catchment.
    frac_reachable_obs_raw : float
        Share of the catchment cells whose descent meets the mapped network.
    h_obs_m : float
        Median neighbour spacing along the mapped network, in m.
    observed_position_accuracy_m : float | None, optional
        Declared positional accuracy of the map in m, None when not declared.
    heads : HeadTrace | None, optional
        Trace of the heads rule, None when the map was given as cells.
    basin_mismatch : float
        Area of the difference from the basin polygon over its area.
    """

    metric: DownslopeMetric
    observed: np.ndarray
    outlet: int
    catchment: np.ndarray
    catchment_mismatch: float
    distance_to_observed: np.ndarray
    distance_to_observed_raw: np.ndarray
    cell_area_m2: np.ndarray
    threshold_m3_s: np.ndarray
    mean_recharge_m_s: float
    saturation_cap_m: float
    excluded: np.ndarray | None
    alpha_obs_closure: float
    alpha_obs_closure_catchment: float
    frac_obs_outside_catchment: float
    frac_reachable_obs_raw: float
    h_obs_m: float = float("nan")
    observed_position_accuracy_m: float | None = None
    heads: HeadTrace | None = None
    basin_mismatch: float = float("nan")


def geometry_validity_length(
    geometry: NetworkGeometry, declared_m: float | None = None
) -> ValidityLength:
    """Return the validity length (m) for `geometry`, overriding with `declared_m` if set.

    Parameters
    ----------
    geometry : NetworkGeometry
        Comparison geometry, from `terrain.network.build_network_geometry`.
    declared_m : float | None, optional
        Validity length in m that replaces the computed one, None to keep it. From
        `PreparedNetwork.options` or set in `runs.network.prepare_network`.

    Returns
    -------
    ValidityLength
        Validity length and its provenance.
    """
    return resolve_validity_length(
        h_obs_m=geometry.h_obs_m,
        accuracy_m=geometry.observed_position_accuracy_m,
        declared_m=declared_m,
    )


def neighbour_spacing_m(
    cell_centroids: np.ndarray,
    face_node_connectivity: np.ndarray,
    *,
    touching: np.ndarray | None = None,
) -> float:
    """Median Euclidean distance (m) between centres of cells sharing a face.

    When `touching` is given, keep pairs where at least one cell is in `touching`, because
    consecutive cells along a diagonal stream often share only a corner.

    Parameters
    ----------
    cell_centroids : np.ndarray
        Centre (x, y) of each cell in m, from `Grid.centres`.
    face_node_connectivity : np.ndarray
        Node indices of each cell, padded.
    touching : np.ndarray | None, optional
        Boolean mask that keeps the pairs with at least one of its cells, None for all pairs. Set in
        `terrain.network.observed_cell_size_m`.

    Returns
    -------
    float
        Median distance in m.

    Raises
    ------
    TerrainError
        When the mesh has no pair or no finite spacing to measure.
    """
    centres = np.asarray(cell_centroids, dtype=float)
    adjacency = cell_adjacency_from_face_connectivity(
        face_node_connectivity, n_cells=centres.shape[0]
    )
    pairs = np.asarray(
        [(i, j) for i, neighbours in enumerate(adjacency) for j in neighbours if i < j],
        dtype=np.int64,
    ).reshape(-1, 2)
    if touching is not None:
        near = np.asarray(touching, dtype=bool).reshape(-1)
        pairs = pairs[near[pairs[:, 0]] | near[pairs[:, 1]]]
    if pairs.size == 0:
        raise TerrainError(
            "mesh has no adjacent cell pair to measure spacing; check connectivity", code="E1002"
        )
    delta = centres[pairs[:, 0]] - centres[pairs[:, 1]]
    distances = np.hypot(delta[:, 0], delta[:, 1])
    distances = distances[np.isfinite(distances)]
    if distances.size == 0:
        raise TerrainError("mesh has no finite centre spacing; check cell centroids", code="E1002")
    return float(np.median(distances))


def observed_cell_size_m(
    cell_centroids: np.ndarray,
    face_node_connectivity: np.ndarray,
    *,
    observed: np.ndarray,
    catchment: np.ndarray,
) -> float:
    """Characteristic cell size `h_obs` (m) along the mapped network inside the catchment.

    Evaluated on mapped cells so locally refined stream meshes use their stream-zone spacing;
    falls back to the catchment when no mapped cell falls inside it.

    Parameters
    ----------
    cell_centroids : np.ndarray
        Centre (x, y) of each cell in m, from `Grid.centres`.
    face_node_connectivity : np.ndarray
        Node indices of each cell, padded.
    observed : np.ndarray
        Boolean mask of the mapped cells. Set in `terrain.network.build_network_geometry`.
    catchment : np.ndarray
        Boolean mask of the catchment cells. From `terrain.network._outlet_and_catchment`.

    Returns
    -------
    float
        Median neighbour spacing in m.
    """
    mapped = np.asarray(observed, dtype=bool).reshape(-1) & np.asarray(
        catchment, dtype=bool
    ).reshape(-1)
    touching = mapped if mapped.any() else np.asarray(catchment, dtype=bool).reshape(-1)
    return neighbour_spacing_m(cell_centroids, face_node_connectivity, touching=touching)


def catchment_mismatch(
    reference: np.ndarray | None, catchment: np.ndarray, areas_m2: np.ndarray
) -> float:
    """Area ratio ``area(reference XOR catchment) / area(reference)``, NaN without a reference.

    Parameters
    ----------
    reference : np.ndarray | None
        Boolean mask of the reference cells, None without one. From
        `terrain.network._outlet_and_catchment` or set in `terrain.network.build_network_geometry`.
    catchment : np.ndarray
        Boolean mask of the scored cells. From `terrain.network._outlet_and_catchment`.
    areas_m2 : np.ndarray
        Area of each cell, in m2. Set in `terrain.network.build_network_geometry`.

    Returns
    -------
    float
        Area of the difference over the reference area, NaN without a reference.
    """
    if reference is None:
        return float("nan")
    weights = np.where(np.isfinite(areas_m2), areas_m2, 0.0)
    reference_area = float(weights[reference].sum())
    if reference_area <= 0.0:
        return float("nan")
    return float(weights[reference ^ catchment].sum()) / reference_area


# %% the geometry of the criterion
def _on_active(cells: np.ndarray, active: np.ndarray) -> np.ndarray:
    """Restrict a boolean cell mask to active cells of the routing graph.

    Parameters
    ----------
    cells : np.ndarray
        Boolean mask over the cells.
    active : np.ndarray
        Boolean mask of the routing graph. From `DownhillGraph.active` or
        `terrain.network._conditioned_receiver_graph`.

    Returns
    -------
    np.ndarray
        One-dimensional mask of the active cells in `cells`.
    """
    return np.asarray(cells, dtype=bool).reshape(-1) & active


def _require_mapped_cells(mask: np.ndarray) -> None:
    """Refuse an empty mapped network on active cells.

    Parameters
    ----------
    mask : np.ndarray
        Boolean mask of the mapped cells on the graph. Set in
        `terrain.network.build_network_geometry`.

    Raises
    ------
    TerrainError
        When the mask is empty.
    """
    if not np.any(mask):
        raise TerrainError(
            "mapped network lands on no active cell; check its geometry and mesh CRS",
            code="E1002",
        )


def _conditioned_receiver_graph(
    surface: np.ndarray,
    face_node_connectivity: np.ndarray,
    cell_centroids: np.ndarray,
    inactive_mask: np.ndarray | None,
    diagonal_neighbors: bool,
    fill_rise: float,
) -> tuple[DownslopeMetric, list[set[int]]]:
    """Priority-flood the model top from the active domain rim and build its receiver metric.

    Seeding the whole border lets buffer valleys drain out instead of filling up to a divide.

    Parameters
    ----------
    surface : np.ndarray
        Elevation of the model top of each cell. Set in `terrain.network.build_network_geometry`.
    face_node_connectivity : np.ndarray
        Node indices of each cell, padded.
    cell_centroids : np.ndarray
        Centre (x, y) of each cell, in m.
    inactive_mask : np.ndarray | None
        Boolean mask of the inactive cells, None to read them from the surface.
    diagonal_neighbors : bool
        Ask for neighbours that share a node, not only a face.
    fill_rise : float
        Rise added per step on a filled depression, from `DescentNumbers.fill_rise`.

    Returns
    -------
    metric : DownslopeMetric
        Downslope metric of the filled top.
    adjacency : list[set[int]]
        Neighbour set of each cell.

    Raises
    ------
    TerrainError
        When the mesh has no active boundary cell.
    """
    diagonal_neighbors = resolve_diagonal_neighbors(
        face_node_connectivity, n_cells=surface.size, requested=bool(diagonal_neighbors)
    )
    inactive = (
        ~active_surface_mask(surface)
        if inactive_mask is None
        else np.asarray(inactive_mask, dtype=bool).reshape(-1)
    )
    # Use identical adjacency for depression filling and receiver lookup so filled cells never
    # spill across a link absent from the receiver graph.
    adjacency = (
        shared_node_adjacency(face_node_connectivity, n_cells=surface.size)
        if diagonal_neighbors
        else cell_adjacency_from_face_connectivity(face_node_connectivity, n_cells=surface.size)
    )
    edges = domain_edge_cells(face_node_connectivity, ~inactive & np.isfinite(surface))
    if not np.any(edges):
        raise TerrainError(
            "mesh has no active boundary cell to condition the top surface", code="E1002"
        )
    fill_report = fill_depressions_on_graph(
        np.where(inactive, np.nan, surface), adjacency, edges, epsilon=fill_rise
    )
    metric = build_downslope_metric(
        fill_report.surface,
        face_node_connectivity,
        centroids=cell_centroids,
        inactive_mask=inactive,
        diagonal_neighbors=diagonal_neighbors,
        adjacency=adjacency,
    )
    return metric, adjacency


def _outlet_and_catchment(
    metric: DownslopeMetric,
    delineated_catchment: np.ndarray | None,
    delineated_outlet_xy: tuple[float, float] | None,
    adjacency: list[set[int]],
    areas_m2: np.ndarray,
    snap_rings: int,
) -> tuple[np.ndarray | None, int, np.ndarray, np.ndarray]:
    """Resolve the outlet cell and the catchment mask draining into it on `metric.graph`.

    Parameters
    ----------
    metric : DownslopeMetric
        Downslope metric of the filled top. From `terrain.network._conditioned_receiver_graph`.
    delineated_catchment : np.ndarray | None
        Boolean mask of the delineated catchment, None without one.
    delineated_outlet_xy : tuple[float, float] | None
        Point (x, y) of the delineated outlet, None without one.
    adjacency : list[set[int]]
        Neighbour set of each cell. From `terrain.network._conditioned_receiver_graph`.
    areas_m2 : np.ndarray
        Area of each cell, in m2. Set in `terrain.network.build_network_geometry`.
    snap_rings : int
        Rings of neighbours searched around the outlet point. From `DescentNumbers.snap_rings`.

    Returns
    -------
    polygon : np.ndarray | None
        Delineated catchment on the active cells, None without one.
    outlet : int
        Index of the outlet cell.
    outlet_mask : np.ndarray
        Boolean mask that holds the outlet only.
    catchment : np.ndarray
        Boolean mask of the cells that drain to the outlet.

    Raises
    ------
    TerrainError
        When the delineated catchment covers no active cell.
    """
    active = metric.graph.active
    polygon = None
    if delineated_catchment is not None:
        polygon = _on_active(delineated_catchment, active)
        if not np.any(polygon):
            raise TerrainError(
                "delineated catchment covers no active cell; check the watershed CRS", code="E1002"
            )
    outlet = resolve_outlet(
        metric,
        within=polygon,
        near=delineated_outlet_xy,
        adjacency=adjacency,
        rings=snap_rings,
        cell_area_m2=np.where(np.isfinite(areas_m2), areas_m2, 0.0),
    )
    outlet_mask = np.zeros(active.size, dtype=bool)
    outlet_mask[outlet] = True
    catchment = np.isfinite(downslope_distance_to_mask(metric, outlet_mask)) & active
    return polygon, outlet, outlet_mask, catchment


def _distances_to_mapped_network(
    metric: DownslopeMetric,
    observed_mask: np.ndarray,
    excluded_mask: np.ndarray | None,
    outlet: int,
) -> tuple[np.ndarray, np.ndarray]:
    """Downslope distance (m) to the mapped network plus open water, raw and outlet-sealed.

    Parameters
    ----------
    metric : DownslopeMetric
        Downslope metric of the filled top. From `terrain.network._conditioned_receiver_graph`.
    observed_mask : np.ndarray
        Boolean mask of the mapped cells. Set in `terrain.network.build_network_geometry`.
    excluded_mask : np.ndarray | None
        Boolean mask of the open water cells, None without one. Set in
        `terrain.network.build_network_geometry`.
    outlet : int
        Index of the outlet cell. From `terrain.network._outlet_and_catchment`.

    Returns
    -------
    raw : np.ndarray
        Distance in m to the mapped network or open water.
    sealed : np.ndarray
        Same distance with the outlet added to the target.
    """
    target = observed_mask if excluded_mask is None else (observed_mask | excluded_mask)
    distance_raw = downslope_distance_to_mask(metric, target)
    sealed = target.copy()
    sealed[outlet] = True
    return distance_raw, downslope_distance_to_mask(metric, sealed)


def _closure_agreement(
    metric: DownslopeMetric,
    observed_mask: np.ndarray,
    catchment: np.ndarray,
    distance_raw: np.ndarray,
    excluded_mask: np.ndarray | None,
) -> dict[str, float]:
    """Agreement `alpha_o = |O| / |closure(O)|` between the map and the flooded top surface.

    Parameters
    ----------
    metric : DownslopeMetric
        Downslope metric of the filled top. From `terrain.network._conditioned_receiver_graph`.
    observed_mask : np.ndarray
        Boolean mask of the mapped cells. Set in `terrain.network.build_network_geometry`.
    catchment : np.ndarray
        Boolean mask of the catchment cells. From `terrain.network._outlet_and_catchment`.
    distance_raw : np.ndarray
        Distance in m to the mapped network or open water, from
        `terrain.network._distances_to_mapped_network`.
    excluded_mask : np.ndarray | None
        Boolean mask of the open water cells, None without one. Set in
        `terrain.network.build_network_geometry`.

    Returns
    -------
    dict[str, float]
        Closure ratios and shares by name.
    """
    closure = downstream_closure(metric, observed_mask)
    alpha = float(observed_mask.sum() / closure.sum()) if closure.any() else float("nan")
    outside = float(np.mean(~catchment[observed_mask])) if observed_mask.any() else float("nan")
    closure_in = closure & catchment
    alpha_catchment = (
        float((observed_mask & catchment).sum() / closure_in.sum())
        if closure_in.any()
        else float("nan")
    )
    # Evaluate reachability against the map alone so lakes absorbing flow do not mask gaps.
    reach_from = (
        distance_raw if excluded_mask is None else downslope_distance_to_mask(metric, observed_mask)
    )
    return {
        "alpha_obs_closure": alpha,
        "alpha_obs_closure_catchment": alpha_catchment,
        "frac_obs_outside_catchment": outside,
        "frac_reachable_obs_raw": float(np.mean(np.isfinite(reach_from[catchment]))),
    }


def build_network_geometry(
    *,
    topography: np.ndarray,
    face_node_connectivity: np.ndarray,
    cell_centroids: np.ndarray,
    cell_area_m2: np.ndarray,
    mean_recharge_m_s: float,
    tau_specific_ratio: float,
    observed: np.ndarray | None = None,
    heads: tuple[HeadCandidates, HeadsSettings] | None = None,
    inactive_mask: np.ndarray | None = None,
    excluded: np.ndarray | None = None,
    delineated_catchment: np.ndarray | None = None,
    catchment_outline: np.ndarray | None = None,
    delineated_outlet_xy: tuple[float, float] | None = None,
    diagonal_neighbors: bool = True,
    observed_position_accuracy_m: float | None = None,
    descent: DescentNumbers = DescentNumbers(),
) -> NetworkGeometry:
    """Assemble the static criterion geometry from mesh topography and mapped network inputs.

    Provide exactly one of `observed` (pre-rasterized boolean cell mask) or `heads` (a
    `(HeadCandidates, HeadsSettings)` pair traced down the conditioned receiver graph).
    `topography` is in m, `cell_centroids` in m, `cell_area_m2` in m2, and `mean_recharge_m_s`
    in m/s. `excluded` marks open water bodies, kept in targets and excluded from supports.

    Parameters
    ----------
    topography : np.ndarray
        Elevation of the model top of each cell, in m.
    face_node_connectivity : np.ndarray
        Node indices of each cell, padded, from `Grid.cells`.
    cell_centroids : np.ndarray
        Centre (x, y) of each cell in m, from `Grid.centres`.
    cell_area_m2 : np.ndarray
        Area of each cell, in m2.
    mean_recharge_m_s : float
        Mean basin recharge, in m/s.
    tau_specific_ratio : float
        Share of the recharge of a cell that its release must exceed.
    observed : np.ndarray | None, optional
        Boolean mask of the mapped cells, None when `heads` is given.
    heads : tuple[HeadCandidates, HeadsSettings] | None, optional
        (candidates, settings) pair traced down the receiver graph, None when `observed` is given.
    inactive_mask : np.ndarray | None, optional
        Boolean mask of the inactive cells, None to read them from the surface.
    excluded : np.ndarray | None, optional
        Boolean mask of the open water cells, kept in the targets and excluded from the supports.
    delineated_catchment : np.ndarray | None, optional
        Boolean mask of the delineated catchment, None without one.
    catchment_outline : np.ndarray | None, optional
        Boolean mask the catchment mismatch is measured against, None for `delineated_catchment`.
    delineated_outlet_xy : tuple[float, float] | None, optional
        Point (x, y) of the delineated outlet, None without one.
    diagonal_neighbors : bool, optional
        Ask for neighbours that share a node, not only a face.
    observed_position_accuracy_m : float | None, optional
        Positional accuracy of the map in m, None when not declared.
    descent : DescentNumbers, optional
        Numbers of the descent, such as the fill rise and the snap rings.

    Returns
    -------
    NetworkGeometry
        Geometry of the comparison.

    Raises
    ------
    TerrainError
        When not exactly one of `observed` and `heads` is given, or the map lands on no active cell.
    """
    if (observed is None) == (heads is None):
        raise TerrainError(
            "provide exactly one of 'observed' or 'heads' for the mapped network", code="E1003"
        )
    surface = np.asarray(topography, dtype=float).reshape(-1)
    metric, adjacency = _conditioned_receiver_graph(
        surface,
        face_node_connectivity,
        np.asarray(cell_centroids, dtype=float),
        inactive_mask,
        diagonal_neighbors,
        descent.fill_rise,
    )
    active = metric.graph.active
    areas = np.asarray(cell_area_m2, dtype=float).reshape(-1)
    trace: HeadTrace | None = None
    if heads is not None:
        candidates, settings = heads
        trace = trace_from_heads(
            metric,
            candidates,
            cell_area_m2=np.where(np.isfinite(areas), areas, 0.0),
            settings=settings,
        )
        observed_mask = trace.traced & active
    else:
        observed_mask = _on_active(observed, active)
    _require_mapped_cells(observed_mask)

    polygon, outlet, outlet_mask, catchment = _outlet_and_catchment(
        metric, delineated_catchment, delineated_outlet_xy, adjacency, areas, descent.snap_rings
    )
    basin_gap = catchment_mismatch(polygon, catchment, areas)
    outline = polygon if catchment_outline is None else _on_active(catchment_outline, active)
    gap = catchment_mismatch(outline, catchment, areas)
    excluded_mask = None if excluded is None else _on_active(excluded, active)
    h_obs = observed_cell_size_m(
        metric.centroids, face_node_connectivity, observed=observed_mask, catchment=catchment
    )
    raw, sealed = _distances_to_mapped_network(metric, observed_mask, excluded_mask, outlet)
    closure = _closure_agreement(metric, observed_mask, catchment, raw, excluded_mask)
    recharge = float(mean_recharge_m_s)
    saturation_cap = longest_descent_length(metric, outlet_mask, within=catchment)
    return NetworkGeometry(
        metric=metric,
        observed=observed_mask,
        outlet=outlet,
        catchment=catchment,
        catchment_mismatch=gap,
        basin_mismatch=basin_gap,
        distance_to_observed=sealed,
        distance_to_observed_raw=raw,
        cell_area_m2=areas,
        threshold_m3_s=specific_seepage_threshold(areas, recharge, ratio=tau_specific_ratio),
        mean_recharge_m_s=recharge,
        saturation_cap_m=saturation_cap,
        excluded=excluded_mask,
        **closure,
        h_obs_m=h_obs,
        observed_position_accuracy_m=(
            float(observed_position_accuracy_m) if observed_position_accuracy_m else None
        ),
        heads=trace,
    )


# 3. Supports and the signed-gap cost.


# %% the criterion
@dataclass(frozen=True, slots=True)
class CriterionSupports:
    """Scored catchment masks and the partition into valid, excess and missing stream cells.

    Parameters
    ----------
    keep : np.ndarray
        Active catchment cells without open water.
    support_so : np.ndarray
        Simulated network cells in `keep`.
    support_os : np.ndarray
        Mapped cells in `keep`.
    valid : np.ndarray
        Simulated cells that are mapped.
    excess : np.ndarray
        Simulated cells that are not mapped.
    missing : np.ndarray
        Mapped cells that are not simulated.
    seepage : np.ndarray
        Seepage cells in `keep`.
    """

    keep: np.ndarray
    support_so: np.ndarray
    support_os: np.ndarray
    valid: np.ndarray
    excess: np.ndarray
    missing: np.ndarray
    seepage: np.ndarray

    @property
    def counts(self) -> dict[str, float]:
        """Cell counts of the three overlap classes (`n_valid`, `n_excess`, `n_missing`)."""
        return {
            "n_valid": float(int(self.valid.sum())),
            "n_excess": float(int(self.excess.sum())),
            "n_missing": float(int(self.missing.sum())),
        }


def _keep_mask(
    catchment: np.ndarray, active: np.ndarray, excluded: np.ndarray | None
) -> np.ndarray:
    """Active catchment cells minus open water bodies.

    Parameters
    ----------
    catchment : np.ndarray
        Boolean mask of the catchment cells.
    active : np.ndarray
        Boolean mask of the routing graph.
    excluded : np.ndarray | None
        Boolean mask of the open water cells, None without one.

    Returns
    -------
    np.ndarray
        Boolean mask of the scored cells.
    """
    keep = np.asarray(catchment, dtype=bool).reshape(-1) & np.asarray(active, dtype=bool).reshape(
        -1
    )
    if excluded is not None:
        keep = keep & ~np.asarray(excluded, dtype=bool).reshape(-1)
    return keep


def criterion_supports(
    *,
    simulated: SimulatedNetwork,
    observed: np.ndarray,
    catchment: np.ndarray,
    active: np.ndarray,
    excluded: np.ndarray | None = None,
) -> CriterionSupports:
    """Partition simulated and observed stream masks on the active catchment without open water.

    Open water leaves both supports because including lake cells in `D_so` would inject one
    zero per lake cell and shift the calibrated root with reservoir area.

    Parameters
    ----------
    simulated : SimulatedNetwork
        Simulated network, from `terrain.network.build_simulated_network` or
        `terrain.network_extent.extent_network`.
    observed : np.ndarray
        Boolean mask of the mapped cells.
    catchment : np.ndarray
        Boolean mask of the catchment cells.
    active : np.ndarray
        Boolean mask of the routing graph.
    excluded : np.ndarray | None, optional
        Boolean mask of the open water cells, None without one.

    Returns
    -------
    CriterionSupports
        Scored masks and their three overlap classes.
    """
    observed_mask = np.asarray(observed, dtype=bool).reshape(-1)
    keep = _keep_mask(catchment, active, excluded)
    support_so = simulated.network & keep
    support_os = observed_mask & keep
    return CriterionSupports(
        keep=keep,
        support_so=support_so,
        support_os=support_os,
        valid=support_so & observed_mask,
        excess=support_so & ~observed_mask,
        missing=support_os & ~simulated.network,
        seepage=simulated.seepage & keep,
    )


@dataclass(frozen=True, slots=True)
class SeepageDistanceResult:
    """Signed residual ``J_signed = D_so - D_os`` (m), status, and scalar trial components.

    Parameters
    ----------
    signed_gap : float
        `D_so - D_os` in m, minus the saturation length for an empty simulated network.
    status : Literal['ok', 'empty_network']
        "ok", or "empty_network" when no simulated cell is scored.
    components : dict[str, float]
        Scalar figures of the trial by name.
    """

    signed_gap: float
    status: Literal["ok", "empty_network"]
    components: dict[str, float]


def seepage_distance_cost(
    *,
    simulated: SimulatedNetwork,
    observed: np.ndarray,
    outlet: int,
    catchment: np.ndarray,
    metric: DownslopeMetric,
    distance_to_observed: np.ndarray,
    distance_to_observed_raw: np.ndarray,
    cell_area_m2: np.ndarray,
    length_scale_m: float,
    saturation_cap_m: float,
    excluded: np.ndarray | None = None,
    weighting: Weighting = "cell",
    validity: ValidityLength | None = None,
) -> SeepageDistanceResult:
    """Evaluate ``D_so``, ``D_os``, ``J_signed``, ``D_optim`` and ``r_optim`` for one trial.

    Distances and lengths are in m, areas in m2. `weighting` selects uniform cell weights
    (`'cell'`) or area weights (`'area'`). An empty simulated network returns
    ``signed_gap = -saturation_cap_m`` so root-finding brackets preserve their sign structure.

    Parameters
    ----------
    simulated : SimulatedNetwork
        Simulated network of the trial. From `terrain.network.build_simulated_network` or set in
        `runs.network.score_release`.
    observed : np.ndarray
        Boolean mask of the mapped cells. From `NetworkGeometry.observed`.
    outlet : int
        Index of the outlet cell. From `NetworkGeometry.outlet`.
    catchment : np.ndarray
        Boolean mask of the catchment cells. From `NetworkGeometry.catchment`.
    metric : DownslopeMetric
        Downslope metric of the filled top. From `NetworkGeometry.metric`.
    distance_to_observed : np.ndarray
        Distance in m to the mapped network, open water and outlet. From
        `NetworkGeometry.distance_to_observed`.
    distance_to_observed_raw : np.ndarray
        Same distance without the outlet as target, in m. From
        `NetworkGeometry.distance_to_observed_raw`.
    cell_area_m2 : np.ndarray
        Area of each cell, in m2. From `NetworkGeometry.cell_area_m2`.
    length_scale_m : float
        Length that scales `r_optim`, the characteristic cell size `h_obs`, in m. From
        `NetworkGeometry.h_obs_m`.
    saturation_cap_m : float
        Distance in m given to the unreachable cells. From `NetworkGeometry.saturation_cap_m`.
    excluded : np.ndarray | None, optional
        Boolean mask of the open water cells, None without one. From `NetworkGeometry.excluded`.
    weighting : Weighting, optional
        "cell" for uniform weights, "area" for area weights. From `PreparedNetwork.options`.
    validity : ValidityLength | None, optional
        Upper bound on `D_optim`, None for twice `length_scale_m`. From
        `terrain.network.geometry_validity_length`.

    Returns
    -------
    SeepageDistanceResult
        Signed gap, status and components.

    Raises
    ------
    TerrainError
        When no mapped cell lies inside the catchment.
    """
    active = metric.graph.active
    observed_mask = np.asarray(observed, dtype=bool).reshape(-1)
    catchment_mask = np.asarray(catchment, dtype=bool).reshape(-1)
    supports = criterion_supports(
        simulated=simulated,
        observed=observed_mask,
        catchment=catchment_mask,
        active=active,
        excluded=excluded,
    )
    support_so = supports.support_so
    support_os = supports.support_os
    if not np.any(support_os):
        raise TerrainError(
            "observed stream network holds no cell inside the catchment; check its CRS and outlet",
            code="E1002",
        )

    weights = np.asarray(cell_area_m2, dtype=float).reshape(-1) if weighting == "area" else None
    distance_to_simulated = downslope_distance_to_mask(metric, simulated.network)
    mean_so = mean_downslope_distance(
        distance_to_observed, support_so, weights=weights, saturation_cap_m=saturation_cap_m
    )
    mean_os = mean_downslope_distance(
        distance_to_simulated, support_os, weights=weights, saturation_cap_m=saturation_cap_m
    )
    d_so = mean_so.mean_m
    d_os = mean_os.mean_m

    status: Literal["ok", "empty_network"] = "ok"
    if simulated.n_network == 0 or not np.any(support_so):
        status = "empty_network"
        d_so = float("nan")
        signed_gap = -saturation_cap_m
        optimal = float("nan")
    else:
        signed_gap = float(d_so - d_os)
        optimal = 0.5 * float(d_so + d_os)

    n_support_so = max(mean_so.n_support, 1.0)
    n_support_os = max(mean_os.n_support, 1.0)
    r_optim = optimal / float(length_scale_m) if np.isfinite(optimal) else float("nan")
    bound = validity or ValidityLength(VALIDITY_CELL_FACTOR * float(length_scale_m), "auto")
    within = bool(np.isfinite(optimal) and optimal <= bound.length_m)

    # Share of simulated support whose descent meets the target only at the sealed outlet.
    outlet_only = np.isinf(distance_to_observed_raw) & support_so
    frac_outlet = float(outlet_only.sum() / n_support_so)

    components = {
        "D_so": d_so,
        "D_os": d_os,
        "J": abs(signed_gap),
        "J_signed": signed_gap,
        "D_optim": optimal,
        "r_optim": r_optim,
        "r_optim_valid": float(within),
        "validity_length_m": float(bound.length_m),
        "validity_length_provenance": bound.code,
        "h_obs": float(length_scale_m),
        "L_cap": float(saturation_cap_m),
        "n_seepage": float(int(supports.seepage.sum())),
        "n_network_sim": float(mean_so.n_support),
        "n_network_obs": float(mean_os.n_support),
        **supports.counts,
        "n_unreachable_so": float(mean_so.n_unreachable),
        "n_unreachable_os": float(mean_os.n_unreachable),
        "frac_unreachable_so": float(mean_so.n_unreachable / n_support_so),
        "frac_unreachable_os": float(mean_os.n_unreachable / n_support_os),
        "beta_sim_continuity": simulated.continuity,
        "frac_outlet_terminated": frac_outlet,
        "n_outlet_sealed": float(0.0 if observed_mask[outlet] else 1.0),
    }
    return SeepageDistanceResult(signed_gap=signed_gap, status=status, components=components)


def score_on_geometry(
    simulated: SimulatedNetwork,
    geometry: NetworkGeometry,
    *,
    weighting: Weighting = "cell",
    validity_length_m: float | None = None,
) -> SeepageDistanceResult:
    """Score `simulated` against the mapped network stored in `geometry`.

    Parameters
    ----------
    simulated : SimulatedNetwork
        Simulated network of the trial. From `terrain.network.build_simulated_network` or set in
        `runs.network.score_release`.
    geometry : NetworkGeometry
        Comparison geometry, from `terrain.network.build_network_geometry`.
    weighting : Weighting, optional
        "cell" for uniform weights, "area" for area weights. From `PreparedNetwork.options`.
    validity_length_m : float | None, optional
        Validity length in m that replaces the computed one, None to keep it. From
        `PreparedNetwork.options`.

    Returns
    -------
    SeepageDistanceResult
        Signed gap, status and components.
    """
    return seepage_distance_cost(
        simulated=simulated,
        observed=geometry.observed,
        outlet=geometry.outlet,
        catchment=geometry.catchment,
        metric=geometry.metric,
        distance_to_observed=geometry.distance_to_observed,
        distance_to_observed_raw=geometry.distance_to_observed_raw,
        cell_area_m2=geometry.cell_area_m2,
        length_scale_m=geometry.h_obs_m,
        saturation_cap_m=geometry.saturation_cap_m,
        excluded=geometry.excluded,
        weighting=weighting,
        validity=geometry_validity_length(geometry, validity_length_m),
    )


def weighted_pair(scored: SeepageDistanceResult, weight: float = 1.0) -> list[float]:
    """Return ``[weight * (D_os + J_signed), weight * D_os]`` in m for an objective block.

    Reconstructing the first term from `D_os + signed_gap` keeps the pair consistent with
    `signed_gap = -L_cap` when the simulated network is empty (`D_so` is NaN).

    Parameters
    ----------
    scored : SeepageDistanceResult
        Result of one trial, from `terrain.network.score_on_geometry`.
    weight : float, optional
        Factor on both terms.

    Returns
    -------
    list[float]
        The two terms in m.
    """
    d_os = float(scored.components["D_os"])
    return [float(weight) * (d_os + float(scored.signed_gap)), float(weight) * d_os]


def with_suffix(components: dict[str, float], suffix: str) -> dict[str, float]:
    """Return a copy of `components` with `suffix` appended to each key.

    Parameters
    ----------
    components : dict[str, float]
        Figures of a trial by name.
    suffix : str
        Text added to each key.

    Returns
    -------
    dict[str, float]
        New dictionary with float values.
    """
    return {f"{key}{suffix}": float(value) for key, value in components.items()}
