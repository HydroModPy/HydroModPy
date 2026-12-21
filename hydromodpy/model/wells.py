"""Wells of [flow.sinks_sources.wells.<id>]: one cell and one rate per period, in m3/s, negative pumps.

The rate follows the solver sign convention: negative extracts, positive injects. A well takes
`flux` (one value or one per period, in `units`) or a `forcing` chronicle, never both.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hydromodpy.errors import ConfigError
from hydromodpy.grid import Grid, locate
from hydromodpy.model.column import Column, top_active_layer
from hydromodpy.model.dated import DatedForcing, period_values
from hydromodpy.time import TimeAxis
from hydromodpy.units import to_si

_NUMBERS = (int, float, np.integer, np.floating)
_UNITS_HINT = "must be compatible with m3/s (for example m3/day, m3/h, m3/s, l/s)"


def _int_index(value: object, axis: str) -> int:
    """One integer index of a well cell, with the v2 refusals."""
    if isinstance(value, bool) or not isinstance(value, _NUMBERS):
        raise TypeError(f"well.cell.{axis} must be an integer")
    numeric = float(value)
    if not numeric.is_integer():
        raise TypeError(f"well.cell.{axis} must be an integer")
    index = int(numeric)
    if index < 0:
        raise ValueError(f"well.cell.{axis} must be >= 0")
    return index


def _coerce_cell(value: object) -> tuple[int, int, int]:
    """The `cell` payload as a strict (lay, row, col) tuple."""
    if isinstance(value, dict):
        try:
            raw = [value["lay"], value["row"], value["col"]]
        except KeyError as exc:
            raise ValueError("well.cell mapping must define lay, row, and col") from exc
    elif isinstance(value, (list, tuple)):
        raw = list(value)
    else:
        raise TypeError("well.cell must be a mapping or a 3-item list [lay, row, col]")
    if len(raw) != 3:
        raise ValueError("well.cell must contain exactly 3 values: [lay, row, col]")
    return tuple(
        _int_index(item, axis) for axis, item in zip(("lay", "row", "col"), raw, strict=True)
    )


def _coerce_layer(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, _NUMBERS):
        raise TypeError("well.layer must be an integer")
    numeric = float(value)
    if not numeric.is_integer():
        raise TypeError("well.layer must be an integer")
    layer = int(numeric)
    if layer < 0:
        raise ValueError("well.layer must be >= 0")
    return layer


def _coerce_absolute(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, _NUMBERS):
        raise TypeError("well absolute coordinates must be numeric")
    numeric = float(value)
    if not np.isfinite(numeric):
        raise ValueError("well absolute coordinates must be finite")
    return numeric


def _coerce_relative(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, _NUMBERS):
        raise TypeError("well relative coordinates must be numeric")
    numeric = float(value)
    if not np.isfinite(numeric):
        raise ValueError("well relative coordinates must be finite")
    if numeric < 0.0 or numeric > 1.0:
        raise ValueError("well relative coordinates must be within [0, 1]")
    return numeric


class WellLocation(BaseModel):
    """[flow.sinks_sources.wells.<id>.location] where the well sits."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["cell", "absolute_xy", "relative_xy"] = Field(
        description="How the well is placed."
    )
    cell: tuple[int, int, int] | None = Field(
        None, description="[layer, row, column], 0-based, structured grids only."
    )
    layer: int | None = Field(
        None,
        description="Layer of the well, 0-based; unset takes the top active cell of the column.",
    )
    x: float | None = Field(None, description="Easting of the point in the projected CRS, in m.")
    y: float | None = Field(None, description="Northing of the point in the projected CRS, in m.")
    x_rel: float | None = Field(None, description="Share of the extent from west (0) to east (1).")
    y_rel: float | None = Field(
        None, description="Share of the extent from south (0) to north (1)."
    )

    _cell = field_validator("cell", mode="before")(_coerce_cell)
    _layer = field_validator("layer", mode="before")(_coerce_layer)
    _xy = field_validator("x", "y", mode="before")(_coerce_absolute)
    _rel = field_validator("x_rel", "y_rel", mode="before")(_coerce_relative)

    @model_validator(mode="after")
    def _of_its_kind(self) -> WellLocation:
        required = {
            "cell": ("cell",),
            "absolute_xy": ("x", "y"),
            "relative_xy": ("x_rel", "y_rel"),
        }[self.kind]
        optional = ("layer",)
        for name in ("cell", "layer", "x", "y", "x_rel", "y_rel"):
            present = getattr(self, name) is not None
            if (name in required and not present) or (name not in required + optional and present):
                raise ValueError(
                    f"well location kind {self.kind!r} takes exactly {list(required)}, with layer optional"
                )
        return self


class WellOptions(BaseModel):
    """[flow.sinks_sources.wells.<id>] one well."""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = Field(description="Whether this well pumps or injects. Required.")
    location: WellLocation = Field(description="Where the well sits.")
    flux: float | list[float] | None = Field(
        None,
        description="Rate in `units`, m3/s by default; negative pumps. One value or one per period.",
    )
    forcing: DatedForcing | None = Field(
        None, description="Rate chronicle that replaces flux, one value per period."
    )
    units: str = Field(
        "m3/s", description="Unit of flux and of the forcing values, a volume per time."
    )
    description: str = ""

    @field_validator("flux", mode="before")
    @classmethod
    def _numeric_flux(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, _NUMBERS + (list, tuple)):
            raise TypeError("well.flux must be numeric or a list of numeric values")
        if isinstance(value, _NUMBERS):
            items = [value]
        else:
            if len(value) == 0:
                raise ValueError("well.flux list cannot be empty")
            items = list(value)
        out = []
        for index, item in enumerate(items):
            if isinstance(item, bool) or not isinstance(item, _NUMBERS):
                raise TypeError(f"well.flux[{index}] must be numeric")
            numeric = float(item)
            if not np.isfinite(numeric):
                raise ValueError("well.flux must contain only finite values")
            out.append(numeric)
        return out[0] if isinstance(value, _NUMBERS) else out

    @field_validator("units")
    @classmethod
    def _discharge_unit(cls, value: str) -> str:
        try:
            to_si(1.0, value, "discharge")
        except ValueError:
            raise ValueError(f"well.units {_UNITS_HINT}. Got: {value!r}") from None
        return value

    @model_validator(mode="after")
    def _flux_or_forcing(self) -> WellOptions:
        if self.flux is None and self.forcing is None:
            raise ValueError("well requires either flux or forcing")
        if self.flux is not None and self.forcing is not None:
            raise ValueError("well.flux and well.forcing are mutually exclusive")
        if (
            self.forcing is not None
            and self.forcing.units is not None
            and "units" in self.model_fields_set
        ):
            try:
                forcing_factor = to_si(1.0, self.forcing.units, "discharge")
            except ValueError:
                raise ValueError(f"well.units {_UNITS_HINT}. Got: {self.forcing.units!r}") from None
            if to_si(1.0, self.units, "discharge") != 1.0 and forcing_factor != to_si(
                1.0, self.units, "discharge"
            ):
                raise ValueError(
                    f"well units = {self.units!r} and its forcing names the unit {self.forcing.units!r}. "
                    "Write the unit once: on the well, or on the forcing. A value written with its unit, "
                    "such as '100 m**3/day', names the unit of the forcing."
                )
        return self


@dataclass(frozen=True)
class Well:
    """One well: its layer and cell, and its rate per period in m3/s (negative pumps)."""

    name: str
    layer: int
    cell: int
    rate: np.ndarray  # float64 (nper,) m3/s


def well_cell(grid: Grid, column: Column, well_id: str, options: WellOptions) -> tuple[int, int]:
    """The (layer, cell) of one well, resolved on the grid, with the v2 refusals."""
    where = f"flow.sinks_sources.wells.{well_id}"
    location = options.location
    nlay, n = column.botm.shape[0], grid.n_cells
    if location.kind == "cell":
        lay, row, col = location.cell
        if grid.shape is None:
            raise ConfigError(
                f"{where}.cell [lay, row, col] addressing needs a regular grid; use a coordinate-based location on a triangle or Voronoi mesh.",
                code="E101",
            )
        nrow, ncol = grid.shape
        if row < 0 or row >= nrow:
            raise ConfigError(f"{where}.cell row is outside the grid.", code="E101")
        if col < 0 or col >= ncol:
            raise ConfigError(f"{where}.cell col is outside the grid.", code="E101")
        layer, cell = lay, row * ncol + col
    else:
        if location.kind == "absolute_xy":
            x, y = float(location.x), float(location.y)
        else:
            xmin, ymin = grid.vertices[:, 0].min(), grid.vertices[:, 1].min()
            xmax, ymax = grid.vertices[:, 0].max(), grid.vertices[:, 1].max()
            x = xmin + float(location.x_rel) * (xmax - xmin)
            y = ymin + float(location.y_rel) * (ymax - ymin)
        cell = int(locate(grid, [[x, y]])[0])
        if cell < 0:
            raise ConfigError(
                f"{where} coordinates ({x}, {y}) are outside the mesh domain.", code="E101"
            )
        layer = location.layer
        if layer is None:
            layer = int(top_active_layer(column.idomain)[cell])
            if layer < 0:
                raise ConfigError(
                    f"{where} lies in a column with no active cell (cell {cell}); place the well inside the catchment.",
                    code="E101",
                )
    if layer < 0 or layer >= nlay:
        raise ConfigError(
            f"{where} layer {layer} is outside the grid: valid layers are 0..{nlay - 1} (0-based).",
            code="E101",
        )
    if cell < 0 or cell >= n:
        raise ConfigError(f"{where} cell {cell} is outside the grid ({n} cells).", code="E101")
    if column.idomain[layer, cell] <= 0:
        raise ConfigError(
            f"{where} targets an inactive cell (layer {layer}, cell {cell}); place the well inside the catchment.",
            code="E101",
        )
    return layer, cell


def well_rates(
    well_id: str, options: WellOptions, time: TimeAxis, folder: Path, coverage_policy: str = "error"
) -> np.ndarray:
    """The rate of one well per period, in m3/s: the forcing, else the flux list rules of the v2."""
    where = f"flow.sinks_sources.wells.{well_id}"
    nper = int(time.ends.size)
    if options.forcing is not None:
        return np.asarray(
            period_values(
                options.forcing,
                time,
                "discharge",
                folder,
                units=options.units,
                coverage_policy=coverage_policy,
                label=f"{where}.forcing",
            ),
            dtype=float,
        )
    flux = options.flux
    if isinstance(flux, _NUMBERS) and not isinstance(flux, bool):
        vector = np.full(nper, float(flux), dtype=float)
    else:
        parsed = np.asarray(list(flux), dtype=float)
        if parsed.size == 1:
            vector = np.full(nper, float(parsed[0]), dtype=float)
        elif parsed.size == nper:
            vector = parsed.astype(float)
        elif nper == 1:
            vector = np.full(1, float(np.mean(parsed)), dtype=float)
        else:
            raise ConfigError(
                f"{where}.flux length ({parsed.size}) must be 1 or match nper ({nper}).",
                code="E101",
            )
    try:
        si = np.asarray(to_si(vector, options.units, "discharge"), dtype=float)
    except ValueError as exc:
        raise ConfigError(f"{where}: {exc}", code="E101") from exc
    if not np.all(np.isfinite(si)):
        raise ConfigError(f"{where}.flux must be finite.", code="E101")
    return si


def build_wells(
    wells: dict[str, WellOptions],
    grid: Grid,
    column: Column,
    time: TimeAxis,
    folder: Path,
    coverage_policy: str = "error",
) -> tuple[Well, ...]:
    """The wells of [flow.sinks_sources.wells], in the order of the table, the enabled ones."""
    out = []
    for well_id, options in wells.items():
        if not options.enabled or (options.flux is None and options.forcing is None):
            continue
        layer, cell = well_cell(grid, column, well_id, options)
        out.append(
            Well(
                name=well_id,
                layer=layer,
                cell=cell,
                rate=well_rates(well_id, options, time, folder, coverage_policy),
            )
        )
    return tuple(out)


def refuse_a_cell_address_on_an_irregular_mesh(flow, mesh) -> str | None:
    """A [lay, row, col] address on a mesh without rows and columns (v2 rule)."""
    if mesh.engine == "regular":
        return None
    sinks_sources = flow.sinks_sources
    addressed = [
        f"flow.sinks_sources.wells.{well_id}.location"
        for well_id, well in sinks_sources.wells.items()
        if well.location.kind == "cell"
    ]
    addressed += [
        f"flow.sinks_sources.sfr.{network_id}.reaches[{index}].cell"
        for network_id, network in sinks_sources.sfr.items()
        for index, reach in enumerate(network.reaches or [])
        if reach.cell is not None and reach.cell.kind == "cell"
    ]
    if not addressed:
        return None
    return (
        f"A cell is addressed by [lay, row, col] at {', '.join(addressed)}, and mesh.engine "
        f"is {mesh.engine!r}: only the 'regular' engine has rows and columns. Locate a well by "
        'coordinates (absolute_xy or relative_xy), or write [mesh] engine = "regular".'
    )


TRAITS = {
    "wells": (
        "flow.sinks_sources",
        lambda ss: any(w.enabled for w in getattr(ss, "wells", {}).values()),
    ),
}

RULES = {
    "refuse_a_cell_address_on_an_irregular_mesh": (
        ("flow", "mesh"),
        refuse_a_cell_address_on_an_irregular_mesh,
    ),
}
