"""The cutoff wall of a lake: snapped on its shore, its barrier rows and the seal check.

A wall trace is declared inline, as a file, or derived (`auto`) at the reservoir's
downstream edge; `resolve_wall` lays it on the shore it faces (`snap_wall_to_shore`),
which may cut the footprint. `wall_rows` turns the wall faces into `Barrier` rows
(lake walls first), `check_wall_seal` refuses a wall that leaves the lake open past
the dam, and `mesh_lines` gives the mesh step its polygons and wall lines.

Public build names: `mesh_lines(lakes, polygons, folder, outlet_xy, *, crs)` (the
mesh step sets `MeshInputs.lakes = lines.lakes`, `MeshInputs.cutoff_walls =
lines.cutoff_walls` and calls `lake_structures({id: w.line for id, w in
lines.walls.items()}, lines.polygons, outlet, mesh.lake_refinement)`);
`resolve_wall(options, folder, polygon, outlet_xy, *, where, crs)` -> `WallLine`;
`wall_rows(walls, grid, column, cells_by_lake)` -> `(Barrier, ...)`; `sealed_pairs`,
`lake_shore_faces`, `cutoff_wall_faces`, `wall_leaks`, `check_wall_seal`,
`snap_wall_to_shore`, `auto_dam_axis`.

v2: model/boundaries/cutoff_wall_shore.py, model/boundaries/lakes.py (_lay_wall_on_shore),
solver/modflow6/builders/_lake_geometry.py, flow_barrier.py.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.grid import Grid, cell_polygons, edge_between, geometry
from hydromodpy.mesh.quality import DECLARATIONS
from hydromodpy.model.barriers import Barrier, barrier_line
from hydromodpy.model.lake_cells import downstream_of_wall
from hydromodpy.model.lakes import CutoffWallOptions, LakeOptions
from hydromodpy.units import to_si

_STATIONS = 2000
"""Trace samples used to find the shore section the trace faces."""

_MIN_STEP_M = 0.05
"""Finest sample spacing along the trace [m]."""

_FACING_ANGLE_DEG = 45.0
"""A shore point faces the trace when reached within this angle of the trace normal."""


@dataclass(frozen=True)
class SnappedWall:
    """A cutoff wall laid on the lake shore: `line` runs with the lake on its left."""

    line: object
    shore: object
    polygon: object
    gap_m: float
    cut_area_m2: float


@dataclass(frozen=True)
class WallLine:
    """One resolved wall: the declared `trace` (its vertices carry the depths), the snapped `line`, the shore section, the cut footprint and the options."""

    trace: object
    line: object
    shore: object
    polygon: object | None
    options: CutoffWallOptions


def snap_wall_to_shore(lake_polygon, trace, tolerance: float) -> SnappedWall:
    """Move the part of `trace` facing the lake onto the shore it faces (v2 rule).

    A trace that crosses the lake first cuts the footprint along it; the largest
    piece stays the lake. A trace farther than `tolerance`, facing no shore, or
    entering the lake without crossing it raises ValueError.
    """
    import numpy as np
    from shapely.geometry import MultiPolygon
    from shapely.ops import orient

    parts = list(getattr(lake_polygon, "geoms", [lake_polygon]))
    nearest = int(np.argmin([part.distance(trace) for part in parts]))
    lake = parts[nearest]
    gap = float(lake.distance(trace))
    if gap > tolerance:
        raise ValueError(
            f"the trace stops {gap:.1f} m from the lake shore, farther than "
            f"snap_tolerance = {tolerance:g} m"
        )
    lake, cut_area = _cut_along_trace(lake, trace)
    parts[nearest] = lake
    polygon = parts[0] if len(parts) == 1 else MultiPolygon(parts)
    line, shore = _laid_on_shore(orient(lake, sign=1.0).exterior, trace, tolerance)
    return SnappedWall(line=line, shore=shore, polygon=polygon, gap_m=gap, cut_area_m2=cut_area)


def _cut_along_trace(lake, trace) -> tuple[object, float]:
    """The lake cut along the trace, its largest piece kept, and the area dropped."""
    from shapely.ops import split

    inside = trace.intersection(lake).length - trace.intersection(lake.boundary).length
    if inside <= 1.0e-9 * max(trace.length, 1.0):
        return lake, 0.0
    pieces = sorted(split(lake, trace).geoms, key=lambda piece: piece.area, reverse=True)
    if len(pieces) < 2:
        raise ValueError("the trace enters the lake without crossing it; extend it past both banks")
    kept = pieces[0]
    return kept, float(sum(piece.area for piece in pieces[1:]))


def _laid_on_shore(ring, trace, tolerance: float) -> tuple[object, object]:
    """The wall through the shore section the trace faces, and that section."""
    import shapely
    from shapely.geometry import LineString
    from shapely.ops import nearest_points, substring

    step = max(trace.length / _STATIONS, _MIN_STEP_M)
    closest = nearest_points(trace, ring)[0]
    touching = shapely.get_coordinates(trace.intersection(ring))
    samples = shapely.points(
        np.vstack(
            [shapely.get_coordinates(shapely.segmentize(trace, step)), closest.coords, touching]
        )
    )
    on_ring = shapely.line_locate_point(ring, samples)
    facing = _facing(trace, samples, ring, on_ring, tolerance)
    if not facing.any():
        raise ValueError(
            f"the trace faces no lake shore within snap_tolerance = {tolerance:g} m; "
            "it passes beside the lake instead of across its outlet"
        )
    start, end = _covering_arc(np.sort(on_ring[facing]), ring.length)
    first = ring.interpolate(start)
    last = ring.interpolate(end)
    shore = _ring_arc(ring, start, end)
    if trace.project(first) > trace.project(last):
        trace = trace.reverse()
    foot_first, foot_last = trace.project(first), trace.project(last)
    coords: list[tuple[float, float]] = []
    if foot_first > 0.0:
        coords.extend(substring(trace, 0.0, foot_first).coords)
    coords.append(first.coords[0])
    if not shore.is_empty:
        coords.extend(shore.coords)
    coords.append(last.coords[0])
    if foot_last < trace.length:
        coords.extend(substring(trace, foot_last, trace.length).coords)
    return LineString(_without_repeats(coords)), shore


def _facing(trace, samples, ring, on_ring, tolerance: float) -> np.ndarray:
    """Whether each trace sample faces its nearest shore point (v2 45-degree rule)."""
    import shapely

    xy = shapely.get_coordinates(samples)
    offset = shapely.get_coordinates(shapely.line_interpolate_point(ring, on_ring)) - xy
    reach = np.hypot(*offset.T)
    along = shapely.line_locate_point(trace, samples)
    step = 1.0e-6 * max(trace.length, 1.0)
    before = shapely.line_interpolate_point(trace, np.maximum(along - step, 0.0))
    after = shapely.line_interpolate_point(trace, np.minimum(along + step, trace.length))
    tangent = shapely.get_coordinates(after) - shapely.get_coordinates(before)
    tangent /= np.hypot(*tangent.T)[:, None]
    oblique = np.abs(np.sum(offset * tangent, axis=1))
    square = oblique <= np.sin(np.radians(_FACING_ANGLE_DEG)) * reach + 1.0e-9
    return (reach <= tolerance + 1.0e-9) & square


def _covering_arc(stations: np.ndarray, length: float) -> tuple[float, float]:
    """Start and end of the shortest ring arc that holds every station."""
    if stations.size == 1:
        return float(stations[0]), float(stations[0])
    gaps = np.diff(np.append(stations, stations[0] + length))
    widest = int(np.argmax(gaps))
    return float(stations[(widest + 1) % stations.size]), float(stations[widest])


def _ring_arc(ring, start: float, end: float):
    """The ring from `start` to `end` in its direction; empty when they meet."""
    from shapely.geometry import LineString
    from shapely.ops import substring

    if abs(end - start) <= 1.0e-9 * max(ring.length, 1.0):
        return LineString()
    if start < end:
        return substring(ring, start, end)
    head = list(substring(ring, start, ring.length).coords)
    tail = list(substring(ring, 0.0, end).coords)
    return LineString(_without_repeats(head + tail))


def _without_repeats(coords: list) -> list[tuple[float, float]]:
    """The coordinates without consecutive duplicates."""
    points = np.asarray(coords, dtype=float)[:, :2]
    keep = np.ones(len(points), dtype=bool)
    keep[1:] = np.hypot(*np.diff(points, axis=0).T) > 1.0e-9
    return [tuple(point) for point in points[keep]]


def auto_dam_axis(
    polygon, outlet_xy: tuple[float, float], *, width_probe: float = 15.0, extend: float = 1.12
):
    """The dam axis at the footprint point nearest the catchment outlet (v2 rule)."""
    import numpy as np
    from shapely.geometry import LineString, Point
    from shapely.ops import nearest_points

    o = Point(float(outlet_xy[0]), float(outlet_xy[1]))
    spill = nearest_points(polygon.exterior, o)[0]
    u = np.array([o.x - spill.x, o.y - spill.y], dtype=float)
    norm = float(np.hypot(*u)) or 1.0
    u /= norm
    n = np.array([-u[1], u[0]])
    anchor = np.array([spill.x, spill.y]) - u * float(width_probe)
    probe = LineString([tuple(anchor - n * 8000.0), tuple(anchor + n * 8000.0)])
    inter = probe.intersection(polygon)
    segments = [inter] if inter.geom_type == "LineString" else list(getattr(inter, "geoms", []))
    segments = [s for s in segments if s.geom_type == "LineString" and not s.is_empty]
    if not segments:
        raise ValueError(
            "cutoff_wall auto: the perpendicular probe does not cross the reservoir "
            "footprint; give an explicit line instead."
        )
    seg = min(segments, key=lambda s: s.distance(Point(*anchor)))
    axis_dir = np.array(seg.coords[-1]) - np.array(seg.coords[0])
    axis_dir /= float(np.hypot(*axis_dir)) or 1.0
    half = axis_dir * (seg.length / 2.0) * float(extend)
    center = np.array([spill.x, spill.y])
    return LineString([tuple(center - half), tuple(center + half)])


def resolve_wall(
    options: CutoffWallOptions,
    folder: Path,
    polygon,
    outlet_xy: tuple[float, float] | None,
    *,
    where: str,
    crs: str | None = None,
) -> WallLine:
    """One declared wall resolved: the trace, then snapped on the shore (v2 binder)."""
    from shapely.geometry import LineString

    if options.auto:
        if polygon is None:
            raise ConfigError(
                f"{where} auto needs the lake footprint; bind lake geometry first.", code="E101"
            )
        if outlet_xy is None:
            raise ConfigError(
                f"{where} auto needs the catchment outlet; only from_outlet_coord catchments "
                "expose x_outlet/y_outlet. Give an explicit line instead.",
                code="E101",
            )
        trace = auto_dam_axis(polygon, outlet_xy)
    else:
        trace = barrier_line(options, folder, where=where, crs=crs)
    if polygon is None:
        return WallLine(trace=trace, line=trace, shore=LineString(), polygon=None, options=options)
    try:
        wall = snap_wall_to_shore(polygon, trace, float(options.snap_tolerance))
    except ValueError as exc:
        raise ConfigError(f"{where}: {exc}.", code="E101") from exc
    return WallLine(
        trace=trace, line=wall.line, shore=wall.shore, polygon=wall.polygon, options=options
    )


@dataclass(frozen=True)
class LakeMeshLines:
    """What the mesh step takes: `lakes` and `cutoff_walls` for `MeshInputs`, `walls` and `polygons` for `sizing.lake_structures`."""

    lakes: tuple[tuple[str, object], ...]
    cutoff_walls: tuple[tuple[str, object], ...]
    walls: dict[str, WallLine]
    polygons: dict[str, object]


def mesh_lines(
    lakes: Mapping[str, LakeOptions],
    polygons: Mapping[str, object],
    folder: Path,
    outlet_xy: tuple[float, float] | None = None,
    *,
    crs: str | None = None,
) -> LakeMeshLines:
    """The lake polygons and wall lines of the mesh step, per lake id in table order.

    `lakes` is the typed `[flow.sinks_sources.lakes]` table, `polygons` the loaded
    footprints of `data.lakes.lake_polygons`, `folder` the project folder the wall
    `line_path` resolves against. A lake with an enabled cutoff wall gets its
    footprint cut along the trace and its snapped line; the others keep their
    polygon. Only enabled lakes are returned.
    """
    lakes_out: list[tuple[str, object]] = []
    walls_out: list[tuple[str, object]] = []
    walls: dict[str, WallLine] = {}
    polys: dict[str, object] = {}
    for lake_id, options in lakes.items():
        if not options.enabled:
            continue
        polygon = polygons.get(lake_id)
        wall_cfg = options.cutoff_wall
        if wall_cfg is not None and wall_cfg.enabled:
            wall = resolve_wall(
                wall_cfg,
                folder,
                polygon,
                outlet_xy,
                where=f"flow.sinks_sources.lakes.{lake_id}.cutoff_wall",
                crs=crs,
            )
            walls[lake_id] = wall
            cut = wall.polygon if wall.polygon is not None else polygon
            lakes_out.append((lake_id, cut))
            walls_out.append((lake_id, wall.line))
            polys[lake_id] = cut
        else:
            lakes_out.append((lake_id, polygon))
            polys[lake_id] = polygon
    return LakeMeshLines(
        lakes=tuple(lakes_out), cutoff_walls=tuple(walls_out), walls=walls, polygons=polys
    )


def lake_shore_faces(grid: Grid, line, lake_cells: np.ndarray) -> np.ndarray:
    """Interior edge ids between a lake cell and a cell downstream of the wall."""
    geo = geometry(grid)
    lake = np.zeros(geo.n_cells, dtype=bool)
    lake[np.asarray(lake_cells, dtype=np.int64)] = True
    pairs = geo.edge_cells
    interior = pairs[:, 1] >= 0
    first_in = lake[pairs[:, 0]]
    second_in = np.where(interior, lake[np.maximum(pairs[:, 1], 0)], False)
    shore = np.flatnonzero(interior & (first_in != second_in))
    outer = np.where(first_in[shore], pairs[shore, 1], pairs[shore, 0])
    return shore[downstream_of_wall(line, np.asarray(grid.centres, dtype=float)[outer])]


def cutoff_wall_faces(grid: Grid, line, lake_cells: np.ndarray, trace=None) -> list:
    """The faces of a lake wall: its shore faces plus the faces its line crosses, along `trace`."""
    import shapely

    from hydromodpy.mesh.cells import BarrierFace, barrier_edges

    geo = geometry(grid)
    lake = np.zeros(geo.n_cells, dtype=bool)
    lake[np.asarray(lake_cells, dtype=np.int64)] = True
    exact = bool(DECLARATIONS.get(grid.engine, {}).get("exact_faces", False))
    rows = np.union1d(
        lake_shore_faces(grid, line, lake_cells), barrier_edges(grid, line, exact_faces=exact)
    )
    pairs = geo.edge_cells[rows]
    rows = rows[~(lake[pairs[:, 0]] & lake[pairs[:, 1]])]
    if not rows.size:
        return []
    station_line = line if trace is None else trace
    total = float(station_line.length) or 1.0
    along = shapely.line_locate_point(station_line, shapely.points(geo.edge_midpoint[rows]))
    stations = along / total
    cells = geo.edge_cells[rows]
    return [
        BarrierFace(
            cell_a=int(cells[k, 0]),
            cell_b=int(cells[k, 1]),
            s=float(stations[k]),
            length=float(geo.edge_length[rows[k]]),
        )
        for k in np.argsort(stations, kind="stable")
    ]


def sealed_pairs(grid: Grid, line, lake_cells: np.ndarray, trace=None) -> set[tuple[int, int]]:
    """The (cell_a, cell_b) pairs a lake wall bars; the LAK seal and the HFB close the same faces."""
    return {(face.cell_a, face.cell_b) for face in cutoff_wall_faces(grid, line, lake_cells, trace)}


def wall_leaks(
    grid: Grid, line, lake_cells: np.ndarray, barred: Sequence, *, reach: float
) -> np.ndarray:
    """Lake-side cells the downstream side reaches without crossing a barred face."""
    import shapely
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components

    geo = geometry(grid)
    n_cells = geo.n_cells
    centres = shapely.points(grid.centres)
    along = shapely.line_locate_point(line, centres)
    tip = 1.0e-9 * max(line.length, 1.0)
    walk = (shapely.distance(centres, line) <= reach) & (along > tip) & (along < line.length - tip)
    lake = np.zeros(n_cells, dtype=bool)
    lake[np.asarray(lake_cells, dtype=np.int64)] = True
    downstream = downstream_of_wall(line, np.asarray(grid.centres, dtype=float)) & ~lake
    pairs = geo.edge_cells[geo.edge_cells[:, 1] >= 0]
    keys = pairs[:, 0] * n_cells + pairs[:, 1]
    closed = np.array([face.cell_a * n_cells + face.cell_b for face in barred], dtype=np.int64)
    open_pairs = pairs[~np.isin(keys, closed) & walk[pairs[:, 0]] & walk[pairs[:, 1]]]
    graph = coo_matrix(
        (np.ones(len(open_pairs)), (open_pairs[:, 0], open_pairs[:, 1])), shape=(n_cells, n_cells)
    )
    component = connected_components(graph, directed=False)[1]
    reached = np.isin(component, component[walk & downstream])
    return np.flatnonzero(reached & walk & ~downstream)


def wall_hydchr(options: CutoffWallOptions) -> float:
    """The wall hydraulic characteristic in 1/s: `hydchr`, or k / thickness."""
    if options.hydchr is not None:
        return float(to_si(options.hydchr, options.hydchr_unit, "inverse_time"))
    k_si = float(to_si(options.k, options.k_unit, "velocity"))
    thickness_si = float(to_si(options.thickness, options.thickness_unit, "length"))
    return k_si / thickness_si


def wall_rows(
    walls: Mapping[str, WallLine],
    grid: Grid,
    column,
    cells_by_lake: Mapping[str, Sequence[int]],
) -> tuple[Barrier, ...]:
    """The barrier rows of the cutoff walls, in the order of `walls` (lake walls first).

    Each wall bars the faces of `cutoff_wall_faces` on the cells of its lake, on
    every layer the band [foot, top] cuts at either cell, else the single nearest
    active layer; each face hydchr is the effective hydchr times
    L_trace_in_domain / sum(face lengths). v2: builders/flow_barrier.py.
    """
    import shapely

    from hydromodpy.model.barriers import (
        barrier_band,
        face_layers,
        trace_weight,
        vertex_stations,
    )

    top = np.asarray(column.top, dtype=float).reshape(-1)
    botm = np.asarray(column.botm, dtype=float)
    inactive = np.asarray(column.idomain) <= 0
    nlay = int(botm.shape[0])
    if not walls:
        return ()
    footprint = shapely.union_all(cell_polygons(grid.vertices, grid.cells))
    out: list[Barrier] = []
    for lake_id, wall in walls.items():
        label = f"lake '{lake_id}' cutoff wall"
        faces = cutoff_wall_faces(grid, wall.line, cells_by_lake.get(lake_id, ()), wall.trace)
        if not faces:
            raise ConfigError(
                f"{label}: the trace crosses no interior mesh face. Check the trace CRS and "
                "coordinates and that it lies within the model extent and off the mesh edges.",
                code="E101",
            )
        options = wall.options
        stations = vertex_stations(wall.trace)
        depths = None if options.depths is None else [float(d) for d in options.depths]
        if options.base_elevation is None:
            n_vertices = int(stations.size)
            if depths is None or len(depths) not in (1, n_vertices):
                raise ConfigError(
                    f"{label}: depths must have 1 value or one per line vertex ({n_vertices}).",
                    code="E101",
                )
        trace_length = float(wall.line.intersection(footprint).length)
        _chain, weight = trace_weight(faces, trace_length)
        face_hydchr = wall_hydchr(options) * weight
        cell_a: list[int] = []
        cell_b: list[int] = []
        layer: list[int] = []
        hydchr: list[float] = []
        for face in faces:
            band = barrier_band(
                face, top, depths, stations, options.crest_elevation, options.base_elevation
            )
            layers, _clamped = face_layers(face, band, top, botm, inactive, nlay)
            for lay in layers:
                cell_a.append(int(face.cell_a))
                cell_b.append(int(face.cell_b))
                layer.append(lay)
                hydchr.append(face_hydchr)
        out.append(
            Barrier(
                name=lake_id,
                cell_a=np.asarray(cell_a, dtype=np.int64),
                cell_b=np.asarray(cell_b, dtype=np.int64),
                layer=np.asarray(layer, dtype=np.int64),
                hydchr=np.asarray(hydchr, dtype=float),
            )
        )
    return tuple(out)


def check_wall_seal(
    grid: Grid,
    column,
    cells_by_lake: Mapping[str, Sequence[int]],
    walls: Mapping[str, WallLine],
    lakes: Sequence,
    hfb: Sequence[Barrier],
) -> None:
    """Refuse a cutoff wall that leaves the lake open past the dam (v2 check_cutoff_wall_seal).

    `lakes` are the `Lake` records (for the bank connections), `hfb` every barrier
    row (the lake walls first). Raises SolverError E405 with the four counts.
    """
    lake_index = {lake.id: i for i, lake in enumerate(lakes)}
    rows = set()
    for barrier in hfb:
        for a, b, lay in zip(barrier.cell_a, barrier.cell_b, barrier.layer, strict=True):
            rows.add((int(lay), *sorted((int(a), int(b)))))
    for lake_id, wall in walls.items():
        cells = np.asarray(cells_by_lake.get(lake_id, ()), dtype=np.int64)
        if lake_id not in lake_index or not cells.size:
            continue
        counts = _wall_openings(grid, column, wall, cells, lakes[lake_index[lake_id]], rows)
        if any(counts):
            raise SolverError(
                f"lake '{lake_id}' cutoff wall leaves the lake open past the dam: "
                f"{counts[0]} lake-side cell(s) reached from downstream, {counts[1]} "
                f"downstream cell(s) still in LAK bank connection, {counts[2]} lake "
                f"face(s) without their HFB rows, {counts[3]} cell(s) between the lake "
                "and the wall.",
                code="E405",
            )


def _wall_openings(
    grid: Grid, column, wall: WallLine, cells: np.ndarray, lake, rows: set
) -> tuple[int, int, int, int]:
    """Leaks, unsealed bank connections, shore faces without HFB rows, cells between."""
    from hydromodpy.model.barriers import barrier_band, face_layers, vertex_stations

    line = wall.line
    faces = cutoff_wall_faces(grid, line, cells, wall.trace)
    reach = 3.0 * max((face.length for face in faces), default=0.0)
    leaks = wall_leaks(grid, line, cells, faces, reach=reach).size
    geo = geometry(grid)
    lake_mask = np.zeros(geo.n_cells, dtype=bool)
    lake_mask[cells] = True
    shore = {tuple(pair) for pair in geo.edge_cells[lake_shore_faces(grid, line, cells)].tolist()}
    downstream = {b if lake_mask[a] else a for a, b in shore}
    connected = {
        int(c) for c, k in zip(lake.conn_cell, lake.conn_kind, strict=True) if k == "HORIZONTAL"
    }
    top = np.asarray(column.top, dtype=float).reshape(-1)
    botm = np.asarray(column.botm, dtype=float)
    inactive = np.asarray(column.idomain) <= 0
    options = wall.options
    stations = vertex_stations(wall.trace)
    depths = None if options.depths is None else [float(d) for d in options.depths]
    unbarred = 0
    for face in faces:
        if (face.cell_a, face.cell_b) not in shore:
            continue
        band = barrier_band(
            face, top, depths, stations, options.crest_elevation, options.base_elevation
        )
        layers = face_layers(face, band, top, botm, inactive, int(botm.shape[0]))[0]
        if any((lay, face.cell_a, face.cell_b) not in rows for lay in layers):
            unbarred += 1
    return (
        leaks,
        len(connected & downstream),
        unbarred,
        _cells_between(grid, wall, faces, lake_mask),
    )


def _cells_between(grid: Grid, wall: WallLine, faces: Sequence, lake_mask: np.ndarray) -> int:
    """Non-lake cells on the lake side of the wall faces along the shore section."""
    import shapely
    from shapely.geometry import Point

    shore = wall.shore
    if shore is None or shore.is_empty or not faces:
        return 0
    line = wall.line
    first = line.project(Point(shore.coords[0]))
    last = line.project(Point(shore.coords[-1]))
    geo = geometry(grid)
    pairs = np.array([(face.cell_a, face.cell_b) for face in faces], dtype=np.int64)
    size = np.sqrt(geo.areas[pairs]).max(axis=1)
    edges = edge_between(grid, pairs[:, 0], pairs[:, 1])
    along = shapely.line_locate_point(line, shapely.points(geo.edge_midpoint[edges]))
    on_shore = (along > first + size) & (along < last - size)
    loose = pairs[on_shore & ~lake_mask[pairs[:, 0]] & ~lake_mask[pairs[:, 1]]].reshape(-1)
    if not loose.size:
        return 0
    upstream = ~downstream_of_wall(line, np.asarray(grid.centres, dtype=float)[loose])
    return int(np.unique(loose[upstream]).size)
