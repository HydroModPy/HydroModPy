"""The descent D: where water goes on the model top, as a computation only.

Routing needs a surface on which every cell drains. The model top T is not one: projected
on a mesh it holds pits the routing DEM never had, and raising T would change the ground
the solver sees. D resolves this on a copy of T, filled by priority flood (Barnes,
Lehman and Mulla 2014) on the very graph that is descended, so each cell holds a
descending path to a base level; the copy never goes back to the solver. The seeds are
the domain rim plus the declared constant-head cells; lakes are traversed, never seeds;
channel cells follow the channel tree A through pinned receivers; off the channel the
flood rises by `2 * epsilon` per step, on it by `epsilon`, so a filled flat drains into
A. `outlet` replaces the rim by one cell, for a domain that is its catchment.
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass, field
from typing import Literal

import numpy as np

from hydromodpy.errors import TerrainError
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.routing import (
    DescentNumbers,
    DownhillGraph,
    DownslopeMetric,
    build_downslope_metric,
    cell_adjacency_from_face_connectivity,
    descent_tolerance,
    domain_edge_cells,
    resolve_diagonal_neighbors,
    resolve_outlet,
    shared_node_adjacency,
)
from hydromodpy.terrain.streams import d8_receivers

# %% refusals
BasinRule = Literal["near_point", "within_polygon", "largest_basin"]


def _bad_input(message: str) -> TerrainError:
    """Build the refusal of an invalid input of the descent (E1003).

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


def _cannot_drain(message: str) -> TerrainError:
    """Build the refusal of a cell that cannot drain (E1002).

    Parameters
    ----------
    message : str
        Sentence of the refusal.

    Returns
    -------
    TerrainError
        Error to raise.
    """
    return TerrainError(message, code="E1002")


# The flood.


# %% filling the depressions
def priority_flood(
    values: np.ndarray,
    adjacency: list[set[int]],
    seeds: np.ndarray,
    *,
    step: float | np.ndarray,
    pin: np.ndarray | None = None,
    tolerance: float = 0.0,
    every_cell: bool = False,
) -> tuple[np.ndarray, np.ndarray]:
    """Flood `values` from the seeds, always through the lowest rim (Barnes et al. 2014).

    It walks a neighbour list, so it serves a mesh of any cell arity. A non-finite value marks an
    inactive cell, never raised and never crossed. `step` is the slope added above the rim, one
    number or one value per raised cell. `pin` gives one receiver per cell (-1 for none): a pinned
    cell is entered from its pin only. A cell within `tolerance` above the level is raised like a
    cell below it. With `every_cell`, a finite cell never reached from a seed is refused.

    Parameters
    ----------
    values : np.ndarray
        Elevation of each cell, non-finite on inactive cells. Set in `terrain.descent.build_descent`
        or `terrain.descent.fill_depressions_on_graph`.
    adjacency : list[set[int]]
        Neighbour set of each cell.
    seeds : np.ndarray
        Boolean mask of the cells the flood starts from. Set in `terrain.descent.build_descent` or
        `terrain.descent.fill_depressions_on_graph`.
    step : float | np.ndarray
        Rise added above the flood level on a raised cell, one number or one value per cell.
    pin : np.ndarray | None, optional
        Receiver imposed on each cell, -1 for none. From `terrain.descent._resolve_pins`.
    tolerance : float, optional
        Height above the flood level under which a cell is still raised. From
        `terrain.descent._flood_tolerance`.
    every_cell : bool, optional
        Refuse a finite cell the flood never reaches.

    Returns
    -------
    surface : np.ndarray
        Flooded copy of `values`, one-dimensional.
    raised : np.ndarray
        Boolean mask of the raised cells.
    """
    surface = np.array(values, dtype="float64").reshape(-1)
    visited = ~np.isfinite(surface)
    raised = np.zeros(surface.size, dtype=bool)
    rise = np.broadcast_to(np.asarray(step, dtype="float64"), surface.shape)
    donors: dict[int, list[int]] = {}
    if pin is not None:
        for cell in np.flatnonzero(pin >= 0).tolist():
            donors.setdefault(int(pin[cell]), []).append(cell)

    frontier: list[tuple[float, int]] = []
    for cell in np.flatnonzero(np.asarray(seeds, dtype=bool).reshape(-1)).tolist():
        visited[cell] = True
        heapq.heappush(frontier, (float(surface[cell]), cell))
    while frontier:
        level, cell = heapq.heappop(frontier)
        neighbours = adjacency[cell]
        if donors and cell in donors:
            neighbours = [*neighbours, *donors[cell]]
        for neighbour in neighbours:
            if visited[neighbour]:
                continue
            if pin is not None and pin[neighbour] >= 0 and pin[neighbour] != cell:
                continue
            visited[neighbour] = True
            if surface[neighbour] <= level + tolerance:
                surface[neighbour] = level + rise[neighbour]
                raised[neighbour] = True
            heapq.heappush(frontier, (float(surface[neighbour]), neighbour))

    if every_cell:
        unreached = np.flatnonzero(~visited)
        if unreached.size:
            raise _cannot_drain(
                f"{unreached.size} cell(s) are never reached from a seed (first: "
                f"{int(unreached[0])}), the pinned cells around them are entered only from "
                "pins that lie beyond them: check the channel pins"
            )
    return surface, raised


@dataclass(frozen=True, slots=True)
class DepressionFillReport:
    """The filled surface and what the flood had to raise.

    Parameters
    ----------
    surface : np.ndarray
        Filled elevation of each cell.
    n_filled : int
        Number of cells raised by more than half the rise of one step.
    max_fill : float
        Largest raise of these cells.
    """

    surface: np.ndarray
    n_filled: int
    max_fill: float


def fill_depressions_on_graph(
    values: np.ndarray,
    adjacency: list[set[int]],
    outlets: np.ndarray,
    *,
    epsilon: float = DescentNumbers().fill_rise,
) -> DepressionFillReport:
    """Raise every closed depression of `values` to its spill level.

    `outlets` is the mask of the cells water may leave through. An empty mask would raise every cell
    to the highest rim, so it is refused.

    Parameters
    ----------
    values : np.ndarray
        Elevation of each cell, non-finite on inactive cells. Set in
        `model.descent.closed_depressions` or `terrain.network._conditioned_receiver_graph`.
    adjacency : list[set[int]]
        Neighbour set of each cell. From `terrain.routing.cell_adjacency_from_face_connectivity` or
        set in `terrain.network._conditioned_receiver_graph`.
    outlets : np.ndarray
        Boolean mask of the cells water may leave through. From `terrain.routing.domain_edge_cells`.
    epsilon : float, optional
        Rise added per step above the spill level.

    Returns
    -------
    DepressionFillReport
        Filled surface and what was raised.
    """
    surface = np.array(values, dtype="float64").reshape(-1)
    finite = np.isfinite(surface)
    seeds = np.asarray(outlets, dtype=bool).reshape(-1)
    if seeds.size != surface.size:
        raise _bad_input(f"the outlet mask holds {seeds.size} cells, the surface {surface.size}")
    seeds = seeds & finite
    if not np.any(seeds):
        raise _bad_input(
            "no finite outlet to flood from, every cell would be raised to the highest rim: "
            "declare at least one outlet on a finite cell"
        )
    if len(adjacency) != surface.size:
        raise _bad_input(f"the adjacency holds {len(adjacency)} cells, the surface {surface.size}")

    original = surface.copy()
    surface, _ = priority_flood(surface, adjacency, seeds, step=epsilon)
    raised = finite & (surface > original + epsilon / 2.0)
    return DepressionFillReport(
        surface=surface,
        n_filled=int(np.count_nonzero(raised)),
        max_fill=float(np.max(surface[raised] - original[raised])) if np.any(raised) else 0.0,
    )


# The pins.


def _mask_of(values: np.ndarray, n_cells: int, name: str) -> np.ndarray:
    """Flatten a mask and check that it has one value per cell.

    Parameters
    ----------
    values : np.ndarray
        Mask over the cells.
    n_cells : int
        Number of cells of the top. Set in `terrain.descent.build_descent`.
    name : str
        Name of the mask in the refusal.

    Returns
    -------
    np.ndarray
        Boolean array of length `n_cells`.
    """
    mask = np.asarray(values, dtype=bool).reshape(-1)
    if mask.size != n_cells:
        raise _bad_input(f"{name} holds {mask.size} cells, the top {n_cells}")
    return mask


def _refuse_pin_cycle(pin: np.ndarray) -> None:
    """Refuse pins that close a loop, naming a cell of it.

    Parameters
    ----------
    pin : np.ndarray
        Pinned receiver of each cell, -1 where free. Set in `terrain.descent._resolve_pins` or
        `terrain.descent.pin_channel`.
    """
    state = np.zeros(pin.size, dtype=np.int8)  # 0 new, 1 on the current path, 2 done
    for start in np.flatnonzero(pin >= 0).tolist():
        path: list[int] = []
        cell = start
        while cell >= 0 and state[cell] == 0:
            state[cell] = 1
            path.append(cell)
            cell = int(pin[cell])
        if cell >= 0 and state[cell] == 1:
            raise _bad_input(
                f"the pins hold a cycle through cell {cell}, so the channel pointer and "
                "accumulation disagree: check the channel tree"
            )
        state[path] = 2


def _resolve_pins(
    pinned_receiver: np.ndarray | None,
    channel: np.ndarray | None,
    routable: np.ndarray,
    on_graph: np.ndarray,
    lakes: np.ndarray,
    n_cells: int,
) -> tuple[np.ndarray, np.ndarray]:
    """Validate the channel and its pins; return `(channel mask, pins)` on the graph.

    Parameters
    ----------
    pinned_receiver : np.ndarray | None
        Receiver imposed on each cell, -1 where free, None for none.
    channel : np.ndarray | None
        Boolean mask of the channel cells, None without a channel.
    routable : np.ndarray
        Boolean mask of the cells of the graph. From `terrain.descent._mask_of`.
    on_graph : np.ndarray
        Routable cells with a finite top. Set in `terrain.descent.build_descent`.
    lakes : np.ndarray
        Lake number of each cell, -1 off the lakes. From `terrain.descent._lake_ids`.
    n_cells : int
        Number of cells. Set in `terrain.descent.build_descent`.

    Returns
    -------
    channel : np.ndarray
        Boolean mask of the channel cells on the graph.
    pin : np.ndarray
        Pinned receiver of each cell, -1 where free.
    """
    pin = np.full(n_cells, -1, dtype=int)
    if pinned_receiver is not None:
        values = np.asarray(pinned_receiver).reshape(-1)
        if values.size != n_cells:
            raise _bad_input(f"pinned_receiver holds {values.size} cells, the top {n_cells}")
        if values.size and not np.issubdtype(values.dtype, np.integer):
            raise _bad_input("pinned_receiver must hold integer cell ids, -1 where free")
        out_of_range = np.flatnonzero((values < -1) | (values >= n_cells))
        if out_of_range.size:
            cell = int(out_of_range[0])
            raise _bad_input(
                f"cell {cell} is pinned to {int(values[cell])}, outside [-1, {n_cells})"
            )
        pin = values.astype(int, copy=True)

    if channel is None:
        if np.any(pin >= 0):
            raise _bad_input("pinned_receiver needs channel, a pin runs between channel cells")
        return np.zeros(n_cells, dtype=bool), pin
    channel_mask = _mask_of(channel, n_cells, "channel")
    donors = np.flatnonzero(pin >= 0)
    targets = pin[donors]
    for failed, cells, message in (
        (
            channel_mask & ~routable,
            np.arange(n_cells),
            "cell {} is a channel cell off the routable graph",
        ),
        (
            channel_mask & (lakes >= 0),
            np.arange(n_cells),
            "cell {} is a channel cell inside a lake",
        ),
        (~channel_mask[donors], donors, "cell {} is pinned but is not a channel cell"),
        (~on_graph[donors], donors, "cell {} is pinned but has no finite top on the graph"),
        (lakes[targets] >= 0, donors, "cell {} is pinned onto a lake cell"),
        (~channel_mask[targets], donors, "cell {} is pinned onto a cell outside the channel"),
        (~on_graph[targets], donors, "cell {} is pinned onto a cell off the graph"),
    ):
        if np.any(failed):
            raise _bad_input(message.format(int(cells[np.flatnonzero(failed)[0]])))
    _refuse_pin_cycle(pin)
    return channel_mask & on_graph, pin


# The descent.


# %% the descent of a grid
@dataclass(frozen=True, slots=True)
class DescentBasin:
    """The cells that drain through the outlet.

    `mask` holds the outlet, `rule` says how the outlet was found (near a point, within the
    watershed polygon, or the largest basin of the domain), `seeded_at_outlet` says D was flooded
    from it.

    Parameters
    ----------
    mask : np.ndarray
        Boolean mask of the cells of the basin.
    outlet : int
        Index of the outlet cell.
    rule : BasinRule
        Rule that found the outlet.
    area_m2 : float
        Area of the basin, in m2.
    seeded_at_outlet : bool
        True when the flood was seeded at the outlet.
    """

    mask: np.ndarray
    outlet: int
    rule: BasinRule
    area_m2: float
    seeded_at_outlet: bool

    @property
    def is_catchment(self) -> bool:
        """Whether the basin closes a catchment, not just the largest basin of the domain."""
        return self.rule != "largest_basin"


@dataclass(frozen=True, slots=True)
class Descent:
    """A filled copy of the model top and the receiver graph it defines.

    `base_level` holds the flood seeds (the rim of the routable domain plus the declared
    constant-head cells, which `constant_head` flags apart). Every routable cell outside it has a
    receiver and the chains never cycle. `raised` flags the cells the flood raised, `pinned` the
    channel cells whose receiver is their pin, and the report counts them apart from the lakes
    (`n_raised`/`n_lake_flooded`/`n_pinned_raised` with their maxima). `adjacency` holds the
    neighbour sets the flood walked, `dam_foot` the cells below the dams, `basin` the basin at the
    outlet.

    Parameters
    ----------
    metric : DownslopeMetric
        Downslope metric, which holds the receiver graph.
    surface : np.ndarray
        Filled copy of the top, one value per cell.
    adjacency : list[set[int]] | None
        Neighbour set of each cell, None once dropped.
    base_level : np.ndarray
        Boolean mask of the flood seeds.
    constant_head : np.ndarray
        Boolean mask of the constant-head cells among the seeds.
    raised : np.ndarray
        Boolean mask of the cells the flood raised.
    lake_of : np.ndarray
        Lake number of each cell, -1 off the lakes.
    channel : np.ndarray
        Boolean mask of the channel cells.
    pinned : np.ndarray
        Boolean mask of the cells whose receiver is their pin.
    n_raised : int
        Number of raised cells outside the lakes.
    max_raise_m : float
        Largest raise outside the lakes, in m.
    n_lake_flooded : int
        Number of raised lake cells.
    max_lake_flood_m : float
        Largest raise of a lake cell, in m.
    n_pinned_raised : int
        Number of raised pinned cells.
    max_pinned_raise_m : float
        Largest raise of a pinned cell, in m.
    dam_foot : np.ndarray, optional
        Indices of the cells below the dams.
    basin : DescentBasin | None, optional
        Basin at the outlet, None when not computed.
    """

    metric: DownslopeMetric
    surface: np.ndarray
    adjacency: list[set[int]] | None
    base_level: np.ndarray
    constant_head: np.ndarray
    raised: np.ndarray
    lake_of: np.ndarray
    channel: np.ndarray
    pinned: np.ndarray
    n_raised: int
    max_raise_m: float
    n_lake_flooded: int
    max_lake_flood_m: float
    n_pinned_raised: int
    max_pinned_raise_m: float
    dam_foot: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int64))
    basin: DescentBasin | None = None

    @property
    def receiver(self) -> np.ndarray:
        """Receiver of each cell, -1 at an outlet or off the graph."""
        return self.metric.graph.downstream


def stopping_receiver(descent: Descent) -> np.ndarray:
    """Receiver of a walk that ends where water leaves the model: -1 on constant head.

    Parameters
    ----------
    descent : Descent
        Filled top and its receivers, from `terrain.descent.build_descent`.

    Returns
    -------
    np.ndarray
        Receiver of each cell, -1 on constant head.
    """
    return np.where(descent.constant_head, -1, descent.receiver)


def drains_to(descent: Descent, outlet: int) -> np.ndarray:
    """Cells whose receiver chain passes through `outlet`, outlet included.

    Parameters
    ----------
    descent : Descent
        Filled top and its receivers, from `terrain.descent.build_descent`.
    outlet : int
        Index of the outlet cell. From `terrain.routing.resolve_outlet`.

    Returns
    -------
    np.ndarray
        Boolean mask over the cells.
    """
    receiver = descent.receiver
    outlet = int(outlet)
    if not descent.metric.graph.active[outlet]:
        raise _bad_input(f"cell {outlet} is off the descended graph, it closes no basin")
    inside = np.zeros(receiver.size, dtype=bool)
    inside[outlet] = True
    # Ascending surface: a receiver is strictly lower than its donor, so it is settled
    # before every cell that drains into it.
    for cell in descent.metric.graph.order[::-1].tolist():
        target = int(receiver[cell])
        if target >= 0 and inside[target]:
            inside[cell] = True
    return inside


def active_surface_mask(topography: np.ndarray, *, nodata_floor: float = -9000.0) -> np.ndarray:
    """True for the cells with a finite surface above the no-data floor.

    Parameters
    ----------
    topography : np.ndarray
        Elevation of each cell. Set in `terrain.network.build_network_geometry`.
    nodata_floor : float, optional
        Value at or below which a cell holds no data.

    Returns
    -------
    np.ndarray
        One-dimensional boolean mask.
    """
    surface = np.asarray(topography, dtype=float).reshape(-1)
    return np.isfinite(surface) & (surface > float(nodata_floor))


def _lake_ids(lake_of: np.ndarray | None, n_cells: int, on_graph: np.ndarray) -> np.ndarray:
    """Check the lake numbers of the cells.

    Parameters
    ----------
    lake_of : np.ndarray | None
        Lake number of each cell, -1 off the lakes, None without lakes.
    n_cells : int
        Number of cells. Set in `terrain.descent.build_descent`.
    on_graph : np.ndarray
        Routable cells with a finite top. Set in `terrain.descent.build_descent`.

    Returns
    -------
    np.ndarray
        Integer lake number of each cell.
    """
    lakes = (
        np.full(n_cells, -1, dtype=int)
        if lake_of is None
        else np.asarray(lake_of, dtype=int).reshape(-1).copy()
    )
    if lakes.size != n_cells:
        raise _bad_input(f"lake_of holds {lakes.size} cells, the top {n_cells}")
    stranded = (lakes >= 0) & ~on_graph
    if np.any(stranded):
        raise _bad_input(
            f"{int(stranded.sum())} lake cell(s) are not routable or have no finite top, "
            "and a lake is crossed by the descent: put its cells on the graph"
        )
    return lakes


def _rim_seeds(
    outlet: int | None,
    adjacency: list[set[int]],
    face_node_connectivity: np.ndarray,
    on_graph: np.ndarray,
) -> np.ndarray:
    """Seed the flood at the domain rim, or at the outlet alone for a domain that is its catchment.

    A part detached from the outlet keeps its rim, or no flood would reach it.

    Parameters
    ----------
    outlet : int | None
        Index of the outlet cell, None to seed the whole rim. From `terrain.routing.resolve_outlet`.
    adjacency : list[set[int]]
        Neighbour set of each cell. Set in `terrain.descent.build_descent`.
    face_node_connectivity : np.ndarray
        Node indices of each cell, padded.
    on_graph : np.ndarray
        Routable cells with a finite top. Set in `terrain.descent.build_descent`.

    Returns
    -------
    np.ndarray
        Boolean mask of the seeds.
    """
    if outlet is None:
        return domain_edge_cells(face_node_connectivity, on_graph)
    outlet = int(outlet)
    if not 0 <= outlet < on_graph.size or not on_graph[outlet]:
        raise _bad_input(f"the outlet cell {outlet} is off the descended graph")
    reached = np.zeros(on_graph.size, dtype=bool)
    reached[outlet] = True
    frontier = [outlet]
    while frontier:
        following: list[int] = []
        for cell in frontier:
            for neighbour in adjacency[cell]:
                if on_graph[neighbour] and not reached[neighbour]:
                    reached[neighbour] = True
                    following.append(neighbour)
        frontier = following
    seeds = domain_edge_cells(face_node_connectivity, on_graph) & ~reached
    seeds[outlet] = True
    return seeds


def _flood_tolerance(values: np.ndarray) -> float:
    """Compute twice the descent tolerance of the receiver graph, measured on the filled range.

    See `routing.descent_tolerance`. The result is a little wider than the range of the top: a cell
    within it above the flood level is raised like a cell below it.

    Parameters
    ----------
    values : np.ndarray
        Finite elevations of the top. Set in `terrain.descent.build_descent`.

    Returns
    -------
    float
        Tolerance, in the unit of `values`.
    """
    span = float(np.ptp(values)) if values.size else 0.0
    return 2.0 * descent_tolerance(span)


def _check_every_cell_drains(
    receiver: np.ndarray, surface: np.ndarray, must_drain: np.ndarray
) -> None:
    """Refuse a descent with a cell that has no receiver or a link that does not descend.

    Parameters
    ----------
    receiver : np.ndarray
        Receiver of each cell, -1 for none. From `DownhillGraph.downstream`.
    surface : np.ndarray
        Filled elevation of each cell. From `terrain.descent.priority_flood`.
    must_drain : np.ndarray
        Boolean mask of the cells that need a receiver. Set in `terrain.descent.build_descent`.
    """
    no_way_down = must_drain & (receiver < 0)
    if np.any(no_way_down):
        raise _cannot_drain(
            f"{int(no_way_down.sum())} cell(s) of the descent have no receiver although the "
            f"flood reached each from a lower cell (first: {int(np.flatnonzero(no_way_down)[0])})"
        )
    donors = np.flatnonzero(receiver >= 0)
    climbing = donors[~(surface[receiver[donors]] < surface[donors])]
    if climbing.size:
        raise _cannot_drain(
            f"{climbing.size} receiver link(s) of the descent do not descend (first from "
            f"cell {int(climbing[0])}), so the chains could cycle: check the pins"
        )


def build_descent(
    top: np.ndarray,
    face_node_connectivity: np.ndarray,
    *,
    centroids: np.ndarray,
    routable: np.ndarray,
    base_level: np.ndarray | None = None,
    lake_of: np.ndarray | None = None,
    pinned_receiver: np.ndarray | None = None,
    channel: np.ndarray | None = None,
    diagonal_neighbors: bool = True,
    epsilon: float = DescentNumbers().fill_rise,
    outlet: int | None = None,
) -> Descent:
    """Fill a copy of `top` on the descended graph and build its receivers.

    `routable` names the cells of the graph, lake cells included. `base_level` adds the
    constant-head cells as seeds. `lake_of` holds the lake id of each cell. `centroids` are the
    points `top` was sampled at. Refuses an array that does not match the mesh, a lake cell that is
    not routable, a bad pin (out of range, off the channel, onto a lake or off the graph, or closing
    a cycle), an outlet off the graph, and a cell with no way down.

    Parameters
    ----------
    top : np.ndarray
        Elevation of the model top of each cell, in m.
    face_node_connectivity : np.ndarray
        Node indices of each cell, padded, from `grid.geometry`.
    centroids : np.ndarray
        Points (x, y) the top was sampled at, from `Grid.centres`.
    routable : np.ndarray
        Boolean mask of the cells of the graph.
    base_level : np.ndarray | None, optional
        Boolean mask of the constant-head cells, None for none.
    lake_of : np.ndarray | None, optional
        Lake number of each cell, -1 off the lakes, None without lakes.
    pinned_receiver : np.ndarray | None, optional
        Receiver imposed on each channel cell, -1 where free, from `terrain.descent.pin_channel`.
    channel : np.ndarray | None, optional
        Boolean mask of the channel cells, from `terrain.descent.pin_channel`.
    diagonal_neighbors : bool, optional
        Ask for neighbours that share a node, not only a face.
    epsilon : float, optional
        Rise per step on a filled flat, in m, from `[site.descent]` `fill_rise`.
    outlet : int | None, optional
        Cell that replaces the rim as seed, None to seed the rim. From
        `terrain.routing.resolve_outlet`.

    Returns
    -------
    Descent
        Filled top and its receivers.
    """
    surface_in = np.asarray(top, dtype=float).reshape(-1)
    n_cells = int(surface_in.size)
    routable_mask = _mask_of(routable, n_cells, "routable")
    on_graph = routable_mask & np.isfinite(surface_in)
    constant_head = np.zeros(n_cells, dtype=bool)
    if base_level is not None:
        constant_head = _mask_of(base_level, n_cells, "base_level") & on_graph
    lakes = _lake_ids(lake_of, n_cells, on_graph)

    use_diagonals = resolve_diagonal_neighbors(
        face_node_connectivity, n_cells=n_cells, requested=bool(diagonal_neighbors)
    )
    adjacency = (
        shared_node_adjacency(face_node_connectivity, n_cells=n_cells)
        if use_diagonals
        else cell_adjacency_from_face_connectivity(face_node_connectivity, n_cells=n_cells)
    )
    seeds = _rim_seeds(outlet, adjacency, face_node_connectivity, on_graph) | constant_head
    if not np.any(seeds):
        raise _cannot_drain(
            "the descent has no seed, no routable cell lies on the domain rim: "
            "declare a routable rim, an outlet or constant-head cells"
        )
    channel_mask, pin = _resolve_pins(
        pinned_receiver, channel, routable_mask, on_graph, lakes, n_cells
    )
    pin[seeds] = -1
    pinned = pin >= 0

    step = np.where(channel_mask | ~np.any(channel_mask), float(epsilon), 2.0 * float(epsilon))
    tolerance = _flood_tolerance(surface_in[on_graph])
    surface, raised = priority_flood(
        np.where(on_graph, surface_in, np.nan),
        adjacency,
        seeds,
        step=step,
        pin=pin,
        tolerance=tolerance,
        every_cell=True,
    )

    metric = build_downslope_metric(
        surface,
        face_node_connectivity,
        centroids=centroids,
        inactive_mask=~on_graph,
        diagonal_neighbors=use_diagonals,
        adjacency=adjacency,
    )
    # Send each pinned cell to its pin; a pin is strictly lower than its donor, so the
    # descending order still holds.
    pinned = pin >= 0
    metric.graph.downstream[pinned] = pin[pinned]
    if np.any(pinned):
        delta = metric.centroids[pinned] - metric.centroids[pin[pinned]]
        metric.edge_length[pinned] = np.hypot(delta[:, 0], delta[:, 1])
    _check_every_cell_drains(metric.graph.downstream, surface, on_graph & ~seeds)
    rise = surface - surface_in
    lake = lakes >= 0
    return Descent(
        metric=metric,
        surface=surface,
        adjacency=adjacency,
        base_level=seeds,
        constant_head=constant_head,
        raised=raised,
        lake_of=lakes,
        channel=channel_mask,
        pinned=pinned,
        n_raised=int(np.count_nonzero(raised & ~lake)),
        max_raise_m=float(np.max(rise[raised & ~lake])) if np.any(raised & ~lake) else 0.0,
        n_lake_flooded=int(np.count_nonzero(raised & lake)),
        max_lake_flood_m=float(np.max(rise[raised & lake])) if np.any(raised & lake) else 0.0,
        n_pinned_raised=int(np.count_nonzero(raised & pinned)),
        max_pinned_raise_m=float(np.max(rise[raised & pinned])) if np.any(raised & pinned) else 0.0,
    )


# %% the basin of the outlet
def descent_basin(
    descent: Descent,
    *,
    cell_area_m2: np.ndarray,
    near: tuple[float, float] | None = None,
    within: np.ndarray | None = None,
    seeded_at_outlet: bool = False,
    rings: int = DescentNumbers().snap_rings,
) -> DescentBasin:
    """The basin of D at the outlet of the catchment.

    The outlet follows `resolve_outlet` (see `routing`). The basin follows the receivers
    and not the stopping receiver, so it continues through a constant-head cell that
    has a lower neighbour; a constant-head cell with none is a sink and the cells
    draining into it stay outside.

    Parameters
    ----------
    descent : Descent
        Filled top and its receivers, from `terrain.descent.build_descent`.
    cell_area_m2 : np.ndarray
        Area of each cell in m2, from `Grid.area`.
    near : tuple[float, float] | None, optional
        Point (x, y) the outlet is snapped near, from `Site.outlet`, None for no point.
    within : np.ndarray | None, optional
        Boolean mask of the cells of the watershed, None without one. Set in
        `model.descent.descent_of`.
    seeded_at_outlet : bool, optional
        Recorded on the result, True when the flood was seeded at the outlet. Set in
        `model.descent.descent_of`.
    rings : int, optional
        Rings of neighbours searched around the point, from `[site.descent]` `snap_rings`.

    Returns
    -------
    DescentBasin
        Basin at the outlet.
    """
    areas = np.asarray(cell_area_m2, dtype=float).reshape(-1)
    if areas.size != descent.receiver.size:
        raise _bad_input(
            f"cell_area_m2 holds {areas.size} cells, the descent {descent.receiver.size}"
        )
    if near is not None and descent.adjacency is None:
        raise _bad_input(
            "snapping the outlet near a point needs the adjacency of D, compute the basin "
            "before D drops it"
        )
    rule: BasinRule = (
        "near_point"
        if near is not None
        else "within_polygon"
        if within is not None
        else "largest_basin"
    )
    outlet = resolve_outlet(
        descent.metric,
        near=near,
        within=within,
        adjacency=descent.adjacency,
        rings=rings,
        cell_area_m2=areas,
    )
    mask = drains_to(descent, outlet)
    return DescentBasin(
        mask=mask,
        outlet=outlet,
        rule=rule,
        area_m2=float(np.where(np.isfinite(areas), areas, 0.0)[mask].sum()),
        seeded_at_outlet=bool(seeded_at_outlet),
    )


def descent_graph(receiver: np.ndarray, surface: np.ndarray) -> DownhillGraph:
    """Rebuild the receiver graph of a stored descent from its two arrays.

    Every link of D strictly descends, so ordering the cells by descending surface gives the
    donors-first order, and the routable cells are the finite ones.

    Parameters
    ----------
    receiver : np.ndarray
        Stored receiver of each cell, -1 for none.
    surface : np.ndarray
        Stored filled elevation of each cell, non-finite off the graph.

    Returns
    -------
    DownhillGraph
        Receiver graph.
    """
    values = np.asarray(surface, dtype=float).reshape(-1)
    downstream = np.asarray(receiver, dtype=np.int64).reshape(-1)
    if downstream.size != values.size:
        raise _bad_input(
            f"the descent holds {downstream.size} receivers and {values.size} surface values"
        )
    active = np.isfinite(values)
    order_all = np.argsort(np.where(active, values, -np.inf), kind="stable")[::-1]
    return DownhillGraph(downstream=downstream, order=order_all[active[order_all]], active=active)


def dam_foot_cells(descent: Descent, spillway_seed_by_lake: dict[str, int]) -> np.ndarray:
    """List the cells below the dams, sorted: the toe cell of each lake whose spillway is declared.

    A toe that is a lake cell is dropped, the downstream lake has its own foot.

    Parameters
    ----------
    descent : Descent
        Filled top and its receivers, from `terrain.descent.build_descent`.
    spillway_seed_by_lake : dict[str, int]
        Dam toe cell of each lake with a spillway. Set in `model.descent.descent_of`.

    Returns
    -------
    np.ndarray
        Sorted cell indices, int64.
    """
    feet = {
        int(cell)
        for cell in spillway_seed_by_lake.values()
        if 0 <= int(cell) < descent.lake_of.size and descent.lake_of[int(cell)] < 0
    }
    return np.asarray(sorted(feet), dtype=np.int64)


# The channel tree A on the mesh.


# %% the channel network on the cells
@dataclass(frozen=True, slots=True)
class ChannelTree:
    """The channel network A on a window of its raster grid.

    `link` is true on the pixels of A, `pointer` holds the D8 codes of the routing DEM,
    `accumulation` its flow accumulation, `transform` the affine of the window.

    Parameters
    ----------
    link : np.ndarray
        Boolean mask of the pixels of A.
    pointer : np.ndarray
        D8 codes as integers, 0 where none.
    accumulation : np.ndarray
        Flow accumulation, 0 where unknown.
    transform : tuple[float, float, float, float, float, float]
        Affine transform of the window in rasterio order.
    """

    link: np.ndarray
    pointer: np.ndarray
    accumulation: np.ndarray
    transform: tuple[float, float, float, float, float, float]


@dataclass(frozen=True, slots=True, eq=False)
class ChannelExits:
    """What a mesh says about A, one entry per cell.

    `holds_a` is true for a cell with a pixel of A, `next_cell` is the first other cell the pointer
    reaches from the exit pixel (-1 when it ends first or leaves), `next_on_a` says whether it
    enters on a pixel of A.

    Parameters
    ----------
    holds_a : np.ndarray
        True for a cell that holds a pixel of A.
    next_cell : np.ndarray
        First other cell reached from the exit pixel, -1 when none.
    next_on_a : np.ndarray
        True when the pointer enters that cell on a pixel of A.
    """

    holds_a: np.ndarray
    next_cell: np.ndarray
    next_on_a: np.ndarray

    @property
    def n_cells(self) -> int:
        """Number of cells of the mesh."""
        return int(self.holds_a.size)


def read_channel_tree(
    link: Raster,
    pointer: Raster,
    accumulation: Raster,
    bounds: tuple[float, float, float, float],
) -> ChannelTree:
    """Read the window of A around `bounds` plus one pixel, from three rasters of one grid.

    A pointer that leaves the window leaves the mesh too.

    Parameters
    ----------
    link : Raster
        Raster of the channel network, positive on A, from `terrain.streams.active_channel`.
    pointer : Raster
        D8 pointer on the grid of `link`, from `Site.pointer`.
    accumulation : Raster
        Flow accumulation on the grid of `link`, from `Site.rasters`.
    bounds : tuple[float, float, float, float]
        Extent of the mesh (xmin, ymin, xmax, ymax), from the vertices of the grid. Set in
        `model.descent.channel_exits_of`.

    Returns
    -------
    ChannelTree
        Channel tree on the window.
    """
    for name, other in (("pointer", pointer), ("accumulation", accumulation)):
        if other.transform != link.transform or other.shape != link.shape:
            raise _bad_input(
                f"the channel tree rasters are misaligned, '{name}' does not share the grid of "
                "'link': rerun the river network on one DEM"
            )
    rows, cols = _window_around(link.transform, link.shape, bounds)
    window = (slice(rows[0], rows[1]), slice(cols[0], cols[1]))

    data = link.values[window]
    valid = np.isfinite(data) & (data > 0)
    if link.nodata is not None and float(link.nodata) > 0:
        valid &= data != link.nodata
    a, b, c, d, e, f = link.transform
    row0, col0 = rows[0], cols[0]
    return ChannelTree(
        link=valid,
        pointer=np.nan_to_num(pointer.values[window], nan=0.0).astype(np.int64),
        accumulation=np.nan_to_num(np.asarray(accumulation.values[window], dtype=float), nan=0.0),
        transform=(a, b, a * col0 + b * row0 + c, d, e, d * col0 + e * row0 + f),
    )


def _window_around(
    transform: tuple[float, ...], shape: tuple[int, int], bounds: tuple[float, float, float, float]
) -> tuple[tuple[int, int], tuple[int, int]]:
    """Pixel ranges covering `bounds` with one pixel of margin, clipped.

    Parameters
    ----------
    transform : tuple[float, ...]
        Affine transform of the raster. From `Raster.transform`.
    shape : tuple[int, int]
        Number of rows and of columns of the raster. From `Raster.shape`.
    bounds : tuple[float, float, float, float]
        Extent to cover (xmin, ymin, xmax, ymax). Set in `model.descent.channel_exits_of`.

    Returns
    -------
    rows : tuple[int, int]
        First row and end row of the window.
    cols : tuple[int, int]
        First column and end column of the window.
    """
    a, b, c, d, e, f = transform
    det = a * e - b * d
    xmin, ymin, xmax, ymax = bounds
    cols, rows = [], []
    for x in (xmin, xmax):
        for y in (ymin, ymax):
            cols.append((e * (x - c) - b * (y - f)) / det)
            rows.append((-d * (x - c) + a * (y - f)) / det)
    row0 = max(int(np.floor(min(rows))) - 1, 0)
    col0 = max(int(np.floor(min(cols))) - 1, 0)
    row1 = min(int(np.ceil(max(rows))) + 1, shape[0])
    col1 = min(int(np.ceil(max(cols))) + 1, shape[1])
    return (row0, max(row1, row0)), (col0, max(col1, col0))


def channel_exits(tree: ChannelTree, cell_labels: np.ndarray, *, n_cells: int) -> ChannelExits:
    """Project A onto the cells of a mesh.

    `cell_labels` is the cell number of each pixel of the window of `tree` (-1 where no cell lies).
    The exit pixel of a cell is its pixel of A with the largest accumulation. The pointer is
    followed from it to the first pixel in another cell, which gives `next_cell` and `next_on_a`.

    Parameters
    ----------
    tree : ChannelTree
        Channel tree on its window, from `terrain.descent.read_channel_tree`.
    cell_labels : np.ndarray
        Cell number of each pixel of the window, -1 where no cell lies, from
        `mesh.cells.rasterize_cell_ids`.
    n_cells : int
        Number of cells of the mesh, from `Grid.n_cells`.

    Returns
    -------
    ChannelExits
        Exits of A per cell.
    """
    empty = ChannelExits(
        np.zeros(n_cells, bool), np.full(n_cells, -1, int), np.zeros(n_cells, bool)
    )
    if not np.any(tree.link):
        return empty
    labels = np.asarray(cell_labels)
    if labels.shape != tree.link.shape:
        raise _bad_input(
            f"the cell numbers have shape {labels.shape} and the window of A {tree.link.shape}"
        )
    nrows, ncols = tree.link.shape
    flat_labels = np.where(labels < n_cells, labels, -1).reshape(-1)
    flat_link = tree.link.reshape(-1)
    a_pixels = np.flatnonzero(flat_link & (flat_labels >= 0))
    a_labels = flat_labels[a_pixels]
    if a_pixels.size == 0:
        return empty
    holds_a = np.zeros(n_cells, dtype=bool)
    holds_a[a_labels] = True

    # Exit pixel of each cell: the last of its A pixels sorted by accumulation.
    order = np.lexsort((tree.accumulation.reshape(-1)[a_pixels], a_labels))
    sorted_labels = a_labels[order]
    last = np.r_[sorted_labels[1:] != sorted_labels[:-1], True]
    receivers = d8_receivers(tree.pointer)
    next_cell = np.full(n_cells, -1, dtype=int)
    next_on_a = np.zeros(n_cells, dtype=bool)
    for cell, pixel in zip(
        sorted_labels[last].tolist(), a_pixels[order][last].tolist(), strict=True
    ):
        current = int(pixel)
        for _ in range(nrows * ncols):
            current = int(receivers[current])
            if current < 0:
                break
            other = int(flat_labels[current])
            if other == cell:
                continue
            next_cell[cell] = other
            next_on_a[cell] = bool(flat_link[current])
            break
    return ChannelExits(holds_a, next_cell, next_on_a)


def pin_channel(
    exits: ChannelExits, *, routable: np.ndarray, lake_of: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """`(pinned_receiver, channel)`: A projected onto the cells of a build.

    A channel cell is a routable, non-lake cell that holds a pixel of A, pinned to
    `next_cell` when the pointer enters that cell on a pixel of A and it is a channel
    cell too; otherwise the cell is an outlet of A and keeps the steepest descent. The
    pins are acyclic since the accumulation grows along the pointer; a cycle is refused.

    Parameters
    ----------
    exits : ChannelExits
        Exits of A per cell, from `terrain.descent.channel_exits`.
    routable : np.ndarray
        Boolean mask of the cells of the graph. Set in `model.descent.descent_of`.
    lake_of : np.ndarray
        Lake number of each cell, -1 off the lakes. Set in `model.descent.descent_of`.

    Returns
    -------
    pinned_receiver : np.ndarray
        Receiver imposed on each cell, -1 where free.
    channel : np.ndarray
        Boolean mask of the channel cells.
    """
    on_graph = np.asarray(routable, dtype=bool).reshape(-1)
    lakes = np.asarray(lake_of, dtype=int).reshape(-1)
    if not on_graph.size == lakes.size == exits.n_cells:
        raise _bad_input(
            f"the exits of A hold {exits.n_cells} cells, the routable mask {on_graph.size} "
            f"and the lake numbers {lakes.size}"
        )
    channel = exits.holds_a & on_graph & (lakes < 0)
    pinned = np.full(exits.n_cells, -1, dtype=int)
    follows = channel & exits.next_on_a & (exits.next_cell >= 0)
    follows[follows] = channel[exits.next_cell[follows]]
    pinned[follows] = exits.next_cell[follows]
    _refuse_pin_cycle(pinned)
    return pinned, channel
