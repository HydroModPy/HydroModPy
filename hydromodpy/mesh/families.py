"""Face family rows the mesh engines share: oriented edges, the face table, the zones.

Each edge of a family line becomes one row with the cell on the left of the oriented
line as `cell_a` and the cell on the right as `cell_b` (-1 on the domain boundary, where
the row is flipped so that `cell_a` is the cell). The rows of every family stack into one
`FaceTable`. The regions the faces of a family cut are in `cells.py`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import numpy as np

from hydromodpy.errors import MeshError
from hydromodpy.grid import BOX_SIDES, FaceTable, Grid, box_side_of_edges, geometry

# %% constants
ROW_COLUMNS = ("cell_a", "cell_b", "node_a", "node_b", "zone_left", "zone_right")
"""The columns a family gives to the face table, one entry per row."""

LAKE_FAMILY_NAME = "lakes"
"""Name of the lake-shore family whose open gaps warn instead of refusing the build."""

_DTYPES = {
    "family": np.int16,
    "cell_a": np.int64,
    "cell_b": np.int64,
    "node_a": np.int64,
    "node_b": np.int64,
    "zone_left": np.int32,
    "zone_right": np.int32,
}


# %% directed edges of the triangles
@dataclass(frozen=True)
class FamilyEdges:
    """The oriented mesh edges of one family, in line order.

    `line` is the source line of each row. `forward` is false where the row was flipped
    against its line to keep a cell on its left.

    Parameters
    ----------
    name : str
        Name of the family.
    node_a : np.ndarray
        First node of each edge.
    node_b : np.ndarray
        Second node of each edge.
    cell_a : np.ndarray
        Cell on the left of each edge.
    cell_b : np.ndarray
        Cell on the right of each edge, -1 on the boundary.
    zone_left : np.ndarray
        Zone index on the left of each edge, -1 when unknown.
    zone_right : np.ndarray
        Zone index on the right of each edge, -1 when unknown.
    line : np.ndarray
        Source line of each row.
    forward : np.ndarray
        False where the row was flipped against its line to keep a cell on its left.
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

    Parameters
    ----------
    n_nodes : int
        Number of nodes.
    keys : np.ndarray
        Sorted keys `a * n_nodes + b` of the directed edges.
    cells : np.ndarray
        Triangle of each key.
    ccw : np.ndarray
        Triangles taken counter-clockwise, (m, 3).
    """

    n_nodes: int
    keys: np.ndarray
    cells: np.ndarray
    ccw: np.ndarray


def edge_lookup(vertices: np.ndarray, triangles: np.ndarray) -> EdgeLookup:
    """Index the directed edges of the triangles taken counter-clockwise.

    Parameters
    ----------
    vertices : np.ndarray
        Node coordinates, (n, 2). From `MeshPlan.triangulation` or set in
        `mesh.triangle.triangulate`.
    triangles : np.ndarray
        Node ids of each triangle, (m, 3). From `MeshPlan.triangulation` or set in
        `mesh.triangle.triangulate`.

    Returns
    -------
    EdgeLookup
        Index of the directed edges.
    """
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
    """The triangle on the left of each directed edge `a -> b`, -1 if none.

    Parameters
    ----------
    lookup : EdgeLookup
        Directed edges, from `mesh.families.edge_lookup`.
    node_a : np.ndarray
        Start node of each directed edge. Set in `mesh.families.fan` or
        `mesh.families.oriented_rows`.
    node_b : np.ndarray
        End node of each directed edge. Set in `mesh.families.fan` or `mesh.families.oriented_rows`.

    Returns
    -------
    np.ndarray
        Triangle on the left of each edge, -1 if none.
    """
    wanted = np.asarray(node_a, np.int64) * lookup.n_nodes + np.asarray(node_b, np.int64)
    position = np.minimum(np.searchsorted(lookup.keys, wanted), lookup.keys.size - 1)
    return np.where(lookup.keys[position] == wanted, lookup.cells[position], -1)


def fan(lookup: EdgeLookup, start: int, pivot: int, stop: int) -> list[int]:
    """Triangles met turning clockwise around `pivot`, from `start` on.

    `start` is the triangle left of an edge that ends at `pivot`. The list holds the
    triangles after `start` up to the one left of `pivot -> stop`. It is empty when the fan
    reaches the boundary first.

    Parameters
    ----------
    lookup : EdgeLookup
        Directed edges, from `mesh.families.edge_lookup`.
    start : int
        Triangle on the left of an edge that ends at `pivot`. Set in `mesh.triangle._chains_of`.
    pivot : int
        Node turned around. From `FamilyEdges.node_b`.
    stop : int
        End node of the edge that leaves `pivot`. From `FamilyEdges.node_b`.

    Returns
    -------
    list[int]
        Triangles after `start`, empty when the fan reaches the boundary first.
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


# %% rows of a family
def without_repeats(values: np.ndarray) -> np.ndarray:
    """The values as int64, each run of equal neighbours kept once.

    Parameters
    ----------
    values : np.ndarray
        Integer values. Set in `mesh.families.line_vertices` or `mesh.triangle._chains_of`.

    Returns
    -------
    np.ndarray
        Values without equal neighbours, int64.
    """
    values = np.asarray(values, dtype=np.int64)
    if values.size == 0:
        return values
    return values[np.concatenate([[True], values[1:] != values[:-1]])]


def line_vertices(edges: FamilyEdges, line: int) -> np.ndarray:
    """The node ids along one source line, in the line direction.

    Parameters
    ----------
    edges : FamilyEdges
        Oriented edges of one family. From `ReadTriangulation.get`.
    line : int
        Index of the source line. Set in `mesh.voronoi.dual_chains`.

    Returns
    -------
    np.ndarray
        Node ids in the line direction.
    """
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
    """Rows of oriented edges, flipped where only the right side is a cell.

    Parameters
    ----------
    name : str
        Name of the family.
    lookup : EdgeLookup
        Directed edges, from `mesh.families.edge_lookup`.
    edges : np.ndarray
        Node pairs (n, 2) of the edges, in the line direction.
    line : np.ndarray
        Source line of each edge.
    zone_left : np.ndarray
        Zone index on the left of the line at each edge, -1 when unknown.
    zone_right : np.ndarray
        Zone index on the right of the line at each edge, -1 when unknown.

    Returns
    -------
    FamilyEdges
        Rows of the family.

    Raises
    ------
    MeshError
        When an edge is not a triangle edge.
    """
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
    """Sorted zone names of every family of the plan (`MeshPlan.lines`).

    Parameters
    ----------
    lines : sequence of LineFamily
        Line families of the plan, from `MeshPlan.lines`.

    Returns
    -------
    tuple[str, ...]
        Sorted zone names.
    """
    names = {zone for family in lines for zone in (*family.zone_left, *family.zone_right)}
    return tuple(sorted(names))


# %% the face table
def box_side_edges(grid: Grid, lookup: EdgeLookup) -> tuple[FamilyEdges, ...]:
    """Families `boundary:<side>` of the boundary edges on each side of the vertex box.

    Parameters
    ----------
    grid : Grid
        Triangle mesh. Set in `mesh.triangle.triangulate` or `mesh.voronoi.read_triangulation`.
    lookup : EdgeLookup
        Directed edges of its triangles, from `mesh.families.edge_lookup`.

    Returns
    -------
    tuple[FamilyEdges, ...]
        One family `boundary:<side>` per side that has boundary edges.
    """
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
    """Stack the rows of the families into one face table.

    A family without a row keeps its name and its index. `zone_left` and `zone_right` are -1 where a
    family leaves them out.

    Parameters
    ----------
    families : Sequence[tuple[str, Mapping[str, np.ndarray]]]
        Pairs of family name and columns of its rows.

    Returns
    -------
    FaceTable
        Face table, family after family.

    Raises
    ------
    MeshError
        When two families share a name or a row names an index out of range.
    """
    sizes = [np.asarray(columns["cell_a"]).size for _, columns in families]

    def column(key: str) -> np.ndarray:
        """Concatenate one column over the families.

        Parameters
        ----------
        key : str
            Name of the column. Set in `mesh.families.stack_faces`.

        Returns
        -------
        np.ndarray
            Values of the column, -1 where a family leaves it out.
        """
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
    """Refuse a table whose rows name an index outside what they index.

    Parameters
    ----------
    table : FaceTable
        Face table to check. Set in `mesh.families.stack_faces`.

    Returns
    -------
    FaceTable
        Same table.

    Raises
    ------
    MeshError
        When a family, cell or node index is out of range.
    """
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
    """The face table of every family with at least one row, None when no family has one.

    Parameters
    ----------
    families : Sequence[FamilyEdges]
        Oriented edges of the families. From `Triangulated.families` or set in `mesh.voronoi.dual`.

    Returns
    -------
    FaceTable | None
        Face table of the families with a row, None when none has one.
    """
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
