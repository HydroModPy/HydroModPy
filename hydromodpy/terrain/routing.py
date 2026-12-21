"""Receiver graphs on a mesh, downslope distances and routing of a per-cell release.

A mesh is read as arrays: vertices, face-node connectivity padded with -1, one centre per
cell. The receiver of a cell is its neighbour with the steepest drop per metre, the
steepest-descent D8 rule of O'Callaghan and Mark (1984), generalised to any cell arity;
on a regular grid with diagonal neighbours allowed it is the D8 flow direction, and a
cell with no strictly lower neighbour is an outlet at the domain edge. The receiver
graph, the link lengths and the donors-first order are static for one surface, so one
`DownslopeMetric` serves every routed quantity. The downslope distance is the length of
the descent path to the first cell of a target mask; routing sums a per-cell release
downstream, so at the outlet of a catchment it is the sum over the catchment.
"""

from __future__ import annotations

import warnings
from dataclasses import dataclass

import numpy as np

from hydromodpy.errors import TerrainError

# Rings of neighbours the outlet may move across to reach the most drained cell: the
# `SnapPourPoints` distance, a five-by-five window on a quad mesh.
OUTLET_SNAP_RINGS = 2
# Below this share of the catchment area drained by the graph, a discharge read on the
# graph is meaningless and a warning says so.
DRAINABLE_SHARE_FLOOR = 0.90


def _bad_input(message: str) -> TerrainError:
    return TerrainError(message, code="E1003")


def descent_tolerance(span: float) -> float:
    """The smallest drop between two cells the receiver graph counts as a descent, in the
    unit of the surface. It scales with the relief, so a mountain DEM does not route on
    float noise, with an absolute floor for a flat surface."""
    return max(1.0e-9, 1.0e-9 * max(abs(float(span)), 1.0))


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
    n = int(n_cells or connectivity.shape[0])
    adjacency: list[set[int]] = [set() for _ in range(n)]
    owners: dict[tuple[int, int], list[int]] = {}
    for cell_id, row in enumerate(connectivity[:n]):
        nodes = [int(node) for node in row.reshape(-1) if int(node) >= 0]
        for node_a, node_b in zip(nodes, nodes[1:] + nodes[:1], strict=False):
            if node_a == node_b:
                continue
            edge = (node_a, node_b) if node_a < node_b else (node_b, node_a)
            cells = owners.setdefault(edge, [])
            for other in cells:
                if other != cell_id:
                    adjacency[cell_id].add(other)
                    adjacency[other].add(cell_id)
            if cell_id not in cells:
                cells.append(cell_id)
    return adjacency


def shared_node_adjacency(face_node_connectivity: np.ndarray, *, n_cells: int) -> list[set[int]]:
    """Cell neighbours across a shared node: the eight D8 neighbours of a quad mesh."""
    rows = _rows_of(face_node_connectivity, n_cells)
    if not np.all((rows >= 0).sum(axis=1) == 4):
        bad = int(np.sum((rows >= 0).sum(axis=1) != 4))
        raise _bad_input(
            f"{bad} of {rows.shape[0]} faces do not have four nodes, so no diagonal "
            "exists: ask for shared faces, or use a quad mesh"
        )
    cells = np.repeat(np.arange(rows.shape[0], dtype=int), rows.shape[1])
    nodes = rows.reshape(-1)
    keep = nodes >= 0
    order = np.argsort(nodes[keep], kind="stable")
    cells, nodes = cells[keep][order], nodes[keep][order]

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
    Elsewhere (Voronoi dual, triangle mesh) a request for D8 falls back to shared faces,
    without a refusal."""
    if not requested:
        return False
    rows = _rows_of(face_node_connectivity, n_cells)
    return bool(rows.size) and bool(np.all((rows >= 0).sum(axis=1) == 4))


def domain_edge_cells(face_node_connectivity: np.ndarray, active: np.ndarray) -> np.ndarray:
    """Active cells holding a face edge no other active cell shares: the domain rim, read
    off the mesh and not off the neighbour count (a Voronoi dual carries every degree from
    three upwards in its interior)."""
    selected = np.asarray(active, dtype=bool).reshape(-1)
    rows = _rows_of(face_node_connectivity)[: selected.size]
    present = rows >= 0
    # Compact the nodes of each face to the front, keeping the ring order, so the node
    # after slot j is slot (j + 1) modulo the face arity.
    ring = np.take_along_axis(rows, np.argsort(~present, axis=1, kind="stable"), axis=1)
    arity = present.sum(axis=1)
    slots = np.arange(rows.shape[1])
    following = np.take_along_axis(
        ring, np.mod(slots[None, :] + 1, np.maximum(arity, 1)[:, None]), axis=1
    )
    low, high = np.minimum(ring, following), np.maximum(ring, following)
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
    xy = points[np.where(valid, connectivity, 0), :2]
    finite = np.isfinite(xy) & valid[:, :, None]
    sums = np.where(finite, xy, 0.0).sum(axis=1)
    counts = finite.sum(axis=1)
    return np.where(counts > 0, sums / np.maximum(counts, 1), np.nan)


# The receiver graph.


@dataclass(frozen=True)
class DownhillGraph:
    """Steepest-descent receiver graph: `downstream` maps a cell to its receiver (-1 at
    an outlet or off the graph), `order` lists the active cells donors first, `active`
    flags the routable cells."""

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
    """The steepest-descent receiver graph of a static surface: the neighbour with the
    steepest drop per metre (drop over centroid distance), ties to the lowest cell id.
    `adjacency` replaces the shared-face neighbours; a cell with no strictly lower
    neighbour is an outlet."""
    reference = np.asarray(reference_values, dtype=float).reshape(-1)
    n_cells = int(reference.size)
    inactive = (
        np.zeros(n_cells, dtype=bool)
        if inactive_mask is None
        else np.asarray(inactive_mask, dtype=bool).reshape(-1)
    )
    if inactive.size != n_cells:
        raise _bad_input(f"inactive_mask holds {inactive.size} cells, the surface {n_cells}")
    points = np.asarray(centroids, dtype=float)
    if points.shape != (n_cells, 2):
        raise _bad_input(f"centroids have shape {points.shape}, expected ({n_cells}, 2)")
    if adjacency is None:
        adjacency = cell_adjacency_from_face_connectivity(face_node_connectivity, n_cells=n_cells)
    if len(adjacency) != n_cells:
        raise _bad_input(f"adjacency holds {len(adjacency)} cells, the surface {n_cells}")

    active = (~inactive) & np.isfinite(reference)
    downstream = np.full(n_cells, -1, dtype=int)
    if np.any(active):
        span = float(np.nanmax(reference[active]) - np.nanmin(reference[active]))
        tolerance = descent_tolerance(span)
        for cell in np.flatnonzero(active).tolist():
            best_score, best = 0.0, -1
            for other in sorted(adjacency[cell]):
                if not active[other]:
                    continue
                drop = reference[cell] - reference[other]
                if not np.isfinite(drop) or drop <= tolerance:
                    continue
                delta = points[cell] - points[other]
                distance = float(np.hypot(delta[0], delta[1]))
                score = drop / distance if np.isfinite(distance) and distance > 0.0 else drop
                if score > best_score:
                    best_score, best = score, other
            downstream[cell] = best
    order_all = np.argsort(np.where(active, reference, -np.inf))[::-1]
    return DownhillGraph(downstream=downstream, order=order_all[active[order_all]], active=active)


def accumulate_on_downhill_graph(graph: DownhillGraph, local_values: np.ndarray) -> np.ndarray:
    """Sum the positive sources of each cell along its receivers, one `(n_cells,)` field
    or `(time, n_cells)` stack at a time. Off the graph the result is NaN."""
    local = np.asarray(local_values, dtype=float)
    single = local.ndim == 1
    stack = local.reshape(1, -1) if single else local
    n_cells = int(graph.active.size)
    if stack.ndim != 2 or stack.shape[1] != n_cells:
        raise _bad_input(f"local_values has shape {local.shape}, expected {n_cells} cells")
    accumulated = np.where(graph.active[None, :] & np.isfinite(stack), np.maximum(stack, 0.0), 0.0)
    for cell_id in graph.order.tolist():
        target = int(graph.downstream[cell_id])
        if target >= 0:
            accumulated[:, target] += accumulated[:, cell_id]
    accumulated[:, ~graph.active] = np.nan
    return accumulated[0] if single else accumulated


# The metric: the graph and the length of its links.


@dataclass(frozen=True)
class DownslopeMetric:
    """The receiver graph, the centroid-to-centroid length of each link, the centroids and
    the neighbourhood the graph was built on (`diagonal_neighbors`)."""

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
    """The receiver graph of a surface and the length of each of its links. A caller that
    passes its own `adjacency` has already chosen the neighbourhood."""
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
    """Statistics of a distance field over a support: `n_support` splits into `n_reached`
    (the descent met the target), `n_unreachable` and `n_undefined` (off the surface)."""

    mean_m: float
    max_m: float
    n_support: int
    n_reached: int
    n_unreachable: int
    n_undefined: int


def downslope_distance_to_mask(metric: DownslopeMetric, target_mask: np.ndarray) -> np.ndarray:
    """Path length down to the first target cell: 0 on the target, finite where the
    descent reaches one, inf where it ends without one, NaN off the active surface."""
    graph = metric.graph
    n_cells = int(graph.active.size)
    target = np.asarray(target_mask, dtype=bool).reshape(-1)
    if target.size != n_cells:
        raise _bad_input(f"target_mask holds {target.size} cells, the graph {n_cells}")

    distance = np.full(n_cells, np.inf, dtype="float64")
    distance[~graph.active] = np.nan
    is_target = target & graph.active
    distance[is_target] = 0.0
    # Ascending elevation: a receiver is settled before its donors, so one pass is enough.
    for cell_id in graph.order[::-1].tolist():
        if is_target[cell_id]:
            continue
        receiver = int(graph.downstream[cell_id])
        if receiver >= 0:
            distance[cell_id] = metric.edge_length[cell_id] + distance[receiver]
    return distance


def mean_downslope_distance(
    distance: np.ndarray,
    support_mask: np.ndarray,
    *,
    weights: np.ndarray | None = None,
    saturation_cap_m: float | None = None,
) -> DownslopeDistanceSummary:
    """Weighted mean of a distance field over a support. Unreachable cells take
    `saturation_cap_m` when given; without a cap they keep their infinite value, so two
    trials stay comparable."""
    values = np.asarray(distance, dtype=float).reshape(-1)
    support = np.asarray(support_mask, dtype=bool).reshape(-1)
    if support.size != values.size:
        raise _bad_input(f"support_mask holds {support.size} cells, the distance {values.size}")
    w = None if weights is None else np.asarray(weights, dtype=float).reshape(-1)
    if w is not None and w.size != values.size:
        raise _bad_input(f"weights hold {w.size} cells, the distance {values.size}")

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
        mean_m = max_m = float("nan")
    else:
        scored_weights = np.ones(int(scored.sum())) if w is None else w[scored]
        if w is not None and (
            not np.all(np.isfinite(scored_weights)) or np.any(scored_weights <= 0.0)
        ):
            raise _bad_input("weights must be finite and strictly positive over the support")
        mean_m = float(np.average(capped[scored], weights=scored_weights))
        max_m = float(capped[scored].max())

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
    """Longest finite descent to the outlet: the saturation cap of a catchment. `within`
    restricts the maximum to a catchment, or the cap follows the domain buffer."""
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
    """`start` and every cell at most `rings` neighbour steps from it."""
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
    """The closing cell of the catchment: the most drained one. With `near`, the search
    starts at the nearest active cell and keeps the most drained cell within `rings` steps
    on `adjacency` (the `SnapPourPoints` rule); `within` restricts it to a catchment; without
    either the largest basin wins. `cell_area_m2` weighs the accumulation."""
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
    return int(np.argmax(np.where(candidates, accumulated, -np.inf)))


# Routing a release.


@dataclass(frozen=True, slots=True, eq=False)
class UpstreamArea:
    """The area each cell drains (m2) and `largest_drainable_share`, the largest
    accumulation over the catchment area (None for a catchment of no area)."""

    m2: np.ndarray
    largest_drainable_share: float | None


def route_release_to_discharge(
    release: np.ndarray, graph: DownhillGraph, *, catchment_mask: np.ndarray
) -> np.ndarray:
    """Accumulate a per-cell release downstream, `(n_times, n_cells)` or `(n_cells,)`.
    The cells outside `catchment_mask` are zeroed first, since a mesh on a buffered box
    takes in the neighbouring basins that drain into it."""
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
    accumulated = np.nan_to_num(accumulate_on_downhill_graph(graph, inside), nan=0.0)
    return accumulated[0] if single else accumulated


def upstream_area(
    cell_area_m2: np.ndarray, graph: DownhillGraph, *, catchment_mask: np.ndarray
) -> UpstreamArea:
    """The area drained by each cell, accumulated on the same graph as the release, so the
    runoff a gauge sees is over exactly the cells whose release it also sees."""
    areas = np.asarray(cell_area_m2, dtype=float).reshape(-1)
    accumulated = route_release_to_discharge(areas, graph, catchment_mask=catchment_mask)
    return UpstreamArea(
        m2=accumulated,
        largest_drainable_share=largest_drainable_share(areas, accumulated, catchment_mask),
    )


def largest_drainable_share(
    areas: np.ndarray, accumulated: np.ndarray, catchment_mask: np.ndarray
) -> float | None:
    """The largest accumulation over the catchment area it should equal, None without
    area. It is one on the basin of the descent by construction; far below one, a warning
    says the graph and the delineation describe different drainage."""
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
