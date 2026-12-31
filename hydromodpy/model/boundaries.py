"""Heads of `[model.boundaries]` and surface drainage of `[model] drain`.

A fixed head holds the head `h` (m) on its cells. A general head exchanges `Q = C (h_far - h)`
(m3/s) with a water body of head `h_far` through a conductance `C` (m2/s). A drain takes
`Q = C (h - elev)` (m3/s) out of the aquifer while `h > elev`, with a conductance `C` in m2/s.
Without a written conductance, `C = K A / b`: cell conductivity `K` (m/s), cell area `A` (m2) and bed
thickness `b` (m). With a discharge band of depth `d`, the drain sits at `top - d / 2` and
`C` is scaled by `b / d` (a conductance read from K then becomes `K A / d`). The sea holds
every active cell whose ground stands at or under the highest level of its series.

A cell claimed by several fixed heads is written once, held by the most physical claimant:
the sea, then a group of cells named by the user, then a side of the box, which is only
where the model stops. Of two sides that meet at a corner, the later of `SIDE_ORDER` wins.

Each class of boundary says three things the rest of the library reads: `per_period`, its fields
whose first axis is the stress period, `traits`, the names of `TRAITS` it answers for, and `budget`,
the field of its flux. A new class needs nothing else outside this file but its writer in a solver.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

import numpy as np
from pydantic import BeforeValidator, model_validator

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.events import warn
from hydromodpy.grid import Grid
from hydromodpy.mesh.cells import label_cells, side_cells
from hydromodpy.mesh.inputs import LUMPED
from hydromodpy.model.column import Column, top_active_layer
from hydromodpy.model.dated import RECORD_KEYS, Series, period_values
from hydromodpy.options import Options, dev, expert, user
from hydromodpy.time import TimeAxis, undated
from hydromodpy.units import Length, read_si, to_si

# %% constants
SIDE_ORDER = ("west", "east", "north", "south")
"""Box sides in merge order: a later side wins a corner cell shared by two sides."""


# %% options
def check_series(series: Series, kind: str, *, non_negative: bool = False) -> None:
    """Check that the unit of `series` is one of `kind` and that its numbers can be read.

    Parameters
    ----------
    series : Series
        Series written in the project.
    kind : str
        Physical kind the unit must belong to.
    non_negative : bool, optional
        True to refuse negative values.

    Raises
    ------
    ValueError
        When the unit does not fit, a number is not finite, or a value is negative.
    """
    if series.unit is not None:
        to_si(1.0, series.unit, kind)
    numbers = written_numbers(series, kind)
    if not np.all(np.isfinite(numbers)):
        raise ValueError("values must be finite numbers")
    if non_negative and np.any(numbers < 0.0):
        raise ValueError("values must be >= 0")


def written_numbers(series: Series, kind: str) -> np.ndarray:
    """Every number written in `series`, records apart, in SI.

    Parameters
    ----------
    series : Series
        Series written in the project.
    kind : str
        Physical kind of the quantity.

    Returns
    -------
    np.ndarray
        Written numbers in SI.
    """
    numbers: list[float] = []
    for part in (series, *(series.pieces or ())):
        plain = [*(part.values or ()), *(part.by_month or ()), *(part.by_season or {}).values()]
        if isinstance(part.value, str):
            numbers.append(read_si(part.value, kind))
        elif part.value is not None:
            plain.append(part.value)
        numbers += list(np.atleast_1d(to_si(np.asarray(plain, dtype=float), series.unit, kind)))
    return np.asarray(numbers, dtype=float)


Conductance = Annotated[
    float, BeforeValidator(lambda v: read_si(v, "diffusivity"), json_schema_input_type=float | str)
]


class BoundaryOptions(Series):
    """[model.boundaries.<place>] a head in m on a side, on the sea or on named cells.

    The cells are held at this head, or exchange with a water body of this head when `conductance`
    is written.
    """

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
    conductance: Conductance | None = user(
        None,
        gt=0.0,
        unit="m2/s",
        unset="the cells are held at the head",
        examples=["1e-4 m2/s"],
        description="Makes the head the one of a far water body: each cell takes conductance * "
        "(head - head of the cell) from it, or gives it when it is lower. It is the conductance of "
        "one cell, shared by its layers by thickness, so smaller cells need a smaller one. Read by "
        "MODFLOW 6 only.",
        words="GHB general head boundary",
        fit="log",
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
        if name == "ocean" and bc.conductance is not None:
            raise ValueError("boundaries.ocean is held at the sea level: remove conductance")
        if name == "stream" and bc.conductance is not None:
            # the discharge counts the flux of its fixed heads, and would miss this exchange
            raise ValueError(
                "boundaries.stream is a river held at its head: write [model.streams] for a river "
                "with a bed, or give the boundary another name"
            )
        if name != "ocean" and bc.level is not None:
            raise ValueError(f"boundaries.{name}: level is for ocean, write a head")
        if name not in BOUNDARIES and bc.cells is None:
            raise ValueError(
                f"boundaries.{name}: write {', '.join(BOUNDARIES)}, or add cells = '<cell group>'"
            )
    return boundaries


class DrainOptions(Options):
    """[model] drain: drainage at the ground, `true`, a conductance, or a table."""

    conductance: Series | None = user(
        None,
        unit="m2/s",
        unset="K * area of the cell / bed_thickness",
        examples=["1e-3 m2/s"],
        description="Conductance of the drain of one cell. A larger one keeps the water table "
        "closer to the ground. 0 reads it from K, as when it is unset.",
        fit="log",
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
    area_ratio: float = dev(
        2.0,
        gt=1.0,
        unit="-",
        description="A warning says when `conductance` is written and the largest drained cell is "
        "this many times larger than the smallest.",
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
        """`true` is the default table, a bare value or a series is the conductance.

        Parameters
        ----------
        value : Any
            Value written for `[model] drain`.

        Returns
        -------
        Any
            Table form, None for `false`.
        """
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
    """`drain = false` is no drain.

    Parameters
    ----------
    value : Any
        Value written for `[model] drain`.

    Returns
    -------
    Any
        None for `false`, else the value unchanged.
    """
    return None if value is False else value


# %% records
@dataclass(frozen=True)
class FixedHead:
    """A fixed head on its rows, one head per period (m).

    Parameters
    ----------
    name : str
        Name of the boundary, `merged` after the merge.
    where : str
        Side of a `west`, `east`, `north` or `south` boundary, else `"top"`, empty after the merge.
    layers : np.ndarray
        Layer of each row, (n,).
    cells : np.ndarray
        Cell id of each row, (n,).
    head : np.ndarray
        Head of each period and row, (nper, n), in m.
    static : bool, optional
        True for a side held by one value for the whole run, which MODFLOW-NWT writes as
        constant-head cells.
    boundary : np.ndarray | None, optional
        Boundary name of each row, set by `model.boundaries.merge_fixed_heads`, None before.
    """

    per_period: ClassVar = ("head",)
    traits: ClassVar = ("west", "east", "north", "south", "ocean")
    budget: ClassVar = "budget_constant_head"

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

    Parameters
    ----------
    layers : np.ndarray
        Layer of each drain row, (n,).
    cells : np.ndarray
        Cell id of each drain row, (n,).
    elevation : np.ndarray
        Drain elevation, (n,), in m.
    conductance : np.ndarray
        Conductance in m2/s, (n,) when constant over the run, else (k, n).
    periods : np.ndarray | None, optional
        Stress periods where the configured conductance changes, (k,), period 0 first, None when
        constant.
    """

    per_period: ClassVar = ("conductance",)
    traits: ClassVar = ("drain",)
    budget: ClassVar = "budget_drain"

    layers: np.ndarray  # int64 (n,)
    cells: np.ndarray  # int64 (n,)
    elevation: np.ndarray  # m, (n,)
    conductance: np.ndarray  # m2/s, (n,) or (k, n)
    periods: np.ndarray | None = None  # int64 (k,), None = constant


@dataclass(frozen=True)
class GeneralHead:
    """An exchange with a far water body of known head, through a conductance.

    Parameters
    ----------
    name : str
        Name of the boundary.
    layers : np.ndarray
        Layer of each row, (n,).
    cells : np.ndarray
        Cell id of each row, (n,).
    head : np.ndarray
        Head of the water body for each period and row, (nper, n), in m.
    conductance : np.ndarray
        Conductance of each row, (n,), in m2/s.
    """

    per_period: ClassVar = ("head",)
    traits: ClassVar = ("general_head",)
    budget: ClassVar = "budget_general_head"

    name: str
    layers: np.ndarray  # int64 (n,)
    cells: np.ndarray  # int64 (n,)
    head: np.ndarray  # m, (nper, n)
    conductance: np.ndarray  # m2/s, (n,)


def traits_read(kinds: Iterable[type]) -> frozenset[str]:
    """The names of `TRAITS` a solver reads through its boundary classes.

    Parameters
    ----------
    kinds : Iterable[type]
        Boundary classes the solver reads, its `BOUNDARY_TYPES`.

    Returns
    -------
    frozenset[str]
        Their traits, for the `SUPPORTS` of the solver.
    """
    return frozenset(trait for kind in kinds for trait in kind.traits)


# %% cells, heads and conductances
def resolve_cells(grid: Grid, label: str, where: str) -> np.ndarray:
    """Sorted cell ids selected by a side name (`west`, ...) or mesh label.

    Parameters
    ----------
    grid : Grid
        Mesh of the model. From `Given.grid`.
    label : str
        Side name or cell group label. From `BoundaryOptions.cells` or `DrainOptions.cells`.
    where : str
        Key named in the refusal.

    Returns
    -------
    np.ndarray
        Sorted cell ids.

    Raises
    ------
    ConfigError
        When the label matches no cell group (E101).
    """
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
    """Sorted cell ids of one fixed-head boundary: its `cells` label, else its side.

    Parameters
    ----------
    grid : Grid
        Mesh of the model. From `Given.grid`.
    name : str
        Name of the boundary table. Set in `model.boundaries.build_boundaries`.
    bc : BoundaryOptions
        Table `[model.boundaries.<name>]`. From `model.model.with_sea_level`.

    Returns
    -------
    np.ndarray
        Sorted cell ids.

    Raises
    ------
    ConfigError
        When the boundary has neither a side name nor a matching cell group (E101).
    """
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
    """Head per period in m, float64 `(nper,)`.

    Parameters
    ----------
    bc : BoundaryOptions
        Table of one fixed head. From `model.model.with_sea_level`.
    time : TimeAxis
        Stress periods of the run. Set in `model.boundaries.build_boundaries`.
    folder : Path
        Folder that a record path is relative to. From `Given.folder`.
    coverage_policy : str, optional
        What to do when a record does not cover a period. From `Given.policy`.
    label : str, optional
        Key named in a refusal.

    Returns
    -------
    np.ndarray
        Head of each period in m, (nper,).

    Raises
    ------
    ConfigError
        When `level` is set, which needs a sea level record, or the series is unreadable (E101).
    """
    if bc.level is not None:
        raise ConfigError(
            f"{label}: level = {bc.level!r} needs a sea level record under [data.sea_level]",
            code="E101",
        )
    return period_values(bc, time, "length", folder, coverage_policy=coverage_policy, label=label)


def drain_conductance(
    drain: DrainOptions, time: TimeAxis, folder: Path, coverage_policy: str = "refuse"
) -> np.ndarray:
    """Drain conductance per period in m2/s, float64 `(nper,)`; 0 derives it from K.

    Parameters
    ----------
    drain : DrainOptions
        Table `[model] drain`. From `ModelOptions.drain`.
    time : TimeAxis
        Stress periods of the run. Set in `model.boundaries.build_boundaries`.
    folder : Path
        Folder that a record path is relative to. From `Given.folder`.
    coverage_policy : str, optional
        What to do when a record does not cover a period. From `Given.policy`.

    Returns
    -------
    np.ndarray
        Conductance of each period in m2/s, (nper,), 0 to derive it from K.

    Raises
    ------
    ConfigError
        When a value is negative or the series is unreadable (E101).
    """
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
    """Active `(layer, cell)` rows for `cells`, layer by layer.

    Parameters
    ----------
    idomain : np.ndarray
        Activity (nlay, n), positive where active, from `Column.idomain`.
    cells : np.ndarray
        Cell ids. Set in `model.boundaries.build_boundaries`.

    Returns
    -------
    layers : np.ndarray
        Layer of each active row.
    cells : np.ndarray
        Cell id of each active row.
    """
    layers, rows = [], []
    cells = np.asarray(cells, dtype=np.int64)
    for ilay in range(idomain.shape[0]):
        kept = cells[np.asarray(idomain[ilay, cells]) > 0]
        layers.append(np.full(kept.size, ilay, dtype=np.int64))
        rows.append(kept)
    return np.concatenate(layers), np.concatenate(rows)


def ocean_mask(ground: np.ndarray, dem_mask: np.ndarray, series: np.ndarray) -> np.ndarray:
    """Active cells at or below the highest sea level of `series`.

    Parameters
    ----------
    ground : np.ndarray
        Ground altitude of each cell, (n,), in m. Set in `model.boundaries.build_boundaries`.
    dem_mask : np.ndarray
        True on the closed cells, (n,). Set in `model.boundaries.build_boundaries`.
    series : np.ndarray
        Sea level of each period, in m, from `model.boundaries.head_series`.

    Returns
    -------
    np.ndarray
        Boolean mask (n,) of the sea cells.
    """
    series = np.asarray(series, dtype=float)
    if series.size == 0:
        return np.zeros(np.asarray(ground).size, dtype=bool)
    return (~np.asarray(dem_mask, dtype=bool)) & (
        np.asarray(ground, dtype=float) <= float(np.max(series))
    )


# %% merging and checking the heads
def by_precedence(boundaries: tuple[FixedHead, ...]) -> list[FixedHead]:
    """Fixed heads from the weakest to the strongest claim, so that the last written wins.

    Parameters
    ----------
    boundaries : tuple[FixedHead, ...]
        Fixed heads of the model.

    Returns
    -------
    list[FixedHead]
        Same heads, sorted by claim.
    """
    named = len(SIDE_ORDER)
    rank = {side: i for i, side in enumerate(SIDE_ORDER)} | {"ocean": named + 1}
    return sorted(boundaries, key=lambda b: rank.get(b.name, named))


def merge_fixed_heads(boundaries: tuple[FixedHead, ...], nper: int) -> FixedHead | None:
    """Merge fixed heads to one row per `(layer, cell)`, kept by its strongest claimant.

    Parameters
    ----------
    boundaries : tuple[FixedHead, ...]
        Fixed heads of the model.
    nper : int
        Number of stress periods.

    Returns
    -------
    FixedHead | None
        Merged fixed head, None without boundaries.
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
    """Name a cell by row and column, or by id.

    Parameters
    ----------
    grid : Grid
        Mesh of the model. From `Given.grid`.
    layer : int
        Layer index. From `FixedHead.layers`.
    cell : int
        Cell id. From `FixedHead.cells`.

    Returns
    -------
    str
        Text for a refusal.
    """
    if grid.shape is not None:
        ncol = int(grid.shape[1])
        return f"layer {layer} row {cell // ncol} column {cell % ncol}"
    return f"layer {layer} cell {cell}"


def check_heads_above_bottom(
    grid: Grid, column: Column, heads: tuple[FixedHead | GeneralHead, ...]
) -> None:
    """Refuse a head below the bottom of its active cell, once the fixed heads are merged.

    Parameters
    ----------
    grid : Grid
        Mesh of the model. From `Given.grid`.
    column : Column
        Column of the model. Set in `model.boundaries.build_boundaries`.
    heads : tuple[FixedHead | GeneralHead, ...]
        Fixed heads before the merge, and general heads. Set in `model.boundaries.build_boundaries`.

    Raises
    ------
    SolverError
        When a head lies below the bottom of its active cell (E405).
    """
    if not heads:
        return
    fixed = tuple(b for b in heads if isinstance(b, FixedHead))
    merged = merge_fixed_heads(fixed, int(np.asarray(heads[0].head).shape[0]))
    rows = [] if merged is None else [(merged, merged.boundary)]
    rows += [(b, [b.name] * b.cells.size) for b in heads if isinstance(b, GeneralHead)]
    idomain = np.asarray(column.idomain)
    botm = np.asarray(column.botm, dtype=float)
    for row, names in rows:
        for i in range(row.layers.size):
            lay, cell = int(row.layers[i]), int(row.cells[i])
            if idomain[lay, cell] <= 0:
                continue
            bottom = float(botm[lay, cell])
            for kper in range(row.head.shape[0]):
                value = float(row.head[kper, i])
                if value < bottom:
                    raise SolverError(
                        f"model.boundaries.{names[i]}: head {value:.2f} m is below bottom "
                        f"{bottom:.2f} m of {_cell_name(grid, lay, cell)} in period {kper + 1}; "
                        "raise the head or remove the boundary",
                        code="E405",
                    )


# %% the drain rows
def _active_tops(column: Column) -> np.ndarray:
    """Top elevation (m) of the highest active layer of each cell, NaN where inactive.

    Parameters
    ----------
    column : Column
        Column of the model. Set in `model.boundaries.build_boundaries`.

    Returns
    -------
    np.ndarray
        Top altitude of each cell, (n,), in m.
    """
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

    Parameters
    ----------
    grid : Grid
        Mesh of the model. From `Given.grid`.
    column : Column
        Column of the model. Set in `model.boundaries.build_boundaries`.
    k : np.ndarray
        Hydraulic conductivity in m/s, (n,) or (nlay, n). Set in `model.model.build`.
    series : np.ndarray
        Conductance of each period in m2/s, 0 to derive it from K, from
        `model.boundaries.drain_conductance`.
    drain : DrainOptions
        Table `[model] drain`. From `ModelOptions.drain`.
    dem_mask : np.ndarray
        True on the closed cells, (n,). Set in `model.boundaries.build_boundaries`.
    ocean : np.ndarray
        True on the sea cells, (n,), from `model.boundaries.ocean_mask`.
    drop : np.ndarray
        True on the cells without drain, such as lakes, reaches and named heads, (n,). Set in
        `model.boundaries.build_boundaries`.
    sink : np.ndarray | None
        True on the closed depressions, (n,), from `model.descent.closed_depressions`, None when not
        asked.

    Returns
    -------
    Drain
        Drain rows of the model.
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
    if (series > 0.0).any() and cell_ids.size and areas.max() > drain.area_ratio * areas.min():
        warn(
            "[model.drain] conductance is the one of a cell, and the drained cells go from "
            f"{areas.min():.3g} to {areas.max():.3g} m2: a small cell drains up to "
            f"{areas.max() / areas.min():.0f} times more per m2 than a large one, so the result "
            "follows the mesh. Remove conductance to read it from K and the area of each cell"
        )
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


# %% every boundary of the Model
def _fixed_head(
    name: str,
    where: str,
    idomain: np.ndarray,
    cells: np.ndarray,
    series: np.ndarray,
    static: bool = False,
) -> FixedHead:
    """Build one fixed head on the active layers of its cells.

    Parameters
    ----------
    name : str
        Name of the boundary.
    where : str
        Side name, or `"top"`.
    idomain : np.ndarray
        Activity (nlay, n), positive where active, from `Column.idomain`.
    cells : np.ndarray
        Cell ids of the boundary. Set in `model.boundaries.build_boundaries`.
    series : np.ndarray
        Head of each period, in m. Set in `model.boundaries.build_boundaries`.
    static : bool, optional
        True for a side held by one value for the whole run. Set in
        `model.boundaries.build_boundaries`.

    Returns
    -------
    FixedHead
        Fixed head with the same series on every row.
    """
    layers, rows = active_layer_cells(idomain, cells)
    head = np.repeat(np.asarray(series, dtype=float)[:, None], layers.size, axis=1)
    return FixedHead(name=name, where=where, layers=layers, cells=rows, head=head, static=static)


def _general_head(
    name: str, column: Column, cells: np.ndarray, series: np.ndarray, conductance: float
) -> GeneralHead:
    """Build one general head on the active layers of its cells.

    Parameters
    ----------
    name : str
        Name of the boundary.
    column : Column
        Column of the model. Set in `model.boundaries.build_boundaries`.
    cells : np.ndarray
        Cell ids of the boundary. Set in `model.boundaries.build_boundaries`.
    series : np.ndarray
        Head of the water body in each period, in m. Set in `model.boundaries.build_boundaries`.
    conductance : float
        Conductance of one cell in m2/s, shared by its active layers in proportion to their
        thickness. From `BoundaryOptions.conductance`.

    Returns
    -------
    GeneralHead
        General head with the same series on every row.
    """
    layers, rows = active_layer_cells(column.idomain, cells)
    botm = np.asarray(column.botm, dtype=float)
    thick = np.vstack([np.asarray(column.top, dtype=float)[None, :], botm[:-1]]) - botm
    share = thick[layers, rows]
    share = share / np.bincount(rows, weights=share, minlength=botm.shape[1])[rows]
    head = np.repeat(np.asarray(series, dtype=float)[:, None], layers.size, axis=1)
    return GeneralHead(name, layers, rows, head, float(conductance) * share)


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
    """The heads of `[model.boundaries]`, then the drain rows of `[model] drain`.

    `ground` (m) sets the cells under the sea, `column` is the final column, `dem_mask` the
    closed cells, `drop_mask` the cells whose drain row goes (lakes, reaches) and `sink` the
    closed depressions. The cells of a named group held at a head take no drain, like the sea.
    Without a `drain`, only the heads are built.

    Parameters
    ----------
    bc : dict[str, BoundaryOptions]
        Tables of `[model.boundaries]` by place name. From `model.model.with_sea_level`.
    grid : Grid
        Mesh of the model. From `Given.grid`.
    ground : np.ndarray
        Ground altitude of each cell, (n,), in m. From `Column.ground`.
    k : np.ndarray
        Hydraulic conductivity of the cells, in m/s. Set in `model.model.build`.
    drain : DrainOptions | None, optional
        Table `[model] drain`, None to build the fixed heads only. From `ModelOptions.drain`.
    column : Column | None, optional
        Final column, None for one layer at the ground without the head check. Set in
        `model.model.build`.
    time : TimeAxis | None, optional
        Stress periods of the run, None for an undated run. From `Given.time`.
    folder : Path, optional
        Folder that record paths are relative to. From `Given.folder`.
    coverage_policy : str, optional
        What to do when a record does not cover a period. From `Given.policy`.
    dem_mask : np.ndarray | None, optional
        True on the closed cells, (n,), None for none. From `LakesOnMesh.no_ground`.
    drop_mask : np.ndarray | None, optional
        Cells whose drain row goes, lakes and reaches, (n,), None for none. Set in
        `model.model.boundaries_of`.
    sink : np.ndarray | None, optional
        True on the closed depressions, (n,), from `model.descent.closed_depressions`, None when not
        asked.

    Returns
    -------
    tuple
        Fixed and general heads, followed by the drain when it is given.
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
        if name not in SIDE_ORDER and boundary.conductance is None:
            held[cells] = True
        series = head_series(
            boundary,
            axis,
            folder,
            coverage_policy=coverage_policy,
            label=f"model.boundaries.{name}",
        )
        if boundary.conductance is not None:
            out.append(_general_head(name, column, cells, series, boundary.conductance))
            continue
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
        check_heads_above_bottom(grid, column, tuple(b for b in out if not isinstance(b, Drain)))
    return tuple(out)


# %% rules
def refuse_a_steady_run_without_an_outlet(model, data, run, mesh) -> str | None:
    """Refuse a steady run whose recharge has nowhere to leave the aquifer.

    Parameters
    ----------
    model : ModelOptions
        Options of `[model]`.
    data : object
        Options of `[data]`.
    run : RunOptions
        Options of `[run]`.
    mesh : MeshOptions
        Options of `[mesh]`.

    Returns
    -------
    str | None
        Refusal sentence, None when the run is accepted.
    """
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
    """Refuse an ocean head written beside the sea level record that would replace it.

    Parameters
    ----------
    model : ModelOptions
        Options of `[model]`.
    data : object
        Options of `[data]`.

    Returns
    -------
    str | None
        Refusal sentence, None when the sea level is written once.
    """
    ocean = model.boundaries.get("ocean")
    if ocean is None or ocean.level is not None or data.sea_level is None:
        return None
    return 'boundaries.ocean writes a head and [data.sea_level] loads one: write { level = "mean" }'


def _set(drain: DrainOptions | None, key: str) -> bool:
    """Test whether a key of the drain differs from its default.

    Parameters
    ----------
    drain : DrainOptions | None
        Table `[model] drain`, None without drain.
    key : str
        Field name of `DrainOptions`.

    Returns
    -------
    bool
        True when the drain exists and the key is changed.
    """
    return drain is not None and getattr(drain, key) != DrainOptions.model_fields[key].default


# %% registry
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
    "general_head": (
        "model.boundaries",
        lambda bc: any(one.conductance is not None for one in bc.values()),
    ),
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
