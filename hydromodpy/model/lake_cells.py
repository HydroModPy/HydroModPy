"""Where a lake sits on the grid: its cells, the wall drop and the inactive mask.

A footprint polygon owns the cells it overlaps by a positive area; with lake faces on
closed shores, the regions those faces enclose that the polygon covers for most of
their area, plus its own covered cells. Shared cells go to the largest overlap,
enclosed cells are absorbed, cells downstream of a cutoff wall are dropped. The mask
then switches the occupied top layers of each lake column off, keeping one active cell
below for the bed exchange. These are the cells the MF6 LAK package connects to the
aquifer (Langevin et al. 2017, mf6io.pdf, LAK CONNECTIONDATA).
"""

from __future__ import annotations

import dataclasses
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

import numpy as np

from hydromodpy.errors import ConfigError
from hydromodpy.grid import Grid, cell_polygons, geometry, polygon_rings
from hydromodpy.mesh.cells import face_rows, family_regions
from hydromodpy.mesh.quality import DECLARATIONS
from hydromodpy.model.column import Column, top_active_layer
from hydromodpy.model.lakes import LakeFootprint, LakeOptions, WallLaying

if TYPE_CHECKING:
    from shapely.geometry import LineString
    from shapely.geometry.base import BaseGeometry


def polygon_overlap(
    grid: Grid, polygon: BaseGeometry, footprint: LakeFootprint = LakeFootprint()
) -> tuple[np.ndarray, np.ndarray]:
    """The sorted ids of the cells `polygon` overlaps, and the overlap areas in m2.

    An overlap under `sliver_share` of the cell is left out.
    """
    import shapely
    from shapely.strtree import STRtree

    polygons = cell_polygons(grid.vertices, grid.cells)
    candidates = np.sort(STRtree(polygons).query(polygon, predicate="intersects"))
    areas = shapely.area(shapely.intersection(polygons[candidates], polygon))
    cell_areas = np.asarray(geometry(grid).areas, dtype=float)[candidates]
    keep = areas > footprint.sliver_share * cell_areas
    return candidates[keep].astype(np.int64), np.asarray(areas[keep], dtype=float)


def covered_cells(
    grid: Grid, polygon: BaseGeometry, footprint: LakeFootprint = LakeFootprint()
) -> np.ndarray:
    """The sorted cells `polygon` covers for more than `covered_share` of their area."""
    cells, overlap = polygon_overlap(grid, polygon, footprint)
    areas = np.asarray(geometry(grid).areas, dtype=float)
    return cells[overlap > footprint.covered_share * areas[cells]]


def interior_cells(
    grid: Grid, family: str, polygon: BaseGeometry, footprint: LakeFootprint = LakeFootprint()
) -> np.ndarray:
    """The cells of the `family` regions `polygon` covers most of, plus its own covered cells."""
    labels = family_regions(grid, family)
    n_regions = int(labels.max(initial=-1)) + 1
    cells, overlap = polygon_overlap(grid, polygon, footprint)
    covered = np.bincount(labels[cells], weights=overlap, minlength=n_regions)
    region_area = np.bincount(labels, weights=geometry(grid).areas, minlength=n_regions)
    inside = covered > footprint.covered_share * region_area
    if not inside.any():
        return np.empty(0, dtype=np.int64)
    owned = inside[labels]
    areas = np.asarray(geometry(grid).areas, dtype=float)
    owned[cells[overlap > footprint.covered_share * areas[cells]]] = True
    return np.flatnonzero(owned).astype(np.int64)


def _has_lake_faces(grid: Grid) -> bool:
    """Whether the engine puts faces on the lake shores."""
    return bool(
        DECLARATIONS.get(grid.engine, {}).get("exact_faces") and face_rows(grid, "lakes").any()
    )


def _shore_coverage(grid: Grid, shore_lines: Sequence[BaseGeometry]) -> float:
    """The share of the shore lines the `lakes` faces cover."""
    import shapely

    rows = face_rows(grid, "lakes")
    if not rows.any() or not shore_lines:
        return 0.0
    faces_table = grid.faces
    geo = geometry(grid)
    start = np.asarray(grid.vertices, dtype=float)[faces_table.node_a[rows]]
    stop = np.asarray(grid.vertices, dtype=float)[faces_table.node_b[rows]]
    faces = shapely.multilinestrings(shapely.linestrings(np.stack([start, stop], axis=1)))
    source = shapely.multilinestrings(list(shore_lines))
    tolerance = grid.touch.short_side * float(np.median(geo.edge_length))
    covered = shapely.intersection(source, shapely.buffer(faces, tolerance))
    return float(shapely.length(covered) / shapely.length(source))


def resolve_lake_cells(
    grid: Grid,
    lake_id: str,
    polygon: BaseGeometry,
    *,
    shores_closed: bool,
    footprint: LakeFootprint = LakeFootprint(),
) -> tuple[list[int], dict[int, float]]:
    """The sorted cell ids of one lake polygon, with the per-cell overlap area in m2.

    Closed shores: the enclosed regions whole. Open shores or no lake faces: the
    overlapped cells.
    """
    where = f"model.lakes.{lake_id}"
    if _has_lake_faces(grid):
        if shores_closed:
            cells = interior_cells(grid, "lakes", polygon, footprint)
        else:
            cells = covered_cells(grid, polygon, footprint)
        areas = geometry(grid).areas[cells]
        if cells.size == 0 and polygon_overlap(grid, polygon, footprint)[0].size:
            raise ConfigError(
                f"{where} polygon encloses no region of the lakes faces; rebuild the mesh "
                'with the lake loaded, or set [mesh.families] lakes = "none".',
                code="E101",
            )
    else:
        cells, areas = polygon_overlap(grid, polygon, footprint)
    if cells.size == 0:
        raise ConfigError(
            f"{where} polygon does not intersect any grid "
            "cell; check the lake geometry CRS and the model extent.",
            code="E101",
        )
    return [int(cid) for cid in cells], {
        int(cid): float(a) for cid, a in zip(cells, areas, strict=True)
    }


def _drop_interior_rings(geometry_obj: BaseGeometry) -> BaseGeometry:
    """The geometry with its interior rings (islands) removed."""
    from shapely.geometry import MultiPolygon, Polygon

    if isinstance(geometry_obj, Polygon):
        return Polygon(geometry_obj.exterior) if geometry_obj.interiors else geometry_obj
    if isinstance(geometry_obj, MultiPolygon):
        return MultiPolygon([Polygon(part.exterior) for part in geometry_obj.geoms])
    return geometry_obj


def _resolve_shared_lake_cells(
    cells_by_lake: dict[str, list[int]],
    area_by_lake: Mapping[str, Mapping[int, float]],
) -> None:
    """Give each cell claimed by several lakes to its largest-overlap lake, in place."""
    owners: dict[int, list[str]] = {}
    for lake_id, cells in cells_by_lake.items():
        for cell in cells:
            owners.setdefault(int(cell), []).append(str(lake_id))
    shared = {cell: lakes for cell, lakes in owners.items() if len(lakes) > 1}
    if not shared:
        return
    for cell, lake_ids in shared.items():
        winner = max(
            lake_ids,
            key=lambda lid, c=cell: float(area_by_lake.get(lid, {}).get(c, 0.0)),
        )
        for lid in lake_ids:
            if lid != winner:
                cells_by_lake[lid] = [c for c in cells_by_lake[lid] if int(c) != cell]
    emptied = [lid for lid, cells in cells_by_lake.items() if not cells]
    if emptied:
        raise ConfigError(
            f"model.lakes: {sorted(emptied)} lost every grid cell to an "
            "overlapping neighbour; separate the lake polygons or refine the mesh across "
            "the sill.",
            code="E101",
        )


def _fill_lake_enclosed_cells(
    grid: Grid,
    column: Column,
    cells_by_lake: dict[str, list[int]],
    area_by_lake: dict[str, dict[int, float]],
) -> None:
    """Absorb every interior cell whose faces all touch lake cells into the lake owning most."""
    geo = geometry(grid)
    n_cells = geo.n_cells
    active0 = top_active_layer(column.idomain) >= 0
    areas = geo.areas
    n_edges = (geo.padded >= 0).sum(axis=1).tolist()
    lake_of = {int(c): lid for lid, cells in cells_by_lake.items() for c in cells}
    for _ in range(n_cells):
        added = False
        for cell in range(n_cells):
            if cell in lake_of or not active0[cell]:
                continue
            neighbours = geo.adjacency_indices[
                geo.adjacency_indptr[cell] : geo.adjacency_indptr[cell + 1]
            ]
            if n_edges[cell] < 3 or len(neighbours) != n_edges[cell]:
                continue
            if any(int(nb) not in lake_of for nb in neighbours):
                continue
            counts = Counter(lake_of[int(nb)] for nb in neighbours)
            owner = min(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0]
            cells_by_lake[owner].append(cell)
            area_by_lake[owner][cell] = float(areas[cell])
            lake_of[cell] = owner
            added = True
        if not added:
            break


def downstream_of_wall(
    line: LineString, points: np.ndarray, laying: WallLaying = WallLaying()
) -> np.ndarray:
    """Whether each point lies across a wall that has the lake on its left."""
    import shapely

    points = np.asarray(points, dtype=float).reshape(-1, 2)
    along = shapely.line_locate_point(line, shapely.points(points))
    step = laying.direction_step * max(line.length, 1.0)
    before = shapely.get_coordinates(
        shapely.line_interpolate_point(line, np.maximum(along - step, 0.0))
    )
    after = shapely.get_coordinates(
        shapely.line_interpolate_point(line, np.minimum(along + step, line.length))
    )
    foot = shapely.get_coordinates(shapely.line_interpolate_point(line, along))
    tangent = after - before
    offset = points - foot
    across = tangent[:, 0] * offset[:, 1] - tangent[:, 1] * offset[:, 0] < 0.0
    tip = 1.0e-9 * max(line.length, 1.0)
    return across & (along > tip) & (along < line.length - tip)


def _drop_cutoff_wall_downstream_cells(
    grid: Grid,
    wall_lines: Mapping[str, LineString],
    cells_by_lake: dict[str, list[int]],
    area_by_lake: dict[str, dict[int, float]],
    layings: Mapping[str, WallLaying],
) -> None:
    """Drop the lake cells downstream of the wall laid on the shore."""
    centres = np.asarray(grid.centres, dtype=float)
    for lake_id, cells in list(cells_by_lake.items()):
        line = wall_lines.get(lake_id)
        if line is None or line.is_empty or not cells:
            continue
        ids = np.asarray(cells, dtype=np.int64)
        behind = downstream_of_wall(line, centres[ids], layings.get(lake_id, WallLaying()))
        if behind.all():
            raise ConfigError(
                f"cutoff wall for lake '{lake_id}' classifies every cell as downstream "
                "of the cutoff wall; check the trace orientation and position.",
                code="E101",
            )
        if not behind.any():
            continue
        cells_by_lake[lake_id] = [int(c) for c in ids[~behind]]
        area = area_by_lake.get(lake_id)
        if isinstance(area, dict):
            for c in ids[behind]:
                area.pop(int(c), None)


def lake_cells_of_lakes(
    grid: Grid,
    column: Column,
    polygons: Mapping[str, BaseGeometry | None],
    *,
    wall_lines: Mapping[str, LineString] | None = None,
    fill_enclosed: Mapping[str, bool] | None = None,
    shore_lines: Sequence[BaseGeometry] | None = None,
    footprints: Mapping[str, LakeFootprint] | None = None,
    layings: Mapping[str, WallLaying] | None = None,
) -> tuple[dict[str, list[int]], dict[str, dict[int, float]]]:
    """Resolve every lake polygon to its sorted cell ids and per-cell overlap areas.

    `polygons` holds each footprint as the wall step left it (a crossing wall cuts it);
    `shore_lines` are the rings the mesh followed (default: the rings of `polygons`);
    `wall_lines` the snapped wall of each lake, lake on its left; `footprints` the shares
    each lake reads its cells with, `layings` the numbers of its wall.
    """
    if shore_lines is None:
        shore_lines = [ring for polygon in polygons.values() for ring in polygon_rings(polygon)]
    followed = _shore_coverage(grid, shore_lines) if _has_lake_faces(grid) else 0.0
    cells_by_lake: dict[str, list[int]] = {}
    area_by_lake: dict[str, dict[int, float]] = {}
    for lake_id, polygon in polygons.items():
        if polygon is None:
            raise ConfigError(
                f"model.lakes.{lake_id} has no polygon geometry; load the "
                "lake_geometry data family before pre-processing.",
                code="E101",
            )
        if (fill_enclosed or {}).get(lake_id):
            polygon = _drop_interior_rings(polygon)
        footprint = (footprints or {}).get(lake_id, LakeFootprint())
        cells, areas = resolve_lake_cells(
            grid,
            lake_id,
            polygon,
            shores_closed=followed >= 1.0 - footprint.open_shore,
            footprint=footprint,
        )
        cells_by_lake[lake_id] = cells
        area_by_lake[lake_id] = areas
    _resolve_shared_lake_cells(cells_by_lake, area_by_lake)
    _fill_lake_enclosed_cells(grid, column, cells_by_lake, area_by_lake)
    _drop_cutoff_wall_downstream_cells(
        grid, wall_lines or {}, cells_by_lake, area_by_lake, layings or {}
    )
    return cells_by_lake, area_by_lake


def resolve_occupied_layers(lakes: Mapping[str, LakeOptions]) -> dict[str, int]:
    """The occupied-layer count (>= 1) of each declared lake."""
    return {lake_id: options.occupied_layers for lake_id, options in lakes.items()}


def apply_lake_mask(
    column: Column,
    cells_by_lake: Mapping[str, Sequence[int]],
    *,
    occupied_layers: int = 1,
    occupied_layers_by_lake: Mapping[str, int] | None = None,
    occupied_layers_by_cell: Mapping[str, Mapping[int, int]] | None = None,
) -> Column:
    """A new `Column` with the occupied top layers of each lake cell set to 0.

    The per-cell count comes from `occupied_layers_by_cell`, else the per-lake count,
    else the scalar. A column left with no active cell below is refused: the bed
    connection needs an aquifer cell to leak into.
    """
    n_cells = column.idomain.shape[1]
    nlay = column.idomain.shape[0]
    idomain = np.array(column.idomain, copy=True)
    for lake_id, cell_ids in cells_by_lake.items():
        where = f"model.lakes.{lake_id}"
        per_cell = (occupied_layers_by_cell or {}).get(lake_id)
        lake_layers = int(
            occupied_layers
            if occupied_layers_by_lake is None
            else occupied_layers_by_lake.get(lake_id, occupied_layers)
        )
        bottomless: list[int] = []
        for cid in cell_ids:
            cell = int(cid)
            if cell < 0 or cell >= n_cells:
                raise ConfigError(
                    f"{where} cell {cell} is outside the grid ({n_cells} cells).", code="E101"
                )
            layers = int(per_cell.get(cell, lake_layers)) if per_cell is not None else lake_layers
            if layers < 1:
                raise ConfigError(f"{where} occupied_layers must be >= 1.", code="E101")
            if layers >= nlay:
                raise ConfigError(
                    f"{where} occupied_layers ({layers}) must leave at "
                    f"least one active layer below the lake (nlay={nlay}); the VERTICAL "
                    "connection needs an aquifer cell to leak into.",
                    code="E101",
                )
            if not (idomain[layers:, cell] > 0).any():
                bottomless.append(cell)
            idomain[:layers, cell] = 0
        if bottomless:
            raise ConfigError(
                f"{where} leaves {len(bottomless)} column(s) with no active cell under the "
                f"lake (first cell {bottomless[0]}): the lake would rest on the model base "
                'there. Lower occupied_layers or set [model.layers] pinch_out = "keep_min_thickness".',
                code="E101",
            )
    return dataclasses.replace(column, idomain=idomain)
