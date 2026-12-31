"""A two-dimensional grid of cells, structured or not: what every mesh engine returns.

A `Grid` holds the vertices, the cells as rows of vertex indices, the cell centres, and
the faces between cells. A structured grid also keeps its (rows, columns) shape, row 0
at the north. Every coordinate is in metres, in the projected CRS of the site.

The signed area and the centroid of a cell come from the shoelace (Gauss) formula on
its vertex ring p_i = (x_i, y_i), with p_{n} = p_{0}:

    A = 1/2 * sum_i (x_i * y_{i+1} - x_{i+1} * y_i)   (signed: negative on a clockwise ring)
    C = 1/(6 A) * sum_i (p_i + p_{i+1}) * (x_i * y_{i+1} - x_{i+1} * y_i)

The cell area is |A|; the centroid formula divides by the signed A, so a clockwise ring
gives the same centroid as an anticlockwise one.

A face is an edge shared by two cells; `geometry(grid)` tables the edges, the faces and
the cell adjacency of the grid.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

import numpy as np

from hydromodpy.errors import MeshError
from hydromodpy.options import Numbers, dev
from hydromodpy.units import Length

# %% constants
CELL_TYPES = {3: "triangle", 4: "quadrilateral"}
"""Cell type by number of nodes; any other count is a polygon."""

BOX_SIDES = ("west", "east", "south", "north")
"""The sides of the vertex box, in the order a boundary edge on two sides takes them."""

SIDE_TOLERANCE_REL = 1.0e-8
"""Share of the larger span of the vertex box within which an edge midpoint lies on a side."""

SIDE_TOLERANCE_ABS_M = 1.0e-9
"""Smallest distance [m] at which an edge midpoint still lies on a side of the box."""


# %% options
class TouchNumbers(Numbers):
    """[mesh.touch] when a point or a line lies on a side or a centre of a cell.

    A grid keeps the table it was made with (`Grid.touch`), so the boundaries, the barriers and
    the lakes put on it read the same distances.
    """

    vertex_merge: Length = dev(
        0.001,
        ge=1.0e-5,
        description="Two corners of cells closer than this are one corner, and a cell side lies on "
        "its line within this. Raise it when tiny sides stop a mesh.",
    )
    side_centre: float = dev(
        1.0e-6,
        ge=0,
        lt=0.5,
        unit="cell size",
        description="A cell centre this close to the west, east, south or north side of the "
        "domain lies on it. A fixed head of a Voronoi mesh is put on these cells.",
    )
    barrier_side: float = dev(
        0.5,
        gt=0,
        unit="side length",
        description="A cell side made for the barriers belongs to one barrier when its middle is "
        "closer than this to the line.",
    )
    barrier_gap: float = dev(
        0.001,
        ge=0,
        unit="median side",
        description="A part of a barrier without a cell side, longer than this, is closed with "
        "the sides the line crosses.",
    )
    centre_shift: float = dev(
        1.0e-6,
        gt=0,
        lt=0.5,
        unit="median distance between centres",
        description="A barrier drawn through cell centres is moved to its left by this, so that "
        "it crosses the sides there.",
    )
    crossing: Length = dev(
        1.0e-6,
        gt=0,
        description="A line that crosses the mesh this close to a cell marks this cell too, when "
        "mapped rivers are put on the cells.",
    )
    short_side: float = dev(
        0.001,
        ge=0,
        lt=1,
        unit="median side",
        description="A shorter side is left out of the angles of the quality report. It is also "
        "the distance at which a side covers the shore of a lake.",
    )
    crossed_cell: float = dev(
        1.0e-6,
        ge=0,
        lt=1,
        unit="cell size",
        description="A contact crosses a cell when its length inside is over this. The geology "
        "of this cell is then read on its own.",
    )


# %% the grid
@dataclass(frozen=True)
class FaceTable:
    """Faces of the mesh that follow a line family, oriented along its line.

    `cell_a` lies left of the line and `cell_b` right of it, -1 on the domain boundary.
    `family` indexes `names`, the zones index `Grid.zone_names`, -1 when unknown.

    Parameters
    ----------
    names : tuple[str, ...]
        Names of the line families.
    family : np.ndarray
        Index into `names` of each face, (n,) int16.
    cell_a : np.ndarray
        Cell on the left of the line, (n,) int64.
    cell_b : np.ndarray
        Cell on the right of the line, (n,) int64, -1 on the domain boundary.
    node_a : np.ndarray
        First node of each face, (n,) int64.
    node_b : np.ndarray
        Second node of each face, (n,) int64.
    zone_left : np.ndarray
        Zone on the left, index into `Grid.zone_names`, (n,) int32, -1 when unknown.
    zone_right : np.ndarray
        Zone on the right, index into `Grid.zone_names`, (n,) int32, -1 when unknown.
    """

    names: tuple[str, ...]
    family: np.ndarray  # (n,) int16, index into names
    cell_a: np.ndarray  # (n,) int64
    cell_b: np.ndarray  # (n,) int64, -1 on the boundary
    node_a: np.ndarray  # (n,) int64
    node_b: np.ndarray  # (n,) int64
    zone_left: np.ndarray  # (n,) int32, -1 unknown
    zone_right: np.ndarray  # (n,) int32, -1 unknown


@dataclass(frozen=True)
class Chain:
    """Cells a line family crosses, upstream to downstream (a river reach).

    Parameters
    ----------
    family : str
        Name of the line family.
    chain_id : int
        Id of the chain.
    cells : np.ndarray
        Cells from upstream to downstream, (k,) int64. A cell repeats only at a confluence.
    offset_m : np.ndarray | None, optional
        Distance along the line, (k,) float64 in m, or None.
    """

    family: str
    chain_id: int
    cells: np.ndarray  # (k,) int64; a cell repeats only at a confluence
    offset_m: np.ndarray | None = None  # (k,) float64, distance along the line, or None


@dataclass(frozen=True)
class Grid:
    """The cells of a mesh, in the projected CRS of the site, all lengths in metres.

    `vertices` is (n_nodes, 2) float64 of x, y. `cells` is (n_cells, max_nodes) of vertex
    indices into `vertices`, -1 padded after the last corner of the cell. `centres` is
    (n_cells, 2) float64, the cell centre as the engine defines it (`center_kind`):
    `cell_center` of a structured grid, `vertex_mean` of a triangulation, `generator` of
    a Voronoi cell, `interior_point` of the catchment. `engine` names the engine that
    built the grid, `shape` its (rows, columns) when structured, row 0 at the north.
    `families` maps a family name to its cell indices. `faces` and `chains` carry the
    line families the engine followed, `cell_zone` the zone of each cell as an index into
    `zone_names` (-1 unknown). `seed` is the seed of a generated mesh, `notes` its
    statements, `touch` the distances at which a point or a line lies on a cell side.

    Parameters
    ----------
    vertices : np.ndarray
        x and y of the nodes in m, (n_nodes, 2) float64.
    cells : np.ndarray
        Vertex indices of each cell, (n_cells, max_nodes), -1 after the last corner.
    centres : np.ndarray
        Centre of each cell as the engine defines it, (n_cells, 2) float64.
    engine : str
        Name of the mesh engine that built the grid, such as "regular" or "triangle".
    shape : tuple[int, int] | None, optional
        Number of rows and of columns of a structured grid, row 0 at the north, else None.
    crs : str | None, optional
        Projected CRS, such as "EPSG:2154".
    center_kind : str, optional
        Kind of `centres`, "cell_center", "generator", "vertex_mean" or "interior_point".
    families : dict[str, np.ndarray], optional
        Cell indices of each family, by name.
    faces : FaceTable | None, optional
        Faces of the line families the engine followed.
    chains : tuple[Chain, ...], optional
        Cells crossed by the line families, upstream to downstream.
    cell_zone : np.ndarray | None, optional
        Zone of each cell as an index into `zone_names`, (n_cells,) int32, -1 when unknown.
    zone_names : tuple[str, ...], optional
        Names of the zones.
    seed : int | None, optional
        Seed of a generated mesh.
    notes : tuple[str, ...], optional
        Statements of the engine.
    touch : TouchNumbers
        Distances at which a point or a line lies on a cell side, from `[mesh.touch]`.
    """

    vertices: np.ndarray  # (n_nodes, 2) float64, x and y in metres
    cells: np.ndarray  # (n_cells, max_nodes) vertex indices, -1 after the last corner
    centres: np.ndarray  # (n_cells, 2) float64
    engine: str  # the mesh engine that built it, "regular", "triangle", "catchment", ...
    shape: tuple[int, int] | None = None  # (rows, columns) of a structured grid, row 0 north
    crs: str | None = None  # the projected CRS, "EPSG:2154"
    center_kind: str = "cell_center"  # cell_center, generator, vertex_mean, interior_point
    families: dict[str, np.ndarray] = field(default_factory=dict)  # name -> cell indices
    faces: FaceTable | None = None
    chains: tuple[Chain, ...] = ()
    cell_zone: np.ndarray | None = None  # (n_cells,) int32, -1 unknown
    zone_names: tuple[str, ...] = ()
    seed: int | None = None
    notes: tuple[str, ...] = ()
    touch: TouchNumbers = TouchNumbers()  # when a point or a line lies on a cell side

    @property
    def n_cells(self) -> int:
        """The number of cells."""
        return int(self.cells.shape[0])

    @property
    def area(self) -> np.ndarray:
        """Cell areas in m2, |A| of the shoelace formula on each vertex ring."""
        xy = np.asarray(self.vertices, dtype=np.float64)[:, :2]
        rows = np.asarray(self.cells, dtype=np.int64)
        return _areas_and_centroids(xy, rows, _next_corner(rows))[0]

    @property
    def face_cells(self) -> np.ndarray:
        """(n_faces, 2): the two cells of each face shared by two cells, smaller id first."""
        geo = geometry(self)
        return geo.edge_cells[geo.edge_cells[:, 1] >= 0]

    def family(self, name: str) -> np.ndarray:
        """Cell indices of a named family: its chain cells and both sides of its faces.

        Parameters
        ----------
        name : str
            Name of the family.

        Returns
        -------
        np.ndarray
            Sorted cells of the family.
        """
        parts = [np.asarray(self.families.get(name, np.zeros(0, dtype=np.int64)))]
        parts += [c.cells for c in self.chains if c.family == name]
        if self.faces is not None and name in self.faces.names:
            rows = self.faces.family == self.faces.names.index(name)
            parts += [self.faces.cell_a[rows], self.faces.cell_b[rows]]
        cells = np.concatenate([np.asarray(p, dtype=np.int64) for p in parts])
        return np.unique(cells[cells >= 0])


# %% geometry and adjacency
@dataclass(frozen=True)
class Geometry:
    """Areas, centroids, edge table and CSR adjacency of a grid, from `geometry(grid)`.

    `edge_nodes` rows hold `node_a < node_b` and are sorted by that pair. `edge_cells`
    rows hold `cell_a < cell_b` on an interior edge and `(cell, -1)` on the boundary.

    Parameters
    ----------
    padded : np.ndarray
        Node indices of each cell, (n_cells, k) int32, -1 after the last node.
    areas : np.ndarray
        Area of each cell in m2, (n_cells,) float64.
    area_centroids : np.ndarray
        Area centroid of each cell, (n_cells, 2) float64.
    edge_nodes : np.ndarray
        Two nodes of each edge, (n_edges, 2) int64, `node_a < node_b`, sorted by that pair.
    edge_cells : np.ndarray
        Two cells of each edge, (n_edges, 2) int64, `cell_a < cell_b` inside and (cell, -1) on the
        boundary.
    edge_length : np.ndarray
        Length of each edge in m, (n_edges,) float64.
    edge_midpoint : np.ndarray
        Midpoint of each edge, (n_edges, 2) float64.
    adjacency_indptr : np.ndarray
        Row pointers of the CSR cell adjacency, (n_cells + 1,) int64.
    adjacency_indices : np.ndarray
        Neighbour cells of the CSR adjacency, (n_adjacent,) int64.
    n_nodes : int
        Number of nodes.
    """

    padded: np.ndarray  # (n_cells, k) int32, node indices, -1 after the last node
    areas: np.ndarray  # (n_cells,) float64
    area_centroids: np.ndarray  # (n_cells, 2) float64
    edge_nodes: np.ndarray  # (n_edges, 2) int64
    edge_cells: np.ndarray  # (n_edges, 2) int64, -1 outside
    edge_length: np.ndarray  # (n_edges,) float64
    edge_midpoint: np.ndarray  # (n_edges, 2) float64
    adjacency_indptr: np.ndarray  # (n_cells + 1,) int64
    adjacency_indices: np.ndarray  # (n_adjacent,) int64
    n_nodes: int

    @property
    def n_cells(self) -> int:
        """Number of cells."""
        return int(self.areas.size)


def geometry(grid: Grid) -> Geometry:
    """Padded rows, areas, centroids, edges and adjacency of a grid, kept on the grid.

    Raises E300 when an edge is shared by more than two cells or a cell uses one edge
    twice. The result is kept on the grid, so a second call is free.

    Parameters
    ----------
    grid : Grid
        Grid of the mesh.

    Returns
    -------
    Geometry
        Read-only geometry of the grid.
    """
    kept = grid.__dict__.get("_geometry")
    if kept is not None:
        return kept
    xy = np.asarray(grid.vertices, dtype=np.float64)[:, :2]
    table = np.asarray(grid.cells).astype(np.int64)
    rows = np.where((table >= 0) & (table < xy.shape[0]), table, -1)
    next_col = _next_corner(rows)
    areas, centroids = _areas_and_centroids(xy, rows, next_col)
    edge_nodes, edge_cells = _edge_table(rows, next_col, xy.shape[0])
    start, stop = xy[edge_nodes[:, 0]], xy[edge_nodes[:, 1]]
    delta = stop - start
    indptr, indices = _csr_adjacency(edge_cells, int(rows.shape[0]))
    arrays = Geometry(
        padded=rows.astype(np.int32),
        areas=areas,
        area_centroids=centroids,
        edge_nodes=edge_nodes,
        edge_cells=edge_cells,
        edge_length=np.hypot(delta[:, 0], delta[:, 1]),
        edge_midpoint=start + 0.5 * delta,
        adjacency_indptr=indptr,
        adjacency_indices=indices,
        n_nodes=int(xy.shape[0]),
    )
    for array in vars(arrays).values():
        if isinstance(array, np.ndarray):
            array.flags.writeable = False
    grid.__dict__["_geometry"] = arrays
    return arrays


def _next_corner(padded: np.ndarray) -> np.ndarray:
    """For each padded slot, the column of the next corner of its cell.

    Parameters
    ----------
    padded : np.ndarray
        Node indices of each cell, -1 after the last node.

    Returns
    -------
    np.ndarray
        Column of the next corner of its cell, for each slot.
    """
    lengths = (padded >= 0).sum(axis=1)
    cols = np.arange(padded.shape[1])[None, :]
    return np.where(cols + 1 < lengths[:, None], cols + 1, 0)


def _ring_terms(
    vertices: np.ndarray, padded: np.ndarray, next_col: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Compute the shoelace terms of each cell.

    The terms are the first corner of each cell, its corners and their next ones, and the cross
    products x_i * y_{i+1} - x_{i+1} * y_i. Corners are taken relative to the first corner of their
    cell: at Lambert-93 magnitudes the raw cross products reach 1e12 m2 and lose their last digits,
    and the sum of the relative cross products is the same as the raw one.

    Parameters
    ----------
    vertices : np.ndarray
        x and y of the nodes in m, (n_nodes, 2).
    padded : np.ndarray
        Node indices of each cell, -1 after the last node.
    next_col : np.ndarray
        Column of the next corner of each slot, from `grid._next_corner`.

    Returns
    -------
    origin : np.ndarray
        First corner of each cell, in m.
    p : np.ndarray
        Corners relative to `origin`, in m, 0 in the padding.
    q : np.ndarray
        Next corners relative to `origin`, in m, 0 in the padding.
    cross : np.ndarray
        Cross product of each side, in m2, 0 in the padding.
    """
    valid = padded >= 0
    rows = np.arange(padded.shape[0])[:, None]
    nxt = padded[rows, next_col]
    origin = vertices[padded[:, 0]]
    p = np.where(valid[..., None], vertices[np.where(valid, padded, 0)], 0.0) - origin[:, None]
    q = np.where(valid[..., None], vertices[np.where(valid, nxt, 0)], 0.0) - origin[:, None]
    cross = np.where(valid, p[..., 0] * q[..., 1] - q[..., 0] * p[..., 1], 0.0)
    return origin, p, q, cross


def _areas_and_centroids(
    vertices: np.ndarray, padded: np.ndarray, next_col: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Compute the area and the centroid of each cell from its vertex ring.

    The area is |A| in m2, with the signed A = 1/2 * sum_i cross_i and the centroid C = sum_i (p_i +
    p_{i+1}) * cross_i / (6 A).

    Parameters
    ----------
    vertices : np.ndarray
        x and y of the nodes in m, (n_nodes, 2).
    padded : np.ndarray
        Node indices of each cell, -1 after the last node.
    next_col : np.ndarray
        Column of the next corner of each slot, from `grid._next_corner`.

    Returns
    -------
    areas : np.ndarray
        Area of each cell, in m2.
    centroids : np.ndarray
        Centroid of each cell, (n_cells, 2), in m.
    """
    if padded.ndim != 2 or padded.shape[1] == 0:
        return np.zeros(len(padded)), np.zeros((len(padded), 2))
    origin, p, q, cross = _ring_terms(vertices, padded, next_col)
    signed_double = cross.sum(axis=1)
    with np.errstate(invalid="ignore", divide="ignore"):
        cx = ((p[..., 0] + q[..., 0]) * cross).sum(axis=1) / (3.0 * signed_double)
        cy = ((p[..., 1] + q[..., 1]) * cross).sum(axis=1) / (3.0 * signed_double)
    return 0.5 * np.abs(signed_double), origin + np.column_stack([cx, cy])


def _edge_table(
    padded: np.ndarray, next_col: np.ndarray, n_nodes: int
) -> tuple[np.ndarray, np.ndarray]:
    """`edge_nodes` and `edge_cells` from the padded rows.

    A corner repeated in a row gives a zero-length side with no face. It is dropped.

    Parameters
    ----------
    padded : np.ndarray
        Node indices of each cell, -1 after the last node. Set in `grid.geometry`.
    next_col : np.ndarray
        Column of the next corner of each slot, from `grid._next_corner`.
    n_nodes : int
        Number of nodes. From `Grid.vertices`.

    Returns
    -------
    edge_nodes : np.ndarray
        Two nodes of each edge, (n_edges, 2).
    edge_cells : np.ndarray
        Two cells of each edge, (n_edges, 2), -1 outside the grid.

    Raises
    ------
    MeshError
        When an edge is shared by more than two cells or a cell uses one edge twice.
    """
    rows = np.arange(padded.shape[0])[:, None]
    node_a = padded
    node_b = padded[rows, next_col]
    keep = (node_a >= 0) & (node_a != node_b)
    owner = np.broadcast_to(rows, padded.shape)[keep]
    lo = np.minimum(node_a, node_b)[keep]
    hi = np.maximum(node_a, node_b)[keep]
    keys = lo * np.int64(n_nodes) + hi
    unique_keys, inverse, counts = np.unique(keys, return_inverse=True, return_counts=True)
    if counts.size and counts.max() > 2:
        bad = unique_keys[counts > 2][0]
        raise MeshError(
            f"edge ({bad // n_nodes}, {bad % n_nodes}) is shared by {int(counts.max())} cells, "
            "a planar edge has at most two: fix the mesh"
        )
    order = np.argsort(inverse, kind="stable")
    owners = owner[order]
    starts = np.cumsum(counts) - counts
    first = owners[starts]
    second = np.where(counts == 2, owners[np.minimum(starts + 1, owners.size - 1)], -1)
    twice = (counts == 2) & (first == second)
    if np.any(twice):
        raise MeshError(f"cell {int(first[twice][0])} uses one edge twice: fix the mesh")
    interior = second >= 0
    cell_a = np.where(interior, np.minimum(first, second), first)
    cell_b = np.where(interior, np.maximum(first, second), -1)
    edge_nodes = np.column_stack([unique_keys // n_nodes, unique_keys % n_nodes])
    return edge_nodes, np.column_stack([cell_a, cell_b]).astype(np.int64)


def _csr_adjacency(edge_cells: np.ndarray, n_cells: int) -> tuple[np.ndarray, np.ndarray]:
    """Build the CSR cell adjacency from the edge table.

    Parameters
    ----------
    edge_cells : np.ndarray
        Two cells of each edge, (n_edges, 2), -1 outside the grid, from `grid._edge_table`.
    n_cells : int
        Number of cells. Set in `grid.geometry`.

    Returns
    -------
    indptr : np.ndarray
        Row pointers, (n_cells + 1,).
    indices : np.ndarray
        Sorted neighbours of each cell, one row after the other.
    """
    inner = edge_cells[edge_cells[:, 1] >= 0]
    src = np.concatenate([inner[:, 0], inner[:, 1]])
    dst = np.concatenate([inner[:, 1], inner[:, 0]])
    keys = np.unique(src * np.int64(n_cells) + dst)
    rows = keys // n_cells
    indptr = np.zeros(n_cells + 1, dtype=np.int64)
    np.cumsum(np.bincount(rows, minlength=n_cells), out=indptr[1:])
    return indptr, (keys % n_cells).astype(np.int64)


# %% edges and neighbours
def amend(grid: Grid, **changes) -> Grid:
    """The grid with other families, zones, notes or seed, its derived geometry carried over.

    `vertices` and `cells` cannot change here, because the geometry would no longer fit.

    Parameters
    ----------
    grid : Grid
        Grid to copy.
    **changes : Any
        Fields of `Grid` to replace, other than `vertices` and `cells`.

    Returns
    -------
    Grid
        New grid that keeps the derived geometry.

    Raises
    ------
    ValueError
        When `vertices` or `cells` is given.
    """
    if "vertices" in changes or "cells" in changes:
        raise ValueError("amend keeps the nodes and the cells, build a new Grid to change them")
    new = replace(grid, **changes)
    kept = grid.__dict__.get("_geometry")
    if kept is not None:
        new.__dict__["_geometry"] = kept
    return new


def edge_ids(grid: Grid, node_a: np.ndarray, node_b: np.ndarray) -> np.ndarray:
    """Id of the edge joining each pair of nodes, -1 where none does, either node order.

    Parameters
    ----------
    grid : Grid
        Grid of the mesh.
    node_a : np.ndarray
        One node of each pair.
    node_b : np.ndarray
        Other node of each pair.

    Returns
    -------
    np.ndarray
        Id of the edge of each pair, -1 where none joins them.
    """
    geo = geometry(grid)
    a = np.asarray(node_a, dtype=np.int64)
    b = np.asarray(node_b, dtype=np.int64)
    low, high = np.minimum(a, b), np.maximum(a, b)
    keys = geo.edge_nodes[:, 0] * np.int64(geo.n_nodes) + geo.edge_nodes[:, 1]
    if keys.size == 0:
        return np.full(low.shape, -1, dtype=np.int64)
    probe = low * np.int64(geo.n_nodes) + high
    position = np.minimum(np.searchsorted(keys, probe), keys.size - 1)
    found = (keys[position] == probe) & (low >= 0) & (high < geo.n_nodes)
    return np.where(found, position, -1)


def edge_between(grid: Grid, cell_a: np.ndarray, cell_b: np.ndarray) -> np.ndarray:
    """Id of the interior edge two cells share, -1 where they share none, either cell order.

    Two cells that share several edges give the one with the smallest id.

    Parameters
    ----------
    grid : Grid
        Grid of the mesh.
    cell_a : np.ndarray
        One cell of each pair.
    cell_b : np.ndarray
        Other cell of each pair.

    Returns
    -------
    np.ndarray
        Id of the interior edge of each pair, the smallest when several, -1 where they share none.
    """
    geo = geometry(grid)
    a = np.asarray(cell_a, dtype=np.int64)
    b = np.asarray(cell_b, dtype=np.int64)
    interior = np.flatnonzero(geo.edge_cells[:, 1] >= 0)
    keys = geo.edge_cells[interior, 0] * np.int64(geo.n_cells) + geo.edge_cells[interior, 1]
    order = np.argsort(keys, kind="stable")
    keys, edges = keys[order], interior[order]
    if keys.size == 0:
        return np.full(a.shape, -1, dtype=np.int64)
    probe = np.minimum(a, b) * np.int64(geo.n_cells) + np.maximum(a, b)
    position = np.minimum(np.searchsorted(keys, probe), keys.size - 1)
    found = (
        (keys[position] == probe)
        & (a != b)
        & (np.minimum(a, b) >= 0)
        & (np.maximum(a, b) < geo.n_cells)
    )
    return np.where(found, edges[position], -1)


def neighbours(grid: Grid, cell: int) -> np.ndarray:
    """Sorted ids of the cells that share a face with `cell`.

    Parameters
    ----------
    grid : Grid
        Grid of the mesh.
    cell : int
        Index of the cell.

    Returns
    -------
    np.ndarray
        Sorted ids of the cells that share a face with it.
    """
    geo = geometry(grid)
    return geo.adjacency_indices[geo.adjacency_indptr[cell] : geo.adjacency_indptr[cell + 1]]


def box_side_of_edges(vertices: np.ndarray, node_a: np.ndarray, node_b: np.ndarray) -> np.ndarray:
    """Per edge, the index in `BOX_SIDES` of the side of the vertex box it lies on, else -1.

    An edge lies on a side when its midpoint is within `SIDE_TOLERANCE_REL` of the larger
    span of the box (`SIDE_TOLERANCE_ABS_M` at least) from that side's line. An edge on
    two sides, at a corner, takes the first in `BOX_SIDES`. The caller picks the boundary
    edges.

    Parameters
    ----------
    vertices : np.ndarray
        x and y of the nodes in m, (n_nodes, 2). From `Grid.vertices` or
        `mesh.voronoi._dual_tessellation`.
    node_a : np.ndarray
        First node of each edge. From `Geometry.edge_nodes`.
    node_b : np.ndarray
        Second node of each edge. From `Geometry.edge_nodes`.

    Returns
    -------
    np.ndarray
        Index in `BOX_SIDES` of the side each edge lies on, else -1.
    """
    xy = np.asarray(vertices, dtype=np.float64)[:, :2]
    low, high = xy.min(axis=0), xy.max(axis=0)
    tolerance = max(SIDE_TOLERANCE_ABS_M, SIDE_TOLERANCE_REL * max(*(high - low), 1.0))
    middle = 0.5 * (xy[np.asarray(node_a)] + xy[np.asarray(node_b)])
    sides = np.full(middle.shape[0], -1, dtype=np.int64)
    for index, (axis, value) in enumerate(((0, low[0]), (0, high[0]), (1, low[1]), (1, high[1]))):
        sides[(sides < 0) & (np.abs(middle[:, axis] - value) <= tolerance)] = index
    return sides


# %% polygons and vertices
def cell_polygons(vertices: np.ndarray, cells: np.ndarray, *, keep_invalid: bool = False):
    """One shapely polygon per cell row, None where the cell is degenerate.

    A negative or out-of-range node is dropped and the others keep their order. A cell of
    fewer than three nodes is None. An invalid or empty polygon is None too, unless
    `keep_invalid`.

    Parameters
    ----------
    vertices : np.ndarray
        x and y of the nodes, (n_nodes, 2).
    cells : np.ndarray
        Node indices of each cell, -1 for none.
    keep_invalid : bool, optional
        True keeps the invalid and empty polygons.

    Returns
    -------
    ndarray
        One shapely polygon per cell, None where the cell is degenerate.
    """
    import shapely

    points = np.asarray(vertices, dtype=float)[:, :2]
    table = np.asarray(cells).astype(np.int64)
    rows = np.where((table >= 0) & (table < points.shape[0]), table, -1)
    rows = np.take_along_axis(rows, np.argsort(rows < 0, axis=1, kind="stable"), axis=1)
    sizes = (rows >= 0).sum(axis=1)
    polygons = np.full(rows.shape[0], None, dtype=object)
    # One shapely call per node count: cell by cell is thirty times slower on 240 000 cells.
    for size in np.unique(sizes[sizes >= 3]):
        picked = np.flatnonzero(sizes == size)
        polygons[picked] = shapely.polygons(points[rows[picked, :size]])
    if not keep_invalid:
        # shapely.is_valid silences GEOS inside warnings.catch_warnings, which is not
        # thread safe: two runs in two threads would leave the filters changed (rule 15).
        polygons[~shapely.lib.is_valid(polygons) | shapely.is_empty(polygons)] = None
    return polygons


def vertex_keys(xy: np.ndarray, merge: float = TouchNumbers().vertex_merge) -> np.ndarray:
    """One int64 key per point on a grid of `merge` m: equal keys are one vertex.

    Coordinates are rounded half to even. A point 2^31 steps or more from the origin is
    refused, since keys would collide there.

    Parameters
    ----------
    xy : np.ndarray
        Points in m, (points, 2).
    merge : float, optional
        Step in m of the grid the coordinates are rounded to, from `[mesh.touch]`.

    Returns
    -------
    np.ndarray
        One int64 key per point, equal keys being one vertex.

    Raises
    ------
    MeshError
        When a point is 2^31 steps or more from the origin.
    """
    steps = np.rint(np.asarray(xy, dtype=float).reshape(-1, 2) / merge)
    if np.abs(steps).max(initial=0.0) >= 2.0**31:
        raise MeshError(
            f"the local frame spans more than 2^31 steps of {merge:g} m along an axis, shift the "
            "origin or raise [mesh.touch] vertex_merge",
            code="E301",
        )
    cells = steps.astype(np.int64)
    return cells[:, 0] * np.int64(1 << 32) + (cells[:, 1] + np.int64(1 << 31))


def polygon_rings(*geometries) -> list:
    """Every ring of the polygons as lines, exterior first, part after part. None is skipped.

    Parameters
    ----------
    *geometries : shapely geometry or None
        Polygons whose rings are read, None being skipped.

    Returns
    -------
    list
        Rings as lines, exterior first, part after part.
    """
    import shapely
    from shapely.geometry import LineString

    rings = []
    for geometry in geometries:
        if geometry is None:
            continue
        for part in shapely.get_parts(geometry):
            rings.append(LineString(part.exterior.coords))
            rings.extend(LineString(ring.coords) for ring in part.interiors)
    return rings


# %% locating a point
def cell_type(grid: Grid) -> str:
    """`triangle`, `quadrilateral` or `polygon`, from the node count of the cells.

    Parameters
    ----------
    grid : Grid
        Grid of the mesh. From `Given.grid`.

    Returns
    -------
    str
        "triangle", "quadrilateral" or "polygon".
    """
    counts = np.unique((np.asarray(grid.cells) >= 0).sum(axis=1))
    return CELL_TYPES.get(int(counts[0]), "polygon") if counts.size == 1 else "polygon"


def locate(grid: Grid, points) -> np.ndarray:
    """The cell holding each (x, y) point, -1 outside the grid.

    A point on a shared edge or node belongs to the cell of smallest id on an unstructured
    grid. On a regular grid it belongs to the cell east or south of it, and a point on the
    east or south border to the last column or row.

    Parameters
    ----------
    grid : Grid
        Grid of the mesh.
    points : array_like
        Points (x, y), (points, 2).

    Returns
    -------
    np.ndarray
        Cell of each point, -1 outside the grid.
    """
    pts = np.atleast_2d(np.asarray(points, dtype=float))
    if grid.shape is not None and grid.engine == "regular":
        return _locate_structured(grid, pts)
    import shapely
    from shapely.strtree import STRtree

    polygons = cell_polygons(grid.vertices, grid.cells)
    point_index, cell_index = STRtree(polygons).query(shapely.points(pts), predicate="covered_by")
    out = np.full(len(pts), np.iinfo(np.int64).max, dtype=np.int64)
    np.minimum.at(out, point_index, cell_index)
    out[out == np.iinfo(np.int64).max] = -1
    return out


def _locate_structured(grid: Grid, pts: np.ndarray) -> np.ndarray:
    """Find the cell of each point on a regular grid.

    Parameters
    ----------
    grid : Grid
        Structured grid with its `shape`.
    pts : np.ndarray
        Points (x, y), (points, 2). Set in `grid.locate`.

    Returns
    -------
    np.ndarray
        Cell of each point, -1 outside the grid.
    """
    nrow, ncol = grid.shape
    xmin, ymin = grid.vertices[:, 0].min(), grid.vertices[:, 1].min()
    xmax, ymax = grid.vertices[:, 0].max(), grid.vertices[:, 1].max()
    dx, dy = (xmax - xmin) / ncol, (ymax - ymin) / nrow
    x, y = pts[:, 0], pts[:, 1]
    inside = (x >= xmin) & (x <= xmax) & (y >= ymin) & (y <= ymax)
    with np.errstate(invalid="ignore"):
        col = np.minimum(np.trunc((x - xmin) / dx), ncol - 1)
        row = np.minimum(np.trunc((ymax - y) / dy), nrow - 1)
    out = np.full(len(pts), -1, dtype=np.int64)
    out[inside] = row[inside].astype(np.int64) * ncol + col[inside].astype(np.int64)
    return out
