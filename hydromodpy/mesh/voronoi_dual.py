"""The Voronoi dual of a read triangulation: its vertices are the generators.

The families come from the physical line groups of the file, else from matching the plan lines
to the edges (`triangle.py`). The cells are the dual cells of the vertices, and the faces of a
family are the staircase of dual faces between its two sides. `voronoi.py` calls `dual` when
the plan carries a triangulation.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from hydromodpy.grid import BOX_SIDES, Chain, Geometry, Grid, amend, box_side_of_edges, neighbours
from hydromodpy.grid import geometry as geometry_of
from hydromodpy.mesh.cells import components_without
from hydromodpy.mesh.families import (
    EdgeLookup,
    FamilyEdges,
    box_side_edges,
    edge_lookup,
    face_table,
    line_vertices,
)
from hydromodpy.mesh.families import zone_names as zone_names_of
from hydromodpy.mesh.plan import RIVERS, MeshPlan
from hydromodpy.mesh.triangle import families_from_labels, families_from_matching
from hydromodpy.mesh.voronoi import (
    cell_topology,
    check_gates,
    gated_geometry,
    padded,
    platform_note,
    tessellate,
    voronoi_envelope,
)
from hydromodpy.mesh.voronoi_lines import local_frame

# -- dual of a triangulation ----------------------------------------------------------

CENTRE_TOLERANCE_REL = 1.0e-6
"""A cell is centered on a side within this share of its size."""

CENTRE_TOLERANCE_ABS_M = 1.0e-9
"""Smallest distance [m] from a side that still counts as centered on it."""

UNSTAIRED_FAMILIES = ("lakes",)
"""Face families a dual does not publish as a staircase (see the module docstring)."""


def _bridged(cells: np.ndarray, grid: Grid, centers: np.ndarray) -> np.ndarray:
    """Bridge two chain cells without a shared face by their common neighbor nearest both."""
    out = [int(cells[0])]
    for nxt in cells[1:].tolist():
        last = out[-1]
        if nxt != last and nxt not in neighbours(grid, last):
            common = np.intersect1d(neighbours(grid, last), neighbours(grid, nxt))
            if common.size:
                gap = np.hypot(*(centers[common] - centers[last]).T) + np.hypot(
                    *(centers[common] - centers[nxt]).T
                )
                out.append(int(common[np.argmin(gap)]))
        out.append(int(nxt))
    return np.asarray(out, dtype=np.int64)


def dual_chains(tri: ReadTriangulation, grid: Grid, centers: np.ndarray) -> tuple[Chain, ...]:
    """One chain per line of each cell family: the dual cells of its vertices, in order."""
    chains: list[Chain] = []
    for name in tri.cell_families:
        family = tri.get(name)
        if family is None:
            continue
        for line in np.unique(family.line[family.line >= 0]).tolist():
            cells = line_vertices(family, line)
            if cells.size == 0:
                continue
            cells = cells[np.concatenate([[True], cells[1:] != cells[:-1]])]
            chains.append(
                Chain(
                    family=name,
                    chain_id=len(chains),
                    cells=_bridged(cells, grid, centers),
                )
            )
    return tuple(chains)


def _vertex_votes(tri: ReadTriangulation, triangle_label: np.ndarray, n_labels: int) -> np.ndarray:
    """Label of each vertex: the label of the largest area of triangles around it."""
    triangles = tri.grid.cells
    weights = np.zeros((len(tri.grid.vertices), n_labels))
    known = triangle_label >= 0
    for corner in range(3):
        np.add.at(
            weights,
            (triangles[known, corner], triangle_label[known]),
            geometry_of(tri.grid).areas[known],
        )
    return np.where(weights.sum(axis=1) > 0.0, weights.argmax(axis=1), -1)


def _staircase(
    family: FamilyEdges,
    tri: ReadTriangulation,
    geometry: Geometry,
    vertices: np.ndarray,
) -> FamilyEdges | None:
    """Dual faces between the cells of the two sides of one face family, oriented on its rows."""
    import shapely
    from shapely.strtree import STRtree

    component = components_without(geometry_of(tri.grid), family.cell_a, family.cell_b)
    vertex_side = _vertex_votes(tri, component, int(component.max()) + 1)
    side = np.full(geometry.n_cells, -1, dtype=np.int64)
    side[: len(vertex_side)] = vertex_side
    pairs = geometry.edge_cells
    faces = np.flatnonzero(
        (pairs[:, 1] >= 0) & (side[pairs[:, 0]] != side[np.maximum(pairs[:, 1], 0)])
    )
    if faces.size == 0:
        return None

    tri_xy = tri.grid.vertices
    start, stop = tri_xy[family.node_a], tri_xy[family.node_b]
    segments = shapely.linestrings(np.stack([start, stop], axis=1))
    middle = geometry.edge_midpoint[faces]
    nearest = STRtree(segments).query_nearest(shapely.points(middle))
    _, first = np.unique(nearest[0], return_index=True)
    row = nearest[1][first]
    tangent = stop[row] - start[row]
    offset = geometry.area_centroids[pairs[faces, 0]] - middle
    # The first cell is on the left when it lies on the side of the row's left
    # triangle; a face between two other sides falls back to the geometry.
    left_side = component[family.cell_a[row]]
    first_left = np.where(
        (side[pairs[faces, 0]] == left_side) | (side[pairs[faces, 1]] == left_side),
        side[pairs[faces, 0]] == left_side,
        tangent[:, 0] * offset[:, 1] - tangent[:, 1] * offset[:, 0] > 0.0,
    )
    cell_a = np.where(first_left, pairs[faces, 0], pairs[faces, 1])
    cell_b = np.where(first_left, pairs[faces, 1], pairs[faces, 0])
    nodes = geometry.edge_nodes[faces]
    face = vertices[nodes[:, 1]] - vertices[nodes[:, 0]]
    reach = geometry.area_centroids[cell_a] - vertices[nodes[:, 0]]
    keep = face[:, 0] * reach[:, 1] - face[:, 1] * reach[:, 0] > 0.0
    return FamilyEdges(
        name=family.name,
        node_a=np.where(keep, nodes[:, 0], nodes[:, 1]),
        node_b=np.where(keep, nodes[:, 1], nodes[:, 0]),
        cell_a=cell_a,
        cell_b=cell_b,
        zone_left=family.zone_left[row],
        zone_right=family.zone_right[row],
        line=family.line[row],
        forward=family.forward[row],
    )


def dual_face_families(
    tri: ReadTriangulation, geometry: Geometry, vertices: np.ndarray
) -> tuple[FamilyEdges, ...]:
    """The staircase of every face family of the triangulation but sides, cell and lake shores."""
    out = []
    for family in tri.families:
        if (
            family.name.startswith("boundary:")
            or family.name in tri.cell_families
            or family.name in UNSTAIRED_FAMILIES
        ):
            continue
        staircase = _staircase(family, tri, geometry, vertices)
        if staircase is not None:
            out.append(staircase)
    return tuple(out)


def _plain_rows(name: str, edges: np.ndarray, geometry: Geometry) -> FamilyEdges:
    """The dual faces ``edges`` (rows of the geometry) as family rows without zones."""
    unknown = np.full(edges.size, -1, dtype=np.int32)
    return FamilyEdges(
        name=name,
        node_a=geometry.edge_nodes[edges, 0],
        node_b=geometry.edge_nodes[edges, 1],
        cell_a=geometry.edge_cells[edges, 0],
        cell_b=geometry.edge_cells[edges, 1],
        zone_left=unknown,
        zone_right=unknown,
        line=np.full(edges.size, -1, dtype=np.int64),
        forward=np.ones(edges.size, dtype=bool),
    )


def river_faces(
    tri: ReadTriangulation, geometry: Geometry, vertices: np.ndarray
) -> FamilyEdges | None:
    """The dual faces a river edge of the triangulation crosses, so the river cells touch them."""
    import shapely
    from shapely.strtree import STRtree

    rivers = tri.get(RIVERS)
    if rivers is None or rivers.node_a.size == 0:
        return None
    generators = tri.grid.vertices
    river_edges = shapely.linestrings(
        np.stack([generators[rivers.node_a], generators[rivers.node_b]], axis=1)
    )
    faces = shapely.linestrings(
        np.stack([vertices[geometry.edge_nodes[:, 0]], vertices[geometry.edge_nodes[:, 1]]], axis=1)
    )
    edges = np.unique(STRtree(faces).query(river_edges, predicate="intersects")[1])
    return _plain_rows(RIVERS, edges, geometry) if edges.size else None


def side_faces(
    geometry: Geometry, vertices: np.ndarray, centers: np.ndarray
) -> tuple[FamilyEdges, ...]:
    """The families ``boundary:<side>``: boundary faces on a side of the vertex box."""
    outer = np.flatnonzero(geometry.edge_cells[:, 1] < 0)
    pairs = geometry.edge_nodes[outer]
    side_of_face = box_side_of_edges(vertices, pairs[:, 0], pairs[:, 1])
    low = vertices.min(axis=0)
    high = vertices.max(axis=0)
    size = np.sqrt(geometry.areas)
    centre_tolerance = np.maximum(CENTRE_TOLERANCE_ABS_M, CENTRE_TOLERANCE_REL * size)
    sides = {}
    for index, (side, axis, value) in enumerate(
        zip(BOX_SIDES, (0, 0, 1, 1), (low[0], high[0], low[1], high[1]), strict=True)
    ):
        on_side = side_of_face == index
        centred = np.abs(centers[:, axis] - value) <= centre_tolerance
        if centred.any():
            on_side &= centred[geometry.edge_cells[outer, 0]]
        if on_side.any():
            sides[side] = outer[on_side]
    return tuple(_plain_rows(f"boundary:{side}", sides[side], geometry) for side in sorted(sides))


_FACES_NOTE = (
    "voronoi dual faces do not follow the face family lines: a face family is the "
    "staircase of dual faces between its two sides, rivers faces are the dual faces "
    "a river edge crosses"
)


_NOTE_READ = "voronoi generators are the vertices of the input triangulation"
_NOTE_TRIANGLES = "the triangulation was read, its family lines were not embedded"


@dataclass(frozen=True, eq=False)
class ReadTriangulation:
    """A read triangulation as a triangle grid, with its families and the zone names they index."""

    grid: Grid
    lookup: EdgeLookup
    families: tuple[FamilyEdges, ...]
    zone_names: tuple[str, ...]
    cell_families: tuple[str, ...]
    notes: tuple[str, ...]

    def get(self, name: str) -> FamilyEdges | None:
        """The family named `name`, or None."""
        return next((family for family in self.families if family.name == name), None)


def read_triangulation(plan: MeshPlan) -> ReadTriangulation:
    """The families of the triangulation of `plan`: physical line groups first, else the lines."""
    triangulation = plan.triangulation
    vertices = np.asarray(triangulation.vertices, dtype=np.float64)
    triangles = np.asarray(triangulation.triangles, dtype=np.int64)
    grid = Grid(
        vertices=vertices,
        cells=triangles,
        centres=vertices[triangles].mean(axis=1),
        engine="triangle",
        center_kind="vertex_mean",
    )
    lookup = edge_lookup(vertices, triangles)
    labelled, label_zones, notes = families_from_labels(triangulation.edge_labels, lookup, grid)
    from_labels = frozenset(family.name for family in labelled)
    matched = families_from_matching(plan, grid, lookup, skip=from_labels)
    cell_families = {family.name for family in plan.lines if family.intent == "cell"}
    if RIVERS in from_labels:
        cell_families.add(RIVERS)
    return ReadTriangulation(
        grid=grid,
        lookup=lookup,
        families=labelled + matched + box_side_edges(grid, lookup),
        zone_names=label_zones if "geology" in from_labels else zone_names_of(plan.lines),
        cell_families=tuple(sorted(cell_families)),
        notes=(_NOTE_TRIANGLES, *notes),
    )


def dual(plan: MeshPlan) -> Grid:
    """Tessellate the vertices of the triangulation of `plan`. The gates raise on any fault."""
    import shapely

    tri = read_triangulation(plan)
    frame = local_frame(plan.domain)
    domain = shapely.normalize(frame.to_local(plan.domain))
    shapely.prepare(domain)
    generators = tri.grid.vertices
    seeds = frame.to_local(generators)
    tess = tessellate(seeds, len(seeds), domain, voronoi_envelope(domain, plan.nominal_size))
    topology = cell_topology(tess.cells, frame)
    rows = padded(topology.rings)
    # The generators come first and unmoved. The boundary seeds the tessellation added follow.
    centres = np.vstack([generators, frame.to_world(tess.seeds[len(generators) :])])
    local = Grid(vertices=topology.vertices, cells=rows, centres=tess.seeds, engine="voronoi")
    gated_geometry(local)
    grid = Grid(
        vertices=frame.to_world(topology.vertices),
        cells=rows,
        centres=centres,
        engine="voronoi",
        crs=plan.grid.crs,
        center_kind="generator",
    )
    geometry = gated_geometry(grid)
    chains = dual_chains(tri, grid, centres)
    check_gates(
        seeds=tess.seeds,
        cells=tess.cells,
        local=local,
        domain_area=domain.area,
        frame=frame,
        chains=chains,
    )
    vertices = grid.vertices
    families = (
        river_faces(tri, geometry, vertices),
        *side_faces(geometry, vertices, centres),
        *dual_face_families(tri, geometry, vertices),
    )
    return amend(
        grid,
        faces=face_table(tuple(family for family in families if family is not None)),
        chains=chains,
        zone_names=tri.zone_names,
        notes=(
            *plan.notes,
            platform_note(),
            *tri.notes,
            _NOTE_READ,
            _FACES_NOTE,
        ),
    )
