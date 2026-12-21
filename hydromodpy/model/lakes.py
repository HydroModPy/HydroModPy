"""[flow.sinks_sources.lakes.<id>]: the options of one lake, and the `Lake` records.

A lake is a footprint polygon from [data.lakes.lake_geometry], an optional bed carve
from [data.lakes.lake_bathymetry] reconciled to [data.lakes.lake_abacus], a bed
leakance, an initial stage, outlets (weir, manning, specified) and dated forcings. The
cells, the carved bed and the mask are computed by `lake_cells.py` and `lake_bed.py`.

The records go to the MF6 LAK package (Langevin et al. 2017, mf6io.pdf). One lake row
of CONNECTIONDATA connects the lake to one aquifer cell, either VERTICAL through the
bed (`bedleak` in 1/T) or HORIZONTAL through the bank, with the connection band
`belev`-`telev` and the flow length `connlen` and width `connwidth` in m. The stage-
volume-area table, the outlets, the rainfall, evaporation, runoff, inflow and
withdrawal forcings are the other LAK inputs.
"""

from __future__ import annotations

import warnings
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NamedTuple

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.grid import Grid, edge_ids, geometry, neighbours
from hydromodpy.model.barriers import BarrierExtentOptions
from hydromodpy.model.column import Column, top_active_layer
from hydromodpy.model.dated import (
    ConstantForcing,
    DatedForcing,
    PiecewiseForcing,
    SeasonalForcing,
    period_values,
)
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.lakes import lake_catchments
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
"""Each lake forcing and the unit kind it is read in: a flux per area or a discharge."""

MANAGED_FORCINGS = ("inflow", "withdrawal")
"""Managed transfers, zeroed on the steady spin-up periods."""

MIN_BANK_THICKNESS_M = 1.0e-3
"""Thinnest lake band a bank connection must face, in m; below it the band is zero."""

SAME_CREST_TOLERANCE_M = 1e-3
"""Two reciprocal WEIR crests closer than this, in m, are the same crest."""


def _declared_values(forcing: object) -> list[float]:
    """The values a forcing declares in the file, before any csv is read."""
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
    """The refusal of a negative lake forcing: LAK reads it as zero or more."""
    location = f" ({where})" if where else ""
    return (
        f"Lake {keyword} = {value:g}{location} is negative; the LAK package reads "
        f"{keyword} as a rate that is zero or more. Write {keyword} as a positive rate."
    )


# --- the Lake record -----------------------------------------------------------


@dataclass(frozen=True)
class Outlet:
    """One lake outlet. `index` is the global outlet number (lakes in table order, then
    each lake's outlets), `lake` the 0-based lake index, `receiver` the direct
    destination (-1 external, else the 0-based lake index). A mover outlet carries
    `mover_receiver` ("lake"/"reach"), `mover_id` (0-based, -1 when
    `to_downstream_reach` leaves the reach to the stream step), `mover_type` and
    `mover_value`."""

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
    """One lake of the model. `cells` are the lake cell ids, ascending. The connections
    are one array per CONNECTIONDATA row field: `conn_layer`/`conn_cell` the aquifer
    cell (layer, cell2d), `conn_kind` VERTICAL or HORIZONTAL, `conn_bedleak` in 1/s,
    `conn_belev`, `conn_telev`, `conn_len`, `conn_width` in m; VERTICAL rows carry zeros
    for the last four. The table is stage (m), volume (m3), sarea (m2), sorted by
    stage. `forcings` maps each declared or loaded keyword to its per-period SI values, (nper,);
    the managed inflow and withdrawal are zero on the steady periods. `band_runoff_rate` is
    the overland runoff of the catchment in m/s, (nper,), that the emerged bed sheds to the
    pool at each step on top of `forcings["runoff"]`; None when the lake does not ask it."""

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
    band_runoff_rate: np.ndarray | None = None  # (nper,) m/s, `exposed_band_runoff`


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


class LakeConnections(NamedTuple):
    """The CONNECTIONDATA rows of one lake, one array per row field, in row order:
    `conn_layer`/`conn_cell` the aquifer cell (layer, cell2d), `conn_kind` VERTICAL or
    HORIZONTAL, `conn_bedleak` in 1/s, `conn_belev`/`conn_telev` the connection band in m,
    `conn_len`/`conn_width` the flow length and face width in m (zeros on VERTICAL rows)."""

    conn_layer: np.ndarray  # (m,) int64
    conn_cell: np.ndarray  # (m,) int64
    conn_kind: np.ndarray  # (m,) "VERTICAL" | "HORIZONTAL"
    conn_bedleak: np.ndarray  # (m,) float64, 1/s
    conn_belev: np.ndarray  # (m,) float64, m
    conn_telev: np.ndarray  # (m,) float64, m
    conn_len: np.ndarray  # (m,) float64, m
    conn_width: np.ndarray  # (m,) float64, m


def _vertical_connection(
    idomain: np.ndarray,
    cell_id: int,
    occupied_layers: int,
    *,
    dynamic_area: bool,
    lake_index: int,
) -> tuple[int, int] | None:
    """The (layer, cell) of the bed row of one lake cell, or None when there is none.

    Fixed-area carve: the first active layer below the occupied cap. Marnage carve: the
    top active layer, whose top is the carved bed.
    """
    nlay = int(idomain.shape[0])
    if dynamic_area:
        top_active = top_active_layer(idomain)
        if int(top_active[cell_id]) < 0:
            raise SolverError(
                f"Lake {int(lake_index)} (marnage): column {int(cell_id)} has no active "
                "layer, so its bed connection has no cell. Keep the lake polygon "
                "inside the active domain.",
                code="E405",
            )
        return int(top_active[cell_id]), int(cell_id)
    below = _first_active_layer_below(idomain, cell_id, occupied_layers, nlay)
    return None if below is None else (int(below), int(cell_id))


def _horizontal_rows(
    grid: Grid,
    idomain: np.ndarray,
    top: np.ndarray,
    botm: np.ndarray,
    *,
    cell_id: int,
    lake_cells: set[int],
    lake_top: float,
    lake_bottom: float,
    bedleak: float,
    dynamic_area: bool,
    sealed_pairs: set[tuple[int, int]],
) -> list[tuple[int, int, str, float, float, float, float, float]]:
    """One HORIZONTAL bank row per layer and shared face of one lake cell, to an active
    non-lake neighbour whose band facing the lake is thicker than MIN_BANK_THICKNESS_M.

    Each row carries the band `belev`-`telev`, the flow length `connlen` (neighbour centre
    to the face) and the face width `connwidth`; a wall-barred face carries no row.
    """
    nlay = int(botm.shape[0])
    vertices = np.asarray(grid.vertices, dtype=float)
    centroids = np.asarray(grid.centres, dtype=float)
    rows: list[tuple[int, int, str, float, float, float, float, float]] = []
    for lay in range(nlay):
        for neighbour, node_a, node_b, width in _cell_faces(grid, cell_id):
            if width <= 0.0 or neighbour in lake_cells or int(idomain[lay, neighbour]) <= 0:
                continue
            cell_top = float(top[neighbour]) if lay == 0 else float(botm[lay - 1, neighbour])
            if dynamic_area:
                belev = max(float(botm[lay, neighbour]), lake_top)
                telev = min(cell_top, float(top[neighbour]))
            else:
                belev = max(float(botm[lay, neighbour]), lake_bottom)
                telev = min(cell_top, lake_top)
            if telev - belev <= MIN_BANK_THICKNESS_M:
                continue
            if (min(cell_id, neighbour), max(cell_id, neighbour)) in sealed_pairs:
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
    return rows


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
) -> LakeConnections:
    """The CONNECTIONDATA rows of one lake, one per aquifer cell it touches.

    Per lake cell in ascending id: one VERTICAL row (fixed area) or on the top active
    layer (marnage), then, with bank seepage, the HORIZONTAL rows of `_horizontal_rows`.
    """
    if float(bedleak) < 0.0:
        raise SolverError(
            f"flow.sinks_sources.lakes bedleak must be >= 0, got {bedleak}.", code="E405"
        )
    lake_cells = {int(c) for c in cells}
    if not lake_cells:
        raise ConfigError("lake_connections requires at least one lake cell.", code="E101")
    idomain = column.idomain
    top = np.asarray(column.top, dtype=float)
    botm = np.asarray(column.botm, dtype=float)
    sealed_pairs = set(sealed_faces or ())
    rows: list[tuple[int, int, str, float, float, float, float, float]] = []
    for cid in sorted(lake_cells):
        if occupied_layers_by_cell is not None:
            occ = int(occupied_layers_by_cell.get(cid, occupied_layers))
        else:
            occ = int(occupied_layers)
        lake_top = float(top[cid])
        lake_bottom = float(botm[occ - 1, cid])
        vertical = _vertical_connection(
            idomain, cid, occ, dynamic_area=dynamic_area, lake_index=lake_index
        )
        if vertical is not None:
            rows.append((vertical[0], vertical[1], "VERTICAL", float(bedleak), 0.0, 0.0, 0.0, 0.0))
        if (not dynamic_area) or bank_seepage:
            rows += _horizontal_rows(
                grid,
                idomain,
                top,
                botm,
                cell_id=cid,
                lake_cells=lake_cells,
                lake_top=lake_top,
                lake_bottom=lake_bottom,
                bedleak=float(bedleak),
                dynamic_area=dynamic_area,
                sealed_pairs=sealed_pairs,
            )
    if not rows:
        raise SolverError(
            "Lake has no aquifer connection: every neighbour is inactive or another "
            "lake cell. Check the lake footprint and the active domain.",
            code="E405",
        )
    return LakeConnections(
        conn_layer=np.asarray([r[0] for r in rows], dtype=np.int64),
        conn_cell=np.asarray([r[1] for r in rows], dtype=np.int64),
        conn_kind=np.asarray([r[2] for r in rows], dtype="<U10"),
        conn_bedleak=np.asarray([r[3] for r in rows], dtype=float),
        conn_belev=np.asarray([r[4] for r in rows], dtype=float),
        conn_telev=np.asarray([r[5] for r in rows], dtype=float),
        conn_len=np.asarray([r[6] for r in rows], dtype=float),
        conn_width=np.asarray([r[7] for r in rows], dtype=float),
    )


def _abacus_rows(lake_id: str, abacus: object) -> list[tuple[float, float, float]]:
    """One abacus as (stage, volume, sarea) rows."""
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
    """The (stage, volume, sarea) arrays of one lake, sorted by stage.

    The LAK package brackets the stage in this table, so the stage must strictly
    increase, the volume must strictly increase (equal volumes are rejected) and the
    surface area must not decrease.
    """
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
                f"{where} volume must strictly increase with stage (equal volumes are "
                f"rejected); got {volume} after {prev_volume}. Drop dead-storage rows.",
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


def _outlet_geometry(outlet: OutletOptions) -> tuple[float, float, float, float]:
    """(invert, width, rough, slope) of one outlet; SPECIFIED and WEIR carry no channel.

    The section validator already refuses a missing or non-positive field of the kind.
    """
    if outlet.kind == "SPECIFIED":
        return 0.0, 0.0, 0.0, 0.0
    if outlet.kind == "MANNING":
        return (
            float(outlet.invert),
            float(outlet.width),
            float(outlet.rough),
            float(outlet.slope),
        )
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
        return "reach", int(mover.reach) - 1, mover.mvrtype, float(mover.value)
    value = int(mover.lake)
    if value > lake_count:
        raise ConfigError(
            f"flow.sinks_sources.lakes.{lake_id} outlet mover lake={value} has no matching "
            f"downstream lake ({lake_count} lakes declared).",
            code="E101",
        )
    if value - 1 == lake_index:
        raise ConfigError(
            f"flow.sinks_sources.lakes.{lake_id} outlet mover lake={value} moves its outflow "
            "back into itself; name the downstream lake.",
            code="E101",
        )
    return "lake", value - 1, mover.mvrtype, float(mover.value)


def lake_outlets(lakes: Mapping[str, LakeOptions]) -> tuple[Outlet, ...]:
    """The outlets of the enabled lakes, in table order then outlet order."""
    lake_index_by_id = {lake_id: idx for idx, lake_id in enumerate(lakes)}
    lake_count = len(lakes)
    out: list[Outlet] = []
    for lake_index, (lake_id, options) in enumerate(lakes.items()):
        for outlet in options.outlets:
            receiver = _resolve_lakeout(lake_id, outlet, lake_index_by_id)
            invert, width, rough, slope = _outlet_geometry(outlet)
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
    """Refuse two WEIR outlets that spill into each other over the same crest."""

    def name(index: int) -> str:
        return lake_ids[index] if 0 <= index < len(lake_ids) else f"lake{index}"

    weirs = [o for o in outlets if o.kind == "WEIR" and o.receiver >= 0]
    for position, first in enumerate(weirs):
        for second in weirs[position + 1 :]:
            if (
                first.lake == second.receiver
                and first.receiver == second.lake
                and abs(first.invert - second.invert) <= SAME_CREST_TOLERANCE_M
            ):
                raise ConfigError(
                    f"Reciprocal WEIR outlets with the same crest: outlet {first.index} of lake "
                    f"'{name(first.lake)}' spills into '{name(first.receiver)}' and outlet "
                    f"{second.index} of '{name(second.lake)}' spills back at invert "
                    f"{first.invert:.3f} m; keep one outlet or give them different crests.",
                    code="E101",
                )


def lake_forcings(
    options: LakeOptions,
    lake_id: str,
    time: TimeAxis,
    folder: Path,
    *,
    series_values: Mapping[str, Sequence[float]] | None = None,
    coverage_policy: str = "error",
) -> dict[str, np.ndarray]:
    """The per-period SI values of each declared lake forcing, (nper,) per keyword.

    A TOML forcing is resolved by `dated.period_values`; a loaded series
    (`series_values`, SI per period) is used when the TOML declares none. A negative
    resolved value is refused; the managed inflow and withdrawal are zero on the steady
    periods.
    """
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
        if keyword in MANAGED_FORCINGS:
            steady = np.asarray(time.steady, dtype=bool)
            mask = np.zeros(values.size, dtype=bool)
            n = min(mask.size, steady.size)
            mask[:n] = steady[:n]
            values = np.where(mask, 0.0, values)
        out[keyword] = np.asarray(values, dtype=float)
    return out


def lake_runoff_areas(
    lake_ids: Sequence[str],
    land_area: float,
    pointer: Raster | None,
    polygons: Mapping[str, object],
    watershed: object | None,
) -> dict[str, float]:
    """The area in m2 whose overland runoff each lake takes when no stream routes it.

    `land_area` is the basin without its lakes. A lone lake takes it whole. Several lakes
    each take the ground whose D8 path meets them first, scaled down when these areas
    exceed `land_area`, so the runoff is never counted twice. Without a D8 pointer or a
    polygon per lake, `land_area` is split evenly.
    """
    if len(lake_ids) == 1:
        return {lake_ids[0]: land_area}
    if pointer is None or any(lake_id not in polygons for lake_id in lake_ids):
        warnings.warn(
            "no D8 pointer or polygon to give each lake its drainage area: the basin runoff "
            f"is split evenly between {len(lake_ids)} lakes",
            UserWarning,
            stacklevel=2,
        )
        return dict.fromkeys(lake_ids, land_area / len(lake_ids))
    areas = lake_catchments(pointer, {i: polygons[i] for i in lake_ids}, [watershed])
    total = sum(areas.values())
    scale = land_area / total if total > land_area else 1.0
    return {lake_id: area * scale for lake_id, area in areas.items()}


def catchment_lake_series(
    lake_ids: Sequence[str],
    rainfall: np.ndarray | None,
    evaporation: np.ndarray | None,
    runoff_rate: np.ndarray | None,
    runoff_areas: Mapping[str, float],
) -> dict[str, dict[str, np.ndarray]]:
    """The forcings the climate of the catchment gives each lake, (nper,) in SI.

    Rainfall and potential evaporation are rates in m/s on the lake surface. Runoff is
    `runoff_rate` (m/s) times the area of the lake in `runoff_areas` (m2), in m3/s; a lake
    with no area there gets no direct runoff.
    """
    out: dict[str, dict[str, np.ndarray]] = {}
    for lake_id in lake_ids:
        series = {"rainfall": rainfall, "evaporation": evaporation}
        if runoff_rate is not None and lake_id in runoff_areas:
            series["runoff"] = runoff_rate * runoff_areas[lake_id]
        out[lake_id] = {k: v for k, v in series.items() if v is not None}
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
    """The dam-foot seed cell of each lake with an auto spillway: the lowest-`top` active
    non-lake neighbour of the lake cell nearest the discharge point, restricted to the
    cells downstream of the wall when the lake has one."""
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
                    "no active cell downstream of the wall on the lake shore; check the "
                    "wall trace and its orientation (lake on its left).",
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
    """Refuse a lake connected to a constant-head cell."""
    hit = sorted(
        {(int(lay), int(c)) for lay, c in zip(conn_layer, conn_cell, strict=True)} & set(chd_cells)
    )
    if hit:
        raise SolverError(
            f"flow.sinks_sources.lakes.{lake_id} connects to {len(hit)} CHD cell(s) (first "
            f"{hit[0]}); a lake must not touch a constant-head cell: move the CHD boundary "
            "or the lake polygon.",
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
    runoff_rate: np.ndarray | None = None,
) -> tuple[Lake, ...]:
    """Build every enabled lake as a frozen `Lake`.

    `column` is the column after the bed carving and the lake mask, `cells_by_lake` the
    cells of `lake_cells_of_lakes`, `abacus` the loaded columns of
    `data.lakes.lake_abacus`, `beds` the `LakeBed` records of the carve, `sealed_faces`
    the wall pairs of `lake_wall.sealed_pairs`, `series_values` the per-lake per-keyword
    per-period SI values from the loaded chronicles and climate, `chd_cells` the (layer, cell)
    pairs of a constant-head boundary, `runoff_rate` the overland runoff of the
    catchment per period in m/s, read by the lakes with `exposed_band_runoff`.
    """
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
        conn = lake_connections(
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
            _refuse_chd_connections(lake_id, conn.conn_layer, conn.conn_cell, chd_cells)
        stage, volume, sarea = lake_table(lake_id, abacus.get(lake_id))
        start_stage = (
            float(options.initial_stage) if options.initial_stage is not None else float(stage[0])
        )
        band = bool(bed is not None and bed.marnage and bed_cfg.exposed_band_runoff)
        if band and runoff_rate is None:
            raise ConfigError(
                f"flow.sinks_sources.lakes.{lake_id} sets exposed_band_runoff but the run has "
                'no catchment runoff; add "runoff" to data.types or set it to false.',
                code="E101",
            )
        records.append(
            Lake(
                id=lake_id,
                cells=np.asarray(cells, dtype=np.int64),
                conn_layer=conn.conn_layer,
                conn_cell=conn.conn_cell,
                conn_kind=conn.conn_kind,
                conn_bedleak=conn.conn_bedleak,
                conn_belev=conn.conn_belev,
                conn_telev=conn.conn_telev,
                conn_len=conn.conn_len,
                conn_width=conn.conn_width,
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
                band_runoff_rate=runoff_rate if band else None,
            )
        )
    return tuple(records)


# --- the options of [flow.sinks_sources.lakes.<id>] ---------------------------------


def bedleak_per_second(options: LakeOptions) -> float:
    """The bed leakance of a lake in 1/s."""
    return float(to_si(options.bedleak, options.bedleak_unit, "inverse_time"))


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
        False,
        description="At each step, add the catchment runoff of the emerged bed to the lake "
        "(needs a runoff source and a solver run as a library).",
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


class CutoffWallOptions(BarrierExtentOptions):
    """[.cutoff_wall] the dam wall laid on the lake shore."""

    enabled: bool = Field(description="Whether this wall is built. Required.")
    snap_tolerance: float = Field(
        50.0, ge=0.0, description="Largest gap closed between the trace and the shore, in m."
    )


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
