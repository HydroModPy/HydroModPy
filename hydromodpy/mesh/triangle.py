"""The triangle engine: gmsh constrained Delaunay triangles, or a read `.msh`.

A generated triangulation embeds every family line as mesh edges, so the face families
are exact; the `rivers` cell family is the triangles on the left bank of each line, in
order. Centres are the vertex means. `triangulate` is the public stage before the `Grid`
is assembled; the Voronoi dual of a triangulation starts from it. gmsh is imported inside
the generator and keeps one global state per process, so a lock serializes concurrent calls
across threads.
"""

from __future__ import annotations

import tempfile
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from hydromodpy.errors import MeshError
from hydromodpy.grid import Chain, Grid, amend, geometry, polygon_rings, vertex_keys
from hydromodpy.mesh.cells import annotate_side_cells, components_without
from hydromodpy.mesh.families import (
    EdgeLookup,
    FamilyEdges,
    box_side_edges,
    edge_lookup,
    face_table,
    fan,
    oriented_rows,
    without_repeats,
    zone_names,
)
from hydromodpy.mesh.inputs import BARRIERS, LineFamily, MeshPlan, SizeField
from hydromodpy.mesh.linework import kink_pieces, resample_families
from hydromodpy.mesh.numbers import LineNumbers
from hydromodpy.mesh.options import MeshOptions

_GMSH = threading.Lock()
"""Serializes gmsh calls across threads because gmsh holds one global state per process."""

ALGORITHMS: dict[str, int] = {"meshadapt": 1, "delaunay": 5, "frontal": 6}
"""gmsh `Mesh.Algorithm` number of each `[mesh] algorithm` value."""

MESH_SIZE_PER_CELL_SIZE: dict[str, float] = {"meshadapt": 1.58, "delaunay": 1.62, "frontal": 1.52}
"""Length of the triangle sides asked from gmsh per cell size, without `edge_per_cell`.

A cell size is the side of the square of the same mean area and gmsh reads a size as an
edge length: the area l^2 needs the edge s = 1.52 l of an equilateral triangle. Frontal-
Delaunay meets its size; the factors of Delaunay and MeshAdapt are measured, they lay
edges a few per cent shorter than asked.
"""

ORIGIN_STEP_M = 1000.0
"""The local frame origin is the domain centre rounded to this step [m], so the coordinates
handed to gmsh stay small and keep their precision."""


EDGE_ON_LINE_SHARE = 1.0e-8
"""Share of the vertex extent within which a mesh edge lies on a line."""


GMSH_LINE = 1
"""gmsh element type of a two-node line."""

GMSH_TRIANGLE = 2
"""gmsh element type of a three-node triangle."""

SIDE_STATEMENT = (
    "a side head applies to the triangles that have an edge on the side: their centre is "
    "the vertex mean, inside the domain"
)
READ_NOTE = "triangle read the input triangulation; family lines were not embedded"

# Prefixes of the physical group names of a read `.msh`: a group of one family, whose
# zones are the parts after `interface::`.
RIVER_LABEL = "river::"
INTERFACE_LABEL = "interface::"
WATERSHED_LABEL = "watershed::"
BOUNDARY_LABEL = "boundary::"


@dataclass(frozen=True)
class TriangleFamilies:
    """Every family of one triangulation and the zone names its rows index.

    Parameters
    ----------
    families : tuple[FamilyEdges, ...]
        Face rows of each line family.
    zone_names : tuple[str, ...]
        Names that the zone indices of the rows point to.
    cell_families : tuple[str, ...]
        Names of the families meshed as cells, such as the rivers.
    """

    families: tuple[FamilyEdges, ...]
    zone_names: tuple[str, ...]
    cell_families: tuple[str, ...]

    def get(self, name: str) -> FamilyEdges | None:
        """The family named `name`, or None.

        Parameters
        ----------
        name : str
            Name of the family.

        Returns
        -------
        FamilyEdges | None
            Face rows of that family, or None.
        """
        return next((family for family in self.families if family.name == name), None)


@dataclass(frozen=True)
class Triangulated:
    """A triangulation with its families, before any other product of the engine.

    `lines` are the families with the lines the triangulation follows, `grid` has the
    vertices, the triangles and the vertex-mean centres only.

    Parameters
    ----------
    grid : Grid
        Vertices, triangles and vertex-mean centres.
    lines : tuple[LineFamily, ...]
        Families with the lines the triangulation follows.
    lookup : EdgeLookup
        Edge lookup of the triangles, from `mesh.families.edge_lookup`.
    families : TriangleFamilies
        Face rows of the families and their zone names.
    read : bool
        True when the triangulation was read and not generated.
    notes : tuple[str, ...]
        Notes of the plan and of the engine.
    """

    grid: Grid
    lines: tuple[LineFamily, ...]
    lookup: EdgeLookup
    families: TriangleFamilies
    read: bool
    notes: tuple[str, ...]


# -- the engine ---------------------------------------------------------------------------------


def triangle(options: MeshOptions, plan: MeshPlan) -> Grid:
    """The triangles of the plan, with their face families, river chains and side cells.

    Parameters
    ----------
    options : MeshOptions
        Mesh options, from `[mesh]`.
    plan : MeshPlan
        Domain, lines and cell sizes to mesh, from `mesh.plan.plan`.

    Returns
    -------
    Grid
        Triangular grid.
    """
    return assemble(triangulate(options, plan))


def triangulate(options: MeshOptions, plan: MeshPlan) -> Triangulated:
    """Triangulate the plan, or take its input triangulation, and derive its families.

    Parameters
    ----------
    options : MeshOptions
        Mesh options, from `[mesh]`.
    plan : MeshPlan
        Domain, lines and cell sizes to mesh, from `mesh.plan.plan`.

    Returns
    -------
    Triangulated
        Triangulation with its face families.
    """
    triangulation = plan.triangulation
    if triangulation is not None:
        vertices = np.array(triangulation.vertices, dtype=np.float64)
        triangles = np.array(triangulation.triangles, dtype=np.int64)
        lines = plan.lines
    else:
        vertices, triangles, lines, line_edges = _generate(options, plan)
    grid = Grid(
        vertices=vertices,
        cells=triangles,
        centres=vertices[triangles].mean(axis=1),
        engine="triangle",
        crs=plan.grid.crs,
        center_kind="vertex_mean",
        seed=None if triangulation is not None else plan.seed,
        touch=options.touch,
    )
    lookup = edge_lookup(vertices, triangles)
    if triangulation is None:
        families = _families_from_line_edges(plan, lookup, line_edges)
        notes = (_generated_note(), *plan.notes)
    else:
        families, read_notes = _read_families(plan, grid, lookup, options.lines.edge_on_line)
        notes = (*read_notes, *plan.notes)
    sides = box_side_edges(grid, lookup)
    labelled = {family.name for family in families.families}
    return Triangulated(
        grid=grid,
        lines=lines,
        lookup=lookup,
        families=TriangleFamilies(
            families=families.families + tuple(s for s in sides if s.name not in labelled),
            zone_names=families.zone_names,
            cell_families=families.cell_families,
        ),
        read=triangulation is not None,
        notes=notes,
    )


def assemble(triangulated: Triangulated) -> Grid:
    """The grid of a triangulation: families, chains, zones and the side-cell note.

    Parameters
    ----------
    triangulated : Triangulated
        Triangulation and its families, from `mesh.triangle.triangulate`.

    Returns
    -------
    Grid
        Grid with its faces, chains, cell zones and notes.
    """
    grid = triangulated.grid
    families = triangulated.families
    chains = []
    for name in families.cell_families:
        if (family := families.get(name)) is not None:
            chains.extend(_chains_of(family, triangulated.lookup))
    return annotate_side_cells(
        amend(
            grid,
            faces=face_table(families.families),
            chains=tuple(chains),
            cell_zone=cell_zones(grid, families.get("geology"), len(families.zone_names)),
            zone_names=families.zone_names,
            notes=triangulated.notes,
        ),
        SIDE_STATEMENT,
    )


def _generated_note() -> str:
    """Write the note that gives the gmsh version of a generated mesh.

    Returns
    -------
    str
        Note.
    """
    import gmsh

    return (
        f"generated by gmsh {gmsh.__version__}: the mesh is not reproducible to the bit "
        "across gmsh builds, keep the stored mesh to repeat a run"
    )


# -- gmsh ---------------------------------------------------------------------------------------


def edge_per_cell(options: MeshOptions) -> float:
    """Length of the triangle sides asked from gmsh, for one cell size.

    Parameters
    ----------
    options : MeshOptions
        Mesh options, from `[mesh]`.

    Returns
    -------
    float
        Ratio of the triangle side to the cell size.
    """
    asked = options.triangle.edge_per_cell
    return MESH_SIZE_PER_CELL_SIZE[options.algorithm] if asked is None else asked


def embedded_lines(options: MeshOptions, plan: MeshPlan) -> tuple[LineFamily, ...]:
    """Give the family lines a generated triangulation follows, resampled at the gmsh edge length.

    The barrier corners stay vertices. A plan without a size field keeps its lines, since gmsh
    splits each segment at its own mesh size.

    Parameters
    ----------
    options : MeshOptions
        Mesh options, from `[mesh]`.
    plan : MeshPlan
        Domain, lines and cell sizes to mesh, from `mesh.plan.plan`.

    Returns
    -------
    tuple[LineFamily, ...]
        Line families.
    """
    if plan.triangulation is not None or plan.size_field is None or not plan.lines:
        return plan.lines
    scale = edge_per_cell(options)
    field = plan.size_field
    scaled = SizeField(scale * np.asarray(field.values, dtype=float), field.grid)
    corners = [
        piece.coords[0]
        for family in plan.lines
        if family.name == BARRIERS
        for line in family.lines
        for piece in kink_pieces(line, options.lines.corner_angle)[1:]
    ]
    return resample_families(
        plan.lines,
        domain=plan.domain,
        size_field=scaled,
        fixed_points=np.asarray(corners, dtype=float).reshape(-1, 2) if corners else None,
        numbers=options.lines,
    ).families


@dataclass
class LineGraph:
    """A noded planar straight-line graph: merged vertices and polylines of vertex ids.

    Parameters
    ----------
    vertices : list[tuple[float, float]]
        Coordinates of the merged vertices in the local frame, in m.
    rings : list[list[int]]
        Vertex ids of each ring of the domain, closed.
    lines : dict[tuple[str, int], list[int]]
        Vertex ids of each line, keyed by (family name, line index).
    """

    vertices: list[tuple[float, float]]
    rings: list[list[int]]
    lines: dict[tuple[str, int], list[int]]


def _origin(domain) -> np.ndarray:
    """Compute the origin of the local frame, the domain centre rounded to `ORIGIN_STEP_M`.

    Parameters
    ----------
    domain : shapely Polygon
        Domain to mesh, from `MeshPlan.domain`.

    Returns
    -------
    np.ndarray
        Origin (x, y) in m.
    """
    xmin, ymin, xmax, ymax = domain.bounds
    centre = np.array([0.5 * (xmin + xmax), 0.5 * (ymin + ymax)])
    return np.round(centre / ORIGIN_STEP_M) * ORIGIN_STEP_M


def _node(
    domain, lines: tuple[LineFamily, ...], origin: np.ndarray, on_line: float, merge: float
) -> LineGraph:
    """Split every ring and line at every crossing, then merge the vertices on a grid.

    A vertex within `on_line` m of a line splits it. `merge` is the step of the grid in m.

    Parameters
    ----------
    domain : shapely Polygon
        Domain to mesh, from `MeshPlan.domain`.
    lines : tuple[LineFamily, ...]
        Line families to embed, from `mesh.triangle.embedded_lines`.
    origin : np.ndarray
        Origin (x, y) of the local frame in m, from `mesh.triangle._origin`.
    on_line : float
        Distance in m within which a vertex splits a line, from `[mesh.triangle]` node_on_line.
    merge : float
        Step in m of the grid on which vertices are merged, from `[mesh.touch]` vertex_merge.

    Returns
    -------
    LineGraph
        Noded graph in the local frame.

    Raises
    ------
    MeshError
        When a line leaves the domain or keeps fewer than two vertices.
    """
    import shapely
    from shapely.geometry.polygon import orient
    from shapely.strtree import STRtree

    domain = orient(shapely.transform(domain, lambda xy: xy - origin), 1.0)
    rings = polygon_rings(domain)
    noded_lines: dict[tuple[str, int], object] = {}
    cover = domain.buffer(on_line)
    for family in lines:
        for index, line in enumerate(family.lines):
            shifted = shapely.transform(line, lambda xy: xy - origin)
            if not cover.covers(shifted):
                raise MeshError(
                    f"line {index} of family {family.name!r} leaves the mesh domain, "
                    "clip the line to the domain",
                    code="E303",
                )
            noded_lines[(family.name, index)] = shifted
    sources = [*rings, *noded_lines.values()]
    noded = shapely.node(shapely.multilinestrings(sources))
    points = shapely.points(np.unique(shapely.get_coordinates(noded), axis=0))
    tree = STRtree(points)

    keys: dict[int, int] = {}
    vertices: list[tuple[float, float]] = []

    def vertex_ids(source, *, closed: bool) -> list[int]:
        """List the ids of the vertices along a ring or a line, in order.

        Parameters
        ----------
        source : shapely LineString
            Ring or line in the local frame. Set in `mesh.triangle._node`.
        closed : bool
            Whether to end the list on its first id.

        Returns
        -------
        list[int]
            Vertex ids.
        """
        hits = tree.query(source, predicate="dwithin", distance=on_line)
        along = shapely.line_locate_point(source, points[hits])
        coords = shapely.get_coordinates(points[hits])[np.argsort(along, kind="stable")]
        ids: list[int] = []
        for (x, y), key in zip(coords, vertex_keys(coords, merge).tolist(), strict=True):
            if key not in keys:
                keys[key] = len(vertices)
                vertices.append((float(x), float(y)))
            if not ids or ids[-1] != keys[key]:
                ids.append(keys[key])
        if closed:
            ids = ids[:-1] if len(ids) > 1 and ids[-1] == ids[0] else ids
            ids.append(ids[0])
        return ids

    ring_ids = [vertex_ids(ring, closed=True) for ring in rings]
    line_ids = {key: vertex_ids(line, closed=line.is_closed) for key, line in noded_lines.items()}
    for key, ids in line_ids.items():
        if len(ids) < 2:
            raise MeshError(
                f"line {key[1]} of family {key[0]!r} is shorter than {1000.0 * merge:g} mm, "
                "remove the line or lengthen it",
                code="E303",
            )
    return LineGraph(vertices=vertices, rings=ring_ids, lines=line_ids)


def _write_size_field(
    gmsh,
    size_field: SizeField,
    scale: float,
    origin: np.ndarray,
    scratch: Path,
    field_nodes: int,
):
    """Hand the scaled size field to gmsh as its background field.

    It is a `Structured` field on the pixel centres. A field above `field_nodes` nodes is coarsened
    by an integer factor, keeping the minimum of each block.

    Parameters
    ----------
    gmsh : module
        Initialised gmsh module.
    size_field : SizeField
        Target cell sizes on the DEM grid, from `MeshPlan.size_field`.
    scale : float
        Factor from cell size to triangle side, from `mesh.triangle.edge_per_cell`.
    origin : np.ndarray
        Origin (x, y) of the local frame in m, from `mesh.triangle._origin`.
    scratch : Path
        Temporary folder for the field file. Set in `mesh.triangle._generate`.
    field_nodes : int
        Largest number of nodes of the field, from `[mesh.triangle]` field_nodes.
    """
    grid = size_field.grid
    values = scale * np.asarray(size_field.values, dtype=float)
    factor = max(1, int(np.ceil(np.sqrt(values.size / field_nodes))))
    if factor > 1:
        nrow = -(-values.shape[0] // factor)
        ncol = -(-values.shape[1] // factor)
        padded = np.full((nrow * factor, ncol * factor), np.inf)
        padded[: values.shape[0], : values.shape[1]] = values
        values = padded.reshape(nrow, factor, ncol, factor).min(axis=(1, 3))
    dx = grid.dx * factor
    dy = grid.dy * factor
    nrow, ncol = values.shape
    x0 = float(grid.xmin + 0.5 * dx - origin[0])
    y0 = float(grid.ymax - (nrow - 0.5) * dy - origin[1])
    path = scratch / "size_field.txt"
    with path.open("w", encoding="utf-8") as handle:
        handle.write(f"{x0!r} {y0!r} 0\n{dx!r} {dy!r} 1\n{ncol} {nrow} 1\n")
        # gmsh reads x outermost, then y from south to north.
        np.savetxt(handle, values[::-1, :].T, fmt="%.17g")
    field_api = gmsh.model.mesh.field
    tag = field_api.add("Structured")
    field_api.setString(tag, "FileName", str(path))
    field_api.setNumber(tag, "TextFormat", 1)
    field_api.setAsBackgroundMesh(tag)


def _mesh_with_gmsh(
    gmsh,
    options: MeshOptions,
    plan: MeshPlan,
    graph: LineGraph,
    origin: np.ndarray,
    scratch: Path,
):
    """Triangulate a noded graph with gmsh.

    Parameters
    ----------
    gmsh : module
        Initialised gmsh module.
    options : MeshOptions
        Mesh options, from `[mesh]`.
    plan : MeshPlan
        Domain, lines and cell sizes to mesh, from `mesh.plan.plan`.
    graph : LineGraph
        Noded domain and lines, from `mesh.triangle._node`.
    origin : np.ndarray
        Origin (x, y) of the local frame in m, from `mesh.triangle._origin`.
    scratch : Path
        Temporary folder for the size field file. Set in `mesh.triangle._generate`.

    Returns
    -------
    tuple
        Vertices (n, 2) in the project CRS, triangles (m, 3), and the mesh edges of each line keyed
        by (family name, line index).

    Raises
    ------
    MeshError
        When gmsh returns no triangle or a line edge has a vertex outside the triangulation.
    """
    gmsh.option.setNumber("General.Terminal", 0)
    # One thread: gmsh meshes differ from run to run when multi-threaded.
    gmsh.option.setNumber("General.NumThreads", 1)
    gmsh.option.setNumber("Mesh.Algorithm", ALGORITHMS[options.algorithm])
    gmsh.option.setNumber("Mesh.MeshSizeFromPoints", 0)
    gmsh.option.setNumber("Mesh.MeshSizeExtendFromBoundary", 0)
    gmsh.option.setNumber("Mesh.MeshSizeFromCurvature", 0)
    gmsh.option.setNumber("Mesh.RandomSeed", plan.seed)
    gmsh.model.add("hydromodpy_cdt")
    geo = gmsh.model.geo
    for index, (x, y) in enumerate(graph.vertices):
        geo.addPoint(x, y, 0.0, tag=index + 1)

    curves: dict[tuple[int, int], int] = {}

    def curve(a: int, b: int) -> int:
        """Signed tag of the curve from vertex `a` to vertex `b`, created once.

        Parameters
        ----------
        a : int
            Index of the start vertex. Set in `mesh.triangle._mesh_with_gmsh`.
        b : int
            Index of the end vertex. Set in `mesh.triangle._mesh_with_gmsh`.

        Returns
        -------
        int
            Signed gmsh tag, negative when the curve runs from `b` to `a`.
        """
        if (a, b) in curves:
            return curves[(a, b)]
        if (b, a) in curves:
            return -curves[(b, a)]
        curves[(a, b)] = geo.addLine(a + 1, b + 1)
        return curves[(a, b)]

    loops = [
        geo.addCurveLoop([curve(a, b) for a, b in zip(ring[:-1], ring[1:], strict=True)])
        for ring in graph.rings
    ]
    on_boundary = set(curves.values())
    line_curves = {
        key: [curve(a, b) for a, b in zip(ids[:-1], ids[1:], strict=True)]
        for key, ids in graph.lines.items()
    }
    surface = geo.addPlaneSurface(loops)
    geo.synchronize()
    embedded = sorted({abs(tag) for tags in line_curves.values() for tag in tags} - on_boundary)
    if embedded:
        gmsh.model.mesh.embed(1, embedded, 2, surface)
    scale = edge_per_cell(options)
    if plan.size_field is not None:
        _write_size_field(
            gmsh, plan.size_field, scale, origin, scratch, options.triangle.field_nodes
        )
    else:
        gmsh.option.setNumber("Mesh.MeshSizeMin", scale * plan.nominal_size)
        gmsh.option.setNumber("Mesh.MeshSizeMax", scale * plan.nominal_size)
    gmsh.model.mesh.generate(2)

    node_tags, coords, _ = gmsh.model.mesh.getNodes()
    order = np.argsort(node_tags)
    node_tags = np.asarray(node_tags, dtype=np.int64)[order]
    xy = np.asarray(coords, dtype=float).reshape(-1, 3)[order, :2]
    _, triangle_nodes = gmsh.model.mesh.getElementsByType(GMSH_TRIANGLE, surface)
    triangles = np.searchsorted(node_tags, np.asarray(triangle_nodes, dtype=np.int64)).reshape(
        -1, 3
    )
    if triangles.size == 0:
        raise MeshError(
            "gmsh returned no triangle for the mesh plan, check the domain", code="E301"
        )
    used, triangles = np.unique(triangles, return_inverse=True)
    triangles = triangles.reshape(-1, 3).astype(np.int64)
    index_of_tag = np.full(int(node_tags.max()) + 1, -1, dtype=np.int64)
    index_of_tag[node_tags[used]] = np.arange(used.size)

    line_edges: dict[tuple[str, int], np.ndarray] = {}
    vertices = np.asarray(graph.vertices, dtype=float)
    for key, tags in line_curves.items():
        ids = graph.lines[key]
        parts = []
        for a, b, signed in zip(ids[:-1], ids[1:], tags, strict=True):
            types, _, nodes = gmsh.model.mesh.getElements(1, abs(signed))
            pairs = np.asarray(nodes[list(types).index(GMSH_LINE)], dtype=np.int64)
            pairs = index_of_tag[pairs.reshape(-1, 2)]
            parts.append(_ordered_along(pairs, xy[used], vertices[b] - vertices[a]))
        line_edges[key] = np.concatenate(parts)
    if any(np.any(edges < 0) for edges in line_edges.values()):
        raise MeshError("a family line edge has a vertex outside the triangulation", code="E301")
    return xy[used] + origin, triangles, line_edges


def _ordered_along(pairs: np.ndarray, xy: np.ndarray, direction: np.ndarray) -> np.ndarray:
    """Orient and order the mesh edges of one straight segment along `direction`.

    Parameters
    ----------
    pairs : np.ndarray
        Vertex indices of the mesh edges of the segment, (k, 2). Set in
        `mesh.triangle._mesh_with_gmsh`.
    xy : np.ndarray
        Vertex coordinates, (n, 2). Set in `mesh.triangle._mesh_with_gmsh`.
    direction : np.ndarray
        Vector (x, y) of the segment. Set in `mesh.triangle._mesh_with_gmsh`.

    Returns
    -------
    np.ndarray
        Oriented edges in order, (k, 2).
    """
    flip = ((xy[pairs[:, 1]] - xy[pairs[:, 0]]) @ direction) < 0.0
    pairs = np.where(flip[:, None], pairs[:, ::-1], pairs)
    along = xy[pairs].mean(axis=1) @ direction
    return pairs[np.argsort(along, kind="stable")]


def _generate(options: MeshOptions, plan: MeshPlan):
    """Triangulate the plan domain with every family line embedded as mesh edges.

    Parameters
    ----------
    options : MeshOptions
        Mesh options, from `[mesh]`.
    plan : MeshPlan
        Domain, lines and cell sizes to mesh, from `mesh.plan.plan`.

    Returns
    -------
    tuple
        Vertices, triangles, embedded line families, and the mesh edges of each line.

    Raises
    ------
    MeshError
        When gmsh is not installed.
    """
    try:
        import gmsh
    except ModuleNotFoundError as exc:
        raise MeshError(
            "the triangle engine needs gmsh to generate a mesh: install the 'mesh' extra "
            "(pip install 'hydromodpy[mesh]'), or give mesh.path",
            code="E300",
        ) from exc
    lines = embedded_lines(options, plan)
    origin = _origin(plan.domain)
    graph = _node(
        plan.domain, lines, origin, options.triangle.node_on_line, options.touch.vertex_merge
    )
    with _GMSH:
        gmsh.initialize(interruptible=False)
        try:
            with tempfile.TemporaryDirectory(prefix="hmp_cdt_") as scratch:
                vertices, triangles, line_edges = _mesh_with_gmsh(
                    gmsh, options, plan, graph, origin, Path(scratch)
                )
        finally:
            gmsh.finalize()
    return vertices, triangles, lines, line_edges


# -- families of a generated triangulation ------------------------------------------------------


def _zone_indices(family: LineFamily, names: tuple[str, ...]) -> tuple[np.ndarray, np.ndarray]:
    """Zone index of each line of a family on its left and right, -1 without zones.

    Parameters
    ----------
    family : LineFamily
        Line family. Set in `mesh.triangle._families_from_line_edges` or
        `mesh.triangle.families_from_matching`.
    names : tuple[str, ...]
        Zone names the indices point to. From `mesh.families.zone_names`.

    Returns
    -------
    left : np.ndarray
        Zone index on the left of each line.
    right : np.ndarray
        Zone index on the right of each line.
    """
    if not family.zone_left:
        unknown = np.full(len(family.lines), -1, dtype=np.int32)
        return unknown, unknown
    index = {name: position for position, name in enumerate(names)}
    return (
        np.asarray([index[zone] for zone in family.zone_left], dtype=np.int32),
        np.asarray([index[zone] for zone in family.zone_right], dtype=np.int32),
    )


def _families_from_line_edges(
    plan: MeshPlan, lookup: EdgeLookup, line_edges: Mapping[tuple[str, int], np.ndarray]
) -> TriangleFamilies:
    """Families of a generated triangulation, from the mesh edges of each line.

    Parameters
    ----------
    plan : MeshPlan
        Plan of the mesh, from `mesh.plan.plan`.
    lookup : EdgeLookup
        Edge lookup of the triangles, from `mesh.families.edge_lookup`.
    line_edges : Mapping[tuple[str, int], np.ndarray]
        Mesh edges (k, 2) of each line, keyed by (family name, line index), from
        `mesh.triangle._generate`.

    Returns
    -------
    TriangleFamilies
        Face rows of the families.
    """
    names = zone_names(plan.lines)
    families = []
    for family in plan.lines:
        left, right = _zone_indices(family, names)
        edges = [np.asarray(line_edges[(family.name, i)]) for i in range(len(family.lines))]
        line = np.repeat(np.arange(len(edges)), [len(part) for part in edges])
        families.append(
            oriented_rows(family.name, lookup, np.concatenate(edges), line, left[line], right[line])
        )
    return TriangleFamilies(
        families=tuple(families),
        zone_names=names,
        cell_families=tuple(f.name for f in plan.lines if f.intent == "cell"),
    )


# -- families of a read triangulation -----------------------------------------------------------


def _read_families(
    plan: MeshPlan, grid: Grid, lookup: EdgeLookup, edge_on_line: float
) -> tuple[TriangleFamilies, tuple[str, ...]]:
    """Families of a read triangulation: physical line groups first, else the plan lines.

    Parameters
    ----------
    plan : MeshPlan
        Plan holding the read triangulation, from `mesh.plan.plan`.
    grid : Grid
        Grid of the triangles. Set in `mesh.triangle.triangulate`.
    lookup : EdgeLookup
        Edge lookup of the triangles, from `mesh.families.edge_lookup`.
    edge_on_line : float
        Distance in m within which an edge lies on a line, from `[mesh.lines]`.

    Returns
    -------
    families : TriangleFamilies
        Face rows of the families.
    notes : tuple[str, ...]
        Notes of the reading.
    """
    labelled, label_zones, notes = families_from_labels(
        plan.triangulation.edge_labels, lookup, grid
    )
    from_labels = frozenset(family.name for family in labelled)
    matched = families_from_matching(
        plan, grid, lookup, skip=from_labels, edge_on_line=edge_on_line
    )
    cell_families = {family.name for family in plan.lines if family.intent == "cell"}
    if "rivers" in from_labels:
        cell_families.add("rivers")
    families = TriangleFamilies(
        families=labelled + matched,
        zone_names=label_zones if "geology" in from_labels else zone_names(plan.lines),
        cell_families=tuple(sorted(cell_families)),
    )
    return families, (READ_NOTE, *notes)


def _matching_tolerance(vertices: np.ndarray, edge_on_line: float) -> float:
    """Distance [m] within which an edge lies on a line, over the noise of the coordinates.

    Parameters
    ----------
    vertices : np.ndarray
        Vertex coordinates of the mesh in m, (n, 2). From `Grid.vertices`.
    edge_on_line : float
        Smallest tolerance in m, from `[mesh.lines]`.

    Returns
    -------
    float
        Tolerance in m.
    """
    extent = float(np.ptp(vertices, axis=0).max())
    return max(EDGE_ON_LINE_SHARE * extent, edge_on_line)


def _matched_family(
    family: LineFamily,
    grid: Grid,
    lookup: EdgeLookup,
    names: tuple[str, ...],
    edge_on_line: float,
) -> FamilyEdges:
    """Rows of the mesh edges whose ends and middle lie on a line of `family`.

    Parameters
    ----------
    family : LineFamily
        Line family to find in the mesh. Set in `mesh.triangle.families_from_matching`.
    grid : Grid
        Grid of the triangles. Set in `mesh.triangle.triangulate` or
        `mesh.voronoi.read_triangulation`.
    lookup : EdgeLookup
        Edge lookup of the triangles, from `mesh.families.edge_lookup`.
    names : tuple[str, ...]
        Zone names the indices point to, from `mesh.families.zone_names`.
    edge_on_line : float
        Distance in m within which an edge lies on a line, from `[mesh.lines]`.

    Returns
    -------
    FamilyEdges
        Face rows ordered along each line.
    """
    import shapely
    from shapely.strtree import STRtree

    geo = geometry(grid)
    vertices = grid.vertices
    tolerance = _matching_tolerance(vertices, edge_on_line)
    lines = np.asarray(family.lines, dtype=object)
    tree = STRtree(lines)
    start = shapely.points(vertices[geo.edge_nodes[:, 0]])
    stop = shapely.points(vertices[geo.edge_nodes[:, 1]])
    middle = shapely.points(geo.edge_midpoint)
    on_line = np.ones(len(geo.edge_nodes), dtype=bool)
    for points in (start, middle, stop):
        near = np.zeros(on_line.size, dtype=bool)
        near[tree.query(points, predicate="dwithin", distance=tolerance)[0]] = True
        on_line &= near
    edges = np.flatnonzero(on_line)
    nearest = tree.query_nearest(middle[edges])
    _, first = np.unique(nearest[0], return_index=True)
    line = nearest[1][first].astype(np.int64)
    s_start = shapely.line_locate_point(lines[line], start[edges])
    s_stop = shapely.line_locate_point(lines[line], stop[edges])
    pairs = geo.edge_nodes[edges]
    pairs = np.where((s_stop < s_start)[:, None], pairs[:, ::-1], pairs)
    order = np.lexsort((0.5 * (s_start + s_stop), line))
    left, right = _zone_indices(family, names)
    line = line[order]
    return oriented_rows(family.name, lookup, pairs[order], line, left[line], right[line])


def families_from_matching(
    plan: MeshPlan,
    grid: Grid,
    lookup: EdgeLookup,
    *,
    skip: frozenset[str] = frozenset(),
    edge_on_line: float = LineNumbers().edge_on_line,
) -> tuple[FamilyEdges, ...]:
    """Families of a read triangulation, by matching its edges to the plan lines.

    Parameters
    ----------
    plan : MeshPlan
        Plan of the mesh, from `mesh.plan.plan`.
    grid : Grid
        Grid of the triangles. Set in `mesh.triangle.triangulate` or
        `mesh.voronoi.read_triangulation`.
    lookup : EdgeLookup
        Edge lookup of the triangles, from `mesh.families.edge_lookup`.
    skip : frozenset[str], optional
        Names of the families left out. Set in `mesh.triangle._read_families` or
        `mesh.voronoi.read_triangulation`.
    edge_on_line : float, optional
        Distance in m within which an edge lies on a line, from `[mesh.lines]`.

    Returns
    -------
    tuple[FamilyEdges, ...]
        Face rows of each family matched.
    """
    names = zone_names(plan.lines)
    return tuple(
        _matched_family(family, grid, lookup, names, edge_on_line)
        for family in plan.lines
        if family.name not in skip
    )


def _walks(edges: np.ndarray) -> list[np.ndarray]:
    """Split undirected edges into polylines through the vertices of degree two.

    Parameters
    ----------
    edges : np.ndarray
        Undirected edges as vertex indices, (k, 2). Set in `mesh.triangle.families_from_labels`.

    Returns
    -------
    list[np.ndarray]
        Directed edges (m, 2) of each polyline.
    """
    if edges.size == 0:
        return []
    incident: dict[int, list[int]] = {}
    for index, (a, b) in enumerate(edges.tolist()):
        incident.setdefault(a, []).append(index)
        incident.setdefault(b, []).append(index)
    used = np.zeros(len(edges), dtype=bool)
    ends = sorted(node for node, items in incident.items() if len(items) != 2)
    starts = ends + sorted(incident)
    walks: list[np.ndarray] = []
    for start in starts:
        for first in incident[start]:
            if used[first]:
                continue
            node, edge, walk = start, first, []
            while not used[edge]:
                used[edge] = True
                a, b = edges[edge]
                nxt = b if a == node else a
                walk.append((node, nxt))
                node = nxt
                if len(incident[node]) != 2:
                    break
                edge = next(item for item in incident[node] if item != edge)
            walks.append(np.asarray(walk, dtype=np.int64))
    return walks


def _label_family(label: str) -> str:
    """Give the family name of a physical group.

    Parameters
    ----------
    label : str
        Name of the physical group of the `.msh` file. Set in `mesh.triangle.families_from_labels`.

    Returns
    -------
    str
        Family name.
    """
    if label.startswith(RIVER_LABEL):
        return "rivers"
    if label.startswith(INTERFACE_LABEL):
        return "geology"
    if label.startswith(WATERSHED_LABEL):
        return "watershed_boundary"
    return f"boundary:{label.removeprefix(BOUNDARY_LABEL)}"


def families_from_labels(
    edge_labels: Mapping[str, np.ndarray], lookup: EdgeLookup, grid: Grid
) -> tuple[tuple[FamilyEdges, ...], tuple[str, ...], tuple[str, ...]]:
    """Build the families of a read triangulation from its physical line groups.

    `river::*` gives `rivers`, `interface::<a>::<b>` gives `geology` with both zones, `watershed::*`
    gives `watershed_boundary`, any other group `boundary:<name>`.

    Parameters
    ----------
    edge_labels : Mapping[str, np.ndarray]
        Edges (k, 2) of each physical group, from `Triangulation.edge_labels`.
    lookup : EdgeLookup
        Edge lookup of the triangles, from `mesh.families.edge_lookup`.
    grid : Grid
        Grid of the triangles. Set in `mesh.triangle.triangulate` or
        `mesh.voronoi.read_triangulation`.

    Returns
    -------
    families : tuple[FamilyEdges, ...]
        Face rows of each family.
    names : tuple[str, ...]
        Zone names read from the interface groups.
    notes : tuple[str, ...]
        Notes on the edges left out.
    """
    grouped: dict[str, list[tuple[str, np.ndarray]]] = {}
    for label, edges in edge_labels.items():
        if len(edges):
            grouped.setdefault(_label_family(label), []).append((label, np.asarray(edges)))
    names = tuple(
        sorted(
            {
                zone
                for label in edge_labels
                if label.startswith(INTERFACE_LABEL)
                for zone in label.removeprefix(INTERFACE_LABEL).split("::")
            }
        )
    )
    notes: list[str] = []
    families: list[FamilyEdges] = []
    for name in sorted(grouped):
        parts = grouped[name]
        if name == "geology":
            families.append(_labelled_geology(parts, lookup, grid, names))
            continue
        walks = _walks(np.concatenate([edges for _, edges in parts]))
        edges = np.concatenate(walks)
        line = np.repeat(np.arange(len(walks)), [len(walk) for walk in walks])
        unknown = np.full(len(edges), -1, dtype=np.int32)
        rows = oriented_rows(name, lookup, edges, line, unknown, unknown)
        if name.startswith("boundary:"):
            outer = rows.cell_b < 0
            if not np.all(outer):
                notes.append(
                    f"{int((~outer).sum())} interior edges of the .msh group of {name} are not "
                    "a boundary face and are left out"
                )
            rows = _subset(rows, outer)
        families.append(rows)
    return tuple(families), names, tuple(notes)


def _subset(rows: FamilyEdges, keep: np.ndarray) -> FamilyEdges:
    """Keep the rows of a family that a mask selects.

    Parameters
    ----------
    rows : FamilyEdges
        Face rows of a family. Set in `mesh.triangle.families_from_labels`.
    keep : np.ndarray
        Boolean mask over the rows. Set in `mesh.triangle.families_from_labels`.

    Returns
    -------
    FamilyEdges
        Selected rows.
    """
    return FamilyEdges(
        name=rows.name,
        node_a=rows.node_a[keep],
        node_b=rows.node_b[keep],
        cell_a=rows.cell_a[keep],
        cell_b=rows.cell_b[keep],
        zone_left=rows.zone_left[keep],
        zone_right=rows.zone_right[keep],
        line=rows.line[keep],
        forward=rows.forward[keep],
    )


def _labelled_geology(
    parts: list[tuple[str, np.ndarray]], lookup: EdgeLookup, grid: Grid, names: tuple[str, ...]
) -> FamilyEdges:
    """Build the geology rows of the `interface::a::b` groups, with each zone on the side it fills.

    The component whose pairs share one zone takes it, and the zone propagates across each interface
    to the other side.

    Parameters
    ----------
    parts : list[tuple[str, np.ndarray]]
        Label and edges (k, 2) of each interface group. Set in `mesh.triangle.families_from_labels`.
    lookup : EdgeLookup
        Edge lookup of the triangles, from `mesh.families.edge_lookup`.
    grid : Grid
        Grid of the triangles. Set in `mesh.triangle.triangulate` or
        `mesh.voronoi.read_triangulation`.
    names : tuple[str, ...]
        Zone names the indices point to. Set in `mesh.triangle.families_from_labels`.

    Returns
    -------
    FamilyEdges
        Geology face rows, -1 where a zone stays unknown.
    """
    index = {name: position for position, name in enumerate(names)}
    pairs = [
        tuple(index[zone] for zone in label.removeprefix(INTERFACE_LABEL).split("::"))
        for label, _ in parts
    ]
    edges = np.concatenate([edges for _, edges in parts])
    group = np.repeat(np.arange(len(parts)), [len(edges) for _, edges in parts])
    unknown = np.full(len(edges), -1, dtype=np.int32)
    rows = oriented_rows("geology", lookup, edges, group, unknown, unknown)
    component = components_without(geometry(grid), rows.cell_a, rows.cell_b)
    side_a = component[rows.cell_a]
    side_b = np.where(rows.cell_b >= 0, component[np.maximum(rows.cell_b, 0)], -1)

    candidates: dict[int, set[int]] = {}
    for row in range(len(edges)):
        pair = set(pairs[group[row]])
        for comp in (int(side_a[row]), int(side_b[row])):
            if comp >= 0:
                candidates[comp] = candidates.get(comp, pair) & pair
    zone_of = {comp: next(iter(zones)) for comp, zones in candidates.items() if len(zones) == 1}
    changed = True
    while changed:
        changed = False
        for row in range(len(edges)):
            a, b = int(side_a[row]), int(side_b[row])
            pair = pairs[group[row]]
            if b < 0 or len(pair) != 2:
                continue
            for known, other in ((a, b), (b, a)):
                if known in zone_of and other not in zone_of and zone_of[known] in pair:
                    zone_of[other] = pair[1] if zone_of[known] == pair[0] else pair[0]
                    changed = True
    zone_left = np.asarray([zone_of.get(c, -1) for c in side_a.tolist()], dtype=np.int32)
    zone_right = np.asarray(
        [zone_of.get(c, -1) if c >= 0 else -1 for c in side_b.tolist()], dtype=np.int32
    )
    return FamilyEdges(
        name=rows.name,
        node_a=rows.node_a,
        node_b=rows.node_b,
        cell_a=rows.cell_a,
        cell_b=rows.cell_b,
        zone_left=zone_left,
        zone_right=zone_right,
        line=rows.line,
        forward=rows.forward,
    )


# -- chains and zones ---------------------------------------------------------------------------


def _chains_of(family: FamilyEdges, lookup: EdgeLookup) -> tuple[Chain, ...]:
    """Build one chain of triangles per line, on its left bank, in order and stepping by faces.

    The chain ids count from 0 in each family.

    Parameters
    ----------
    family : FamilyEdges
        Face rows of a cell family. Set in `mesh.triangle.assemble`.
    lookup : EdgeLookup
        Edge lookup of the triangles, from `mesh.families.edge_lookup`.

    Returns
    -------
    tuple[Chain, ...]
        Chains.
    """
    chains = []
    for line in np.unique(family.line[family.line >= 0]).tolist():
        rows = np.flatnonzero(family.line == line)
        cells = [int(family.cell_a[rows[0]])]
        for before, after in zip(rows[:-1].tolist(), rows[1:].tolist(), strict=True):
            pivot = int(family.node_b[before])
            if family.forward[before] and family.forward[after] and pivot == family.node_a[after]:
                cells.extend(fan(lookup, cells[-1], pivot, int(family.node_b[after])))
            cells.append(int(family.cell_a[after]))
        chains.append(Chain(family.name, len(chains), without_repeats(np.asarray(cells))))
    return tuple(chains)


def cell_zones(grid: Grid, geology: FamilyEdges | None, n_zones: int) -> np.ndarray | None:
    """Zone of each cell: the zone its component of cells between contacts borders most.

    Parameters
    ----------
    grid : Grid
        Grid of the triangles. From `Triangulated.grid`.
    geology : FamilyEdges | None
        Geology face rows, None without contacts. Set in `mesh.triangle.assemble`.
    n_zones : int
        Number of zone names. Set in `mesh.triangle.assemble`.

    Returns
    -------
    np.ndarray | None
        Zone index of each cell, -1 where no contact gives one, None without geology.
    """
    if geology is None or n_zones == 0 or geology.cell_a.size == 0:
        return None
    component = components_without(geometry(grid), geology.cell_a, geology.cell_b)
    n_components = int(component.max()) + 1
    inside = geology.cell_b >= 0
    side_component = np.concatenate([component[geology.cell_a], component[geology.cell_b[inside]]])
    side_zone = np.concatenate([geology.zone_left, geology.zone_right[inside]])
    known = side_zone >= 0
    votes = np.zeros((n_components, n_zones), dtype=np.int64)
    np.add.at(votes, (side_component[known], side_zone[known]), 1)
    zone_of = np.where(votes.sum(axis=1) > 0, votes.argmax(axis=1), -1)
    return zone_of[component].astype(np.int32)


ENGINES = {"triangle": triangle}
