"""The river reaches of [flow.sinks_sources.sfr.<id>]: the resolved network the SFR package reads.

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
from hydromodpy.grid import Grid, cell_polygons
from hydromodpy.mesh.inputs import LUMPED
from hydromodpy.model.column import Column, top_active_layer
from hydromodpy.model.dated import ConstantForcing, period_values
from hydromodpy.model.descent import Descent
from hydromodpy.model.streams_options import (
    ReachNetworkOptions,
    ReachWidth,
    ReachWidthByOrder,
    ReachWidthConstant,
)
from hydromodpy.model.streams_rectify import rectify_reaches
from hydromodpy.terrain.site import missing_threshold_refusal
from hydromodpy.time import TimeAxis
from hydromodpy.units import to_si

MIN_PIECE_LENGTH_M = 1.0e-6
"""A share shorter than this [m] is a corner graze, not a reach."""

RTP_ABOVE_BOTTOM_M = 0.1
"""A bed on the cell bottom leaves no saturated thickness for the exchange."""


@dataclass(frozen=True)
class ReachNetwork:
    """One resolved network, per-reach arrays in ifno order, SI.

    `cell`/`layer` hold -1 where the reach has no aquifer cell. `terminal` flags the
    shoreline reaches, `terminal_lake` their 1-based lake (-1 bare). `up_*`/`down_*` are
    the CSR connections in ifno. Forcings are (nper, n) arrays, None when not declared.
    Diversion i takes water from reach `diversion_source[i]` to its downstream connection
    `diversion_target[i]` by the MF6 rule `diversion_rule[i]`; `diversion_flow` is (nper, k),
    a share of the source outflow for FRACTION and m3/s otherwise.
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
    terminal_lake: np.ndarray  # (n,) int64, 1-based, -1 none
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

    @property
    def n(self) -> int:
        return int(self.rlen.size)

    def downstream_of(self, ifno: int) -> np.ndarray:
        return self.down_val[self.down_ptr[ifno] : self.down_ptr[ifno + 1]]

    def upstream_of(self, ifno: int) -> np.ndarray:
        return self.up_val[self.up_ptr[ifno] : self.up_ptr[ifno + 1]]

    @property
    def downstream_increasing(self) -> bool:
        return all(d > i for i in range(self.n) for d in self.downstream_of(i))


@dataclass(frozen=True)
class LinePiece:
    """The share of one traced line held by one cell: length and middle along the line [m]."""

    cell: int
    length: float
    middle: float


def reach_width(width: ReachWidth, *, strahler: int, area_km2: float) -> float:
    """One reach width [m] from the law, clamped to the declared orders."""
    if isinstance(width, ReachWidthConstant):
        return float(width.value)
    if isinstance(width, ReachWidthByOrder):
        by_order = {int(order): float(w) for order, w in width.widths.items()}
        if strahler in by_order:
            return by_order[strahler]
        below = [order for order in by_order if order < strahler]
        return by_order[max(below)] if below else by_order[min(by_order)]
    return float(width.coef * max(float(area_km2), 0.0) ** width.exp)


def chain_pieces(grid: Grid, lines: list, *, family: str = "rivers") -> list[list[LinePiece]]:
    """Share each line among the chain cells of `family` nearest to it, length conserved."""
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
        pieces.append(_shared_along(line, cells[owned], grid.centres[cells[owned]]))
    return pieces


def _shared_along(line, cells: np.ndarray, centres: np.ndarray) -> list[LinePiece]:
    """Share the line among cells cut halfway between their projections on it."""
    import shapely

    if cells.size == 0:
        return []
    along = shapely.line_locate_point(line, shapely.points(centres))
    order = np.lexsort((cells, along))
    cells, along = cells[order], along[order]
    length = float(line.length)
    cuts = np.concatenate([[0.0], 0.5 * (along[1:] + along[:-1]), [length]])
    shares = np.diff(cuts)
    keep = shares >= MIN_PIECE_LENGTH_M
    if not keep.any():
        keep[np.argmax(shares)] = True
    starts = cuts[:-1][keep]
    starts[0] = 0.0
    stops = np.concatenate([starts[1:], [length]])
    return [
        LinePiece(int(cell), float(stop - start), float(0.5 * (start + stop)))
        for cell, start, stop in zip(cells[keep], starts, stops, strict=True)
    ]


def crossing_pieces(grid: Grid, line) -> list[LinePiece]:
    """Cut the line at the cell boundaries and give each cell the length inside it."""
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
        if total < MIN_PIECE_LENGTH_M:
            continue
        walked = np.cumsum(pieces[mine])
        half = int(np.searchsorted(walked, 0.5 * total))
        middle = starts[mine][half] + 0.5 * total - (walked[half] - pieces[mine][half])
        out.append(LinePiece(int(cell), total, float(middle)))
    out.sort(key=lambda piece: (piece.middle, piece.cell))
    return out


def number_reaches(nodes: list[dict], edges: list[tuple[int, int]], *, location: str) -> list[dict]:
    """Kahn-sort the post-split graph so ifno increases downstream; the sorted tie rule keeps it deterministic."""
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


def freeze_network(
    name: str, records: list[dict], *, rbth: float, rhk: float, man: float
) -> ReachNetwork:
    """The frozen network of the numbered records."""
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
        rbth=np.full(len(records), float(rbth)),
        rhk=np.full(len(records), float(rhk)),
        man=np.full(len(records), float(man)),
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
    )


def resolve_trace_network(
    grid: Grid,
    column: Column,
    options: ReachNetworkOptions,
    parents: list,
    *,
    name: str,
    location: str,
    lake_cell2d: frozenset[int] = frozenset(),
    lake_number_of: dict[int, int] | None = None,
    descent: Descent | None = None,
    spillway_cells: tuple[int, ...] = (),
) -> ReachNetwork:
    """Split the traced reaches onto the mesh, truncate at the lake, Kahn-number, freeze.

    `parents` are the traced reaches (`terrain/reaches.Reach`): `line`, `ifno`, `rtp`,
    `rgrd`, `strahler`, `area_km2`, `upstream`, `downstream`, `is_terminal_to_lake`,
    `terminal_lake`. A parent stopped on a lake cell flags its last kept sub-reach terminal
    to that lake.
    """
    lake_number_of = lake_number_of or {}
    parents = sorted(parents, key=lambda reach: int(reach.ifno))
    if not parents:
        raise ConfigError(f"{location} reach_trace holds no reach.", code="E101")
    lines = [parent.line for parent in parents]
    on_chains = any(chain.family == "rivers" for chain in grid.chains)
    if on_chains:
        pieces_by_parent = chain_pieces(grid, lines, family="rivers")
    else:
        pieces_by_parent = [crossing_pieces(grid, line) for line in lines]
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
                cut_lake = lake_number_of.get(int(cell2d))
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
                in_lake_lake_of[ifno] = lake_number_of.get(int(segments[0][0]))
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
            lake_number_of=lake_number_of,
            spillway_cells=spillway_cells,
        )
        if not nodes:
            raise ConfigError(
                f"{location}.rectify_on_mesh leaves no reach; lower "
                "rectify_min_component_cells or set rectify_on_mesh = false.",
                code="E101",
            )
    records = number_reaches(nodes, edges, location=location)
    return freeze_network(
        name,
        records,
        rbth=options.streambed_thickness,
        rhk=to_si(options.streambed_k, options.streambed_k_unit, "velocity"),
        man=options.manning,
    )


def _connection_ids(raw: list[int], reach_count: int, location: str, field: str) -> tuple[int, ...]:
    """Translate one 1-based connection list to validated 0-based ids."""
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
    """Build the network from the explicit `reaches` table, numbered as declared."""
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
            if row.cell.kind != "cell":
                raise ConfigError(
                    f"{row_location}.cell supports the cell-based location ([lay, row, col]) "
                    "for explicit reaches; coordinate locations are reserved for the "
                    "delineated path.",
                    code="E101",
                )
            lay, row_i, col = row.cell.cell
            if grid.shape is None:
                raise ConfigError(
                    f"{row_location}.cell [lay, row, col] addressing needs a structured grid.",
                    code="E101",
                )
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
                    f"{row_location}.cell layer {lay} is outside the grid: valid layers are "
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
                "ustrf": float(row.ustrf),
                "is_headwater": not upstream,
                "is_terminal_to_lake": False,
                "terminal_lake": None,
            }
        )
    _validate_ustrf_siblings(records, location=location)
    return freeze_network(
        name,
        records,
        rbth=options.streambed_thickness,
        rhk=to_si(options.streambed_k, options.streambed_k_unit, "velocity"),
        man=options.manning,
    )


def _validate_ustrf_siblings(records: list[dict], *, location: str) -> None:
    """The ustrf of the reaches fed by one bifurcation must sum to 1.0."""
    by_ifno = {record["ifno"]: record for record in records}
    for record in records:
        if len(record["downstream"]) <= 1:
            continue
        total = sum(by_ifno[d]["ustrf"] for d in record["downstream"])
        if not math.isclose(total, 1.0, rel_tol=0.0, abs_tol=1e-6):
            raise ConfigError(
                f"{location} reaches downstream of reach {record['ifno'] + 1} have ustrf "
                f"summing to {total}; siblings fed by one reach must sum to 1.0.",
                code="E101",
            )


def assert_reciprocal(network: ReachNetwork, *, location: str) -> None:
    """Every downstream link must be mirrored by the matching upstream link."""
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


def _downstream_order(network: ReachNetwork, *, location: str) -> list[int]:
    """Reach ids with every reach after all its upstream reaches; ties keep the declared order."""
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
    bed_incision: float | None,
    max_bed_sag: float,
    location: str,
) -> np.ndarray:
    """One solved streambed top per reach: inside its own cell, downhill where the box allows.

    The cell is the hard constraint (a bed never sits above the top of its own cell, an empty
    band is refused); the downhill order is held wherever the boxes allow it, the box wins
    where they disagree. `bed_incision` None only drops the sag floor.
    """
    top = np.asarray(column.top, dtype=float)
    botm = np.asarray(column.botm, dtype=float)
    rbth = float(network.rbth[0]) if network.n else 1.0
    slope = float(min_slope)
    order = _downstream_order(network, location=location)
    target = np.asarray(network.rtp, dtype=float)

    def drop(up: int, down: int) -> float:
        return slope * 0.5 * (float(network.rlen[up]) + float(network.rlen[down]))

    lo = np.full(network.n, -np.inf)
    hi = np.full(network.n, np.inf)
    for i in range(network.n):
        if network.cell[i] < 0:
            continue
        layer, cell = int(network.layer[i]), int(network.cell[i])
        low = float(botm[layer, cell]) + rbth + RTP_ABOVE_BOTTOM_M
        cell_top = float(top[cell]) if layer <= 0 else float(botm[layer - 1, cell])
        if bed_incision is None:
            high = cell_top
        else:
            high = cell_top - float(bed_incision)
            low = max(low, high - float(max_bed_sag))
        if low > high:
            raise SolverError(
                f"{location} reach {i} has no room for a streambed in its cell: the aquifer is "
                f"thinner there than bed_incision + streambed_thickness; lower bed_incision, "
                f"thin streambed_thickness, or deepen the layer.",
                code="E405",
            )
        lo[i], hi[i] = low, high
    for ifno in reversed(order):
        for down in network.downstream_of(ifno):
            d = int(down)
            lo[ifno] = max(lo[ifno], min(lo[d] + drop(ifno, d), hi[ifno]))
    solved = np.empty(network.n)
    for ifno in order:
        upper = hi[ifno]
        for up in network.upstream_of(ifno):
            u = int(up)
            upper = min(upper, solved[u] - drop(u, ifno))
        if upper < lo[ifno]:
            solved[ifno] = lo[ifno]
        else:
            solved[ifno] = min(max(target[ifno], lo[ifno]), upper)
    return solved


def apply_bed_profile(
    network: ReachNetwork, column: Column, options: ReachNetworkOptions, *, location: str
) -> ReachNetwork:
    """The network with its bed profile solved (`rtp` replaced)."""
    rtp = bed_profile(
        network,
        column,
        min_slope=options.min_slope,
        bed_incision=options.bed_incision,
        max_bed_sag=options.max_bed_sag,
        location=location,
    )
    return replace(network, rtp=rtp)


_FORCINGS = (
    ("inflow", "headwater_inflow", "discharge"),
    ("runoff", "runoff", "discharge"),
    ("rainfall", "rainfall", "velocity"),
    ("evaporation", "evaporation", "velocity"),
)
"""(array name, options field, unit kind) of the four network forcings."""


def forcing_targets(keyword: str, network: ReachNetwork) -> np.ndarray:
    """The per-reach scale of one forcing: inflow on headwaters by area, runoff by length."""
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
    coverage_policy: str = "error",
) -> dict[str, np.ndarray]:
    """The per-period forcings, one (nper, n) SI array per declared forcing.

    Each period value is scaled per reach (`si_value * scale`), so the runoff is shared by
    length and the inflow by drainage area on the headwaters.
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


def route_catchment_runoff(
    networks: Sequence[ReachNetwork], discharge: np.ndarray
) -> tuple[ReachNetwork, ...]:
    """Put the catchment runoff `discharge` (nper,) in m3/s into the reaches, by length.

    The networks that declare no runoff share it over their total reach length, so the
    basin water enters once. A declared runoff stays as written.
    """
    length = sum(float(net.rlen.sum()) for net in networks if net.runoff is None)
    if length <= 0.0:
        return tuple(networks)
    return tuple(
        net
        if net.runoff is not None
        else replace(net, runoff=discharge[:, None] * (net.rlen / length)[None, :])
        for net in networks
    )


def diversion_records(
    options: ReachNetworkOptions,
    network: ReachNetwork,
    time: TimeAxis,
    folder: Path,
    *,
    location: str,
    coverage_policy: str = "error",
) -> dict[str, np.ndarray]:
    """The diversion arrays of `ReachNetwork` from `diversions`, empty without any.

    `reach` and `to_reach` are 1-based ids of the explicit table. MF6 only diverts into a
    reach that the source also lists downstream. One `divflow` value per period.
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
        forcing = diversion.divflow
        if forcing is None:
            continue
        share = diversion.cprior == "FRACTION"
        if share and (
            forcing.units is not None
            or (isinstance(forcing, ConstantForcing) and isinstance(forcing.value, str))
        ):
            raise ConfigError(
                f"{here}.divflow is a share for FRACTION; write it without unit.", code="E101"
            )
        flows[:, index] = period_values(
            forcing,
            time,
            "discharge",
            folder,
            coverage_policy=coverage_policy,
            label=f"{here}.divflow",
        )
        upper = 1.0 if share else np.inf
        if not np.all((flows[:, index] >= 0.0) & (flows[:, index] <= upper)):
            bounds = "a share in [0, 1]" if share else "0 or more [m3/s]"
            raise ConfigError(f"{here}.divflow must be {bounds}.", code="E101")
    return {
        "diversion_source": np.array([d.reach - 1 for d in options.diversions], dtype=np.int64),
        "diversion_target": np.array([d.to_reach - 1 for d in options.diversions], dtype=np.int64),
        "diversion_rule": np.array([d.cprior for d in options.diversions]),
        "diversion_flow": flows,
    }


def drain_cells_of(network: ReachNetwork) -> np.ndarray:
    """The cells hosting a connected reach; their drain rows are dropped."""
    return np.unique(network.cell[network.cell >= 0]).astype(np.int64)


def feeding_reaches(
    terminal: np.ndarray, has_downstream: np.ndarray, *, location: str
) -> np.ndarray:
    """The reaches whose outflow leaves the network: the flagged terminals, else the single bare outlet.

    This is the one definition of the outlet rule; `terminal_reaches` and the stream-to-lake
    transfers both read it.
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


def terminal_reaches(network: ReachNetwork, *, location: str) -> np.ndarray:
    """The ifno of the reaches whose outflow feeds a lake, or the single bare outlet."""
    has_downstream = np.asarray(
        [network.down_ptr[i + 1] - network.down_ptr[i] > 0 for i in range(network.n)]
    )
    return feeding_reaches(network.terminal, has_downstream, location=location)


def check_network_options(options: ReachNetworkOptions, *, location: str) -> None:
    """Refuse a non-positive bed and the options that need another way to build the network."""
    if options.rectify_on_mesh and (options.reaches or not options.connected_to_aquifer):
        raise ConfigError(
            f"{location}.rectify_on_mesh re-draws a traced network on aquifer cells; remove "
            "the reaches table and keep connected_to_aquifer = true, or set it to false.",
            code="E101",
        )
    if options.streambed_thickness <= 0.0:
        raise ConfigError(
            f"{location}.streambed_thickness must be > 0, got {options.streambed_thickness}.",
            code="E101",
        )
    if options.diversions and not options.reaches:
        raise ConfigError(
            f"{location}.diversions requires the explicit reaches table; delineated reach ids "
            "are renumbered at build time so a config diversion cannot target them.",
            code="E101",
        )


def resolve_network(
    grid: Grid,
    column: Column,
    options: ReachNetworkOptions,
    parents: list | None = None,
    *,
    name: str,
    location: str,
    lake_cell2d: frozenset[int] = frozenset(),
    lake_number_of: dict[int, int] | None = None,
    descent: Descent | None = None,
    spillway_cells: tuple[int, ...] = (),
) -> ReachNetwork:
    """Resolve one network: explicit table or trace, reciprocal check, solved bed profile.

    `descent` and `spillway_cells` are read by `rectify_on_mesh` only.
    """
    check_network_options(options, location=location)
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
            lake_number_of=lake_number_of,
            descent=descent,
            spillway_cells=spillway_cells,
        )
    else:
        raise ConfigError(
            f"{location} has neither an explicit reaches table nor a bound reach_trace; run "
            "the river-network delineation step before the model build "
            "(geographic.river_network.enabled = true).",
            code="E101",
        )
    assert_reciprocal(network, location=location)
    return apply_bed_profile(network, column, options, location=location)


def refuse_a_river_mesh_without_a_threshold(geographic, mesh, flow) -> str | None:
    """A mesh that follows the rivers, with no threshold to draw them.

    A triangulation read from a file needs the rivers only for an active stream boundary.
    """
    if geographic.source_mode == "synthetic" or geographic.river_network.enabled:
        return None
    if mesh.engine == "regular":
        return None
    if mesh.triangle is not None and mesh.triangle.path is not None:
        stream = flow.bc.get("stream")
        if stream is None or not stream.enabled:
            return None
        needed_by = "The 'stream' boundary on a [mesh.triangle] path mesh"
    elif mesh.engine in LUMPED:
        return None
    elif mesh.families.rivers == "cell":
        needed_by = f"[mesh] engine = {mesh.engine!r} with families.rivers = 'cell'"
    elif any(zone.where == "height_above_stream" for zone in mesh.refinement_zone):
        needed_by = "[[mesh.refinement_zone]] where = 'height_above_stream'"
    else:
        return None
    return missing_threshold_refusal(geographic.river_network, needed_by)


TRAITS = {
    "sfr": (
        "flow.sinks_sources.sfr",
        lambda sfr: any(options.enabled for options in sfr.values()),
    ),
}
"""The `sfr` trait: on when one [flow.sinks_sources.sfr.<id>] table is enabled."""

RULES = {
    "refuse_a_river_mesh_without_a_threshold": (
        ("geographic", "mesh", "flow"),
        refuse_a_river_mesh_without_a_threshold,
    ),
}
