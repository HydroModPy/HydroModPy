"""The descent D: where water goes on the model top, as a computation only.

Routing needs a surface on which every cell drains. The model top T is not one: projected
on a mesh it holds pits the routing DEM never had, and raising T until it drains would
change the ground the solver sees. D resolves this on a copy of T. The copy is filled so
each cell holds a descending path to a base level, and it never goes back to the solver.

The flood runs on the very graph that is descended. D floods with `priority_flood`, like
the stream criterion, with four differences. Its seeds include the constant-head cells
the caller declares. Its lakes are traversed, never seeds: a lake keeps its value of T,
floods to its spill level like any depression and drains through its outlet. Its channel
cells follow the channel tree A through pinned receivers. A cell a hair above the flood
level is raised too, so no receiver link drops below the tolerance of the graph.

A constant-head cell seeds the flood and keeps its steepest descent, like a rim seed, so
the accumulation crosses a river and the outlet still sums the whole domain. A walk that
must end where water leaves the model reads `stopping_receiver`.

`outlet` replaces the rim by one cell, for a domain that is the catchment itself. The
parts of the graph that do not hold the outlet keep their rim as seeds, since no flood
from the outlet reaches them.

`channel` flags the cells of A and `pinned_receiver` gives each channel cell the next
one along A (-1 where free). A pinned cell drains to its pin even where T climbs along A:
the flood visits it only from its pin and raises the copy there, so the pin is always
lower. Off the channel the flood rises by `2 * epsilon` per step, on it by `epsilon`, so a
filled flat climbs faster away from A than along it and drains into it.
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass, field, replace
from typing import Literal

import numpy as np

from hydromodpy.errors import TerrainError
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.engine import D8_WBT
from hydromodpy.terrain.routing import (
    DownhillGraph,
    DownslopeMetric,
    build_downslope_metric,
    cell_adjacency_from_face_connectivity,
    cell_centroids_from_mesh,
    domain_edge_cells,
    resolve_diagonal_neighbors,
    resolve_outlet,
    shared_node_adjacency,
)

DEFAULT_EPSILON_M = 1.0e-3
"""Slope added at each step inside a filled depression, in the unit of the surface. It
keeps the filled floor draining, which a steepest-descent graph needs to leave it."""

BASIN_VERSION = 1
"""Version of the basin rule, stored with the basin so a reader knows which rule made it."""

BasinRule = Literal["near_point", "within_polygon", "largest_basin"]


def _bad_input(message: str) -> TerrainError:
    return TerrainError(message, code="E1003")


def _cannot_drain(message: str) -> TerrainError:
    return TerrainError(message, code="E1002")


# The flood.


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
    """Flood `values` from the seeds, always through the lowest rim.

    This is the priority flood of Barnes, Lehman and Mulla (2014) over a neighbour list,
    so it serves a mesh of any cell arity. A non-finite value marks an inactive cell, never
    raised and never crossed. `step` is the slope added above the rim, one number or one
    value per cell taken at the cell that is raised. `pin` gives one receiver per cell
    (-1 for none): a pinned cell is entered from its pin only. A cell within `tolerance`
    above the level is raised like a cell below it. With `every_cell`, a finite cell never
    reached from a seed is refused.

    Returns the flooded copy and the mask of the cells set to `level + step`.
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
    """The filled surface and what the flood had to raise."""

    surface: np.ndarray
    n_filled: int
    max_fill: float

    @property
    def filled_fraction(self) -> float:
        """Share of the surface that was raised."""
        return float(self.n_filled) / float(self.surface.size) if self.surface.size else 0.0


def fill_depressions_on_graph(
    values: np.ndarray,
    adjacency: list[set[int]],
    outlets: np.ndarray,
    *,
    epsilon: float = DEFAULT_EPSILON_M,
) -> DepressionFillReport:
    """`values` with every closed depression raised to its spill level.

    `outlets` is the mask of the cells water may leave through, the whole rim of the domain
    in the standard form. An empty mask would raise every cell to the highest rim, so it is
    refused.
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


def cell_mask(values: np.ndarray, n_cells: int, name: str) -> np.ndarray:
    """`values` as a flat boolean mask of `n_cells` cells."""
    mask = np.asarray(values, dtype=bool).reshape(-1)
    if mask.size != n_cells:
        raise _bad_input(f"{name} holds {mask.size} cells, the top {n_cells}")
    return mask


def _first_cell(failed: np.ndarray, message: str) -> None:
    if np.any(failed):
        raise _bad_input(message.format(int(np.argmax(failed))))


def resolve_pins(
    pinned_receiver: np.ndarray | None,
    channel: np.ndarray | None,
    routable: np.ndarray,
    on_graph: np.ndarray,
    lakes: np.ndarray,
    n_cells: int,
) -> tuple[np.ndarray, np.ndarray]:
    """Validate the channel and its pins, and return `(channel mask, pins)` on the graph."""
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
    channel_mask = cell_mask(channel, n_cells, "channel")
    _first_cell(channel_mask & ~routable, "cell {} is a channel cell off the routable graph")
    _first_cell(channel_mask & (lakes >= 0), "cell {} is a channel cell inside a lake")

    donors = np.flatnonzero(pin >= 0)
    targets = pin[donors]
    checks = (
        (~channel_mask[donors], "cell {} is pinned but is not a channel cell"),
        (~on_graph[donors], "cell {} is pinned but has no finite top on the graph"),
        (lakes[targets] >= 0, "cell {} is pinned onto a lake cell"),
        (~channel_mask[targets], "cell {} is pinned onto a cell outside the channel"),
        (~on_graph[targets], "cell {} is pinned onto a cell off the graph"),
    )
    for failed, message in checks:
        if np.any(failed):
            raise _bad_input(message.format(int(donors[np.argmax(failed)])))
    refuse_pin_cycle(pin)
    return channel_mask & on_graph, pin


def refuse_pin_cycle(pin: np.ndarray) -> None:
    """Refuse pins that close a loop, naming a cell of it."""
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


def with_pins(metric: DownslopeMetric, pin: np.ndarray) -> DownslopeMetric:
    """`metric` with each pinned cell sent to its pin."""
    downstream = metric.graph.downstream.copy()
    pinned = pin >= 0
    downstream[pinned] = pin[pinned]
    edge_length = metric.edge_length.copy()
    if np.any(pinned):
        delta = metric.centroids[pinned] - metric.centroids[pin[pinned]]
        edge_length[pinned] = np.hypot(delta[:, 0], delta[:, 1])
    # A pin is strictly lower than its donor, so the descending order still holds.
    graph = DownhillGraph(
        downstream=downstream, order=metric.graph.order, active=metric.graph.active
    )
    return DownslopeMetric(
        graph=graph,
        edge_length=edge_length,
        centroids=metric.centroids,
        diagonal_neighbors=metric.diagonal_neighbors,
    )


# The descent.


@dataclass(frozen=True, slots=True)
class DescentBasin:
    """The cells that drain through the outlet of the catchment.

    `mask` holds the outlet. `rule` says how the outlet was found: near the closing point,
    inside the watershed polygon, or the largest basin of the domain when the run has
    neither. `seeded_at_outlet` says D was flooded from this outlet. `catchment_fraction`
    is the share of each cell inside the delineated polygon, None without one. It weights
    a catchment total and never changes `mask`.
    """

    mask: np.ndarray
    outlet: int
    rule: BasinRule
    area_m2: float
    seeded_at_outlet: bool
    catchment_fraction: np.ndarray | None = None

    @property
    def is_catchment(self) -> bool:
        """Whether the basin closes a catchment, not just the largest basin of the domain."""
        return self.rule != "largest_basin"


@dataclass(frozen=True, slots=True)
class Descent:
    """A filled copy of the model top and the receiver graph it defines.

    `base_level` holds the flood seeds, the rim of the routable domain and the declared
    constant-head cells that `constant_head` flags apart. Every routable cell outside it
    has a receiver, and the chains never cycle. A seed keeps its steepest descent, -1 only
    where no neighbour is lower. `raised` flags the cells the flood raised, lakes and pins
    included. `pinned` flags the channel cells whose receiver is their pin.

    The report keeps lake flooding apart from pit filling: `n_raised` and `max_raise_m`
    count the raised cells outside lakes, `n_lake_flooded` and `max_lake_flood_m` the lake
    cells, `n_pinned_raised` and `max_pinned_raise_m` the pinned cells.

    `adjacency` holds the neighbour sets the flood walked. It is the heavy part of D, and
    `without_adjacency` drops it once the basin is computed. `dam_foot` holds the cells
    below the dams and `basin` the basin at the outlet, both filled with `replace`.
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

    @property
    def routable(self) -> np.ndarray:
        """Cells of the descended graph."""
        return self.metric.graph.active

    @property
    def diagonal_neighbors(self) -> bool:
        """Whether the graph pairs cells by shared nodes (D8 on quads)."""
        return self.metric.diagonal_neighbors

    @property
    def n_channel(self) -> int:
        """Number of channel cells on the graph."""
        return int(np.count_nonzero(self.channel))

    @property
    def n_pinned(self) -> int:
        """Number of channel cells whose receiver is their pin."""
        return int(np.count_nonzero(self.pinned))


def without_adjacency(descent: Descent) -> Descent:
    """`descent` without its neighbour sets, for a model to keep."""
    return replace(descent, adjacency=None)


def stopping_receiver(descent: Descent) -> np.ndarray:
    """Receiver of a walk that ends where water leaves the model: -1 on constant head."""
    return np.where(descent.constant_head, -1, descent.receiver)


def drains_to(descent: Descent, outlet: int) -> np.ndarray:
    """Cells whose receiver chain passes through `outlet`, outlet included."""
    receiver = descent.receiver
    outlet = int(outlet)
    if not descent.routable[outlet]:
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
    """True for the cells with a finite surface above the no-data floor."""
    surface = np.asarray(topography, dtype=float).reshape(-1)
    return np.isfinite(surface) & (surface > float(nodata_floor))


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
    epsilon: float = DEFAULT_EPSILON_M,
    outlet: int | None = None,
) -> Descent:
    """Fill a copy of `top` on the descended graph and build its receivers.

    `routable` names the cells of the graph, lake cells included. `base_level` adds the
    constant-head cells as seeds. `lake_of` holds the lake id of each cell (-1 off the
    lakes). `centroids` are the points `top` was sampled at, one per cell. The module
    docstring says what the other arguments do.

    Refuses an array that does not match the mesh, a lake cell that is not routable, a pin
    that is out of range, leaves a non-channel cell, lands on a lake, a non-channel or an
    off-graph cell, or closes a cycle, an outlet off the graph, and a cell with no way down.
    """
    surface_in = np.asarray(top, dtype=float).reshape(-1)
    n_cells = int(surface_in.size)
    routable_mask = cell_mask(routable, n_cells, "routable")
    on_graph = routable_mask & np.isfinite(surface_in)
    constant_head = np.zeros(n_cells, dtype=bool)
    if base_level is not None:
        constant_head = cell_mask(base_level, n_cells, "base_level") & on_graph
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
    channel_mask, pin = resolve_pins(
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
    metric = with_pins(metric, pin)
    _check_every_cell_drains(metric.graph.downstream, surface, on_graph & ~seeds)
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
        **_raise_reports(surface - surface_in, raised, lakes >= 0, pinned),
    )


def _lake_ids(lake_of: np.ndarray | None, n_cells: int, on_graph: np.ndarray) -> np.ndarray:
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
    """The domain rim, or for a domain that is its catchment the outlet alone.

    The connected part that holds the outlet is seeded there alone. A part detached from
    it, an island the clip of the catchment left, keeps its rim, or no flood would reach it.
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
    """Twice the drop below which the receiver graph sees no descent.

    The graph measures its tolerance on the filled range, a little wider than the range of
    the top, and doubling it covers the difference.
    """
    span = float(np.ptp(values)) if values.size else 0.0
    return 2.0 * max(1.0e-9, 1.0e-9 * max(abs(span), 1.0))


def _check_every_cell_drains(
    receiver: np.ndarray, surface: np.ndarray, must_drain: np.ndarray
) -> None:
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


def _raise_reports(
    rise: np.ndarray, raised: np.ndarray, lake: np.ndarray, pinned: np.ndarray
) -> dict[str, int | float]:
    reports: dict[str, int | float] = {}
    for count, largest, selected in (
        ("n_raised", "max_raise_m", raised & ~lake),
        ("n_lake_flooded", "max_lake_flood_m", raised & lake),
        ("n_pinned_raised", "max_pinned_raise_m", raised & pinned),
    ):
        reports[count] = int(np.count_nonzero(selected))
        reports[largest] = float(np.max(rise[selected])) if reports[count] else 0.0
    return reports


def descent_basin(
    descent: Descent,
    *,
    cell_area_m2: np.ndarray,
    near: tuple[float, float] | None = None,
    within: np.ndarray | None = None,
    seeded_at_outlet: bool = False,
) -> DescentBasin:
    """The basin of D at the outlet of the catchment.

    The outlet follows `resolve_outlet`: the most drained cell within two rings of `near`,
    else inside `within`, else the largest basin of the domain. The basin follows the
    receivers and not the stopping receiver, so it continues through a constant-head cell
    that has a lower neighbour. A constant-head cell with none is a sink, and the cells
    draining into it stay outside.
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

    Every link of D strictly descends on its surface, so ordering the cells by descending
    surface gives the donors-before-receivers order. The routable cells are the ones the
    surface holds a value on.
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


def descent_from_stored_mesh(
    top: np.ndarray, face_node_connectivity: np.ndarray, vertices: np.ndarray
) -> Descent:
    """Rebuild D from a stored mesh, which carries no channel, constant head or lake.

    This D is the plain flood of the model top, seeded on the domain rim.
    """
    surface = np.asarray(top, dtype=float).reshape(-1)
    return build_descent(
        surface,
        face_node_connectivity,
        centroids=cell_centroids_from_mesh(vertices, face_node_connectivity),
        routable=active_surface_mask(surface),
    )


def dam_foot_cells(descent: Descent, spillway_seed_by_lake: dict[str, int]) -> np.ndarray:
    """Sorted cells below the dams: the toe cell of each lake whose spillway is declared.

    A toe that is a cell of a lake is dropped, since the downstream lake has its own foot.
    """
    feet = {
        int(cell)
        for cell in spillway_seed_by_lake.values()
        if 0 <= int(cell) < descent.lake_of.size and descent.lake_of[int(cell)] < 0
    }
    return np.asarray(sorted(feet), dtype=np.int64)


# The channel tree A on the mesh.


@dataclass(frozen=True, slots=True)
class ChannelTree:
    """The channel network A on a window of its raster grid.

    `link` is true on the pixels of A, `pointer` the D8 code of the routing DEM A was
    traced on and `accumulation` its flow accumulation. `transform` is the affine of the
    window, in the order of `Raster`.
    """

    link: np.ndarray
    pointer: np.ndarray
    accumulation: np.ndarray
    transform: tuple[float, float, float, float, float, float]


@dataclass(frozen=True, slots=True, eq=False)
class ChannelExits:
    """What a mesh says about A, one entry per cell, before any backend decision.

    `holds_a` is true for a cell with a pixel of A. `next_cell` is the first other cell the
    D8 pointer reaches from the exit pixel of the cell (-1 when the pointer ends first or
    leaves the mesh). `next_on_a` says whether the pixel where it enters `next_cell` is on A.
    """

    holds_a: np.ndarray
    next_cell: np.ndarray
    next_on_a: np.ndarray

    @property
    def n_cells(self) -> int:
        """The number of cells of the mesh the exits were read on."""
        return int(self.holds_a.size)


def read_channel_tree(
    link: Raster,
    pointer: Raster,
    accumulation: Raster,
    bounds: tuple[float, float, float, float],
) -> ChannelTree:
    """The window of A around `bounds` plus one pixel, from three rasters of one grid.

    The rasters cover the regional DEM and only the window around the mesh is kept: a
    pointer that leaves it leaves the mesh too.
    """
    for name, other in (("pointer", pointer), ("accumulation", accumulation)):
        if other.transform != link.transform or other.shape != link.shape:
            raise _bad_input(
                f"the channel tree rasters are misaligned, '{name}' does not share the grid "
                "of 'link': rerun the river network on one DEM"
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
    """Pixel `(rows, cols)` ranges covering `bounds` with one pixel of margin, clipped."""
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


def d8_receivers(pointer: np.ndarray) -> np.ndarray:
    """Flat index of the cell each pixel drains to, -1 at a pit, an unknown code or the edge."""
    codes = np.asarray(pointer)
    n_rows, n_cols = codes.shape
    receivers = np.full(codes.size, -1, dtype=np.int64)
    flat_codes = codes.reshape(-1)
    for code, (d_row, d_col) in D8_WBT.items():
        source = np.flatnonzero(flat_codes == code)
        if source.size == 0:
            continue
        rows, cols = np.divmod(source, n_cols)
        to_row = rows + d_row
        to_col = cols + d_col
        inside = (to_row >= 0) & (to_row < n_rows) & (to_col >= 0) & (to_col < n_cols)
        receivers[source[inside]] = to_row[inside] * n_cols + to_col[inside]
    return receivers


def channel_exits(tree: ChannelTree, cell_labels: np.ndarray, *, n_cells: int) -> ChannelExits:
    """Project A onto the cells of a mesh, up to the choices a backend makes.

    `cell_labels` is the raster of the cell number of each pixel of the window of `tree`
    (-1 where no cell lies, and `n_cells` or more is read as no cell). The exit pixel of a
    cell is its pixel of A with the largest accumulation. The pointer is followed from it
    to the first pixel in another cell, which gives `next_cell` and `next_on_a`.
    """
    holds_a = np.zeros(n_cells, dtype=bool)
    next_cell = np.full(n_cells, -1, dtype=int)
    next_on_a = np.zeros(n_cells, dtype=bool)
    if not np.any(tree.link):
        return ChannelExits(holds_a, next_cell, next_on_a)
    labels = np.asarray(cell_labels)
    if labels.shape != tree.link.shape:
        raise _bad_input(
            f"the cell numbers have shape {labels.shape} and the window of A {tree.link.shape}"
        )
    nrows, ncols = tree.link.shape
    labels = np.where(labels < n_cells, labels, -1)
    a_pixels = np.flatnonzero(tree.link.reshape(-1))
    a_labels = labels.reshape(-1)[a_pixels]
    keep = a_labels >= 0
    a_pixels, a_labels = a_pixels[keep], a_labels[keep]
    if a_pixels.size == 0:
        return ChannelExits(holds_a, next_cell, next_on_a)
    holds_a[a_labels] = True

    # Exit pixel of each cell: the last of its A pixels sorted by accumulation.
    accumulation = tree.accumulation.reshape(-1)
    order = np.lexsort((accumulation[a_pixels], a_labels))
    sorted_labels = a_labels[order]
    last = np.r_[sorted_labels[1:] != sorted_labels[:-1], True]
    exit_pixel = dict(
        zip(sorted_labels[last].tolist(), a_pixels[order][last].tolist(), strict=True)
    )

    receivers = d8_receivers(tree.pointer)
    flat_labels = labels.reshape(-1)
    flat_link = tree.link.reshape(-1)
    for cell, pixel in exit_pixel.items():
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

    A channel cell is a routable, non-lake cell that holds a pixel of A. It is pinned to
    `next_cell` when the pointer enters that cell on a pixel of A and that cell is a
    channel cell too. Otherwise A leaves through a lake, off the graph or off the raster,
    the cell is an outlet of A and keeps the steepest descent (pin -1). The pins are
    acyclic since the accumulation grows along the pointer, a cycle is refused.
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
    refuse_pin_cycle(pinned)
    return pinned, channel
