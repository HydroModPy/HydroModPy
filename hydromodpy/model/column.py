"""The [domain] section and the column of each cell: top, layer bottoms, activity.

The top of a cell is the ground under it. The bottom of the aquifer comes from the depth
model, built on the raster of the DEM, and the layers split the column. A solver names the
rule that places the column, `modflow_column` (layers, any mesh) or `centre_column` (one layer).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from hydromodpy.errors import ConfigError, MeshError
from hydromodpy.grid import Grid
from hydromodpy.model import surface
from hydromodpy.model.layers import (
    Layers,
    assert_bottom_below_top,
    check_interfaces,
    layer_stack,
)
from hydromodpy.model.supports import SupportOptions
from hydromodpy.terrain.dem import Site
from hydromodpy.units import Length

FLAT_MIN_GAP = 1.0
"""Least thickness a flat substratum keeps where the ground is low, in m (the v2 value)."""

CROSSING_MIN_THICKNESS = 0.1
"""Least column kept under the lowered top of a cell a river crosses, in m (the v2 default)."""

COLUMN_SHARE = 0.1
"""A lowered top keeps at least this share of the column its centre sample gave."""

GRID_MATCH_RTOL = 1e-9
"""Relative gap tolerated between the bounds and steps of the DEM grid and of a regular grid."""


class ConstantThickness(BaseModel):
    """The aquifer bottom lies a constant depth under the ground."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["constant_thickness"] = "constant_thickness"
    thickness: Length = Field(50.0, gt=0, description="Aquifer thickness under the ground, in m.")


class FlatSubstratum(BaseModel):
    """The aquifer bottom is flat, at least 1 m under the ground."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["flat_substratum"] = "flat_substratum"
    substratum_elevation: Length = Field(0.0, description="Absolute elevation of the bottom, in m.")


class RasterSubstratum(BaseModel):
    """The aquifer bottom is the elevation raster of [data.substratum], shifted by `offset`."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["raster_substratum"] = "raster_substratum"
    offset: Length = Field(0.0, description="Vertical shift added to the substratum, in m.")
    min_thickness: Length = Field(
        1.0, gt=0, description="Least thickness kept under the ground, in m."
    )


class RasterThickness(BaseModel):
    """The aquifer thickness is the raster of [data.substratum], scaled and shifted."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["raster_thickness"] = "raster_thickness"
    offset: Length = Field(0.0, description="Vertical shift added to the bottom, in m.")
    min_thickness: Length = Field(
        1.0, gt=0, description="Least thickness kept under the ground, in m."
    )
    scale: float = Field(1.0, gt=0, description="Factor applied to the thickness raster.")


DepthModel = Annotated[
    ConstantThickness | FlatSubstratum | RasterSubstratum | RasterThickness,
    Field(discriminator="kind"),
]


class DomainOptions(BaseModel):
    """[domain] the vertical extent of the aquifer."""

    model_config = ConfigDict(extra="forbid")
    zone_ids: list[str] = Field(default_factory=list)
    supports: dict[str, SupportOptions] = Field(
        default_factory=dict, description="Named spatial supports of the properties (zones)."
    )
    depth_model: DepthModel = Field(default_factory=ConstantThickness)
    layers: Layers = Field(default_factory=Layers)


@dataclass(frozen=True)
class Column:
    """Ground and top (n,), layer bottoms and activity (nlay, n) of every cell, in m.

    `ground` is the elevation the solver adds nothing to. A cell with no valid column
    holds the nodata sentinel and is inactive on every layer.
    """

    ground: np.ndarray
    top: np.ndarray
    botm: np.ndarray
    idomain: np.ndarray

    @property
    def thickness(self) -> np.ndarray:
        """Thickness of each layer of each cell, (nlay, n)."""
        upper = np.vstack([self.top[None, :], self.botm[:-1]])
        return upper - self.botm


def top_active_layer(idomain: np.ndarray) -> np.ndarray:
    """First layer with idomain > 0 of each cell, -1 when the column has none (v2 rule)."""
    active = np.asarray(idomain) > 0
    return np.where(active.any(axis=0), np.argmax(active, axis=0), -1).astype(np.int64)


def substratum_of(
    top: np.ndarray, domain: DomainOptions, nodata: float, raster: np.ndarray | None = None
) -> np.ndarray:
    """The bottom of the aquifer on the grid of the DEM, a nodata cell staying at the sentinel."""
    d = domain.depth_model
    reads_raster = d.kind in ("raster_substratum", "raster_thickness")
    if raster is not None and not reads_raster:
        raise ConfigError(
            f"a substratum raster was given, and depth_model kind {d.kind!r} does not read "
            "one, remove [data.substratum] or change the kind",
            code="E101",
        )
    if raster is None and reads_raster:
        raise ConfigError(
            f"domain.depth_model kind {d.kind!r} reads the raster declared under "
            "[data.substratum], and none was given to the domain",
            code="E101",
        )
    if d.kind == "constant_thickness":
        return surface.shifted_down(top, d.thickness, nodata)
    if d.kind == "flat_substratum":
        return surface.flat_like(top, d.substratum_elevation, FLAT_MIN_GAP, nodata)
    hint = ": the catchment for geographic.domain_extent = 'watershed', the buffered box for 'box'"
    return surface.raster_bottom(
        top,
        raster,
        nodata=nodata,
        offset=d.offset,
        min_thickness=d.min_thickness,
        scale=d.scale if d.kind == "raster_thickness" else None,
        hint=hint,
    )


def bottom_under_lowered_top(
    top: np.ndarray,
    centroid_top: np.ndarray,
    bottom: np.ndarray,
    min_thickness: float,
    nodata: float,
) -> np.ndarray:
    """Bottom that follows a top lowered far under the centre sample.

    A lowered top that leaves less than `min_thickness`, or less than a tenth of the centre
    column, takes its bottom down with it and keeps the centre-sample thickness. Other cells
    are untouched, byte for byte.
    """
    valid = (
        np.isfinite(top)
        & np.isfinite(bottom)
        & np.isfinite(centroid_top)
        & (top > nodata)
        & (bottom > nodata)
        & (centroid_top > nodata)
    )
    column = np.maximum(centroid_top - bottom, float(min_thickness))
    floor = np.maximum(float(min_thickness), COLUMN_SHARE * column)
    follows = valid & (top < centroid_top) & (top - bottom < floor)
    if not follows.any():
        return bottom
    return np.where(follows, top - column, bottom)


def crossing_cells(grid: Grid) -> np.ndarray:
    """Cells a river chain crosses off their centre (lateral offset above zero)."""
    crossing = np.zeros(grid.n_cells, dtype=bool)
    for chain in grid.chains:
        if chain.family == "rivers" and chain.offset_m is not None:
            crossing[chain.cells[chain.offset_m > 0.0]] = True
    return crossing


def lower_crossing_cells(
    grid: Grid, site: Site, centroid_top: np.ndarray, bottom: np.ndarray, nodata: float
) -> np.ndarray:
    """Top of the centroid mode, the crossing cells taking the lowest DEM pixel they hold.

    The sample at the centre of a crossing cell lands on a bank, not on the thalweg. Every
    pixel of such a cell counts as channel and no thickness clamp acts here, the caller moves
    the bottom instead. The other cells keep the centre sample.
    """
    from hydromodpy.mesh.cells import zonal_top

    valid = (
        np.isfinite(centroid_top)
        & np.isfinite(bottom)
        & (centroid_top > nodata)
        & (bottom > nodata)
    )
    crossing = crossing_cells(grid) & valid
    if not crossing.any():
        return centroid_top
    dem = np.asarray(site.dem, dtype=float)
    return zonal_top(
        grid=grid,
        active=crossing,
        dem=dem,
        transform=site.transform,
        out_shape=dem.shape,
        centroid_top=centroid_top,
        nodata=site.nodata,  # the sentinel of the DEM, whatever [domain.layers] says
        channel_mask=np.ones(dem.shape, dtype=bool),
        channel_stat="min",
    ).top


def check_grid_matches_dem(grid: Grid, frame: surface.Frame) -> None:
    """Refuse a regular grid whose bounds or steps differ from the DEM grid it is extruded on."""
    nrow, ncol = grid.shape
    x, y = grid.vertices[:, 0], grid.vertices[:, 1]
    mesh = (float(x.min()), float(x.max()), float(y.min()), float(y.max()))
    dem = (frame.xmin, frame.xmax, frame.ymin, frame.ymax)
    extent = (abs(dem[1] - dem[0]), abs(dem[3] - dem[2]))
    steps = ((mesh[1] - mesh[0]) / ncol, (mesh[3] - mesh[2]) / nrow)
    gaps = [abs(mesh[i] - dem[i]) / extent[i // 2] for i in range(4)]
    # The steps are those of the DEM extent cut into the shape of the grid, as the resample gives.
    wanted = (extent[0] / ncol, extent[1] / nrow)
    gaps += [abs(steps[0] - wanted[0]) / wanted[0], abs(steps[1] - wanted[1]) / wanted[1]]
    if max(gaps) > GRID_MATCH_RTOL:
        raise MeshError(
            f"the regular mesh and the DEM grid it is extruded on differ: mesh bounds {mesh} and "
            f"steps {steps} against DEM bounds {dem}, both must describe the same grid to 1e-9 "
            "relative, mesh the domain on the DEM grid",
            code="E303",
        )


def surfaces_on_cells(
    grid: Grid,
    site: Site,
    domain: DomainOptions,
    substratum: np.ndarray | None,
    layer_bases: dict[str, np.ndarray] | None,
) -> tuple[np.ndarray, np.ndarray, dict[str, np.ndarray]]:
    """Top, bottom and layer bases of every cell, flat, nodata and NaN left where they have none.

    The surfaces are built on the DEM grid first. A regular grid of the DEM shape takes them as
    they are, another shape gets them resampled, and any other mesh samples them at its centres.
    """
    nodata = float(domain.layers.nodata)
    frame = surface.frame_of(site)
    dem = np.asarray(site.dem, dtype=float)
    bottom = substratum_of(dem, domain, frame.nodata, substratum)
    read, given = set(domain.layers.base_names), set(layer_bases or {})
    if read != given:
        raise ConfigError(
            f"[domain.layers] reads the base surfaces {sorted(read)}, and the domain was given "
            f"{sorted(given)}, declare them under [[data.layer_base.sources]]",
            code="E101",
        )
    bases = {
        name: surface.layer_base_on_top(dem, raster, name, frame.nodata)
        for name, raster in (layer_bases or {}).items()
    }
    if grid.shape is not None:
        check_grid_matches_dem(grid, frame)
        if tuple(grid.shape) != dem.shape:
            nrow, ncol = grid.shape

            def resample(values):
                return surface.resample_to_shape(values, frame, nrow, ncol, nodata)

            dem, bottom = resample(dem), resample(bottom)
            bases = {name: resample(values) for name, values in bases.items()}
        return (
            dem.reshape(-1),
            bottom.reshape(-1),
            {name: values.reshape(-1) for name, values in bases.items()},
        )
    x, y = grid.centres[:, 0], grid.centres[:, 1]
    centroid_top = surface.sample_bilinear(dem, frame, x, y)
    bottom = surface.sample_bilinear(bottom, frame, x, y)
    top = lower_crossing_cells(grid, site, centroid_top, bottom, nodata)
    bottom = bottom_under_lowered_top(top, centroid_top, bottom, CROSSING_MIN_THICKNESS, nodata)
    return (
        top,
        bottom,
        {name: surface.sample_bilinear(values, frame, x, y) for name, values in bases.items()},
    )


def modflow_column(
    grid: Grid,
    site: Site,
    domain: DomainOptions,
    *,
    substratum: np.ndarray | None = None,
    layer_bases: dict[str, np.ndarray] | None = None,
) -> Column:
    """The layered column of every cell.

    `substratum` is the raster of [data.substratum] and `layer_bases` the rasters of
    [data.layer_base], both on the grid of the DEM with NaN where they have no data.
    """
    nodata = float(domain.layers.nodata)
    top, bottom, bases = surfaces_on_cells(grid, site, domain, substratum, layer_bases)
    invalid = ~np.isfinite(top) | ~np.isfinite(bottom) | (top <= nodata) | (bottom <= nodata)
    top = np.where(invalid, nodata, top)
    bottom = np.where(invalid, nodata, bottom)
    assert_bottom_below_top(top, bottom, nodata)
    stack = layer_stack(top, bottom, invalid, domain.layers, bases)
    check_interfaces(top, stack.botm, stack.idomain)
    return Column(
        ground=top,
        top=top,
        botm=stack.botm,
        idomain=stack.idomain.astype(np.int32),
    )


def centre_column(
    grid: Grid,
    site: Site,
    domain: DomainOptions,
    *,
    substratum: np.ndarray | None = None,
    layer_bases: dict[str, np.ndarray] | None = None,
) -> Column:
    """The one-layer column, both surfaces sampled at the cell centres.

    A cell whose centre falls on no data takes the mean of its finite corners and stays NaN
    when none is finite. Layers are not read.
    """
    frame = surface.frame_of(site)
    dem = np.asarray(site.dem, dtype=float)
    bottom = substratum_of(dem, domain, frame.nodata, substratum)
    x, y = grid.centres[:, 0], grid.centres[:, 1]
    values = []
    for raster in (dem, bottom):
        sampled = surface.sample_bilinear(raster, frame, x, y)
        for cell in np.flatnonzero(~np.isfinite(sampled)).tolist():
            nodes = grid.cells[cell][grid.cells[cell] >= 0]
            corners = surface.sample_bilinear(
                raster, frame, grid.vertices[nodes, 0], grid.vertices[nodes, 1]
            )
            finite = corners[np.isfinite(corners)]
            sampled[cell] = float(np.nanmean(finite)) if finite.size else np.nan
        values.append(sampled)
    top, bottom = values
    active = np.isfinite(top) & np.isfinite(bottom)
    return Column(
        ground=top,
        top=top,
        botm=bottom[None, :],
        idomain=np.where(active, 1, 0).astype(np.int32)[None, :],
    )


def raster_depth_has_its_raster(domain, data) -> str | None:
    """A raster depth model reads [data.substratum], which must declare one raster."""
    kind = domain.depth_model.kind
    if kind in ("raster_substratum", "raster_thickness") and data.substratum is None:
        return (
            f"domain.depth_model kind = {kind!r} reads the raster declared under "
            "[data.substratum], declare it with one custom source"
        )
    return None


COLUMNS = {"modflow_column": modflow_column, "centre_column": centre_column}

RULES = {
    "refuse_a_raster_depth_without_its_substratum": (
        ("domain", "data"),
        raster_depth_has_its_raster,
    ),
}
