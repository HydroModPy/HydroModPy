"""Horizontal flow barriers of [flow.sinks_sources.flow_barriers], for the MF6 HFB package.

A barrier is a thin vertical wall along a polyline in the project CRS, given inline
(`line`) or as a vector file (`line_path`). In the MF6 HFB package (Langevin et al.
2017, mf6io.pdf) each stress-period row bars one cell face in one layer and carries
the hydraulic characteristic `hydchr` [1/T] of the wall, that is its conductivity K
over its thickness. The mesh step lays the `barriers` family faces on the line; the
Model holds one frozen `Barrier` per enabled entry: the barred (face, layer) rows
and the face hydchr, ordered along the line, layers ascending within a face.

The wall is a resistance in series with the face, so the hydchr written for a cut face
is the wall hydchr scaled by L_trace / sum(L_faces): a zigzag chain of faces is longer
than the straight trace it represents, and the scale keeps the total wall conductance
that of the trace.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hydromodpy.errors import ConfigError
from hydromodpy.grid import Grid, cell_polygons
from hydromodpy.mesh.cells import BarrierFace
from hydromodpy.model.column import Column
from hydromodpy.units import Length, to_si

if TYPE_CHECKING:
    from shapely.geometry import LineString


@dataclass(frozen=True)
class Barrier:
    """One flow barrier. One row per barred (face, layer): `cell_a` < `cell_b` are the two
    cells of the face, `layer` the barred layer, `hydchr` the face hydraulic
    characteristic in 1/s."""

    name: str
    cell_a: np.ndarray  # (n_rows,) int64
    cell_b: np.ndarray  # (n_rows,) int64
    layer: np.ndarray  # (n_rows,) int64
    hydchr: np.ndarray  # (n_rows,) float64, 1/s


def vertex_stations(line: LineString) -> np.ndarray:
    """Normalised cumulative arc-length station [0, 1] of each vertex of `line`."""
    coords = np.asarray(line.coords, dtype=float)[:, :2]
    seg = np.linalg.norm(np.diff(coords, axis=0), axis=1)
    cum = np.concatenate([[0.0], np.cumsum(seg)])
    total = float(cum[-1]) or 1.0
    return cum / total


def _interp_depth(s: float, depths: list[float], stations: np.ndarray) -> float:
    """The depth at normalised position `s`, interpolated between the per-vertex depths."""
    if len(depths) == 1:
        return float(depths[0])
    return float(np.interp(max(0.0, min(1.0, s)), stations, depths))


def trace_weight(faces: Sequence[BarrierFace], trace_length: float) -> tuple[float, float]:
    """(chain length, face weight) so the faces sum to the trace length.

    Each face hydchr is multiplied by L_trace / sum(L_faces); the weight never
    exceeds 1, a chain never shorter than the trace.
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
    crest_elevation: float | None,
    base_elevation: float | None,
) -> tuple[float, float]:
    """Top and foot elevations [m] of the barrier at one face.

    The crest is `crest_elevation`, else the higher cell top of the face; the foot is
    `base_elevation`, else the crest minus the depth at the face station.
    """
    if crest_elevation is None:
        barrier_top = max(float(top[face.cell_a]), float(top[face.cell_b]))
    else:
        barrier_top = float(crest_elevation)
    if base_elevation is not None:
        return barrier_top, float(base_elevation)
    return barrier_top, barrier_top - _interp_depth(face.s, depths, stations)


def _layer_interval(lay: int, cell: int, top: np.ndarray, botm: np.ndarray) -> tuple[float, float]:
    """(bottom, top) elevations [m] of one layer at one cell."""
    layer_top = float(top[cell]) if lay == 0 else float(botm[lay - 1, cell])
    return float(botm[lay, cell]), layer_top


def _nearest_active_layer_to_band(
    ca: int, cb: int, barrier_bottom: float, top: np.ndarray, inactive: np.ndarray, nlay: int
) -> int | None:
    """The layer active at both cells nearest the band, or None.

    A foot at or above the aquifer top seals from the top layer down, a foot under the
    aquifer seals from the bottom layer up.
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
    active there. When no interval cuts the band, the single nearest active layer is
    barred, so the wall stays a continuous fence.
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
    options: BarrierExtentOptions,
    column: Column,
) -> Barrier:
    """The `Barrier` rows of one wall from its cut `faces`.

    `stations` are the vertex stations of the trace the face stations `s` refer to,
    `trace_length` the length of the line inside the model footprint. `options` is the
    barrier or cutoff-wall section: it reads `depths`, `crest_elevation`,
    `base_elevation` and `effective_hydchr()`.
    """
    top = np.asarray(column.top, dtype=float).reshape(-1)
    botm = np.asarray(column.botm, dtype=float)
    inactive = np.asarray(column.idomain) <= 0
    nlay = int(botm.shape[0])
    depths = None if options.depths is None else [float(d) for d in options.depths]
    if options.base_elevation is None:
        n_vertices = int(stations.size)
        if depths is None or len(depths) not in (1, n_vertices):
            raise ConfigError(
                f"barrier '{name}': depths must have 1 value or one per line vertex "
                f"({n_vertices}).",
                code="E101",
            )
    _chain, weight = trace_weight(faces, trace_length)
    face_hydchr = options.effective_hydchr() * weight
    cell_a: list[int] = []
    cell_b: list[int] = []
    layer: list[int] = []
    hydchr: list[float] = []
    for face in faces:
        band = barrier_band(
            face, top, depths, stations, options.crest_elevation, options.base_elevation
        )
        layers, _missed = face_layers(face, band, top, botm, inactive, nlay)
        for lay in layers:
            cell_a.append(int(face.cell_a))
            cell_b.append(int(face.cell_b))
            layer.append(lay)
            hydchr.append(face_hydchr)
    return Barrier(
        name=name,
        cell_a=np.asarray(cell_a, dtype=np.int64),
        cell_b=np.asarray(cell_b, dtype=np.int64),
        layer=np.asarray(layer, dtype=np.int64),
        hydchr=np.asarray(hydchr, dtype=float),
    )


def barrier_rows(
    barriers: Sequence[tuple[str, object, BarrierOptions]],
    grid: Grid,
    column: Column,
) -> tuple[Barrier, ...]:
    """The rows of every enabled barrier, in the order of `barriers`.

    `barriers` holds `(id, line, options)` per entry of [flow.sinks_sources.flow_barriers];
    `line` is the trace `barrier_line` resolved. A barrier bars the interior faces its
    line crosses (or the `barriers` family faces the engine laid on it).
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
        if not options.enabled:
            continue
        faces = barrier_faces_from_line(grid, line, exact_faces=exact)
        if not faces:
            raise ConfigError(
                f"flow barrier '{name}': the line crosses no interior mesh face; check its "
                "CRS and that it lies inside the model extent.",
                code="E101",
            )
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


def _read_trace(path: Path, *, where: str, crs: str | None) -> object:
    """One polyline from a csv of x,y vertices or a vector file (gpkg, shp, GeoJSON)."""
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
        raise ValueError(f"{where} line_path '{path}' has no geometry.")
    if gdf.crs is not None and crs is not None:
        gdf = gdf.to_crs(crs)
    unioned = gdf.union_all()
    merged = linemerge(unioned) if unioned.geom_type == "MultiLineString" else unioned
    if isinstance(merged, LineString) and not merged.is_empty:
        return merged
    raise ValueError(
        f"{where} line_path '{path}' resolves to a {merged.geom_type}, not a single "
        "LineString; provide one contiguous polyline (a branching or multi-part trace is "
        "not supported)."
    )


def barrier_line(
    options: BarrierLineOptions,
    folder: Path,
    *,
    where: str = "flow.sinks_sources.flow_barriers",
    crs: str | None = None,
) -> object:
    """The trace of one barrier: the inline `line`, or the `line_path` file under `folder`.

    `folder` is the project folder, already resolved to an absolute path; `crs` reprojects
    a vector file that carries another CRS. The returned line goes to the mesh step as a
    `(id, line)` pair of `MeshInputs.barriers` and to `barrier_rows` with the options.
    """
    from shapely.geometry import LineString

    if options.line:
        return LineString([(float(x), float(y)) for x, y in options.line])
    if options.line_path is not None:
        return _read_trace(folder / options.line_path, where=f"{where}.line_path", crs=crs)
    raise ValueError(f"{where} has neither auto, line, nor line_path.")


class BarrierLineOptions(BaseModel):
    """The trace and resistance shared by a [flow.sinks_sources.flow_barriers.<id>] entry
    and the [.cutoff_wall] of a lake: a polyline, and a hydraulic characteristic `hydchr`
    [1/T] given directly or as a conductivity `k` over a `thickness`."""

    model_config = ConfigDict(extra="forbid")
    auto: bool = Field(
        False, description="Derive the trace at bind time (a lake cutoff wall only)."
    )
    line: list[tuple[float, float]] | None = Field(
        None, description="Inline trace vertices [(x, y), ...], in m."
    )
    line_path: Path | None = Field(
        None, description="Trace file under the project folder: a vector polyline or a csv."
    )
    hydchr: float | None = Field(
        None, ge=0.0, description="Hydraulic characteristic in `hydchr_unit`; 0 is watertight."
    )
    hydchr_unit: str = Field("1/s", description="Unit of hydchr (1/T).")
    k: float | None = Field(None, gt=0.0, description="Wall conductivity in `k_unit`.")
    k_unit: str = Field("m/s", description="Unit of k (L/T).")
    thickness: float | None = Field(None, gt=0.0, description="Wall thickness in `thickness_unit`.")
    thickness_unit: str = Field("m", description="Unit of thickness (L).")

    @field_validator("hydchr_unit")
    @classmethod
    def _hydchr_unit_is_inverse_time(cls, value: str) -> str:
        to_si(1.0, value, "inverse_time")
        return value

    @field_validator("k_unit")
    @classmethod
    def _k_unit_is_velocity(cls, value: str) -> str:
        to_si(1.0, value, "velocity")
        return value

    @field_validator("thickness_unit")
    @classmethod
    def _thickness_unit_is_length(cls, value: str) -> str:
        to_si(1.0, value, "length")
        return value

    @field_validator("line")
    @classmethod
    def _line_needs_two_vertices(cls, value: list[tuple[float, float]] | None):
        if value is not None and len(value) < 2:
            raise ValueError("flow barrier line needs at least two vertices.")
        return value

    @model_validator(mode="after")
    def _one_geometry_source(self) -> BarrierLineOptions:
        if self.auto:
            if self.line is not None or self.line_path is not None:
                raise ValueError(
                    "flow barrier auto derives the trace; do not also set line or line_path."
                )
            return self
        if (self.line is None) == (self.line_path is None):
            raise ValueError(
                "flow barrier needs exactly one geometry source: set auto, line (inline "
                "coordinates), or line_path (a vector file)."
            )
        return self

    @model_validator(mode="after")
    def _one_resistance_source(self) -> BarrierLineOptions:
        if self.hydchr is not None:
            if self.k is not None or self.thickness is not None:
                raise ValueError(
                    "flow barrier resistance is over-specified: set hydchr alone, or k and "
                    "thickness (without hydchr), not a mix."
                )
            return self
        if self.k is None or self.thickness is None:
            raise ValueError(
                "flow barrier needs a resistance source: set hydchr, or both k and thickness."
            )
        return self

    def effective_hydchr(self) -> float:
        """The hydraulic characteristic in 1/s: `hydchr` converted, or k / thickness."""
        if self.hydchr is not None:
            return float(to_si(self.hydchr, self.hydchr_unit, "inverse_time"))
        k_si = float(to_si(self.k, self.k_unit, "velocity"))
        thickness_si = float(to_si(self.thickness, self.thickness_unit, "length"))
        return k_si / thickness_si


class BarrierExtentOptions(BarrierLineOptions):
    """The vertical extent of a barrier wall, shared by [flow.sinks_sources.flow_barriers.<id>]
    and the [.cutoff_wall] of a lake: `depths` below the crest, or an absolute
    `base_elevation`; `crest_elevation` overrides the cell top as the wall crest."""

    depths: list[float] | None = Field(
        None,
        min_length=1,
        description="Depths below the top (or crest), in m; one value or one per trace vertex.",
    )
    crest_elevation: Length | None = Field(
        None,
        description="Absolute crest elevation, in m; defaults to the higher cell top of the face.",
    )
    base_elevation: Length | None = Field(
        None, description="Absolute foot elevation, in m; exclusive with depths."
    )

    @field_validator("depths")
    @classmethod
    def _depths_positive(cls, value: list[float] | None) -> list[float] | None:
        if value is not None and any(d <= 0.0 for d in value):
            raise ValueError("wall depths must be positive (metres below the top or crest).")
        return value

    @model_validator(mode="after")
    def _one_vertical_extent(self) -> BarrierExtentOptions:
        if (self.depths is None) == (self.base_elevation is None):
            raise ValueError(
                "wall needs exactly one vertical extent: set depths (below the top / crest) or "
                "base_elevation (an absolute floor), not both and not neither."
            )
        return self


class BarrierOptions(BarrierExtentOptions):
    """[flow.sinks_sources.flow_barriers.<id>] one flow barrier on a polyline."""

    enabled: bool = Field(..., description="true builds the barrier, false builds nothing.")


def has_flow_barriers(section: Mapping[str, BarrierOptions]) -> bool:
    """The `flow_barriers` trait: at least one enabled barrier in the table."""
    return any(options.enabled for options in section.values())


TRAITS = {"flow_barriers": ("flow.sinks_sources.flow_barriers", has_flow_barriers)}
