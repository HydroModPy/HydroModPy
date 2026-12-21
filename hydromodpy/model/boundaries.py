"""Boundary conditions, [flow.bc]: drains on the ground and fixed heads on the sides.

A boundary is a frozen dataclass that names its cells. The solver turns it into its own
package. A new kind of boundary is a dataclass here and a line of `BOUNDARIES`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from hydromodpy.errors import ConfigError
from hydromodpy.grid import Grid
from hydromodpy.units import read_si

SIDES = ("west", "east", "south", "north")


class BoundaryOptions(BaseModel):
    """[flow.bc.<id>] one boundary condition."""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    id: str
    kind: Literal["drain", "dirichlet"]
    value: float | str = Field(
        0.0, description="Drain conductance in m2/s (0 = from K), or fixed head in m."
    )
    units: str = Field("", description="Unit of `value`.")
    description: str = ""
    data_value: bool = False
    application_domain: str = Field(
        "top", description="'top' for a drain, '<side> side' for a fixed head."
    )


@dataclass(frozen=True)
class DrainRule:
    """How a drain conductance is set, from the common keys of [solver]."""

    bed_thickness: float = 1.0  # m, the bed a conductance derived from K crosses
    floor: float = 1e-12  # m2/s, the least conductance
    band_depth: float = 0.0  # m, depth of the drain band under the ground, 0 = on the ground


@dataclass(frozen=True)
class Drain:
    """A drain on each cell, at an elevation and with a conductance per cell."""

    cells: np.ndarray  # int64 cell indices
    elevation: np.ndarray  # m
    conductance: np.ndarray  # m2/s per cell


@dataclass(frozen=True)
class FixedHead:
    """A constant head on a set of cells, every layer.

    `where` is `top` for a head on every cell whose ground lies at or under it (a sea), or
    the side of the box it holds.
    """

    name: str
    where: str
    cells: np.ndarray
    head: np.ndarray  # m, one per cell


def side_cells(grid: Grid, side: str) -> np.ndarray:
    """Cells of a structured grid that touch one side of its box."""
    if grid.shape is None:
        raise ConfigError(
            f"a fixed head on the {side} side needs a structured grid, the mesh is {grid.engine}",
            code="E101",
        )
    rows, cols = grid.shape
    ids = np.arange(rows * cols).reshape(rows, cols)
    picked = {"west": ids[:, 0], "east": ids[:, -1], "north": ids[0, :], "south": ids[-1, :]}[side]
    return np.asarray(picked, dtype=np.int64)


def drain_conductance(
    value: float, k_top: np.ndarray, area: np.ndarray, rule: DrainRule
) -> np.ndarray:
    """Conductance of a drain per cell: the value given, or K times the area over the bed.

    A value at or under zero means "derive it from K", as the v2 reads a drainage of 0 m2/s.
    """
    if value > 0:
        return np.maximum(np.full(k_top.size, float(value)), rule.floor)
    return np.maximum(
        k_top.astype(float) * area.astype(float) / float(rule.bed_thickness), float(rule.floor)
    )


def drain_band(
    ground: np.ndarray, conductance: np.ndarray, rule: DrainRule
) -> tuple[np.ndarray, np.ndarray]:
    """Elevation and conductance of a drain spread over a band under the ground."""
    if rule.band_depth <= 0:
        return ground, conductance
    depth = float(rule.band_depth)
    return ground - depth / 2.0, conductance * float(rule.bed_thickness) / depth


def build_boundaries(
    bc: dict[str, BoundaryOptions],
    grid: Grid,
    ground: np.ndarray,
    k_top: np.ndarray,
    rule: DrainRule = DrainRule(),
) -> tuple:
    """The boundaries of the model from the [flow.bc] section, in the order of the section."""
    out = []
    for name, b in bc.items():
        if not b.enabled:
            continue
        if b.kind == "drain":
            if b.application_domain != "top":
                raise ConfigError(
                    f"[flow.bc.{name}] a drain sits on the 'top' in this version", code="E101"
                )
            value = read_si(b.value if not b.units else f"{b.value} {b.units}", "diffusivity")
            cells = np.arange(grid.n_cells, dtype=np.int64)
            cond = drain_conductance(value, k_top[cells], grid.area[cells], rule)
            elevation, cond = drain_band(ground[cells].copy(), cond, rule)
            out.append(Drain(cells=cells, elevation=elevation, conductance=cond))
        else:
            head = read_si(b.value if not b.units else f"{b.value} {b.units}", "length")
            side = b.application_domain.replace(" side", "").strip()
            if side == "top":
                cells = np.flatnonzero(np.isfinite(ground) & (ground <= head)).astype(np.int64)
            elif side in SIDES:
                cells = side_cells(grid, side)
            else:
                raise ConfigError(
                    f"[flow.bc.{name}] application_domain must be 'top' or '<side> side', got {b.application_domain!r}",
                    code="E101",
                )
            out.append(
                FixedHead(name=name, where=side, cells=cells, head=np.full(cells.size, head))
            )
    return tuple(out)


BOUNDARIES = {"drain": Drain, "dirichlet": FixedHead}
