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

from dataclasses import dataclass

import numpy as np

from hydromodpy.errors import TerrainError
from hydromodpy.options import Numbers, dev, expert
from hydromodpy.units import Length


# %% options
class DescentNumbers(Numbers):
    """[site.descent] how water is followed down the ground of the mesh."""

    fill_rise: Length = dev(
        1.0e-3,
        gt=0.0,
        description="Rise added at each step inside a filled depression, so water still finds a "
        "way down across the flat floor. A larger value moves the filled ground farther from "
        "the real one.",
    )
    snap_rings: int = expert(
        2,
        ge=0,
        unit="cells",
        description="Rings of neighbour cells the outlet may move across to reach the most "
        "drained cell. 2 is a window of 5 by 5 cells on a regular grid.",
    )
    basin_mismatch: float = dev(
        0.05,
        gt=0.0,
        unit="-",
        description="A warning says when the catchment on the mesh and the one of the DEM differ "
        "by more than this share of the area of the latter.",
    )


def _bad_input(message: str) -> TerrainError:
    """Build the error of a refused routing input.

    Parameters
    ----------
    message : str
        Sentence of the refusal.

    Returns
    -------
    TerrainError
        Error of code E1003.
    """
    return TerrainError(message, code="E1003")


def descent_tolerance(span: float) -> float:
    """Return the smallest drop between two cells that counts as a descent.

    The result is in the unit of the surface. It scales with the relief, so a mountain DEM does not
    route on float noise, with an absolute floor for a flat surface.

    Parameters
    ----------
    span : float
        Relief of the surface, highest minus lowest value. Set in `terrain.descent._flood_tolerance`
        or `terrain.routing.build_downhill_graph`.

    Returns
    -------
    float
        Smallest drop.
    """
    return max(1.0e-9, 1.0e-9 * max(abs(float(span)), 1.0))


# %% neighbours
def _rows_of(connectivity: np.ndarray, n_cells: int | None = None) -> np.ndarray:
    """Return the face-node connectivity as a 2-D int array.

    Parameters
    ----------
    connectivity : np.ndarray
        Node indices of each face, padded with -1, or those of one face.
    n_cells : int | None, optional
        Number of leading faces kept, all of them when None.

    Returns
    -------
    np.ndarray
        Array (faces, nodes).
    """
    rows = np.asarray(connectivity, dtype=int)
    if rows.ndim == 1:
        rows = rows.reshape(1, -1)
    return rows if n_cells is None else rows[:n_cells]


# The mesh as arrays.


def cell_adjacency_from_face_connectivity(
    face_node_connectivity: np.ndarray, *, n_cells: int | None = None
) -> list[set[int]]:
    """Cell neighbours across a shared face, from the padded face-node connectivity.

    Parameters
    ----------
    face_node_connectivity : np.ndarray
        Node indices of each cell, (n_cells, k), padded with -1.
    n_cells : int | None, optional
        Number of cells, the number of rows when None.

    Returns
    -------
    list[set[int]]
        Neighbour cells of each cell.
    """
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
    """Cell neighbours across a shared node: the eight D8 neighbours of a quad mesh.

    Parameters
    ----------
    face_node_connectivity : np.ndarray
        Node indices of each cell, (n_cells, k), padded with -1.
    n_cells : int
        Number of cells.

    Returns
    -------
    list[set[int]]
        Neighbour cells of each cell.
    """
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
    """Tell whether a descent can use diagonal neighbours.

    D8 is possible only where every face is a quadrilateral. Elsewhere (Voronoi dual, triangle mesh)
    a request for D8 falls back to shared faces, without a refusal.

    Parameters
    ----------
    face_node_connectivity : np.ndarray
        Node indices of each cell, (n_cells, k), padded with -1.
    n_cells : int
        Number of cells.
    requested : bool
        True when D8 is asked for.

    Returns
    -------
    bool
        True when D8 is asked for and possible.
    """
    if not requested:
        return False
    rows = _rows_of(face_node_connectivity, n_cells)
    return bool(rows.size) and bool(np.all((rows >= 0).sum(axis=1) == 4))


def domain_edge_cells(face_node_connectivity: np.ndarray, active: np.ndarray) -> np.ndarray:
    """Mark the active cells on the rim of the domain.

    Such a cell holds a face edge that no other active cell shares. The rim is read off the mesh and
    not off the neighbour count, since a Voronoi dual carries every degree from three upwards in its
    interior.

    Parameters
    ----------
    face_node_connectivity : np.ndarray
        Node indices of each cell, (n_cells, k), padded with -1.
    active : np.ndarray
        Boolean mask of the active cells.

    Returns
    -------
    np.ndarray
        Boolean mask (n_cells,) of the rim cells.
    """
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


# The receiver graph.


# %% steepest descent
@dataclass(frozen=True)
class DownhillGraph:
    """Steepest-descent receiver graph of a surface.

    Parameters
    ----------
    downstream : np.ndarray
        Receiver of each cell, -1 at an outlet or off the graph.
    order : np.ndarray
        Active cells, donors first.
    active : np.ndarray
        Mask of the routable cells.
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

    The receiver is the neighbour with the steepest drop per metre (drop over centroid distance),
    ties to the lowest cell id. A cell with no strictly lower neighbour is an outlet.

    Parameters
    ----------
    reference_values : np.ndarray
        Value of the surface in each cell, such as its elevation. Set in
        `terrain.routing.build_downslope_metric`.
    face_node_connectivity : np.ndarray
        Node indices of each cell, (n_cells, k), padded with -1.
    centroids : np.ndarray
        Cell centres, (n_cells, 2).
    inactive_mask : np.ndarray | None, optional
        Boolean mask of the cells left out, None for none. Set in `terrain.descent.build_descent` or
        `terrain.network._conditioned_receiver_graph`.
    adjacency : list[set[int]] | None, optional
        Neighbours of each cell, which replace the shared-face neighbours when given. Set in
        `terrain.routing.build_downslope_metric`.

    Returns
    -------
    DownhillGraph
        Receivers, routing order and active cells.
    """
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
    """Sum the positive sources of each cell along its receivers.

    The result is NaN off the graph.

    Parameters
    ----------
    graph : DownhillGraph
        Steepest-descent receiver graph. From `DownslopeMetric.graph` or
        `terrain.descent.descent_graph`.
    local_values : np.ndarray
        Source of each cell, (n_cells,) or (time, n_cells). Negative and non-finite values count as
        0.

    Returns
    -------
    np.ndarray
        Accumulated values, same shape as `local_values`.
    """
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


# %% distances downslope
@dataclass(frozen=True)
class DownslopeMetric:
    """Receiver graph with the length of each link.

    Parameters
    ----------
    graph : DownhillGraph
        Steepest-descent receiver graph.
    edge_length : np.ndarray
        Distance between the centroids of a cell and its receiver, NaN without a receiver.
    centroids : np.ndarray
        Cell centres, (n_cells, 2).
    diagonal_neighbors : bool
        True when the graph was built with D8 neighbours.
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
    """Build the receiver graph of a surface and the length of each link.

    A caller that passes its own `adjacency` has already chosen the neighbourhood.

    Parameters
    ----------
    reference_values : np.ndarray
        Value of the surface in each cell, such as its elevation. From
        `DepressionFillReport.surface` or `terrain.descent.priority_flood`.
    face_node_connectivity : np.ndarray
        Node indices of each cell, (n_cells, k), padded with -1.
    centroids : np.ndarray
        Cell centres, (n_cells, 2).
    inactive_mask : np.ndarray | None, optional
        Boolean mask of the cells left out, None for none. Set in `terrain.descent.build_descent` or
        `terrain.network._conditioned_receiver_graph`.
    diagonal_neighbors : bool, optional
        True to ask for D8 neighbours, honoured on quad meshes only. From
        `terrain.routing.resolve_diagonal_neighbors` or set in
        `terrain.network._conditioned_receiver_graph`.
    adjacency : list[set[int]] | None, optional
        Neighbours of each cell, None to derive them from the mesh. Set in
        `terrain.descent.build_descent` or `terrain.network._conditioned_receiver_graph`.

    Returns
    -------
    DownslopeMetric
        Graph, link lengths, centroids and neighbourhood.

    Raises
    ------
    TerrainError
        When the centroids do not match the cells or a link has a non-finite length.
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
    """Statistics of a distance field over a support.

    `n_support` splits into `n_reached`, `n_unreachable` and `n_undefined`.

    Parameters
    ----------
    mean_m : float
        Weighted mean distance, in m.
    max_m : float
        Largest distance, in m.
    n_support : int
        Number of cells of the support.
    n_reached : int
        Cells whose descent meets the target.
    n_unreachable : int
        Cells whose descent ends without meeting it.
    n_undefined : int
        Cells off the surface.
    """

    mean_m: float
    max_m: float
    n_support: int
    n_reached: int
    n_unreachable: int
    n_undefined: int


def downslope_distance_to_mask(metric: DownslopeMetric, target_mask: np.ndarray) -> np.ndarray:
    """Compute the path length down to the first target cell.

    The distance is 0 on the target, finite where the descent reaches one, inf where it ends without
    one and NaN off the active surface.

    Parameters
    ----------
    metric : DownslopeMetric
        Receiver graph and link lengths.
    target_mask : np.ndarray
        Boolean mask of the target cells.

    Returns
    -------
    np.ndarray
        Distance of each cell, (n_cells,).
    """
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
    """Compute the weighted mean of a distance field over a support.

    Unreachable cells take `saturation_cap_m` when given. Without a cap they keep their infinite
    value, so two trials stay comparable.

    Parameters
    ----------
    distance : np.ndarray
        Downslope distance of each cell, in m. From `NetworkGeometry.distance_to_observed` or
        `terrain.routing.downslope_distance_to_mask`.
    support_mask : np.ndarray
        Boolean mask of the cells averaged. From `CriterionSupports.support_os` or
        `CriterionSupports.support_so`.
    weights : np.ndarray | None, optional
        Weight of each cell, strictly positive on the support, None for equal weights. Set in
        `terrain.network.seepage_distance_cost`.
    saturation_cap_m : float | None, optional
        Distance given to unreachable cells, in m. From `NetworkGeometry.saturation_cap_m`.

    Returns
    -------
    DownslopeDistanceSummary
        Mean, maximum and cell counts.
    """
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
    """Return the longest finite descent to the outlet, the saturation cap of a catchment.

    Parameters
    ----------
    metric : DownslopeMetric
        Receiver graph and link lengths. From `terrain.network._conditioned_receiver_graph`.
    outlet_mask : np.ndarray
        Boolean mask of the outlet cells. From `terrain.network._outlet_and_catchment`.
    within : np.ndarray | None, optional
        Mask of the catchment that restricts the maximum. With None the cap follows the domain
        buffer. From `terrain.network._outlet_and_catchment`.

    Returns
    -------
    float
        Path length, in the unit of the centroids.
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


# %% outlet and discharge
def _rings_around(start: int, adjacency: list[set[int]], rings: int) -> np.ndarray:
    """`start` and every cell at most `rings` neighbour steps from it.

    Parameters
    ----------
    start : int
        Index of the centre cell. Set in `terrain.routing.resolve_outlet`.
    adjacency : list[set[int]]
        Neighbours of each cell. From `terrain.network._conditioned_receiver_graph` or set in
        `model.descent.descent_of`.
    rings : int
        Number of neighbour steps. From `DescentNumbers.snap_rings`.

    Returns
    -------
    np.ndarray
        Sorted indices of the cells within that many steps.
    """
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
    rings: int = DescentNumbers().snap_rings,
    cell_area_m2: np.ndarray | None = None,
) -> int:
    """Find the closing cell of the catchment, the most drained one.

    With `near`, the search starts at the nearest active cell and keeps the most drained cell within
    `rings` steps on `adjacency` (the `SnapPourPoints` rule). `within` restricts it to a catchment.
    Without either the largest basin wins.

    Parameters
    ----------
    metric : DownslopeMetric
        Receiver graph and cell centres. From `terrain.network._conditioned_receiver_graph` or set
        in `model.descent.descent_of`.
    within : np.ndarray | None, optional
        Boolean mask of the catchment, None for no restriction. Set in `model.descent.descent_of` or
        `terrain.network._outlet_and_catchment`.
    near : tuple[float, float] | None, optional
        Point (x, y) the outlet is snapped from, in the coordinates of the centroids, None for no
        snapping.
    adjacency : list[set[int]] | None, optional
        Neighbours of each cell, required with `near`. From
        `terrain.network._conditioned_receiver_graph` or set in `model.descent.descent_of`.
    rings : int, optional
        Neighbour steps searched around the cell nearest to `near`. From
        `DescentNumbers.snap_rings`.
    cell_area_m2 : np.ndarray | None, optional
        Area of each cell that weighs the accumulation, in m2, None to count cells.

    Returns
    -------
    int
        Index of the outlet cell.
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
    return int(np.argmax(np.where(candidates, accumulated, -np.inf)))


# Routing a release.


def route_release_to_discharge(
    release: np.ndarray, graph: DownhillGraph, *, catchment_mask: np.ndarray
) -> np.ndarray:
    """Accumulate a per-cell release downstream inside a catchment.

    The cells outside `catchment_mask` are zeroed first, since a mesh on a buffered box takes in the
    neighbouring basins that drain into it.

    Parameters
    ----------
    release : np.ndarray
        Water released by each cell, (n_cells,) or (n_times, n_cells). Set in
        `terrain.network_extent.flowing_cells`.
    graph : DownhillGraph
        Receiver graph of the mesh. From `DownslopeMetric.graph`.
    catchment_mask : np.ndarray
        Boolean mask of the catchment cells. From `DownhillGraph.active`.

    Returns
    -------
    np.ndarray
        Discharge of each cell, in the unit of `release`, same shape.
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
    accumulated = np.nan_to_num(accumulate_on_downhill_graph(graph, inside), nan=0.0)
    return accumulated[0] if single else accumulated
