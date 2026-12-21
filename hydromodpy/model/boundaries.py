"""Boundary conditions of [flow.bc]: fixed heads and drains on the cells of the model.

MODFLOW 6 reads them as two packages. CHD imposes the head h on its cells (package CHD,
`stress_period_data` head). DRN exchanges Q = C (h - elev) with the aquifer while
h > elev, C the conductance in m2/s (package DRN, `cond` and `elev`). A drain whose
conductance is not set reads C = K A / b: the hydraulic conductivity K [m/s] of the cell,
its area A [m2] and the bed thickness b [m] the exchange crosses. With a band of depth
d under the ground (`band_depth`), the drain sits at top - d/2 and its conductance is
C b / d, whatever C came from (a set value with its floor, or K A / b, which becomes
K A / d). The sea is a fixed head on every active cell whose ground stands at or under
the highest head of its level series.

A cell claimed by several fixed heads is written once, held by the most physical
claimant: the sea first (its level is the boundary itself), then a stream held at its
level, then a side of the box, which is only where the model stops. Two sides that meet
at a corner: the later one of `SIDE_ORDER` wins. `merge_fixed_heads` applies this order.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.grid import Grid
from hydromodpy.mesh.cells import label_cells, side_cells, stream_cells
from hydromodpy.model.column import Column, top_active_layer
from hydromodpy.model.dated import DatedForcing, period_values
from hydromodpy.time import TimeAxis
from hydromodpy.units import parse, to_si

SIDE_ORDER = ("west_side", "east_side", "north_side", "south_side")
"""The side ids in merge order: a later side wins a corner cell shared by two sides."""

_NUMBERS = (int, float, np.integer, np.floating)


@dataclass(frozen=True)
class DrainRule:
    """How a drain conductance is set, from the common keys of [solver]."""

    bed_thickness: float = 1.0  # m, the bed a conductance derived from K crosses
    floor: float = 1e-12  # m2/s, the least conductance
    band_depth: float = 0.0  # m, depth of the drain band under the ground, 0 = on the ground
    sink_fill: bool = False  # a closed depression keeps its drain row with a zero conductance


@dataclass(frozen=True)
class FixedHead:
    """A fixed head on its rows, one head per period.

    `where` is `top` for a head on the sea or on the streams, else the side of the box the
    boundary holds (`west`, `east`, `north`, `south`). `static` says the side comes from a
    scalar `value` with no forcing: MODFLOW-NWT then makes its cells constant-head instead
    of writing CHD rows, whatever the series looks like. `boundary` is set by
    `merge_fixed_heads` only: the name of the boundary that holds each row of the merge.
    """

    name: str
    where: str
    layers: np.ndarray  # int64 (n,)
    cells: np.ndarray  # int64 (n,)
    head: np.ndarray  # m, (nper, n)
    static: bool = False
    boundary: np.ndarray | None = None  # str (n,), name of the boundary that holds each row


@dataclass(frozen=True)
class Drain:
    """A drain on each of its cells, at an elevation and with a conductance.

    `conductance` is (n,) m2/s when it is the same every period, else (k, n) with `periods`
    the stress periods those rows apply to (the first is always period 0): a period is
    written only when the configured conductance changes.
    """

    layers: np.ndarray  # int64 (n,)
    cells: np.ndarray  # int64 (n,)
    elevation: np.ndarray  # m, (n,)
    conductance: np.ndarray  # m2/s, (n,) or (k, n)
    periods: np.ndarray | None = None  # int64 (k,), None = every period


def period_series(value: object, nper: int, label: str) -> np.ndarray:
    """One value per period from a scalar or a list: scalar repeats, len 1 repeats, nper 1 takes the first."""
    if isinstance(value, _NUMBERS) and not isinstance(value, bool):
        return np.full(nper, float(value), dtype=float)
    if not isinstance(value, (np.ndarray, list, tuple)):
        raise ValueError(f"{label} must be numeric or a sequence of numeric values")
    series = np.asarray(value, dtype=float).reshape(-1)
    if series.size == 0:
        raise ValueError(f"{label} cannot be empty when using time series")
    if series.size == 1:
        return np.full(nper, float(series[0]), dtype=float)
    if series.size != nper:
        # one period and a list of several values is a length mismatch, not a head to pick
        raise ValueError(f"{label} length ({series.size}) must be 1 or match nper ({nper})")
    return series.astype(float)


def head_series(
    bc: BoundaryOptions,
    nper: int,
    time: TimeAxis | None,
    folder: Path,
    coverage_policy: str = "error",
) -> np.ndarray:
    """The head of one dirichlet boundary per period, in m: the forcing, else the value in `units`."""
    where = f"flow.bc.{bc.id}"
    if bc.forcing is not None:
        if time is None:
            raise ConfigError(f"{where}.forcing needs [simulation.time]", code="E101")
        return np.asarray(
            period_values(
                bc.forcing,
                time,
                "length",
                folder,
                units=bc.units or None,
                coverage_policy=coverage_policy,
                label=f"{where}.forcing",
            ),
            dtype=float,
        )
    return _si_series(
        period_series(bc.value, nper, f"{where}.value"),
        bc.units.strip() or "m",
        "length",
        f"{where}.value",
    )


def conductance_series(bc: BoundaryOptions, nper: int) -> np.ndarray:
    """The configured drain conductance per period, in m2/s; a value <= 0 derives it from K."""
    where = f"flow.bc.{bc.id}"
    return _si_series(
        period_series(bc.value, nper, f"{where}.value"),
        bc.units.strip() or "m2/s",
        "diffusivity",
        f"{where}.value",
    )


def support_cells(grid: Grid, bc: BoundaryOptions) -> np.ndarray:
    """The cells one side or stream boundary applies to: its support_label, else its id's group."""
    if bc.support_label is not None:
        text = bc.support_label.strip()
        cells = label_cells(grid, text)
        if cells.size == 0 and not text.startswith("boundary:"):
            cells = label_cells(grid, f"boundary:{text}")
        if cells.size == 0:
            raise ConfigError(
                f"flow.bc.{bc.id}.support_label='{bc.support_label}' did not match any runtime mesh support.",
                code="E101",
            )
        return cells
    if bc.id in SIDE_ORDER:
        return side_cells(grid, bc.id)
    if bc.id == "stream":
        return stream_cells(grid)
    raise ConfigError(
        f"flow.bc.{bc.id} reads the ground, it has no cell group of its own", code="E101"
    )


def active_layer_cells(idomain: np.ndarray, cells: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """The (layer, cell) rows of the cells, layer by layer, only where the layer is active."""
    layers, rows = [], []
    cells = np.asarray(cells, dtype=np.int64)
    for ilay in range(idomain.shape[0]):
        kept = cells[np.asarray(idomain[ilay, cells]) > 0]
        layers.append(np.full(kept.size, ilay, dtype=np.int64))
        rows.append(kept)
    return np.concatenate(layers), np.concatenate(rows)


def ocean_mask(ground: np.ndarray, dem_mask: np.ndarray, series: np.ndarray) -> np.ndarray:
    """The sea cells: not masked, and at or under the highest head of the whole series."""
    series = np.asarray(series, dtype=float)
    if series.size == 0:
        return np.zeros(np.asarray(ground).size, dtype=bool)
    return (~np.asarray(dem_mask, dtype=bool)) & (
        np.asarray(ground, dtype=float) <= float(np.max(series))
    )


def by_precedence(boundaries: tuple[FixedHead, ...]) -> list[FixedHead]:
    """The fixed heads from the least to the most physical claim, so the last one written wins.

    The sides of the box come first in `SIDE_ORDER`, then a stream held at its level, then the
    sea. The kind comes from the name of the boundary: the sea and the streams both sit on "top".
    """
    order = (*SIDE_ORDER, "stream", "ocean")
    return sorted(boundaries, key=lambda b: order.index(b.name) if b.name in order else -1)


def merge_fixed_heads(boundaries: tuple[FixedHead, ...], nper: int) -> FixedHead | None:
    """One fixed-head row per (layer, cell), held by its most physical claimant, per period.

    The boundaries are applied in the order of `by_precedence`, each overwriting the
    cells it claims, so a cell claimed by several ends with the head of the most physical
    one, whatever the order of `boundaries`. The returned `boundary` array names the
    boundary that holds each row, for a budget per boundary. None when there is no boundary.
    """
    if not boundaries:
        return None
    index: dict[tuple[int, int], int] = {}
    layers: list[int] = []
    cells: list[int] = []
    columns: list[np.ndarray] = []
    holders: list[str] = []
    for boundary in by_precedence(boundaries):
        for i in range(boundary.layers.size):
            key = (int(boundary.layers[i]), int(boundary.cells[i]))
            if key not in index:
                index[key] = len(layers)
                layers.append(key[0])
                cells.append(key[1])
                columns.append(np.zeros(nper, dtype=float))
                holders.append(boundary.name)
            columns[index[key]] = np.asarray(boundary.head[:, i], dtype=float)
            holders[index[key]] = boundary.name
    return FixedHead(
        name="merged",
        where="",
        layers=np.asarray(layers, dtype=np.int64),
        cells=np.asarray(cells, dtype=np.int64),
        head=np.stack(columns, axis=1) if columns else np.zeros((nper, 0)),
        boundary=np.asarray(holders),
    )


def _cell_name(grid: Grid, layer: int, cell: int) -> str:
    if grid.shape is not None:
        ncol = int(grid.shape[1])
        return f"layer {layer} row {cell // ncol} column {cell % ncol}"
    return f"layer {layer} cell {cell}"


def check_heads_above_bottom(grid: Grid, column: Column, heads: tuple[FixedHead, ...]) -> None:
    """Refuse a merged fixed head below the bottom of its active cell: the solver stops on it."""
    if not heads:
        return
    merged = merge_fixed_heads(heads, int(np.asarray(heads[0].head).shape[0]))
    if merged is None:
        return
    idomain = np.asarray(column.idomain)
    botm = np.asarray(column.botm, dtype=float)
    for i in range(merged.layers.size):
        lay, cell = int(merged.layers[i]), int(merged.cells[i])
        if idomain[lay, cell] <= 0:
            continue
        bottom = float(botm[lay, cell])
        for kper in range(merged.head.shape[0]):
            value = float(merged.head[kper, i])
            if value < bottom:
                raise SolverError(
                    f"flow.bc.{merged.boundary[i]}: head {value:.2f} m is below the bottom "
                    f"{bottom:.2f} m of {_cell_name(grid, lay, cell)} in period {kper + 1}; "
                    "raise the head above the bottom or write enabled = false in its table.",
                    code="E405",
                )


def _active_tops(column: Column) -> np.ndarray:
    """Top of the top active cell of each column, NaN where the column has none."""
    layer = top_active_layer(column.idomain)
    tops = np.vstack(
        [np.asarray(column.top, dtype=float)[None, :], np.asarray(column.botm, dtype=float)[:-1]]
    )
    cells = np.arange(column.botm.shape[1])
    return np.where(layer < 0, np.nan, tops[np.maximum(layer, 0), cells])


def drain_rows(
    grid: Grid,
    column: Column,
    k: np.ndarray,
    series: np.ndarray,
    rule: DrainRule,
    dem_mask: np.ndarray,
    ocean: np.ndarray,
    stream: np.ndarray,
    drop: np.ndarray,
    sink: np.ndarray | None,
) -> Drain:
    """One drain row per open cell, on its top active cell, at the ground surface.

    A cell of the closed mask, the sea, the streams, or `drop` (the lake and reach cells)
    gets no row. `sink` holds the closed depressions that keep a row with a zero
    conductance when `rule.sink_fill` holds. The conductance is the configured value with
    its floor when it is > 0, else C = K A / b from the cell; with a band of depth
    `rule.band_depth` the drain sits at top - band_depth/2 and C is scaled by
    bed_thickness / band_depth, whatever C came from, so a derived C becomes K A / band_depth.
    A period is emitted only when the configured value changes.
    """
    n = grid.n_cells
    k = np.asarray(k, dtype=float)
    if k.ndim == 1:
        k = k[None, :]
    open_cells = ~(
        np.asarray(dem_mask, bool)
        | np.asarray(ocean, bool)
        | np.asarray(stream, bool)
        | np.asarray(drop, bool)
    )
    cell_ids = np.flatnonzero(open_cells)
    layers = top_active_layer(column.idomain)[cell_ids]
    tops = _active_tops(column)[cell_ids]
    areas = np.asarray(grid.area, dtype=float)[cell_ids]
    if rule.sink_fill:
        if sink is None:
            raise ConfigError(
                "solver.sink_fill is on but no closed-depression mask was given to the drain build; the drains of every depression would discharge as if it were off.",
                code="E101",
            )
        sink = np.asarray(sink, dtype=bool)
        if sink.size != n:
            raise ConfigError(f"the sink mask holds {sink.size} cells, the mesh {n}.", code="E101")
        drained_sink = sink[cell_ids]
    else:
        drained_sink = np.zeros(cell_ids.size, dtype=bool)
    series = np.asarray(series, dtype=float)
    if rule.band_depth > 0.0:
        elevation = tops - 0.5 * rule.band_depth  # the drain sits in the middle of its band
    else:
        elevation = tops
    periods, conds, previous = [], [], None
    for kper in range(series.size):
        configured = float(series[kper])
        if previous is not None and configured == previous:
            continue
        previous = configured
        if configured > 0.0:
            cond = np.maximum(np.full(cell_ids.size, configured), rule.floor)
        else:
            cond = np.maximum(k[layers, cell_ids] * areas / rule.bed_thickness, rule.floor)
        if rule.band_depth > 0.0:
            cond = cond * rule.bed_thickness / rule.band_depth  # the exchange crosses the band
        cond = np.where(drained_sink, 0.0, cond)
        periods.append(kper)
        conds.append(np.asarray(cond, dtype=float))
    if len(conds) == 1:
        conductance, kept = conds[0], None
    else:
        conductance, kept = np.stack(conds), np.asarray(periods, dtype=np.int64)
    return Drain(
        layers=layers.astype(np.int64),
        cells=cell_ids,
        elevation=np.asarray(elevation, dtype=float),
        conductance=conductance,
        periods=kept,
    )


def _active_dirichlet(bc: dict[str, BoundaryOptions], bc_id: str) -> BoundaryOptions | None:
    """The boundary that builds a head: present, enabled, dirichlet, with a value or a forcing."""
    found = bc.get(bc_id)
    if found is None or not found.enabled or found.kind != "dirichlet":
        return None
    if found.value is None and found.forcing is None:
        return None
    return found


def _static_source(bc: BoundaryOptions) -> bool:
    """Whether the head of a side comes from a scalar `value` with no forcing."""
    return bc.forcing is None and isinstance(bc.value, _NUMBERS) and not isinstance(bc.value, bool)


def _fixed_head(
    name: str,
    where: str,
    idomain: np.ndarray,
    cells: np.ndarray,
    series: np.ndarray,
    static: bool = False,
) -> FixedHead:
    layers, rows = active_layer_cells(idomain, cells)
    head = np.repeat(np.asarray(series, dtype=float)[:, None], layers.size, axis=1)
    return FixedHead(name=name, where=where, layers=layers, cells=rows, head=head, static=static)


def build_boundaries(
    bc: dict[str, BoundaryOptions],
    grid: Grid,
    ground: np.ndarray,
    k: np.ndarray,
    rule: DrainRule = DrainRule(),
    *,
    column: Column | None = None,
    time: TimeAxis | None = None,
    folder: Path = Path("."),
    coverage_policy: str = "error",
    dem_mask: np.ndarray | None = None,
    drop_mask: np.ndarray | None = None,
    sink: np.ndarray | None = None,
) -> tuple:
    """The boundaries of the [flow.bc] section: the sea, the streams, the sides, the drainage.

    `ground` is the surface read for the sea threshold, `column` the final column (the lake
    mask included), `dem_mask` the closed cells, `drop_mask` the cells whose drain row is
    removed (lakes and reaches), `sink` the closed depressions.
    """
    n = grid.n_cells
    ground = np.asarray(ground, dtype=float)
    nper = 1 if time is None else int(time.ends.size)
    if column is None:
        column = Column(
            ground=ground,
            top=ground,
            botm=ground[None, :].copy(),
            idomain=np.ones((1, n), dtype=np.int32),
        )
        check = False
    else:
        check = True
    dem_mask = np.zeros(n, dtype=bool) if dem_mask is None else np.asarray(dem_mask, dtype=bool)
    drop_mask = np.zeros(n, dtype=bool) if drop_mask is None else np.asarray(drop_mask, dtype=bool)
    out: list = []
    ocean, stream = np.zeros(n, dtype=bool), np.zeros(n, dtype=bool)
    ocean_bc, stream_bc = _active_dirichlet(bc, "ocean"), _active_dirichlet(bc, "stream")
    if ocean_bc is not None:
        series = head_series(ocean_bc, nper, time, folder, coverage_policy)
        ocean = ocean_mask(ground, dem_mask, series)
        out.append(_fixed_head("ocean", "top", column.idomain, np.flatnonzero(ocean), series))
    if stream_bc is not None:
        cells = support_cells(grid, stream_bc)
        if cells.size == 0:
            raise ConfigError(
                "Boundary 'stream' is active but its selected runtime mesh support is empty.",
                code="E101",
            )
        stream[cells] = True
        series = head_series(stream_bc, nper, time, folder, coverage_policy)
        out.append(_fixed_head("stream", "top", column.idomain, cells, series))
    for side in SIDE_ORDER:
        boundary = _active_dirichlet(bc, side)
        if boundary is None:
            continue
        cells = support_cells(grid, boundary)
        cells = cells[~dem_mask[cells]]
        series = head_series(boundary, nper, time, folder, coverage_policy)
        out.append(
            _fixed_head(
                side,
                (boundary.application_domain or "top").removesuffix(" side"),
                column.idomain,
                cells,
                series,
                static=_static_source(boundary),
            )
        )
    drainage = bc.get("drainage")
    if drainage is not None and drainage.enabled:
        series = conductance_series(drainage, nper)
        out.append(
            drain_rows(grid, column, k, series, rule, dem_mask, ocean, stream, drop_mask, sink)
        )
    if check:
        check_heads_above_bottom(grid, column, tuple(b for b in out if isinstance(b, FixedHead)))
    return tuple(out)


# --- the [flow.bc.<id>] section ---------------------------------------------------------------


_FAMILY_KEYS = frozenset({"dirichlet", "cauchy", "robin"})
_DOMAINS = ("top", "north side", "west side", "east side", "south side")


def _refuse_bad_unit(unit: str, kind: str) -> None:
    """Refuse a unit text the boundary's unit kind does not accept."""
    try:
        to_si(1.0, unit, kind)
    except ValueError:
        label = "length" if kind == "length" else "hydraulic-conductance"
        raise ValueError(f"Unsupported {label} unit '{unit}'.") from None


def _si_series(series: np.ndarray, unit: str, kind: str, where: str) -> np.ndarray:
    """A per-period series converted once to SI, a bad unit refused as a config fault."""
    try:
        return np.asarray(to_si(np.asarray(series, dtype=float), unit, kind), dtype=float)
    except ValueError as exc:
        raise ConfigError(f"{where}: {exc}", code="E101") from exc


def _coerce_value(value: object) -> float | list[float] | None:
    """The `value` payload as a float or a list of floats."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, _NUMBERS + (list, tuple)):
        raise TypeError("boundary.value must be numeric or a list of numeric values")
    if isinstance(value, _NUMBERS):
        return float(value)
    if len(value) == 0:
        raise ValueError("boundary.value list cannot be empty")
    out = []
    for index, item in enumerate(value):
        if isinstance(item, bool) or not isinstance(item, _NUMBERS):
            raise TypeError(f"boundary.value[{index}] must be numeric")
        out.append(float(item))
    return out


class BoundaryOptions(BaseModel):
    """[flow.bc.<id>] one boundary condition, keyed by what it is."""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = Field(description="Whether the run builds this boundary. Required.")
    id: str = Field(
        "",
        description="The key of this [flow.bc.<id>] table, one of BOUNDARIES; the schema reads the key when the table omits it.",
    )
    kind: str = Field(
        "dirichlet",
        description="'dirichlet' (imposed head) or 'drain' (linear exchange), the kind the id declares.",
    )
    value: float | list[float] | None = Field(
        None,
        description="Head in m on a dirichlet boundary, conductance in m2/s on a drain, in `units`; one value or one per period. A drain left out or <= 0 derives its conductance from K.",
    )
    units: str = Field(
        "", description="Unit of `value` and of the forcing values, such as 'm', 'cm' or 'm2/s'."
    )
    forcing: DatedForcing | None = Field(
        None, description="Head chronicle of a dirichlet boundary, one value per period in m."
    )
    support_label: str | None = Field(
        None,
        description="A labelled cell group of the mesh the boundary applies to instead of its id's group.",
    )
    application_domain: str | None = Field(
        None, description="'top', 'west side', ... where the boundary applies; the id declares it."
    )
    data_value: bool = Field(
        False, description="The values come from data (not read in this version)."
    )
    description: str = ""

    @model_validator(mode="before")
    @classmethod
    def _from_registry(cls, data: object) -> object:
        if not isinstance(data, dict):
            raise TypeError("flow.bc.<id> must be a mapping payload")
        payload = dict(data)
        bc_id = str(payload.get("id", "")).strip()
        payload["id"] = bc_id
        if bc_id == "":
            # The schema reads the key of the table as the id when the table omits it; a
            # payload with neither is validated on its generic grammar only.
            kind, domain, unit_kind = "dirichlet", None, "length"
        else:
            if bc_id in _FAMILY_KEYS:
                raise ValueError(
                    f"[flow.bc.{bc_id}.<id>] keys a boundary by its family; key it by what it "
                    "IS. [flow.bc] holds " + ", ".join(BOUNDARIES) + "."
                )
            if bc_id not in BOUNDARIES:
                raise ValueError(
                    f"flow.bc names the boundary '{bc_id}', which [flow.bc] does not hold. It holds "
                    f"{', '.join(BOUNDARIES)}. A lake and a stream network are declared under "
                    "[flow.sinks_sources]."
                )
            kind, domain, unit_kind = BOUNDARIES[bc_id]
        raw_kind = str(payload.get("kind", kind)).strip().lower() or kind
        if bc_id == "":
            unit_kind = "diffusivity" if raw_kind != "dirichlet" else "length"
        kinds = sorted({row[0] for row in BOUNDARIES.values()})
        if raw_kind not in kinds:
            raise ValueError(f"flow.bc.{bc_id}.kind must be one of: {', '.join(kinds)}")
        if domain is not None and raw_kind != kind:
            raise ValueError(
                f"flow.bc.{bc_id}.kind is {raw_kind!r} but {bc_id!r} is a {kind!r} boundary in "
                "the registry. A prescribed head and a head-dependent exchange are not "
                "interchangeable."
            )
        payload["kind"] = raw_kind
        # A drain left without a value derives its conductance from K, which reads as 0.0.
        if raw_kind != "dirichlet" and "value" not in payload:
            payload["value"] = 0.0
        value = payload.get("value")
        if isinstance(value, str):
            # A value written with its own unit, "0.0 m2/s", is converted here and read as SI.
            number, unit_text = parse(value)
            units_field = str(payload.get("units", "") or "").strip()
            if unit_text:
                _refuse_bad_unit(unit_text, unit_kind)
                if units_field and to_si(1.0, units_field, unit_kind) != to_si(
                    1.0, unit_text, unit_kind
                ):
                    raise ValueError(
                        f"flow.bc.{bc_id}.value carries its own unit and units = {units_field!r} "
                        "names another. Write the unit once."
                    )
                payload["value"] = float(to_si(number, unit_text, unit_kind))
                payload["units"] = ""
            else:
                payload["value"] = number
            value = payload["value"]
        value = _coerce_value(value)
        if value is not None:
            payload["value"] = value
        raw_domain = payload.get("application_domain")
        if raw_domain is None:
            if domain is not None:
                payload["application_domain"] = domain
        else:
            if not isinstance(raw_domain, str):
                raise TypeError(f"flow.bc.{bc_id}.application_domain must be a string")
            given = raw_domain.strip()
            if given == "":
                raise ValueError(f"flow.bc.{bc_id}.application_domain cannot be empty")
            if given not in _DOMAINS:
                raise ValueError(
                    f"flow.bc.{bc_id}.application_domain contains an invalid value: {given}"
                )
            if domain is not None and given != domain:
                if kind == "dirichlet":
                    raise ValueError(
                        f"flow.bc.{bc_id}.application_domain='{given}' does not match inferred domain '{domain}' for key '{bc_id}'"
                    )
                raise ValueError(
                    f"flow.bc.{bc_id}.application_domain is {given!r} but a {bc_id!r} boundary applies on {domain!r}. Drop the line to take the value the registry declares."
                )
            payload["application_domain"] = given
        units = str(payload.get("units", "") or "").strip()
        if units:
            _refuse_bad_unit(units, unit_kind)
        return payload

    @model_validator(mode="after")
    def _grammar(self) -> BoundaryOptions:
        where = f"flow.bc.{self.id}"
        if self.forcing is not None and self.value is not None:
            raise ValueError(f"{where}.value and {where}.forcing are mutually exclusive")
        if self.forcing is not None and self.data_value:
            raise ValueError(f"{where}.forcing cannot be combined with data_value=True")
        if self.forcing is not None and self.kind != "dirichlet":
            raise ValueError(f"{where}.forcing is only supported for Dirichlet boundaries")
        if self.value is None and self.forcing is None and self.kind != "dirichlet":
            raise ValueError(f"{where} requires either value or forcing")
        if self.forcing is not None and self.kind == "dirichlet":
            mount = self.units.strip() or "m"
            try:
                mount_factor = to_si(1.0, mount, "length")
                forcing_factor = (
                    None if self.forcing.units is None else to_si(1.0, self.forcing.units, "length")
                )
            except ValueError:
                raise ValueError(
                    f"{where}.units and {where}.forcing.units must be compatible with meters (for example m, cm, mm, km)."
                ) from None
            if (
                forcing_factor is not None
                and "units" in self.model_fields_set
                and mount_factor != 1.0
                and forcing_factor != mount_factor
            ):
                raise ValueError(f"{where}.units conflicts with {where}.forcing.units")
        return self


def _option_used(solver, key: str) -> bool:
    """A drain key of [solver] differs from its default."""
    known = type(solver).model_fields
    return key in known and getattr(solver, key) != known[key].default


def _bc_active(bc: dict, bc_id: str) -> bool:
    found = bc.get(bc_id)
    return found is not None and found.enabled


BOUNDARIES = {
    "west_side": ("dirichlet", "west side", "length"),
    "east_side": ("dirichlet", "east side", "length"),
    "north_side": ("dirichlet", "north side", "length"),
    "south_side": ("dirichlet", "south side", "length"),
    "stream": ("dirichlet", "top", "length"),
    "ocean": ("dirichlet", "top", "length"),
    "drainage": ("drain", "top", "diffusivity"),
}
"""id -> (kind, application_domain, unit kind of `value`), one line per boundary of [flow.bc]."""

TRAITS = {
    "west_side": ("flow.bc", lambda bc: _bc_active(bc, "west_side")),
    "east_side": ("flow.bc", lambda bc: _bc_active(bc, "east_side")),
    "north_side": ("flow.bc", lambda bc: _bc_active(bc, "north_side")),
    "south_side": ("flow.bc", lambda bc: _bc_active(bc, "south_side")),
    "stream": ("flow.bc", lambda bc: _bc_active(bc, "stream")),
    "ocean": ("flow.bc", lambda bc: _bc_active(bc, "ocean")),
    "drainage": ("flow.bc", lambda bc: _bc_active(bc, "drainage")),
    "sink_fill": ("solver", lambda solver: _option_used(solver, "sink_fill")),
    "drain_band_depth_m": ("solver", lambda solver: _option_used(solver, "drain_band_depth_m")),
    "drain_bed_thickness_m": (
        "solver",
        lambda solver: _option_used(solver, "drain_bed_thickness_m"),
    ),
    "drain_conductance_floor_m2_s": (
        "solver",
        lambda solver: _option_used(solver, "drain_conductance_floor_m2_s"),
    ),
}
"""The boundary traits and the drain traits; the drain ones read the drain keys of [solver]."""
