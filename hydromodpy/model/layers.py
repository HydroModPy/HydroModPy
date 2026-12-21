"""Vertical discretization of an aquifer column into layers: bottoms (m) and idomain.

Between cell top elevation `top` (m) and aquifer base `bottom` (m), layer interfaces follow:
- `constant`: equal shares, cumulative fraction p_k = k / nlay;
- `decay`: geometric thickening with ratio r = lay_decay > 1, p_k = (1 - r^k) / (1 - r^nlay);
- `list`: explicit fractions w_k summing to 1, p_k = sum_{j<=k} w_j;
- `surfaces`: explicit base per layer (thickness, depth below ground, elevation, or raster),
  clamped between `bottom` and the interface above.

Where a surface-defined layer is thinner than `min_thickness`, `pinch_out` marks it as a
vertical pass-through cell (`idomain = -1`, Langevin et al. 2017) keeping the thickest layer
active when all pinch out, or pushes deeper bases down (`keep_min_thickness`).
"""

from __future__ import annotations

from dataclasses import dataclass
from math import isclose
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.units import Length


@dataclass(frozen=True)
class LayerStack:
    """Layer bottoms (m) and cell activity flags (`idomain`), both shaped (nlay, ...)."""

    botm: np.ndarray
    idomain: np.ndarray


def layer_proportions(layers: Layers) -> np.ndarray:
    """Cumulative fraction of column thickness reached at the bottom of each layer."""
    if layers.genmtd_lay == "list":
        return np.cumsum(np.asarray(layers.lay_proportions, dtype=float))
    n = int(layers.nlay)
    k = np.arange(1, n + 1, dtype=float)
    if layers.genmtd_lay == "constant":
        return k / n
    r = float(layers.lay_decay)
    return (1.0 - r**k) / (1.0 - r**n)


def base_interfaces(
    top: np.ndarray, bottom: np.ndarray, layers: list[SurfaceLayer], bases: dict[str, np.ndarray]
) -> np.ndarray:
    """Compute `(nlay + 1, n)` interface elevations (m) clamped between `bottom` and `top`."""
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
                f"Base of layer {layer.name!r} is missing on {int(missing.sum())} cell(s); "
                "extend the base raster to cover the domain.",
                code="E101",
            )
        above = np.minimum(np.maximum(raw, bottom), above)
        interfaces.append(above)
    interfaces.append(np.minimum(bottom, above))
    return np.stack(interfaces)


def pinch_out(interfaces: np.ndarray, min_thickness: list[float], mode: str) -> LayerStack:
    """Resolve layers thinner than `min_thickness` (m) on valid cells."""
    z = np.array(interfaces, dtype=float, copy=True)
    nlay = z.shape[0] - 1
    minimum = np.asarray(min_thickness, dtype=float).reshape(nlay, 1)
    if mode == "keep_min_thickness":
        for k in range(nlay):
            z[k + 1] = np.minimum(z[k + 1], z[k] - minimum[k])
        return LayerStack(botm=z[1:], idomain=np.ones(z[1:].shape, dtype=int))
    thickness = z[:-1] - z[1:]
    active = thickness >= minimum
    empty = ~active.any(axis=0)
    thickest = np.argmax(thickness, axis=0)
    for k in range(nlay):
        active[k] |= empty & (thickest == k)
    # Give a thin layer's thickness to the active layer below, or to the one above at the base.
    for k in range(nlay):
        z[k + 1] = np.where(~active[k] & active[k + 1 :].any(axis=0), z[k], z[k + 1])
    for k in range(nlay - 1, -1, -1):
        z[k] = np.where(~active[k] & ~active[k + 1 :].any(axis=0), z[k + 1], z[k])
    return LayerStack(botm=z[1:], idomain=np.where(active, 1, -1))


def layer_stack(
    top: np.ndarray,
    bottom: np.ndarray,
    invalid: np.ndarray,
    layers: Layers,
    bases: dict[str, np.ndarray] | None = None,
) -> LayerStack:
    """Build layer bottoms (m) and `idomain` for all cells; invalid cells get nodata and 0."""
    top, bottom = np.asarray(top, dtype=float), np.asarray(bottom, dtype=float)
    invalid, nodata = np.asarray(invalid, dtype=bool), float(layers.nodata)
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
        botm[:, valid], idomain[:, valid] = stack.botm, stack.idomain
        return LayerStack(botm=botm, idomain=idomain)
    props = layer_proportions(layers).reshape(-1, *([1] * top.ndim))
    botm = top[None, ...] - (top - bottom)[None, ...] * props
    botm[:, invalid] = nodata
    idomain = np.broadcast_to(np.where(invalid, 0, 1), botm.shape).astype(int)
    return LayerStack(botm=botm, idomain=idomain)


def assert_bottom_below_top(top: np.ndarray, bottom: np.ndarray, nodata: float) -> None:
    """Refuse columns with no valid cells or with `bottom >= top` on any valid cell."""
    valid = np.isfinite(top) & np.isfinite(bottom) & (top > nodata) & (bottom > nodata)
    if not np.any(valid):
        raise ConfigError(
            "No finite valid cell overlaps top and bottom; check DEM and [domain.depth_model].",
            code="E101",
        )
    bad = bottom[valid] >= top[valid]
    if np.any(bad):
        worst = float(np.max(bottom[valid] - top[valid]))
        raise ConfigError(
            f"Bottom is at or above top on {int(bad.sum())}/{bad.size} cell(s) "
            f"(max bottom - top = {worst:.6g} m); check [domain.depth_model].",
            code="E101",
        )


def check_interfaces(top: np.ndarray, botm: np.ndarray, idomain: np.ndarray) -> None:
    """Verify every active cell (`idomain > 0`) has positive thickness and pass-through `>= 0`."""
    interfaces = np.vstack([np.asarray(top, dtype=float).reshape(1, -1), np.atleast_2d(botm)])
    thickness = interfaces[:-1] - interfaces[1:]
    domain = np.atleast_2d(idomain)
    with np.errstate(invalid="ignore"):
        bad = ((domain > 0) & ~(thickness > 0.0)) | ((domain < 0) & ~(thickness >= 0.0))
    if not bad.any():
        return
    layer, cell = (int(v) for v in np.argwhere(bad)[0])
    raise SolverError(
        f"{int(bad.sum())} cell(s) have non-positive thickness (first: layer {layer}, cell {cell}, "
        f"top {interfaces[layer, cell]:.3f} m, bottom {interfaces[layer + 1, cell]:.3f} m).",
        code="E405",
    )


# -- options, traits and rules -----------------------------------------------------------


class SurfaceLayer(BaseModel):
    """[[domain.layers.layer]] one layer entry for `genmtd_lay = 'surfaces'`."""

    model_config = ConfigDict(extra="forbid")
    name: str
    thickness: Length | None = Field(None, gt=0, description="Thickness below upper base, m.")
    depth: Length | None = Field(None, gt=0, description="Base depth below terrain, m.")
    elevation: Length | None = Field(None, description="Base elevation, m.")
    surface: str | None = None
    min_thickness: Length = Field(0.1, gt=0, description="Minimum thickness before pinch-out, m.")

    def _given_bases(self) -> list[str]:
        return [
            key
            for key, val in (
                ("thickness", self.thickness),
                ("depth", self.depth),
                ("elevation", self.elevation),
                ("surface", self.surface),
            )
            if val is not None
        ]

    @property
    def base_key(self) -> str | None:
        given = self._given_bases()
        return given[0] if given else None

    @model_validator(mode="after")
    def _one_base_at_most(self) -> SurfaceLayer:
        given = self._given_bases()
        if len(given) > 1:
            raise ValueError(
                f"Layer {self.name!r} sets its base with {' and '.join(given)}; keep one key only."
            )
        return self


class Layers(BaseModel):
    """[domain.layers] vertical discretization between terrain top and aquifer bottom."""

    model_config = ConfigDict(extra="forbid")
    genmtd_lay: Literal["constant", "decay", "list", "surfaces"] = "constant"
    nlay: int | None = 1
    lay_decay: float | None = None
    lay_proportions: list[float] | None = None
    layer: list[SurfaceLayer] | None = None
    pinch_out: Literal["pass_through", "keep_min_thickness"] = "pass_through"
    nodata: float = Field(-9999.0, description="No-data sentinel elevation, m.")

    @property
    def layer_count(self) -> int:
        if self.genmtd_lay == "list":
            return len(self.lay_proportions or ())
        if self.genmtd_lay == "surfaces":
            return len(self.layer or ())
        return int(self.nlay or 0)

    @property
    def base_names(self) -> tuple[str, ...]:
        if self.genmtd_lay != "surfaces":
            return ()
        return tuple(layer.surface for layer in self.layer or () if layer.surface is not None)

    @field_validator("lay_proportions")
    @classmethod
    def _proportions(cls, value: list[float] | None) -> list[float] | None:
        if value is None:
            return None
        if not value or any(v <= 0 for v in value):
            raise ValueError("lay_proportions must be a non-empty list of positive numbers.")
        if not isclose(sum(value), 1.0, rel_tol=0.0, abs_tol=1e-6):
            raise ValueError("lay_proportions must sum to 1.0.")
        return value

    @model_validator(mode="before")
    @classmethod
    def _nlay_of_a_list(cls, value):
        if isinstance(value, dict) and value.get("genmtd_lay") in ("list", "surfaces"):
            return {**value, "nlay": None}
        return value

    @model_validator(mode="after")
    def _cross_fields(self) -> Layers:
        if self.genmtd_lay in ("constant", "decay") and (self.nlay is None or self.nlay < 1):
            raise ValueError("nlay must be an integer >= 1.")
        if self.genmtd_lay == "decay" and (self.lay_decay is None or self.lay_decay <= 1.0):
            raise ValueError("lay_decay > 1.0 is required when genmtd_lay='decay'.")
        if self.genmtd_lay == "list" and self.lay_proportions is None:
            raise ValueError("lay_proportions is required when genmtd_lay='list'.")
        if self.genmtd_lay == "surfaces":
            self._check_layer_tables()
        elif self.layer is not None:
            raise ValueError(
                f"[[domain.layers.layer]] requires genmtd_lay='surfaces', got {self.genmtd_lay!r}."
            )
        return self

    def _check_layer_tables(self) -> None:
        layers = self.layer or []
        if not layers:
            raise ValueError("genmtd_lay='surfaces' requires at least one [[domain.layers.layer]].")
        names = [layer.name for layer in layers]
        if len(set(names)) != len(names):
            doubles = sorted({n for n in names if names.count(n) > 1})
            raise ValueError(f"Duplicate layer names in [[domain.layers.layer]]: {doubles}.")
        for layer in layers[:-1]:
            if layer.base_key is None:
                raise ValueError(
                    f"Layer {layer.name!r} needs a base (thickness, depth, elevation, or surface)."
                )
        if layers[-1].base_key is not None:
            raise ValueError(
                f"Last layer {layers[-1].name!r} must not set {layers[-1].base_key}; "
                "it ends on [domain.depth_model]."
            )


def layer_bases_match(domain, data) -> str | None:
    """Verify [domain.layers] base rasters and [data.layer_base] declare the same names."""
    declared = (
        set() if data.layer_base is None else {source.name for source in data.layer_base.sources}
    )
    read = set(domain.layers.base_names)
    if missing := sorted(read - declared):
        return f"[domain.layers] reads base rasters {missing} missing from [data.layer_base]."
    if unused := sorted(declared - read):
        return f"[data.layer_base] declares unused rasters {unused}; assign or remove them."
    return None


TRAITS = {
    "layers": ("domain.layers", lambda lay: lay.genmtd_lay == "surfaces" or lay.layer_count > 1),
    "pass_through": (
        "domain.layers",
        lambda lay: lay.genmtd_lay == "surfaces" and lay.pinch_out == "pass_through",
    ),
}

RULES = {
    "refuse_layer_bases_that_do_not_match": (("domain", "data"), layer_bases_match),
}
