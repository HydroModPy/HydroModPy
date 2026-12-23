"""Mesh files: gmsh `.msh` (format 2.2 ASCII) read and written, VTU for ParaView, exchange
bundles, and the domain outline.

`read_msh` gives a `Triangulation` in the order of the file; its named line groups
(`$PhysicalNames`) become edge labels. `write_msh` writes one back, `to_vtu` writes a
`Grid` for ParaView, `read_bundle` reads a mesh exchange bundle folder back as plain
arrays. `domain_polygon` gives the outline of a mesh from its boundary edges. One parser
reads the format 2.2 ASCII subset, with node tags mapped to indices in file order.
"""

from __future__ import annotations

import csv
import json
from collections import defaultdict
from pathlib import Path

import numpy as np

from hydromodpy.errors import MeshError, NotFoundError
from hydromodpy.events import warn
from hydromodpy.grid import Grid
from hydromodpy.mesh.inputs import Triangulation

VERTEX_TOLERANCE = 1e-9
"""Distance below which two vertices, or a vertex and an edge, touch, relative to the extent."""

POINTS_SHOWN = 5
"""Number of coordinates a message lists."""

_LINE, _TRIANGLE = 1, 2
"""Gmsh element types of a two-node line and of a three-node triangle."""


# -- read ----------------------------------------------------------------------


def read_msh(path: str | Path) -> Triangulation:
    """Read the triangles of a gmsh 2.2 ASCII file, refuse T-junctions, label its edges.

    Vertices and triangles keep the order of the file. A line element of an unnamed
    physical group carries no label.

    Parameters
    ----------
    path : str | Path
        Gmsh file, format 2.2 ASCII. From `mesh.msh.read_bundle` or `pipeline.site.project_file`.

    Returns
    -------
    Triangulation
        Vertices in m, triangles and labelled edges, in the order of the file.

    Raises
    ------
    MeshError
        When the file cannot be read as a triangulation or has a T-junction.
    """
    source = Path(path)
    try:
        lines = source.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise MeshError(
            f"{source} cannot be read: {exc}, give an existing .msh file", code="E303"
        ) from exc
    try:
        vertices, triangles, labels = _parse_msh22(lines)
    except (ValueError, IndexError, KeyError) as exc:
        raise MeshError(
            f"{source} cannot be read as a triangulation: {exc}, write it as gmsh 2.2 ASCII",
            code="E303",
        ) from exc
    _check_triangulation(vertices, triangles, source=str(source))
    return Triangulation(vertices=vertices, triangles=triangles, edge_labels=labels)


def _parse_msh22(lines: list[str]) -> tuple[np.ndarray, np.ndarray, dict[str, np.ndarray]]:
    """Nodes, triangles and named line groups of the text of a 2.2 ASCII file.

    Parameters
    ----------
    lines : list[str]
        Lines of the text of the file. Set in `mesh.msh.read_msh`.

    Returns
    -------
    points : np.ndarray
        Node coordinates, (n, 2).
    triangles : np.ndarray
        Node ids of each triangle, (m, 3) int64.
    labels : dict[str, np.ndarray]
        Node pairs (k, 2) int64 of each named line group.

    Raises
    ------
    ValueError
        When the text is not a 2.2 ASCII file with triangles.
    """
    stripped = [line.strip() for line in lines]

    def section(name: str) -> int:
        """Find the line index of a section of the file.

        Parameters
        ----------
        name : str
            Name of the section, without the `$`.

        Returns
        -------
        int
            Index of the `$name` line.

        Raises
        ------
        ValueError
            When the file has no such section.
        """
        try:
            return stripped.index(f"${name}")
        except ValueError:
            raise ValueError(f"no ${name} section") from None

    header = stripped[section("MeshFormat") + 1].split()
    if len(header) < 2 or not header[0].startswith("2.") or header[1] != "0":
        raise ValueError(f"it is gmsh format {' '.join(header)}; only ASCII format 2.2 is read")

    names: dict[int, str] = {}
    if "$PhysicalNames" in stripped:
        start = section("PhysicalNames")
        for entry in stripped[start + 2 : start + 2 + int(stripped[start + 1])]:
            dim, tag, name = entry.split(maxsplit=2)
            if int(dim) == 1:
                names[int(tag)] = name.strip().strip('"')

    start = section("Nodes")
    count = int(stripped[start + 1])
    index_of: dict[int, int] = {}
    points = np.empty((count, 2))
    for i, entry in enumerate(stripped[start + 2 : start + 2 + count]):
        tokens = entry.split()
        if len(tokens) < 4:
            raise ValueError(f"invalid node line {entry!r}")
        index_of[int(tokens[0])] = i
        points[i] = float(tokens[1]), float(tokens[2])

    start = section("Elements")
    triangles: list[list[int]] = []
    groups: dict[str, list[list[int]]] = {}
    for entry in stripped[start + 2 : start + 2 + int(stripped[start + 1])]:
        values = [int(token) for token in entry.split()]
        if len(values) < 3:
            raise ValueError(f"invalid element line {entry!r}")
        _, kind, n_tags = values[:3]
        nodes = [index_of[tag] for tag in values[3 + n_tags :]]
        if kind == _TRIANGLE:
            if len(nodes) != 3:
                raise ValueError("a triangle element has not three nodes")
            triangles.append(nodes)
        elif kind == _LINE and n_tags >= 1 and values[3] in names:
            groups.setdefault(names[values[3]], []).append(nodes[:2])
    if not triangles:
        raise ValueError("it holds no triangle")
    labels = {
        name: np.asarray(rows, dtype=np.int64).reshape(-1, 2) for name, rows in groups.items()
    }
    return points, np.asarray(triangles, dtype=np.int64), labels


def _check_triangulation(vertices: np.ndarray, triangles: np.ndarray, *, source: str) -> None:
    """Refuse a T-junction and warn on duplicate vertices of a triangulation.

    The tolerance is `VERTEX_TOLERANCE` times the diagonal of the vertex bounds. A vertex
    inside the edge of a triangle that does not hold it leaves boundary edges inside the
    domain, closed to flow.

    Parameters
    ----------
    vertices : np.ndarray
        Node coordinates, (n, 2). From `mesh.msh._parse_msh22`.
    triangles : np.ndarray
        Node ids of each triangle, (m, 3). From `mesh.msh._parse_msh22`.
    source : str
        Name of the file, for the messages. From `mesh.msh.read_bundle` or
        `pipeline.site.project_file`.

    Raises
    ------
    MeshError
        When a vertex lies inside a triangle edge that does not hold it (T-junction).
    """
    import shapely
    from scipy.spatial import cKDTree

    points = np.asarray(vertices, dtype=float)
    cells = np.asarray(triangles, dtype=np.int64)
    extent = float(np.hypot(*(points.max(axis=0) - points.min(axis=0))))
    tolerance = VERTEX_TOLERANCE * max(extent, 1.0)

    pairs = cKDTree(points).query_pairs(tolerance, output_type="ndarray")
    if len(pairs):
        warn(
            f"{source}: {len(pairs)} pairs of vertices lie within {tolerance:.3g} m of each "
            f"other, first at {_coordinates(points[pairs[:, 0]])}. Two cells that meet there "
            "share no face, so no flow crosses between them.",
        )

    edges = np.sort(cells[:, [0, 1, 1, 2, 2, 0]].reshape(-1, 2), axis=1)
    unique, counts = np.unique(edges, axis=0, return_counts=True)
    boundary = unique[counts == 1]
    nodes = np.unique(boundary)
    segments = shapely.linestrings(points[boundary])
    node_index, edge_index = shapely.STRtree(segments).query(
        shapely.points(points[nodes]), predicate="dwithin", distance=tolerance
    )
    vertex = nodes[node_index]
    ends = boundary[edge_index]
    at_end = (np.linalg.norm(points[ends[:, 0]] - points[vertex], axis=1) <= tolerance) | (
        np.linalg.norm(points[ends[:, 1]] - points[vertex], axis=1) <= tolerance
    )
    hanging = np.unique(vertex[~at_end])
    if hanging.size:
        raise MeshError(
            f"{source}: {hanging.size} vertices lie inside an edge of a triangle that does "
            f"not hold them (T-junctions), at {_coordinates(points[hanging])}, "
            "split the edge at the vertex in the mesh generator",
            code="E303",
        )


def _coordinates(points: np.ndarray) -> str:
    """The first coordinates of `points`, written for a message.

    Parameters
    ----------
    points : np.ndarray
        Points (n, 2) of x and y in m. From `mesh.msh._parse_msh22`.

    Returns
    -------
    str
        Text of the first coordinates, with the number of the others.
    """
    shown = ", ".join(f"({x:.3f}, {y:.3f})" for x, y in points[:POINTS_SHOWN].tolist())
    if len(points) <= POINTS_SHOWN:
        return shown
    return f"{shown} and {len(points) - POINTS_SHOWN} more"


# -- domain outline ------------------------------------------------------------


def domain_polygon(vertices: np.ndarray, cells: np.ndarray):
    """Outline of a planar mesh from its boundary edges, holes included.

    A boundary edge belongs to one cell. The outer ring is the polygon of largest area,
    and the polygons it contains are its holes.

    Parameters
    ----------
    vertices : np.ndarray
        Node coordinates, (n_nodes, 2) or more columns, only x and y are read. From
        `Triangulation.vertices`.
    cells : np.ndarray
        Node ids of each cell, -1 padded. From `Triangulation.triangles`.

    Returns
    -------
    shapely.geometry.Polygon
        Outline of the mesh with its holes.

    Raises
    ------
    MeshError
        When no polygon can be rebuilt from the boundary edges.
    """
    from shapely.geometry import LineString, Polygon
    from shapely.ops import polygonize, unary_union

    xy = np.asarray(vertices, dtype=float)[:, :2]
    edge_count: dict[tuple[int, int], int] = defaultdict(int)
    for row in np.asarray(cells):
        cell = row[row >= 0]
        k = len(cell)
        for i in range(k):
            a, b = int(cell[i]), int(cell[(i + 1) % k])
            edge_count[(min(a, b), max(a, b))] += 1
    lines = [LineString([xy[a], xy[b]]) for (a, b), n in edge_count.items() if n == 1]
    polys = list(polygonize(unary_union(lines)))
    if not polys:
        raise MeshError(
            "no domain polygon can be rebuilt from the boundary edges of the mesh, "
            "check that its cells share their edges",
            code="E303",
        )
    outer = max(polys, key=lambda p: p.area)
    holes = [p for p in polys if p is not outer and outer.contains(p.representative_point())]
    if holes:
        outer = Polygon(outer.exterior.coords, [h.exterior.coords for h in holes])
    return outer


def triangulation_domain(triangulation: Triangulation):
    """The polygon the triangles cover, holes included. Refuses a mesh of several pieces.

    Parameters
    ----------
    triangulation : Triangulation
        Triangulation read from a file, from `mesh.msh.read_msh`.

    Returns
    -------
    shapely.geometry.Polygon
        Polygon the triangles cover.

    Raises
    ------
    MeshError
        When the triangles cover more than one polygon.
    """
    from shapely.geometry import Polygon

    domain = domain_polygon(triangulation.vertices, triangulation.triangles)
    corners = np.asarray(triangulation.vertices, dtype=float)[triangulation.triangles]
    a, b, c = corners[:, 0], corners[:, 1], corners[:, 2]
    covered = 0.5 * np.abs((b - a)[:, 0] * (c - a)[:, 1] - (b - a)[:, 1] * (c - a)[:, 0]).sum()
    if not isinstance(domain, Polygon) or not np.isclose(domain.area, covered):
        raise MeshError("the triangulation read covers more than one polygon", code="E303")
    return domain


# -- write ---------------------------------------------------------------------


def write_msh(path: str | Path, triangulation: Triangulation) -> Path:
    """Write vertices, triangles and labelled edges as gmsh 2.2 ASCII, and return the path.

    Floats are written with `repr`, so a read gives the same numbers back. Each edge
    label becomes a one-dimensional physical group of the same name.

    Parameters
    ----------
    path : str | Path
        File to write.
    triangulation : Triangulation
        Vertices, triangles and labelled edges to write.

    Returns
    -------
    Path
        Path of the written file.
    """
    target = Path(path)
    names = list(triangulation.edge_labels)
    out = ["$MeshFormat", "2.2 0 8", "$EndMeshFormat"]
    if names:
        out += ["$PhysicalNames", str(len(names))]
        out += [f'1 {tag} "{name}"' for tag, name in enumerate(names, start=1)]
        out.append("$EndPhysicalNames")
    vertices = np.asarray(triangulation.vertices, dtype=float)
    out += ["$Nodes", str(len(vertices))]
    out += [f"{i} {x!r} {y!r} 0" for i, (x, y) in enumerate(vertices.tolist(), start=1)]
    out.append("$EndNodes")
    rows: list[str] = []
    for tag, name in enumerate(names, start=1):
        for a, b in np.asarray(triangulation.edge_labels[name]).tolist():
            rows.append(f"{_LINE} 2 {tag} {tag} {a + 1} {b + 1}")
    for a, b, c in np.asarray(triangulation.triangles).tolist():
        rows.append(f"{_TRIANGLE} 2 0 0 {a + 1} {b + 1} {c + 1}")
    out += ["$Elements", str(len(rows))]
    out += [f"{i} {row}" for i, row in enumerate(rows, start=1)]
    out.append("$EndElements")
    target.write_text("\n".join(out) + "\n", encoding="utf-8")
    return target


# -- VTU for ParaView ----------------------------------------------------------


def to_vtu(
    grid: Grid,
    path: str | Path,
    cell_data: dict[str, np.ndarray] | None = None,
) -> Path:
    """Write a `Grid` and per-cell arrays to a VTU file for ParaView, and return the path.

    A 2-D array of shape (n_cells, k) is written as k components. Cells of one node count
    make a triangle or quad block, any other mix makes one polygon block per run of cells
    of one node count. A VTU file carries no CRS.

    Parameters
    ----------
    grid : Grid
        Mesh to write. From `WriteContext.grid`.
    path : str | Path
        VTU file to write. From `runs.formats.path_of`.
    cell_data : dict[str, np.ndarray] | None, optional
        Arrays by name, of shape (n_cells,) or (n_cells, k), None for none. Set in
        `runs.formats.write_vtu`.

    Returns
    -------
    Path
        Absolute path of the written file.

    Raises
    ------
    MeshError
        When an array does not have one row per cell.
    """
    import meshio

    target = Path(path).resolve()
    vertices = np.column_stack((np.asarray(grid.vertices, float), np.zeros(len(grid.vertices))))
    index = np.int32 if len(vertices) <= np.iinfo(np.int32).max else np.int64
    rows = np.asarray(grid.cells)
    counts = (rows >= 0).sum(axis=1)
    bounds = np.r_[0, np.flatnonzero(np.diff(counts)) + 1, len(rows)]
    uniform = len(bounds) == 2 and int(counts[0]) in (3, 4)
    names = {3: "triangle", 4: "quad"}
    blocks = []
    for start, stop in zip(bounds[:-1], bounds[1:], strict=True):
        width = int(counts[start])
        kind = names[width] if uniform else "polygon"
        blocks.append((kind, rows[start:stop, :width].astype(index)))
    data: dict[str, list[np.ndarray]] = {}
    for name, values in (cell_data or {}).items():
        array = np.asarray(values)
        if array.shape[0] != len(rows):
            raise MeshError(
                f"cell array {name!r} has {array.shape[0]} rows for {len(rows)} cells, "
                "give one value per cell",
                code="E303",
            )
        data[name] = np.split(array, bounds[1:-1])
    meshio.write(target, meshio.Mesh(vertices, blocks, cell_data=data), file_format="vtu")
    return target


# -- exchange bundles ------------------------------------------------------------

_BUNDLE_SCHEMA_VERSION = "mesh_catchment_bundle_v1"
"""Version of the bundle format, as `metadata.json` declares it."""

# Column kinds of the bundle tables: i integer, f float, of float or NaN, oi integer or
# -1, b bool, s text. The kinds i and f are required in the file, the others take their
# default (NaN, -1, empty) when the column is absent or empty.
_NODES = {"node_id": "i", "x": "f", "y": "f", "z_top": "of", "z_bottom": "of"}
_CELLS = {
    "cell_id": "i",
    "geom_type": "s",
    "centroid_x": "f",
    "centroid_y": "f",
    "area_m2": "f",
    "z_top_centroid": "of",
    "z_top_mean": "of",
    "z_bottom_centroid": "of",
    "z_bottom_mean": "of",
    "geology_code": "oi",
    "geology_key": "s",
    "hydraulic_conductivity_m_s": "of",
    "storage_coefficient": "of",
}
_EDGES = {
    "edge_id": "i",
    "node_a": "i",
    "node_b": "i",
    "cell_a": "i",
    "cell_b": "oi",
    "length_m": "f",
    "edge_kind": "s",
    "is_river": "b",
    "geology_a_key": "s",
    "geology_b_key": "s",
}
_FRACTIONS = {"cell_id": "i", "geology_key": "s", "fraction": "f"}
_REQUIRED = {"i", "f"}


def read_bundle(folder: str | Path) -> dict:
    """Read a mesh exchange bundle folder as plain arrays and dicts.

    The folder holds `metadata.json` (required), an optional `mesh_summary.json`, the
    `.msh` the metadata names, and the CSV tables `nodes.csv`, `cells.csv`, `edges.csv`,
    `cell_geology_fractions.csv`. The result holds `metadata` and `mesh_summary` (dicts,
    the summary None when absent), `mesh_path` (the `.msh` the metadata names, resolved),
    and the tables `nodes`, `cells`, `edges`, `geology_fractions`, each a dict of column
    name to array. An optional float column that is absent or empty reads NaN, an
    optional integer one -1 (so `cell_b` is -1 on the boundary). `cells["nodes"]` is the
    (n_cells, width) vertex ids of each cell, -1 padded after its last corner. A table
    file that is absent gives empty arrays.

    Parameters
    ----------
    folder : str | Path
        Folder of the mesh exchange bundle. From `pipeline.site.project_file`.

    Returns
    -------
    dict
        Metadata, summary, path of the `.msh` and the four tables.

    Raises
    ------
    MeshError
        When the schema version is another one or a table lacks a required column.
    NotFoundError
        When `metadata.json` is missing.
    """
    base = Path(folder).resolve()
    metadata_path = base / "metadata.json"
    if not metadata_path.is_file():
        raise NotFoundError(f"{metadata_path} is missing, a bundle needs its metadata.json")
    metadata = dict(json.loads(metadata_path.read_text(encoding="utf-8")))
    version = metadata.get("schema_version")
    if version is not None and version != _BUNDLE_SCHEMA_VERSION:
        raise MeshError(
            f"bundle {base} declares schema_version {version!r}, this reader takes "
            f"{_BUNDLE_SCHEMA_VERSION!r}: rewrite the bundle",
            code="E303",
        )
    summary_path = base / "mesh_summary.json"
    summary = (
        json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.is_file() else None
    )
    files = metadata.get("files") if isinstance(metadata.get("files"), dict) else {}
    cells = _bundle_table(base / "cells.csv", _CELLS)
    cells["nodes"] = _cell_nodes(base / "cells.csv")
    return {
        "metadata": metadata,
        "mesh_summary": summary,
        "mesh_path": (base / str(files.get("mesh", "mesh_2d.msh"))).resolve(),
        "nodes": _bundle_table(base / "nodes.csv", _NODES),
        "cells": cells,
        "edges": _bundle_table(base / "edges.csv", _EDGES),
        "geology_fractions": _bundle_table(base / "cell_geology_fractions.csv", _FRACTIONS),
    }


def _bundle_rows(path: Path) -> list[dict[str, str]]:
    """The rows of a CSV file as dicts of text, none when the file is absent.

    Parameters
    ----------
    path : Path
        CSV file. Set in `mesh.msh.read_bundle`.

    Returns
    -------
    list[dict[str, str]]
        Rows as dicts of text, empty when the file is absent.
    """
    if not path.is_file():
        return []
    with path.open("r", encoding="utf-8", newline="") as stream:
        return [dict(row) for row in csv.DictReader(stream)]


def _bundle_table(path: Path, columns: dict[str, str]) -> dict[str, np.ndarray]:
    """One CSV table as arrays by column. A required column the file lacks is refused.

    Parameters
    ----------
    path : Path
        CSV file of the table. Set in `mesh.msh.read_bundle`.
    columns : dict[str, str]
        Kind of each column to read, by column name.

    Returns
    -------
    dict[str, np.ndarray]
        One array per column.

    Raises
    ------
    MeshError
        When a required column is missing.
    """
    rows = _bundle_rows(path)
    table: dict[str, np.ndarray] = {}
    for name, kind in columns.items():
        if rows and name not in rows[0] and kind in _REQUIRED:
            raise MeshError(
                f"{path.name} has no column {name!r}, rewrite the bundle with its columns",
                code="E303",
            )
        text = [(row.get(name) or "").strip() for row in rows]
        if kind == "i":
            table[name] = np.asarray([int(t) for t in text], dtype=np.int64)
        elif kind == "f":
            table[name] = np.asarray([float(t) for t in text], dtype=np.float64)
        elif kind == "of":
            table[name] = np.asarray([float(t) if t else np.nan for t in text], dtype=np.float64)
        elif kind == "oi":
            table[name] = np.asarray([int(t) if t else -1 for t in text], dtype=np.int64)
        elif kind == "b":
            table[name] = np.asarray(
                [t.lower() in {"1", "true", "yes", "on"} for t in text], dtype=bool
            )
        else:
            table[name] = np.asarray(text, dtype=str)
    return table


def _cell_nodes(path: Path) -> np.ndarray:
    """Vertex ids of each cell. `ncvert` gives the count, else every filled `n<k>` counts.

    Parameters
    ----------
    path : Path
        `cells.csv` of the bundle. Set in `mesh.msh.read_bundle`.

    Returns
    -------
    np.ndarray
        Vertex ids of each cell, -1 padded after its last corner.
    """
    lists: list[list[int]] = []
    for row in _bundle_rows(path):
        ncvert = (row.get("ncvert") or "").strip()
        if ncvert:
            lists.append([int(row[f"n{k}"]) for k in range(int(ncvert))])
            continue
        found: list[int] = []
        k = 0
        while f"n{k}" in row:
            value = (row.get(f"n{k}") or "").strip()
            if value:
                found.append(int(value))
            k += 1
        lists.append(found)
    width = max((len(nodes) for nodes in lists), default=0)
    padded = np.full((len(lists), width), -1, dtype=np.int64)
    for i, nodes in enumerate(lists):
        padded[i, : len(nodes)] = nodes
    return padded
