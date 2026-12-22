"""[model.lakes.<name>]: options of one lake, and the frozen `Lake` records.

A lake takes its footprint polygon from `[data] lake_geometry`, optional bed carving from
`[data] lake_bathymetry` reconciled to `[data] lake_abacus`, a bed leakance `bed_leakance`
[1/s], an initial stage [m], hydraulic outlets (weir, Manning channel, specified release)
and `Series` forcings. Cells, carved bed and mask live in `lake_cells.py` and `lake_bed.py`.

Each `Lake` holds one row per aquifer cell connection: VERTICAL through the bed or
HORIZONTAL through the bank (band `belev`-`telev`, flow length `connlen`, face width
`connwidth` in m), the stage-volume-area table, outlets, and per-period SI forcings
(Langevin et al. 2017, mf6io.pdf, LAK package).
"""

from __future__ import annotations

import warnings
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, NamedTuple

import numpy as np
from pydantic import Field, field_validator, model_validator

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.grid import Grid, edge_ids, geometry, neighbours
from hydromodpy.model.barriers import Leakance, WallOptions
from hydromodpy.model.boundaries import check_series
from hydromodpy.model.column import Column, top_active_layer
from hydromodpy.model.dated import RateSeries, Series, period_values
from hydromodpy.model.streams_options import TransferRule, transfer_amount
from hydromodpy.options import Options
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.lakes import lake_catchments
from hydromodpy.time import TimeAxis
from hydromodpy.units import Length

if TYPE_CHECKING:
    from shapely.geometry import LineString

    from hydromodpy.model.lake_bed import LakeBed

FORCING_KINDS = {
    "rainfall": "velocity",
    "evaporation": "velocity",
    "runoff": "discharge",
    "inflow": "discharge",
    "withdrawal": "discharge",
}
"""Each lake forcing and its unit kind: flux per unit surface or volumetric discharge."""

MANAGED_FORCINGS = ("inflow", "withdrawal")
"""Managed transfers, zeroed on steady spin-up periods."""

MIN_BANK_THICKNESS_M = 1.0e-3
"""Thinnest lake band a bank connection must face, in m; below it the band is empty."""

SAME_CREST_TOLERANCE_M = 1e-3
"""Two reciprocal weir crests closer than this, in m, are the same crest."""


# --- the Lake record -----------------------------------------------------------


@dataclass(frozen=True)
class Outlet:
    """One lake outlet.

    `index` is the global outlet number (lakes in table order, then the outlets of each),
    `lake` the 0-based lake index, `receiver` the direct destination (-1 leaves the model,
    else a 0-based lake index). A mover outlet carries `mover_receiver` ("lake"/"reach"),
    `mover_id` (0-based, -1 when `downstream_reach` leaves the reach to the stream step),
    `mover_type` and `mover_value`. The discharge of a SPECIFIED outlet is a series of its
    lake, `Lake.forcings[release_key(index)]`.
    """

    index: int
    lake: int
    kind: str
    invert: float
    width: float
    rough: float
    slope: float
    receiver: int
    mover_receiver: str | None = None
    mover_id: int | None = None
    mover_type: str = "FACTOR"
    mover_value: float = 1.0


@dataclass(frozen=True)
class Lake:
    """One lake of the Model, in SI.

    `cells` are the lake cell ids, ascending. The connections are one array per row field,
    described by `LakeConnections`. The table is stage (m), volume (m3) and surface area
    (m2), sorted by stage. `forcings` holds every series of the lake, (nper,): each declared
    or loaded forcing, in m/s on the lake surface or in m3/s (inflow and withdrawal are zero
    on the steady periods), and the discharge of each specified outlet under `release_key`,
    in m3/s, positive into the lake. `band_runoff_rate` is the overland runoff of the catchment in m/s,
    (nper,), that the emerged bed sheds to the pool at each step on top of
    `forcings["runoff"]`; None when the lake does not ask for it.
    """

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
    surfdep: float | None  # m; the solver takes the max over lakes, default 0.1
    outlets: tuple[Outlet, ...]
    forcings: dict[str, np.ndarray]  # keyword -> (nper,) SI
    steady_hold: bool
    band_runoff_rate: np.ndarray | None = None  # (nper,) m/s, `exposed_band_runoff`


def _cell_faces(grid: Grid, cell: int) -> list[tuple[int, int, int, float]]:
    """Interior faces of one cell in vertex order: (neighbour, node_a, node_b, length)."""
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
    """Perpendicular distance from `point` to the supporting line of segment `(seg_a, seg_b)`."""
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
    """First active layer below the lake's occupied cap, or None."""
    for lay in range(occupied_layers, nlay):
        if int(idomain[lay, cell_id]) > 0:
            return lay
    return None


class LakeConnections(NamedTuple):
    """Aquifer connection rows of one lake, one array per field, in row order (SI)."""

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
    """(layer, cell) of the bed row of one lake cell, or None when none exists.

    Fixed-area carve: first active layer below the occupied cap. Dynamic-area carve:
    top active layer, whose top is the carved bed.
    """
    nlay = int(idomain.shape[0])
    if dynamic_area:
        top_active = top_active_layer(idomain)
        if int(top_active[cell_id]) < 0:
            raise SolverError(
                f"Lake {int(lake_index)} (moving shore): column {int(cell_id)} has no active layer; "
                "keep the lake polygon inside the active domain.",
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
    """HORIZONTAL bank rows for one lake cell to active non-lake neighbours.

    Emits one row per layer and shared face whose vertical overlap exceeds
    `MIN_BANK_THICKNESS_M`, skipping faces sealed by a cutoff wall.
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
    """All aquifer connection rows of one lake, in ascending lake-cell order.

    Per lake cell: one VERTICAL bed row, then (unless disabled on a dynamic-area bed) the
    HORIZONTAL bank rows to active non-lake neighbours.
    """
    if float(bedleak) < 0.0:
        raise SolverError(f"model.lakes bed_leakance must be >= 0, got {bedleak}.", code="E405")
    lake_cells = {int(c) for c in cells}
    if not lake_cells:
        raise ConfigError("lake_connections requires at least one lake cell.", code="E101")
    idomain = column.idomain
    top = np.asarray(column.top, dtype=float)
    botm = np.asarray(column.botm, dtype=float)
    sealed_pairs = set(sealed_faces or ())
    rows: list[tuple[int, int, str, float, float, float, float, float]] = []
    for cid in sorted(lake_cells):
        occ = (
            int(occupied_layers_by_cell.get(cid, occupied_layers))
            if occupied_layers_by_cell is not None
            else int(occupied_layers)
        )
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
            "Lake has no aquifer connection: every neighbour is inactive or another lake cell; "
            "check the lake footprint and active domain.",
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
    """One abacus as `(stage, volume, sarea)` rows."""
    where = f"model.lakes.{lake_id}.abacus"
    if abacus is None:
        raise ConfigError(f"{where} is required; declare [data] lake_abacus.", code="E101")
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
            f"{where} must be a mapping of stage/volume/sarea columns or (stage, volume, sarea) rows.",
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
    """Sorted `(stage, volume, sarea)` arrays of one lake: stage & volume strictly rising, area non-decreasing."""
    where = f"model.lakes.{lake_id}.abacus"
    rows = _abacus_rows(lake_id, abacus)
    if len(rows) < 2:
        raise ConfigError(f"{where} needs at least two rows to bracket stage.", code="E101")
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
                f"{where} volume must strictly increase; got {volume} after {prev_volume}. "
                "Drop dead-storage rows.",
                code="E101",
            )
        if prev_sarea is not None and sarea < prev_sarea:
            raise ConfigError(
                f"{where} surface area must not decrease; got {sarea} after {prev_sarea}.",
                code="E101",
            )
        table.append((float(stage), float(volume), float(sarea)))
        prev_stage, prev_volume, prev_sarea = stage, volume, sarea
    stage, volume, sarea = np.asarray(table, dtype=float).T
    return stage, volume, sarea


def _outlet_geometry(outlet: OutletOptions) -> tuple[float, float, float, float]:
    """`(invert, width, rough, slope)` of one outlet in SI."""
    if isinstance(outlet, SpecifiedOutlet):
        return 0.0, 0.0, 0.0, 0.0
    if isinstance(outlet, ManningOutlet):
        return (
            float(outlet.invert),
            float(outlet.width),
            float(outlet.manning),
            float(outlet.slope),
        )
    return float(outlet.crest), float(outlet.width), 0.0, 0.0


def _mover_fields(
    outlet: OutletOptions, lake_index_by_id: Mapping[str, int]
) -> tuple[str | None, int | None, str, float]:
    """Mover of one outlet as `(receiver kind, 0-based id, rule, amount)`."""
    mover = outlet.mover
    if mover is None:
        return None, None, "FACTOR", 1.0
    rule, val = mover.rule.upper(), float(mover.value)
    if mover.downstream_reach:
        return "reach", -1, rule, val
    if mover.reach is not None:
        return "reach", int(mover.reach) - 1, rule, val
    return "lake", lake_index_by_id[mover.lake], rule, val


def release_key(outlet_index: int) -> str:
    """The name of the discharge of one specified outlet among the series of its lake."""
    return f"release.{outlet_index}"


def lake_outlets(lakes: Mapping[str, LakeOptions]) -> tuple[Outlet, ...]:
    """The outlets of the lakes, in table order then outlet order."""
    lake_index_by_id = {lake_id: idx for idx, lake_id in enumerate(lakes)}
    out: list[Outlet] = []
    for lake_index, options in enumerate(lakes.values()):
        for outlet in options.outlets:
            invert, width, rough, slope = _outlet_geometry(outlet)
            mover_receiver, mover_id, mover_type, mover_value = _mover_fields(
                outlet, lake_index_by_id
            )
            out.append(
                Outlet(
                    index=len(out),
                    lake=lake_index,
                    kind=outlet.type.upper(),
                    invert=invert,
                    width=width,
                    rough=rough,
                    slope=slope,
                    receiver=-1 if outlet.to is None else lake_index_by_id[outlet.to],
                    mover_receiver=mover_receiver,
                    mover_id=mover_id,
                    mover_type=mover_type,
                    mover_value=mover_value,
                )
            )
    _refuse_reciprocal_weirs(out, list(lakes))
    return tuple(out)


def lake_releases(
    options: LakeOptions,
    lake_id: str,
    outlets: Sequence[Outlet],
    time: TimeAxis,
    folder: Path,
    *,
    coverage_policy: str = "refuse",
) -> dict[str, np.ndarray]:
    """The discharge of each specified outlet of one lake, (nper,) in m3/s, by `release_key`.

    `outlets` are the resolved outlets of this lake, in the order of its `outlets` tables.
    """
    return {
        release_key(outlet.index): period_values(
            declared.rate,
            time,
            "discharge",
            folder,
            coverage_policy=coverage_policy,
            label=f"model.lakes.{lake_id}.outlets.rate",
        )
        for declared, outlet in zip(options.outlets, outlets, strict=True)
        if isinstance(declared, SpecifiedOutlet)
    }


def _refuse_reciprocal_weirs(outlets: Sequence[Outlet], lake_ids: Sequence[str]) -> None:
    """Refuse two weir outlets that spill into each other over the same crest."""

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
                    f"Reciprocal weir outlets at the same crest: outlet {first.index} of "
                    f"'{name(first.lake)}' spills into '{name(first.receiver)}' and outlet "
                    f"{second.index} of '{name(second.lake)}' spills back at {first.invert:.3f} m; "
                    "keep one outlet or give them different crests.",
                    code="E101",
                )


def lake_forcings(
    options: LakeOptions,
    lake_id: str,
    time: TimeAxis,
    folder: Path,
    *,
    series_values: Mapping[str, Sequence[float]] | None = None,
    coverage_policy: str = "refuse",
) -> dict[str, np.ndarray]:
    """Per-period SI values `(nper,)` of each declared or loaded lake forcing.

    A declared rain, evaporation or runoff replaces the catchment climate of `series_values`.
    An inflow or withdrawal both declared and loaded is refused: it would be counted once,
    from a source the user cannot see. Negative values are refused. Inflow and withdrawal
    are managed transfers, zero on the steady spin-up periods.
    """
    out: dict[str, np.ndarray] = {}
    for keyword, kind in FORCING_KINDS.items():
        forcing = getattr(options, keyword)
        label = f"model.lakes.{lake_id}.{keyword}"
        loaded = series_values is not None and keyword in series_values
        if forcing is not None and loaded and keyword in MANAGED_FORCINGS:
            raise ConfigError(
                f"{label} and [data] lake_{keyword} say the same thing, keep one", code="E101"
            )
        if forcing is not None:
            values = period_values(
                forcing, time, kind, folder, coverage_policy=coverage_policy, label=label
            )
        elif loaded:
            values = np.asarray(series_values[keyword], dtype=float)
        else:
            continue
        negative = np.flatnonzero(values < 0.0)
        if negative.size:
            raise SolverError(
                f"{label} is {values[negative[0]]:g} in period {negative[0] + 1}; write {keyword} "
                "as a rate of 0 or more",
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
    each take the ground whose D8 path meets them first, scaled down when these areas exceed
    `land_area`, so the runoff is never counted twice. Without a D8 pointer or a polygon per
    lake, `land_area` is split evenly.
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
    """The forcings the climate of the catchment gives each lake, `(nper,)` in SI.

    Rain and potential evaporation are rates in m/s on the lake surface. Runoff is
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
    """Dam-foot reference point of a lake with an auto spillway, else None."""
    for outlet in options.outlets:
        mover = outlet.mover
        if mover is not None and mover.downstream_reach:
            if mover.discharge_at is not None:
                return (float(mover.discharge_at[0]), float(mover.discharge_at[1]))
            return outlet_xy
    return None


def spillway_seeds(
    grid: Grid,
    column: Column,
    cells_by_lake: Mapping[str, Sequence[int]],
    lakes: Mapping[str, LakeOptions],
    wall_lines: Mapping[str, LineString] | None = None,
    outlet_xy: tuple[float, float] | None = None,
) -> dict[str, int]:
    """Dam-foot seed cell of each lake with `downstream_reach = true`: lowest-top active
    non-lake neighbour of the lake cell nearest the discharge point, downstream of any wall."""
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
        below = None if wall is None or wall.is_empty else downstream_of_wall(wall, centroids)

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
                    f"model.lakes.{lake_id} spillway downstream_reach found no active cell "
                    "downstream of the wall on the lake shore; check the wall trace and its "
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
    """Refuse a lake connected to a constant-head cell."""
    hit = sorted(
        {(int(lay), int(c)) for lay, c in zip(conn_layer, conn_cell, strict=True)} & set(chd_cells)
    )
    if hit:
        raise SolverError(
            f"model.lakes.{lake_id} connects to {len(hit)} constant-head cell(s) (first {hit[0]}); "
            "move the boundary or the lake polygon.",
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
    coverage_policy: str = "refuse",
    chd_cells: Collection[tuple[int, int]] | None = None,
    runoff_rate: np.ndarray | None = None,
) -> tuple[Lake, ...]:
    """Every declared lake as a frozen `Lake`, in table order.

    `column` is the column after the bed carving and the lake mask, `cells_by_lake` the cells
    of `lake_cells_of_lakes`, `abacus` the loaded columns of `[data] lake_abacus`, `beds` the
    carved beds, `sealed_faces` the wall pairs of `lake_wall.sealed_pairs`, `series_values`
    the per-period SI values of each lake from the records and the climate, `chd_cells` the
    (layer, cell) pairs of a fixed head, `runoff_rate` the overland runoff of the catchment
    per period in m/s, read by the lakes with `bed.exposed_band_runoff`.
    """
    all_outlets = lake_outlets(lakes)
    records: list[Lake] = []
    for lake_index, (lake_id, options) in enumerate(lakes.items()):
        cells = sorted(int(c) for c in cells_by_lake.get(lake_id, ()))
        if not cells:
            raise ConfigError(
                f"model.lakes.{lake_id} resolved to no grid cell; check the lake polygon extent.",
                code="E101",
            )
        bed = (beds or {}).get(lake_id)
        bed_cfg = options.bed
        conn = lake_connections(
            grid,
            column,
            lake_index=lake_index,
            lake_id=lake_id,
            cells=cells,
            bedleak=float(options.bed_leakance),
            occupied_layers=options.occupied_layers,
            occupied_layers_by_cell=None if bed is None else bed.occupied_by_cell,
            dynamic_area=bool(bed_cfg is not None and bed_cfg.dynamic_area),
            bank_seepage=bool(bed_cfg is None or bed_cfg.bank_seepage),
            sealed_faces=(sealed_faces or {}).get(lake_id),
        )
        if chd_cells:
            _refuse_chd_connections(lake_id, conn.conn_layer, conn.conn_cell, chd_cells)
        stage, volume, sarea = lake_table(lake_id, abacus.get(lake_id))
        start_stage = float(options.initial_stage)
        band = bool(bed is not None and bed.moving_shore and bed_cfg.exposed_band_runoff)
        if band and runoff_rate is None:
            raise ConfigError(
                f"model.lakes.{lake_id} sets bed.exposed_band_runoff but the run has no catchment "
                "runoff; declare [data] runoff or set it to false.",
                code="E101",
            )
        outlets = tuple(o for o in all_outlets if o.lake == lake_index)
        forcings = lake_forcings(
            options,
            lake_id,
            time,
            folder,
            series_values=(series_values or {}).get(lake_id),
            coverage_policy=coverage_policy,
        ) | lake_releases(options, lake_id, outlets, time, folder, coverage_policy=coverage_policy)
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
                surfdep=None
                if options.surface_depression is None
                else float(options.surface_depression),
                outlets=outlets,
                forcings=forcings,
                steady_hold=bool(options.steady_stage_hold),
                band_runoff_rate=runoff_rate if band else None,
            )
        )
    return tuple(records)


# --- the options of [model.lakes.<name>] ---------------------------------


class OutletMoverOptions(Options):
    """`mover` of an outlet: a controlled transfer of its outflow (MF6 MVR)."""

    choices = ({"lake": (), "reach": (), "downstream_reach": ("discharge_at",)},)

    lake: str | None = Field(None, description="Receiving lake, by name.")
    reach: int | None = Field(None, ge=1, description="Receiving reach, counted from 1.")
    downstream_reach: Literal[True] | None = Field(
        None, description="Take the stream reach at the dam foot."
    )
    discharge_at: tuple[float, float] | None = Field(
        None, description="Spillway point [x, y] in m, unset takes [site] outlet."
    )
    rule: TransferRule = Field("factor", description="What moves: a share, a cap, the excess.")
    value: float | str = Field(1.0, description="Share in [0, 1] for factor, else m3/s.")

    @model_validator(mode="after")
    def _one_receiver(self) -> OutletMoverOptions:
        if self.lake is None and self.reach is None and self.downstream_reach is None:
            raise ValueError("give lake, reach or downstream_reach = true")
        if self.discharge_at is not None and not self.downstream_reach:
            raise ValueError("discharge_at goes with downstream_reach = true")
        self.value = transfer_amount(self.rule, self.value)
        return self


class _OutletBase(Options):
    """Where the water of an outlet goes: straight to a lake, or through a mover."""

    choices = ({"to": (), "mover": ()},)

    to: str | None = Field(None, description="Receiving lake, by name; unset leaves the model.")
    mover: OutletMoverOptions | None = Field(None, description="Controlled transfer.")


class WeirOutlet(_OutletBase):
    """Sharp-crest weir: Q = 2/3 Cd width sqrt(2 g) (stage - crest)^(3/2)."""

    type: Literal["weir"] = "weir"
    crest: Length = Field(description="Crest altitude, m.")
    width: Length = Field(gt=0.0, description="Crest width, m.")


class ManningOutlet(_OutletBase):
    """Wide Manning channel: Q = width / manning depth^(5/3) sqrt(slope)."""

    type: Literal["manning"] = "manning"
    invert: Length = Field(description="Channel bed altitude, m.")
    width: Length = Field(gt=0.0, description="Channel width, m.")
    manning: float = Field(gt=0.0, description="Manning roughness n, s/m^(1/3).")
    slope: float = Field(gt=0.0, description="Channel bed slope, m/m.")


class SpecifiedOutlet(_OutletBase):
    """A release the operator sets: a gate or a pumped discharge."""

    type: Literal["specified"] = "specified"
    rate: Series = Field(description="Discharge, m3/s; negative leaves the lake.")

    @field_validator("rate")
    @classmethod
    def _a_discharge(cls, series: Series) -> Series:
        check_series(series, "discharge")
        return series


OutletOptions = Annotated[WeirOutlet | ManningOutlet | SpecifiedOutlet, Field(discriminator="type")]
"""One outlet of a lake."""


class LakeBedOptions(Options):
    """`bed`: the bathymetry of [data] lake_bathymetry carved into the column."""

    reconcile_to_abacus: bool = Field(
        True, description="Fit the bed to the area-stage curve of [data] lake_abacus."
    )
    dynamic_area: bool = Field(
        False, description="Keep the bed cells active: the lake area follows the stage."
    )
    exposed_band_runoff: bool = Field(
        False, description="Send the runoff of the emerged bed to the pool."
    )
    bank_seepage: bool = Field(True, description="With dynamic_area, also connect the banks.")
    min_thickness: Length = Field(0.5, gt=0.0, description="Least layer thickness left, m.")
    min_pixels: int = Field(1, ge=1, description="Least bathymetry pixels in a cell to use it.")

    short_form = {"const": True}

    @classmethod
    def expand(cls, value: Any) -> Any:
        """`bed = true` carves with the defaults."""
        return {} if value is True else value

    @model_validator(mode="after")
    def _band_needs_littoral(self) -> LakeBedOptions:
        if self.exposed_band_runoff and not self.dynamic_area:
            raise ValueError("exposed_band_runoff requires dynamic_area = true")
        return self


class CutoffWallOptions(WallOptions):
    """`cutoff_wall`: a dam wall laid on the lake shore."""

    choices = ({"line": (), "auto": ()},)

    auto: Literal[True] | None = Field(
        None, description="Place the dam axis on the shore nearest [site] outlet."
    )
    snap_tolerance: Length = Field(
        50.0, ge=0.0, description="Largest gap closed between the trace and the shore, m."
    )

    @model_validator(mode="after")
    def _has_trace(self) -> CutoffWallOptions:
        if self.line is None and self.auto is None:
            raise ValueError("give line (a file or points) or auto = true")
        return self


class LakeOptions(Options):
    """[model.lakes.<name>] one lake or reservoir."""

    bed_leakance: Leakance = Field(
        ge=0.0, description="Bed conductivity over bed thickness, 1/s; 0 seals the bed."
    )
    initial_stage: Length = Field(description="Water altitude at the start, m.")
    steady_stage_hold: bool = Field(
        False, description="Hold the stage at initial_stage on steady periods."
    )
    occupied_layers: int = Field(1, ge=1, description="Top layers the lake takes.")
    fill_enclosed_cells: bool = Field(False, description="Fill the islands of the footprint.")
    surface_depression: Length | None = Field(
        None, ge=0.0, description="Depth that smooths drying and wetting, m; unset is 0.1 m."
    )
    bed: LakeBedOptions | None = Field(None, description="Carve the real bed: true or a table.")
    outlets: list[OutletOptions] = Field(
        default_factory=list, description="Weirs, channels and releases."
    )
    cutoff_wall: CutoffWallOptions | None = Field(None, description="Dam wall on the shore.")
    rainfall: RateSeries | None = Field(None, description="Rain on the lake.")
    evaporation: RateSeries | None = Field(None, description="Evaporation from the lake.")
    runoff: Series | None = Field(None, description="Runoff into the lake, m3/s.")
    inflow: Series | None = Field(None, description="Other inflow, m3/s.")
    withdrawal: Series | None = Field(None, description="Water taken out, m3/s, positive.")

    @field_validator(*FORCING_KINDS)
    @classmethod
    def _rate_of_zero_or_more(cls, series, info):
        if series is not None:
            check_series(series, FORCING_KINDS[info.field_name], non_negative=True)
        return series


TRAITS = {
    "lake": ("model.lakes", bool),
    "cutoff_wall": (
        "model.lakes",
        lambda lakes: any(o.cutoff_wall is not None for o in lakes.values()),
    ),
}
