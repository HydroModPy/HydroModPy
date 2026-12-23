"""Fixed heads of `[model.boundaries]` and surface drainage of `[model] drain`.

A fixed head holds the head `h` (m) on its cells. A drain takes `Q = C (h - elev)` (m3/s)
out of the aquifer while `h > elev`, with a conductance `C` in m2/s. Without a written
conductance, `C = K A / b`: cell conductivity `K` (m/s), cell area `A` (m2) and bed
thickness `b` (m). With a discharge band of depth `d`, the drain sits at `top - d / 2` and
`C` is scaled by `b / d` (a conductance read from K then becomes `K A / d`). The sea holds
every active cell whose ground stands at or under the highest level of its series.

A cell claimed by several fixed heads is written once, held by the most physical claimant:
the sea, then a group of cells named by the user, then a side of the box, which is only
where the model stops. Of two sides that meet at a corner, the later of `SIDE_ORDER` wins.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal

import numpy as np
from pydantic import BeforeValidator, model_validator

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.grid import Grid
from hydromodpy.mesh.cells import label_cells, side_cells
from hydromodpy.mesh.inputs import LUMPED
from hydromodpy.model.column import Column, top_active_layer
from hydromodpy.model.dated import RECORD_KEYS, Series, period_values
from hydromodpy.options import Options, dev, expert, user
from hydromodpy.time import TimeAxis, undated
from hydromodpy.units import Length, read_si, to_si

SIDE_ORDER = ("west", "east", "north", "south")
"""Box sides in merge order: a later side wins a corner cell shared by two sides."""


@dataclass(frozen=True)
class FixedHead:
    """A fixed head on its rows, one head per period (m).

    `where` is the side of a `west`, `east`, `north` or `south` boundary, else `"top"`.
    `static` marks a side held by one value for the whole run, which MODFLOW-NWT writes as
    constant-head cells. `boundary` is set by `merge_fixed_heads`: the boundary of each row.
    """

    name: str
    where: str
    layers: np.ndarray  # int64 (n,)
    cells: np.ndarray  # int64 (n,)
    head: np.ndarray  # m, (nper, n)
    static: bool = False
    boundary: np.ndarray | None = None


@dataclass(frozen=True)
class Drain:
    """Surface drain rows: layer, cell, elevation (m), and conductance (m2/s).

    `conductance` is `(n,)` when constant over the run, else `(k, n)` with `periods` naming
    the stress periods where the configured conductance changes (period 0 is always first).
    """

    layers: np.ndarray  # int64 (n,)
    cells: np.ndarray  # int64 (n,)
    elevation: np.ndarray  # m, (n,)
    conductance: np.ndarray  # m2/s, (n,) or (k, n)
    periods: np.ndarray | None = None  # int64 (k,), None = constant


# -- cell resolution, merging and drain assembly -----------------------------------------


def resolve_cells(grid: Grid, label: str, where: str) -> np.ndarray:
    """Sorted cell ids selected by a side name (`west`, ...) or mesh label."""
    text = label.strip()
    if text in SIDE_ORDER:
        return side_cells(grid, f"{text}_side")
    cells = label_cells(grid, text)
    if cells.size == 0 and not text.startswith("boundary:"):
        cells = label_cells(grid, f"boundary:{text}")
    if cells.size == 0:
        raise ConfigError(
            f"{where}: cells = {label!r} matched no cell group on the mesh", code="E101"
        )
    return cells


def support_cells(grid: Grid, name: str, bc: BoundaryOptions) -> np.ndarray:
    """Sorted cell ids of one fixed-head boundary: its `cells` label, else its side."""
    if bc.cells is not None:
        return resolve_cells(grid, bc.cells, f"model.boundaries.{name}")
    if name in SIDE_ORDER:
        return side_cells(grid, f"{name}_side")
    raise ConfigError(
        f"model.boundaries.{name} has no cell group; set cells = '<mesh label>'", code="E101"
    )


def head_series(
    bc: BoundaryOptions,
    time: TimeAxis,
    folder: Path,
    *,
    coverage_policy: str = "refuse",
    label: str = "model.boundaries",
) -> np.ndarray:
    """Head per period in m, float64 `(nper,)`."""
    if bc.level is not None:
        raise ConfigError(
            f"{label}: level = {bc.level!r} needs a sea level record under [data.sea_level]",
            code="E101",
        )
    return period_values(bc, time, "length", folder, coverage_policy=coverage_policy, label=label)


def drain_conductance(
    drain: DrainOptions, time: TimeAxis, folder: Path, coverage_policy: str = "refuse"
) -> np.ndarray:
    """Drain conductance per period in m2/s, float64 `(nper,)`; 0 derives it from K."""
    if drain.conductance is None:
        return np.zeros(time.ends.size, dtype=float)
    values = period_values(
        drain.conductance,
        time,
        "diffusivity",
        folder,
        coverage_policy=coverage_policy,
        label="model.drain.conductance",
    )
    if np.any(values < 0.0):
        raise ConfigError(
            f"model.drain.conductance has negative value {float(np.min(values)):g} m2/s; use >= 0",
            code="E101",
        )
    return values


def active_layer_cells(idomain: np.ndarray, cells: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Active `(layer, cell)` rows for `cells`, layer by layer."""
    layers, rows = [], []
    cells = np.asarray(cells, dtype=np.int64)
    for ilay in range(idomain.shape[0]):
        kept = cells[np.asarray(idomain[ilay, cells]) > 0]
        layers.append(np.full(kept.size, ilay, dtype=np.int64))
        rows.append(kept)
    return np.concatenate(layers), np.concatenate(rows)


def ocean_mask(ground: np.ndarray, dem_mask: np.ndarray, series: np.ndarray) -> np.ndarray:
    """Active cells at or below the highest sea level of `series`."""
    series = np.asarray(series, dtype=float)
    if series.size == 0:
        return np.zeros(np.asarray(ground).size, dtype=bool)
    return (~np.asarray(dem_mask, dtype=bool)) & (
        np.asarray(ground, dtype=float) <= float(np.max(series))
    )


def by_precedence(boundaries: tuple[FixedHead, ...]) -> list[FixedHead]:
    """Fixed heads from the weakest to the strongest claim, so that the last written wins."""
    named = len(SIDE_ORDER)
    rank = {side: i for i, side in enumerate(SIDE_ORDER)} | {"ocean": named + 1}
    return sorted(boundaries, key=lambda b: rank.get(b.name, named))


def merge_fixed_heads(boundaries: tuple[FixedHead, ...], nper: int) -> FixedHead | None:
    """Merge fixed heads to one row per `(layer, cell)`, kept by its strongest claimant."""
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
    """Refuse a merged fixed head below the bottom of its active cell."""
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
                    f"model.boundaries.{merged.boundary[i]}: head {value:.2f} m is below bottom "
                    f"{bottom:.2f} m of {_cell_name(grid, lay, cell)} in period {kper + 1}; "
                    "raise the head or remove the boundary",
                    code="E405",
                )


def _active_tops(column: Column) -> np.ndarray:
    """Top elevation (m) of the highest active layer of each cell, NaN where inactive."""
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
    drain: DrainOptions,
    dem_mask: np.ndarray,
    ocean: np.ndarray,
    drop: np.ndarray,
    sink: np.ndarray | None,
) -> Drain:
    """Build one drain row per open cell on its top active layer.

    Cells masked by `dem_mask`, `ocean`, or `drop` (lakes, reaches, named heads) get no row.
    When `drain.cells` is set, only cells of that label or side are kept. When
    `drain.skip_depressions` holds, closed depressions keep a row with zero conductance.
    """
    n = grid.n_cells
    k = np.asarray(k, dtype=float)
    if k.ndim == 1:
        k = k[None, :]
    open_cells = ~(np.asarray(dem_mask, bool) | np.asarray(ocean, bool) | np.asarray(drop, bool))
    if drain.cells is not None:
        kept_mask = np.zeros(n, dtype=bool)
        kept_mask[resolve_cells(grid, drain.cells, "model.drain")] = True
        open_cells &= kept_mask
    cell_ids = np.flatnonzero(open_cells)
    layers = top_active_layer(column.idomain)[cell_ids]
    tops = _active_tops(column)[cell_ids]
    areas = np.asarray(grid.area, dtype=float)[cell_ids]
    closed = np.zeros(n, dtype=bool)
    if drain.skip_depressions:
        closed = np.asarray(sink, dtype=bool)
    drained_sink = closed[cell_ids]
    series = np.asarray(series, dtype=float)
    elevation = tops - 0.5 * drain.band_depth if drain.band_depth > 0.0 else tops
    periods, conds, previous = [], [], None
    for kper in range(series.size):
        configured = float(series[kper])
        if previous is not None and configured == previous:
            continue
        previous = configured
        if configured > 0.0:
            cond = np.maximum(np.full(cell_ids.size, configured), drain.floor)
        else:
            cond = np.maximum(k[layers, cell_ids] * areas / drain.bed_thickness, drain.floor)
        if drain.band_depth > 0.0:
            cond = cond * drain.bed_thickness / drain.band_depth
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
    drain: DrainOptions | None = None,
    *,
    column: Column | None = None,
    time: TimeAxis | None = None,
    folder: Path = Path("."),
    coverage_policy: str = "refuse",
    dem_mask: np.ndarray | None = None,
    drop_mask: np.ndarray | None = None,
    sink: np.ndarray | None = None,
) -> tuple:
    """The fixed heads of `[model.boundaries]`, then the drain rows of `[model] drain`.

    `ground` (m) sets the cells under the sea, `column` is the final column, `dem_mask` the
    closed cells, `drop_mask` the cells whose drain row goes (lakes, reaches) and `sink` the
    closed depressions. The cells of a named group take no drain, like the sea. Without a
    `drain`, only the fixed heads are built.
    """
    n = grid.n_cells
    ground = np.asarray(ground, dtype=float)
    axis = undated() if time is None else time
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
    ocean, held = np.zeros(n, dtype=bool), np.zeros(n, dtype=bool)
    if "ocean" in bc:
        series = head_series(
            bc["ocean"],
            axis,
            folder,
            coverage_policy=coverage_policy,
            label="model.boundaries.ocean",
        )
        ocean = ocean_mask(ground, dem_mask, series)
        out.append(_fixed_head("ocean", "top", column.idomain, np.flatnonzero(ocean), series))
    names = [name for name in bc if name != "ocean" and name not in SIDE_ORDER] + [
        side for side in SIDE_ORDER if side in bc
    ]
    for name in names:
        boundary = bc[name]
        cells = support_cells(grid, name, boundary)
        cells = cells[~dem_mask[cells]]
        if name not in SIDE_ORDER:
            held[cells] = True
        series = head_series(
            boundary,
            axis,
            folder,
            coverage_policy=coverage_policy,
            label=f"model.boundaries.{name}",
        )
        where = name if name in SIDE_ORDER else "top"
        out.append(
            _fixed_head(
                name,
                where,
                column.idomain,
                cells,
                series,
                static=boundary.constant if name in SIDE_ORDER else False,
            )
        )
    if drain is not None:
        series = drain_conductance(drain, axis, folder, coverage_policy)
        dropped = drop_mask | held
        out.append(drain_rows(grid, column, k, series, drain, dem_mask, ocean, dropped, sink))
    if check:
        check_heads_above_bottom(grid, column, tuple(b for b in out if isinstance(b, FixedHead)))
    return tuple(out)


# -- options, registries and rules -------------------------------------------------------


def check_series(series: Series, kind: str, *, non_negative: bool = False) -> None:
    """Check that the unit of `series` is one of `kind` and that its numbers can be read."""
    if series.unit is not None:
        to_si(1.0, series.unit, kind)
    numbers = written_numbers(series, kind)
    if not np.all(np.isfinite(numbers)):
        raise ValueError("values must be finite numbers")
    if non_negative and np.any(numbers < 0.0):
        raise ValueError("values must be >= 0")


def written_numbers(series: Series, kind: str) -> np.ndarray:
    """Every number written in `series`, records apart, in SI."""
    numbers: list[float] = []
    for part in (series, *(series.pieces or ())):
        plain = [*(part.values or ()), *(part.by_month or ()), *(part.by_season or {}).values()]
        if isinstance(part.value, str):
            numbers.append(read_si(part.value, kind))
        elif part.value is not None:
            plain.append(part.value)
        numbers += list(np.atleast_1d(to_si(np.asarray(plain, dtype=float), series.unit, kind)))
    return np.asarray(numbers, dtype=float)


class BoundaryOptions(Series):
    """[model.boundaries.<place>] a fixed head in m on a side, on the sea or on named cells."""

    choices = (
        {
            "value": (),
            "values": (),
            "path": RECORD_KEYS,
            "by_month": (),
            "by_season": (),
            "pieces": (),
            "level": (),
        },
    )

    level: Literal["mean", "record"] | None = user(
        None,
        unset="the head is written",
        examples=["mean"],
        description="For the ocean, how [data.sea_level] is read: the mean of the record for the "
        "whole run (mean), or its mean on each period (record). A steady period takes the mean of "
        "the record.",
    )
    cells: str | None = user(
        None,
        unset="the side of the model the table is named after",
        examples=["west"],
        description="Side of the model, or group of cells of the mesh, that holds this head.",
    )

    @model_validator(mode="after")
    def _is_written_once(self) -> BoundaryOptions:
        """The head is written in one way, or level reads it from the record of the sea level."""
        if self.level is None:
            super()._is_written_once()
            check_series(self, "length")
        return self


def check_boundaries(boundaries: dict[str, BoundaryOptions]) -> dict[str, BoundaryOptions]:
    """Refuse a `[model.boundaries]` table that names no place, or a key of another place."""
    for name, bc in boundaries.items():
        if name == "ocean" and bc.cells is not None:
            raise ValueError("boundaries.ocean is the cells under the sea level: remove cells")
        if name != "ocean" and bc.level is not None:
            raise ValueError(f"boundaries.{name}: level is for ocean, write a head")
        if name not in BOUNDARIES and bc.cells is None:
            raise ValueError(
                f"boundaries.{name}: write {', '.join(BOUNDARIES)}, or add cells = '<cell group>'"
            )
    return boundaries


Conductance = Annotated[
    float, BeforeValidator(lambda v: read_si(v, "diffusivity"), json_schema_input_type=float | str)
]


class DrainOptions(Options):
    """[model] drain: drainage at the ground, `true`, a conductance, or a table."""

    conductance: Series | None = user(
        None,
        unit="m2/s",
        unset="K * area of the cell / bed_thickness",
        examples=["1e-3 m2/s"],
        description="Conductance of the drain of one cell. A larger one keeps the water table "
        "closer to the ground. 0 reads it from K, as when it is unset.",
    )
    bed_thickness: Length = expert(
        1.0,
        gt=0.0,
        description="Thickness the water crosses to come out, when the conductance is read from "
        "K. A thinner one drains more easily.",
    )
    floor: Conductance = dev(
        1e-12,
        ge=0.0,
        unit="m2/s",
        description="Least conductance of a drain. It keeps every open cell drained where K is "
        "nearly 0.",
    )
    band_depth: Length = expert(
        0.0,
        ge=0.0,
        description="Depth under the ground over which the drainage grows to its full rate. The "
        "drain then sits at half of it. A deeper band helps the solver converge.",
    )
    skip_depressions: bool = expert(
        False,
        description="Close the drain of the cells of closed depressions, where the water cannot "
        "run away.",
    )
    cells: str | None = user(
        None,
        unset="every open cell",
        examples=["west"],
        description="Side of the model, or group of cells of the mesh, that drains. Read by "
        "MODFLOW only.",
    )

    short_form = {"description": "true, a conductance or a series of conductances"}

    @classmethod
    def expand(cls, value: Any) -> Any:
        """`true` is the default table, a bare value or a series is the conductance."""
        if value is True or value is False:
            return {} if value else None
        if isinstance(value, dict):
            series = BoundaryOptions.choices[0].keys() - {"level"}
            return {"conductance": value} if series & value.keys() else value
        return value if isinstance(value, Options) else {"conductance": value}

    @model_validator(mode="after")
    def _valid_conductance(self) -> DrainOptions:
        """conductance is a conductance, 0 or more."""
        if self.conductance is not None:
            check_series(self.conductance, "diffusivity", non_negative=True)
        return self


def drain_or_none(value: Any) -> Any:
    """`drain = false` is no drain."""
    return None if value is False else value


def refuse_a_steady_run_without_an_outlet(model, data, run, mesh) -> str | None:
    """Refuse a steady run whose recharge has nowhere to leave the aquifer."""
    if run.regime != "steady" or mesh.engine in LUMPED:
        return None
    rch = model.recharge
    fed = model.soil is not None or data.recharge is not None
    fed = fed or (rch is not None and rch.has_series and not rch.is_zero())
    if not fed or model.drain is not None or model.boundaries or model.streams or model.lakes:
        return None
    return (
        "a steady run with recharge has no outlet (no drain, boundary, stream or lake): "
        "write [model] drain = true"
    )


def refuse_a_sea_level_written_twice(model, data) -> str | None:
    """Refuse an ocean head written beside the sea level record that would replace it."""
    ocean = model.boundaries.get("ocean")
    if ocean is None or ocean.level is not None or data.sea_level is None:
        return None
    return 'boundaries.ocean writes a head and [data.sea_level] loads one: write { level = "mean" }'


def _set(drain: DrainOptions | None, key: str) -> bool:
    return drain is not None and getattr(drain, key) != DrainOptions.model_fields[key].default


BOUNDARIES = {
    "west": "west",
    "east": "east",
    "north": "north",
    "south": "south",
    "ocean": "top",
}
"""Named places of `[model.boundaries]` -> the face of the box, or the top."""


TRAITS = {
    "west": ("model.boundaries", lambda bc: "west" in bc),
    "east": ("model.boundaries", lambda bc: "east" in bc),
    "north": ("model.boundaries", lambda bc: "north" in bc),
    "south": ("model.boundaries", lambda bc: "south" in bc),
    "ocean": ("model.boundaries", lambda bc: "ocean" in bc),
    "drain": ("model.drain", lambda drain: drain is not None),
    "skip_depressions": ("model.drain", lambda drain: _set(drain, "skip_depressions")),
    "drain_band_depth": ("model.drain", lambda drain: _set(drain, "band_depth")),
    "drain_bed_thickness": ("model.drain", lambda drain: _set(drain, "bed_thickness")),
    "drain_floor": ("model.drain", lambda drain: _set(drain, "floor")),
    "drain_cells": ("model.drain", lambda drain: _set(drain, "cells")),
}

RULES = {
    "refuse_a_steady_run_without_an_outlet": (
        ("model", "data", "run", "mesh"),
        refuse_a_steady_run_without_an_outlet,
    ),
    "refuse_a_sea_level_written_twice": (("model", "data"), refuse_a_sea_level_written_twice),
}
