"""The stream network criterion on arrays.

The model produces sources, not a network. A cell where the aquifer releases water is a
point of appearance, and the object comparable to a mapped network is the downslope
closure of those sources, traced to the outlet. The criterion compares that closure to a
mapped network by two mean descent lengths over the model's own receiver graph:

    D_so   from every simulated cell down to the mapped network (outlet sealed in)
    D_os   from every mapped cell down to the simulated network
    J_signed = D_so - D_os, J = abs(J_signed), D_optim = (D_so + D_os) / 2

The file reads top to bottom in four parts. The simulated network and its threshold, the
static geometry (conditioned surface, outlet, catchment,
distances), the signed-gap cost, and the mapped network drawn from its heads.

Every function takes arrays. The release flux arrives per cell in m3/s, positive when the
aquifer feeds the surface. A solver name never appears here.
"""

from __future__ import annotations

import warnings
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np

from hydromodpy.errors import TerrainError
from hydromodpy.terrain.descent import active_surface_mask, fill_depressions_on_graph
from hydromodpy.terrain.routing import (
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

CATCHMENT_MISMATCH_WARNING_SHARE = 0.05
"""Gap between the graph catchment and the delineated outline above which a warning says so."""

ALPHA_WARNING_THRESHOLD = 0.90
"""Agreement of the map with the descent of the model top below which a warning says so."""

CLIPPING_WARNING_SHARE = 0.10
"""Share of mapped cells outside the catchment above which clipping may be reported."""

CLIPPING_WARNING_GAP = 0.05
"""Gap between the two agreement ratios above which clipping is reported."""

VALIDITY_PROVENANCE_CODE: dict[str, float] = {"auto": 0.0, "declared_accuracy": 2.0, "user": 3.0}
"""The number a trial publishes as `validity_length_provenance`, since components are floats."""

DISTANCE_METHOD = "downslope_simclosed_obsraw_outletsealed"
"""The one label the criterion publishes for its algorithm."""

MINIMAL_SUFFIX = "_minimal"
MAXIMAL_SUFFIX = "_maximal"
VALIDATION_SUFFIX = "_validation"

Weighting = Literal["cell", "area"]


def _bad_input(message: str) -> TerrainError:
    return TerrainError(message, code="E1003")


def _cannot_score(message: str) -> TerrainError:
    return TerrainError(message, code="E1002")


# 1. The simulated network.


@dataclass(frozen=True, slots=True)
class SimulatedNetwork:
    """The seepage pattern and the stream network it generates.

    `seepage` holds the cells releasing more than their own threshold, `network` its
    downslope closure and `threshold_m3_s` the specific threshold applied, per cell.
    """

    seepage: np.ndarray
    network: np.ndarray
    threshold_m3_s: np.ndarray

    @property
    def n_seepage(self) -> int:
        return int(self.seepage.sum())

    @property
    def n_network(self) -> int:
        return int(self.network.sum())

    @property
    def continuity(self) -> float:
        """Share of the network that is a source. One means the closure added nothing."""
        n_network = self.n_network
        return float(self.n_seepage / n_network) if n_network else float("nan")


def specific_seepage_threshold(
    cell_area_m2: np.ndarray, mean_recharge_m_s: float, *, ratio: float
) -> np.ndarray:
    """The per-cell release below which a cell is not a stream, in m3/s.

    The threshold is a specific flux, `ratio` times the mean basin recharge over the cell's
    own area, so a refined mesh does not change the physics. `ratio = 0` is the purely
    geometric criterion of the paper.
    """
    area = np.asarray(cell_area_m2, dtype=float).reshape(-1)
    if float(ratio) < 0.0:
        raise _bad_input(f"the threshold ratio is {ratio}, it must not be negative")
    recharge = float(mean_recharge_m_s)
    if not np.isfinite(recharge) or recharge < 0.0:
        raise _bad_input(f"the mean recharge is {recharge}, it must be finite and not negative")
    return float(ratio) * recharge * area


def downstream_closure(metric: DownslopeMetric, mask: np.ndarray) -> np.ndarray:
    """The cells the water of `mask` flows through, `mask` included.

    One accumulation over the receiver graph is the closure. Inactive cells come back as NaN
    from the accumulation, so the test is not `> 0` alone.
    """
    active = metric.graph.active
    seed = np.asarray(mask, dtype=bool).reshape(-1)
    if seed.size != active.size:
        raise _bad_input(f"the mask holds {seed.size} cells, the graph {active.size}")
    accumulated = accumulate_on_downhill_graph(metric.graph, seed.astype(float))
    closed = np.zeros(seed.size, dtype=bool)
    finite = np.isfinite(accumulated)
    closed[finite] = accumulated[finite] > 0.0
    return closed & active


def build_simulated_network(
    release_flux: np.ndarray, *, threshold_m3_s: np.ndarray, metric: DownslopeMetric
) -> SimulatedNetwork:
    """Turn a per-cell release flux into a seepage mask and its stream network.

    `release_flux` is `(n_cells,)` or `(n_times, n_cells)`, in m3/s. A stack is read at its
    last row, because a mask over several states would not be a state. The threshold is
    strict, so a cell releasing exactly its threshold is not a stream.
    """
    flux = np.asarray(release_flux, dtype=float)
    if flux.ndim == 2:
        flux = flux[-1, :]
    elif flux.ndim != 1:
        raise _bad_input(f"release_flux has shape {flux.shape}, expected (n_cells,) or a stack")
    threshold = np.asarray(threshold_m3_s, dtype=float).reshape(-1)
    active = metric.graph.active
    if flux.size != active.size:
        raise _bad_input(f"release_flux holds {flux.size} cells, the mesh {active.size}")
    if threshold.size != active.size:
        raise _bad_input(f"the threshold holds {threshold.size} cells, the mesh {active.size}")
    seepage = np.isfinite(flux) & (flux > threshold) & active
    return SimulatedNetwork(
        seepage=seepage, network=downstream_closure(metric, seepage), threshold_m3_s=threshold
    )


# 2. The static geometry of a comparison.


@dataclass(frozen=True, slots=True)
class ValidityLength:
    """The length Eq. 4 bounds `D_optim` by, and what set it.

    `provenance` is `"user"` for a declared length, `"declared_accuracy"` when the declared
    positional accuracy exceeded `h_obs`, and `"auto"` for two cells, the paper.
    """

    length_m: float
    provenance: Literal["auto", "declared_accuracy", "user"]

    @property
    def code(self) -> float:
        """The provenance as the float a trial publishes."""
        return VALIDITY_PROVENANCE_CODE[self.provenance]


def resolve_validity_length(
    *, h_obs_m: float, accuracy_m: float | None = None, declared_m: float | None = None
) -> ValidityLength:
    """The validity length of Eq. 4, in metres.

    A declared length wins. Otherwise it is `2 h` with `h = max(h_obs, accuracy)` when an
    accuracy is declared, else `h_obs`: the two pixels of the paper.
    """
    if declared_m is not None:
        return ValidityLength(float(declared_m), "user")
    h_obs = float(h_obs_m)
    if accuracy_m is not None and float(accuracy_m) > h_obs:
        return ValidityLength(2.0 * float(accuracy_m), "declared_accuracy")
    return ValidityLength(2.0 * h_obs, "auto")


@dataclass(frozen=True, slots=True)
class NetworkGeometry:
    """Everything the cost needs that does not change from trial to trial.

    `catchment` is the scored support, the cells whose descent on the conditioned graph
    reaches `outlet`. `catchment_mismatch` and `basin_mismatch` are the area of the
    symmetric difference to the delineated outline and to the delineated polygon, over the
    area of that reference, NaN when there is none. `observed` is the map on the cells,
    `heads` the trace that drew it under the heads rule, `h_obs_m` the cell size on the
    mapped network.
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
    """The Eq. 4 length this map is qualified against. `declared_m` None is `"auto"`."""
    return resolve_validity_length(
        h_obs_m=geometry.h_obs_m,
        accuracy_m=geometry.observed_position_accuracy_m,
        declared_m=declared_m,
    )


def geometry_diagnostics(geometry: NetworkGeometry) -> dict[str, float]:
    """The numbers that qualify the data rather than the trial, plus the heads indices."""
    heads = {} if geometry.heads is None else head_indices(geometry.heads)
    return {
        **heads,
        "alpha_obs_closure": geometry.alpha_obs_closure,
        "alpha_obs_closure_catchment": geometry.alpha_obs_closure_catchment,
        "frac_obs_outside_catchment": geometry.frac_obs_outside_catchment,
        "frac_reachable_obs_raw": geometry.frac_reachable_obs_raw,
        "catchment_mismatch": geometry.catchment_mismatch,
        "basin_mismatch": geometry.basin_mismatch,
        "n_outlet_sealed": float(0.0 if geometry.observed[geometry.outlet] else 1.0),
        "R_mean_m_s": geometry.mean_recharge_m_s,
    }


def neighbour_spacing_m(
    cell_centroids: np.ndarray,
    face_node_connectivity: np.ndarray,
    *,
    touching: np.ndarray | None = None,
) -> float:
    """The median distance between the centres of cells sharing an edge.

    `touching` keeps the pairs of which at least one cell lies in it. At least one, not both,
    since two successive mapped cells along a diagonal often share only a corner.
    """
    centres = np.asarray(cell_centroids, dtype=float)
    rows = np.asarray(face_node_connectivity, dtype=np.int64)
    if rows.ndim == 1:
        rows = rows.reshape(1, -1)
    rows = rows[: centres.shape[0]]
    present = rows >= 0
    # Nodes of each face moved to the front in ring order, so the node after slot j is
    # slot (j + 1) modulo the face arity.
    ring = np.take_along_axis(rows, np.argsort(~present, axis=1, kind="stable"), axis=1)
    arity = present.sum(axis=1)
    slots = np.arange(rows.shape[1])
    following = np.take_along_axis(
        ring, np.mod(slots[None, :] + 1, np.maximum(arity, 1)[:, None]), axis=1
    )
    drawn = (slots[None, :] < arity[:, None]) & (ring != following)
    low = np.minimum(ring, following)[drawn]
    high = np.maximum(ring, following)[drawn]
    owner = np.broadcast_to(np.arange(rows.shape[0])[:, None], rows.shape)[drawn]
    key = low * (int(rows.max(initial=0)) + 1) + high
    order = np.argsort(key, kind="stable")
    key, owner = key[order], owner[order]
    shared = key[1:] == key[:-1]
    first, second = owner[:-1][shared], owner[1:][shared]
    keep = first != second
    if touching is not None:
        near = np.asarray(touching, dtype=bool).reshape(-1)
        keep &= near[first] | near[second]
    delta = centres[first[keep]] - centres[second[keep]]
    distances = np.hypot(delta[:, 0], delta[:, 1])
    distances = distances[np.isfinite(distances)]
    if distances.size == 0:
        raise _cannot_score("the mesh holds no two neighbouring cells to measure a cell on")
    return float(np.median(distances))


def observed_cell_size_m(
    cell_centroids: np.ndarray,
    face_node_connectivity: np.ndarray,
    *,
    observed: np.ndarray,
    catchment: np.ndarray,
) -> float:
    """`h_obs`, the size of one cell where the mapped network lies.

    It is the median distance between neighbouring centres over the mapped cells of the
    catchment, so on a mesh refined along the streams the fine cells set the scale. A
    catchment with no mapped cell falls back on the catchment itself.
    """
    mapped = np.asarray(observed, dtype=bool).reshape(-1) & np.asarray(
        catchment, dtype=bool
    ).reshape(-1)
    touching = mapped if mapped.any() else np.asarray(catchment, dtype=bool).reshape(-1)
    return neighbour_spacing_m(cell_centroids, face_node_connectivity, touching=touching)


def _catchment_mismatch(
    polygon: np.ndarray | None, catchment: np.ndarray, areas: np.ndarray
) -> float:
    """`area(polygon XOR catchment) / area(polygon)`, NaN without a polygon."""
    if polygon is None:
        return float("nan")
    weights = np.where(np.isfinite(areas), areas, 0.0)
    polygon_area = float(weights[polygon].sum())
    if polygon_area <= 0.0:
        return float("nan")
    return float(weights[polygon ^ catchment].sum()) / polygon_area


def _on_active(cells: np.ndarray, active: np.ndarray) -> np.ndarray:
    return np.asarray(cells, dtype=bool).reshape(-1) & active


def _require_mapped_cells(mask: np.ndarray) -> None:
    if not np.any(mask):
        raise _cannot_score(
            "the mapped stream network projects onto no active cell, "
            "check its geometry and that its CRS and the mesh CRS are declared"
        )


def _conditioned_receiver_graph(
    surface: np.ndarray,
    face_node_connectivity: np.ndarray,
    cell_centroids: np.ndarray,
    inactive_mask: np.ndarray | None,
    diagonal_neighbors: bool,
) -> tuple[DownslopeMetric, list[set[int]]]:
    """Fill the model top on the mesh graph and return its receiver metric and adjacency.

    The criterion reads the model top and fills its own copy on its own graph, seeded on the
    border of the active domain, where water leaves the model. It does not read the descent
    of the model, which follows the channel tree and the constant-head cells.
    """
    diagonal_neighbors = resolve_diagonal_neighbors(
        face_node_connectivity, n_cells=surface.size, requested=bool(diagonal_neighbors)
    )
    inactive = (
        ~active_surface_mask(surface)
        if inactive_mask is None
        else np.asarray(inactive_mask, dtype=bool).reshape(-1)
    )
    # The same neighbour graph the metric descends. The flood only guarantees a strictly
    # lower neighbour among the cells it walked, so another graph would leave filled cells
    # spilling over a link the metric cannot take.
    adjacency = (
        shared_node_adjacency(face_node_connectivity, n_cells=surface.size)
        if diagonal_neighbors
        else cell_adjacency_from_face_connectivity(face_node_connectivity, n_cells=surface.size)
    )
    edges = domain_edge_cells(face_node_connectivity, ~inactive & np.isfinite(surface))
    if not np.any(edges):
        raise _cannot_score("the mesh holds no active cell to condition the criterion surface on")
    fill_report = fill_depressions_on_graph(np.where(inactive, np.nan, surface), adjacency, edges)
    metric = build_downslope_metric(
        fill_report.surface,
        face_node_connectivity,
        centroids=cell_centroids,
        inactive_mask=inactive,
        diagonal_neighbors=diagonal_neighbors,
        adjacency=adjacency,
    )
    return metric, adjacency


def _delineated_polygon(
    delineated_catchment: np.ndarray | None,
    delineated_outlet_xy: tuple[float, float] | None,
    active: np.ndarray,
) -> np.ndarray | None:
    if delineated_catchment is not None:
        polygon = _on_active(delineated_catchment, active)
        if not np.any(polygon):
            raise _cannot_score(
                "the delineated catchment projects onto no active cell of the mesh, "
                "check the CRS of the watershed"
            )
        return polygon
    if delineated_outlet_xy is None:
        warnings.warn(
            "network criterion: no delineated catchment and no outlet, closing on the largest "
            "basin of the conditioned model top, which need not be the gauged one",
            UserWarning,
            stacklevel=3,
        )
    return None


def _outlet_and_catchment(
    metric: DownslopeMetric,
    delineated_catchment: np.ndarray | None,
    delineated_outlet_xy: tuple[float, float] | None,
    adjacency: list[set[int]],
    areas: np.ndarray,
) -> tuple[np.ndarray | None, int, np.ndarray, np.ndarray]:
    """The delineated polygon, the outlet, its mask and the catchment draining to it."""
    active = metric.graph.active
    polygon = _delineated_polygon(delineated_catchment, delineated_outlet_xy, active)
    outlet = resolve_outlet(
        metric,
        within=polygon,
        near=delineated_outlet_xy,
        adjacency=adjacency,
        cell_area_m2=np.where(np.isfinite(areas), areas, 0.0),
    )
    outlet_mask = np.zeros(active.size, dtype=bool)
    outlet_mask[outlet] = True
    # Closed upstream on the graph the distances use, so no descent from outside enters it.
    catchment = np.isfinite(downslope_distance_to_mask(metric, outlet_mask)) & active
    return polygon, outlet, outlet_mask, catchment


def _mapped_network(
    observed: np.ndarray | None,
    heads: tuple[HeadCandidates, HeadsSettings] | None,
    metric: DownslopeMetric,
    areas: np.ndarray,
) -> tuple[np.ndarray, HeadTrace | None]:
    """The map on the active cells, and its trace when it is drawn from its heads."""
    active = metric.graph.active
    trace: HeadTrace | None = None
    if heads is not None:
        candidates, settings = heads
        trace = trace_from_heads(
            metric,
            candidates,
            cell_area_m2=np.where(np.isfinite(areas), areas, 0.0),
            settings=settings,
        )
        if trace.n_lost:
            warnings.warn(
                f"network criterion: {trace.n_lost} of {trace.head_cell.size} head(s) of the map "
                f"landed on no cell draining at least {trace.settings.min_drained_area_m2 / 1e6:.3g}"
                f" km2 within {trace.settings.snap_radius_m:.0f} m, so the reaches under them "
                "are not drawn and K reads higher than the map says",
                UserWarning,
                stacklevel=4,
            )
        observed_mask = trace.traced & active
    else:
        observed_mask = _on_active(observed, active)
    _require_mapped_cells(observed_mask)
    return observed_mask, trace


def _distances_to_mapped_network(
    metric: DownslopeMetric,
    observed_mask: np.ndarray,
    excluded_mask: np.ndarray | None,
    outlet: int,
) -> tuple[np.ndarray, np.ndarray]:
    """The downslope distance to the target, raw and with the outlet sealed.

    Open water is surface water, so water bodies join the target of both fields while they
    leave both supports, which the cost does on its own side.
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
    """The map against the descent of the top, under the names of the geometry."""
    closure = downstream_closure(metric, observed_mask)
    alpha = float(observed_mask.sum() / closure.sum()) if closure.any() else float("nan")
    # The same ratio on the scored support: outside the catchment the mesh is a buffer and
    # nothing there has to descend into the network.
    outside = float(np.mean(~catchment[observed_mask])) if observed_mask.any() else float("nan")
    closure_in = closure & catchment
    alpha_catchment = (
        float((observed_mask & catchment).sum() / closure_in.sum())
        if closure_in.any()
        else float("nan")
    )
    # Measured on the mapped network alone even when water bodies joined the target, since a
    # reservoir absorbing paths would flatter it.
    reach_from = (
        distance_raw if excluded_mask is None else downslope_distance_to_mask(metric, observed_mask)
    )
    return {
        "alpha_obs_closure": alpha,
        "alpha_obs_closure_catchment": alpha_catchment,
        "frac_obs_outside_catchment": outside,
        "frac_reachable_obs_raw": float(np.mean(np.isfinite(reach_from[catchment]))),
    }


def _warn_where_map_and_top_part(
    closure: dict[str, float], gap_to_outline: float, thresholds: tuple[float, float, float, float]
) -> None:
    """Warn of a poor agreement of the map with the top, of clipping, and of a catchment gap."""
    gap_share, alpha_floor, clip_share, clip_gap = thresholds
    alpha = closure["alpha_obs_closure"]
    alpha_catchment = closure["alpha_obs_closure_catchment"]
    outside = closure["frac_obs_outside_catchment"]
    moved = abs(alpha_catchment - alpha)
    if np.isfinite(gap_to_outline) and gap_to_outline > gap_share:
        warnings.warn(
            f"network criterion: the graph catchment differs from the delineated polygon by "
            f"{100.0 * gap_to_outline:.1f}% of its area, check the outlet and the resolution",
            UserWarning,
            stacklevel=3,
        )
    if np.isfinite(moved) and outside > clip_share and moved > clip_gap:
        warnings.warn(
            f"network criterion: {100.0 * outside:.0f}% of the mapped cells lie outside the "
            f"scored catchment and that moves the agreement by {moved:.3f}, clip the map",
            UserWarning,
            stacklevel=3,
        )
    if np.isfinite(alpha_catchment) and alpha_catchment < alpha_floor:
        warnings.warn(
            f"network criterion: the map agrees poorly with the model top (alpha "
            f"{alpha_catchment:.3f} below {alpha_floor:.2f}), so the distances carry that "
            "disagreement on top of the hydrogeology",
            UserWarning,
            stacklevel=3,
        )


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
    alpha_warning_threshold: float = ALPHA_WARNING_THRESHOLD,
    clipping_warning_share: float = CLIPPING_WARNING_SHARE,
    clipping_warning_gap: float = CLIPPING_WARNING_GAP,
    catchment_mismatch_warning_share: float = CATCHMENT_MISMATCH_WARNING_SHARE,
) -> NetworkGeometry:
    """Assemble the static geometry of the criterion from mesh arrays.

    The model top is conditioned on the mesh graph by a priority flood seeded on the border
    of the active domain. The outlet is the most drained cell within two rings of
    `delineated_outlet_xy`, else of `delineated_catchment`, else of the largest basin. The
    scored catchment is every cell whose descent reaches the outlet. `excluded` holds the
    water bodies, which stay in the graph and the target and leave both supports.

    The map is exactly one of `observed`, the cells a rasterisation rule drew, and `heads`,
    the free ends of the map with where they may land, traced down the graph built here.
    The thresholds only decide what is warned about, never what is computed.
    """
    if (observed is None) == (heads is None):
        raise _bad_input(
            "the mapped network is exactly one of 'observed' (cells drawn by a rule) and "
            "'heads' (free ends to trace), give one of them"
        )
    surface = np.asarray(topography, dtype=float).reshape(-1)
    metric, adjacency = _conditioned_receiver_graph(
        surface,
        face_node_connectivity,
        np.asarray(cell_centroids, dtype=float),
        inactive_mask,
        diagonal_neighbors,
    )
    active = metric.graph.active
    if observed is not None:
        _require_mapped_cells(_on_active(observed, active))
    areas = np.asarray(cell_area_m2, dtype=float).reshape(-1)
    polygon, outlet, outlet_mask, catchment = _outlet_and_catchment(
        metric, delineated_catchment, delineated_outlet_xy, adjacency, areas
    )
    basin_gap = _catchment_mismatch(polygon, catchment, areas)
    outline = polygon if catchment_outline is None else _on_active(catchment_outline, active)
    gap = _catchment_mismatch(outline, catchment, areas)

    observed_mask, trace = _mapped_network(observed, heads, metric, areas)
    excluded_mask = None if excluded is None else _on_active(excluded, active)
    h_obs = observed_cell_size_m(
        metric.centroids, face_node_connectivity, observed=observed_mask, catchment=catchment
    )
    raw, sealed = _distances_to_mapped_network(metric, observed_mask, excluded_mask, outlet)
    closure = _closure_agreement(metric, observed_mask, catchment, raw, excluded_mask)
    _warn_where_map_and_top_part(
        closure,
        gap,
        (
            catchment_mismatch_warning_share,
            alpha_warning_threshold,
            clipping_warning_share,
            clipping_warning_gap,
        ),
    )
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


@dataclass(frozen=True, slots=True)
class CriterionSupports:
    """The masks the two distances are averaged over, and their three classes.

    `keep` is the catchment, active, minus the water bodies. `support_so` is the simulated
    network inside it and `support_os` the mapped one. `valid` is simulated where the map has
    a stream, `excess` simulated where it has none, `missing` mapped where the model has none,
    and `seepage` the sources inside `keep`, before the closure.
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
        """The three class sizes, named as a trial publishes them."""
        return {
            "n_valid": float(int(self.valid.sum())),
            "n_excess": float(int(self.excess.sum())),
            "n_missing": float(int(self.missing.sum())),
        }


def _keep_mask(
    catchment: np.ndarray, active: np.ndarray, excluded: np.ndarray | None
) -> np.ndarray:
    keep = np.asarray(catchment, dtype=bool).reshape(-1) & np.asarray(active, dtype=bool).reshape(
        -1
    )
    if excluded is not None:
        keep = keep & ~np.asarray(excluded, dtype=bool).reshape(-1)
    return keep


def scored_cells(geometry: NetworkGeometry) -> np.ndarray:
    """The cells the criterion scores: catchment, active, not a water body."""
    return _keep_mask(geometry.catchment, geometry.metric.graph.active, geometry.excluded)


def share_outside(inner: np.ndarray, outer: np.ndarray, geometry: NetworkGeometry) -> float:
    """The share of `inner` cells, on the scored cells, that `outer` misses. NaN with none."""
    inside = np.asarray(inner, dtype=bool).reshape(-1) & scored_cells(geometry)
    total = int(inside.sum())
    if total == 0:
        return float("nan")
    missed = inside & ~np.asarray(outer, dtype=bool).reshape(-1)
    return float(missed.sum() / total)


def open_water_mask(ids: Iterable[int] | None, n_cells: int) -> np.ndarray | None:
    """The cells whose surface-water extent is an input of the model, or None.

    `ids` is the footprint of every lake cell of the run. Ids outside the mesh are dropped.
    """
    if ids is None:
        return None
    limit = int(n_cells)
    inside = sorted({int(cell) for cell in ids if 0 <= int(cell) < limit})
    if not inside:
        return None
    mask = np.zeros(limit, dtype=bool)
    mask[inside] = True
    return mask


def criterion_supports(
    *,
    simulated: SimulatedNetwork,
    observed: np.ndarray,
    catchment: np.ndarray,
    active: np.ndarray,
    excluded: np.ndarray | None = None,
) -> CriterionSupports:
    """Intersect the masks of the criterion into the partition it scores.

    Water bodies leave both supports: keeping them in `D_so` would inject one zero per lake
    cell and move the root with the size of the reservoir.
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


# 3. The signed-gap cost.


@dataclass(frozen=True, slots=True)
class SeepageDistanceResult:
    """The signed residual and everything needed to read it.

    `signed_gap` is `J_signed`. It travels apart from the cost, so that the lowest cost is
    the trial closest to zero and not the most negative one.
    """

    signed_gap: float
    status: Literal["ok", "empty_network"]
    components: dict[str, float]


def _support_statistics(
    distance: np.ndarray, support: np.ndarray, *, weights: np.ndarray | None, cap_m: float
) -> dict[str, float]:
    """The mean plus the tail shape of one distance over one support."""
    summary = mean_downslope_distance(distance, support, weights=weights, saturation_cap_m=cap_m)
    values = np.where(np.isinf(distance), cap_m, distance)[support & ~np.isnan(distance)]
    if values.size == 0:
        return {
            "mean": float("nan"),
            "median": float("nan"),
            "p90": float("nan"),
            "top5_share": float("nan"),
            "zero_fraction": float("nan"),
            "n_support": float(summary.n_support),
            "n_unreachable": float(summary.n_unreachable),
        }
    total = float(values.sum())
    top5 = np.sort(values)[::-1][: max(1, values.size // 20)]
    return {
        "mean": summary.mean_m,
        "median": float(np.median(values)),
        "p90": float(np.percentile(values, 90)),
        "top5_share": float(top5.sum() / total) if total > 0.0 else 0.0,
        "zero_fraction": float(np.mean(values == 0.0)),
        "n_support": float(summary.n_support),
        "n_unreachable": float(summary.n_unreachable),
    }


def _ratio(numerator: float, denominator: float) -> float:
    if not (np.isfinite(numerator) and np.isfinite(denominator)) or denominator == 0.0:
        return float("nan")
    return float(numerator / denominator)


def secondary_diagnostics(
    *, d_so: float, d_os: float, supports: CriterionSupports, cell_area_m2: np.ndarray
) -> dict[str, float]:
    """The diagnostics other codes of the method recorded. They never reach the cost.

    `D_so_over_D_os` is the scale-free ratio whose crossing of one is the zero of `J_signed`.
    The overlap indices follow the published code of the method over the four classes of the
    basin (`Sc` valid, `Si` excess, `Ni` missing, `Nc` neither). A length is the sum of the
    cell sizes, `sqrt(area)`, over the network.
    """
    keep = supports.keep
    so = float(supports.support_os.sum())
    sm = float(supports.support_so.sum())
    si = float(supports.excess.sum())
    ni = float(supports.missing.sum())
    nc = float((keep & ~supports.support_so & ~supports.support_os).sum())
    no = float(keep.sum()) - so
    ea = 1.0 - _ratio(abs(sm - so), so)
    sa = 1.0 - _ratio(si, so)
    na = 1.0 - _ratio(ni, no)
    size = np.sqrt(np.asarray(cell_area_m2, dtype=float).reshape(-1))
    return {
        "D_so_over_D_os": _ratio(d_so, d_os),
        "n_neither": nc,
        "overlap_Ea": ea,
        "overlap_Sa": sa,
        "overlap_Na": na,
        "overlap_E": ea * sa * na,
        "L_sim_m": float(size[supports.support_so].sum()),
        "L_obs_m": float(size[supports.support_os].sum()),
    }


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
    """Evaluate the signed gap for one trial.

    `length_scale_m` is `h_obs`, the divisor of `r_optim` (Eq. 3). `validity` bounds
    `D_optim` (Eq. 4), None is two `length_scale_m`. `distance_to_observed` is the descent
    length to the map with the outlet sealed in and `distance_to_observed_raw` the same
    without it. Only the distance to the simulated network is computed here. Both supports
    are cut to the catchment, so a buffer cell that drains away never pollutes `D_so`. An
    empty simulated network gives the signed gap `-saturation_cap_m`, which keeps the sign
    structure a root search brackets on.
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
        raise _cannot_score(
            "the observed stream network holds no cell inside the catchment "
            f"({int(observed_mask.sum())} mapped on the mesh, {int(active.sum())} active, "
            f"{int(catchment_mask.sum())} in the catchment, "
            f"{int((observed_mask & catchment_mask).sum())} mapped inside it, "
            f"{int(support_os.sum())} left after the exclusions), "
            "check the CRS of the network and the outlet the catchment closed on"
        )

    weights = np.asarray(cell_area_m2, dtype=float).reshape(-1) if weighting == "area" else None
    distance_to_simulated = downslope_distance_to_mask(metric, simulated.network)

    so = _support_statistics(
        distance_to_observed, support_so, weights=weights, cap_m=saturation_cap_m
    )
    os_ = _support_statistics(
        distance_to_simulated, support_os, weights=weights, cap_m=saturation_cap_m
    )

    # Both weightings are always reported, since their gap measures what mesh refinement
    # does to the criterion.
    by_cell_so = mean_downslope_distance(
        distance_to_observed, support_so, saturation_cap_m=saturation_cap_m
    ).mean_m
    by_cell_os = mean_downslope_distance(
        distance_to_simulated, support_os, saturation_cap_m=saturation_cap_m
    ).mean_m
    areas = np.asarray(cell_area_m2, dtype=float).reshape(-1)
    by_area_so = mean_downslope_distance(
        distance_to_observed, support_so, weights=areas, saturation_cap_m=saturation_cap_m
    ).mean_m
    by_area_os = mean_downslope_distance(
        distance_to_simulated, support_os, weights=areas, saturation_cap_m=saturation_cap_m
    ).mean_m

    d_so = so["mean"]
    d_os = os_["mean"]
    status: Literal["ok", "empty_network"] = "ok"
    if simulated.n_network == 0 or not np.any(support_so):
        status = "empty_network"
        d_so = float("nan")
        signed_gap = -saturation_cap_m
        optimal = float("nan")
    else:
        signed_gap = float(d_so - d_os)
        optimal = 0.5 * float(d_so + d_os)

    n_support_so = max(so["n_support"], 1.0)
    n_support_os = max(os_["n_support"], 1.0)
    frac_unreachable_so = so["n_unreachable"] / n_support_so
    frac_unreachable_os = os_["n_unreachable"] / n_support_os
    r_optim = optimal / float(length_scale_m) if np.isfinite(optimal) else float("nan")
    bound = validity or ValidityLength(2.0 * float(length_scale_m), "auto")
    within = bool(np.isfinite(optimal) and optimal <= bound.length_m)

    # Share of the simulated support whose descent meets the target only at the sealed outlet.
    outlet_only = np.isinf(distance_to_observed_raw) & support_so
    frac_outlet = float(outlet_only.sum() / n_support_so)

    d_so_seepage_only = mean_downslope_distance(
        distance_to_observed,
        supports.seepage,
        weights=weights,
        saturation_cap_m=saturation_cap_m,
    ).mean_m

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
        "D_so_seepage_only": d_so_seepage_only,
        "D_so_median": so["median"],
        "D_so_p90": so["p90"],
        "D_so_top5_share": so["top5_share"],
        "D_os_median": os_["median"],
        "D_os_p90": os_["p90"],
        "D_os_top5_share": os_["top5_share"],
        "D_so_cell": by_cell_so,
        "D_so_area": by_area_so,
        "D_os_cell": by_cell_os,
        "D_os_area": by_area_os,
        "h_obs": float(length_scale_m),
        "L_cap": float(saturation_cap_m),
        "n_seepage": float(int(supports.seepage.sum())),
        "n_network_sim": float(so["n_support"]),
        "n_network_obs": float(os_["n_support"]),
        **supports.counts,
        "n_unreachable_so": so["n_unreachable"],
        "n_unreachable_os": os_["n_unreachable"],
        "frac_unreachable_so": frac_unreachable_so,
        "frac_unreachable_os": frac_unreachable_os,
        "beta_sim_continuity": simulated.continuity,
        "zero_fraction_so": so["zero_fraction"],
        "zero_fraction_os": os_["zero_fraction"],
        "frac_outlet_terminated": frac_outlet,
        "n_outlet_sealed": float(0.0 if observed_mask[outlet] else 1.0),
        **secondary_diagnostics(d_so=d_so, d_os=d_os, supports=supports, cell_area_m2=cell_area_m2),
    }
    return SeepageDistanceResult(signed_gap=signed_gap, status=status, components=components)


def score_on_geometry(
    simulated: SimulatedNetwork,
    geometry: NetworkGeometry,
    *,
    weighting: Weighting = "cell",
    validity_length_m: float | None = None,
) -> SeepageDistanceResult:
    """Score one simulated network against the map a geometry was built on.

    `validity_length_m` is the declared `validity_length` in metres, None for `"auto"`.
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
    """`weight * (D_so, D_os)`, the pair a block scores for one bound.

    `D_so` has no support when the network is empty, so it is rebuilt from `D_os` and the
    signed residual, and the pair cannot disagree with the residual the bracket closes on.
    """
    d_os = float(scored.components["D_os"])
    return [float(weight) * (d_os + float(scored.signed_gap)), float(weight) * d_os]


def with_suffix(components: dict[str, float], suffix: str) -> dict[str, float]:
    """The components renamed `<key><suffix>`."""
    return {f"{key}{suffix}": float(value) for key, value in components.items()}


# 4. The mapped network drawn from its heads.

_SAME_POINT_DECIMALS = 2
"""Two free ends closer than a centimetre are one source."""


def _points(values: np.ndarray, name: str) -> np.ndarray:
    array = np.asarray(values, dtype=float)
    if array.size == 0:
        return np.empty((0, 2), dtype=float)
    if array.ndim != 2 or array.shape[1] != 2:
        raise _bad_input(f"{name} has shape {array.shape}, expected (n, 2)")
    return array


@dataclass(frozen=True, slots=True)
class HeadCandidates:
    """The free ends of a mapped network, in the mesh CRS.

    `head_xy` holds each free end and `reach_end_xy` the other end of the merged reach it
    closes, row for row. `map_points_xy` samples the lines at a fixed step. `forced_cells`
    are mesh cells that are heads whatever the map says, the foot of each dam. `n_cut_ends`
    counts the free ends left out because the cut of the map made them.
    """

    head_xy: np.ndarray
    reach_end_xy: np.ndarray
    map_points_xy: np.ndarray
    forced_cells: np.ndarray = None  # type: ignore[assignment]
    n_cut_ends: int = 0

    def __post_init__(self) -> None:
        heads = _points(self.head_xy, "head_xy")
        ends = _points(self.reach_end_xy, "reach_end_xy")
        if heads.shape != ends.shape:
            raise _bad_input(
                f"head_xy {heads.shape} and reach_end_xy {ends.shape} must pair row for row"
            )
        object.__setattr__(self, "head_xy", heads)
        object.__setattr__(self, "reach_end_xy", ends)
        object.__setattr__(self, "map_points_xy", _points(self.map_points_xy, "map_points_xy"))
        forced = (
            np.empty(0, dtype=np.int64)
            if self.forced_cells is None
            else np.asarray(self.forced_cells, dtype=np.int64)
        )
        if forced.ndim != 1:
            raise _bad_input(f"forced_cells has shape {forced.shape}, expected one dimension")
        object.__setattr__(self, "forced_cells", np.unique(forced))

    @property
    def n_candidates(self) -> int:
        """How many free ends the map holds."""
        return int(self.head_xy.shape[0])


def concat_candidates(a: HeadCandidates, b: HeadCandidates) -> HeadCandidates:
    """The candidates of two maps together.

    The maximal map is traced from the heads of both maps. A source both maps draw is one
    head, so a permanent reach that starts where the full network does counts once.
    """
    head_xy = np.concatenate([a.head_xy, b.head_xy])
    reach_end_xy = np.concatenate([a.reach_end_xy, b.reach_end_xy])
    _, first = np.unique(np.round(head_xy, _SAME_POINT_DECIMALS), axis=0, return_index=True)
    keep = np.sort(first)
    return HeadCandidates(
        head_xy=head_xy[keep],
        reach_end_xy=reach_end_xy[keep],
        map_points_xy=np.concatenate([a.map_points_xy, b.map_points_xy]),
        forced_cells=np.concatenate([a.forced_cells, b.forced_cells]),
        n_cut_ends=a.n_cut_ends + b.n_cut_ends,
    )


@dataclass(frozen=True, slots=True)
class HeadsSettings:
    """Where a head may land: within a radius, on a cell draining enough."""

    snap_radius_m: float
    min_drained_area_m2: float


@dataclass(frozen=True, slots=True)
class HeadTrace:
    """The map drawn from its heads, and how each head landed.

    `traced` is the drawn map. `head_xy` are the candidates kept as heads and `head_cell`
    the cell each landed on, -1 when lost, with `snap_distance_m` the distance to its centre,
    NaN when lost. `forced_cell` are the forced cells traced, active and sorted.
    `near_map_share` is the share of traced cells within the radius of the map.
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
        """Heads with no landing cell within the radius."""
        return int(np.count_nonzero(self.head_cell < 0))


def head_indices(trace: HeadTrace) -> dict[str, float]:
    """The numbers a trial publishes about the heads."""
    landed = trace.snap_distance_m[np.isfinite(trace.snap_distance_m)]
    return {
        "n_heads": float(trace.head_cell.size),
        "n_heads_lost": float(trace.n_lost),
        "n_cut_ends": float(trace.n_cut_ends),
        "n_forced_heads": float(trace.forced_cell.size),
        "head_snap_p90_m": float(np.percentile(landed, 90.0)) if landed.size else float("nan"),
        "heads_trace_near_map_share": float(trace.near_map_share),
    }


def _window_area(tree: Any, drained: np.ndarray, points: np.ndarray, radius: float) -> np.ndarray:
    """The largest drained area within `radius` of each point.

    A point with no cell centre within the radius reads its nearest cell.
    """
    nearest = tree.query(points)[1]
    area = drained[nearest].astype(float)
    for row, cells in enumerate(tree.query_ball_point(points, r=radius)):
        if cells:
            area[row] = float(drained[cells].max())
    return area


def _land_heads(
    centres: np.ndarray, landing: np.ndarray, head_xy: np.ndarray, bound: float
) -> tuple[np.ndarray, np.ndarray]:
    """The nearest landing cell of each head and its distance, -1 and NaN when lost."""
    from scipy.spatial import cKDTree

    head_cell = np.full(head_xy.shape[0], -1, dtype=np.int64)
    snap_distance = np.full(head_xy.shape[0], np.nan, dtype=float)
    if landing.size:
        distance, slot = cKDTree(centres[landing]).query(head_xy, distance_upper_bound=bound)
        landed = np.isfinite(distance)
        head_cell[landed] = landing[slot[landed]]
        snap_distance[landed] = distance[landed]
    return head_cell, snap_distance


def _trace_down(downstream: np.ndarray, starts: list[int]) -> np.ndarray:
    """The cells met following the receivers from each start, as a mask."""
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
    """Draw the map from its heads down `metric.graph`.

    A free end is kept as a head when the largest drained area within `snap_radius_m` of it
    does not exceed the same window at its reach end. A tie keeps it. Each head lands on the
    nearest active cell draining at least `min_drained_area_m2` within the radius, else it is
    lost. The trace follows the receivers from every landing cell and every forced cell until
    the descent ends or meets a traced cell, and does not stop at the outlet. A forced cell
    off the active graph is dropped.
    """
    from scipy.spatial import cKDTree

    graph = metric.graph
    areas = np.asarray(cell_area_m2, dtype=float).reshape(-1)
    accumulated = accumulate_on_downhill_graph(graph, np.where(np.isfinite(areas), areas, 0.0))
    usable = np.flatnonzero(graph.active & np.isfinite(accumulated))
    radius = float(settings.snap_radius_m)
    # cKDTree keeps a neighbour strictly closer than its bound and the window keeps one at
    # the radius itself, so the bound is nudged to include it.
    bound = float(np.nextafter(radius, np.inf))
    threshold = float(settings.min_drained_area_m2)
    n_candidates = candidates.n_candidates

    def refuse(reason: str) -> TerrainError:
        return _cannot_score(
            f"the mapped network draws no stream from its heads, {reason} "
            f"({n_candidates} free end(s) examined, snap radius {radius:g} m, minimum drained "
            f"area {threshold / 1.0e6:g} km2), widen the radius, lower the drained area or "
            "draw the map by 'crossing'"
        )

    if n_candidates == 0 or usable.size == 0:
        raise refuse(
            "the map holds no free end on an active cell"
            + (f", {candidates.n_cut_ends} more made by its cut" if candidates.n_cut_ends else "")
        )
    centres = np.asarray(metric.centroids, dtype=float)[:, :2]
    tree = cKDTree(centres[usable])
    head_area = _window_area(tree, accumulated[usable], candidates.head_xy, radius)
    end_area = _window_area(tree, accumulated[usable], candidates.reach_end_xy, radius)
    head_xy = candidates.head_xy[head_area <= end_area]
    if head_xy.shape[0] == 0:
        raise refuse("every free end drains more than the other end of its reach")
    landing = usable[accumulated[usable] >= threshold]
    head_cell, snap_distance = _land_heads(centres, landing, head_xy, bound)
    if not np.any(head_cell >= 0):
        raise refuse(f"every one of the {head_xy.shape[0]} head(s) is lost")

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
        n_candidates=n_candidates,
        near_map_share=near_share,
        settings=settings,
        n_cut_ends=candidates.n_cut_ends,
    )
