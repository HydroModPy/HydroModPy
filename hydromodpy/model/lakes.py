"""[flow.sinks_sources.lakes.<id>]: the options of one lake, and the `Lake` records.

A lake is a footprint polygon from [data.lake_geometry], an optional bed carve
from [data.lake_bathymetry] reconciled to [data.lake_abacus], a bed leakance, an
initial stage, outlets (weir, manning, specified) and dated forcings. The cells,
the carved bed and the mask are computed by `lake_cells.py` and `lake_bed.py`.

Public build names (called from `model.build`; full arguments in each docstring):
`lake_records(lakes, grid, column, cells_by_lake, abacus, *, time, folder, beds,
sealed_faces, series_values, coverage_policy, chd_cells)` builds every enabled lake
as a frozen `Lake` (column after carving and mask, cells of `lake_cells_of_lakes`,
abacus of `data.lakes.lake_abacus`, `LakeBed` records, wall pairs of
`lake_wall.sealed_pairs`, per-period SI series from the loaded chronicles);
`lake_connections`, `lake_table`, `lake_outlets`, `lake_forcings` and
`spillway_seeds` build one piece each.

v2: model/sinks_sources/lake.py, model/sinks_sources/flow_barrier.py (CutoffWallConfig),
solver/modflow6/builders/lake.py, _lake_outlets.py, lake_outflow.py.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.grid import Grid, edge_ids, geometry, neighbours
from hydromodpy.model.column import Column, top_active_layer
from hydromodpy.model.dated import (
    ConstantForcing,
    DatedForcing,
    PiecewiseForcing,
    SeasonalForcing,
    period_values,
)
from hydromodpy.time import TimeAxis
from hydromodpy.units import Length, parse, read_si, to_si

if TYPE_CHECKING:
    from hydromodpy.model.lake_bed import LakeBed

FORCING_KINDS = {
    "rainfall": "velocity",
    "evaporation": "velocity",
    "runoff": "discharge",
    "inflow": "discharge",
    "withdrawal": "discharge",
}
"""Each lake forcing and the unit kind it is read in."""

SIGN_CONVENTION = {
    "rainfall": "the rate that falls on the lake",
    "evaporation": "the largest rate that evaporates from the lake",
    "runoff": "the rate that runs off into the lake",
    "inflow": "the rate that flows into the lake",
    "withdrawal": "the largest rate taken out of the lake",
}
"""What each lake forcing means to the solver, which reads it as zero or more."""


def _declared_values(forcing: object) -> list[float]:
    """The values a forcing declares in the file, before any csv is read (v2 rule)."""
    if isinstance(forcing, ConstantForcing):
        value = forcing.value
        return [parse(value)[0] if isinstance(value, str) else float(value)]
    if isinstance(forcing, SeasonalForcing):
        mapping = forcing.by_month or forcing.by_season or {}
        return [float(value) for value in mapping.values()]
    if isinstance(forcing, PiecewiseForcing):
        return [v for seg in forcing.segments for v in _declared_values(seg.forcing)]
    return []


def forcing_sign_refusal(keyword: str, value: float, where: str = "") -> str:
    """The v2 message that refuses a negative lake forcing."""
    location = f" ({where})" if where else ""
    return (
        f"Lake {keyword} = {value:g}{location} is negative. MODFLOW 6 LAK reads "
        f"{keyword.upper()} as {SIGN_CONVENTION[keyword]}, zero or more, "
        f"and stops on a negative value. Write {keyword} as a positive rate."
    )


class OutletMoverOptions(BaseModel):
    """[.outlets.mover] the receiver of a controlled outlet transfer."""

    model_config = ConfigDict(extra="forbid")
    lake: int | None = Field(None, ge=1, description="Receiving lake number, 1-based.")
    reach: int | None = Field(None, ge=1, description="Receiving reach number, 1-based.")
    to_downstream_reach: bool = Field(False, description="Auto-resolve the reach at the dam foot.")
    discharge_xy: tuple[float, float] | None = Field(
        None, description="Explicit spillway discharge point [x, y], in m."
    )
    mvrtype: Literal["FACTOR", "UPTO", "EXCESS", "THRESHOLD"] = Field(
        "FACTOR",
        description="How much of the outlet flow moves: a share, a cap, the excess, a threshold.",
    )
    value: float = Field(
        1.0, ge=0.0, description="Amount of the rule: a share in [0, 1] or a rate in m3/s."
    )

    @model_validator(mode="after")
    def _one_receiver(self) -> OutletMoverOptions:
        if (self.lake is not None) + (self.reach is not None) + self.to_downstream_reach != 1:
            raise ValueError(
                "flow.sinks_sources.lakes outlet mover needs exactly one of lake, reach, "
                "or to_downstream_reach"
            )
        if self.mvrtype == "FACTOR" and not 0.0 <= self.value <= 1.0:
            raise ValueError(
                "flow.sinks_sources.lakes outlet mover value must be in [0, 1] for a "
                "FACTOR transfer"
            )
        return self


class OutletOptions(BaseModel):
    """[.outlets] one outlet of a lake: a weir, a manning channel, or a specified rate."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["WEIR", "MANNING", "SPECIFIED"] = Field(description="The outlet type.")
    invert: Length | None = Field(None, description="Crest or channel-bed elevation, in m.")
    width: Length | None = Field(None, description="Crest or channel width, in m.")
    rough: float | None = Field(None, gt=0.0, description="Manning n of the outlet channel.")
    slope: float | None = Field(
        None, gt=0.0, description="Bed slope of the outlet channel, in m/m."
    )
    rate: float | None = Field(None, description="Specified rate, in m3/s, positive enters.")
    forcing: DatedForcing | None = Field(None, description="Release schedule instead of rate.")
    lakeout: int = Field(0, ge=0, description="Receiving lake number, 1-based; 0 leaves the model.")
    mover: OutletMoverOptions | None = Field(
        None, description="Controlled transfer of the outlet flow."
    )

    _rate = field_validator("rate", mode="before")(
        lambda v: None if v is None else read_si(v, "discharge")
    )

    @model_validator(mode="after")
    def _of_its_kind(self) -> OutletOptions:
        need = {
            "WEIR": ("invert", "width"),
            "MANNING": ("invert", "width", "rough", "slope"),
            "SPECIFIED": (),
        }[self.kind]
        for name in ("invert", "width", "rough", "slope"):
            if (name in need) != (getattr(self, name) is not None):
                raise ValueError(
                    f"flow.sinks_sources.lakes outlet {self.kind} takes exactly "
                    f"{list(need)}, and no other of invert, width, rough, slope"
                )
        if self.kind == "SPECIFIED":
            if self.rate is None and self.forcing is None:
                raise ValueError(
                    "flow.sinks_sources.lakes outlet 'SPECIFIED' requires either rate or forcing"
                )
            if self.rate is not None and self.forcing is not None:
                raise ValueError(
                    "flow.sinks_sources.lakes outlet rate and forcing are mutually exclusive"
                )
        return self


class BedReconstructionOptions(BaseModel):
    """[.bed_reconstruction] the carve of the real bed from bathymetry into the column."""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = Field(description="Whether the bed is carved. Required.")
    reconcile_to_abacus: bool = Field(True, description="Re-map the bed to the abacus hypsometry.")
    dynamic_area: bool = Field(
        False, description="Active-littoral carve: the cells stay active, top = bed."
    )
    exposed_band_runoff: bool = Field(
        False, description="Shed the exposed-band runoff to the lake."
    )
    bank_seepage: bool = Field(
        True, description="Also emit bank connections on a marnage footprint."
    )
    min_thickness: float = Field(
        0.5, gt=0.0, description="Least layer thickness kept by the re-grade, in m."
    )
    min_pixels: int = Field(
        1, ge=1, description="Least bathymetry pixels inside a cell for the zonal mean."
    )

    @model_validator(mode="after")
    def _band_needs_littoral(self) -> BedReconstructionOptions:
        if self.exposed_band_runoff and not self.dynamic_area:
            raise ValueError(
                "flow.sinks_sources.lakes.bed_reconstruction.exposed_band_runoff requires "
                "dynamic_area = true (the exposed band only exists with the active-littoral carve)"
            )
        return self


class CutoffWallOptions(BaseModel):
    """[.cutoff_wall] the dam wall laid on the lake shore."""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = Field(description="Whether this wall is built. Required.")
    auto: bool = Field(
        False, description="Derive the trace from the footprint and the catchment outlet."
    )
    line: list[tuple[float, float]] | None = Field(
        None, description="Inline trace vertices [(x, y), ...], in m."
    )
    line_path: Path | None = Field(
        None, description="Trace file: a vector polyline or a csv of x, y vertices."
    )
    depths: list[float] | None = Field(
        None, description="Depths below the crest, in m; one value or one per vertex."
    )
    crest_elevation: Length | None = Field(None, description="Absolute crest elevation, in m.")
    base_elevation: Length | None = Field(
        None, description="Absolute foot elevation, in m; xor depths."
    )
    hydchr: float | None = Field(
        None, ge=0.0, description="Wall hydraulic characteristic, in hydchr_unit."
    )
    hydchr_unit: str = Field("1/s", description="Unit of hydchr, an inverse time.")
    k: float | None = Field(
        None, gt=0.0, description="Wall conductivity, in k_unit, with thickness."
    )
    k_unit: str = Field("m/s", description="Unit of k, a velocity.")
    thickness: float | None = Field(None, gt=0.0, description="Wall thickness, in thickness_unit.")
    thickness_unit: str = Field("m", description="Unit of thickness, a length.")
    snap_tolerance: float = Field(
        50.0, ge=0.0, description="Largest gap closed between the trace and the shore, in m."
    )

    @field_validator("hydchr_unit")
    @classmethod
    def _per_time(cls, value: str) -> str:
        to_si(1.0, value, "inverse_time")
        return value

    @field_validator("k_unit")
    @classmethod
    def _per_length_time(cls, value: str) -> str:
        to_si(1.0, value, "velocity")
        return value

    @field_validator("thickness_unit")
    @classmethod
    def _per_length(cls, value: str) -> str:
        to_si(1.0, value, "length")
        return value

    @field_validator("line")
    @classmethod
    def _two_vertices(cls, value: object) -> object:
        if value is not None and len(value) < 2:
            raise ValueError("flow barrier line needs at least two vertices.")
        return value

    @field_validator("depths")
    @classmethod
    def _positive(cls, value: list[float] | None) -> list[float] | None:
        if value is not None and any(d <= 0.0 for d in value):
            raise ValueError("flow barrier depths must be positive (metres below the top).")
        return value

    @model_validator(mode="after")
    def _extent_geometry_resistance(self) -> CutoffWallOptions:
        if (self.depths is None) == (self.base_elevation is None):
            raise ValueError(
                "flow barrier needs exactly one vertical extent: set depths (below the top / "
                "crest) or base_elevation (an absolute floor), not both and not neither."
            )
        if self.auto:
            if self.line is not None or self.line_path is not None:
                raise ValueError(
                    "flow barrier auto derives the trace; do not also set line or line_path."
                )
        elif (self.line is None) == (self.line_path is None):
            raise ValueError(
                "flow barrier needs exactly one geometry source: set auto, line (inline "
                "coordinates), or line_path (a vector file)."
            )
        if self.hydchr is not None:
            if self.k is not None or self.thickness is not None:
                raise ValueError(
                    "flow barrier resistance is over-specified: set hydchr alone, or k and "
                    "thickness (without hydchr), not a mix."
                )
        elif not (self.k is not None and self.thickness is not None):
            raise ValueError(
                "flow barrier needs a resistance source: set hydchr, or both k and thickness."
            )
        return self


def bedleak_per_second(options: LakeOptions) -> float:
    """The bed leakance of a lake in 1/s."""
    return float(to_si(options.bedleak, options.bedleak_unit, "inverse_time"))


class LakeOptions(BaseModel):
    """[flow.sinks_sources.lakes.<id>] one lake."""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = Field(description="Whether this lake is built. Required.")
    bedleak: float = Field(..., ge=0.0, description="Bed leakance, in bedleak_unit.")
    bedleak_unit: str = Field("1/s", description="Unit of bedleak.")
    initial_stage: Length = Field(..., description="Stage at the start of the run, in m.")
    steady_stage_hold: bool = Field(False, description="Hold the stage on steady periods.")
    occupied_layers: int = Field(1, ge=1, description="Top layers the lake occupies.")
    fill_enclosed_cells: bool = Field(False, description="Also claim enclosed cells.")
    surfdep: Length | None = Field(None, ge=0.0, description="Surface depression depth, in m.")
    bed_reconstruction: BedReconstructionOptions | None = Field(
        None, description="Optional bed carve."
    )
    outlets: list[OutletOptions] = Field(default_factory=list, description="The outlets.")
    cutoff_wall: CutoffWallOptions | None = Field(None, description="Optional dam wall.")
    rainfall: DatedForcing | None = Field(None, description="Rainfall on the lake, in m/s.")
    evaporation: DatedForcing | None = Field(None, description="Evaporation, in m/s.")
    runoff: DatedForcing | None = Field(None, description="Runoff into the lake, in m3/s.")
    inflow: DatedForcing | None = Field(None, description="Other inflow, in m3/s.")
    withdrawal: DatedForcing | None = Field(None, description="Withdrawal, in m3/s, positive.")

    @field_validator("bedleak_unit")
    @classmethod
    def _per_time(cls, value: str) -> str:
        to_si(1.0, value, "inverse_time")
        return value

    @field_validator("outlets", mode="before")
    @classmethod
    def _coerce_outlets(cls, value: object) -> object:
        if value is None:
            return []
        if isinstance(value, Mapping):
            return [value]
        return value

    @model_validator(mode="after")
    def _routing_and_forcings(self) -> LakeOptions:
        for outlet in self.outlets:
            if outlet.lakeout > 0 and outlet.mover is not None:
                raise ValueError(
                    "flow.sinks_sources.lakes outlet sets both lakeout and mover; "
                    "keep lakeout = 0 when a mover is declared"
                )
        for keyword, kind in FORCING_KINDS.items():
            forcing = getattr(self, keyword)
            if forcing is not None and forcing.units is not None:
                try:
                    to_si(1.0, forcing.units, kind)
                except ValueError as exc:
                    raise ValueError(f"flow.sinks_sources.lakes.{keyword}: {exc}") from None
            for value in _declared_values(forcing):
                if value < 0.0:
                    raise ValueError(forcing_sign_refusal(keyword, value))
        return self


# --- the Lake record -----------------------------------------------------------

_MIN_BANK_THICKNESS_M = 1.0e-3
"""Thinnest lake band a bank connection must face (v2 _MIN_BANK_THICKNESS_M)."""

_SAME_CREST_TOLERANCE_M = 1e-3
"""Two reciprocal WEIR crests closer than this (m) are the same crest."""


@dataclass(frozen=True)
class Outlet:
    """`index` is the global outlet number (lakes in table order, then each lake's outlets), `lake` the 0-based lake index, `receiver` the direct destination (-1 external, else the 0-based lake index). A mover outlet carries `mover_receiver` ("lake"/"reach"), `mover_id` (0-based, -1 when `to_downstream_reach` leaves the reach to the stream step), `mover_type` and `mover_value`."""

    index: int
    lake: int
    kind: str
    invert: float
    width: float
    rough: float
    slope: float
    receiver: int
    rate: float | None = None
    forcing: DatedForcing | None = None
    mover_receiver: str | None = None
    mover_id: int | None = None
    mover_type: str = "FACTOR"
    mover_value: float = 1.0


@dataclass(frozen=True)
class Lake:
    """`cells` are the lake cell ids, ascending. The connections are one array per row field: `conn_layer`/`conn_cell` the aquifer cell (layer, cell2d), `conn_kind` VERTICAL or HORIZONTAL, `conn_bedleak` in 1/s, `conn_belev`, `conn_telev`, `conn_len`, `conn_width` in m; VERTICAL rows carry zeros for the last four. The table is stage (m), volume (m3), sarea (m2), sorted by stage. `forcings` maps each declared keyword to its per-period SI values, (nper,); the managed inflow and withdrawal are zero on the steady periods."""

    id: str
    cells: np.ndarray  # (n,) int64
    conn_layer: np.ndarray  # (m,) int64
    conn_cell: np.ndarray  # (m,) int64
    conn_kind: np.ndarray  # (m,) "VERTICAL" | "HORIZONTAL"
    conn_bedleak: np.ndarray  # (m,) float64, 1/s
    conn_belev: np.ndarray  # (m,) float64
    conn_telev: np.ndarray  # (m,) float64
    conn_len: np.ndarray  # (m,) float64
    conn_width: np.ndarray  # (m,) float64
    table_stage: np.ndarray  # (k,) float64
    table_volume: np.ndarray  # (k,) float64
    table_sarea: np.ndarray  # (k,) float64
    start_stage: float  # m
    surfdep: float | None  # m; the solver takes the max over the lakes, default 0.1
    outlets: tuple[Outlet, ...]
    forcings: dict[str, np.ndarray]  # keyword -> (nper,) SI
    steady_hold: bool


def _cell_faces(grid: Grid, cell: int) -> list[tuple[int, int, int, float]]:
    """The interior faces of one cell in vertex order, (neighbour, node_a, node_b, length)."""
    geo = geometry(grid)
    row = geo.padded[cell]
    nodes = row[row >= 0].astype(np.int64)
    following = np.roll(nodes, -1)
    keep = nodes != following
    node_a = np.minimum(nodes, following)[keep]
    node_b = np.maximum(nodes, following)[keep]
    edges = edge_ids(grid, node_a, node_b)
    pairs = geo.edge_cells[edges]
    nbrs = np.where(pairs[:, 0] == cell, pairs[:, 1], pairs[:, 0])
    return [
        (int(nb), int(a), int(b), float(length))
        for nb, a, b, length in zip(nbrs, node_a, node_b, geo.edge_length[edges], strict=True)
        if nb >= 0
    ]


def point_to_segment_distance(point: np.ndarray, seg_a: np.ndarray, seg_b: np.ndarray) -> float:
    """The perpendicular distance from a point to a segment's supporting line."""
    ab = seg_b - seg_a
    length_sq = float(ab[0] ** 2 + ab[1] ** 2)
    if length_sq == 0.0:
        return float(np.hypot(point[0] - seg_a[0], point[1] - seg_a[1]))
    ap = point - seg_a
    cross = float(ab[0] * ap[1] - ab[1] * ap[0])
    return abs(cross) / float(np.sqrt(length_sq))


def _first_active_layer_below(
    idomain: np.ndarray, cell_id: int, occupied_layers: int, nlay: int
) -> int | None:
    """The first active layer below the lake's occupied layers, or None."""
    for lay in range(occupied_layers, nlay):
        if int(idomain[lay, cell_id]) > 0:
            return lay
    return None


def lake_connections(
    grid: Grid,
    column: Column,
    *,
    lake_index: int,
    lake_id: str,
    cells: Sequence[int],
    bedleak: float,
    occupied_layers: int = 1,
    occupied_layers_by_cell: Mapping[int, int] | None = None,
    dynamic_area: bool = False,
    bank_seepage: bool = True,
    sealed_faces: Collection[tuple[int, int]] | None = None,
) -> tuple[np.ndarray, ...]:
    """Per lake cell in ascending id: one VERTICAL row to the first active layer below the occupied cap (fixed area) or on the top active layer (marnage), then, with bank seepage, one HORIZONTAL row per layer and shared face to an active non-lake neighbour facing the lake band by more than 1 mm; a wall-barred face carries no row. v2: builders/lake.py build_lake_connectiondata."""
    if float(bedleak) < 0.0:
        raise SolverError(
            f"flow.sinks_sources.lakes bedleak must be >= 0, got {bedleak}.", code="E405"
        )
    lake_set = {int(c) for c in cells}
    if not lake_set:
        raise ConfigError("build_lake_connectiondata requires at least one lake cell.", code="E101")
    idomain = column.idomain
    top = np.asarray(column.top, dtype=float)
    botm = np.asarray(column.botm, dtype=float)
    nlay = int(botm.shape[0])
    vertices = np.asarray(grid.vertices, dtype=float)
    centroids = np.asarray(grid.centres, dtype=float)
    top_active = top_active_layer(idomain)
    sealed_pairs = set(sealed_faces or ())

    def _occ(cid: int) -> int:
        if occupied_layers_by_cell is not None:
            return int(occupied_layers_by_cell.get(int(cid), occupied_layers))
        return int(occupied_layers)

    def _behind_wall(cid: int, neighbour: int) -> bool:
        return (min(cid, neighbour), max(cid, neighbour)) in sealed_pairs

    rows: list[tuple[int, int, str, float, float, float, float, float]] = []

    def _horizontal_rows(cid: int, lake_top: float, lake_bottom: float) -> None:
        for lay in range(nlay):
            for neighbour, node_a, node_b, width in _cell_faces(grid, cid):
                if width <= 0.0 or neighbour in lake_set or int(idomain[lay, neighbour]) <= 0:
                    continue
                cell_top = float(top[neighbour]) if lay == 0 else float(botm[lay - 1, neighbour])
                if dynamic_area:
                    belev = max(float(botm[lay, neighbour]), lake_top)
                    telev = min(cell_top, float(top[neighbour]))
                else:
                    belev = max(float(botm[lay, neighbour]), lake_bottom)
                    telev = min(cell_top, lake_top)
                if telev - belev <= _MIN_BANK_THICKNESS_M:
                    continue
                if _behind_wall(cid, neighbour):
                    continue
                connlen = point_to_segment_distance(
                    centroids[neighbour], vertices[node_a], vertices[node_b]
                )
                if connlen <= 0.0:
                    continue
                rows.append(
                    (
                        lay,
                        neighbour,
                        "HORIZONTAL",
                        float(bedleak),
                        float(belev),
                        float(telev),
                        float(connlen),
                        float(width),
                    )
                )

    for cid in sorted(lake_set):
        occ_c = _occ(cid)
        lake_top = float(top[cid])
        lake_bottom = float(botm[occ_c - 1, cid])
        if dynamic_area:
            if int(top_active[cid]) < 0:
                raise SolverError(
                    f"Lake {int(lake_index)} (marnage): column {int(cid)} has no active "
                    "layer, so its bed connection has no cell. Keep the lake polygon "
                    "inside the active domain.",
                    code="E405",
                )
            vertical = (int(top_active[cid]), cid)
        else:
            below_layer = _first_active_layer_below(idomain, cid, occ_c, nlay)
            vertical = None if below_layer is None else (int(below_layer), cid)
        if vertical is not None:
            rows.append((vertical[0], vertical[1], "VERTICAL", float(bedleak), 0.0, 0.0, 0.0, 0.0))
        if (not dynamic_area) or bank_seepage:
            _horizontal_rows(cid, lake_top, lake_bottom)

    if not rows:
        raise SolverError(
            "Lake has no aquifer connection: every neighbour is inactive or another "
            "lake cell. Check the lake footprint and the active domain.",
            code="E405",
        )
    return (
        np.asarray([r[0] for r in rows], dtype=np.int64),
        np.asarray([r[1] for r in rows], dtype=np.int64),
        np.asarray([r[2] for r in rows], dtype="<U10"),
        np.asarray([r[3] for r in rows], dtype=float),
        np.asarray([r[4] for r in rows], dtype=float),
        np.asarray([r[5] for r in rows], dtype=float),
        np.asarray([r[6] for r in rows], dtype=float),
        np.asarray([r[7] for r in rows], dtype=float),
    )


def _abacus_rows(lake_id: str, abacus: object) -> list[tuple[float, float, float]]:
    """One abacus as (stage, volume, sarea) rows (v2 _abacus_rows)."""
    where = f"flow.sinks_sources.lakes.{lake_id}.abacus"
    if abacus is None:
        raise ConfigError(
            f"{where} is required to build the LAK stage-volume-area table.", code="E101"
        )
    if isinstance(abacus, Mapping):
        stage = np.asarray(abacus["stage"], dtype=float).ravel()
        volume = np.asarray(abacus["volume"], dtype=float).ravel()
        sarea = np.asarray(abacus["sarea"], dtype=float).ravel()
        if not (stage.size == volume.size == sarea.size):
            raise ConfigError(
                f"{where} stage, volume and sarea columns must have the same length.", code="E101"
            )
        return [
            (float(s), float(v), float(a)) for s, v, a in zip(stage, volume, sarea, strict=True)
        ]
    if not isinstance(abacus, Sequence):
        raise ConfigError(
            f"{where} must be a mapping of stage/volume/sarea columns or a sequence of "
            "(stage, volume, sarea) rows.",
            code="E101",
        )
    rows = []
    for entry in abacus:
        triple = tuple(float(x) for x in entry)
        if len(triple) != 3:
            raise ConfigError(f"{where} rows must be (stage, volume, sarea).", code="E101")
        rows.append((triple[0], triple[1], triple[2]))
    return rows


def lake_table(lake_id: str, abacus: object) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """The (stage, volume, sarea) arrays of one lake, sorted by stage (v2 build_lake_table)."""
    where = f"flow.sinks_sources.lakes.{lake_id}.abacus"
    rows = _abacus_rows(lake_id, abacus)
    if len(rows) < 2:
        raise ConfigError(
            f"{where} needs at least two rows to bracket the stage range.", code="E101"
        )
    rows.sort(key=lambda r: r[0])
    table: list[tuple[float, float, float]] = []
    prev_stage = prev_volume = prev_sarea = None
    for stage, volume, sarea in rows:
        if prev_stage is not None and stage <= prev_stage:
            raise ConfigError(
                f"{where} stage must be strictly increasing; got {stage} after {prev_stage}.",
                code="E101",
            )
        if volume < 0.0 or sarea < 0.0:
            raise ConfigError(
                f"{where} volume and sarea must be >= 0; got volume={volume}, sarea={sarea}.",
                code="E101",
            )
        if prev_volume is not None and volume <= prev_volume:
            raise ConfigError(
                f"{where} volume must strictly increase with stage (the lake package rejects equal "
                f"volumes); got {volume} after {prev_volume}. Drop dead-storage rows of "
                "equal volume below the bed.",
                code="E101",
            )
        if prev_sarea is not None and sarea < prev_sarea:
            raise ConfigError(
                f"{where} surface area must not decrease with stage; got {sarea} after {prev_sarea}.",
                code="E101",
            )
        table.append((float(stage), float(volume), float(sarea)))
        prev_stage, prev_volume, prev_sarea = stage, volume, sarea
    stage, volume, sarea = np.asarray(table, dtype=float).T
    return stage, volume, sarea


def _resolve_lakeout(
    lake_id: str, outlet: OutletOptions, lake_index_by_id: Mapping[str, int]
) -> int:
    """The config 1-based `lakeout` as receiver index: -1 external, else 0-based."""
    value = int(outlet.lakeout)
    if value < 0:
        raise ConfigError(
            f"flow.sinks_sources.lakes.{lake_id} outlet lakeout must be >= 0 (0 = external "
            f"boundary); got {value}.",
            code="E101",
        )
    if value == 0:
        return -1
    nlakes = len(lake_index_by_id)
    if value > nlakes:
        raise ConfigError(
            f"flow.sinks_sources.lakes.{lake_id} outlet lakeout={value} has no matching "
            f"downstream lake ({nlakes} lakes declared).",
            code="E101",
        )
    if value == lake_index_by_id[lake_id] + 1:
        raise ConfigError(
            f"flow.sinks_sources.lakes.{lake_id} outlet lakeout={value} routes the lake to itself.",
            code="E101",
        )
    return value - 1


def _outlet_geometry(
    lake_id: str, kind: str, outlet: OutletOptions
) -> tuple[float, float, float, float]:
    """(invert, width, rough, slope) of one outlet; SPECIFIED carries no geometry."""
    if kind == "SPECIFIED":
        return 0.0, 0.0, 0.0, 0.0
    if outlet.invert is None:
        raise ConfigError(
            f"flow.sinks_sources.lakes.{lake_id} outlet '{kind}' requires an invert "
            "(crest / channel-bottom elevation).",
            code="E101",
        )
    if outlet.width is None:
        raise ConfigError(
            f"flow.sinks_sources.lakes.{lake_id} outlet '{kind}' requires a width.", code="E101"
        )
    if kind == "MANNING":
        if outlet.rough is None or float(outlet.rough) <= 0.0:
            raise ConfigError(
                f"flow.sinks_sources.lakes.{lake_id} MANNING outlet requires a positive rough (Manning n).",
                code="E101",
            )
        if outlet.slope is None or float(outlet.slope) <= 0.0:
            raise ConfigError(
                f"flow.sinks_sources.lakes.{lake_id} MANNING outlet requires a positive slope.",
                code="E101",
            )
        return float(outlet.invert), float(outlet.width), float(outlet.rough), float(outlet.slope)
    return float(outlet.invert), float(outlet.width), 0.0, 0.0


def _mover_fields(
    lake_id: str, outlet: OutletOptions, lake_index: int, lake_count: int
) -> tuple[str | None, int | None, str, float]:
    """The mover of one outlet as (receiver kind, 0-based id, type, value)."""
    mover = outlet.mover
    if mover is None:
        return None, None, "FACTOR", 1.0
    if mover.to_downstream_reach:
        return "reach", -1, mover.mvrtype, float(mover.value)
    if mover.reach is not None:
        value = int(mover.reach)
        if value < 1:
            raise ConfigError(
                f"flow.sinks_sources.lakes.{lake_id} outlet mover reach must be >= 1 "
                f"(1-based downstream reach); got {mover.reach}.",
                code="E101",
            )
        return "reach", value - 1, mover.mvrtype, float(mover.value)
    value = int(mover.lake) if mover.lake is not None else 0
    if value < 1:
        raise ConfigError(
            f"flow.sinks_sources.lakes.{lake_id} outlet mover lake must be >= 1 (1-based "
            f"downstream lake); got {value}.",
            code="E101",
        )
    if value > lake_count:
        raise ConfigError(
            f"flow.sinks_sources.lakes.{lake_id} outlet mover lake={value} has no matching "
            f"downstream lake ({lake_count} lakes declared).",
            code="E101",
        )
    if value - 1 == lake_index:
        raise ConfigError(
            f"flow.sinks_sources.lakes.{lake_id} outlet mover lake={value} moves its outflow "
            "back into itself: the water would circulate with no exit. Name the downstream lake.",
            code="E101",
        )
    return "lake", value - 1, mover.mvrtype, float(mover.value)


def lake_outlets(lakes: Mapping[str, LakeOptions]) -> tuple[Outlet, ...]:
    """The outlets of the enabled lakes, in table order then outlet order (v2 build_lake_outlets)."""
    lake_index_by_id = {lake_id: idx for idx, lake_id in enumerate(lakes)}
    lake_count = len(lakes)
    out: list[Outlet] = []
    for lake_index, (lake_id, options) in enumerate(lakes.items()):
        for outlet in options.outlets:
            receiver = _resolve_lakeout(lake_id, outlet, lake_index_by_id)
            invert, width, rough, slope = _outlet_geometry(lake_id, outlet.kind, outlet)
            mover_receiver, mover_id, mover_type, mover_value = _mover_fields(
                lake_id, outlet, lake_index, lake_count
            )
            out.append(
                Outlet(
                    index=len(out),
                    lake=lake_index,
                    kind=outlet.kind,
                    invert=invert,
                    width=width,
                    rough=rough,
                    slope=slope,
                    receiver=receiver,
                    rate=None if outlet.rate is None else float(outlet.rate),
                    forcing=outlet.forcing,
                    mover_receiver=mover_receiver,
                    mover_id=mover_id,
                    mover_type=mover_type,
                    mover_value=mover_value,
                )
            )
    _refuse_reciprocal_weirs(out, list(lakes))
    return tuple(out)


def _refuse_reciprocal_weirs(outlets: Sequence[Outlet], lake_ids: Sequence[str]) -> None:
    """Refuse two WEIR outlets that spill into each other over the same crest (v2 rule)."""

    def name(index: int) -> str:
        return lake_ids[index] if 0 <= index < len(lake_ids) else f"lake{index}"

    weirs = [o for o in outlets if o.kind == "WEIR" and o.receiver >= 0]
    for position, first in enumerate(weirs):
        for second in weirs[position + 1 :]:
            if (
                first.lake == second.receiver
                and first.receiver == second.lake
                and abs(first.invert - second.invert) <= _SAME_CREST_TOLERANCE_M
            ):
                raise ConfigError(
                    "Reciprocal WEIR outlets with the same crest: "
                    f"outlet {first.index} of lake '{name(first.lake)}' spills into lake "
                    f"'{name(first.receiver)}' and outlet {second.index} of lake "
                    f"'{name(second.lake)}' spills back, both at invert {first.invert:.3f} m. "
                    "The lake package would circulate water around the pair above the crest instead of "
                    "routing it. Keep one of the two outlets, or give them different crests.",
                    code="E101",
                )


_MANAGED_FORCINGS = ("inflow", "withdrawal")
"""Managed transfers, zeroed on the steady spin-up periods (v2 _MANAGED_FORCINGS)."""


def lake_forcings(
    options: LakeOptions,
    lake_id: str,
    time: TimeAxis,
    folder: Path,
    *,
    series_values: Mapping[str, Sequence[float]] | None = None,
    coverage_policy: str = "error",
) -> dict[str, np.ndarray]:
    """A TOML forcing is resolved by `dated.period_values`; a loaded series (`series_values`, SI per period) is used when the TOML declares none. A negative resolved value is refused; the managed inflow and withdrawal are zero on the steady periods. v2: builders/_lake_outlets.py."""
    out: dict[str, np.ndarray] = {}
    for keyword, kind in FORCING_KINDS.items():
        forcing = getattr(options, keyword)
        label = f"flow.sinks_sources.lakes.{lake_id}.{keyword}"
        if forcing is not None:
            values = period_values(
                forcing, time, kind, folder, coverage_policy=coverage_policy, label=label
            )
        elif series_values is not None and keyword in series_values:
            values = np.asarray(series_values[keyword], dtype=float)
        else:
            continue
        for kper, value in enumerate(values):
            if value < 0.0:
                raise SolverError(
                    forcing_sign_refusal(
                        keyword, float(value), where=f"{label}, period {kper + 1}, in SI units"
                    ),
                    code="E405",
                )
        if keyword in _MANAGED_FORCINGS:
            steady = np.asarray(time.steady, dtype=bool)
            mask = np.zeros(values.size, dtype=bool)
            n = min(mask.size, steady.size)
            mask[:n] = steady[:n]
            values = np.where(mask, 0.0, values)
        out[keyword] = np.asarray(values, dtype=float)
    return out


def _downstream_spillway_ref(
    options: LakeOptions, outlet_xy: tuple[float, float] | None
) -> tuple[float, float] | None:
    """The dam-foot reference point of a lake with an auto spillway, else None."""
    for outlet in options.outlets:
        mover = outlet.mover
        if mover is not None and mover.to_downstream_reach:
            if mover.discharge_xy is not None:
                return (float(mover.discharge_xy[0]), float(mover.discharge_xy[1]))
            return outlet_xy
    return None


def spillway_seeds(
    grid: Grid,
    column: Column,
    cells_by_lake: Mapping[str, Sequence[int]],
    lakes: Mapping[str, LakeOptions],
    wall_lines: Mapping[str, object] | None = None,
    outlet_xy: tuple[float, float] | None = None,
) -> dict[str, int]:
    """The seed is the lowest-`top` active non-lake neighbour of the lake cell nearest the discharge point, restricted to the cells downstream of the wall when the lake has one. v2: builders/lake_outflow.py resolve_spillway_seed_cells."""
    from hydromodpy.model.lake_cells import downstream_of_wall

    seeds: dict[str, int] = {}
    centroids = np.asarray(grid.centres, dtype=float)
    top = np.asarray(column.top, dtype=float).reshape(-1)
    active0 = top_active_layer(column.idomain) >= 0
    all_lake_cells = {int(c) for cells in cells_by_lake.values() for c in cells}
    for lake_id, options in lakes.items():
        ref = _downstream_spillway_ref(options, outlet_xy)
        if ref is None:
            continue
        ox, oy = ref
        cells = [int(c) for c in cells_by_lake.get(lake_id, [])]
        wall = (wall_lines or {}).get(lake_id)
        below = (
            None
            if wall is None or getattr(wall, "is_empty", True)
            else downstream_of_wall(wall, centroids)
        )

        def foot_cells(cell: int, below=below) -> list[int]:
            return [
                int(nb)
                for nb in neighbours(grid, cell)
                if int(nb) not in all_lake_cells
                and bool(active0[nb])
                and (below is None or bool(below[nb]))
            ]

        shore = [c for c in cells if foot_cells(c)]
        if not shore:
            if below is not None and cells:
                raise ConfigError(
                    f"flow.sinks_sources.lakes.{lake_id} spillway to_downstream_reach found "
                    "no active cell downstream of the cutoff wall on the lake shore, so the "
                    "dam foot cannot be placed below the wall. Check the wall trace and its "
                    "orientation (lake on its left).",
                    code="E101",
                )
            continue
        dam = min(shore, key=lambda c: float(np.hypot(centroids[c][0] - ox, centroids[c][1] - oy)))
        seeds[lake_id] = int(min(foot_cells(dam), key=lambda c: float(top[c])))
    return seeds


def _refuse_chd_connections(
    lake_id: str,
    conn_layer: np.ndarray,
    conn_cell: np.ndarray,
    chd_cells: Collection[tuple[int, int]],
) -> None:
    """Refuse a lake connected to a constant-head cell (v2 _refuse_chd_connections)."""
    hit = sorted(
        {(int(lay), int(c)) for lay, c in zip(conn_layer, conn_cell, strict=True)} & set(chd_cells)
    )
    if hit:
        raise SolverError(
            f"flow.sinks_sources.lakes.{lake_id} connects to {len(hit)} CHD cell(s) "
            f"(first (layer, cell): {hit[0]}). A lake must not touch a constant-head "
            "cell; move the CHD boundary or the lake polygon.",
            code="E405",
        )


def lake_records(
    lakes: Mapping[str, LakeOptions],
    grid: Grid,
    column: Column,
    cells_by_lake: Mapping[str, Sequence[int]],
    abacus: Mapping[str, Mapping[str, list[float]]],
    *,
    time: TimeAxis,
    folder: Path,
    beds: Mapping[str, LakeBed] | None = None,
    sealed_faces: Mapping[str, Collection[tuple[int, int]]] | None = None,
    series_values: Mapping[str, Mapping[str, Sequence[float]]] | None = None,
    coverage_policy: str = "error",
    chd_cells: Collection[tuple[int, int]] | None = None,
) -> tuple[Lake, ...]:
    """`column` is the column after the bed carving and the lake mask, `cells_by_lake` the cells of `lake_cells_of_lakes`, `abacus` the loaded columns of `data.lakes.lake_abacus`, `beds` the `LakeBed` records of the carve, `sealed_faces` the wall pairs of `lake_wall.sealed_pairs`, `series_values` the per-lake per-keyword per-period SI values from the loaded chronicles, `chd_cells` the (layer, cell) pairs of a constant-head boundary. See the module docstring."""
    active = {lake_id: options for lake_id, options in lakes.items() if options.enabled}
    all_outlets = lake_outlets(active)
    records: list[Lake] = []
    for lake_index, (lake_id, options) in enumerate(active.items()):
        cells = sorted(int(c) for c in cells_by_lake.get(lake_id, ()))
        if not cells:
            raise ConfigError(
                f"flow.sinks_sources.lakes.{lake_id} resolved to no grid cell; check the "
                "lake polygon extent.",
                code="E101",
            )
        bed = (beds or {}).get(lake_id)
        bed_cfg = options.bed_reconstruction
        arrays = lake_connections(
            grid,
            column,
            lake_index=lake_index,
            lake_id=lake_id,
            cells=cells,
            bedleak=bedleak_per_second(options),
            occupied_layers=max(1, int(options.occupied_layers or 1)),
            occupied_layers_by_cell=None if bed is None else bed.occupied_by_cell,
            dynamic_area=bool(bed_cfg is not None and bed_cfg.dynamic_area),
            bank_seepage=bool(bed_cfg is None or bed_cfg.bank_seepage),
            sealed_faces=(sealed_faces or {}).get(lake_id),
        )
        if chd_cells:
            _refuse_chd_connections(lake_id, arrays[0], arrays[1], chd_cells)
        stage, volume, sarea = lake_table(lake_id, abacus.get(lake_id))
        start_stage = (
            float(options.initial_stage) if options.initial_stage is not None else float(stage[0])
        )
        records.append(
            Lake(
                id=lake_id,
                cells=np.asarray(cells, dtype=np.int64),
                conn_layer=arrays[0],
                conn_cell=arrays[1],
                conn_kind=arrays[2],
                conn_bedleak=arrays[3],
                conn_belev=arrays[4],
                conn_telev=arrays[5],
                conn_len=arrays[6],
                conn_width=arrays[7],
                table_stage=stage,
                table_volume=volume,
                table_sarea=sarea,
                start_stage=start_stage,
                surfdep=None if options.surfdep is None else float(options.surfdep),
                outlets=tuple(o for o in all_outlets if o.lake == lake_index),
                forcings=lake_forcings(
                    options,
                    lake_id,
                    time,
                    folder,
                    series_values=(series_values or {}).get(lake_id),
                    coverage_policy=coverage_policy,
                ),
                steady_hold=bool(options.steady_stage_hold),
            )
        )
    return tuple(records)


TRAITS = {
    "lake": (
        "flow.sinks_sources",
        lambda ss: any(o.enabled for o in ss.lakes.values()),
    ),
    "cutoff_wall": (
        "flow.sinks_sources",
        lambda ss: any(o.enabled and o.cutoff_wall is not None for o in ss.lakes.values()),
    ),
}
