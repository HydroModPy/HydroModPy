"""Receiver graphs on a mesh, downslope distances and routing of a per-cell release.

A mesh is read as arrays: vertices, face-node connectivity padded with -1 and one centre
per cell. The steepest-descent receiver graph, the length of each link and the order of
the cells (donors before receivers) are static for one surface, so one `DownslopeMetric`
serves every routed quantity and every calibration trial.

The distance from a cell is the length of its descent path down to the first cell of a
target mask, centroid to centroid. It is a quasi-metric: `d(a, b)` and `d(b, a)` differ.

Routing sums a per-cell release downstream. At the outlet of a catchment the routed value
is the sum over the catchment, by construction.
"""

from __future__ import annotations

import warnings
from dataclasses import dataclass

import numpy as np

from hydromodpy.errors import TerrainError

OUTLET_SNAP_RINGS = 2
"""Rings of neighbours the outlet may move across to reach the most drained cell. Two
cells is the `SnapPourPoints` distance of the paper, a five-by-five window on a quad mesh."""

DRAINABLE_SHARE_FLOOR = 0.90
"""Below this share the graph and the delineated catchment describe different drainage."""


def _bad_input(message: str) -> TerrainError:
    return TerrainError(message, code="E1003")


def _rows_of(connectivity: np.ndarray, n_cells: int | None = None) -> np.ndarray:
    rows = np.asarray(connectivity, dtype=int)
    if rows.ndim == 1:
        rows = rows.reshape(1, -1)
    return rows if n_cells is None else rows[:n_cells]


# The mesh as arrays.


def cell_adjacency_from_face_connectivity(
    face_node_connectivity: np.ndarray, *, n_cells: int | None = None
) -> list[set[int]]:
    """Cell neighbours across a shared face, from the padded face-node connectivity."""
    connectivity = _rows_of(face_node_connectivity)
    n_cells_int = int(n_cells or connectivity.shape[0])
    adjacency: list[set[int]] = [set() for _ in range(n_cells_int)]
    edge_owners: dict[tuple[int, int], list[int]] = {}

    for cell_id, row in enumerate(connectivity[:n_cells_int]):
        nodes = [int(node) for node in row.reshape(-1) if int(node) >= 0]
        if len(nodes) < 2:
            continue
        for node_index, node_a in enumerate(nodes):
            node_b = nodes[(node_index + 1) % len(nodes)]
            if node_a == node_b:
                continue
            edge = tuple(sorted((node_a, node_b)))
            owners = edge_owners.setdefault(edge, [])
            for owner in owners:
                if owner == cell_id:
                    continue
                adjacency[cell_id].add(owner)
                adjacency[owner].add(cell_id)
            if cell_id not in owners:
                owners.append(cell_id)
    return adjacency


def faces_are_all_quadrilaterals(face_node_connectivity: np.ndarray, *, n_cells: int) -> bool:
    """Whether every face of the mesh has exactly four nodes."""
    rows = _rows_of(face_node_connectivity, n_cells)
    return bool(rows.size) and bool(np.all((rows >= 0).sum(axis=1) == 4))


def shared_node_adjacency(face_node_connectivity: np.ndarray, *, n_cells: int) -> list[set[int]]:
    """Cell neighbours across a shared node: the eight D8 neighbours of a quad mesh."""
    rows = _rows_of(face_node_connectivity, n_cells)
    nodes_per_face = (rows >= 0).sum(axis=1)
    if not np.all(nodes_per_face == 4):
        raise _bad_input(
            f"{int(np.sum(nodes_per_face != 4))} of {rows.shape[0]} faces do not have four "
            "nodes, so no diagonal exists: ask for shared faces, or use a quad mesh"
        )
    cells = np.repeat(np.arange(rows.shape[0], dtype=int), rows.shape[1])
    nodes = rows.reshape(-1)
    keep = nodes >= 0
    cells = cells[keep]
    nodes = nodes[keep]
    order = np.argsort(nodes, kind="stable")
    cells = cells[order]
    nodes = nodes[order]

    adjacency: list[set[int]] = [set() for _ in range(n_cells)]
    for group in np.split(cells, np.flatnonzero(np.diff(nodes)) + 1):
        incident = group.tolist()
        for position, cell_id in enumerate(incident):
            for other in incident[position + 1 :]:
                adjacency[cell_id].add(other)
                adjacency[other].add(cell_id)
    return adjacency


def resolve_diagonal_neighbors(
    face_node_connectivity: np.ndarray, *, n_cells: int, requested: bool
) -> bool:
    """The neighbourhood a descent can use: D8 only where every face is a quadrilateral.

    On a Voronoi dual a node is shared by three cells that already pair across faces. On a
    triangle mesh pairing by node gives about twelve neighbours with no grid direction.
    So a request for D8 falls back to shared faces there, without a refusal.
    """
    if not requested:
        return False
    return faces_are_all_quadrilaterals(face_node_connectivity, n_cells=n_cells)


def domain_edge_cells(face_node_connectivity: np.ndarray, active: np.ndarray) -> np.ndarray:
    """Active cells holding a face edge that no other active cell shares: the domain rim.

    Read off the mesh and not off the neighbour count, since a Voronoi dual carries every
    degree from three upwards in its interior.
    """
    selected = np.asarray(active, dtype=bool).reshape(-1)
    rows = np.asarray(face_node_connectivity, dtype=np.int64)
    if rows.ndim == 1:
        rows = rows.reshape(1, -1)
    rows = rows[: selected.size]
    present = rows >= 0
    # Compact the nodes of each face to the front, keeping the ring order, so the node
    # that follows slot j is slot (j + 1) modulo the face arity.
    ring = np.take_along_axis(rows, np.argsort(~present, axis=1, kind="stable"), axis=1)
    arity = present.sum(axis=1)
    slots = np.arange(rows.shape[1])
    following = np.take_along_axis(
        ring, np.mod(slots[None, :] + 1, np.maximum(arity, 1)[:, None]), axis=1
    )
    low = np.minimum(ring, following)
    high = np.maximum(ring, following)
    drawn = (slots[None, :] < arity[:, None]) & selected[:, None] & (low != high)
    key = low * (int(rows.max(initial=0)) + 1) + high
    _, inverse, counts = np.unique(key[drawn], return_inverse=True, return_counts=True)
    shared = np.zeros(key.shape, dtype=bool)
    shared[drawn] = counts[inverse] > 1
    return selected & (drawn & ~shared).any(axis=1)


def cell_centroids_from_mesh(
    vertices: np.ndarray, face_node_connectivity: np.ndarray
) -> np.ndarray:
    """One XY centroid (mean of the vertices) per mesh face."""
    points = np.asarray(vertices, dtype=float)
    connectivity = _rows_of(face_node_connectivity)
    valid = (connectivity >= 0) & (connectivity < points.shape[0])
    safe = np.where(valid, connectivity, 0)
    xy = points[safe, :2]
    finite = np.isfinite(xy) & valid[:, :, None]
    sums = np.where(finite, xy, 0.0).sum(axis=1)
    counts = finite.sum(axis=1)
    return np.where(counts > 0, sums / np.maximum(counts, 1), np.nan).astype("float64")


# The receiver graph.


@dataclass(frozen=True)
class DownhillGraph:
    """Steepest-descent receiver graph over a mesh surface.

    `downstream` maps a cell to its receiver (-1 at an outlet or off the graph), `order`
    lists the active cells by descending elevation and `active` flags the routable cells.
    """

    downstream: np.ndarray
    order: np.ndarray
    active: np.ndarray


def build_downhill_graph(
    reference_values: np.ndarray,
    face_node_connectivity: np.ndarray,
    *,
    centroids: np.ndarray,
    inactive_mask: np.ndarray | None = None,
    adjacency: list[set[int]] | None = None,
) -> DownhillGraph:
    """Build the steepest-descent receiver graph of a static surface.

    `centroids` are the points the values were sampled at: a drop is divided by the
    distance between them, so on a Voronoi dual it is the slope between generator seeds.
    `adjacency` replaces the shared-face neighbours.
    """
    reference = np.asarray(reference_values, dtype=float).reshape(-1)
    n_cells = int(reference.size)
    if inactive_mask is None:
        inactive = np.zeros(n_cells, dtype=bool)
    else:
        inactive = np.asarray(inactive_mask, dtype=bool).reshape(-1)
        if inactive.size != n_cells:
            raise _bad_input(f"inactive_mask holds {inactive.size} cells, the surface {n_cells}")
    if adjacency is not None and len(adjacency) != n_cells:
        raise _bad_input(f"adjacency holds {len(adjacency)} cells, the surface {n_cells}")
    points = np.asarray(centroids, dtype=float)
    if points.shape != (n_cells, 2):
        raise _bad_input(
            f"centroids have shape {points.shape}, expected ({n_cells}, 2): one point per cell"
        )

    active = (~inactive) & np.isfinite(reference)
    downstream = np.full(n_cells, -1, dtype=int)
    if not np.any(active):
        return DownhillGraph(downstream=downstream, order=np.empty(0, dtype=int), active=active)

    if adjacency is None:
        adjacency = cell_adjacency_from_face_connectivity(face_node_connectivity, n_cells=n_cells)
    max_degree = max((len(cells) for cells in adjacency), default=0)
    neighbors = np.full((n_cells, max(max_degree, 1)), -1, dtype=int)
    for cell_id, cells in enumerate(adjacency):
        if cells:
            neighbors[cell_id, : len(cells)] = sorted(cells)

    ref_active = reference[active]
    ref_range = float(np.nanmax(ref_active) - np.nanmin(ref_active))
    tolerance = max(1.0e-9, 1.0e-9 * max(abs(ref_range), 1.0))

    clipped = np.clip(neighbors, 0, n_cells - 1)
    valid = (neighbors >= 0) & active[clipped] & active[:, None]
    drop = reference[:, None] - reference[clipped]
    valid &= np.isfinite(drop) & (drop > tolerance)
    pair_finite = np.isfinite(points).all(axis=1)[:, None] & np.isfinite(points[clipped]).all(
        axis=2
    )
    delta = points[:, None, :] - points[clipped]
    distance = np.maximum(np.hypot(delta[..., 0], delta[..., 1]), 1.0e-12)
    score = np.where(pair_finite, drop / distance, drop)
    score = np.where(valid, score, -np.inf)
    best = np.argmax(score, axis=1)
    rows = np.arange(n_cells)
    has_receiver = score[rows, best] > 0.0
    downstream[has_receiver] = neighbors[rows, best][has_receiver]

    order_all = np.argsort(np.where(active, reference, -np.inf).astype(float, copy=False))[::-1]
    order = order_all[active[order_all]]
    return DownhillGraph(downstream=downstream, order=order, active=active)


def accumulate_on_downhill_graph(graph: DownhillGraph, local_values: np.ndarray) -> np.ndarray:
    """Sum the positive sources of each cell along its receivers.

    A `(n_cells,)` field or a `(time, n_cells)` stack: the graph is walked once with the
    time steps carried as vectors. Off the graph the result is NaN.
    """
    local = np.asarray(local_values, dtype=float)
    single = local.ndim == 1
    stack = local.reshape(1, -1) if single else local
    n_cells = int(graph.active.size)
    if stack.ndim != 2 or stack.shape[1] != n_cells:
        raise _bad_input(f"local_values has shape {local.shape}, expected {n_cells} cells")
    if not np.any(graph.active):
        out = np.zeros(stack.shape, dtype="float64")
        return out[0] if single else out

    accumulated = np.where(
        graph.active[None, :] & np.isfinite(stack), np.maximum(stack, 0.0), 0.0
    ).astype("float64", copy=False)
    downstream = graph.downstream
    for cell_id in graph.order.tolist():
        target = int(downstream[cell_id])
        if target >= 0:
            accumulated[:, target] += accumulated[:, cell_id]
    accumulated[:, ~graph.active] = np.nan
    return accumulated[0] if single else accumulated


# The metric: the graph and the length of its links.


@dataclass(frozen=True)
class DownslopeMetric:
    """The receiver graph, the centroid-to-centroid length of each link and the centroids.

    `diagonal_neighbors` is the neighbourhood the graph was built on.
    """

    graph: DownhillGraph
    edge_length: np.ndarray
    centroids: np.ndarray
    diagonal_neighbors: bool


def build_downslope_metric(
    reference_values: np.ndarray,
    face_node_connectivity: np.ndarray,
    *,
    centroids: np.ndarray,
    inactive_mask: np.ndarray | None = None,
    diagonal_neighbors: bool = True,
    adjacency: list[set[int]] | None = None,
) -> DownslopeMetric:
    """Build the receiver graph of a surface and the length of each of its links.

    A diagonal step on a square grid is `sqrt(2)` cells long, and the receiver is the
    steepest drop per metre. A caller that passes its own `adjacency` has already chosen
    the neighbourhood, and the flag is recorded as given.
    """
    reference = np.asarray(reference_values, dtype=float).reshape(-1)
    n_cells = int(reference.size)
    points = np.asarray(centroids, dtype=float)
    if points.shape != (n_cells, 2):
        raise _bad_input(
            f"centroids have shape {points.shape}, expected ({n_cells}, 2): one point per cell"
        )
    if adjacency is None:
        diagonal_neighbors = resolve_diagonal_neighbors(
            face_node_connectivity, n_cells=n_cells, requested=bool(diagonal_neighbors)
        )
        if diagonal_neighbors:
            adjacency = shared_node_adjacency(face_node_connectivity, n_cells=n_cells)

    graph = build_downhill_graph(
        reference,
        face_node_connectivity,
        centroids=points,
        inactive_mask=inactive_mask,
        adjacency=adjacency,
    )
    has_receiver = graph.downstream >= 0
    edge_length = np.full(n_cells, np.nan, dtype="float64")
    if np.any(has_receiver):
        delta = points[has_receiver] - points[graph.downstream[has_receiver]]
        edge_length[has_receiver] = np.hypot(delta[:, 0], delta[:, 1])
    degenerate = has_receiver & ~np.isfinite(edge_length)
    if np.any(degenerate):
        raise TerrainError(
            f"{int(degenerate.sum())} routed cells have a non-finite centroid distance, "
            "so no length can be measured: repair the mesh geometry",
            code="E1002",
        )
    return DownslopeMetric(
        graph=graph,
        edge_length=edge_length,
        centroids=points,
        diagonal_neighbors=bool(diagonal_neighbors),
    )


# Downslope distances.


@dataclass(frozen=True, slots=True)
class DownslopeDistanceSummary:
    """Statistics of one distance field over a support.

    `n_support` splits into `n_reached` (the descent met the target), `n_unreachable` (it
    ended without one) and `n_undefined` (the cell is off the active surface).
    """

    mean_m: float
    max_m: float
    n_support: int
    n_reached: int
    n_unreachable: int
    n_undefined: int


def downslope_distance_to_mask(metric: DownslopeMetric, target_mask: np.ndarray) -> np.ndarray:
    """Path length down to the first target cell, per cell.

    0 on the target cells, a finite length where the descent reaches one, inf where it
    ends without one, NaN off the active surface. An empty target gives all inf.
    """
    graph = metric.graph
    active = graph.active
    n_cells = int(active.size)
    target = np.asarray(target_mask, dtype=bool).reshape(-1)
    if target.size != n_cells:
        raise _bad_input(f"target_mask holds {target.size} cells, the graph {n_cells}")

    distance = np.full(n_cells, np.inf, dtype="float64")
    distance[~active] = np.nan
    is_target = target & active
    distance[is_target] = 0.0

    downstream = graph.downstream
    edge_length = metric.edge_length
    # Ascending elevation: a receiver is final before its donors, so one pass is enough
    # and an infinite distance propagates on its own.
    for cell_id in graph.order[::-1].tolist():
        if is_target[cell_id]:
            continue
        receiver = int(downstream[cell_id])
        if receiver < 0:
            continue
        distance[cell_id] = edge_length[cell_id] + distance[receiver]
    return distance


def mean_downslope_distance(
    distance: np.ndarray,
    support_mask: np.ndarray,
    *,
    weights: np.ndarray | None = None,
    saturation_cap_m: float | None = None,
) -> DownslopeDistanceSummary:
    """Weighted mean of a distance field over a support, with infinite capping.

    Unreachable cells take `saturation_cap_m` when it is given. Without a cap they keep
    their infinite value and the mean is infinite: they are never dropped, since a set
    that moves with the calibrated parameter would make two trials incomparable.
    """
    values = np.asarray(distance, dtype=float).reshape(-1)
    support = np.asarray(support_mask, dtype=bool).reshape(-1)
    if support.size != values.size:
        raise _bad_input(f"support_mask holds {support.size} cells, the distance {values.size}")
    all_weights = None
    if weights is not None:
        all_weights = np.asarray(weights, dtype=float).reshape(-1)
        if all_weights.size != values.size:
            raise _bad_input(f"weights hold {all_weights.size} cells, the distance {values.size}")

    undefined = support & np.isnan(values)
    unreachable = support & np.isinf(values)
    reached = support & np.isfinite(values)
    scored = reached | unreachable

    capped = values
    if saturation_cap_m is not None:
        cap = float(saturation_cap_m)
        if not np.isfinite(cap) or cap < 0.0:
            raise _bad_input(f"saturation_cap_m is {cap}, it must be finite and positive")
        capped = np.where(unreachable, cap, values)

    if not np.any(scored):
        mean_m = float("nan")
        max_m = float("nan")
    else:
        scored_values = capped[scored]
        if all_weights is None:
            scored_weights = np.ones(scored_values.size, dtype="float64")
        else:
            scored_weights = all_weights[scored]
            if not np.all(np.isfinite(scored_weights)) or np.any(scored_weights <= 0.0):
                raise _bad_input(
                    "weights must be finite and strictly positive over the support, "
                    "a zero weight on an unreachable cell would return NaN"
                )
        mean_m = float(np.average(scored_values, weights=scored_weights))
        max_m = float(scored_values.max())

    return DownslopeDistanceSummary(
        mean_m=mean_m,
        max_m=max_m,
        n_support=int(support.sum()),
        n_reached=int(reached.sum()),
        n_unreachable=int(unreachable.sum()),
        n_undefined=int(undefined.sum()),
    )


def longest_descent_length(
    metric: DownslopeMetric, outlet_mask: np.ndarray, *, within: np.ndarray | None = None
) -> float:
    """Longest finite descent to the outlet: the saturation cap of a catchment.

    `within` restricts the maximum to a catchment. A caller that measures on a catchment
    must pass it, or the cap follows the domain buffer and not the basin.
    """
    distance = downslope_distance_to_mask(metric, outlet_mask)
    finite = np.isfinite(distance)
    if within is not None:
        finite = finite & np.asarray(within, dtype=bool).reshape(-1)
    if not np.any(finite):
        raise _bad_input(
            "no cell descends to the outlet mask inside the support: check that the mask is "
            "not empty, that it holds active cells and that they are reached"
        )
    return float(distance[finite].max())


def _rings_around(start: int, adjacency: list[set[int]], rings: int) -> np.ndarray:
    """`start` and every cell at most `rings` neighbour steps from it, sorted."""
    reached = {int(start)}
    frontier = {int(start)}
    for _ in range(int(rings)):
        frontier = {int(n) for cell in frontier for n in adjacency[cell]} - reached
        reached |= frontier
    return np.fromiter(sorted(reached), dtype=int)


def resolve_outlet(
    metric: DownslopeMetric,
    *,
    within: np.ndarray | None = None,
    near: tuple[float, float] | None = None,
    adjacency: list[set[int]] | None = None,
    rings: int = OUTLET_SNAP_RINGS,
    cell_area_m2: np.ndarray | None = None,
) -> int:
    """The closing cell of the catchment: the most drained one.

    With `near`, the search starts at the active cell whose centre is nearest to the
    point and keeps the most drained cell within `rings` neighbour steps on `adjacency`
    (the rule of `SnapPourPoints`). With `within` too, only the cells of the catchment
    in that window count. Without `near`, `within` restricts the search to a catchment,
    and without either the largest basin of the mesh wins. `cell_area_m2` weighs the
    accumulation, the cell count is used without it.
    """
    graph = metric.graph
    active = graph.active
    weights = (
        np.ones(active.size)
        if cell_area_m2 is None
        else np.asarray(cell_area_m2, dtype=float).reshape(-1)
    )
    accumulated = accumulate_on_downhill_graph(graph, weights)
    candidates = active & np.isfinite(accumulated)
    if not np.any(candidates):
        raise _bad_input("the mesh holds no active cell to close the catchment on")
    if near is not None:
        if adjacency is None:
            raise _bad_input("snapping the outlet needs the adjacency the metric descends")
        point = np.asarray(near, dtype=float).reshape(2)
        offset = metric.centroids - point[None, :]
        gap = np.where(candidates, np.hypot(offset[:, 0], offset[:, 1]), np.inf)
        window = np.zeros(active.size, dtype=bool)
        window[_rings_around(int(np.argmin(gap)), adjacency, rings)] = True
        candidates &= window
        if within is not None and np.any(candidates & within):
            candidates &= np.asarray(within, dtype=bool).reshape(-1)
    elif within is not None:
        candidates &= np.asarray(within, dtype=bool).reshape(-1)
        if not np.any(candidates):
            raise _bad_input("the catchment holds no active cell to close on")
    scored = np.where(candidates, accumulated, -np.inf)
    return int(np.argmax(scored))


# Routing a release.


@dataclass(frozen=True, slots=True, eq=False)
class UpstreamArea:
    """The area each cell drains (m2) and the largest of them over the catchment area.

    `largest_drainable_share` is None for a catchment of no area, and one where the graph
    drains the catchment.
    """

    m2: np.ndarray
    largest_drainable_share: float | None


def route_release_to_discharge(
    release: np.ndarray, graph: DownhillGraph, *, catchment_mask: np.ndarray
) -> np.ndarray:
    """Accumulate a per-cell release downstream and return it per cell.

    `release` is `(n_times, n_cells)` or `(n_cells,)`. The cells outside `catchment_mask`
    are zeroed before routing, since a mesh on a buffered box takes in the neighbouring
    basins that drain into it.
    """
    values = np.asarray(release, dtype=float)
    single = values.ndim == 1
    stack = values.reshape(1, -1) if single else values
    mask = np.asarray(catchment_mask, dtype=bool).reshape(-1)
    if mask.size != stack.shape[1]:
        raise _bad_input(
            f"the catchment mask holds {mask.size} cells and the release {stack.shape[1]}"
        )
    if not mask.any():
        raise _bad_input("the catchment mask of a per-cell discharge holds no cell")

    inside = np.where(mask[None, :], np.nan_to_num(stack, nan=0.0), 0.0)
    accumulated = accumulate_on_downhill_graph(graph, inside)
    accumulated = np.nan_to_num(accumulated, nan=0.0)
    return accumulated[0] if single else accumulated


def upstream_area(
    cell_area_m2: np.ndarray, graph: DownhillGraph, *, catchment_mask: np.ndarray
) -> UpstreamArea:
    """The area drained by each cell, with the share of the catchment the graph drains.

    The areas accumulate on the same graph as the release, so the runoff a gauge sees is
    the runoff over exactly the cells whose release it also sees.
    """
    areas = np.asarray(cell_area_m2, dtype=float).reshape(-1)
    accumulated = route_release_to_discharge(areas, graph, catchment_mask=catchment_mask)
    return UpstreamArea(
        m2=accumulated,
        largest_drainable_share=largest_drainable_share(areas, accumulated, catchment_mask),
    )


def largest_drainable_share(
    areas: np.ndarray, accumulated: np.ndarray, catchment_mask: np.ndarray
) -> float | None:
    """The largest accumulation over the catchment area it should equal, None without area.

    It is one on the basin of the descent by construction. Far below one, the graph and the
    delineation describe different drainage, a warning says so and the share is returned.
    """
    mask = np.asarray(catchment_mask, dtype=bool).reshape(-1)
    catchment_m2 = float(areas[mask].sum()) if mask.any() else 0.0
    largest_m2 = float(np.nanmax(accumulated)) if accumulated.size else 0.0
    if catchment_m2 <= 0.0:
        return None
    ratio = largest_m2 / catchment_m2
    if ratio < DRAINABLE_SHARE_FLOOR:
        warnings.warn(
            f"the most drained cell drains {largest_m2 / 1e6:.3f} km2 of the "
            f"{catchment_m2 / 1e6:.3f} km2 catchment ({100.0 * ratio:.1f}%), so a discharge "
            "read at any cell of this graph is meaningless: build the graph on the catchment",
            UserWarning,
            stacklevel=2,
        )
    return ratio
