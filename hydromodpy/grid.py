"""A two-dimensional grid of cells, structured or not: what every mesh engine returns.

A `Grid` holds the nodes, the cells as rows of node indices, the cell centres and areas,
and the faces between cells. A structured grid also keeps its (rows, columns) shape, row
0 at the north. Every array is in metres, in the projected CRS of the site.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

CELL_TYPES = {3: "triangle", 4: "quadrilateral"}
"""Cell type by number of nodes; any other count is a polygon."""


@dataclass(frozen=True)
class Grid:
    """Cells of a mesh. `cells` rows list node indices counter-clockwise or clockwise, -1 padded."""

    vertices: np.ndarray  # (n_nodes, 2) float64, x and y in metres
    cells: np.ndarray  # (n_cells, max_nodes) integer node indices, -1 after the last node
    centres: np.ndarray  # (n_cells, 2) float64
    engine: str  # the mesh engine that built it, "regular", "catchment", ...
    shape: tuple[int, int] | None = None  # (rows, columns) of a structured grid, row 0 north
    crs: str | None = None  # the projected CRS, "EPSG:2154"
    center_kind: str = "cell_center"
    families: dict[str, np.ndarray] = field(default_factory=dict)  # name -> cell indices

    @property
    def n_cells(self) -> int:
        return int(self.cells.shape[0])

    @property
    def area(self) -> np.ndarray:
        """Cell areas in m2, by the shoelace formula."""
        return polygon_areas(self.vertices, self.cells)

    @property
    def face_cells(self) -> np.ndarray:
        """(n_interior_faces, 2): the two cells of each face shared by two cells."""
        cells, _ = faces(self)
        return cells[cells[:, 1] >= 0]

    @property
    def face_length(self) -> np.ndarray:
        """Length of each interior face, in the order of `face_cells`."""
        cells, nodes = faces(self)
        inner = cells[:, 1] >= 0
        a, b = self.vertices[nodes[inner, 0]], self.vertices[nodes[inner, 1]]
        return np.hypot(*(b - a).T)

    @property
    def face_distance(self) -> np.ndarray:
        """Distance between the two centres of each interior face."""
        cells = self.face_cells
        d = self.centres[cells[:, 1]] - self.centres[cells[:, 0]]
        return np.hypot(*d.T)

    def family(self, name: str) -> np.ndarray:
        """Cell indices of a named family (rivers, lakes...), empty when the grid has none."""
        return self.families.get(name, np.zeros(0, dtype=np.int64))


def polygon_areas(vertices: np.ndarray, cells: np.ndarray) -> np.ndarray:
    """Area of each cell polygon (shoelace), whatever its orientation.

    The sum is taken relative to the first corner of each cell, as the v2 does: in
    Lambert-93 the raw cross products reach 1e12 m2 and lose the last digits.
    """
    nodes = np.asarray(cells)
    valid = nodes >= 0
    idx = np.where(valid, nodes, 0)
    origin = vertices[idx[:, 0]]
    x = vertices[idx, 0] - origin[:, None, 0]
    y = vertices[idx, 1] - origin[:, None, 1]
    count = valid.sum(axis=1)
    nxt = (np.arange(nodes.shape[1])[None, :] + 1) % np.maximum(count[:, None], 1)
    rows = np.arange(nodes.shape[0])[:, None]
    x2, y2 = x[rows, nxt], y[rows, nxt]
    cross = np.where(valid, x * y2 - x2 * y, 0.0)
    return 0.5 * np.abs(cross.sum(axis=1))


def faces(grid: Grid) -> tuple[np.ndarray, np.ndarray]:
    """Every face of the grid: (cells (nf, 2), -1 outside; nodes (nf, 2)), in first-seen order."""
    seen: dict[tuple[int, int], int] = {}
    cell_pairs: list[list[int]] = []
    node_pairs: list[tuple[int, int]] = []
    for c, row in enumerate(grid.cells):
        ring = [int(v) for v in row if v >= 0]
        for a, b in zip(ring, ring[1:] + ring[:1], strict=True):
            key = (a, b) if a < b else (b, a)
            f = seen.get(key)
            if f is None:
                seen[key] = len(cell_pairs)
                cell_pairs.append([c, -1])
                node_pairs.append((a, b))
            else:
                cell_pairs[f][1] = c
    return np.asarray(cell_pairs, dtype=np.int64).reshape(-1, 2), np.asarray(
        node_pairs, dtype=np.int64
    ).reshape(-1, 2)


def cell_type(grid: Grid) -> str:
    """`triangle`, `quadrilateral` or `polygon`, from the node count of the cells."""
    counts = np.unique((np.asarray(grid.cells) >= 0).sum(axis=1))
    return CELL_TYPES.get(int(counts[0]), "polygon") if counts.size == 1 else "polygon"


def locate(grid: Grid, points) -> np.ndarray:
    """The cell holding each (x, y) point, -1 outside the grid."""
    pts = np.atleast_2d(np.asarray(points, dtype=float))
    if grid.shape is not None and grid.engine == "regular":
        return _locate_structured(grid, pts)
    from shapely import Polygon, STRtree
    from shapely import points as shapely_points

    polygons = [Polygon(grid.vertices[[v for v in row if v >= 0]]) for row in grid.cells]
    tree = STRtree(polygons)
    hit = tree.query(shapely_points(pts), predicate="intersects")
    out = np.full(len(pts), -1, dtype=np.int64)
    for p, c in zip(hit[0], hit[1], strict=True):
        if out[p] < 0 or c < out[p]:
            out[p] = c
    return out


def _locate_structured(grid: Grid, pts: np.ndarray) -> np.ndarray:
    rows, cols = grid.shape
    x0, y1 = grid.vertices[:, 0].min(), grid.vertices[:, 1].max()
    dx = (grid.vertices[:, 0].max() - x0) / cols
    dy = (y1 - grid.vertices[:, 1].min()) / rows
    c = np.floor((pts[:, 0] - x0) / dx).astype(np.int64)
    r = np.floor((y1 - pts[:, 1]) / dy).astype(np.int64)
    inside = (c >= 0) & (c < cols) & (r >= 0) & (r < rows)
    return np.where(inside, r * cols + c, -1)


def cells_in(grid: Grid, polygon) -> np.ndarray:
    """Indices of the cells whose centre lies inside a shapely polygon."""
    from shapely import contains_xy

    return np.flatnonzero(contains_xy(polygon, grid.centres[:, 0], grid.centres[:, 1]))
