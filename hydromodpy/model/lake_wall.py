"""The cutoff wall of a lake: a horizontal-flow barrier laid on the lake shore.

The wall is an HFB line (Langevin et al. 2017) snapped onto the shore it faces, so the
lake keeps the water up to the dam: `snap_wall_to_shore` may cut the footprint along a
crossing trace and keeps the largest piece. `wall_rows` turns the wall faces into
`Barrier` rows through `barriers.barrier_of_faces`, and `check_wall_seal` refuses a wall
that would leave the lake open past the dam, because both the LAK bank connections and
the HFB must close the same shore faces.

`mesh_lines` is what the mesh step reads: the lake polygons (cut where a wall crosses)
and the wall lines, per lake id in table order.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.grid import Grid, cell_polygons, edge_between, geometry
from hydromodpy.mesh.cells import BarrierFace, barrier_edges
from hydromodpy.mesh.quality import DECLARATIONS
from hydromodpy.model.barriers import Barrier, barrier_line, barrier_of_faces, vertex_stations
from hydromodpy.model.column import Column
from hydromodpy.model.lake_cells import downstream_of_wall
from hydromodpy.model.lakes import CutoffWallOptions, DamAxis, Lake, LakeOptions, WallLaying

if TYPE_CHECKING:
    from shapely.geometry import LineString
    from shapely.geometry.base import BaseGeometry


# %% walls and lines
@dataclass(frozen=True)
class SnappedWall:
    """A cutoff wall laid on the lake shore: `line` runs with the lake on its left.

    Parameters
    ----------
    line : LineString
        Wall line, with the lake on its left.
    shore : LineString
        Section of the lake shore the wall follows.
    polygon : BaseGeometry
        Lake footprint, cut along the trace when it crosses the lake.
    gap_m : float
        Distance from the declared trace to the lake in m.
    cut_area_m2 : float
        Lake area dropped by the cut in m2.
    """

    line: LineString
    shore: LineString
    polygon: BaseGeometry
    gap_m: float
    cut_area_m2: float


@dataclass(frozen=True)
class WallLine:
    """One resolved cutoff wall.

    Parameters
    ----------
    trace : LineString
        Declared trace of the wall.
    line : LineString
        Trace snapped onto the shore.
    shore : LineString
        Section of the lake shore the wall follows.
    polygon : BaseGeometry | None
        Cut lake footprint, None without a footprint.
    options : CutoffWallOptions
        Table `cutoff_wall` of the lake.
    """

    trace: LineString
    line: LineString
    shore: LineString
    polygon: BaseGeometry | None
    options: CutoffWallOptions


@dataclass(frozen=True)
class LakeMeshLines:
    """Lake polygons and wall lines that the mesh step takes.

    Parameters
    ----------
    lakes : tuple[tuple[str, BaseGeometry | None], ...]
        Id and footprint of each lake, for `MeshInputs`.
    cutoff_walls : tuple[tuple[str, LineString], ...]
        Id and wall line of each walled lake, for `MeshInputs`.
    walls : dict[str, WallLine]
        Resolved wall of each walled lake by id, for the lake sizing.
    polygons : dict[str, BaseGeometry | None]
        Footprint of each lake by id, for the lake sizing.
    """

    lakes: tuple[tuple[str, BaseGeometry | None], ...]
    cutoff_walls: tuple[tuple[str, LineString], ...]
    walls: dict[str, WallLine]
    polygons: dict[str, BaseGeometry | None]


# %% laying a wall on the shore
def snap_wall_to_shore(
    lake_polygon: BaseGeometry,
    trace: LineString,
    tolerance: float,
    laying: WallLaying = WallLaying(),
) -> SnappedWall:
    """Move the part of `trace` facing the lake onto the shore it faces.

    A trace that crosses the lake first cuts the footprint along it; the largest piece
    stays the lake. A trace farther than `tolerance` from the shore, facing no shore, or
    entering the lake without crossing it raises ValueError.

    Parameters
    ----------
    lake_polygon : BaseGeometry
        Lake footprint. Set in `model.lake_wall.mesh_lines`.
    trace : LineString
        Declared trace of the wall. Set in `model.lake_wall.resolve_wall`.
    tolerance : float
        Largest distance from the trace to the shore in m, the `snap_tolerance` of the wall. From
        `CutoffWallOptions.snap_tolerance`.
    laying : WallLaying, optional
        Numbers used to lay the wall. From `CutoffWallOptions.laying`.

    Returns
    -------
    SnappedWall
        Snapped wall, shore section and footprint.

    Raises
    ------
    ValueError
        When the trace is too far from the shore, faces none or enters the lake without crossing it.
    """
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
    line, shore = _laid_on_shore(orient(lake, sign=1.0).exterior, trace, tolerance, laying)
    return SnappedWall(line=line, shore=shore, polygon=polygon, gap_m=gap, cut_area_m2=cut_area)


def _cut_along_trace(lake: BaseGeometry, trace: LineString) -> tuple[BaseGeometry, float]:
    """The lake cut along the trace, its largest piece kept, and the area dropped.

    Parameters
    ----------
    lake : BaseGeometry
        One part of the lake footprint. Set in `model.lake_wall.snap_wall_to_shore`.
    trace : LineString
        Declared trace of the wall. Set in `model.lake_wall.resolve_wall`.

    Returns
    -------
    lake : BaseGeometry
        Largest piece of the lake, or the lake itself when the trace does not enter it.
    area : float
        Area dropped by the cut in m2.

    Raises
    ------
    ValueError
        When the trace enters the lake without crossing it.
    """
    from shapely.ops import split

    inside = trace.intersection(lake).length - trace.intersection(lake.boundary).length
    if inside <= 1.0e-9 * max(trace.length, 1.0):
        return lake, 0.0
    pieces = sorted(split(lake, trace).geoms, key=lambda piece: piece.area, reverse=True)
    if len(pieces) < 2:
        raise ValueError("the trace enters the lake without crossing it; extend it past both banks")
    kept = pieces[0]
    return kept, float(sum(piece.area for piece in pieces[1:]))


def _laid_on_shore(
    ring: LineString, trace: LineString, tolerance: float, laying: WallLaying
) -> tuple[LineString, LineString]:
    """The wall through the shore section the trace faces, and that section.

    Parameters
    ----------
    ring : LineString
        Outer ring of the lake, counter-clockwise.
    trace : LineString
        Declared trace of the wall. Set in `model.lake_wall.resolve_wall`.
    tolerance : float
        Largest distance from a trace sample to the shore it faces, in m. From
        `CutoffWallOptions.snap_tolerance`.
    laying : WallLaying
        Numbers used to lay the wall. From `CutoffWallOptions.laying`.

    Returns
    -------
    line : LineString
        Trace with its facing part replaced by the shore section.
    shore : LineString
        Shore section the trace faces.

    Raises
    ------
    ValueError
        When the trace faces no shore within the tolerance.
    """
    import shapely
    from shapely.geometry import LineString
    from shapely.ops import nearest_points, substring

    step = max(trace.length / laying.trace_points, laying.finest_step)
    closest = nearest_points(trace, ring)[0]
    touching = shapely.get_coordinates(trace.intersection(ring))
    samples = shapely.points(
        np.vstack(
            [shapely.get_coordinates(shapely.segmentize(trace, step)), closest.coords, touching]
        )
    )
    on_ring = shapely.line_locate_point(ring, samples)
    facing = _facing(trace, samples, ring, on_ring, tolerance, laying)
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


def _facing(
    trace: LineString,
    samples,
    ring: LineString,
    on_ring: np.ndarray,
    tolerance: float,
    laying: WallLaying,
) -> np.ndarray:
    """Whether each trace sample faces its nearest shore point, within `facing_angle`.

    Parameters
    ----------
    trace : LineString
        Declared trace of the wall. Set in `model.lake_wall._laid_on_shore`.
    samples : np.ndarray
        Points (shapely) sampled along the trace. Set in `model.lake_wall._laid_on_shore`.
    ring : LineString
        Outer ring of the lake.
    on_ring : np.ndarray
        Distance along the ring of the shore point nearest each sample. Set in
        `model.lake_wall._laid_on_shore`.
    tolerance : float
        Largest distance from a sample to the shore in m. From `CutoffWallOptions.snap_tolerance`.
    laying : WallLaying
        Numbers used to lay the wall, whose `facing_angle` is in degrees. From
        `CutoffWallOptions.laying`.

    Returns
    -------
    np.ndarray
        True for each sample that faces the shore.
    """
    import shapely

    xy = shapely.get_coordinates(samples)
    offset = shapely.get_coordinates(shapely.line_interpolate_point(ring, on_ring)) - xy
    reach = np.hypot(*offset.T)
    along = shapely.line_locate_point(trace, samples)
    step = laying.direction_step * max(trace.length, 1.0)
    before = shapely.line_interpolate_point(trace, np.maximum(along - step, 0.0))
    after = shapely.line_interpolate_point(trace, np.minimum(along + step, trace.length))
    tangent = shapely.get_coordinates(after) - shapely.get_coordinates(before)
    tangent /= np.hypot(*tangent.T)[:, None]
    oblique = np.abs(np.sum(offset * tangent, axis=1))
    square = oblique <= np.sin(np.radians(laying.facing_angle)) * reach + 1.0e-9
    return (reach <= tolerance + 1.0e-9) & square


def _covering_arc(stations: np.ndarray, length: float) -> tuple[float, float]:
    """Start and end of the shortest ring arc that holds every station.

    Parameters
    ----------
    stations : np.ndarray
        Sorted distances along the ring. Set in `model.lake_wall._laid_on_shore`.
    length : float
        Length of the ring.

    Returns
    -------
    start : float
        Distance along the ring where the arc starts.
    end : float
        Distance along the ring where the arc ends.
    """
    if stations.size == 1:
        return float(stations[0]), float(stations[0])
    gaps = np.diff(np.append(stations, stations[0] + length))
    widest = int(np.argmax(gaps))
    return float(stations[(widest + 1) % stations.size]), float(stations[widest])


def _ring_arc(ring: LineString, start: float, end: float) -> LineString:
    """The ring from `start` to `end` in its direction; empty when they meet.

    Parameters
    ----------
    ring : LineString
        Closed shore line.
    start : float
        Distance along the ring where the arc starts. From `model.lake_wall._covering_arc`.
    end : float
        Distance along the ring where the arc ends. From `model.lake_wall._covering_arc`.

    Returns
    -------
    LineString
        Line of the arc.
    """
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
    """The coordinates without consecutive duplicates.

    Parameters
    ----------
    coords : list
        Coordinates (x, y) of a line. Set in `model.lake_wall._laid_on_shore` or
        `model.lake_wall._ring_arc`.

    Returns
    -------
    list[tuple[float, float]]
        Points without consecutive duplicates.
    """
    points = np.asarray(coords, dtype=float)[:, :2]
    keep = np.ones(len(points), dtype=bool)
    keep[1:] = np.hypot(*np.diff(points, axis=0).T) > 1.0e-9
    return [tuple(point) for point in points[keep]]


# %% the axis of a dam
def auto_dam_axis(
    polygon: BaseGeometry,
    outlet_xy: tuple[float, float],
    axis: DamAxis = DamAxis(),
) -> LineString:
    """The dam axis at the footprint point nearest the catchment outlet.

    The axis is the chord of the footprint through that point, perpendicular to the
    outlet direction, made `extension` times longer so it crosses both banks.

    Parameters
    ----------
    polygon : BaseGeometry
        Lake footprint. Set in `model.lake_wall.mesh_lines`.
    outlet_xy : tuple[float, float]
        Catchment outlet (x, y), from `Site.outlet`.
    axis : DamAxis, optional
        Numbers that place and size the axis, the `dam_axis` of the wall table. From
        `CutoffWallOptions.dam_axis`.

    Returns
    -------
    LineString
        Line of the dam axis.

    Raises
    ------
    ValueError
        When the perpendicular probe does not cross the footprint.
    """
    from shapely.geometry import LineString, Point
    from shapely.ops import nearest_points

    o = Point(float(outlet_xy[0]), float(outlet_xy[1]))
    # a reservoir in several parts: the dam closes the one nearest the outlet
    polygon = min(getattr(polygon, "geoms", [polygon]), key=o.distance)
    spill = nearest_points(polygon.exterior, o)[0]
    u = np.array([o.x - spill.x, o.y - spill.y], dtype=float)
    norm = float(np.hypot(*u)) or 1.0
    u /= norm
    n = np.array([-u[1], u[0]])
    anchor = np.array([spill.x, spill.y]) - u * axis.setback
    reach = n * axis.half_length
    probe = LineString([tuple(anchor - reach), tuple(anchor + reach)])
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
    half = axis_dir * (seg.length / 2.0) * axis.extension
    center = np.array([spill.x, spill.y])
    return LineString([tuple(center - half), tuple(center + half)])


# %% the wall and its faces
def resolve_wall(
    options: CutoffWallOptions,
    folder: Path,
    polygon: BaseGeometry | None,
    outlet_xy: tuple[float, float] | None,
    *,
    where: str,
    crs: str | None = None,
) -> WallLine:
    """One declared wall resolved: the trace, then snapped on the shore.

    Parameters
    ----------
    options : CutoffWallOptions
        Table `cutoff_wall` of the lake. Set in `model.lake_wall.mesh_lines`.
    folder : Path
        Folder where the relative paths of the options start. From `Given.folder` or
        `Prepared.call`.
    polygon : BaseGeometry | None
        Lake footprint, None leaves the trace as declared. Set in `model.lake_wall.mesh_lines`.
    outlet_xy : tuple[float, float] | None
        Catchment outlet (x, y), needed with `auto`, from `Site.outlet`.
    where : str
        Name of the table in messages. Set in `model.lake_wall.mesh_lines`.
    crs : str | None, optional
        CRS of the site. From `Given.site` or `Site.crs`.

    Returns
    -------
    WallLine
        Resolved wall.

    Raises
    ------
    ConfigError
        When `auto` lacks a footprint or an outlet, or the trace cannot be snapped (E101).
    """
    from shapely.geometry import LineString

    if options.auto:
        if polygon is None:
            raise ConfigError(
                f"{where} auto needs the lake footprint; bind lake geometry first.", code="E101"
            )
        if outlet_xy is None:
            raise ConfigError(
                f"{where} auto = true needs [site] outlet; give an explicit line instead.",
                code="E101",
            )
        trace = auto_dam_axis(polygon, outlet_xy, options.dam_axis)
    else:
        trace = barrier_line(options, folder, where=where, crs=crs)
    if polygon is None:
        return WallLine(trace=trace, line=trace, shore=LineString(), polygon=None, options=options)
    try:
        wall = snap_wall_to_shore(polygon, trace, float(options.snap_tolerance), options.laying)
    except ValueError as exc:
        raise ConfigError(f"{where}: {exc}.", code="E101") from exc
    return WallLine(
        trace=trace, line=wall.line, shore=wall.shore, polygon=wall.polygon, options=options
    )


def mesh_lines(
    lakes: Mapping[str, LakeOptions],
    polygons: Mapping[str, BaseGeometry | None],
    folder: Path,
    outlet_xy: tuple[float, float] | None = None,
    *,
    crs: str | None = None,
) -> LakeMeshLines:
    """The lake polygons and wall lines of the mesh step, per enabled lake in table order.

    `polygons` holds the loaded footprints of [data.lakes.lake_geometry]; a lake with an
    enabled cutoff wall gets its footprint cut along the trace and its snapped line.

    Parameters
    ----------
    lakes : Mapping[str, LakeOptions]
        Lake options by id, from `[model.lakes]`.
    polygons : Mapping[str, BaseGeometry | None]
        Loaded footprint of each lake by id, from `[data.lakes.lake_geometry]`.
    folder : Path
        Folder where the relative paths of the options start. From `Given.folder` or
        `Prepared.call`.
    outlet_xy : tuple[float, float] | None, optional
        Catchment outlet (x, y), from `Site.outlet`.
    crs : str | None, optional
        CRS of the site. From `Given.site` or `Site.crs`.

    Returns
    -------
    LakeMeshLines
        Lake polygons and wall lines.
    """
    lakes_out: list[tuple[str, BaseGeometry | None]] = []
    walls_out: list[tuple[str, LineString]] = []
    walls: dict[str, WallLine] = {}
    polys: dict[str, BaseGeometry | None] = {}
    for lake_id, options in lakes.items():
        polygon = polygons.get(lake_id)
        wall_cfg = options.cutoff_wall
        if wall_cfg is not None:
            wall = resolve_wall(
                wall_cfg,
                folder,
                polygon,
                outlet_xy,
                where=f"model.lakes.{lake_id}.cutoff_wall",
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


def lake_shore_faces(
    grid: Grid, line: LineString, lake_cells: np.ndarray, laying: WallLaying = WallLaying()
) -> np.ndarray:
    """Interior edge ids between a lake cell and a cell downstream of the wall.

    Parameters
    ----------
    grid : Grid
        Mesh of the model. From `Given.grid`.
    line : LineString
        Wall line, with the lake on its left.
    lake_cells : np.ndarray
        Cell ids of the lake.
    laying : WallLaying, optional
        Numbers used to lay the wall.

    Returns
    -------
    np.ndarray
        Edge ids of the barred shore faces.
    """
    geo = geometry(grid)
    lake = np.zeros(geo.n_cells, dtype=bool)
    lake[np.asarray(lake_cells, dtype=np.int64)] = True
    pairs = geo.edge_cells
    interior = pairs[:, 1] >= 0
    first_in = lake[pairs[:, 0]]
    second_in = np.where(interior, lake[np.maximum(pairs[:, 1], 0)], False)
    shore = np.flatnonzero(interior & (first_in != second_in))
    outer = np.where(first_in[shore], pairs[shore, 1], pairs[shore, 0])
    return shore[downstream_of_wall(line, np.asarray(grid.centres, dtype=float)[outer], laying)]


def cutoff_wall_faces(
    grid: Grid,
    line: LineString,
    lake_cells: np.ndarray,
    trace: LineString | None = None,
    laying: WallLaying = WallLaying(),
) -> list[BarrierFace]:
    """The faces of a lake wall: its shore faces plus the faces its line crosses, along `trace`.

    Parameters
    ----------
    grid : Grid
        Mesh of the model. From `Given.grid`.
    line : LineString
        Wall line, with the lake on its left.
    lake_cells : np.ndarray
        Cell ids of the lake.
    trace : LineString | None, optional
        Declared trace along which the stations are measured, None for `line`.
    laying : WallLaying, optional
        Numbers used to lay the wall.

    Returns
    -------
    list[BarrierFace]
        Barred faces, sorted by their station as a fraction of the length.
    """
    import shapely

    geo = geometry(grid)
    lake = np.zeros(geo.n_cells, dtype=bool)
    lake[np.asarray(lake_cells, dtype=np.int64)] = True
    exact = bool(DECLARATIONS.get(grid.engine, {}).get("exact_faces", False))
    rows = np.union1d(
        lake_shore_faces(grid, line, lake_cells, laying),
        barrier_edges(grid, line, exact_faces=exact),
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


def sealed_pairs(
    grid: Grid,
    line: LineString,
    lake_cells: np.ndarray,
    trace: LineString | None = None,
    laying: WallLaying = WallLaying(),
) -> set[tuple[int, int]]:
    """The (cell_a, cell_b) pairs a lake wall bars; the LAK seal and the HFB close the same faces.

    Parameters
    ----------
    grid : Grid
        Mesh of the model. From `Given.grid`.
    line : LineString
        Wall line, with the lake on its left. Set in `model.model.lakes_and_walls`.
    lake_cells : np.ndarray
        Cell ids of the lake. Set in `model.model.lakes_and_walls`.
    trace : LineString | None, optional
        Declared trace of the wall, None for `line`. Set in `model.model.lakes_and_walls`.
    laying : WallLaying, optional
        Numbers used to lay the wall. Set in `model.model.lakes_and_walls`.

    Returns
    -------
    set[tuple[int, int]]
        Cell pairs (cell_a, cell_b) the wall bars.
    """
    faces = cutoff_wall_faces(grid, line, lake_cells, trace, laying)
    return {(face.cell_a, face.cell_b) for face in faces}


def wall_rows(
    walls: Mapping[str, WallLine],
    grid: Grid,
    column: Column,
    cells_by_lake: Mapping[str, Sequence[int]],
) -> tuple[Barrier, ...]:
    """The barrier rows of the cutoff walls, in the order of `walls` (lake walls first).

    Parameters
    ----------
    walls : Mapping[str, WallLine]
        Resolved wall of each lake by id, from `model.lake_wall.mesh_lines`.
    grid : Grid
        Mesh of the model. From `Given.grid`.
    column : Column
        Column of the model. Set in `model.model.build`.
    cells_by_lake : Mapping[str, Sequence[int]]
        Cells of each lake by id, from `model.lake_cells.lake_cells_of_lakes`.

    Returns
    -------
    tuple[Barrier, ...]
        One barrier per wall.

    Raises
    ------
    ConfigError
        When a wall crosses no interior face of the mesh (E101).
    """
    import shapely

    if not walls:
        return ()
    footprint = shapely.union_all(cell_polygons(grid.vertices, grid.cells))
    out: list[Barrier] = []
    for lake_id, wall in walls.items():
        cells = cells_by_lake.get(lake_id, ())
        faces = cutoff_wall_faces(grid, wall.line, cells, wall.trace, wall.options.laying)
        if not faces:
            raise ConfigError(
                f"lake '{lake_id}' cutoff wall: the trace crosses no interior mesh face; "
                "check its CRS and that it lies inside the model extent.",
                code="E101",
            )
        out.append(
            barrier_of_faces(
                lake_id,
                faces,
                stations=vertex_stations(wall.trace),
                trace_length=float(wall.line.intersection(footprint).length),
                options=wall.options,
                column=column,
            )
        )
    return tuple(out)


# %% checking the seal
def wall_leaks(
    grid: Grid,
    line: LineString,
    lake_cells: np.ndarray,
    barred: Sequence[BarrierFace],
    *,
    reach: float,
    laying: WallLaying,
) -> np.ndarray:
    """Lake-side cells the downstream side reaches without crossing a barred face.

    Parameters
    ----------
    grid : Grid
        Mesh of the model. From `Given.grid`.
    line : LineString
        Wall line, with the lake on its left. From `WallLine.line`.
    lake_cells : np.ndarray
        Cell ids of the lake. Set in `model.lake_wall.check_wall_seal`.
    barred : Sequence[BarrierFace]
        Faces the wall bars. From `model.lake_wall.cutoff_wall_faces`.
    reach : float
        Distance from the line in m within which cells are walked. Set in
        `model.lake_wall._wall_openings`.
    laying : WallLaying
        Numbers used to lay the wall. From `CutoffWallOptions.laying`.

    Returns
    -------
    np.ndarray
        Ids of the leaking cells.
    """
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
    downstream = downstream_of_wall(line, np.asarray(grid.centres, dtype=float), laying) & ~lake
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


def check_wall_seal(
    grid: Grid,
    column: Column,
    cells_by_lake: Mapping[str, Sequence[int]],
    walls: Mapping[str, WallLine],
    lakes: Sequence[Lake],
    hfb: Sequence[Barrier],
) -> None:
    """Refuse a cutoff wall that leaves the lake open past the dam.

    `lakes` are the `Lake` records (for the bank connections), `hfb` every barrier row
    (the lake walls first). Raises SolverError E405 with the four counts.

    Parameters
    ----------
    grid : Grid
        Mesh of the model. From `Given.grid`.
    column : Column
        Column of the model. Set in `model.model.build`.
    cells_by_lake : Mapping[str, Sequence[int]]
        Cells of each lake, by id. From `LakesOnMesh.cells`.
    walls : Mapping[str, WallLine]
        Resolved wall of each lake, by id. From `LakeMeshLines.walls`.
    lakes : Sequence[Lake]
        `Lake` records, read for their bank connections. From `model.lakes.lake_records`.
    hfb : Sequence[Barrier]
        Every barrier row of the model, the lake walls first. Set in `model.model.lakes_and_walls`.

    Raises
    ------
    SolverError
        When a wall leaves the lake open past the dam (E405).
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
                f"{counts[0]} leak(s) from downstream, {counts[1]} downstream cell(s) in "
                f"LAK bank connection, {counts[2]} shore face(s) without HFB rows, "
                f"{counts[3]} cell(s) between lake and wall.",
                code="E405",
            )


def _wall_openings(
    grid: Grid, column: Column, wall: WallLine, cells: np.ndarray, lake: Lake, rows: set
) -> tuple[int, int, int, int]:
    """Leaks, unsealed bank connections, shore faces without HFB rows, cells between.

    Parameters
    ----------
    grid : Grid
        Mesh of the model. From `Given.grid`.
    column : Column
        Column of the model. Set in `model.model.build`.
    wall : WallLine
        Resolved wall of the lake. Set in `model.lake_wall.check_wall_seal`.
    cells : np.ndarray
        Cell ids of the lake. Set in `model.lake_wall.check_wall_seal`.
    lake : Lake
        `Lake` record, read for its bank connections. From `model.lakes.lake_records`.
    rows : set
        Barred (layer, cell, cell) triples of the model, the cell ids sorted. Set in
        `model.lake_wall.check_wall_seal`.

    Returns
    -------
    leaks : int
        Number of cells that the downstream side reaches.
    connected : int
        Number of downstream cells with a lake bank connection.
    unbarred : int
        Number of shore faces without a barrier row.
    between : int
        Number of cells between the lake and the wall.
    """
    from hydromodpy.model.barriers import barrier_band, face_layers

    line = wall.line
    laying = wall.options.laying
    faces = cutoff_wall_faces(grid, line, cells, wall.trace, laying)
    reach = laying.leak_reach * max((face.length for face in faces), default=0.0)
    leaks = wall_leaks(grid, line, cells, faces, reach=reach, laying=laying).size
    geo = geometry(grid)
    lake_mask = np.zeros(geo.n_cells, dtype=bool)
    lake_mask[cells] = True
    on_shore = lake_shore_faces(grid, line, cells, laying)
    shore = {tuple(pair) for pair in geo.edge_cells[on_shore].tolist()}
    downstream = {b if lake_mask[a] else a for a, b in shore}
    connected = {
        int(c) for c, k in zip(lake.conn_cell, lake.conn_kind, strict=True) if k == "HORIZONTAL"
    }
    top = np.asarray(column.top, dtype=float).reshape(-1)
    botm = np.asarray(column.botm, dtype=float)
    inactive = np.asarray(column.idomain) <= 0
    options = wall.options
    stations = vertex_stations(wall.trace)
    depths = options.depth
    unbarred = 0
    for face in faces:
        if (face.cell_a, face.cell_b) not in shore:
            continue
        band = barrier_band(face, top, depths, stations, options.crest, options.base)
        layers = face_layers(face, band, top, botm, inactive, int(botm.shape[0]))[0]
        if any((lay, face.cell_a, face.cell_b) not in rows for lay in layers):
            unbarred += 1
    return (
        leaks,
        len(connected & downstream),
        unbarred,
        _cells_between(grid, wall, faces, lake_mask),
    )


def _cells_between(
    grid: Grid, wall: WallLine, faces: Sequence[BarrierFace], lake_mask: np.ndarray
) -> int:
    """Non-lake cells on the lake side of the wall faces along the shore section.

    Parameters
    ----------
    grid : Grid
        Mesh of the model. From `Given.grid`.
    wall : WallLine
        Resolved wall of the lake. Set in `model.lake_wall.check_wall_seal`.
    faces : Sequence[BarrierFace]
        Faces the wall bars. From `model.lake_wall.cutoff_wall_faces`.
    lake_mask : np.ndarray
        True on the lake cells, (ncpl,). Set in `model.lake_wall._wall_openings`.

    Returns
    -------
    int
        Number of non-lake cells on the lake side of the wall.
    """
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
    centres = np.asarray(grid.centres, dtype=float)
    upstream = ~downstream_of_wall(line, centres[loose], wall.options.laying)
    return int(np.unique(loose[upstream]).size)
