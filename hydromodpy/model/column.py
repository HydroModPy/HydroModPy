"""The [domain] section and the column of each cell: top, layer bottoms, activity.

The top of a cell is the ground under it, the bottom of the aquifer sits a constant
thickness below (or on a flat substratum), and the layers split the column by fractions.
A solver names the rule that places the column (`modflow_column` for MODFLOW).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from hydromodpy.errors import ConfigError
from hydromodpy.grid import Grid
from hydromodpy.terrain.dem import Site


class ConstantThickness(BaseModel):
    """The aquifer bottom lies a constant depth under the ground."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["constant_thickness"] = "constant_thickness"
    thickness: float = Field(50.0, gt=0, description="Aquifer thickness under the ground, in m.")


class FlatSubstratum(BaseModel):
    """The aquifer bottom is flat, at least `min_gap` under the ground."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["flat_substratum"] = "flat_substratum"
    substratum_elevation: float = Field(0.0, description="Elevation of the flat bottom, in m.")
    min_gap: float = Field(
        1.0, gt=0, description="Least thickness kept where the ground is low, in m."
    )


class Layers(BaseModel):
    """[domain.layers] how the column is split."""

    model_config = ConfigDict(extra="forbid")
    genmtd_lay: Literal["constant"] = "constant"
    nlay: int = Field(1, gt=0, description="Number of layers.")
    pinch_out: Literal["pass_through"] = "pass_through"
    nodata: float = -9999.0


class DomainOptions(BaseModel):
    """[domain] the vertical extent of the aquifer."""

    model_config = ConfigDict(extra="forbid")
    zone_ids: list[str] = Field(default_factory=list)
    supports: dict = Field(default_factory=dict, description="Named supports (later lot).")
    depth_model: ConstantThickness | FlatSubstratum = Field(
        default_factory=ConstantThickness, discriminator="kind"
    )
    layers: Layers = Field(default_factory=Layers)


@dataclass(frozen=True)
class Column:
    """Top (n,), layer bottoms (nlay, n) and activity (nlay, n) of every cell, in m."""

    ground: np.ndarray
    top: np.ndarray
    botm: np.ndarray
    idomain: np.ndarray

    @property
    def thickness(self) -> np.ndarray:
        """Thickness of each layer of each cell, (nlay, n)."""
        upper = np.vstack([self.top[None, :], self.botm[:-1]])
        return upper - self.botm


def ground_of(grid: Grid, site: Site) -> np.ndarray:
    """Ground elevation of each cell: the DEM itself on a grid of its pixels, else its mean."""
    if grid.shape is not None and tuple(grid.shape) == tuple(site.dem.shape):
        return np.asarray(site.dem, dtype=float).reshape(-1)
    if grid.n_cells == 1:
        return np.array([np.nanmean(site.dem)])
    rows = np.clip(
        ((site.ymax - grid.centres[:, 1]) / site.dy).astype(int), 0, site.dem.shape[0] - 1
    )
    cols = np.clip(
        ((grid.centres[:, 0] - site.xmin) / site.dx).astype(int), 0, site.dem.shape[1] - 1
    )
    return np.asarray(site.dem, dtype=float)[rows, cols]


def bottom_of(ground: np.ndarray, domain: DomainOptions) -> np.ndarray:
    """Elevation of the aquifer bottom under each cell."""
    d = domain.depth_model
    if d.kind == "constant_thickness":
        return ground - float(d.thickness)
    flat = d.substratum_elevation
    if not np.any(ground > flat + d.min_gap):
        raise ConfigError(
            f"[domain.depth_model] no cell lies {d.min_gap} m above the flat bottom {flat} m",
            code="E101",
        )
    return np.where(ground > flat + d.min_gap, flat, ground - d.min_gap)


def modflow_column(grid: Grid, site: Site, domain: DomainOptions) -> Column:
    """The column MODFLOW reads: layer bottoms by constant fractions of the thickness."""
    ground = ground_of(grid, site)
    bottom = bottom_of(ground, domain)
    nlay = domain.layers.nlay
    invalid = ~np.isfinite(ground) | (ground <= domain.layers.nodata)
    fractions = np.arange(1, nlay + 1, dtype=float) / nlay
    botm = ground[None, :] - (ground - bottom)[None, :] * fractions.reshape(nlay, 1)
    botm[:, invalid] = domain.layers.nodata
    idomain = np.broadcast_to(np.where(invalid, 0, 1), botm.shape).astype(np.int32)
    top = np.where(invalid, domain.layers.nodata, ground)
    if np.any((top <= botm[0]) & (idomain[0] > 0)):
        raise ConfigError(
            "an active cell has its top at or under its bottom, check the thickness in [domain]",
            code="E101",
        )
    return Column(ground=ground, top=top, botm=botm, idomain=idomain)


COLUMNS = {"modflow_column": modflow_column}
