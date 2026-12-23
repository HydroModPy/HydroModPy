"""The regular engine: a structured grid of square cells, row 0 at the north.

The node arithmetic is the one of a structured finite-difference grid with a zero
rotation. A grid cannot follow a line: a `cell` family (rivers) is rasterized with the
thin-line rule of a raster line tool and ordered along the line, and a `face` family
becomes a staircase, the faces between two labels of the polygons of `domain boundary +
family lines`. A barrier that ends inside the domain splits no polygon, so its staircase
is the faces whose two centres lie across it.
"""

from __future__ import annotations

import numpy as np

from hydromodpy.errors import MeshError
from hydromodpy.grid import BOX_SIDES, Chain, Grid, amend, cell_polygons, geometry
from hydromodpy.mesh.cells import annotate_side_cells, crossed_edges, line_crossing_cell_mask
from hydromodpy.mesh.families import stack_faces
from hydromodpy.mesh.inputs import BARRIERS, LineFamily, MeshPlan
from hydromodpy.mesh.numbers import LineNumbers
from hydromodpy.mesh.options import MeshOptions

PITCH_RTOL = 1.0e-9
"""Relative gap under which a requested size equals the DEM pitch."""

WINDOW_MARGIN_CELLS = 2
"""Cells kept around a line when its crossing mask is computed on a sub-grid."""


SIDE_STATEMENT = (
    "a side head applies to the cells that have a face on the side: their centre is "
    "half a cell inside the domain"
)


def quad_grid(
    nrow: int, ncol: int, dx: float, dy: float, xoff: float, yoff: float
) -> tuple[np.ndarray, np.ndarray]:
    """Nodes (row-major, row 0 north) and cells [NW, NE, SE, SW] of a structured grid.

    Parameters
    ----------
    nrow : int
        Number of rows. From `mesh.regular._plan_layout`.
    ncol : int
        Number of columns. From `mesh.regular._plan_layout`.
    dx : float
        Width of a cell, in m. From `mesh.regular._plan_layout`.
    dy : float
        Height of a cell, in m. From `mesh.regular._plan_layout`.
    xoff : float
        x of the west edge of the grid, in m. From `MeshPlan.grid`.
    yoff : float
        y of the south edge of the grid, in m. From `MeshPlan.grid`.

    Returns
    -------
    vertices : np.ndarray
        Node coordinates, row-major, row 0 at the north.
    cells : np.ndarray
        Node ids of each cell, in the order NW, NE, SE, SW.
    """
    x_edges = np.concatenate(([0.0], np.add.accumulate(np.full(ncol, dx))))
    total_dy = np.add.reduce(np.full(nrow, dy))
    y_edges = np.concatenate(([total_dy], total_dy - np.add.accumulate(np.full(nrow, dy))))
    xg, yg = np.meshgrid(x_edges, y_edges)
    xg += xoff
    yg += yoff
    vertices = np.column_stack(((xoff + (xg - xoff)).ravel(), (yoff + (yg - yoff)).ravel()))
    nx = ncol + 1
    j, i = np.divmod(np.arange(nrow * ncol), ncol)
    n00 = j * nx + i
    n01 = (j + 1) * nx + i
    cells = np.column_stack([n00, n00 + 1, n01 + 1, n01]).astype(np.int64)
    return vertices, cells


def _plan_layout(options: MeshOptions, plan: MeshPlan) -> tuple[int, int, float, float, bool]:
    """Choose the shape and the cell size of the regular grid.

    `mesh.shape` fixes the shape. Without it the grid is the DEM grid when the nominal size equals
    the DEM pixel, and a coarser grid over the DEM bounds otherwise.

    Parameters
    ----------
    options : MeshOptions
        Mesh options, from `[mesh]`.
    plan : MeshPlan
        Plan of the mesh, from `mesh.plan.plan`.

    Returns
    -------
    nrow : int
        Number of rows.
    ncol : int
        Number of columns.
    dx : float
        Width of a cell, in m.
    dy : float
        Height of a cell, in m.
    native : bool
        True when the grid is the DEM grid.

    Raises
    ------
    MeshError
        When the nominal size is finer than the DEM pixel.
    """
    g = plan.grid
    shape = options.shape
    if shape is None:
        h = float(plan.nominal_size)
        if abs(h - g.dx) <= PITCH_RTOL * g.dx and abs(h - g.dy) <= PITCH_RTOL * g.dy:
            shape = (g.nrow, g.ncol)
        else:
            if h < min(g.dx, g.dy) * (1.0 - PITCH_RTOL):
                raise MeshError(
                    f"the regular engine cannot mesh finer than the DEM: cell size {h} m, "
                    f"DEM pitch {g.dx} x {g.dy} m, give a cell size of at least the pitch",
                    code="E303",
                )
            shape = (max(1, round((g.ymax - g.ymin) / h)), max(1, round((g.xmax - g.xmin) / h)))
    nrow, ncol = (int(n) for n in shape)
    native = (nrow, ncol) == (g.nrow, g.ncol)
    if native:
        return nrow, ncol, g.dx, g.dy, True
    return nrow, ncol, (g.xmax - g.xmin) / ncol, (g.ymax - g.ymin) / nrow, False


def regular(options: MeshOptions, plan: MeshPlan) -> Grid:
    """The regular grid of the plan, with its river chains, face families and sides.

    Parameters
    ----------
    options : MeshOptions
        Mesh options, from `[mesh]`.
    plan : MeshPlan
        Plan of the mesh, from `mesh.plan.plan`.

    Returns
    -------
    Grid
        Structured grid with its faces, chains and cell zones.

    Raises
    ------
    MeshError
        When the plan holds an input triangulation.
    """
    if plan.triangulation is not None:
        raise MeshError(
            "the regular engine cannot use an input triangulation, "
            "remove mesh.path or pick another engine",
            code="E303",
        )
    nrow, ncol, dx, dy, native = _plan_layout(options, plan)
    g = plan.grid
    vertices, cells = quad_grid(nrow, ncol, dx, dy, g.xmin, g.ymin)
    centres = vertices[cells].mean(axis=1)
    notes = list(plan.notes)
    if not native:
        notes.append(f"regular resamples the DEM to {nrow} x {ncol} cells of {dy:g} x {dx:g} m")
    grid = Grid(
        vertices=vertices,
        cells=cells,
        centres=centres,
        engine="regular",
        shape=(nrow, ncol),
        crs=g.crs,
        touch=options.touch,
    )

    chains: list[Chain] = []
    for family in plan.lines:
        if family.intent != "cell":
            continue
        for line in family.lines:
            ids = _chain_of_line(grid, line, dy, dx, g.ymin)
            if ids.size:
                chains.append(Chain(family.name, len(chains), ids))

    face_families = [family for family in plan.lines if family.intent == "face"]
    zones = _zone_names(face_families)
    table, labels, rows = _family_rows(grid, plan.domain, face_families, zones, options.lines)
    cell_zone = None
    for family, label, row in zip(face_families, labels, rows, strict=True):
        if row is not None and zones and family.zone_left:
            cell_zone = _label_zones(label, label[row["cell_a"]], label[row["cell_b"]], row)
            break
    return annotate_side_cells(
        amend(
            grid,
            faces=table,
            chains=tuple(chains),
            cell_zone=cell_zone,
            zone_names=zones,
            notes=tuple(notes),
        ),
        SIDE_STATEMENT,
    )


# -- rivers ----------------------------------------------------------------------------------


def _window(grid: Grid, line, dy: float, dx: float, ymin: float) -> tuple[slice, slice]:
    """Rows and columns of the cells within a margin of the line, clipped to the grid.

    Parameters
    ----------
    grid : Grid
        Structured grid before its faces and chains are added. Set in `mesh.regular.regular`.
    line : shapely.geometry.LineString
        Line of a family, in m. Set in `mesh.regular.regular`.
    dy : float
        Height of a cell, in m. From `mesh.regular._plan_layout`.
    dx : float
        Width of a cell, in m. From `mesh.regular._plan_layout`.
    ymin : float
        y of the south edge of the grid, in m. From `MeshPlan.grid`.

    Returns
    -------
    rows : slice
        Slice of the rows.
    cols : slice
        Slice of the columns.
    """
    nrow, ncol = grid.shape
    xoff = grid.vertices[0, 0]
    minx, miny, maxx, maxy = line.bounds
    ytop = ymin + nrow * dy
    c0 = int(np.floor((minx - xoff) / dx)) - WINDOW_MARGIN_CELLS
    c1 = int(np.ceil((maxx - xoff) / dx)) + WINDOW_MARGIN_CELLS
    r0 = int(np.floor((ytop - maxy) / dy)) - WINDOW_MARGIN_CELLS
    r1 = int(np.ceil((ytop - miny) / dy)) + WINDOW_MARGIN_CELLS
    return slice(max(r0, 0), min(r1, nrow)), slice(max(c0, 0), min(c1, ncol))


def _chain_of_line(grid: Grid, line, dy: float, dx: float, ymin: float) -> np.ndarray:
    """Cell ids crossed by one oriented line, ordered by their first crossing along it.

    Parameters
    ----------
    grid : Grid
        Structured grid before its faces and chains are added. Set in `mesh.regular.regular`.
    line : shapely.geometry.LineString
        Oriented line of a family, in m. Set in `mesh.regular.regular`.
    dy : float
        Height of a cell, in m. From `mesh.regular._plan_layout`.
    dx : float
        Width of a cell, in m. From `mesh.regular._plan_layout`.
    ymin : float
        y of the south edge of the grid, in m. From `MeshPlan.grid`.

    Returns
    -------
    np.ndarray
        Cell ids in the order of the line.
    """
    import shapely

    rows, cols = _window(grid, line, dy, dx, ymin)
    if rows.start >= rows.stop or cols.start >= cols.stop:
        return np.empty(0, dtype=np.int64)
    ids = (
        np.arange(rows.start, rows.stop)[:, None] * grid.shape[1]
        + np.arange(cols.start, cols.stop)[None, :]
    ).reshape(-1)
    window = Grid(
        vertices=grid.vertices,
        cells=grid.cells[ids],
        centres=grid.centres[ids],
        engine="regular",
        crs=grid.crs,
        touch=grid.touch,
    )
    polygons = cell_polygons(window.vertices, window.cells)
    crossed = line_crossing_cell_mask(window, [line], geometry_crs=grid.crs, polygons=polygons).mask
    cells = ids[crossed]
    if cells.size == 0:
        return cells.astype(np.int64)
    inside = shapely.intersection(polygons[crossed], line)
    coords, owner = shapely.get_coordinates(inside, return_index=True)
    # An intersection is empty when the cell was marked by the tie tolerance alone, so its
    # first abscissa is then the one of its centre.
    centre_s = shapely.line_locate_point(line, shapely.points(grid.centres[cells]))
    first_s = centre_s.copy()
    if coords.size:
        along = shapely.line_locate_point(line, shapely.points(coords))
        first = np.full(cells.size, np.inf)
        np.minimum.at(first, owner, along)
        found = np.isfinite(first)
        first_s[found] = first[found]
    return cells[np.lexsort((centre_s, first_s))].astype(np.int64)


# -- faces -----------------------------------------------------------------------------------


def _zone_names(families: list[LineFamily]) -> tuple[str, ...]:
    """Zone names in order of first appearance, left then right, family after family.

    Parameters
    ----------
    families : list[LineFamily]
        Face families of the plan. Set in `mesh.regular.regular`.

    Returns
    -------
    tuple[str, ...]
        Zone names.
    """
    names: list[str] = []
    for family in families:
        for name in (*family.zone_left, *family.zone_right):
            if name not in names:
                names.append(name)
    return tuple(names)


def _boundary_rows(grid: Grid) -> list[tuple[str, dict[str, np.ndarray]]]:
    """The `boundary:<side>` rows, read exactly from the grid columns and rows of the nodes.

    Parameters
    ----------
    grid : Grid
        Structured grid before its faces and chains are added. Set in `mesh.regular.regular`.

    Returns
    -------
    list[tuple[str, dict[str, np.ndarray]]]
        For each side, the family name with the columns of its rows.
    """
    nrow, ncol = grid.shape
    geo = geometry(grid)
    nodes = geo.edge_nodes
    column, row = nodes % (ncol + 1), nodes // (ncol + 1)
    outer = geo.edge_cells[:, 1] < 0
    on_side = {
        "west": (column == 0).all(axis=1),
        "east": (column == ncol).all(axis=1),
        "south": (row == nrow).all(axis=1),
        "north": (row == 0).all(axis=1),
    }
    out = []
    for side in BOX_SIDES:
        keep = outer & on_side[side]
        cell = geo.edge_cells[keep, 0]
        out.append(
            (
                f"boundary:{side}",
                {
                    "cell_a": cell,
                    "cell_b": np.full(cell.size, -1),
                    "node_a": nodes[keep, 0],
                    "node_b": nodes[keep, 1],
                },
            )
        )
    return out


def _family_rows(
    grid: Grid,
    domain,
    families: list[LineFamily],
    zones: tuple[str, ...],
    numbers: LineNumbers,
):
    """The face table (sides first, then each family), the labels and the rows per family.

    Parameters
    ----------
    grid : Grid
        Structured grid before its faces and chains are added. Set in `mesh.regular.regular`.
    domain : shapely.geometry.Polygon
        Area to mesh, from `MeshPlan.domain`.
    families : list[LineFamily]
        Face families of the plan. Set in `mesh.regular.regular`.
    zones : tuple[str, ...]
        Zone names, from `mesh.regular._zone_names`.
    numbers : LineNumbers
        Line cleanup numbers, from `[mesh.lines]`.

    Returns
    -------
    tuple
        Face table, cell labels per family and rows per family, None for a family without faces.
    """
    stacked = _boundary_rows(grid)
    empty = np.empty(0, dtype=np.int64)
    no_row = {key: empty for key in ("cell_a", "cell_b", "node_a", "node_b")}
    labels, rows = [], []
    for family in families:
        label, stairs = _staircase_edges(grid, domain, family, numbers.end_snap)
        labels.append(label)
        if stairs.size == 0 or not family.lines:
            stacked.append((family.name, no_row))
            rows.append(None)
            continue
        row = _staircase_rows(grid, family, stairs, zones, numbers.tangent_step)
        stacked.append((family.name, row))
        rows.append(row)
    return stack_faces(stacked), labels, rows


def _staircase_edges(
    grid: Grid, domain, family: LineFamily, end_snap: float
) -> tuple[np.ndarray, np.ndarray]:
    """The polygon label of each cell and the sorted edge ids of the staircase of a family.

    Parameters
    ----------
    grid : Grid
        Structured grid before its faces and chains are added. Set in `mesh.regular.regular`.
    domain : shapely.geometry.Polygon
        Area to mesh, from `MeshPlan.domain`.
    family : LineFamily
        Face family to draw on the grid. Set in `mesh.regular._family_rows`.
    end_snap : float
        Distance within which a line end lies on the domain boundary, as a share of the larger
        extent of the domain, from `[mesh.lines]`.

    Returns
    -------
    labels : np.ndarray
        Polygon label of each cell, -1 for none and everywhere for barriers.
    stairs : np.ndarray
        Sorted ids of the edges of the staircase.
    """
    pair = geometry(grid).edge_cells
    if family.name == BARRIERS:
        labels = np.full(grid.n_cells, -1, dtype=np.int64)
        found = [crossed_edges(grid, line) for line in family.lines]
        return labels, np.unique(np.concatenate(found or [np.empty(0, dtype=np.int64)]))
    labels = _cell_labels(grid.centres, domain, family.lines, end_snap)
    label_a = labels[np.maximum(pair[:, 0], 0)]
    label_b = labels[np.maximum(pair[:, 1], 0)]
    interior = pair[:, 1] >= 0
    stairs = np.flatnonzero(interior & (label_a >= 0) & (label_b >= 0) & (label_a != label_b))
    return labels, stairs


def _noded_boundary(domain, lines, end_snap: float):
    """Insert into the domain boundary the line ends that lie on it.

    A clipped line ends on the boundary only within rounding, and the union would not node it there.

    Parameters
    ----------
    domain : shapely.geometry.Polygon
        Area to mesh. From `MeshPlan.domain`.
    lines : sequence of shapely.geometry.LineString
        Lines of a family. From `LineFamily.lines`.
    end_snap : float
        Distance within which a line end lies on the boundary, as a share of the larger extent of
        the domain. From `LineNumbers.end_snap`.

    Returns
    -------
    shapely geometry
        Boundary of the domain with these ends as vertices.
    """
    import shapely

    minx, miny, maxx, maxy = domain.bounds
    tolerance = end_snap * max(maxx - minx, maxy - miny, 1.0)
    coords = [line.coords[k] for line in lines if not line.is_closed for k in (0, -1)]
    if not coords:
        return domain.boundary
    ends = shapely.points(coords)
    on_boundary = shapely.dwithin(ends, domain.boundary, tolerance)
    if not on_boundary.any():
        return domain.boundary
    return shapely.snap(domain.boundary, shapely.multipoints(ends[on_boundary]), tolerance)


def _cell_labels(centres: np.ndarray, domain, lines, end_snap: float) -> np.ndarray:
    """Index of the polygon of `domain boundary + lines` holding each centre, -1 if none.

    Parameters
    ----------
    centres : np.ndarray
        Cell centres (n_cells, 2), in m. From `Grid.centres`.
    domain : shapely.geometry.Polygon
        Area to mesh. From `MeshPlan.domain`.
    lines : sequence of shapely.geometry.LineString
        Lines of a family. From `LineFamily.lines`.
    end_snap : float
        Distance within which a line end lies on the boundary, as a share of the larger extent of
        the domain. From `LineNumbers.end_snap`.

    Returns
    -------
    np.ndarray
        Index of the polygon holding each centre, -1 if none.
    """
    import shapely
    from shapely.ops import polygonize, unary_union
    from shapely.strtree import STRtree

    pieces = list(polygonize(unary_union([_noded_boundary(domain, lines, end_snap), *lines])))
    labels = np.full(len(centres), -1, dtype=np.int64)
    if not pieces:
        return labels
    point_index, piece_index = STRtree(pieces).query(
        shapely.points(centres), predicate="intersects"
    )
    order = np.lexsort((piece_index, point_index))
    point_index, piece_index = point_index[order], piece_index[order]
    first = np.ones(point_index.size, dtype=bool)
    first[1:] = point_index[1:] != point_index[:-1]
    labels[point_index[first]] = piece_index[first]
    return labels


def _left_turn(tangent: np.ndarray, origin: np.ndarray, point: np.ndarray) -> np.ndarray:
    """Cross product of the tangent with the offset of each point from its foot on the line.

    Parameters
    ----------
    tangent : np.ndarray
        Direction of the line at each foot, (n, 2). Set in `mesh.regular._first_is_left`.
    origin : np.ndarray
        Foot of each point on the line, (n, 2) in m. Set in `mesh.regular._first_is_left`.
    point : np.ndarray
        Points (n, 2), in m. From `Grid.centres`.

    Returns
    -------
    np.ndarray
        Cross product per point, positive on the left of the line.
    """
    offset = point - origin
    return tangent[:, 0] * offset[:, 1] - tangent[:, 1] * offset[:, 0]


def _first_is_left(
    line, midpoints: np.ndarray, first: np.ndarray, second: np.ndarray, tangent_step: float
):
    """Whether the first cell is on the left of the oriented line, per face.

    The direction of the line is taken over a step of `tangent_step` of its length, or of 1 m
    when the line is shorter, so the step stays above the rounding of the coordinates.

    Parameters
    ----------
    line : shapely.geometry.LineString
        Oriented line. From `LineFamily.lines`.
    midpoints : np.ndarray
        Midpoint of each face, (n, 2) in m. From `Geometry.edge_midpoint`.
    first : np.ndarray
        Centre of the first cell of each face, (n, 2) in m. From `Grid.centres`.
    second : np.ndarray
        Centre of the second cell of each face, (n, 2) in m. From `Grid.centres`.
    tangent_step : float
        Step along the line for its direction, as a share of its length, from `[mesh.lines]`.

    Returns
    -------
    numpy.ndarray
        Boolean per face.
    """
    import shapely

    along = shapely.line_locate_point(line, shapely.points(midpoints))
    step = tangent_step * max(line.length, 1.0)
    before = shapely.line_interpolate_point(line, np.maximum(along - step, 0.0))
    after = shapely.line_interpolate_point(line, np.minimum(along + step, line.length))
    foot = shapely.line_interpolate_point(line, along)
    tangent = shapely.get_coordinates(after) - shapely.get_coordinates(before)
    origin = shapely.get_coordinates(foot)
    return _left_turn(tangent, origin, first) > _left_turn(tangent, origin, second)


def _zone_ids(zones: tuple[str, ...], line_of: np.ndarray, names: tuple[str, ...]) -> np.ndarray:
    """Zone index of the nearest line of each face, -1 when the family names no zone.

    Parameters
    ----------
    zones : tuple[str, ...]
        Zone name of each line of the family, empty when it names none. From `LineFamily.zone_left`
        or `LineFamily.zone_right`.
    line_of : np.ndarray
        Index of the nearest line of each face. Set in `mesh.regular._staircase_rows`.
    names : tuple[str, ...]
        Zone names of all families, from `mesh.regular._zone_names`.

    Returns
    -------
    np.ndarray
        Zone index of each face, int32, -1 without zones.
    """
    if not zones:
        return np.full(line_of.size, -1, dtype=np.int32)
    return np.array([names.index(name) for name in zones], dtype=np.int32)[line_of]


def _staircase_rows(
    grid: Grid,
    family: LineFamily,
    stairs: np.ndarray,
    names: tuple[str, ...],
    tangent_step: float,
) -> dict[str, np.ndarray]:
    """Build the face table columns of the staircase edges of one family.

    Each edge goes to its nearest source line, and `cell_a` is the cell on the left of that line.

    Parameters
    ----------
    grid : Grid
        Structured grid before its faces and chains are added. Set in `mesh.regular.regular`.
    family : LineFamily
        Face family of the staircase. Set in `mesh.regular._family_rows`.
    stairs : np.ndarray
        Edge ids of the staircase, from `mesh.regular._staircase_edges`.
    names : tuple[str, ...]
        Zone names of all families, from `mesh.regular._zone_names`.
    tangent_step : float
        Step along a line for its direction, as a share of its length, from `[mesh.lines]`.

    Returns
    -------
    dict[str, np.ndarray]
        Columns of the rows, by name.
    """
    import shapely
    from shapely.strtree import STRtree

    geo = geometry(grid)
    first, second = geo.edge_cells[stairs, 0], geo.edge_cells[stairs, 1]
    midpoints = geo.edge_midpoint[stairs]
    line_of = STRtree(list(family.lines)).nearest(shapely.points(midpoints))
    left = np.zeros(stairs.size, dtype=bool)
    for index in np.unique(line_of):
        sel = line_of == index
        left[sel] = _first_is_left(
            family.lines[index],
            midpoints[sel],
            grid.centres[first[sel]],
            grid.centres[second[sel]],
            tangent_step,
        )
    return {
        "cell_a": np.where(left, first, second),
        "cell_b": np.where(left, second, first),
        "node_a": geo.edge_nodes[stairs, 0],
        "node_b": geo.edge_nodes[stairs, 1],
        "zone_left": _zone_ids(family.zone_left, line_of, names),
        "zone_right": _zone_ids(family.zone_right, line_of, names),
    }


def _label_zones(labels: np.ndarray, label_left, label_right, row) -> np.ndarray:
    """Zone of each cell: the first zone the faces bordering its polygon give it, else -1.

    Parameters
    ----------
    labels : np.ndarray
        Polygon label of each cell, from `mesh.regular._staircase_edges`.
    label_left : numpy.ndarray
        Label of the cell on the left of each face. Set in `mesh.regular.regular`.
    label_right : numpy.ndarray
        Label of the cell on the right of each face. Set in `mesh.regular.regular`.
    row : dict of str to numpy.ndarray
        Face columns of the family, from `mesh.regular._staircase_rows`.

    Returns
    -------
    np.ndarray
        Zone of each cell, int32, -1 if none.
    """
    seen_labels = np.concatenate([label_left, label_right])
    seen_zones = np.concatenate([row["zone_left"], row["zone_right"]])
    named = seen_zones >= 0
    seen_labels, seen_zones = seen_labels[named], seen_zones[named]
    by_label = np.full(int(labels.max()) + 1 if labels.size else 0, -1, dtype=np.int32)
    unique_labels, first = np.unique(seen_labels, return_index=True)
    by_label[unique_labels] = seen_zones[first]
    return np.where(labels >= 0, by_label[np.maximum(labels, 0)], -1).astype(np.int32)


ENGINES = {"regular": regular}
