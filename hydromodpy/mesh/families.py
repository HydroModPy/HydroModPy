"""Face family rows the mesh engines share: oriented edges, the face table, the zones.

A family line lies on mesh edges. Each of its edges becomes one row with the cell on the
left of the oriented line as `cell_a` and the cell on the right as `cell_b` (-1 on the
domain boundary, where the row is flipped so that `cell_a` is the cell). The rows of every
family stack into one `FaceTable`. The regions the faces of a family cut are in `cells.py`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import numpy as np

from hydromodpy.errors import MeshError
from hydromodpy.grid import BOX_SIDES, FaceTable, Grid, box_side_of_edges, geometry

ROW_COLUMNS = ("cell_a", "cell_b", "node_a", "node_b", "zone_left", "zone_right")
"""The columns a family gives to the face table, one entry per row."""

_DTYPES = {
    "family": np.int16,
    "cell_a": np.int64,
    "cell_b": np.int64,
    "node_a": np.int64,
    "node_b": np.int64,
    "zone_left": np.int32,
    "zone_right": np.int32,
}


@dataclass(frozen=True)
class FamilyEdges:
    """The oriented mesh edges of one family, in line order.

    `line` is the source line of each row. `forward` is false where the row was flipped
    against its line to keep a cell on its left.
    """

    name: str
    node_a: np.ndarray
    node_b: np.ndarray
    cell_a: np.ndarray
    cell_b: np.ndarray
    zone_left: np.ndarray
    zone_right: np.ndarray
    line: np.ndarray
    forward: np.ndarray


@dataclass(frozen=True)
class EdgeLookup:
    """Directed edges of counter-clockwise triangles, keyed `a * n_nodes + b`.

    The edge table of the grid is undirected, so it cannot say which triangle lies on the
    left of `a -> b`. This one can.
    """

    n_nodes: int
    keys: np.ndarray
    cells: np.ndarray
    ccw: np.ndarray


def edge_lookup(vertices: np.ndarray, triangles: np.ndarray) -> EdgeLookup:
    """Index the directed edges of the triangles taken counter-clockwise."""
    corners = vertices[triangles]
    cross = (corners[:, 1, 0] - corners[:, 0, 0]) * (corners[:, 2, 1] - corners[:, 0, 1]) - (
        corners[:, 1, 1] - corners[:, 0, 1]
    ) * (corners[:, 2, 0] - corners[:, 0, 0])
    ccw = np.where((cross < 0.0)[:, None], triangles[:, [0, 2, 1]], triangles)
    source = ccw.ravel()
    target = ccw[:, [1, 2, 0]].ravel()
    n_nodes = len(vertices)
    keys = source.astype(np.int64) * n_nodes + target
    order = np.argsort(keys, kind="stable")
    cells = np.repeat(np.arange(len(triangles), dtype=np.int64), 3)
    return EdgeLookup(n_nodes=n_nodes, keys=keys[order], cells=cells[order], ccw=ccw)


def cell_left_of(lookup: EdgeLookup, node_a: np.ndarray, node_b: np.ndarray) -> np.ndarray:
    """The triangle on the left of each directed edge `a -> b`, -1 if none."""
    wanted = np.asarray(node_a, np.int64) * lookup.n_nodes + np.asarray(node_b, np.int64)
    position = np.minimum(np.searchsorted(lookup.keys, wanted), lookup.keys.size - 1)
    return np.where(lookup.keys[position] == wanted, lookup.cells[position], -1)


def fan(lookup: EdgeLookup, start: int, pivot: int, stop: int) -> list[int]:
    """Triangles met turning clockwise around `pivot`, from `start` on.

    `start` is the triangle left of an edge that ends at `pivot`. The list holds the
    triangles after `start` up to the one left of `pivot -> stop`. It is empty when the fan
    reaches the boundary first.
    """
    cells: list[int] = []
    current = start
    for _ in range(lookup.keys.size):
        corners = lookup.ccw[current].tolist()
        following = corners[(corners.index(pivot) + 1) % 3]
        if following == stop:
            return cells
        current = int(cell_left_of(lookup, np.array([following]), np.array([pivot]))[0])
        if current < 0:
            return []
        cells.append(current)
    return []


def without_repeats(values: np.ndarray) -> np.ndarray:
    """The values as int64, each run of equal neighbours kept once."""
    values = np.asarray(values, dtype=np.int64)
    if values.size == 0:
        return values
    return values[np.concatenate([[True], values[1:] != values[:-1]])]


def line_vertices(edges: FamilyEdges, line: int) -> np.ndarray:
    """The node ids along one source line, in the line direction."""
    rows = np.flatnonzero(edges.line == line)
    start = np.where(edges.forward[rows], edges.node_a[rows], edges.node_b[rows])
    stop = np.where(edges.forward[rows], edges.node_b[rows], edges.node_a[rows])
    sequence = np.concatenate([start[:1], stop]) if rows.size else np.empty(0, np.int64)
    return without_repeats(sequence)


def oriented_rows(
    name: str,
    lookup: EdgeLookup,
    edges: np.ndarray,
    line: np.ndarray,
    zone_left: np.ndarray,
    zone_right: np.ndarray,
) -> FamilyEdges:
    """Rows of oriented edges, flipped where only the right side is a cell."""
    edges = np.asarray(edges, dtype=np.int64).reshape(-1, 2)
    left = cell_left_of(lookup, edges[:, 0], edges[:, 1])
    right = cell_left_of(lookup, edges[:, 1], edges[:, 0])
    missing = (left < 0) & (right < 0)
    if np.any(missing):
        a, b = edges[np.flatnonzero(missing)[0]]
        raise MeshError(
            f"family {name!r}: edge ({a}, {b}) is not a triangle edge, "
            "snap the line to the mesh nodes",
            code="E301",
        )
    forward = left >= 0
    return FamilyEdges(
        name=name,
        node_a=np.where(forward, edges[:, 0], edges[:, 1]),
        node_b=np.where(forward, edges[:, 1], edges[:, 0]),
        cell_a=np.where(forward, left, right),
        cell_b=np.where(forward, right, -1),
        zone_left=np.where(forward, zone_left, zone_right).astype(np.int32),
        zone_right=np.where(forward, zone_right, zone_left).astype(np.int32),
        line=np.asarray(line, dtype=np.int64),
        forward=forward,
    )


def zone_names(lines) -> tuple[str, ...]:
    """Sorted zone names of every family of the plan (`MeshPlan.lines`)."""
    names = {zone for family in lines for zone in (*family.zone_left, *family.zone_right)}
    return tuple(sorted(names))


def box_side_edges(grid: Grid, lookup: EdgeLookup) -> tuple[FamilyEdges, ...]:
    """Families `boundary:<side>` of the boundary edges on each side of the vertex box."""
    geo = geometry(grid)
    outer = np.flatnonzero(geo.edge_cells[:, 1] < 0)
    pairs = geo.edge_nodes[outer]
    side = box_side_of_edges(grid.vertices, pairs[:, 0], pairs[:, 1])
    families = []
    for index, name in enumerate(BOX_SIDES):
        on_side = side == index
        if not np.any(on_side):
            continue
        unknown = np.full(int(on_side.sum()), -1, dtype=np.int32)
        families.append(
            oriented_rows(
                f"boundary:{name}",
                lookup,
                pairs[on_side],
                np.full(unknown.size, -1),
                unknown,
                unknown,
            )
        )
    return tuple(families)


def stack_faces(families: Sequence[tuple[str, Mapping[str, np.ndarray]]]) -> FaceTable:
    """The table of the rows of each family, family after family.

    Each family is its name and its columns `cell_a`, `cell_b`, `node_a` and `node_b`, one
    entry per row. `zone_left` and `zone_right` are -1 where a family leaves them out. A
    family without a row keeps its name and its index. Dtypes are the stored ones.
    """
    sizes = [np.asarray(columns["cell_a"]).size for _, columns in families]

    def column(key: str) -> np.ndarray:
        parts = [
            np.asarray(columns[key]).ravel() if key in columns else np.full(size, -1)
            for (_, columns), size in zip(families, sizes, strict=True)
        ]
        return np.concatenate(parts) if parts else np.empty(0, dtype=np.int64)

    names = tuple(name for name, _ in families)
    if len(set(names)) != len(names):
        raise MeshError(f"face family names repeat: {names}, give each family one name")
    table = FaceTable(
        names=names,
        family=np.repeat(np.arange(len(families)), sizes).astype(_DTYPES["family"]),
        **{key: column(key).astype(_DTYPES[key]) for key in ROW_COLUMNS},
    )
    return _checked(table)


def _checked(table: FaceTable) -> FaceTable:
    """Refuse a table whose rows name an index outside what they index."""
    if table.family.size == 0:
        return table
    if int(table.family.min()) < 0 or int(table.family.max()) >= len(table.names):
        raise MeshError("a face row names a family outside the names, fix the engine")
    if int(table.cell_a.min()) < 0 or int(table.cell_b.min()) < -1:
        raise MeshError("cell_a must be a cell id and cell_b a cell id or -1, fix the engine")
    if int(min(table.node_a.min(), table.node_b.min())) < 0:
        raise MeshError("face node ids must not be negative, fix the engine")
    return table


def face_table(families: Sequence[FamilyEdges]) -> FaceTable | None:
    """The face table of every family with at least one row, None when no family has one."""
    present = [family for family in families if family.cell_a.size]
    if not present:
        return None
    return stack_faces(
        [
            (
                family.name,
                {
                    "cell_a": family.cell_a,
                    "cell_b": family.cell_b,
                    "node_a": family.node_a,
                    "node_b": family.node_b,
                    "zone_left": family.zone_left,
                    "zone_right": family.zone_right,
                },
            )
            for family in present
        ]
    )
