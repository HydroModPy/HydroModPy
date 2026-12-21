"""The [domain.layers] section and the layer bottoms and idomain it gives.

Shares of the column (`constant`, `decay`, `list`) keep every valid cell active. A layering
by `surfaces` gives each layer its own base, and a cell thinner than the minimum of its layer
pinches out, either as a vertical pass-through (idomain -1) or by moving the bases below.
Every function works on flat arrays of cells.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import isclose
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.units import Length

BASE_KEYS = ("thickness", "depth", "elevation", "surface")


class SurfaceLayer(BaseModel):
    """[[domain.layers.layer]] one layer of a layering by surfaces."""

    model_config = ConfigDict(extra="forbid")
    name: str = Field(description="Name of the layer, for example 'weathered'.")
    thickness: Length | None = Field(
        None,
        gt=0,
        description="Base this far below the base of the layer above, or the terrain, in m.",
    )
    depth: Length | None = Field(None, gt=0, description="Base this far below the terrain, in m.")
    elevation: Length | None = Field(None, description="Base at this elevation, in m.")
    surface: str | None = Field(
        None, description="Base read from the raster of this name under [data.layer_base]."
    )
    min_thickness: Length = Field(
        0.1,
        gt=0,
        description="Thinnest the layer may be, in m. [domain.layers] pinch_out acts below.",
    )

    @property
    def base_key(self) -> str | None:
        """The key that places the base, None for a layer that gives none."""
        given = [key for key in BASE_KEYS if getattr(self, key) is not None]
        return given[0] if given else None

    @model_validator(mode="after")
    def _one_base_at_most(self) -> SurfaceLayer:
        given = [key for key in BASE_KEYS if getattr(self, key) is not None]
        if len(given) > 1:
            raise ValueError(
                f"layer {self.name!r} gives its base with {' and '.join(given)}, "
                "give it with one key only"
            )
        return self


class Layers(BaseModel):
    """[domain.layers] how the aquifer between the top and its bottom is split."""

    model_config = ConfigDict(extra="forbid")
    genmtd_lay: Literal["constant", "decay", "list", "surfaces"] = Field(
        "constant",
        description="Equal layers, layers that thicken with depth, listed shares, or one base per layer.",
    )
    nlay: int | None = Field(
        1, description="Number of layers for constant and decay, ignored with list and surfaces."
    )
    lay_decay: float | None = Field(
        None, description="Thickness of each layer over the layer above it, above 1."
    )
    lay_proportions: list[float] | None = Field(
        None, description="Share of the thickness each layer takes from the top, summing to 1."
    )
    layer: list[SurfaceLayer] | None = Field(
        None, description="The layers from the top, with their bases, for surfaces."
    )
    pinch_out: Literal["pass_through", "keep_min_thickness"] = Field(
        "pass_through", description="What a layer thinner than its min_thickness becomes."
    )
    nodata: float = Field(-9999.0, description="No-data sentinel of the column, in m.")

    @property
    def layer_count(self) -> int:
        if self.genmtd_lay == "list":
            return len(self.lay_proportions or ())
        if self.genmtd_lay == "surfaces":
            return len(self.layer or ())
        return int(self.nlay or 0)

    @property
    def base_names(self) -> tuple[str, ...]:
        """Names of the [data.layer_base] rasters the layers read."""
        if self.genmtd_lay != "surfaces":
            return ()
        return tuple(layer.surface for layer in self.layer or () if layer.surface is not None)

    @field_validator("lay_proportions")
    @classmethod
    def _proportions(cls, value: list[float] | None) -> list[float] | None:
        if value is None:
            return None
        if not value:
            raise ValueError("lay_proportions cannot be empty")
        if any(v <= 0 for v in value):
            raise ValueError("lay_proportions values must be strictly positive")
        if not isclose(sum(value), 1.0, rel_tol=0.0, abs_tol=1e-6):
            raise ValueError("lay_proportions must sum to 1.0")
        return value

    @model_validator(mode="before")
    @classmethod
    def _nlay_of_a_list(cls, value):
        """The count comes from the list or the layer tables, so a written nlay is ignored."""
        if isinstance(value, dict) and value.get("genmtd_lay") in ("list", "surfaces"):
            return {**value, "nlay": None}
        return value

    @model_validator(mode="after")
    def _cross_fields(self) -> Layers:
        if self.genmtd_lay in ("constant", "decay"):
            if self.nlay is None:
                raise ValueError("nlay is required")
            if self.nlay < 1:
                raise ValueError("nlay must be >= 1")
        if self.genmtd_lay == "decay":
            if self.lay_decay is None:
                raise ValueError("lay_decay is required when genmtd_lay='decay'")
            if self.lay_decay <= 1.0:
                raise ValueError("lay_decay must be > 1.0 when genmtd_lay='decay'")
        if self.genmtd_lay == "list" and self.lay_proportions is None:
            raise ValueError("lay_proportions is required when genmtd_lay='list'")
        if self.genmtd_lay == "surfaces":
            self._check_the_layer_tables()
        elif self.layer is not None:
            raise ValueError(
                "[[domain.layers.layer]] is read only with genmtd_lay = 'surfaces', and "
                f"genmtd_lay is {self.genmtd_lay!r}: write genmtd_lay = 'surfaces', or remove "
                "the layer tables"
            )
        return self

    def _check_the_layer_tables(self) -> None:
        layers = self.layer or []
        if not layers:
            raise ValueError("genmtd_lay = 'surfaces' needs at least one [[domain.layers.layer]]")
        names = [layer.name for layer in layers]
        doubles = sorted({name for name in names if names.count(name) > 1})
        if doubles:
            raise ValueError(f"[[domain.layers.layer]] names a layer twice: {doubles}")
        for layer in layers[:-1]:
            if layer.base_key is None:
                raise ValueError(
                    f"layer {layer.name!r} gives no base, every layer but the last gives its "
                    "base with thickness, depth, elevation or surface"
                )
        if layers[-1].base_key is not None:
            raise ValueError(
                f"the last layer {layers[-1].name!r} gives its base with {layers[-1].base_key}, "
                "and it ends on the bottom of [domain.depth_model]: remove the key, or add a "
                "layer below it"
            )


@dataclass(frozen=True)
class LayerStack:
    """Layer bottoms and idomain of a stack, both (nlay, n_cells)."""

    botm: np.ndarray
    idomain: np.ndarray


def layer_proportions(layers: Layers) -> np.ndarray:
    """Cumulative share of the column reached at the bottom of each layer."""
    if layers.genmtd_lay == "list":
        return np.cumsum(np.asarray(layers.lay_proportions, dtype=float))
    n = int(layers.nlay)
    if layers.genmtd_lay == "constant":
        return np.arange(1, n + 1, dtype=float) / n
    index = np.arange(1, n + 1, dtype=float)
    return (1 - layers.lay_decay**index) / (1 - layers.lay_decay**n)


def base_interfaces(
    top: np.ndarray, bottom: np.ndarray, layers: list[SurfaceLayer], bases: dict[str, np.ndarray]
) -> np.ndarray:
    """The (nlay + 1, n) interfaces the layer bases give, each kept between the bottom and the layer above."""
    interfaces = [top]
    above = top
    for layer in layers[:-1]:
        if layer.thickness is not None:
            raw = above - float(layer.thickness)
        elif layer.depth is not None:
            raw = top - float(layer.depth)
        elif layer.elevation is not None:
            raw = np.full_like(top, float(layer.elevation))
        else:
            raw = np.asarray(bases[layer.surface], dtype=float).reshape(top.shape)
        missing = ~np.isfinite(raw)
        if missing.any():
            raise ConfigError(
                f"the base of layer {layer.name!r} has no value on {int(missing.sum())} cell(s) "
                "of the domain, the raster must cover the whole domain",
                code="E101",
            )
        above = np.minimum(np.maximum(raw, bottom), above)
        interfaces.append(above)
    interfaces.append(np.minimum(bottom, above))
    return np.stack(interfaces)


def pinch_out(interfaces: np.ndarray, min_thickness: list[float], mode: str) -> LayerStack:
    """Apply the pinch-out to the interfaces of valid cells.

    In pass_through a column with no layer left keeps its thickest one.
    """
    z = np.array(interfaces, dtype=float, copy=True)
    nlay = z.shape[0] - 1
    minimum = np.asarray(min_thickness, dtype=float).reshape(nlay, 1)
    if mode == "keep_min_thickness":
        for k in range(nlay):
            floor = z[k] - minimum[k]
            z[k + 1] = np.where(z[k + 1] > floor, floor, z[k + 1])
        return LayerStack(botm=z[1:], idomain=np.ones(z[1:].shape, dtype=int))
    thickness = z[:-1] - z[1:]
    active = thickness >= minimum
    empty = ~active.any(axis=0)
    thickest = np.argmax(thickness, axis=0)
    for k in range(nlay):
        active[k] |= empty & (thickest == k)
    # A thin layer with an active layer below gives it its thickness: its base rises to its top.
    for k in range(nlay):
        rises = ~active[k] & active[k + 1 :].any(axis=0)
        z[k + 1] = np.where(rises, z[k], z[k + 1])
    # A thin layer at the base gives it to the active layer above: its top falls to its base.
    for k in range(nlay - 1, -1, -1):
        falls = ~active[k] & ~active[k + 1 :].any(axis=0)
        z[k] = np.where(falls, z[k + 1], z[k])
    return LayerStack(botm=z[1:], idomain=np.where(active, 1, -1))


def layer_stack(
    top: np.ndarray,
    bottom: np.ndarray,
    invalid: np.ndarray,
    layers: Layers,
    bases: dict[str, np.ndarray] | None = None,
) -> LayerStack:
    """Layer bottoms and idomain of the cells. Invalid cells get the nodata sentinel and idomain 0.

    With shares the bottom of layer k is `top - (top - bottom) * allp[k]`. With surfaces each
    layer ends on its own base and a thin cell pinches out.
    """
    top = np.asarray(top, dtype=float)
    bottom = np.asarray(bottom, dtype=float)
    invalid = np.asarray(invalid, dtype=bool)
    nodata = float(layers.nodata)
    if layers.genmtd_lay == "surfaces":
        valid = ~invalid
        cells = {}
        for name, values in (bases or {}).items():
            sample = np.asarray(values, dtype=float)[valid]
            cells[name] = np.where(sample <= nodata, np.nan, sample)
        interfaces = base_interfaces(top[valid], bottom[valid], layers.layer, cells)
        stack = pinch_out(
            interfaces, [layer.min_thickness for layer in layers.layer], layers.pinch_out
        )
        botm = np.full((len(layers.layer), *invalid.shape), nodata)
        idomain = np.zeros((len(layers.layer), *invalid.shape), dtype=int)
        botm[:, valid] = stack.botm
        idomain[:, valid] = stack.idomain
        return LayerStack(botm=botm, idomain=idomain)
    allp = layer_proportions(layers)
    botm = top[None, ...] - ((top - bottom)[None, ...] * allp.reshape(-1, *([1] * top.ndim)))
    botm[:, invalid] = nodata
    idomain = np.broadcast_to(np.where(invalid, 0, 1), botm.shape).astype(int)
    return LayerStack(botm=botm, idomain=idomain)


def assert_bottom_below_top(top: np.ndarray, bottom: np.ndarray, nodata: float) -> None:
    """Refuse a bottom at or above the top on a valid cell, or no valid cell at all."""
    valid = np.isfinite(top) & np.isfinite(bottom) & (top > nodata) & (bottom > nodata)
    if not np.any(valid):
        raise ConfigError(
            "no finite overlapping valid cell between the top and the bottom surfaces, "
            "check the DEM and [domain.depth_model]",
            code="E101",
        )
    bad = bottom[valid] >= top[valid]
    if np.any(bad):
        raise ConfigError(
            "the bottom surface must be strictly below the top surface on valid cells "
            f"({int(bad.sum())}/{bad.size} violations, max(bottom - top)="
            f"{float(np.max(bottom[valid] - top[valid])):.6g}), check [domain.depth_model]",
            code="E101",
        )


def check_interfaces(top: np.ndarray, botm: np.ndarray, idomain: np.ndarray) -> None:
    """Refuse interfaces a read cell cannot hold: an active cell needs a positive thickness."""
    interfaces = np.vstack([np.asarray(top, dtype=float).reshape(1, -1), np.atleast_2d(botm)])
    thickness = interfaces[:-1] - interfaces[1:]
    domain = np.atleast_2d(idomain)
    with np.errstate(invalid="ignore"):
        bad = ((domain > 0) & ~(thickness > 0.0)) | ((domain < 0) & ~(thickness >= 0.0))
    if not bad.any():
        return
    layer, cell = (int(v) for v in np.argwhere(bad)[0])
    raise SolverError(
        f"{int(bad.sum())} cell(s) of the layer stack have a top below their bottom, first "
        f"layer {layer} cell {cell} (top {interfaces[layer, cell]:.3f} m, bottom "
        f"{interfaces[layer + 1, cell]:.3f} m, idomain {int(domain[layer, cell])}), "
        "an active cell needs a positive thickness",
        code="E405",
    )


def asks_for_layers(layers: Layers) -> bool:
    """More than one layer, or a layering by surfaces (it reads a base raster by name)."""
    return layers.genmtd_lay == "surfaces" or layers.layer_count > 1


def has_pass_through_cells(layers: Layers) -> bool:
    return layers.genmtd_lay == "surfaces" and layers.pinch_out == "pass_through"


def layer_bases_match(domain, data) -> str | None:
    """The rasters the layers read and the entries of [data.layer_base] must be the same names."""
    declared = (
        set() if data.layer_base is None else {source.name for source in data.layer_base.sources}
    )
    read = set(domain.layers.base_names)
    if read - declared:
        return (
            f"[domain.layers] reads the base surfaces {sorted(read - declared)}, and "
            "[data.layer_base] does not declare them: add one [[data.layer_base.sources]] "
            "entry per name, with its raster"
        )
    if declared - read:
        return (
            f"[data.layer_base] declares {sorted(declared - read)}, and no layer of "
            "[domain.layers] reads them as its surface: give a layer that surface, or remove "
            "the entries"
        )
    return None


TRAITS = {
    "layers": ("domain.layers", asks_for_layers),
    "pass_through": ("domain.layers", has_pass_through_cells),
}

RULES = {
    "refuse_layer_bases_that_do_not_match": (("domain", "data"), layer_bases_match),
}
