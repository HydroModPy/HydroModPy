"""Regularisation of the channel bed along the D8 tree, [site.bed].

A raw DEM read along its own channel rises downstream at many pixels. The weighted
least-squares isotonic regression on the tree of channel pixels moves the bed as little as
possible, up and down, so that it never rises downstream (Pardalos and Xue, 1999,
Algorithmica 23). A flat run of the fit then gets a minimum drop `min_slope` per metre,
centred on its mean, so a 10 km flat is tilted about its level, never lifted by its
length. Gap nodes (pixels a crossing notch lowered) carry no measurement: they are
interpolated along the chain and weigh `gap_weight`. Cut nodes (declared weirs and dams)
do not constrain the edge to their receiver.

The fit runs on the ground G (the notched DEM when the notch is on, else the DEM):
channel = the stream-link raster of the river network A cut by `window_channel`,
pointer = the D8 pointer of the routing DEM, gap = the notch footprint, barriers =
`barriers_of(crossings)`, lakes = `read_lakes(...)`. The fitted ground is what the model
top and the stream bed read; the routing DEM, the network, the catchment and the mesh
never read it.
"""

from __future__ import annotations

import heapq
import math
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Any

import numpy as np

from hydromodpy.errors import TerrainError
from hydromodpy.options import Options, dev, expert
from hydromodpy.terrain.corrections import Crossings
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.engine import D8_WBT
from hydromodpy.units import Length

# %% constants
# Two block means this close are one mean up to float64 round-off of the weighted sum,
# not a real violation: the pooling stops on it.
_POOL_TOL = 1.0e-9
# An edge this short of its bound (a rise, or the minimum drop) is a round-off of the
# fit, not a violation: the edge counters ignore it.
_CHECK_TOL = 1.0e-9


# %% options
class Bed(Options):
    """[site.bed] a monotone channel bed fitted with the least change along the channel tree."""

    min_slope: float = expert(
        1.0e-4,
        ge=0,
        unit="m/m",
        description="Smallest slope the fitted bed keeps downstream. A larger value tilts the "
        "flat reaches more.",
    )
    gap_weight: float = dev(
        1.0e-6,
        gt=0,
        le=1,
        unit="-",
        description="Weight in the fit of a pixel a notch lowered, against 1 for a measured "
        "pixel. Above 0, so a row of them keeps its interpolated level.",
    )
    flat_tolerance: Length = dev(
        1.0e-4,
        ge=0,
        description="Two fitted levels closer than this belong to one flat reach, which then "
        "gets the smallest slope.",
    )
    change_threshold: Length = dev(
        0.01,
        ge=0,
        description="A pixel moved by less than this counts as neither raised nor lowered in "
        "the report.",
    )
    window_margin: Length = dev(
        2_000.0,
        ge=0,
        description="The bed is fitted this far around the domain. A larger value costs time "
        "and follows the channel farther downstream.",
    )


def _bad(message: str) -> TerrainError:
    """Build the refusal of an invalid input of the bed fit (E1003).

    Parameters
    ----------
    message : str
        Sentence of the refusal.

    Returns
    -------
    TerrainError
        Error to raise.
    """
    return TerrainError(message, code="E1003")


# %% the fit on a tree
@dataclass(frozen=True, slots=True)
class PooledBlock:
    """A set of connected nodes the fit pooled to one value.

    `holds_confluence`: a member has two givers or more and at least one of them is in the block, as
    when a tributary end is pooled with the junction. The changes are in m, against the raw bed of
    the measured nodes.

    Parameters
    ----------
    nodes : np.ndarray
        Indices of the nodes of the block in the tree, sorted.
    holds_confluence : bool
        True when the block holds a confluence.
    max_raise_m : float
        Largest raise of a measured node, in m, 0 when none is raised.
    max_lowering_m : float
        Largest lowering of a measured node, as a positive number in m.
    """

    nodes: np.ndarray
    holds_confluence: bool
    max_raise_m: float
    max_lowering_m: float

    @property
    def amplitude_m(self) -> float:
        """Largest change of the block, either way, in m."""
        return max(self.max_raise_m, self.max_lowering_m)


@dataclass(frozen=True, slots=True)
class BedFit:
    """The fitted bed and what the fit changed, on measured nodes only.

    `violations_before` counts the edges that rise downstream in the input (gaps interpolated),
    `rises_after_fit` those that still rise after the fit, `violations_after` those short of the
    minimum drop before the closing pass, `climbs_at_cuts` those that climb at a cut edge, which a
    barrier allows. `min_drop_max_lift_m` is the largest lift the minimum drop gave a node and
    `closing_raised`/`closing_max_raise_m` what the closing pass did to leave no edge short.
    `blocks` are the pooled blocks of the fit, largest change first. All changes in m.

    Parameters
    ----------
    values : np.ndarray
        Fitted bed level of each node, gap nodes included.
    raised : int
        Number of measured nodes raised by more than `change_threshold`.
    lowered : int
        Number of measured nodes lowered by more than `change_threshold`.
    median_change_m : float
        Median absolute change, in m, of the measured nodes moved by more than `change_threshold`.
    max_change_m : float
        Largest absolute change of a measured node, in m.
    mean_bias_m : float
        Mean of fitted minus raw level over the measured nodes, in m.
    violations_before : int
        Number of edges that rise downstream in the input.
    rises_after_fit : int
        Number of edges that still rise after the fit.
    violations_after : int
        Number of edges short of the minimum drop before the closing pass.
    min_drop_max_lift_m : float
        Largest lift the minimum drop gave a node, in m.
    closing_raised : int
        Number of nodes raised by the closing pass.
    closing_max_raise_m : float
        Largest raise of the closing pass, in m.
    climbs_at_cuts : int
        Number of cut edges that climb downstream.
    blocks : tuple[PooledBlock, ...]
        Pooled blocks of two nodes or more, largest change first.
    """

    values: np.ndarray
    raised: int
    lowered: int
    median_change_m: float
    max_change_m: float
    mean_bias_m: float
    violations_before: int
    rises_after_fit: int
    violations_after: int
    min_drop_max_lift_m: float
    closing_raised: int
    closing_max_raise_m: float
    climbs_at_cuts: int
    blocks: tuple[PooledBlock, ...]


def fit_bed_on_tree(
    values: np.ndarray,
    receiver: np.ndarray,
    edge_length: np.ndarray,
    *,
    gap: np.ndarray | None = None,
    cut: np.ndarray | None = None,
    min_slope: float = Bed().min_slope,
    gap_weight: float = Bed().gap_weight,
    flat_tolerance: float = Bed().flat_tolerance,
    change_threshold: float = Bed().change_threshold,
) -> BedFit:
    """Fit a bed that never rises downstream and drops `min_slope` per metre.

    `receiver` is the index of the downstream node, -1 at a root. `gap` marks nodes whose raw value
    is not a measurement, `cut` nodes whose edge to the receiver is not constrained. The other
    numbers are the keys of `Bed` with these names.

    Parameters
    ----------
    values : np.ndarray
        Raw bed level of each node, in m, one-dimensional. Set in `terrain.bed.regularize_bed`.
    receiver : np.ndarray
        Index of the downstream node of each node, -1 at a root, from `terrain.bed.pixel_tree`.
    edge_length : np.ndarray
        Length of the edge from each node to its receiver, in m, from `terrain.bed.pixel_tree`.
    gap : np.ndarray | None, optional
        Nodes whose raw value is not a measurement, None for none. Set in
        `terrain.bed.regularize_bed`.
    cut : np.ndarray | None, optional
        Nodes whose edge to the receiver is not constrained, None for none. From
        `terrain.bed._cuts`.
    min_slope : float, optional
        Smallest downstream slope of the fitted bed, in m/m, from `[site.bed]`.
    gap_weight : float, optional
        Weight of a gap node in the fit, against 1 for a measured node, from `[site.bed]`.
    flat_tolerance : float, optional
        Two fitted levels closer than this, in m, belong to one flat reach, from `[site.bed]`.
    change_threshold : float, optional
        Change below which a node counts as neither raised nor lowered, in m, from `[site.bed]`.

    Returns
    -------
    BedFit
        Fitted bed and the counts of its changes.
    """
    z, recv, length, is_gap, is_cut, slope = _validated(
        values, receiver, edge_length, gap, cut, min_slope
    )
    order = _topo_order(recv)
    down = np.where(is_cut, -1, recv)
    length = np.where(down >= 0, length, 0.0)
    givers = _givers(down)

    reference = _fill_gaps(z, down, length, is_gap, givers, order)
    weight = np.where(is_gap, gap_weight, 1.0)
    pooled, root = _isotonic_pool(reference, weight, order, givers)
    outlet_first = order[::-1]
    sloped = _flat_fix(pooled, outlet_first, down, length, weight, slope, flat_tolerance)
    fitted = _close_min_drop(sloped, outlet_first, down, length, slope)

    edges = np.flatnonzero(down >= 0)
    rise_before = reference[down[edges]] - reference[edges]
    rise_after_fit = pooled[down[edges]] - pooled[edges]
    shortfall = slope * length[edges] - (sloped[edges] - sloped[down[edges]])
    lift = sloped - pooled
    closing = fitted - sloped
    cut_edges = np.flatnonzero(is_cut & (recv >= 0))
    climb = fitted[recv[cut_edges]] - fitted[cut_edges]

    measured = ~is_gap
    dz = np.where(measured, fitted - z, 0.0)
    dz_measured = dz[measured]
    changed = np.abs(dz_measured) > change_threshold
    return BedFit(
        values=fitted,
        raised=int(np.count_nonzero(dz_measured > change_threshold)),
        lowered=int(np.count_nonzero(dz_measured < -change_threshold)),
        median_change_m=float(np.median(np.abs(dz_measured[changed]))) if changed.any() else 0.0,
        max_change_m=float(np.abs(dz_measured).max()) if dz_measured.size else 0.0,
        mean_bias_m=float(dz_measured.mean()) if dz_measured.size else 0.0,
        violations_before=int(np.count_nonzero(rise_before > _CHECK_TOL)),
        rises_after_fit=int(np.count_nonzero(rise_after_fit > _CHECK_TOL)),
        violations_after=int(np.count_nonzero(shortfall > _CHECK_TOL)),
        min_drop_max_lift_m=float(max(lift.max(initial=0.0), 0.0)),
        closing_raised=int(np.count_nonzero(closing > _CHECK_TOL)),
        closing_max_raise_m=float(max(closing.max(initial=0.0), 0.0)),
        climbs_at_cuts=int(np.count_nonzero(climb > _CHECK_TOL)),
        blocks=_pooled_blocks(root, down, dz, measured, z.size),
    )


# %% the steps of the fit
def _validated(
    values: np.ndarray,
    receiver: np.ndarray,
    edge_length: np.ndarray,
    gap: np.ndarray | None,
    cut: np.ndarray | None,
    min_slope: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, float]:
    """Check the inputs of the bed fit and convert them to arrays.

    Parameters
    ----------
    values : np.ndarray
        Raw bed level of each node, in m. Set in `terrain.bed.regularize_bed`.
    receiver : np.ndarray
        Index of the downstream node of each node, -1 at a root. From `PixelTree.receiver`.
    edge_length : np.ndarray
        Length of the edge from each node to its receiver, in m. From `PixelTree.edge_length`.
    gap : np.ndarray | None
        Mask of the nodes without a measurement, None for none. Set in `terrain.bed.regularize_bed`.
    cut : np.ndarray | None
        Mask of the nodes whose edge to the receiver is not constrained, None for none. From
        `terrain.bed._cuts`.
    min_slope : float
        Smallest downstream slope of the fitted bed, in m/m. From `Bed.min_slope`.

    Returns
    -------
    z : np.ndarray
        Copy of the levels as a float array.
    recv : np.ndarray
        Receivers as int64.
    length : np.ndarray
        Copy of the edge lengths as a float array.
    is_gap : np.ndarray
        Boolean mask of the gap nodes.
    is_cut : np.ndarray
        Boolean mask of the cut nodes.
    slope : float
        Minimum slope as a float.
    """

    def mask_of(arr: np.ndarray | None, name: str) -> np.ndarray:
        """Check an optional node mask and return a copy of it.

        Parameters
        ----------
        arr : np.ndarray | None
            Boolean mask with one value per node, None for no node. From `terrain.bed._cuts` or set
            in `terrain.bed.regularize_bed`.
        name : str
            Name of the mask in the refusal.

        Returns
        -------
        np.ndarray
            Boolean mask with one value per node.
        """
        if arr is None:
            return np.zeros(n, dtype=bool)
        if arr.shape != (n,):
            raise _bad(f"{name} must have shape ({n},), got {arr.shape}: give one per node")
        if arr.dtype != np.bool_:
            raise _bad(f"{name} must be a boolean mask, got dtype {arr.dtype}: cast it")
        return arr.copy()

    z = np.array(values, dtype=float)
    if z.ndim != 1:
        raise _bad(f"values must be one-dimensional, got shape {z.shape}: give a 1-D array")
    n = z.size
    recv = np.asarray(receiver)
    if recv.shape != (n,):
        raise _bad(f"receiver must have shape ({n},), got {recv.shape}: give one per node")
    if n and not np.issubdtype(recv.dtype, np.integer):
        raise _bad(f"receiver must hold integer indices, got dtype {recv.dtype}: cast it")
    recv = recv.astype(np.int64)
    out_of_range = np.flatnonzero((recv < -1) | (recv >= n))
    if out_of_range.size:
        node = int(out_of_range[0])
        raise _bad(f"receiver of node {node} is {int(recv[node])}, outside [-1, {n - 1}]")
    length = np.array(edge_length, dtype=float)
    if length.shape != (n,):
        raise _bad(f"edge_length must have shape ({n},), got {length.shape}: give one per node")
    bad_length = np.flatnonzero((recv >= 0) & ~(np.isfinite(length) & (length >= 0.0)))
    if bad_length.size:
        node = int(bad_length[0])
        raise _bad(
            f"edge length of node {node} must be finite and non-negative, got {length[node]}"
        )
    is_gap = mask_of(gap, "gap")
    is_cut = mask_of(cut, "cut")
    bad_value = np.flatnonzero(~is_gap & ~np.isfinite(z))
    if bad_value.size:
        node = int(bad_value[0])
        raise _bad(f"value of measured node {node} is not finite: {z[node]}, mark it as a gap")
    slope = float(min_slope)
    if not (np.isfinite(slope) and slope >= 0.0):
        raise _bad(f"min_slope must be finite and non-negative, got {min_slope}")
    return z, recv, length, is_gap, is_cut, slope


def _topo_order(down: np.ndarray) -> np.ndarray:
    """Topological order, headwaters first, roots last. Raises on a cycle.

    Parameters
    ----------
    down : np.ndarray
        Index of the downstream node of each node, -1 at a root. From `terrain.bed._validated`.

    Returns
    -------
    np.ndarray
        Node indices, each one before its receiver.
    """
    n = down.size
    pending = np.bincount(down[down >= 0], minlength=n)
    stack = list(np.flatnonzero(pending == 0))
    order: list[int] = []
    while stack:
        node = int(stack.pop())
        order.append(node)
        d = down[node]
        if d >= 0:
            pending[d] -= 1
            if pending[d] == 0:
                stack.append(d)
    if len(order) < n:
        # Nodes left with pending givers are exactly the nodes of the cycles.
        node = int(np.flatnonzero(pending > 0)[0])
        raise _bad(f"receiver holds a cycle through node {node}: break it")
    return np.asarray(order, dtype=np.int64)


def _givers(down: np.ndarray) -> list[list[int]]:
    """List the upstream neighbours of each node.

    Parameters
    ----------
    down : np.ndarray
        Index of the downstream node of each node, -1 at a root. Set in
        `terrain.bed.fit_bed_on_tree`.

    Returns
    -------
    list[list[int]]
        For each node, the indices of the nodes that drain into it.
    """
    givers: list[list[int]] = [[] for _ in range(down.size)]
    for node in np.flatnonzero(down >= 0):
        givers[down[node]].append(int(node))
    return givers


def _fill_gaps(
    z: np.ndarray,
    down: np.ndarray,
    length: np.ndarray,
    is_gap: np.ndarray,
    givers: list[list[int]],
    order: np.ndarray,
) -> np.ndarray:
    """Replace each gap value by the chain interpolation of its measured neighbours.

    Downstream is the receiver chain. Upstream follows, at each confluence, the branch with the most
    nodes (lowest index on a tie), the pixel analogue of the largest accumulation. A gap with a
    measured node on one side only takes that value. With none on its chain, it takes the value of
    the nearest measured node of its part.

    Parameters
    ----------
    z : np.ndarray
        Raw bed level of each node, in m. From `terrain.bed._validated`.
    down : np.ndarray
        Receiver of each node, -1 at a root or a cut edge. Set in `terrain.bed.fit_bed_on_tree`.
    length : np.ndarray
        Length of the edge to the receiver, in m. Set in `terrain.bed.fit_bed_on_tree`.
    is_gap : np.ndarray
        Mask of the nodes without a measurement. From `terrain.bed._validated`.
    givers : list[list[int]]
        Upstream neighbours of each node, from `terrain.bed._givers`.
    order : np.ndarray
        Node indices, headwaters first, from `terrain.bed._topo_order`.

    Returns
    -------
    np.ndarray
        Copy of `z` with the gap values filled.
    """
    reference = z.copy()
    if not is_gap.any():
        return reference
    size = np.ones(z.size, dtype=np.int64)
    for node in order:
        d = down[node]
        if d >= 0:
            size[d] += size[node]
    main_giver = np.full(z.size, -1, dtype=np.int64)
    for node, ups in enumerate(givers):
        if ups:
            main_giver[node] = min(ups, key=lambda u: (-size[u], u))

    for g in np.flatnonzero(is_gap):
        below = _first_measured_below(int(g), down, length, is_gap)
        above = _first_measured_above(int(g), main_giver, length, is_gap)
        if below is not None and above is not None:
            (node_b, dist_b), (node_a, dist_a) = below, above
            total = dist_a + dist_b
            share = dist_b / total if total > 0.0 else 0.5
            reference[g] = z[node_b] + (z[node_a] - z[node_b]) * share
        elif below is not None or above is not None:
            reference[g] = z[(below or above)[0]]
        else:
            nearest = _nearest_measured(int(g), down, givers, length, is_gap)
            if nearest is not None:
                reference[g] = z[nearest]
            elif not np.isfinite(z[g]):
                raise _bad(f"gap node {g} has no measured node in its part and no finite raw value")
    return reference


def _first_measured_below(
    g: int, down: np.ndarray, length: np.ndarray, is_gap: np.ndarray
) -> tuple[int, float] | None:
    """Find the first measured node downstream of a node.

    Parameters
    ----------
    g : int
        Index of the starting node. Set in `terrain.bed._fill_gaps`.
    down : np.ndarray
        Receiver of each node, -1 at a root or a cut edge. Set in `terrain.bed.fit_bed_on_tree`.
    length : np.ndarray
        Length of the edge to the receiver, in m. Set in `terrain.bed.fit_bed_on_tree`.
    is_gap : np.ndarray
        Mask of the nodes without a measurement. From `terrain.bed._validated`.

    Returns
    -------
    tuple[int, float] | None
        Node found and its distance along the tree in m, None when there is none.
    """
    node, dist = g, 0.0
    while down[node] >= 0:
        dist += length[node]
        node = int(down[node])
        if not is_gap[node]:
            return node, dist
    return None


def _first_measured_above(
    g: int, main_giver: np.ndarray, length: np.ndarray, is_gap: np.ndarray
) -> tuple[int, float] | None:
    """Find the first measured node up the main branch of a node.

    Parameters
    ----------
    g : int
        Index of the starting node. Set in `terrain.bed._fill_gaps`.
    main_giver : np.ndarray
        Upstream neighbour of each node on the main branch, -1 at a head. Set in
        `terrain.bed._fill_gaps`.
    length : np.ndarray
        Length of the edge to the receiver, in m. Set in `terrain.bed.fit_bed_on_tree`.
    is_gap : np.ndarray
        Mask of the nodes without a measurement. From `terrain.bed._validated`.

    Returns
    -------
    tuple[int, float] | None
        Node found and its distance along the tree in m, None when there is none.
    """
    node, dist = g, 0.0
    while main_giver[node] >= 0:
        node = int(main_giver[node])
        dist += length[node]
        if not is_gap[node]:
            return node, dist
    return None


def _nearest_measured(
    g: int, down: np.ndarray, givers: list[list[int]], length: np.ndarray, is_gap: np.ndarray
) -> int | None:
    """Nearest measured node of the part of `g`, by distance along the tree.

    Parameters
    ----------
    g : int
        Index of the starting node. Set in `terrain.bed._fill_gaps`.
    down : np.ndarray
        Receiver of each node, -1 at a root or a cut edge. Set in `terrain.bed.fit_bed_on_tree`.
    givers : list[list[int]]
        Upstream neighbours of each node, from `terrain.bed._givers`.
    length : np.ndarray
        Length of the edge to the receiver, in m. Set in `terrain.bed.fit_bed_on_tree`.
    is_gap : np.ndarray
        Mask of the nodes without a measurement. From `terrain.bed._validated`.

    Returns
    -------
    int | None
        Index of the node, None when the part holds no measured node.
    """
    best: dict[int, float] = {g: 0.0}
    heap = [(0.0, g)]
    while heap:
        dist, node = heapq.heappop(heap)
        if dist > best[node]:
            continue
        if not is_gap[node]:
            return node
        steps = [(int(down[node]), length[node])] if down[node] >= 0 else []
        steps += [(u, length[u]) for u in givers[node]]
        for nxt, step in steps:
            candidate = dist + step
            if candidate < best.get(nxt, np.inf):
                best[nxt] = candidate
                heapq.heappush(heap, (candidate, nxt))
    return None


def _isotonic_pool(
    z: np.ndarray, weight: np.ndarray, order: np.ndarray, givers: list[list[int]]
) -> tuple[np.ndarray, np.ndarray]:
    """Fit least-squares levels that never increase downstream.

    The fit is weighted and works by bottom-up pooling (Pardalos and Xue, 1999).

    Each node starts as its own block. While the lowest unmerged upstream block has a mean below the
    block mean of the node, the two are pooled. When a block is absorbed, its still unmerged
    upstream blocks are handed to the absorbing block as new candidates (the frontier): a block that
    stayed separate at its own turn can need pooling later, once the block of its receiver is pulled
    up further downstream. This is the tree analogue of the backward cascade of the 1-D
    pool-adjacent-violators algorithm.

    Parameters
    ----------
    z : np.ndarray
        Level of each node with the gaps filled, in m. From `terrain.bed._fill_gaps`.
    weight : np.ndarray
        Weight of each node in the fit. Set in `terrain.bed.fit_bed_on_tree`.
    order : np.ndarray
        Node indices, headwaters first, from `terrain.bed._topo_order`.
    givers : list[list[int]]
        Upstream neighbours of each node, from `terrain.bed._givers`.

    Returns
    -------
    values : np.ndarray
        Pooled level of each node, in m.
    root : np.ndarray
        Index of the block root of each node.
    """
    n = z.size
    parent = np.arange(n)
    block_sum = weight * z
    block_weight = weight.astype(float).copy()
    frontier: dict[int, list[tuple[float, int]]] = {}
    for p in order:
        active = [(block_sum[c] / block_weight[c], c) for c in givers[p]]
        heapq.heapify(active)
        while active:
            best_mean, best = active[0]
            if best_mean >= block_sum[p] / block_weight[p] - _POOL_TOL:
                break
            heapq.heappop(active)
            block_sum[p] += block_sum[best]
            block_weight[p] += block_weight[best]
            parent[best] = p
            inherited = frontier.pop(best, [])
            if len(inherited) > len(active):
                active, inherited = inherited, active
            for item in inherited:
                heapq.heappush(active, item)
        frontier[p] = active

    root = parent.copy()
    for node in order[::-1]:  # a block root is downstream of its members
        root[node] = root[parent[node]]
    return block_sum[root] / block_weight[root], root


def _flat_fix(
    v: np.ndarray,
    outlet_first: np.ndarray,
    down: np.ndarray,
    length: np.ndarray,
    weight: np.ndarray,
    min_slope: float,
    flat_tolerance: float,
) -> np.ndarray:
    """Give every flat run the minimum drop, centred on the weighted mean of the run.

    A flat run is the set of nodes that reach the same exit (the nearest drop of the pooled value)
    without a drop. Each node gets `min_slope * (d - mean d)`, `d` its distance to the exit, so the
    run keeps its mean. A node alone in its run is left untouched.

    Parameters
    ----------
    v : np.ndarray
        Pooled level of each node, in m. From `terrain.bed._isotonic_pool`.
    outlet_first : np.ndarray
        Node indices, roots first. From `terrain.bed._topo_order`.
    down : np.ndarray
        Receiver of each node, -1 at a root or a cut edge. Set in `terrain.bed.fit_bed_on_tree`.
    length : np.ndarray
        Length of the edge to the receiver, in m. Set in `terrain.bed.fit_bed_on_tree`.
    weight : np.ndarray
        Weight of each node in the fit. Set in `terrain.bed.fit_bed_on_tree`.
    min_slope : float
        Drop per metre given to a flat run, in m/m, from `[site.bed]`.
    flat_tolerance : float
        Two levels closer than this, in m, belong to one flat run, from `[site.bed]`.

    Returns
    -------
    np.ndarray
        Level of each node after the tilt, in m.
    """
    run_exit = np.arange(v.size)
    run_dist = np.zeros(v.size)
    for i in outlet_first:
        d = down[i]
        if d >= 0 and abs(v[i] - v[d]) < flat_tolerance:
            run_exit[i] = run_exit[d]
            run_dist[i] = run_dist[d] + length[i]
    run_weight = np.bincount(run_exit, weights=weight, minlength=v.size)
    run_moment = np.bincount(run_exit, weights=weight * run_dist, minlength=v.size)
    mean_dist = run_moment[run_exit] / run_weight[run_exit]
    return v[run_exit] + min_slope * (run_dist - mean_dist)


def _close_min_drop(
    v: np.ndarray, outlet_first: np.ndarray, down: np.ndarray, length: np.ndarray, min_slope: float
) -> np.ndarray:
    """Raise a node just enough to keep the minimum drop to its fitted receiver.

    The centred tilt lifts the head of a flat run and lowers its exit, so the node just above the
    run can be left short.

    Parameters
    ----------
    v : np.ndarray
        Level of each node after the tilt of the flats, in m. From `terrain.bed._flat_fix`.
    outlet_first : np.ndarray
        Node indices, roots first. From `terrain.bed._topo_order`.
    down : np.ndarray
        Receiver of each node, -1 at a root or a cut edge. Set in `terrain.bed.fit_bed_on_tree`.
    length : np.ndarray
        Length of the edge to the receiver, in m. Set in `terrain.bed.fit_bed_on_tree`.
    min_slope : float
        Smallest downstream slope, in m/m, from `[site.bed]`.

    Returns
    -------
    np.ndarray
        Copy of `v` with the short nodes raised.
    """
    out = v.copy()
    for i in outlet_first:
        d = down[i]
        if d >= 0:
            out[i] = max(out[i], out[d] + min_slope * length[i])
    return out


def _pooled_blocks(
    root: np.ndarray, down: np.ndarray, dz: np.ndarray, measured: np.ndarray, n: int
) -> tuple[PooledBlock, ...]:
    """List the blocks of two nodes or more the fit pooled to one value, largest change first.

    A block holds a confluence when one of its members has two givers or more, one of them in the
    block, as when a tributary end is pooled with the junction.

    Parameters
    ----------
    root : np.ndarray
        Index of the block root of each node, from `terrain.bed._isotonic_pool`.
    down : np.ndarray
        Receiver of each node, -1 at a root or a cut edge. Set in `terrain.bed.fit_bed_on_tree`.
    dz : np.ndarray
        Fitted minus raw level of each node, in m, 0 on the gaps. Set in
        `terrain.bed.fit_bed_on_tree`.
    measured : np.ndarray
        Mask of the nodes with a measurement. Set in `terrain.bed.fit_bed_on_tree`.
    n : int
        Number of nodes. From `terrain.bed._validated`.

    Returns
    -------
    tuple[PooledBlock, ...]
        Pooled blocks.
    """
    if n == 0:
        return ()
    edges = np.flatnonzero(down >= 0)
    all_givers = np.bincount(down[edges], minlength=n)
    inner = edges[root[edges] == root[down[edges]]]
    inner_givers = np.bincount(down[inner], minlength=n)
    at_confluence = (all_givers >= 2) & (inner_givers >= 1)

    by_root = np.argsort(root, kind="stable")
    starts = np.flatnonzero(np.r_[True, root[by_root][1:] != root[by_root][:-1]])
    stops = np.r_[starts[1:], n]
    blocks: list[PooledBlock] = []
    for start, stop in zip(starts, stops, strict=True):
        if stop - start < 2:
            continue
        nodes = np.sort(by_root[start:stop])
        changes = dz[nodes][measured[nodes]]
        blocks.append(
            PooledBlock(
                nodes=nodes,
                holds_confluence=bool(at_confluence[nodes].any()),
                max_raise_m=float(max(changes.max(initial=0.0), 0.0)),
                max_lowering_m=float(max(-changes.min(initial=0.0), 0.0)),
            )
        )
    blocks.sort(key=lambda block: (-block.amplitude_m, int(block.nodes[0])))
    return tuple(blocks)


# %% the channel pixels as a tree
@dataclass(frozen=True)
class PixelTree:
    """The channel pixels of a grid as a tree: one receiver per pixel, -1 at a root.

    Parameters
    ----------
    rows : np.ndarray
        Row of each channel pixel.
    cols : np.ndarray
        Column of each channel pixel.
    receiver : np.ndarray
        Index of the downstream pixel in the tree, -1 at a root.
    edge_length : np.ndarray
        Distance to the receiver in m, 0 at a root.
    """

    rows: np.ndarray
    cols: np.ndarray
    receiver: np.ndarray
    edge_length: np.ndarray

    @property
    def size(self) -> int:
        """Number of channel pixels."""
        return int(self.rows.size)


def pixel_tree(
    channel: np.ndarray, pointer: np.ndarray, *, res_x: float, res_y: float
) -> PixelTree:
    """Build the tree of the `channel` pixels along the D8 `pointer` (Whitebox codes).

    A pixel whose pointer leaves the channel, the grid, or carries no code is a root. Receivers are
    found by a search on the sorted flat indices of the channel pixels.

    Parameters
    ----------
    channel : np.ndarray
        Boolean mask of the channel pixels, (rows, columns). Set in `terrain.bed.regularize_bed`.
    pointer : np.ndarray
        D8 pointer as integer codes on the grid of `channel`, 0 where none. Set in
        `terrain.bed.regularize_bed`.
    res_x : float
        Width of a pixel along x, in m. Set in `terrain.bed.regularize_bed`.
    res_y : float
        Height of a pixel along y, in m. Set in `terrain.bed.regularize_bed`.

    Returns
    -------
    PixelTree
        Tree of the channel pixels.
    """
    n_rows, n_cols = channel.shape
    rows, cols = np.nonzero(channel)
    flat = rows.astype(np.int64) * n_cols + cols
    receiver = np.full(rows.size, -1, dtype=np.int64)
    length = np.zeros(rows.size)
    codes = pointer[rows, cols]
    for code, (d_row, d_col) in D8_WBT.items():
        sel = np.flatnonzero(codes == code)
        if sel.size == 0:
            continue
        to_row, to_col = rows[sel] + d_row, cols[sel] + d_col
        inside = (to_row >= 0) & (to_row < n_rows) & (to_col >= 0) & (to_col < n_cols)
        to_flat = to_row.astype(np.int64) * n_cols + to_col
        pos = np.minimum(np.searchsorted(flat, to_flat), max(flat.size - 1, 0))
        found = inside & (flat[pos] == to_flat)
        receiver[sel] = np.where(found, pos, -1)
        length[sel] = math.hypot(d_row * res_y, d_col * res_x)
    length[receiver < 0] = 0.0
    return PixelTree(rows, cols, receiver, length)


@dataclass(frozen=True)
class Barrier:
    """A declared weir or dam: kind, name, drop in m (NaN when unknown) and geometry.

    Parameters
    ----------
    kind : str
        "weir" or "dam".
    name : str
        Name of the structure, empty when the layer has none.
    drop_m : float
        Drop at the structure in m, NaN when unknown.
    geometry : Any
        Geometry of the structure (shapely), in the CRS of the DEM.
    """

    kind: str
    name: str
    drop_m: float
    geometry: Any


def barriers_of(crossings: Any) -> list[Barrier]:
    """The weirs and dams of a crossings frame in the CRS of the DEM.

    Parameters
    ----------
    crossings : Any
        Crossings layer (GeoDataFrame) with a `kind` column, from `pipeline.ground.crossings_of`.

    Returns
    -------
    list[Barrier]
        One barrier per weir or dam with a geometry.
    """
    kinds = crossings["kind"].astype(str).str.strip().str.lower()
    names = crossings["name"].astype(str) if "name" in crossings.columns else None
    drops = crossings["drop_m"] if "drop_m" in crossings.columns else None
    barriers: list[Barrier] = []
    for position, (kind, geometry) in enumerate(zip(kinds, crossings.geometry, strict=True)):
        if kind not in ("weir", "dam") or geometry is None or geometry.is_empty:
            continue
        name = "" if names is None else str(names.iloc[position])
        drop = math.nan if drops is None else _float_or_nan(drops.iloc[position])
        barriers.append(Barrier(kind, name, drop, geometry))
    return barriers


def _float_or_nan(value: object) -> float:
    """Convert a value to a float, NaN when it cannot be converted.

    Parameters
    ----------
    value : object
        Cell of the `drop_m` column. Set in `terrain.bed.barriers_of`.

    Returns
    -------
    float
        The number, or NaN.
    """
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return math.nan


def window_channel(
    channel: np.ndarray,
    transform: tuple[float, float, float, float, float, float],
    bounds: tuple[float, float, float, float],
    margin_m: float = Bed().window_margin,
) -> np.ndarray:
    """A copy of `channel` kept only inside `bounds` (xmin, ymin, xmax, ymax) widened by a margin.

    Parameters
    ----------
    channel : np.ndarray
        Channel mask on the DEM grid, from `terrain.streams.active_channel`.
    transform : tuple[float, float, float, float, float, float]
        Affine transform of the grid in rasterio order (a, b, c, d, e, f). From `Raster.transform`.
    bounds : tuple[float, float, float, float]
        Extent of the domain (xmin, ymin, xmax, ymax) in m, from `Site.bounds`.
    margin_m : float, optional
        Width added around `bounds`, in m, from `[site.bed]`.

    Returns
    -------
    np.ndarray
        Copy of `channel`, zero outside the window.
    """
    xmin, ymin, xmax, ymax = bounds
    res_x, res_y, x0, y0 = float(transform[0]), -float(transform[4]), transform[2], transform[5]
    col0 = int(math.floor((xmin - margin_m - x0) / res_x))
    col1 = int(math.ceil((xmax + margin_m - x0) / res_x))
    row0 = int(math.floor((y0 - (ymax + margin_m)) / res_y))
    row1 = int(math.ceil((y0 - (ymin - margin_m)) / res_y))
    col0, col1 = max(col0, 0), min(col1, channel.shape[1])
    row0, row1 = max(row0, 0), min(row1, channel.shape[0])
    kept = np.zeros_like(channel)
    if col0 < col1 and row0 < row1:
        kept[row0:row1, col0:col1] = channel[row0:row1, col0:col1]
    return kept


# %% the bed of the ground
@dataclass(frozen=True)
class ConfluenceBlock:
    """One pooled block at a confluence, as the fit moved the bed there.

    `pixels` nodes, the largest lift and lowering in m, the exit of the block and the confluence
    pixels, as (x_m, y_m) in the CRS of the ground.

    Parameters
    ----------
    pixels : int
        Number of pixels in the block.
    max_raise_m : float
        Largest raise of the block, in m.
    max_lowering_m : float
        Largest lowering of the block, as a positive number in m.
    exit_m : tuple[float, float]
        Position (x, y) of the pixel whose receiver leaves the block.
    confluences_m : tuple[tuple[float, float], ...]
        Positions (x, y) of the confluence pixels of the block.
    """

    pixels: int
    max_raise_m: float
    max_lowering_m: float
    exit_m: tuple[float, float]
    confluences_m: tuple[tuple[float, float], ...]


@dataclass
class BedReport:
    """What the fit found and did on the channel pixels of the ground.

    Counts are pixels or nodes, the changes in m, `cuts` one row per snapped barrier with its
    position in m, `confluence_blocks` one `ConfluenceBlock` per pooled block at a confluence, so a
    user reads how far the bed was lifted or lowered there and in the closing pass.

    Parameters
    ----------
    parameters : dict[str, Any], optional
        Settings of the fit that the run records.
    channel_pixels : int, optional
        Number of pixels in the channel tree.
    lake_pixels : int, optional
        Number of valid channel pixels left out because they lie in a lake.
    gap_pixels : int, optional
        Number of tree pixels in the notch footprint.
    cuts : list[dict[str, Any]], optional
        One row per barrier snapped to the channel, with its kind, name, drop, position and climb.
    barriers_skipped : dict[str, int], optional
        Number of barriers left out, by reason.
    raised : int, optional
        Number of measured pixels raised.
    lowered : int, optional
        Number of measured pixels lowered.
    median_change_m : float, optional
        Median absolute change of the changed pixels, in m.
    max_change_m : float, optional
        Largest absolute change, in m.
    mean_bias_m : float, optional
        Mean of fitted minus raw level, in m.
    violations_before : int, optional
        Number of edges that rise downstream before the fit.
    rises_after_fit : int, optional
        Number of edges that still rise after the fit.
    violations_after : int, optional
        Number of edges short of the minimum drop before the closing pass.
    min_drop_max_lift_m : float, optional
        Largest lift the minimum drop gave a pixel, in m.
    closing_raised : int, optional
        Number of pixels raised by the closing pass.
    closing_max_raise_m : float, optional
        Largest raise of the closing pass, in m.
    climbs_at_cuts : int, optional
        Number of cut edges that climb downstream.
    confluence_blocks : list[ConfluenceBlock], optional
        Pooled blocks at a confluence.
    """

    parameters: dict[str, Any] = field(default_factory=dict)
    channel_pixels: int = 0
    lake_pixels: int = 0
    gap_pixels: int = 0
    cuts: list[dict[str, Any]] = field(default_factory=list)
    barriers_skipped: dict[str, int] = field(default_factory=dict)
    raised: int = 0
    lowered: int = 0
    median_change_m: float = 0.0
    max_change_m: float = 0.0
    mean_bias_m: float = 0.0
    violations_before: int = 0
    rises_after_fit: int = 0
    violations_after: int = 0
    min_drop_max_lift_m: float = 0.0
    closing_raised: int = 0
    closing_max_raise_m: float = 0.0
    climbs_at_cuts: int = 0
    confluence_blocks: list[ConfluenceBlock] = field(default_factory=list)


def bed_document(report: BedReport) -> dict[str, Any]:
    """The JSON document a run writes for the bed fit: the report as plain data.

    Parameters
    ----------
    report : BedReport
        Report of the bed fit, from `terrain.bed.regularize_bed`.

    Returns
    -------
    dict[str, Any]
        Dictionary of plain values.
    """
    return {
        "parameters": report.parameters,
        "channel_pixels": report.channel_pixels,
        "lake_pixels": report.lake_pixels,
        "gap_pixels": report.gap_pixels,
        "cut_pixels": len(report.cuts),
        "cuts": report.cuts,
        "barriers_skipped": report.barriers_skipped,
        "raised": report.raised,
        "lowered": report.lowered,
        "median_change_m": report.median_change_m,
        "max_change_m": report.max_change_m,
        "mean_bias_m": report.mean_bias_m,
        "violations_before": report.violations_before,
        "rises_after_fit": report.rises_after_fit,
        "violations_after": report.violations_after,
        "min_drop_max_lift_m": report.min_drop_max_lift_m,
        "closing_raised": report.closing_raised,
        "closing_max_raise_m": report.closing_max_raise_m,
        "climbs_at_cuts": report.climbs_at_cuts,
        "confluence_blocks": [
            {
                "pixels": block.pixels,
                "max_raise_m": block.max_raise_m,
                "max_lowering_m": block.max_lowering_m,
                "exit": [block.exit_m[0], block.exit_m[1]],
                "confluences": [[x, y] for x, y in block.confluences_m],
            }
            for block in report.confluence_blocks
        ],
    }


def regularize_bed(
    dem: Raster,
    pointer: Raster,
    channel: np.ndarray,
    options: Bed,
    barriers: Sequence[Barrier] = (),
    lakes: Sequence = (),
    gap: np.ndarray | None = None,
    snap_radius: float = Crossings().snap_radius,
) -> tuple[Raster, BedReport]:
    """Regularise the channel pixels of the ground and report the changes.

    `channel` is the boolean mask of the tree, `gap` the notch footprint, `snap_radius` the
    `[site.crossings]` radius that snaps a barrier to the channel. Only pixels that are channel,
    valid and outside every lake enter the tree. The result is the ground itself off the tree, on
    its grid and in its dtype.

    Parameters
    ----------
    dem : Raster
        Ground to fit, the routed DEM in float, after the notch when it is on. From `Site.routed`.
    pointer : Raster
        D8 pointer of the routing DEM, from `Site.pointer`.
    channel : np.ndarray
        Channel mask on the DEM grid, from `terrain.bed.window_channel`.
    options : Bed
        Settings of the fit, from `[site.bed]`.
    barriers : Sequence[Barrier], optional
        Weirs and dams that cut the tree, from `terrain.bed.barriers_of`.
    lakes : Sequence, optional
        Lake polygons whose pixels stay out of the tree, from `pipeline.ground.lakes_of`.
    gap : np.ndarray | None, optional
        Mask of the pixels a notch lowered, from `terrain.corrections.notch`, None for none.
    snap_radius : float, optional
        Largest distance from a barrier to its channel pixel, in m, from `[site.crossings]`.

    Returns
    -------
    ground : Raster
        Ground with the fitted bed on the tree pixels.
    report : BedReport
        Report of the fit.
    """
    from rasterio.features import geometry_mask
    from rasterio.transform import Affine, xy

    transform = Affine(*dem.transform)
    top = dem.values
    valid = np.isfinite(top)
    if dem.nodata is not None:
        valid &= top != dem.nodata
    report = BedReport(parameters={"min_slope": float(options.min_slope)})
    res_x, res_y = abs(float(transform.a)), abs(float(transform.e))
    on_tree = channel & valid
    if lakes:
        in_lake = geometry_mask(lakes, out_shape=top.shape, transform=transform, invert=True)
        report.lake_pixels = int(np.count_nonzero(on_tree & in_lake))
        on_tree &= ~in_lake
    pointer_codes = np.where(np.isfinite(pointer.values), pointer.values, 0).astype(int)
    tree = pixel_tree(on_tree, pointer_codes, res_x=res_x, res_y=res_y)
    out = np.array(top, copy=True)
    report.channel_pixels = tree.size
    if tree.size == 0:
        return replace(dem, values=out), report

    node_values = top[tree.rows, tree.cols].astype(float)
    is_gap = (
        np.zeros(tree.size, dtype=bool)
        if gap is None
        else np.asarray(gap[tree.rows, tree.cols], dtype=bool)
    )
    xs, ys = xy(transform, tree.rows, tree.cols)
    xs, ys = np.asarray(xs, dtype=float), np.asarray(ys, dtype=float)
    cut, cut_rows = _cuts(xs, ys, tree.receiver, barriers, lakes, snap_radius, report)
    fit = fit_bed_on_tree(
        node_values,
        tree.receiver,
        tree.edge_length,
        gap=is_gap,
        cut=cut,
        min_slope=options.min_slope,
        gap_weight=options.gap_weight,
        flat_tolerance=options.flat_tolerance,
        change_threshold=options.change_threshold,
    )
    out[tree.rows, tree.cols] = fit.values.astype(out.dtype)

    report.gap_pixels = int(is_gap.sum())
    report.raised = fit.raised
    report.lowered = fit.lowered
    report.median_change_m = fit.median_change_m
    report.max_change_m = fit.max_change_m
    report.mean_bias_m = fit.mean_bias_m
    report.violations_before = fit.violations_before
    report.rises_after_fit = fit.rises_after_fit
    report.violations_after = fit.violations_after
    report.min_drop_max_lift_m = fit.min_drop_max_lift_m
    report.closing_raised = fit.closing_raised
    report.closing_max_raise_m = fit.closing_max_raise_m
    report.climbs_at_cuts = fit.climbs_at_cuts
    report.cuts = [
        {
            **row,
            "climb_m": (
                None
                if tree.receiver[node] < 0
                else max(float(fit.values[tree.receiver[node]] - fit.values[node]), 0.0)
            ),
        }
        for node, row in cut_rows
    ]
    report.confluence_blocks = _confluence_blocks(fit.blocks, cut, tree, xs, ys)
    return replace(dem, values=out), report


def _confluence_blocks(
    blocks: tuple[PooledBlock, ...],
    cut: np.ndarray,
    tree: PixelTree,
    xs: np.ndarray,
    ys: np.ndarray,
) -> list[ConfluenceBlock]:
    """Describe the pooled blocks at a confluence, largest change first.

    The position of a block is its confluence pixels (two givers or more, one of them in the block)
    and its exit, the member whose receiver leaves the block.

    Parameters
    ----------
    blocks : tuple[PooledBlock, ...]
        Pooled blocks of the fit, from `BedFit.blocks`.
    cut : np.ndarray
        Mask of the pixels whose edge to the receiver is cut. From `terrain.bed._cuts`.
    tree : PixelTree
        Tree of the channel pixels, from `terrain.bed.pixel_tree`.
    xs : np.ndarray
        x of the centre of each tree pixel, in the CRS of the ground. Set in
        `terrain.bed.regularize_bed`.
    ys : np.ndarray
        y of the centre of each tree pixel, in the CRS of the ground. Set in
        `terrain.bed.regularize_bed`.

    Returns
    -------
    list[ConfluenceBlock]
        One entry per block that holds a confluence.
    """
    down = np.where(cut, -1, tree.receiver)
    edges = np.flatnonzero(down >= 0)
    all_givers = np.bincount(down[edges], minlength=tree.size)
    out: list[ConfluenceBlock] = []
    for block in blocks:
        if not block.holds_confluence:
            continue
        nodes = block.nodes
        member = np.zeros(tree.size, dtype=bool)
        member[nodes] = True
        inner = nodes[(down[nodes] >= 0) & member[np.maximum(down[nodes], 0)]]
        inner_givers = np.bincount(down[inner], minlength=tree.size)
        confluences = nodes[(all_givers[nodes] >= 2) & (inner_givers[nodes] >= 1)]
        exits = nodes[(down[nodes] < 0) | ~member[np.maximum(down[nodes], 0)]]
        exit_node = int(exits[0]) if exits.size else int(nodes[0])
        out.append(
            ConfluenceBlock(
                pixels=int(nodes.size),
                max_raise_m=block.max_raise_m,
                max_lowering_m=block.max_lowering_m,
                exit_m=(float(xs[exit_node]), float(ys[exit_node])),
                confluences_m=tuple((float(xs[node]), float(ys[node])) for node in confluences),
            )
        )
    return out


def _cuts(
    xs: np.ndarray,
    ys: np.ndarray,
    receiver: np.ndarray,
    barriers: Sequence[Barrier],
    lakes: Sequence,
    snap_radius_m: float,
    report: BedReport,
) -> tuple[np.ndarray, list[tuple[int, dict[str, Any]]]]:
    """Cut the tree around the channel pixel nearest each barrier within the snap radius.

    Both edges of the snapped pixel are cut, so a snap on the crest or on the pond-side foot leaves
    the pond its own tree and the crest its own value.

    Parameters
    ----------
    xs : np.ndarray
        x of the centre of each tree pixel, in the CRS of the ground. Set in
        `terrain.bed.regularize_bed`.
    ys : np.ndarray
        y of the centre of each tree pixel, in the CRS of the ground. Set in
        `terrain.bed.regularize_bed`.
    receiver : np.ndarray
        Index of the downstream pixel of each tree pixel, -1 at a root. From `PixelTree.receiver`.
    barriers : Sequence[Barrier]
        Weirs and dams, from `terrain.bed.barriers_of`.
    lakes : Sequence
        Lake polygons, a barrier inside one is skipped. From `pipeline.ground.lakes_of`.
    snap_radius_m : float
        Largest distance from a barrier to its pixel, in m.
    report : BedReport
        Report that receives the counts of the skipped barriers. Set in
        `terrain.bed.regularize_bed`.

    Returns
    -------
    cut : np.ndarray
        Mask of the pixels whose edge to the receiver is cut.
    rows : list[tuple[int, dict[str, Any]]]
        One (pixel index, description) pair per snapped barrier.
    """
    import shapely

    cut = np.zeros(xs.size, dtype=bool)
    rows: list[tuple[int, dict[str, Any]]] = []
    if not barriers:
        return cut, rows
    centres = shapely.points(xs, ys)
    snapped: set[int] = set()
    skipped = report.barriers_skipped
    for barrier in barriers:
        geometry = barrier.geometry
        if any(lake.contains(geometry) for lake in lakes):
            skipped["in_lake"] = skipped.get("in_lake", 0) + 1
            continue
        x0, y0, x1, y1 = geometry.bounds
        near = np.flatnonzero(
            (xs >= x0 - snap_radius_m)
            & (xs <= x1 + snap_radius_m)
            & (ys >= y0 - snap_radius_m)
            & (ys <= y1 + snap_radius_m)
        )
        distance = shapely.distance(centres[near], geometry) if near.size else np.empty(0)
        if near.size == 0 or float(distance.min()) > snap_radius_m:
            skipped["off_channel"] = skipped.get("off_channel", 0) + 1
            continue
        node = int(near[int(np.argmin(distance))])
        if node in snapped:
            skipped["same_pixel"] = skipped.get("same_pixel", 0) + 1
            continue
        snapped.add(node)
        cut[node] = True
        cut[receiver == node] = True
        drop = barrier.drop_m
        rows.append(
            (
                node,
                {
                    "kind": barrier.kind,
                    "name": barrier.name,
                    "drop_m": None if not math.isfinite(drop) else float(drop),
                    "x": float(xs[node]),
                    "y": float(ys[node]),
                },
            )
        )
    return cut, rows
