"""The river reaches of [model.streams.<id>]: the resolved network the SFR package reads.

A network is traced on the river network of the site (the reaches of `terrain/reaches`,
split here onto the cells of the mesh) or declared explicitly through `reaches`. On a mesh
that carries the `rivers` chains a line shares its length among its chain cells, otherwise
it is cut at the cell boundaries. The post-split graph is Kahn-numbered so `ifno` increases
strictly downstream (the queue starts sorted and each popped node pushes its newly free
downstream nodes sorted, so the numbering is deterministic), then the bed profile is
solved inside each reach's own cell. With `rectify_on_mesh` the traced reaches are first re-drawn
along the cells (`streams_rectify.py`). Everything is SI: m, m/s, m3/s, slopes unitless.
The options of the section live in `streams_options.py`.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

import numpy as np

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.events import warn
from hydromodpy.grid import Grid, cell_polygons
from hydromodpy.mesh.inputs import LUMPED
from hydromodpy.model.column import Column, top_active_layer
from hydromodpy.model.dated import period_values
from hydromodpy.model.descent import Descent
from hydromodpy.model.properties import si_value
from hydromodpy.model.streams_options import ReachNetworkOptions, ReachTolerances, ReachWidth
from hydromodpy.model.streams_rectify import rectify_reaches
from hydromodpy.terrain.site import missing_streams_refusal
from hydromodpy.terrain.streams import of_order
from hydromodpy.time import TimeAxis


# %% the network
@dataclass(frozen=True)
class ReachNetwork:
    """One resolved network, per-reach arrays in ifno order, SI.

    `cell`/`layer` hold -1 where the reach has no aquifer cell. `terminal` flags the
    shoreline reaches, `terminal_lake` the lake they end in, from 0 (-1 bare). `up_*`/`down_*` are
    the CSR connections in ifno. Forcings are (nper, n) arrays, None when not declared.
    Diversion i takes water from reach `diversion_source[i]` to its downstream connection
    `diversion_target[i]` by the MF6 rule `diversion_rule[i]`; `diversion_flow` is (nper, k),
    a share of the source outflow for FRACTION and m3/s otherwise. With `storage` the
    volume of water in a reach, rlen * rwid * depth, enters its balance.

    Parameters
    ----------
    name : str
        Name of the network in `[model.streams]`.
    cell : np.ndarray
        Cell of each reach, -1 without aquifer cell, (n,).
    layer : np.ndarray
        Layer of each reach, -1 unconnected, (n,).
    rlen : np.ndarray
        Length of each reach in m, (n,).
    rwid : np.ndarray
        Width of each reach in m, (n,).
    rgrd : np.ndarray
        Bed slope of each reach, unitless, (n,).
    rtp : np.ndarray
        Solved top of the streambed in m, (n,).
    rbth : np.ndarray
        Thickness of the streambed in m, (n,).
    rhk : np.ndarray
        Hydraulic conductivity of the streambed in m/s, (n,).
    man : np.ndarray
        Manning roughness of each reach, (n,).
    ustrf : np.ndarray
        Share of the upstream outflow each reach receives, (n,).
    strahler : np.ndarray
        Strahler order, (n,).
    area_km2 : np.ndarray
        Drained area in km2, (n,).
    headwater : np.ndarray
        True for a head reach, (n,).
    terminal : np.ndarray
        True for a reach on a lake shore, (n,).
    terminal_lake : np.ndarray
        Lake, from 0, that each reach ends in, -1 for none, (n,).
    up_ptr : np.ndarray
        CSR pointer of the upstream connections in ifno order, (n + 1,).
    up_val : np.ndarray
        Upstream reaches of the CSR table.
    down_ptr : np.ndarray
        CSR pointer of the downstream connections.
    down_val : np.ndarray
        Downstream reaches of the CSR table.
    inflow : np.ndarray | None, optional
        Headwater inflow in m3/s, (nper, n), None when not declared.
    runoff : np.ndarray | None, optional
        Runoff into the reaches in m3/s, (nper, n), None when not declared.
    rainfall : np.ndarray | None, optional
        Rain on the channel in m/s, (nper, n), None when not declared.
    evaporation : np.ndarray | None, optional
        Evaporation from the channel in m/s, (nper, n), None when not declared.
    diversion_source : np.ndarray | None, optional
        Reach each diversion takes water from, (k,).
    diversion_target : np.ndarray | None, optional
        Downstream reach each diversion gives water to, (k,).
    diversion_rule : np.ndarray | None, optional
        MF6 rule of each diversion, (k,).
    diversion_flow : np.ndarray | None, optional
        Amount of each diversion, (nper, k), a share of the source outflow for FRACTION and m3/s
        otherwise.
    storage : bool, optional
        True when the water volume of a reach, rlen * rwid * depth, enters its balance.
    """

    name: str
    cell: np.ndarray  # (n,) int64
    layer: np.ndarray  # (n,) int64, -1 unconnected
    rlen: np.ndarray  # (n,) m
    rwid: np.ndarray  # (n,) m
    rgrd: np.ndarray  # (n,)
    rtp: np.ndarray  # (n,) m, solved bed profile
    rbth: np.ndarray  # (n,) m
    rhk: np.ndarray  # (n,) m/s
    man: np.ndarray  # (n,)
    ustrf: np.ndarray  # (n,)
    strahler: np.ndarray  # (n,) int64
    area_km2: np.ndarray  # (n,)
    headwater: np.ndarray  # (n,) bool
    terminal: np.ndarray  # (n,) bool
    terminal_lake: np.ndarray  # (n,) int64, from 0, -1 none
    up_ptr: np.ndarray  # (n+1,) int64
    up_val: np.ndarray  # int64
    down_ptr: np.ndarray
    down_val: np.ndarray
    inflow: np.ndarray | None = None  # (nper, n) m3/s
    runoff: np.ndarray | None = None  # (nper, n) m3/s
    rainfall: np.ndarray | None = None  # (nper, n) m/s
    evaporation: np.ndarray | None = None  # (nper, n) m/s
    diversion_source: np.ndarray | None = None  # (k,) ifno
    diversion_target: np.ndarray | None = None  # (k,) ifno
    diversion_rule: np.ndarray | None = None  # (k,) str
    diversion_flow: np.ndarray | None = None  # (nper, k)
    storage: bool = False

    @property
    def n(self) -> int:
        """Number of reaches."""
        return int(self.rlen.size)

    @property
    def ids(self) -> list[str]:
        """The id of each reach, `<network>:<ifno>` from 0, as in the tables of a run."""
        return [f"{self.name}:{ifno}" for ifno in range(self.n)]

    def downstream_of(self, ifno: int) -> np.ndarray:
        """Return the reaches that a reach feeds.

        Parameters
        ----------
        ifno : int
            Reach number, from 0. Set in `model.streams.ReachNetwork.downstream_increasing`.

        Returns
        -------
        np.ndarray
            Numbers of the downstream reaches.
        """
        return self.down_val[self.down_ptr[ifno] : self.down_ptr[ifno + 1]]

    def upstream_of(self, ifno: int) -> np.ndarray:
        """Return the reaches that feed a reach.

        Parameters
        ----------
        ifno : int
            Reach number, from 0.

        Returns
        -------
        np.ndarray
            Numbers of the upstream reaches.
        """
        return self.up_val[self.up_ptr[ifno] : self.up_ptr[ifno + 1]]

    @property
    def downstream_increasing(self) -> bool:
        """True when every reach feeds only reaches with a higher number."""
        return all(d > i for i in range(self.n) for d in self.downstream_of(i))


# %% lines on the cells
@dataclass(frozen=True)
class LinePiece:
    """The share of one traced line held by one cell: length and middle along the line [m].

    Parameters
    ----------
    cell : int
        Index of the cell.
    length : float
        Length of the line held by the cell, in m.
    middle : float
        Distance of the middle of the share along the line, in m.
    """

    cell: int
    length: float
    middle: float


def reach_width(width: ReachWidth, *, strahler: int, area_km2: float) -> float:
    """One reach width [m] from the law, clamped to the declared orders.

    Parameters
    ----------
    width : ReachWidth
        Width law, from `width` of the network.
    strahler : int
        Strahler order of the reach. Set in `model.streams.resolve_trace_network`.
    area_km2 : float
        Drained area in km2. Set in `model.streams.resolve_trace_network`.

    Returns
    -------
    float
        Width in m.
    """
    if width.value is not None:
        return float(width.value)
    if width.by_order is not None:
        return of_order(width.by_order, strahler)
    return float(width.coef * max(float(area_km2), 0.0) ** width.exp)


def chain_pieces(
    grid: Grid,
    lines: list,
    *,
    family: str = "rivers",
    tolerances: ReachTolerances = ReachTolerances(),
) -> list[list[LinePiece]]:
    """Share each line among the chain cells of `family` nearest to it, length conserved.

    Parameters
    ----------
    grid : Grid
        Mesh with the chains of the family, from `pipeline.mesh.mesh_of`.
    lines : list
        Traced lines (shapely LineStrings). Set in `model.streams.resolve_trace_network`.
    family : str, optional
        Name of the chain family that holds the rivers.
    tolerances : ReachTolerances, optional
        Smallest sizes that count, from `tolerances` of the network.

    Returns
    -------
    list[list[LinePiece]]
        Pieces of each line, empty for a line far from every chain cell.
    """
    import shapely
    from shapely.strtree import STRtree

    chains = [c for c in grid.chains if c.family == family]
    if not chains or not lines:
        return [[] for _ in lines]
    cells = np.unique(np.concatenate([chain.cells for chain in chains]))
    centres = shapely.points(grid.centres[cells])
    sizes = np.sqrt(grid.area[cells])
    (point_index, line_index), distance = STRtree(np.asarray(lines, dtype=object)).query_nearest(
        centres, return_distance=True, all_matches=True
    )
    order = np.lexsort((line_index, point_index))
    point_index, line_index, distance = point_index[order], line_index[order], distance[order]
    first = np.ones(point_index.size, dtype=bool)
    first[1:] = point_index[1:] != point_index[:-1]
    near = first & (distance <= sizes[point_index])
    owner = np.full(cells.size, -1, dtype=np.int64)
    owner[point_index[near]] = line_index[near]
    pieces: list[list[LinePiece]] = []
    for index, line in enumerate(lines):
        owned = np.flatnonzero(owner == index)
        if owned.size == 0:
            gap = shapely.distance(line, centres)
            within = np.flatnonzero(gap <= sizes)
            owned = within[np.argmin(gap[within])][None] if within.size else owned
        mine = cells[owned]
        pieces.append(_shared_along(line, mine, grid.centres[mine], tolerances.shortest_piece))
    return pieces


def _shared_along(line, cells: np.ndarray, centres: np.ndarray, shortest: float) -> list[LinePiece]:
    """Share the line among cells cut halfway between their projections on it.

    A share under `shortest` (m) goes to the piece before it.

    Parameters
    ----------
    line : LineString
        Traced line. Set in `model.streams.chain_pieces`.
    cells : np.ndarray
        Cells that share the line. Set in `model.streams.chain_pieces`.
    centres : np.ndarray
        Centres (x, y) of these cells, in m. From `Grid.centres`.
    shortest : float
        Least length of a share in m. From `ReachTolerances.shortest_piece`.

    Returns
    -------
    list[LinePiece]
        One piece per cell that keeps a share, in the order along the line.
    """
    import shapely

    if cells.size == 0:
        return []
    along = shapely.line_locate_point(line, shapely.points(centres))
    order = np.lexsort((cells, along))
    cells, along = cells[order], along[order]
    length = float(line.length)
    cuts = np.concatenate([[0.0], 0.5 * (along[1:] + along[:-1]), [length]])
    shares = np.diff(cuts)
    keep = shares >= shortest
    if not keep.any():
        keep[np.argmax(shares)] = True
    starts = cuts[:-1][keep]
    starts[0] = 0.0
    stops = np.concatenate([starts[1:], [length]])
    return [
        LinePiece(int(cell), float(stop - start), float(0.5 * (start + stop)))
        for cell, start, stop in zip(cells[keep], starts, stops, strict=True)
    ]


def crossing_pieces(
    grid: Grid, line, tolerances: ReachTolerances = ReachTolerances()
) -> list[LinePiece]:
    """Cut the line at the cell boundaries and give each cell the length inside it.

    Parameters
    ----------
    grid : Grid
        Mesh the line is cut on, from `pipeline.mesh.mesh_of`.
    line : LineString
        Traced line. Set in `model.streams.resolve_trace_network`.
    tolerances : ReachTolerances, optional
        Smallest sizes that count, from `tolerances` of the network.

    Returns
    -------
    list[LinePiece]
        One piece per crossed cell, in the order along the line.
    """
    import shapely
    from shapely.strtree import STRtree

    polygons = cell_polygons(grid.vertices, grid.cells)
    candidates = np.sort(STRtree(polygons).query(line, predicate="intersects"))
    if candidates.size == 0:
        return []
    length = float(line.length)
    crossings = shapely.get_coordinates(
        shapely.intersection(line, shapely.boundary(polygons[candidates]))
    )
    cuts = np.unique(
        np.concatenate([[0.0, length], shapely.line_locate_point(line, shapely.points(crossings))])
    )
    middles = 0.5 * (cuts[1:] + cuts[:-1])
    pieces = np.diff(cuts)
    points = shapely.line_interpolate_point(line, middles)
    point_index, candidate_index = STRtree(polygons[candidates]).query(
        points, predicate="covered_by"
    )
    holder = np.full(middles.size, np.iinfo(np.int64).max, dtype=np.int64)
    np.minimum.at(holder, point_index, candidates[candidate_index])
    inside = holder != np.iinfo(np.int64).max
    holder, starts, pieces = holder[inside], cuts[:-1][inside], pieces[inside]
    out: list[LinePiece] = []
    for cell in np.unique(holder):
        mine = holder == cell
        total = float(pieces[mine].sum())
        if total < tolerances.shortest_piece:
            continue
        walked = np.cumsum(pieces[mine])
        half = int(np.searchsorted(walked, 0.5 * total))
        middle = starts[mine][half] + 0.5 * total - (walked[half] - pieces[mine][half])
        out.append(LinePiece(int(cell), total, float(middle)))
    out.sort(key=lambda piece: (piece.middle, piece.cell))
    return out


# %% numbering and freezing
def number_reaches(nodes: list[dict], edges: list[tuple[int, int]], *, location: str) -> list[dict]:
    """Number the reaches so that ifno increases downstream.

    A Kahn sort of the post-split graph, deterministic because of the sorted tie rule.

    Parameters
    ----------
    nodes : list[dict]
        Reaches cut on the cells, as dicts. Set in `model.streams.resolve_trace_network`.
    edges : list[tuple[int, int]]
        Pairs (upstream, downstream) of indices into `nodes`. Set in
        `model.streams.resolve_trace_network`.
    location : str
        Name of the network in refusals. Set in `model.model.streams_on_the_mesh`.

    Returns
    -------
    list[dict]
        Reaches in downstream order, each with `ifno`, `upstream` and `downstream`.

    Raises
    ------
    ConfigError
        When the graph has a cycle or the numbering does not increase downstream (E101).
    """
    n = len(nodes)
    downstream_of: dict[int, list[int]] = {k: [] for k in range(n)}
    upstream_of: dict[int, list[int]] = {k: [] for k in range(n)}
    for up, down in edges:
        downstream_of[up].append(down)
        upstream_of[down].append(up)
    indegree = {k: len(upstream_of[k]) for k in range(n)}
    queue = sorted(k for k, degree in indegree.items() if degree == 0)
    order: list[int] = []
    while queue:
        node = queue.pop(0)
        order.append(node)
        inserts = []
        for down in downstream_of[node]:
            indegree[down] -= 1
            if indegree[down] == 0:
                inserts.append(down)
        for down in sorted(inserts):
            queue.append(down)
    if len(order) != n:
        raise ConfigError(
            f"{location} the reach graph has a cycle; a stream cannot flow back into itself.",
            code="E101",
        )
    ifno_of = {node: ifno for ifno, node in enumerate(order)}
    for up, down in edges:
        if ifno_of[down] <= ifno_of[up]:
            raise ConfigError(
                f"{location} reach {ifno_of[up]} feeds reach {ifno_of[down]}, numbered before it; "
                "the numbering must increase downstream.",
                code="E101",
            )
    out = []
    for node in order:
        data = dict(nodes[node])
        data["ifno"] = ifno_of[node]
        data["upstream"] = tuple(sorted(ifno_of[up] for up in upstream_of[node]))
        data["downstream"] = tuple(sorted(ifno_of[down] for down in downstream_of[node]))
        out.append(data)
    return out


def freeze_network(name: str, records: list[dict], options: ReachNetworkOptions) -> ReachNetwork:
    """The frozen network of the numbered records, with the bed the options give to all.

    Parameters
    ----------
    name : str
        Name of the network. Set in `model.model.streams_on_the_mesh`.
    records : list[dict]
        Numbered reaches, from `model.streams.number_reaches` or the explicit table.
    options : ReachNetworkOptions
        Table of the network, which gives the bed and storage of all reaches. Set in
        `model.model.streams_on_the_mesh`.

    Returns
    -------
    ReachNetwork
        Frozen network without forcings.
    """
    up_ptr, down_ptr, up_val, down_val = [0], [0], [], []
    for record in records:
        up_val.extend(int(x) for x in record["upstream"])
        down_val.extend(int(x) for x in record["downstream"])
        up_ptr.append(len(up_val))
        down_ptr.append(len(down_val))
    cellid = [record["cellid"] for record in records]
    return ReachNetwork(
        name=name,
        cell=np.asarray([-1 if c is None else int(c[1]) for c in cellid], dtype=np.int64),
        layer=np.asarray([-1 if c is None else int(c[0]) for c in cellid], dtype=np.int64),
        rlen=np.asarray([float(r["rlen"]) for r in records]),
        rwid=np.asarray([float(r["rwid"]) for r in records]),
        rgrd=np.asarray([float(r["rgrd"]) for r in records]),
        rtp=np.asarray([float(r["rtp"]) for r in records]),
        rbth=np.full(len(records), float(options.bed_thickness)),
        rhk=np.full(len(records), float(options.bed_K)),
        man=np.full(len(records), float(options.manning)),
        ustrf=np.asarray([float(r.get("ustrf", 1.0)) for r in records]),
        strahler=np.asarray([int(r.get("strahler", 1)) for r in records], dtype=np.int64),
        area_km2=np.asarray([float(r.get("area_km2", 0.0)) for r in records]),
        headwater=np.asarray([bool(r.get("is_headwater", False)) for r in records]),
        terminal=np.asarray([bool(r.get("is_terminal_to_lake", False)) for r in records]),
        terminal_lake=np.asarray(
            [-1 if r.get("terminal_lake") is None else int(r["terminal_lake"]) for r in records],
            dtype=np.int64,
        ),
        up_ptr=np.asarray(up_ptr, dtype=np.int64),
        up_val=np.asarray(up_val, dtype=np.int64),
        down_ptr=np.asarray(down_ptr, dtype=np.int64),
        down_val=np.asarray(down_val, dtype=np.int64),
        storage=options.storage,
    )


# %% a network from traces
def resolve_trace_network(
    grid: Grid,
    column: Column,
    options: ReachNetworkOptions,
    parents: list,
    *,
    name: str,
    location: str,
    lake_cell2d: frozenset[int] = frozenset(),
    lake_of_cell: dict[int, int] | None = None,
    descent: Descent | None = None,
    spillway_cells: tuple[int, ...] = (),
) -> ReachNetwork:
    """Split the traced reaches onto the mesh, truncate at the lake, Kahn-number, freeze.

    `parents` are the traced reaches (`terrain/reaches.Reach`): `line`, `ifno`, `rtp`,
    `rgrd`, `strahler`, `area_km2`, `upstream`, `downstream`, `is_terminal_to_lake`,
    `terminal_lake`. A parent stopped on a lake cell flags its last kept sub-reach terminal
    to that lake.

    Parameters
    ----------
    grid : Grid
        Mesh the reaches are cut on, from `pipeline.mesh.mesh_of`.
    column : Column
        Layers of the mesh. Set in `model.model.build`.
    options : ReachNetworkOptions
        Table of the network in `[model.streams]`. Set in `model.model.streams_on_the_mesh`.
    parents : list
        Traced reaches, as `terrain.reaches.Reach` objects. Set in
        `model.model.streams_on_the_mesh`.
    name : str
        Name of the network. Set in `model.model.streams_on_the_mesh`.
    location : str
        Name of the network in refusals. Set in `model.model.streams_on_the_mesh`.
    lake_cell2d : frozenset[int], optional
        Cells covered by a lake. Set in `model.model.streams_on_the_mesh`.
    lake_of_cell : dict[int, int] | None, optional
        Lake number, from 0, of each lake cell. From `LakesOnMesh.lake_of_cell`.
    descent : Descent | None, optional
        Receivers of the model top from `model.descent.descent_of`, read when the reaches are drawn
        again on the cells.
    spillway_cells : tuple[int, ...], optional
        Dam-toe cells, read only when the reaches are drawn again on the cells. Set in
        `model.model.streams_on_the_mesh`.

    Returns
    -------
    ReachNetwork
        Network split on the mesh, truncated at the lakes and numbered.

    Raises
    ------
    ConfigError
        When a reach misses the mesh, no reach is left or the descent is missing (E101).
    """
    lake_of_cell = lake_of_cell or {}
    parents = sorted(parents, key=lambda reach: int(reach.ifno))
    if not parents:
        raise ConfigError(f"{location} reach_trace holds no reach.", code="E101")
    lines = [parent.line for parent in parents]
    on_chains = any(chain.family == "rivers" for chain in grid.chains)
    if on_chains:
        pieces_by_parent = chain_pieces(grid, lines, family="rivers", tolerances=options.tolerances)
    else:
        pieces_by_parent = [crossing_pieces(grid, line, options.tolerances) for line in lines]
    for parent, pieces in zip(parents, pieces_by_parent, strict=True):
        if pieces:
            continue
        if on_chains:
            raise ConfigError(
                f"{location} reach {int(parent.ifno)} runs off the river cells of the mesh: "
                "no cell of its rivers chains lies within one cell size of it. Mesh the "
                "river network the reaches were delineated on.",
                code="E101",
            )
        raise ConfigError(
            f"{location} reach polyline does not intersect any grid cell; check the "
            "network geometry CRS and the model extent.",
            code="E101",
        )
    top_layer = top_active_layer(column.idomain)
    connected = options.connected_to_aquifer
    min_slope = float(options.min_slope)
    nodes: list[dict] = []
    edges: list[tuple[int, int]] = []
    first_sub: dict[int, int | None] = {}
    last_sub: dict[int, int | None] = {}
    cut_lake_of: dict[int, int | None] = {}
    in_lake_lake_of: dict[int, int | None] = {}
    for parent, pieces in zip(parents, pieces_by_parent, strict=True):
        ifno = int(parent.ifno)
        segments = [(piece.cell, piece.length, piece.middle) for piece in pieces]
        line_length = float(parent.line.length)
        rgrd = max(float(parent.rgrd), min_slope)
        rwid = reach_width(
            options.width, strahler=int(parent.strahler), area_km2=float(parent.area_km2)
        )
        base = len(nodes)
        cut_lake: int | None = None
        for cell2d, seg_length, mid_distance in segments:
            if lake_cell2d and int(cell2d) in lake_cell2d:
                cut_lake = lake_of_cell.get(int(cell2d))
                break
            cellid: tuple[int, int] | None = None
            if connected:
                layer = int(top_layer[cell2d])
                if layer >= 0:
                    cellid = (layer, int(cell2d))
            nodes.append(
                {
                    "cellid": cellid,
                    "rlen": float(seg_length),
                    "rtp": float(parent.rtp) + rgrd * max(line_length - float(mid_distance), 0.0),
                    "rgrd": rgrd,
                    "rwid": rwid,
                    "strahler": int(parent.strahler),
                    "area_km2": float(parent.area_km2),
                    "is_headwater": False,
                    "is_terminal_to_lake": False,
                    "terminal_lake": None,
                }
            )
        if len(nodes) == base:
            first_sub[ifno] = None
            last_sub[ifno] = None
            if cut_lake is not None:
                in_lake_lake_of[ifno] = cut_lake
            elif segments:
                in_lake_lake_of[ifno] = lake_of_cell.get(int(segments[0][0]))
            continue
        first_sub[ifno] = base
        last_sub[ifno] = len(nodes) - 1
        for k in range(base, len(nodes) - 1):
            edges.append((k, k + 1))
        cut_lake_of[ifno] = cut_lake
    for parent in parents:
        ifno = int(parent.ifno)
        first = first_sub.get(ifno)
        if first is None:
            continue
        last = last_sub[ifno]
        if not parent.upstream:
            nodes[first]["is_headwater"] = True
        cut = cut_lake_of.get(ifno)
        if cut is not None:
            nodes[last]["is_terminal_to_lake"] = True
            nodes[last]["terminal_lake"] = cut
            continue
        if bool(parent.is_terminal_to_lake):
            nodes[last]["is_terminal_to_lake"] = True
            nodes[last]["terminal_lake"] = parent.terminal_lake
        for downstream in parent.downstream:
            d_first = first_sub.get(int(downstream))
            if d_first is None:
                nodes[last]["is_terminal_to_lake"] = True
                lake = in_lake_lake_of.get(int(downstream))
                if lake is not None:
                    nodes[last]["terminal_lake"] = lake
                continue
            edges.append((last, d_first))
    if options.rectify_on_mesh:
        if descent is None:
            raise ConfigError(
                f"{location}.rectify_on_mesh needs the descent of the model top; build the "
                "network through the model.",
                code="E101",
            )
        nodes, edges = rectify_reaches(
            nodes,
            options,
            grid,
            column,
            descent,
            lake_of_cell=lake_of_cell,
            spillway_cells=spillway_cells,
        )
        if not nodes:
            raise ConfigError(
                f"{location}.rectify_on_mesh leaves no reach; lower "
                "rectify_min_component_cells or set rectify_on_mesh = false.",
                code="E101",
            )
    records = number_reaches(nodes, edges, location=location)
    return freeze_network(name, records, options)


# %% a network from a table
def _connection_ids(raw: list[int], reach_count: int, location: str, field: str) -> tuple[int, ...]:
    """Translate one 1-based connection list to validated 0-based ids.

    Parameters
    ----------
    raw : list[int]
        Reach numbers, from 1. Set in `model.streams.resolve_explicit_network`.
    reach_count : int
        Number of reaches of the network. Set in `model.streams.resolve_explicit_network`.
    location : str
        Name of the reach in refusals. Set in `model.streams.resolve_explicit_network`.
    field : str
        Name of the list, "upstream" or "downstream".

    Returns
    -------
    tuple[int, ...]
        Sorted reach numbers, from 0.

    Raises
    ------
    ConfigError
        When a number is outside the network (E101).
    """
    ids: list[int] = []
    for value in list(raw or []):
        one_based = int(value)
        if one_based < 1 or one_based > reach_count:
            raise ConfigError(
                f"{location}.{field} id {one_based} is outside the network "
                f"(1..{reach_count}, 1-based).",
                code="E101",
            )
        ids.append(one_based - 1)
    return tuple(sorted(ids))


def resolve_explicit_network(
    grid: Grid, column: Column, options: ReachNetworkOptions, *, name: str, location: str
) -> ReachNetwork:
    """Build the network from the explicit `reaches` table, numbered as declared.

    Parameters
    ----------
    grid : Grid
        Mesh, structured when a reach gives its cell, from `pipeline.mesh.mesh_of`.
    column : Column
        Layers of the mesh, with the active cells. Set in `model.model.build`.
    options : ReachNetworkOptions
        Table of the network with its `reaches`. Set in `model.model.streams_on_the_mesh`.
    name : str
        Name of the network. Set in `model.model.streams_on_the_mesh`.
    location : str
        Name of the network in refusals. Set in `model.model.streams_on_the_mesh`.

    Returns
    -------
    ReachNetwork
        Network numbered as declared.

    Raises
    ------
    ConfigError
        When a connection or a cell address is invalid (E101).
    SolverError
        When a reach sits on an inactive cell (E405).
    """
    rows = list(options.reaches or [])
    n = len(rows)
    idomain = column.idomain
    connected = options.connected_to_aquifer
    records: list[dict] = []
    for index, row in enumerate(rows):
        row_location = f"{location}.reaches[{index}]"
        upstream = _connection_ids(row.upstream, n, row_location, "upstream")
        downstream = _connection_ids(row.downstream, n, row_location, "downstream")
        if 0 in downstream:
            raise ConfigError(
                f"{row_location} lists reach 1 as a downstream connection; a signed connection "
                "table cannot express a downstream link to the first reach. Number the most "
                "upstream reach first.",
                code="E101",
            )
        cellid: tuple[int, int] | None = None
        if row.cell is not None and connected:
            if grid.shape is None:
                raise ConfigError(
                    f"{row_location}.cell [row, col] addressing needs a regular grid.",
                    code="E101",
                )
            row_i, col = row.cell
            lay = row.layer
            nrow, ncol = grid.shape
            nlay = int(idomain.shape[0])
            # a column past the last wraps into the next row, a layer past the last reads out
            # of the array: both are refused here, as well_cell does for a well
            if not 0 <= row_i < nrow:
                raise ConfigError(f"{row_location}.cell row is outside the grid.", code="E101")
            if not 0 <= col < ncol:
                raise ConfigError(f"{row_location}.cell col is outside the grid.", code="E101")
            if not 0 <= lay < nlay:
                raise ConfigError(
                    f"{row_location}.layer {lay} is outside the grid: valid layers are "
                    f"0..{nlay - 1} (0-based).",
                    code="E101",
                )
            layer, cell2d = lay, row_i * ncol + col
            if int(idomain[layer, cell2d]) <= 0:
                raise SolverError(
                    f"{row_location}.cell (layer {layer}, cell {cell2d}) is inactive; a reach "
                    "must sit on an active aquifer cell.",
                    code="E405",
                )
            cellid = (layer, cell2d)
        records.append(
            {
                "ifno": index,
                "cellid": cellid,
                "rlen": float(row.length),
                "rwid": float(row.width),
                "rgrd": float(row.slope),
                "rtp": float(row.top),
                "upstream": upstream,
                "downstream": downstream,
                "ustrf": float(row.upstream_fraction),
                "is_headwater": not upstream,
                "is_terminal_to_lake": False,
                "terminal_lake": None,
            }
        )
    _validate_ustrf_siblings(records, options.tolerances.split_sum, location=location)
    return freeze_network(name, records, options)


def _validate_ustrf_siblings(records: list[dict], tolerance: float, *, location: str) -> None:
    """The ustrf of the reaches fed by one bifurcation must sum to 1.0, within `tolerance`.

    Parameters
    ----------
    records : list[dict]
        Reaches with their `ifno`, `downstream` and `ustrf`. Set in
        `model.streams.resolve_explicit_network`.
    tolerance : float
        Difference allowed between 1 and the sum, `split_sum`. From `ReachTolerances.split_sum`.
    location : str
        Name of the network in refusals. Set in `model.model.streams_on_the_mesh`.

    Raises
    ------
    ConfigError
        When the shares of the reaches fed by one reach do not sum to 1 (E101).
    """
    by_ifno = {record["ifno"]: record for record in records}
    for record in records:
        if len(record["downstream"]) <= 1:
            continue
        total = sum(by_ifno[d]["ustrf"] for d in record["downstream"])
        if not math.isclose(total, 1.0, rel_tol=0.0, abs_tol=tolerance):
            raise ConfigError(
                f"{location} reaches downstream of reach {record['ifno'] + 1} have ustrf "
                f"summing to {total}; siblings fed by one reach must sum to 1.0.",
                code="E101",
            )


def assert_reciprocal(network: ReachNetwork, *, location: str) -> None:
    """Every downstream link must be mirrored by the matching upstream link.

    Parameters
    ----------
    network : ReachNetwork
        Network to check. Set in `model.streams.resolve_network`.
    location : str
        Name of the network in refusals. Set in `model.model.streams_on_the_mesh`.

    Raises
    ------
    ConfigError
        When a connection is listed on one side only (E101).
    """
    for i in range(network.n):
        for down in network.downstream_of(i):
            if i not in network.upstream_of(int(down)):
                raise ConfigError(
                    f"{location} connectivity is not reciprocal: reach {i} feeds reach "
                    f"{int(down)} which does not list it upstream.",
                    code="E101",
                )
        for up in network.upstream_of(i):
            if i not in network.downstream_of(int(up)):
                raise ConfigError(
                    f"{location} connectivity is not reciprocal: reach {i} is fed by reach "
                    f"{int(up)} which does not list it downstream.",
                    code="E101",
                )


# %% the bed
def _downstream_order(network: ReachNetwork, *, location: str) -> list[int]:
    """Reach ids with every reach after all its upstream reaches; ties keep the declared order.

    Parameters
    ----------
    network : ReachNetwork
        Network to order. Set in `model.streams.resolve_network`.
    location : str
        Name of the network in refusals. Set in `model.model.streams_on_the_mesh`.

    Returns
    -------
    list[int]
        Reach numbers, each after all its upstream reaches.

    Raises
    ------
    ConfigError
        When the reaches form a cycle (E101).
    """
    pending = {i: int(network.up_ptr[i + 1] - network.up_ptr[i]) for i in range(network.n)}
    ready = [i for i in range(network.n) if pending[i] == 0]
    order: list[int] = []
    while ready:
        ifno = ready.pop(0)
        order.append(ifno)
        for down in network.downstream_of(ifno):
            pending[int(down)] -= 1
            if pending[int(down)] == 0:
                ready.append(int(down))
    if len(order) != len(pending):
        stuck = sorted(set(pending) - set(order))
        raise ConfigError(
            f"{location} reaches form a cycle through reach(es) {stuck[:10]}: a stream cannot "
            "flow back into itself. Fix the upstream and downstream lists.",
            code="E101",
        )
    return order


def bed_profile(
    network: ReachNetwork,
    column: Column,
    *,
    min_slope: float,
    bed_incision: np.ndarray | float,
    max_bed_sag: float,
    bed_clearance: float,
    location: str,
) -> np.ndarray:
    """One solved streambed top per reach: inside its own cell, downhill where the box allows.

    The cell is the hard constraint (a bed never sits above the top of its own cell, an empty
    band is refused); the downhill order is held wherever the boxes allow it, the box wins
    where they disagree. A reach of `bed_incision` 0 has no sag floor.
    The underside of the bed stays `bed_clearance` (m) above the bottom of the cell.

    Parameters
    ----------
    network : ReachNetwork
        Network whose `rtp` is the target bed. Set in `model.streams.resolve_network`.
    column : Column
        Layers of the mesh, with cell tops and bottoms in m. Set in `model.model.build`.
    min_slope : float
        Least slope of the bed, in m/m. From `ReachNetworkOptions.min_slope`.
    bed_incision : np.ndarray | float
        Least depth of the bed under the top of its cell in m, one or (n,). 0 drops the sag floor.
        From `model.streams.bed_depths`.
    max_bed_sag : float
        Largest drop in m below the altitude the DEM and `bed_incision` give. From
        `ReachNetworkOptions.max_bed_sag`.
    bed_clearance : float
        Least height between the streambed bottom and the cell bottom, in m. From
        `ReachNetworkOptions.bed_clearance`.
    location : str
        Name of the network in refusals. Set in `model.model.streams_on_the_mesh`.

    Returns
    -------
    np.ndarray
        Top of the streambed of each reach in m, (n,).

    Raises
    ------
    SolverError
        When a cell has no room for a streambed (E405).
    """
    top = np.asarray(column.top, dtype=float)
    botm = np.asarray(column.botm, dtype=float)
    rbth = float(network.rbth[0]) if network.n else 1.0
    slope = float(min_slope)
    order = _downstream_order(network, location=location)
    target = np.asarray(network.rtp, dtype=float)
    depth = np.broadcast_to(np.asarray(bed_incision, dtype=float), network.n)

    def drop(up: int, down: int) -> float:
        """Compute the least fall between two connected reaches.

        Parameters
        ----------
        up : int
            Upstream reach number. Set in `model.streams.bed_profile`.
        down : int
            Downstream reach number. Set in `model.streams.bed_profile`.

        Returns
        -------
        float
            Fall in m at `min_slope` between the two reach middles.
        """
        return slope * 0.5 * (float(network.rlen[up]) + float(network.rlen[down]))

    lo = np.full(network.n, -np.inf)
    hi = np.full(network.n, np.inf)
    for i in range(network.n):
        if network.cell[i] < 0:
            continue
        layer, cell = int(network.layer[i]), int(network.cell[i])
        low = float(botm[layer, cell]) + rbth + float(bed_clearance)
        cell_top = float(top[cell]) if layer <= 0 else float(botm[layer - 1, cell])
        high = cell_top - float(depth[i])
        if low > high:
            raise SolverError(
                f"{location} reach {i} has no room for a streambed in its cell: the layer is "
                f"{cell_top - float(botm[layer, cell]):.2f} m thick there, and the bed asks for "
                f"{depth[i] + rbth + float(bed_clearance):.2f} m (bed_incision {depth[i]:g} + "
                f"bed_thickness {rbth:g} + bed_clearance {float(bed_clearance):g}): lower "
                "bed_incision, thin bed_thickness, or deepen the layer.",
                code="E405",
            )
        if depth[i] > 0.0:
            low = max(low, min(high, float(target[i])) - float(max_bed_sag))
        lo[i], hi[i] = low, high
    for ifno in reversed(order):
        for down in network.downstream_of(ifno):
            d = int(down)
            lo[ifno] = max(lo[ifno], min(lo[d] + drop(ifno, d), hi[ifno]))
    solved = np.empty(network.n)
    climbs: dict[int, float] = {}
    for ifno in order:
        upper = hi[ifno]
        for up in network.upstream_of(ifno):
            u = int(up)
            upper = min(upper, solved[u] - drop(u, ifno))
        if upper < lo[ifno]:
            solved[ifno] = lo[ifno]
            if not np.isclose(upper, lo[ifno]):
                climbs[ifno] = float(lo[ifno] - upper)
        else:
            solved[ifno] = min(max(target[ifno], lo[ifno]), upper)
    if climbs:
        worst = max(climbs, key=climbs.__getitem__)
        warn(
            f"{location}: the bed climbs downstream at {len(climbs)} of {network.n} reaches, by up "
            f"to {climbs[worst]:.2f} m at reach {worst + 1}, because the ground of their cells is "
            "higher than the bed that comes in. The trace or the mesh leaves the valley there: "
            "refine the mesh along the stream, or set rectify_on_mesh = true"
        )
    return solved


def bed_depths(network: ReachNetwork, options: ReachNetworkOptions) -> np.ndarray:
    """The least depth of the bed of each reach under the top of its cell, by its Strahler order.

    A reach written in `reaches` gives the altitude of its bed, so its depth is 0.

    Parameters
    ----------
    network : ReachNetwork
        Network with the order of each reach. Set in `model.streams.resolve_network`.
    options : ReachNetworkOptions
        Table of the network, with `bed_incision`.

    Returns
    -------
    np.ndarray
        Depth of each reach in m, (n,).
    """
    if options.reaches is not None:
        return np.zeros(network.n)
    depths = options.bed_incision.depths
    return np.array([of_order(depths, int(order)) for order in network.strahler], dtype=float)


def apply_bed_profile(
    network: ReachNetwork, column: Column, options: ReachNetworkOptions, *, location: str
) -> ReachNetwork:
    """The network with its bed profile solved (`rtp` replaced).

    Parameters
    ----------
    network : ReachNetwork
        Network whose `rtp` is the target bed. Set in `model.streams.resolve_network`.
    column : Column
        Layers of the mesh. Set in `model.model.build`.
    options : ReachNetworkOptions
        Table of the network, with the slope and incision keys. Set in
        `model.model.streams_on_the_mesh`.
    location : str
        Name of the network in refusals. Set in `model.model.streams_on_the_mesh`.

    Returns
    -------
    ReachNetwork
        Network with `rtp` replaced.
    """
    rtp = bed_profile(
        network,
        column,
        min_slope=options.min_slope,
        bed_incision=bed_depths(network, options),
        max_bed_sag=options.max_bed_sag,
        bed_clearance=options.bed_clearance,
        location=location,
    )
    return replace(network, rtp=rtp)


# %% forcings
_FORCINGS = (
    ("inflow", "headwater_inflow", "discharge"),
    ("runoff", "runoff", "discharge"),
    ("rainfall", "rainfall", "velocity"),
    ("evaporation", "evaporation", "velocity"),
)
"""(array name, options field, unit kind) of the four network forcings."""


def forcing_targets(keyword: str, network: ReachNetwork) -> np.ndarray:
    """The per-reach scale of one forcing: inflow on headwaters by area, runoff by length.

    Parameters
    ----------
    keyword : str
        Forcing name, "inflow", "runoff", "rainfall" or "evaporation". Set in
        `model.streams.reach_forcings` or `solvers.modflow6.streams.sfr_period_rows`.
    network : ReachNetwork
        Network that receives the forcing.

    Returns
    -------
    np.ndarray
        Factor of each reach, empty when no reach can receive it.
    """
    n = network.n
    if keyword == "inflow":
        head = np.flatnonzero(network.headwater)
        if head.size == 0:
            head = np.flatnonzero(
                [network.up_ptr[i + 1] - network.up_ptr[i] == 0 for i in range(n)]
            )
        total_area = sum(float(network.area_km2[i]) for i in head)
        if total_area > 0.0:
            out = np.zeros(n)
            out[head] = network.area_km2[head] / total_area
            return out
        if head.size:
            out = np.zeros(n)
            out[head] = 1.0 / head.size
            return out
        return np.zeros(0)
    if keyword == "runoff":
        total_length = sum(float(x) for x in network.rlen)
        if total_length <= 0.0:
            return np.zeros(0)
        return network.rlen / total_length
    return np.ones(n)


def reach_forcings(
    options: ReachNetworkOptions,
    network: ReachNetwork,
    time: TimeAxis,
    folder: Path,
    *,
    location: str,
    coverage_policy: str = "refuse",
) -> dict[str, np.ndarray]:
    """The per-period forcings, one (nper, n) SI array per declared forcing.

    Each period value is scaled per reach (`si_value * scale`), so the runoff is shared by
    length and the inflow by drainage area on the headwaters.

    Parameters
    ----------
    options : ReachNetworkOptions
        Table of the network in `[model.streams]`.
    network : ReachNetwork
        Network that receives the forcings.
    time : TimeAxis
        Periods of the run.
    folder : Path
        Folder where the relative paths of a series start.
    location : str
        Name of the network in refusals.
    coverage_policy : str, optional
        What to do with a period a series does not cover, `outside_record` of `[run]`.

    Returns
    -------
    dict[str, np.ndarray]
        One (nper, n) array per declared forcing, in m3/s or m/s.
    """
    out: dict[str, np.ndarray] = {}
    for keyword, field, kind in _FORCINGS:
        forcing = getattr(options, field)
        if forcing is None:
            continue
        scale = forcing_targets(keyword, network)
        if scale.size == 0:
            continue
        values = period_values(
            forcing,
            time,
            kind,
            folder,
            coverage_policy=coverage_policy,
            label=f"{location}.{field}",
        )
        out[keyword] = np.asarray(values, dtype=float)[:, None] * scale[None, :]
    return out


# %% the reaches of the catchment
def reaches_in_basin(network: ReachNetwork, basin: np.ndarray | None) -> np.ndarray:
    """The reaches of a network whose cell is in the catchment.

    A reach without a cell follows the reaches above it, else the ones below. A network without any
    cell cannot be placed, so all of it counts, as it does without a catchment.

    Parameters
    ----------
    network : ReachNetwork
        Network to read.
    basin : np.ndarray | None
        True on the cells of the catchment, (ncell,), from `model.descent.catchment_cells`, None
        without a delineated catchment.

    Returns
    -------
    np.ndarray
        Boolean mask (n,).
    """
    placed = network.cell >= 0
    if basin is None or not placed.any():
        return np.ones(network.n, dtype=bool)
    inside = np.zeros(network.n, dtype=bool)
    inside[placed] = basin[network.cell[placed]]
    placed = placed.copy()
    for beside in (network.upstream_of, network.downstream_of):
        moving = True
        while moving:
            moving = False
            for reach in np.flatnonzero(~placed):
                near = beside(reach)
                near = near[placed[near]]
                if near.size:
                    inside[reach], placed[reach], moving = inside[near].any(), True, True
    return inside


def _above(network: ReachNetwork, reaches: np.ndarray) -> np.ndarray:
    """The reaches whose water comes to one of `reaches`, themselves left out unless they do.

    Parameters
    ----------
    network : ReachNetwork
        Network that is followed upstream.
    reaches : np.ndarray
        Numbers of the reaches to start from. Set in `model.streams.last_reaches`.

    Returns
    -------
    np.ndarray
        Boolean mask (n,).
    """
    above = np.zeros(network.n, dtype=bool)
    ahead = [int(reach) for reach in reaches]
    while ahead:
        for reach in network.upstream_of(ahead.pop()):
            if not above[reach]:
                above[reach] = True
                ahead.append(int(reach))
    return above


def last_reaches(network: ReachNetwork, basin: np.ndarray | None) -> np.ndarray:
    """The reaches where the water of the network leaves the catchment.

    A last reach has no reach of the catchment anywhere below it, so a channel that goes out and
    comes back on the edge of a coarse mesh counts once. A river of the next valley can cross one
    cell of the catchment. It is not a last reach, because most of the length that feeds it is
    outside, and a stream of the catchment that joins it there is read just above.

    Parameters
    ----------
    network : ReachNetwork
        Network to read. From `Model.rivers`.
    basin : np.ndarray | None
        True on the cells of the catchment, (ncell,), from `model.descent.catchment_cells`, None
        without a delineated catchment.

    Returns
    -------
    np.ndarray
        Numbers of these reaches, empty when the network drains nothing of the catchment.
    """
    inside = reaches_in_basin(network, basin)
    left = inside.copy()
    while True:
        last = np.flatnonzero(left & ~_above(network, np.flatnonzero(left)))
        foreign = []
        for reach in last:
            feeds = _above(network, np.array([reach]))
            feeds[reach] = True
            if network.rlen[feeds & inside].sum() < 0.5 * network.rlen[feeds].sum():
                foreign.append(reach)
        if not foreign:
            return last
        left[foreign] = False


def catchment_reaches(network: ReachNetwork, basin: np.ndarray | None) -> np.ndarray:
    """The reaches of the catchment, whose water passes by one of its last reaches.

    Parameters
    ----------
    network : ReachNetwork
        Network to read.
    basin : np.ndarray | None
        True on the cells of the catchment, (ncell,), None without a delineated catchment.

    Returns
    -------
    np.ndarray
        Boolean mask (n,), True everywhere without a catchment.
    """
    last = last_reaches(network, basin)
    counted = _above(network, last)
    counted[last] = True
    return counted & reaches_in_basin(network, basin)


def route_catchment_runoff(
    networks: Sequence[ReachNetwork], discharge: np.ndarray, basin: np.ndarray | None = None
) -> tuple[ReachNetwork, ...]:
    """Put the catchment runoff `discharge` (nper,) in m3/s into the reaches of the catchment.

    The networks that declare no runoff share it over the length of their reaches in the basin, so
    the basin water enters once and passes at the outlet. A declared runoff stays as written.

    Parameters
    ----------
    networks : Sequence[ReachNetwork]
        Stream networks of the model. Set in `model.model.build`.
    discharge : np.ndarray
        Catchment runoff of each period in m3/s, (nper,). Set in `model.model.build`.
    basin : np.ndarray | None, optional
        True on the cells of the catchment, None to share it over every reach. From
        `model.descent.catchment_cells`.

    Returns
    -------
    tuple[ReachNetwork, ...]
        Networks, those without a declared runoff sharing `discharge` by reach length.
    """
    lengths = [net.rlen * catchment_reaches(net, basin) for net in networks]
    total = sum(
        float(length.sum())
        for net, length in zip(networks, lengths, strict=True)
        if net.runoff is None
    )
    if total <= 0.0:
        return tuple(networks)
    return tuple(
        net
        if net.runoff is not None
        else replace(net, runoff=discharge[:, None] * (length / total)[None, :])
        for net, length in zip(networks, lengths, strict=True)
    )


# %% diversions and drains
def diversion_records(
    options: ReachNetworkOptions,
    network: ReachNetwork,
    time: TimeAxis,
    folder: Path,
    *,
    location: str,
    coverage_policy: str = "refuse",
) -> dict[str, np.ndarray]:
    """The diversion arrays of `ReachNetwork` from `diversions`, empty without any.

    `reach` and `to_reach` are 1-based ids of the explicit table. MF6 only diverts into a
    reach that the source also lists downstream. One `divflow` value per period.

    Parameters
    ----------
    options : ReachNetworkOptions
        Table of the network with its `diversions`.
    network : ReachNetwork
        Network the diversions act on.
    time : TimeAxis
        Periods of the run.
    folder : Path
        Folder where the relative paths of a series start.
    location : str
        Name of the network in refusals.
    coverage_policy : str, optional
        What to do with a period a series does not cover, `outside_record` of `[run]`.

    Returns
    -------
    dict[str, np.ndarray]
        Diversion arrays of `ReachNetwork`, empty without any.

    Raises
    ------
    ConfigError
        When a reach is outside the network, the target is not downstream or a value is out of
        bounds (E101).
    """
    if not options.diversions:
        return {}
    flows = np.zeros((time.ends.size, len(options.diversions)))
    for index, diversion in enumerate(options.diversions):
        here = f"{location}.diversions[{index}]"
        source, target = diversion.reach - 1, diversion.to_reach - 1
        if max(source, target) >= network.n:
            raise ConfigError(
                f"{here} names a reach outside the network (1..{network.n}).", code="E101"
            )
        if target not in network.downstream_of(source):
            raise ConfigError(
                f"{here}.to_reach {target + 1} is not downstream of reach {source + 1}; list it "
                "in the downstream of that reach.",
                code="E101",
            )
        forcing = diversion.value
        if forcing is None:
            continue
        share = diversion.rule == "fraction"
        flows[:, index] = period_values(
            forcing,
            time,
            "fraction" if share else "discharge",
            folder,
            coverage_policy=coverage_policy,
            label=f"{here}.value",
        )
        upper = 1.0 if share else np.inf
        if not np.all((flows[:, index] >= 0.0) & (flows[:, index] <= upper)):
            bounds = "a share in [0, 1]" if share else "0 or more [m3/s]"
            raise ConfigError(f"{here}.value must be {bounds}.", code="E101")
    return {
        "diversion_source": np.array([d.reach - 1 for d in options.diversions], dtype=np.int64),
        "diversion_target": np.array([d.to_reach - 1 for d in options.diversions], dtype=np.int64),
        "diversion_rule": np.array([d.rule.upper() for d in options.diversions]),
        "diversion_flow": flows,
    }


def drain_cells_of(network: ReachNetwork) -> np.ndarray:
    """The cells hosting a connected reach; their drain rows go when `bank_drain` is false.

    Parameters
    ----------
    network : ReachNetwork
        Network whose connected reaches are read. Set in `model.model.boundaries_of` or
        `solvers.modflow6.particles.river_mask`.

    Returns
    -------
    np.ndarray
        Sorted cells that hold a connected reach.
    """
    return np.unique(network.cell[network.cell >= 0]).astype(np.int64)


def feeding_reaches(
    terminal: np.ndarray, has_downstream: np.ndarray, *, location: str
) -> np.ndarray:
    """Find the reaches whose outflow leaves the network.

    They are the flagged terminals, else the single bare outlet.

    This is the one definition of the outlet rule, read by the stream-to-lake transfers.

    Parameters
    ----------
    terminal : np.ndarray
        True for the reaches flagged as ending on a lake shore. Set in
        `model.transfers.stream_to_lake_transfers`.
    has_downstream : np.ndarray
        True for the reaches that feed another one. Set in
        `model.transfers.stream_to_lake_transfers`.
    location : str
        Name of the network in refusals. Set in `model.model.streams_to_lakes`.

    Returns
    -------
    np.ndarray
        Numbers of the reaches whose outflow leaves the network.

    Raises
    ------
    ConfigError
        When there is no flag and not exactly one outlet (E101).
    """
    flagged = np.flatnonzero(np.asarray(terminal, dtype=bool))
    if flagged.size:
        return flagged
    outlets = np.flatnonzero(~np.asarray(has_downstream, dtype=bool))
    if outlets.size != 1:
        raise ConfigError(
            f"{location} has {outlets.size} outlets and no terminal-to-lake flag; "
            "outflow_to_lake cannot pick the feeding reach.",
            code="E101",
        )
    return outlets


# %% resolving a network
def resolve_network(
    grid: Grid,
    column: Column,
    options: ReachNetworkOptions,
    parents: list | None = None,
    *,
    name: str,
    location: str,
    lake_cell2d: frozenset[int] = frozenset(),
    lake_of_cell: dict[int, int] | None = None,
    descent: Descent | None = None,
    spillway_cells: tuple[int, ...] = (),
) -> ReachNetwork:
    """Resolve one network: explicit table or trace, reciprocal check, solved bed profile.

    `descent` and `spillway_cells` are read by `rectify_on_mesh` only.

    Parameters
    ----------
    grid : Grid
        Mesh of the model, from `pipeline.mesh.mesh_of`.
    column : Column
        Layers of the mesh. Set in `model.model.build`.
    options : ReachNetworkOptions
        Table of the network in `[model.streams]`. Set in `model.model.streams_on_the_mesh`.
    parents : list | None, optional
        Traced reaches, as `terrain.reaches.Reach` objects, None without a trace. Set in
        `model.model.streams_on_the_mesh`.
    name : str
        Name of the network. Set in `model.model.streams_on_the_mesh`.
    location : str
        Name of the network in refusals. Set in `model.model.streams_on_the_mesh`.
    lake_cell2d : frozenset[int], optional
        Cells covered by a lake. Set in `model.model.streams_on_the_mesh`.
    lake_of_cell : dict[int, int] | None, optional
        Lake number, from 0, of each lake cell. From `LakesOnMesh.lake_of_cell`.
    descent : Descent | None, optional
        Receivers of the model top, from `model.descent.descent_of`.
    spillway_cells : tuple[int, ...], optional
        Dam-toe cells. Set in `model.model.streams_on_the_mesh`.

    Returns
    -------
    ReachNetwork
        Network with its solved bed profile.

    Raises
    ------
    ConfigError
        When there is neither a reaches table nor a trace (E101).
    """
    if options.reaches:
        network = resolve_explicit_network(grid, column, options, name=name, location=location)
    elif parents is not None:
        network = resolve_trace_network(
            grid,
            column,
            options,
            parents,
            name=name,
            location=location,
            lake_cell2d=lake_cell2d,
            lake_of_cell=lake_of_cell,
            descent=descent,
            spillway_cells=spillway_cells,
        )
    else:
        raise ConfigError(
            f"{location} has neither an explicit reaches table nor a bound reach_trace; "
            "write [site] streams to delineate the river network.",
            code="E101",
        )
    assert_reciprocal(network, location=location)
    return apply_bed_profile(network, column, options, location=location)


# %% rules
def refuse_a_river_mesh_without_a_threshold(geographic, mesh, model) -> str | None:
    """A mesh that follows the rivers, with no threshold to draw them.

    A triangulation read from a file needs the rivers only for an active stream boundary.

    Parameters
    ----------
    geographic : SiteOptions
        The `[site]` table.
    mesh : MeshOptions
        The `[mesh]` table.
    model : ModelOptions
        The `[model]` table.

    Returns
    -------
    str | None
        Refusal sentence, None when the rivers can be drawn or are not needed.
    """
    if geographic.synthetic is not None or geographic.streams is not None:
        return None
    if mesh.engine == "regular":
        return None
    if mesh.path is not None:
        if "stream" not in model.boundaries:
            return None
        needed_by = "The 'stream' boundary on a mesh read from [mesh] path"
    elif mesh.engine in LUMPED:
        return None
    elif mesh.families.rivers == "cell":
        needed_by = f"[mesh] engine = {mesh.engine!r} with families.rivers = 'cell'"
    elif any(zone.above_stream is not None for zone in mesh.zones):
        needed_by = "[[mesh.zones]] above_stream"
    else:
        return None
    return missing_streams_refusal(geographic.streams, needed_by)


def refuse_a_size_by_order_without_orders(geographic, mesh, model) -> str | None:
    """A cell size, a width or a depth by Strahler order needs the orders of `[site.streams]`.

    Parameters
    ----------
    geographic : SiteOptions
        The `[site]` table.
    mesh : MeshOptions
        The `[mesh]` table.
    model : ModelOptions
        The `[model]` table.

    Returns
    -------
    str | None
        Refusal sentence, None when the orders are computed or not needed.
    """
    if geographic.streams is None or geographic.streams.order:
        return None
    named = [
        f"model.streams.{name}.{key}.by_order"
        for name, net in model.streams.items()
        for key in ("width", "bed_incision")
        if getattr(net, key).by_order is not None and net.reaches is None
    ]
    if mesh.rivers is not None and mesh.rivers.by_order is not None:
        named.insert(0, "mesh.rivers.by_order")
    if not named:
        return None
    return f"{named[0]} reads the Strahler orders: write site.streams.order = true"


def refuse_unknown_lake_names(model) -> str | None:
    """A lake named by an outlet, a mover or a network is one of [model.lakes], and another one.

    Parameters
    ----------
    model : ModelOptions
        The `[model]` table.

    Returns
    -------
    str | None
        Refusal sentence, None when every name is a lake.
    """
    named = []
    for lake_id, lake in model.lakes.items():
        for i, outlet in enumerate(lake.outlets):
            where = f"model.lakes.{lake_id}.outlets[{i}]"
            mover_lake = None if outlet.mover is None else outlet.mover.lake
            for key, name in ((f"{where}.to", outlet.to), (f"{where}.mover.lake", mover_lake)):
                if name == lake_id:
                    return f"{key} = {name!r} sends the lake into itself"
                named.append((key, name))
    named += [
        (f"model.streams.{net_id}.outflow_to_lake", net.outflow_to_lake)
        for net_id, net in model.streams.items()
    ]
    for key, name in named:
        if name is not None and name not in model.lakes:
            known = ", ".join(sorted(model.lakes)) or "none"
            return f"{key} = {name!r} names no lake (known: {known})"
    return None


def exits_said(model) -> dict[str, str]:
    """Say where the water table leaves in the cells each stream crosses, for `hmp check` and the run.

    Parameters
    ----------
    model : ModelOptions | None
        The `[model]` table, None for a project that stops before it.

    Returns
    -------
    dict[str, str]
        Name of each network that exchanges with the aquifer -> one sentence. Empty without a drain.
    """
    said: dict[str, str] = {}
    if model is None or model.drain is None:
        return said
    for name, net in model.streams.items():
        if not net.connected_to_aquifer:
            continue
        if not net.bank_drain:
            said[name] = (
                "in the cells it crosses the water table leaves by the bed only (bank_drain = false)"
            )
            continue
        goes = (
            "feeds the reach" if net.route_drainage else "leaves the model (route_drainage = false)"
        )
        said[name] = (
            "in the cells it crosses the water table leaves by the bed, and by the drain of the "
            f"ground beside the channel, whose water {goes}. This is bank_drain, on by default: "
            "false leaves the bed only, as in version 2"
        )
        if net.reaches is not None:
            continue
        depths = sorted(net.bed_incision.depths.values())
        if depths[0] > 0.0:
            deep = " to ".join(f"{one:g}" for one in dict.fromkeys((depths[0], depths[-1])))
            said[name] += (
                f". The bed lies {deep} m under the ground at least (bed_incision), so the water of "
                "the channel does not come back through this drain"
            )
        else:
            said[name] += (
                ". With bed_incision = 0 the bed lies at the ground, so the drain also takes water "
                "the bed has just lost: read the two terms together, or give the bed a depth"
            )
    return said


def warn_a_bed_that_holds_the_water_table_up(mesh, model) -> None:
    """Warn (never refuse) when a streambed lets out far less water than the drain it replaces.

    With `bank_drain = false` the cell of a reach has no drain, so the bed is its only exit. For a cell of
    side d the drain is K d^2 / b, the bed bed_K w d / bed_thickness. The ratio is known here for a
    written cell size, a K written as a value or by zone (the largest is read) and a traced network.
    With sizes or widths by Strahler order, the order with the highest ratio is read.

    Parameters
    ----------
    mesh : MeshOptions
        The `[mesh]` table.
    model : ModelOptions
        The `[model]` table.
    """
    by_order = (mesh.rivers.by_order if mesh.rivers else None) or {}
    side = (mesh.rivers.cell_size if mesh.rivers else None) or mesh.cell_size
    side = side or (max(by_order.values()) if by_order else None)
    K = model.K
    if model.drain is None or model.drain.conductance is not None or side is None or K is None:
        return
    written = [K.value] if K.value is not None else list((K.values or {}).values())
    if not written:
        return
    largest = K.factor * max(si_value("K", one, K.unit) for one in written)
    for name, net in model.streams.items():
        if net.bank_drain or net.reaches is not None or not net.connected_to_aquifer:
            continue
        widths = net.width.by_order or {1: net.width.value or net.width.coef}
        sizes = by_order or {1: side}
        across, width = max(
            ((of_order(sizes, n), of_order(widths, n)) for n in sorted({*sizes, *widths})),
            key=lambda pair: pair[0] / pair[1],
        )
        drain = largest * across**2 / model.drain.bed_thickness
        bed = net.bed_K * width * across / net.bed_thickness
        if drain <= net.widest_drain_ratio * bed:
            continue
        times = (
            f"about {drain / bed:.0f} times less water than" if bed > 0.0 else "no water, unlike"
        )
        warn(
            f"[model.streams.{name}] the bed lets out {times} the drain it replaces in the cells "
            f"of about {across:.0f} m the stream crosses, so the water table can stand metres above the "
            "ground there. Remove bank_drain = false to keep the drain beside the channel, or raise "
            "bed_K."
        )


TRAITS = {"sfr": ("model.streams", bool)}
"""The `sfr` trait: on when `[model.streams]` declares at least one network."""

RULES = {
    "refuse_a_river_mesh_without_a_threshold": (
        ("site", "mesh", "model"),
        refuse_a_river_mesh_without_a_threshold,
    ),
    "refuse_a_size_by_order_without_orders": (
        ("site", "mesh", "model"),
        refuse_a_size_by_order_without_orders,
    ),
    "refuse_unknown_lake_names": (("model",), refuse_unknown_lake_names),
    "warn_a_bed_that_holds_the_water_table_up": (
        ("mesh", "model"),
        warn_a_bed_that_holds_the_water_table_up,
    ),
}
