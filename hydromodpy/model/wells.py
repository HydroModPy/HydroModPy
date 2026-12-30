"""Wells of `[model.wells.<name>]`: one cell and one rate per period in m3/s, negative pumps.

A well sits at projected coordinates `at = [x, y]`, at a regular-grid cell `cell = [row, col]`,
or at a fraction of the mesh extent `share = [fx, fy]`, with an optional 0-based `layer`
(defaulting to the top active layer). Its `rate` is a `Series` in m3/s (negative extracts,
positive injects).
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import numpy as np
from pydantic import Field, model_validator

from hydromodpy.errors import ConfigError
from hydromodpy.events import warn
from hydromodpy.grid import Grid, locate
from hydromodpy.model.boundaries import check_series
from hydromodpy.model.column import Column, top_active_layer
from hydromodpy.model.dated import Series, period_values
from hydromodpy.options import Options, needs_one, user
from hydromodpy.time import TimeAxis


@dataclass(frozen=True)
class Well:
    """One well: its 0-based layer, cell id, and rate per period in m3/s (negative pumps).

    Parameters
    ----------
    name : str
        Name of the well in `[model.wells]`.
    layer : int
        Layer of the well, counted from 0.
    cell : int
        Cell id of the well.
    rate : np.ndarray
        Rate per period in m3/s, float64 (nper,), negative when the well pumps.
    """

    name: str
    layer: int
    cell: int
    rate: np.ndarray  # float64 (nper,) m3/s


def well_cell(grid: Grid, column: Column, well_id: str, options: WellOptions) -> tuple[int, int]:
    """Resolve the 0-based `(layer, cell)` of one well on `grid` and `column`.

    Parameters
    ----------
    grid : Grid
        Grid of the model. From `Prepared.grid` or set in `pipeline.trial._of_trial`.
    column : Column
        Layers and activity of each cell. Set in `model.model.build`.
    well_id : str
        Name of the well in `[model.wells]`. Set in `model.wells.build_wells`.
    options : WellOptions
        Place and layer of the well, from `[model.wells.<name>]`.

    Returns
    -------
    layer : int
        Layer of the well, counted from 0.
    cell : int
        Cell id of the well.

    Raises
    ------
    ConfigError
        When the address does not fit the mesh, or targets an inactive cell or a layer that does not
        exist.
    """
    where = f"model.wells.{well_id}"
    nlay, n = column.botm.shape[0], grid.n_cells
    if options.cell is not None:
        if grid.shape is None:
            raise ConfigError(
                f"{where}.cell [row, col] needs a regular mesh; use at = [x, y] or share = [x, y]",
                code="E101",
            )
        nrow, ncol = grid.shape
        row, col = options.cell
        if row < 0 or row >= nrow or col < 0 or col >= ncol:
            raise ConfigError(
                f"{where}.cell [{row}, {col}] is outside the ({nrow}, {ncol}) grid", code="E101"
            )
        cell = row * ncol + col
    else:
        west, south = grid.vertices.min(axis=0)
        east, north = grid.vertices.max(axis=0)
        x, y = well_point(options, west, south, east, north)
        cell = int(locate(grid, [[x, y]])[0])
        if cell < 0:
            raise ConfigError(
                f"{where} point ({x:g}, {y:g}) lies outside the mesh domain", code="E101"
            )
    layer = options.layer
    if layer is None:
        layer = int(top_active_layer(column.idomain)[cell])
        if layer < 0:
            raise ConfigError(
                f"{where} lies in an inactive column (cell {cell}); move it inside the catchment",
                code="E101",
            )
    if layer < 0 or layer >= nlay:
        raise ConfigError(f"{where}.layer = {layer} is outside 0..{nlay - 1}", code="E101")
    if cell < 0 or cell >= n or column.idomain[layer, cell] <= 0:
        raise ConfigError(
            f"{where} targets an inactive cell (layer {layer}, cell {cell}); move it inside the catchment",
            code="E101",
        )
    return layer, cell


def well_rates(
    well_id: str,
    options: WellOptions,
    time: TimeAxis,
    folder: Path,
    coverage_policy: str = "refuse",
) -> np.ndarray:
    """Rate of one well per period in m3/s, float64 `(nper,)` (negative pumps).

    Parameters
    ----------
    well_id : str
        Name of the well in `[model.wells]`. Set in `model.wells.build_wells`.
    options : WellOptions
        Rate of the well, from `[model.wells.<name>]`.
    time : TimeAxis
        Period axis of the run. From `pipeline.prepare.time_of`.
    folder : Path
        Folder where the relative paths of the options start. From `Given.folder`.
    coverage_policy : str, optional
        What to do with a period a record does not cover, from `[run] outside_record`.

    Returns
    -------
    np.ndarray
        Rate per period in m3/s, float64 (nper,), negative when the well pumps.

    Raises
    ------
    ConfigError
        When a rate is not finite.
    """
    rates = period_values(
        options.rate,
        time,
        "discharge",
        folder,
        coverage_policy=coverage_policy,
        label=f"model.wells.{well_id}.rate",
    )
    if not np.all(np.isfinite(rates)):
        raise ConfigError(f"model.wells.{well_id}.rate must be finite", code="E101")
    return rates


def build_wells(
    wells: dict[str, WellOptions],
    grid: Grid,
    column: Column,
    time: TimeAxis,
    folder: Path,
    coverage_policy: str = "refuse",
) -> tuple[Well, ...]:
    """Build every well of `[model.wells]` in declaration order.

    Parameters
    ----------
    wells : dict[str, WellOptions]
        Options of each well by name, from `[model.wells]`.
    grid : Grid
        Grid of the model. From `Prepared.grid` or set in `pipeline.trial._of_trial`.
    column : Column
        Layers and activity of each cell. Set in `model.model.build`.
    time : TimeAxis
        Period axis of the run. From `pipeline.prepare.time_of`.
    folder : Path
        Folder where the relative paths of the options start. From `Given.folder`.
    coverage_policy : str, optional
        What to do with a period a record does not cover, from `[run] outside_record`.

    Returns
    -------
    tuple[Well, ...]
        One well per entry of `wells`.
    """
    return tuple(
        Well(
            name=well_id,
            layer=layer,
            cell=cell,
            rate=well_rates(well_id, options, time, folder, coverage_policy),
        )
        for well_id, options in wells.items()
        for layer, cell in (well_cell(grid, column, well_id, options),)
    )


def warn_of_wells_on_a_fixed_head(wells: Iterable[Well], held: Collection[tuple[int, int]]) -> None:
    """Warn when a well is in a cell whose head is held, where its rate moves no water table.

    Parameters
    ----------
    wells : Iterable[Well]
        Wells of the model, from `model.wells.build_wells`.
    held : Collection[tuple[int, int]]
        (layer, cell) pairs with a fixed head, from `model.model.held_cells`.
    """
    names = [well.name for well in wells if (int(well.layer), int(well.cell)) in held]
    if names:
        warn(
            f"[model.wells] {', '.join(names)}: the head of the cell is held by [model.boundaries], "
            "which gives back all the well takes, so the well changes nothing around it. Move the "
            "well or the boundary"
        )


# -- options and rules -------------------------------------------------------------------

Index = Annotated[int, Field(ge=0)]
Coordinate = Annotated[float, Field(allow_inf_nan=False)]
ExtentShare = Annotated[float, Field(ge=0.0, le=1.0)]


class WellOptions(Options):
    """[model.wells.<name>] one well: where it sits, its layer and its rate."""

    choices = ({"at": (), "cell": (), "share": ()},)
    ties = (needs_one(None, "at", "cell", "share"),)

    at: tuple[Coordinate, Coordinate] | None = user(
        None,
        unit="m",
        unset="the well is placed by cell or share",
        examples=[[331250.0, 6785400.0]],
        description="Point [x, y] of the well in the CRS of the project.",
    )
    cell: tuple[Index, Index] | None = user(
        None,
        unset="the well is placed by at or share",
        examples=[[4, 12]],
        description="Cell [row, col] of the well, counted from 0, on a regular mesh.",
    )
    share: tuple[ExtentShare, ExtentShare] | None = user(
        None,
        unit="-",
        unset="the well is placed by at or cell",
        examples=[[0.5, 0.5]],
        description="Place of the well as shares of the width and the height of the mesh, from "
        "its south-west corner.",
    )
    layer: Index | None = user(
        None,
        unit="layers",
        unset="the highest active layer",
        examples=[1],
        description="Layer the well takes its water from, counted from 0.",
    )
    rate: Series = user(
        unit="m3/s",
        examples=["-50 m3/day", {"path": "pumping.csv", "unit": "m3/day"}],
        description="Discharge of the well. A negative rate pumps, a positive one injects.",
        fit="linear",
    )

    @model_validator(mode="after")
    def _rate_is_a_discharge(self) -> WellOptions:
        """rate is a discharge."""
        check_series(self.rate, "discharge")
        return self


def well_point(
    options: WellOptions, west: float, south: float, east: float, north: float
) -> tuple[float, float] | None:
    """The point of a well placed by coordinates or by shares of an extent, None for a cell.

    Parameters
    ----------
    options : WellOptions
        Place of the well, from `[model.wells.<name>]`.
    west : float
        West edge of the extent, in m. From `RasterGrid.xmin` or set in `model.wells.well_cell`.
    south : float
        South edge of the extent, in m. From `RasterGrid.ymin` or set in `model.wells.well_cell`.
    east : float
        East edge of the extent, in m. From `RasterGrid.xmax` or set in `model.wells.well_cell`.
    north : float
        North edge of the extent, in m. From `RasterGrid.ymax` or set in `model.wells.well_cell`.

    Returns
    -------
    tuple[float, float] | None
        Point (x, y) in m, None for a well placed by its cell.
    """
    if options.at is not None:
        return options.at
    if options.share is None:
        return None
    return (
        west + options.share[0] * (east - west),
        south + options.share[1] * (north - south),
    )


def refuse_a_cell_address_on_an_irregular_mesh(model, mesh) -> str | None:
    """Refuse `cell = [row, col]` on a mesh engine without rows and columns.

    Parameters
    ----------
    model : ModelOptions
        Section `[model]`, read for the cells of wells and stream reaches.
    mesh : MeshOptions
        Section `[mesh]`, read for its engine.

    Returns
    -------
    str | None
        Sentence of the refusal, None when nothing is wrong.
    """
    if mesh.engine == "regular":
        return None
    addressed = [
        f"model.wells.{well_id}.cell"
        for well_id, well in model.wells.items()
        if well.cell is not None
    ]
    addressed += [
        f"model.streams.{network_id}.reaches[{index}].cell"
        for network_id, network in model.streams.items()
        for index, reach in enumerate(network.reaches or [])
        if reach.cell is not None
    ]
    if not addressed:
        return None
    return (
        f"{', '.join(addressed)} counts rows and columns, which a {mesh.engine!r} mesh has "
        "not: write at = [x, y], or [mesh] engine = 'regular'"
    )


TRAITS = {"wells": ("model.wells", bool)}

RULES = {
    "refuse_a_cell_address_on_an_irregular_mesh": (
        ("model", "mesh"),
        refuse_a_cell_address_on_an_irregular_mesh,
    ),
}
