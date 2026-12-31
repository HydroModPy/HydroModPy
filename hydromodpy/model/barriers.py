"""Horizontal flow barriers of `[model.barriers.<name>]`: thin vertical walls on a polyline.

A barrier is a low-permeability vertical wall along a polyline in the project CRS, given as a
list of `[x, y]` points or as a vector/CSV file (`line`). In the HFB formulation (Langevin et al.
2017, mf6io.pdf) each row bars one cell face in one layer with hydraulic characteristic
`leakance` [1/s] = `K / thickness`. The mesh step lays the `barriers` family faces on the line;
the Model holds one frozen `Barrier` per declared entry, ordered along the line, layers
ascending within a face.

The wall is a resistance in series with the face, so each cut face carries
`leakance * L_trace / sum(L_faces)`: a zigzag chain of faces is longer than the straight trace
it represents, and this weight keeps the total conductance of the trace.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import numpy as np
from pydantic import BeforeValidator, field_validator

from hydromodpy.errors import ConfigError
from hydromodpy.events import warn
from hydromodpy.grid import Grid, cell_polygons
from hydromodpy.mesh.cells import BarrierFace
from hydromodpy.model.column import Column
from hydromodpy.options import Options, dev, needs, needs_one, user
from hydromodpy.units import Length, read_si

if TYPE_CHECKING:
    from shapely.geometry import LineString


# %% constants
Leakance = Annotated[
    float,
    BeforeValidator(
        lambda value: read_si(value, "inverse_time"), json_schema_input_type=float | str
    ),
]
"""A hydraulic characteristic [1/s]: a number in 1/s or a text such as "1e-4 1/day"."""

Conductivity = Annotated[
    float,
    BeforeValidator(lambda value: read_si(value, "velocity"), json_schema_input_type=float | str),
]
"""A conductivity [m/s]: a number in m/s or a text such as "1 m/day"."""


# %% options
class WallOptions(Options):
    """Trace, vertical extent and resistance shared by flow barriers and lake cutoff walls.

    The resistance is `leakance` (1/s) alone, or `K` (m/s) with `thickness` (m). The foot is
    `depth` below the top (or `crest`), or the altitude `base`.
    """

    choices = (
        {"leakance": (), "K": ("thickness",)},
        {"depth": (), "base": ()},
    )
    ties = (
        needs_one(None, "depth", "base"),
        needs_one(None, "leakance", "K"),
        needs("K", "thickness"),
    )

    line: Path | list[tuple[float, float]] | None = user(
        None,
        unset="the wall is drawn by itself, with auto",
        examples=["dam.gpkg", [[331200.0, 6785300.0], [331400.0, 6785450.0]]],
        description="Trace of the wall: a vector or CSV file, or a list of points [x, y] in the "
        "CRS of the project.",
    )
    depth: list[Length] | None = user(
        None,
        unset="the foot of the wall is at base",
        examples=[[20.0], [15.0, 25.0]],
        description="Depth of the foot of the wall under its crest: one value, or one for each "
        "point of the trace.",
    )
    crest: Length | None = user(
        None,
        unset="the ground, on the higher of the two cells the wall parts",
        examples=[86.0],
        description="Altitude of the top of the wall.",
    )
    base: Length | None = user(
        None,
        unset="the foot of the wall follows depth",
        examples=[55.0],
        description="Altitude of the foot of the wall.",
    )
    leakance: Leakance | None = user(
        None,
        ge=0.0,
        unit="1/s",
        unset="K over thickness",
        examples=["1e-9 1/s"],
        description="Conductivity of the wall over its thickness. 0 lets no water through.",
        fit="log",
    )
    K: Conductivity | None = user(
        None,
        gt=0.0,
        unit="m/s",
        unset="the wall is given by leakance",
        examples=["1e-9 m/s"],
        description="Hydraulic conductivity of the wall.",
        fit="log",
    )
    thickness: Length | None = user(
        None,
        gt=0.0,
        unset="the wall is given by leakance",
        examples=["1 m"],
        description="Thickness of the wall, along the flow.",
    )

    @field_validator("line")
    @classmethod
    def _two_points(cls, value):
        """line has two points at least."""
        if isinstance(value, list) and len(value) < 2:
            raise ValueError("line needs at least two [x, y] points")
        return value

    @field_validator("depth", mode="before")
    @classmethod
    def _one_or_per_vertex(cls, value):
        return value if value is None or isinstance(value, list) else [value]

    @field_validator("depth")
    @classmethod
    def _positive_depth(cls, value):
        """depth is a distance under the crest, written positive."""
        if value is not None and (not value or min(value) <= 0.0):
            raise ValueError("depth is a distance below the top or crest, write it positive")
        return value

    def effective_leakance(self) -> float:
        """Hydraulic characteristic in 1/s: `leakance`, or `K / thickness`.

        Returns
        -------
        float
            Hydraulic characteristic in 1/s.
        """
        return self.leakance if self.leakance is not None else self.K / self.thickness


class BarrierOptions(WallOptions):
    """[model.barriers.<name>] one horizontal flow barrier on a polyline."""

    line: Path | list[tuple[float, float]] = user(
        examples=["fault.gpkg", [[331200.0, 6785300.0], [331400.0, 6785450.0]]],
        description="Trace of the wall: a vector or CSV file, or a list of points [x, y] in the "
        "CRS of the project.",
    )
    near_edge: float = dev(
        0.1,
        ge=0.0,
        unit="-",
        description="A warning says when the wall ends inside the model, closer to its edge than "
        "this share of the length of the trace. One that ends further inside is taken as wanted.",
    )


# %% the band and the layers of a wall
@dataclass(frozen=True)
class Barrier:
    """One flow barrier, one row per barred face and layer.

    Parameters
    ----------
    name : str
        Name of the barrier or of the lake that owns the cutoff wall.
    cell_a : np.ndarray
        Lower cell id of the face of each row, (n_rows,).
    cell_b : np.ndarray
        Higher cell id of the face of each row, (n_rows,).
    layer : np.ndarray
        Layer of each row, (n_rows,), from 0 at the top.
    hydchr : np.ndarray
        Hydraulic characteristic of each row, (n_rows,), in 1/s.
    """

    name: str
    cell_a: np.ndarray  # (n_rows,) int64
    cell_b: np.ndarray  # (n_rows,) int64
    layer: np.ndarray  # (n_rows,) int64
    hydchr: np.ndarray  # (n_rows,) float64, 1/s


def vertex_stations(line: LineString) -> np.ndarray:
    """Normalised cumulative arc-length station [0, 1] of each vertex of `line`.

    Parameters
    ----------
    line : LineString
        Trace of the wall, a shapely LineString.

    Returns
    -------
    np.ndarray
        Cumulative arc length of each vertex divided by the line length, from 0 to 1.
    """
    coords = np.asarray(line.coords, dtype=float)[:, :2]
    seg = np.linalg.norm(np.diff(coords, axis=0), axis=1)
    cum = np.concatenate([[0.0], np.cumsum(seg)])
    total = float(cum[-1]) or 1.0
    return cum / total


def _interp_depth(s: float, depths: list[float], stations: np.ndarray) -> float:
    """The depth at normalised position `s`, interpolated between the per-vertex depths.

    Parameters
    ----------
    s : float
        Normalised position along the line, clipped to [0, 1]. From `BarrierFace.s`.
    depths : list[float]
        Depth of the wall foot under its crest, in m, one value or one per vertex. From
        `WallLine.options` or `WallOptions.depth`.
    stations : np.ndarray
        Normalised position of each vertex, from `model.barriers.vertex_stations`.

    Returns
    -------
    float
        Depth at `s`, in m.
    """
    if len(depths) == 1:
        return float(depths[0])
    return float(np.interp(max(0.0, min(1.0, s)), stations, depths))


def trace_weight(faces: Sequence[BarrierFace], trace_length: float) -> tuple[float, float]:
    """(chain length, face weight) so the faces sum to the trace length.

    Each face leakance is multiplied by L_trace / sum(L_faces); the weight never exceeds 1,
    since a chain of faces is never shorter than the trace.

    Parameters
    ----------
    faces : Sequence[BarrierFace]
        Mesh faces cut by the wall. From `mesh.cells.barrier_faces_from_line` or
        `model.lake_wall.cutoff_wall_faces`.
    trace_length : float
        Length of the line inside the model footprint, in m.

    Returns
    -------
    chain : float
        Total length of the faces, in m.
    weight : float
        Factor on the leakance of each face, 1 at most.
    """
    chain = float(sum(f.length for f in faces))
    if chain <= 0.0 or trace_length <= 0.0:
        return chain, 1.0
    weight = trace_length / chain
    if weight >= 1.0 - 1e-9:
        return chain, 1.0
    return chain, weight


def barrier_band(
    face: BarrierFace,
    top: np.ndarray,
    depths: list[float] | None,
    stations: np.ndarray,
    crest: float | None,
    base: float | None,
) -> tuple[float, float]:
    """Top and foot altitudes [m] of the barrier at one face.

    The crest is `crest`, else the higher cell top of the face; the foot is `base`, else
    the crest minus the depth at the face station.

    Parameters
    ----------
    face : BarrierFace
        Mesh face cut by the wall. Set in `model.barriers.barrier_of_faces` or
        `model.lake_wall._wall_openings`.
    top : np.ndarray
        Top altitude of each cell, in m, from `Column.top`.
    depths : list[float] | None
        Depth of the wall foot under its crest, in m, one value or one per vertex, None when `base`
        is given. From `WallLine.options` or `WallOptions.depth`.
    stations : np.ndarray
        Normalised position of each vertex, from `model.barriers.vertex_stations`.
    crest : float | None
        Altitude of the wall top in m, None for the higher of the two cell tops. From
        `WallLine.options` or `WallOptions.crest`.
    base : float | None
        Altitude of the wall foot in m, None to use `depths`. From `WallLine.options` or
        `WallOptions.base`.

    Returns
    -------
    top : float
        Top altitude of the barrier at this face, in m.
    foot : float
        Foot altitude of the barrier at this face, in m.
    """
    barrier_top = (
        max(float(top[face.cell_a]), float(top[face.cell_b])) if crest is None else float(crest)
    )
    if base is not None:
        return barrier_top, float(base)
    return barrier_top, barrier_top - _interp_depth(face.s, depths, stations)


def _layer_interval(lay: int, cell: int, top: np.ndarray, botm: np.ndarray) -> tuple[float, float]:
    """(bottom, top) altitudes [m] of one layer at one cell.

    Parameters
    ----------
    lay : int
        Layer index, 0 at the top. Set in `model.barriers.face_layers`.
    cell : int
        Cell id. Set in `model.barriers.face_layers`.
    top : np.ndarray
        Top altitude of each cell, in m, from `Column.top`.
    botm : np.ndarray
        Layer bottoms (nlay, n) in m, from `Column.botm`.

    Returns
    -------
    bottom : float
        Bottom altitude of the layer at the cell, in m.
    top : float
        Top altitude of the layer at the cell, in m.
    """
    layer_top = float(top[cell]) if lay == 0 else float(botm[lay - 1, cell])
    return float(botm[lay, cell]), layer_top


def _nearest_active_layer_to_band(
    ca: int, cb: int, barrier_bottom: float, top: np.ndarray, inactive: np.ndarray, nlay: int
) -> int | None:
    """The layer active at both cells nearest the band, or None.

    A foot at or above the aquifer top seals from the top layer down; a foot under the
    aquifer seals from the bottom layer up.

    Parameters
    ----------
    ca : int
        First cell id of the face. From `BarrierFace.cell_a`.
    cb : int
        Second cell id of the face. From `BarrierFace.cell_b`.
    barrier_bottom : float
        Foot altitude of the barrier, in m. Set in `model.barriers.face_layers`.
    top : np.ndarray
        Top altitude of each cell, in m, from `Column.top`.
    inactive : np.ndarray
        True where a cell is inactive, (nlay, n). Set in `model.barriers.barrier_of_faces` or
        `model.lake_wall._wall_openings`.
    nlay : int
        Number of layers. From `Column.botm`.

    Returns
    -------
    int | None
        Layer index, or None.
    """
    order = range(nlay) if barrier_bottom >= float(top[ca]) else range(nlay - 1, -1, -1)
    for lay in order:
        if not inactive[lay, ca] and not inactive[lay, cb]:
            return int(lay)
    return None


def face_layers(
    face: BarrierFace,
    band: tuple[float, float],
    top: np.ndarray,
    botm: np.ndarray,
    inactive: np.ndarray,
    nlay: int,
) -> tuple[list[int], bool]:
    """The layers barred at one face, and whether the band missed the aquifer there.

    A layer is barred when its interval cuts the band at either cell and both cells are
    active there. When no interval cuts the band, the single nearest active layer is barred
    so the wall stays a continuous fence.

    Parameters
    ----------
    face : BarrierFace
        Mesh face cut by the wall. Set in `model.barriers.barrier_of_faces` or
        `model.lake_wall._wall_openings`.
    band : tuple[float, float]
        Top and foot altitudes of the barrier in m, from `model.barriers.barrier_band`.
    top : np.ndarray
        Top altitude of each cell, in m, from `Column.top`.
    botm : np.ndarray
        Layer bottoms (nlay, n) in m, from `Column.botm`.
    inactive : np.ndarray
        True where a cell is inactive, (nlay, n). Set in `model.barriers.barrier_of_faces` or
        `model.lake_wall._wall_openings`.
    nlay : int
        Number of layers. From `Column.botm`.

    Returns
    -------
    layers : list[int]
        Indices of the barred layers.
    missed : bool
        True when no layer cut the band and the nearest active one is barred.
    """
    barrier_top, barrier_bottom = band
    ca, cb = int(face.cell_a), int(face.cell_b)
    layers: list[int] = []
    overlaps = False
    for lay in range(nlay):
        intervals = (_layer_interval(lay, cell, top, botm) for cell in (ca, cb))
        if not any(bottom < barrier_top and above > barrier_bottom for bottom, above in intervals):
            continue
        overlaps = True
        if inactive[lay, ca] or inactive[lay, cb]:
            continue
        layers.append(lay)
    if overlaps:
        return layers, False
    lay = _nearest_active_layer_to_band(ca, cb, barrier_bottom, top, inactive, nlay)
    return ([] if lay is None else [lay]), lay is not None


def barrier_of_faces(
    name: str,
    faces: Sequence[BarrierFace],
    *,
    stations: np.ndarray,
    trace_length: float,
    options: WallOptions,
    column: Column,
) -> Barrier:
    """The `Barrier` rows of one wall from its cut `faces`.

    `stations` are the vertex stations of the trace that `face.s` refers to, `trace_length`
    the length of the line inside the model footprint. `options` provides `depth`, `crest`,
    `base` and `effective_leakance()`.

    Parameters
    ----------
    name : str
        Name of the barrier or of the lake that owns the cutoff wall. Set in
        `model.barriers.barrier_rows` or `model.lake_wall.wall_rows`.
    faces : Sequence[BarrierFace]
        Mesh faces cut by the wall, ordered along the line. From
        `mesh.cells.barrier_faces_from_line` or `model.lake_wall.cutoff_wall_faces`.
    stations : np.ndarray
        Normalised position of each vertex of the trace that `face.s` refers to, from
        `model.barriers.vertex_stations`.
    trace_length : float
        Length of the line inside the model footprint, in m.
    options : WallOptions
        Depth, crest, base and resistance of the wall. Set in `model.barriers.barrier_rows` or
        `model.lake_wall.wall_rows`.
    column : Column
        Layers and activity of each cell. Set in `model.model.build`.

    Returns
    -------
    Barrier
        Barred rows of the wall.

    Raises
    ------
    ConfigError
        When `depth` has neither 1 value nor one per line vertex and `base` is not given (E101).
    """
    top = np.asarray(column.top, dtype=float).reshape(-1)
    botm = np.asarray(column.botm, dtype=float)
    inactive = np.asarray(column.idomain) <= 0
    nlay = int(botm.shape[0])
    depths = options.depth
    if options.base is None:
        n_vertices = int(stations.size)
        if depths is None or len(depths) not in (1, n_vertices):
            raise ConfigError(
                f"barrier '{name}': depth must have 1 value or one per line vertex ({n_vertices}).",
                code="E101",
            )
    _chain, weight = trace_weight(faces, trace_length)
    face_hydchr = options.effective_leakance() * weight
    cell_a: list[int] = []
    cell_b: list[int] = []
    layer: list[int] = []
    hydchr: list[float] = []
    for face in faces:
        band = barrier_band(face, top, depths, stations, options.crest, options.base)
        layers, _missed = face_layers(face, band, top, botm, inactive, nlay)
        for lay in layers:
            cell_a.append(int(face.cell_a))
            cell_b.append(int(face.cell_b))
            layer.append(lay)
            hydchr.append(face_hydchr)
    if not layer:
        warn(
            f"barrier '{name}': none of its {len(faces)} faces parts two active cells, so it holds "
            "nothing back. Check its line and the extent of the aquifer"
        )
    return Barrier(
        name=name,
        cell_a=np.asarray(cell_a, dtype=np.int64),
        cell_b=np.asarray(cell_b, dtype=np.int64),
        layer=np.asarray(layer, dtype=np.int64),
        hydchr=np.asarray(hydchr, dtype=float),
    )


# %% the rows of every barrier
def barrier_rows(
    barriers: Sequence[tuple[str, object, BarrierOptions]],
    grid: Grid,
    column: Column,
) -> tuple[Barrier, ...]:
    """The rows of every declared barrier, in the order of `barriers`.

    `barriers` holds `(name, line, options)` per entry of `[model.barriers]`; `line` is the
    trace resolved by `barrier_line`.

    Parameters
    ----------
    barriers : Sequence[tuple[str, object, BarrierOptions]]
        One (name, line, options) per entry of `[model.barriers]`, the line from
        `model.barriers.barrier_line`.
    grid : Grid
        Mesh of the model. From `Given.grid`.
    column : Column
        Layers and activity of each cell. Set in `model.model.build`.

    Returns
    -------
    tuple[Barrier, ...]
        One `Barrier` per declared entry.

    Raises
    ------
    ConfigError
        When a line crosses no interior mesh face (E101).
    """
    import shapely

    from hydromodpy.mesh.cells import barrier_faces_from_line
    from hydromodpy.mesh.quality import DECLARATIONS

    exact = bool(DECLARATIONS.get(grid.engine, {}).get("exact_faces", False))
    if not barriers:
        return ()
    footprint = shapely.union_all(cell_polygons(grid.vertices, grid.cells))
    out: list[Barrier] = []
    for name, line, options in barriers:
        faces = barrier_faces_from_line(grid, line, exact_faces=exact)
        if not faces:
            raise ConfigError(
                f"model.barriers.{name}: line crosses no interior mesh face; "
                "check its CRS and that it lies inside the model extent.",
                code="E101",
            )
        _warn_of_an_end_near_the_edge(name, line, footprint, options.near_edge)
        out.append(
            barrier_of_faces(
                name,
                faces,
                stations=vertex_stations(line),
                trace_length=float(line.intersection(footprint).length),
                options=options,
                column=column,
            )
        )
    return tuple(out)


def _warn_of_an_end_near_the_edge(name: str, line, footprint, near: float) -> None:
    """Warn when a wall ends a little before the edge of the model, where the water goes round.

    A wall that ends far inside is taken as wanted.

    Parameters
    ----------
    name : str
        Name of the barrier. Set in `model.barriers.barrier_rows`.
    line : LineString
        Trace of the wall, from `model.barriers.barrier_line`.
    footprint : BaseGeometry
        Union of the cells. Set in `model.barriers.barrier_rows`.
    near : float
        Distance to the edge under which an end is said, as a share of the length of the trace.
    """
    ends = [end for end in line.boundary.geoms if footprint.contains(end)]
    gaps = [
        gap for end in ends if 0.0 < (gap := footprint.boundary.distance(end)) < near * line.length
    ]
    if gaps:
        warn(
            f"[model.barriers.{name}] the wall stops {max(gaps):.1f} m before the edge of the "
            "model, and the water goes round by this gap. Extend its line past the edge to close it"
        )


def _read_trace(path: Path, *, where: str, crs: str | None) -> object:
    """One polyline from a CSV of (x, y) vertices or a vector file (gpkg, shp, GeoJSON).

    Parameters
    ----------
    path : Path
        CSV file of (x, y) vertices, or vector file. Set in `model.barriers.barrier_line`.
    where : str
        Key named in the refusal. Set in `model.barriers.barrier_line`.
    crs : str | None
        CRS to which a vector file is reprojected, None to keep its coordinates. From `Given.site`
        or `Site.crs`.

    Returns
    -------
    object
        One shapely LineString.

    Raises
    ------
    ValueError
        When the file holds fewer than two points, no geometry, or not a single line.
    """
    from shapely.geometry import LineString
    from shapely.ops import linemerge

    if path.suffix.lower() == ".csv":
        import pandas as pd

        df = pd.read_csv(path)
        cols = {c.strip().lower(): c for c in df.columns}
        xcol = cols.get("x") or cols.get("lon") or cols.get("easting") or df.columns[0]
        ycol = cols.get("y") or cols.get("lat") or cols.get("northing") or df.columns[1]
        coords = [(float(x), float(y)) for x, y in zip(df[xcol], df[ycol], strict=False)]
        if len(coords) < 2:
            raise ValueError(f"{where} CSV '{path}' needs at least two (x, y) rows.")
        return LineString(coords)
    import geopandas as gpd

    gdf = gpd.read_file(str(path))
    if gdf.empty:
        raise ValueError(f"{where} '{path}' has no geometry.")
    if gdf.crs is not None and crs is not None:
        gdf = gdf.to_crs(crs)
    unioned = gdf.union_all()
    merged = linemerge(unioned) if unioned.geom_type == "MultiLineString" else unioned
    if isinstance(merged, LineString) and not merged.is_empty:
        return merged
    raise ValueError(
        f"{where} '{path}' resolves to a {merged.geom_type}, not a single LineString; "
        "provide one contiguous polyline."
    )


def barrier_line(
    options: BarrierOptions,
    folder: Path,
    *,
    where: str = "model.barriers",
    crs: str | None = None,
) -> object:
    """The trace of one barrier: inline points or the vector/CSV file `line` under `folder`.

    Parameters
    ----------
    options : BarrierOptions
        Table of the wall, with its `line`.
    folder : Path
        Folder that a file path of `line` is relative to. From `Given.folder` or `Prepared.call`.
    where : str, optional
        Key named in the refusal. Set in `model.lake_wall.mesh_lines`.
    crs : str | None, optional
        CRS of the site, to which a vector file is reprojected, None to keep its coordinates. From
        `Given.site` or `Site.crs`.

    Returns
    -------
    object
        Trace as a shapely LineString.

    Raises
    ------
    ValueError
        When there is no line or the file cannot give one.
    """
    from shapely.geometry import LineString

    line = options.line
    if isinstance(line, list):
        return LineString([(float(x), float(y)) for x, y in line])
    if isinstance(line, Path):
        return _read_trace(folder / line, where=f"{where}.line", crs=crs)
    raise ValueError(f"{where} has no line.")


# %% registry
TRAITS = {"flow_barriers": ("model.barriers", bool)}
