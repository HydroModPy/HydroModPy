"""Vertical discretization of an aquifer column into layers: bottoms (m) and idomain.

Between cell top elevation `top` (m) and aquifer base `bottom` (m), layer interfaces follow:
- `n` alone: equal shares, cumulative fraction p_k = k / n;
- `n` with `growth`: geometric thickening of ratio r = growth > 1, p_k = (1 - r^k) / (1 - r^n);
- `shares`: explicit fractions w_k summing to 1, p_k = sum_{j<=k} w_j;
- `surfaces`: explicit base per layer (thickness, depth below ground, altitude, or map),
  clamped between `bottom` and the interface above.

Where a surface-defined layer is thinner than `min_thickness`, `pinch_out` marks it as a
vertical pass-through cell (`idomain = -1`, Langevin et al. 2017) keeping the thickest layer
active when all pinch out, or pushes deeper bases down (`keep_min_thickness`).
"""

from __future__ import annotations

from dataclasses import dataclass
from math import isclose
from typing import Any, Literal

import numpy as np
from pydantic import Field, field_validator, model_validator

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.options import Options
from hydromodpy.units import Length

NODATA_M = -9999.0
"""Elevation of a cell outside the domain, below any land surface."""


@dataclass(frozen=True)
class LayerStack:
    """Layer bottoms (m) and cell activity flags (`idomain`), both shaped (nlay, ...)."""

    botm: np.ndarray
    idomain: np.ndarray


def layer_proportions(layers: Layers) -> np.ndarray:
    """Cumulative fraction of column thickness reached at the bottom of each layer."""
    if layers.shares is not None:
        return np.cumsum(np.asarray(layers.shares, dtype=float))
    n = layers.n
    k = np.arange(1, n + 1, dtype=float)
    if layers.growth is None:
        return k / n
    r = layers.growth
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
        elif layer.altitude is not None:
            raw = np.full_like(top, float(layer.altitude))
        else:
            raw = np.asarray(bases[layer.map], dtype=float).reshape(top.shape)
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
    invalid = np.asarray(invalid, dtype=bool)
    if layers.surfaces is not None:
        valid = ~invalid
        cells = {}
        for name, values in (bases or {}).items():
            sample = np.asarray(values, dtype=float)[valid]
            cells[name] = np.where(sample <= NODATA_M, np.nan, sample)
        interfaces = base_interfaces(top[valid], bottom[valid], layers.surfaces, cells)
        stack = pinch_out(
            interfaces, [layer.min_thickness for layer in layers.surfaces], layers.pinch_out
        )
        botm = np.full((len(layers.surfaces), *invalid.shape), NODATA_M)
        idomain = np.zeros((len(layers.surfaces), *invalid.shape), dtype=int)
        botm[:, valid], idomain[:, valid] = stack.botm, stack.idomain
        return LayerStack(botm=botm, idomain=idomain)
    props = layer_proportions(layers).reshape(-1, *([1] * top.ndim))
    botm = top[None, ...] - (top - bottom)[None, ...] * props
    botm[:, invalid] = NODATA_M
    idomain = np.broadcast_to(np.where(invalid, 0, 1), botm.shape).astype(int)
    return LayerStack(botm=botm, idomain=idomain)


def assert_bottom_below_top(top: np.ndarray, bottom: np.ndarray) -> None:
    """Refuse columns with no valid cells or with `bottom >= top` on any valid cell."""
    valid = np.isfinite(top) & np.isfinite(bottom) & (top > NODATA_M) & (bottom > NODATA_M)
    if not np.any(valid):
        raise ConfigError(
            "No finite valid cell overlaps top and bottom; check the DEM and [model] thickness or bottom.",
            code="E101",
        )
    bad = bottom[valid] >= top[valid]
    if np.any(bad):
        worst = float(np.max(bottom[valid] - top[valid]))
        raise ConfigError(
            f"Bottom is at or above top on {int(bad.sum())}/{bad.size} cell(s) "
            f"(max bottom - top = {worst:.6g} m); check [model] thickness or bottom.",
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


class SurfaceLayer(Options):
    """One entry of `layers.surfaces`: a named layer and where its base lies.

    The last layer has no base of its own, it ends on the aquifer bottom.
    """

    choices = ({"thickness": (), "depth": (), "altitude": (), "map": ()},)

    name: str = Field(description="Name of the layer, the one its properties are given under.")
    thickness: Length | None = Field(None, gt=0, description="Thickness under the layer above, m.")
    depth: Length | None = Field(None, gt=0, description="Depth of the base below the ground, m.")
    altitude: Length | None = Field(None, description="Altitude of the base, m.")
    map: str | None = Field(None, description="Name of a map of [data.maps], base altitude in m.")
    min_thickness: Length = Field(0.1, gt=0, description="Thickness under which it pinches out, m.")

    @property
    def has_base(self) -> bool:
        """Whether the entry places its own base."""
        return any(v is not None for v in (self.thickness, self.depth, self.altitude, self.map))


class Layers(Options):
    """[model.layers] how the column is cut in layers between the top and the aquifer bottom."""

    shorthand = "n"
    choices = ({"n": ("growth",), "shares": (), "surfaces": ("pinch_out",)},)

    n: int | None = Field(None, ge=1, description="Number of layers, 1 when nothing is written.")
    growth: float | None = Field(
        None, gt=1, description="Ratio of the thickness of a layer to the one above."
    )
    shares: list[float] | None = Field(
        None, min_length=1, description="Share of the column per layer, they sum to 1."
    )
    surfaces: list[SurfaceLayer] | None = Field(
        None, min_length=1, description="Named layers, from the top down."
    )
    pinch_out: Literal["pass_through", "keep_min_thickness"] = Field(
        "pass_through",
        description="A layer too thin lets water through, or keeps its min_thickness.",
    )

    @property
    def count(self) -> int:
        """The number of layers."""
        return len(self.shares or self.surfaces or ()) or int(self.n)

    @property
    def map_names(self) -> tuple[str, ...]:
        """The maps of [data.maps] the bases read."""
        return tuple(layer.map for layer in self.surfaces or () if layer.map is not None)

    @model_validator(mode="before")
    @classmethod
    def _one_layer_by_default(cls, value: Any) -> Any:
        if isinstance(value, dict) and all(
            value.get(k) is None for k in ("n", "shares", "surfaces")
        ):
            return {**value, "n": 1}
        return value

    @field_validator("shares")
    @classmethod
    def _shares_of_one_column(cls, value: list[float] | None) -> list[float] | None:
        if value is None:
            return None
        if any(v <= 0 for v in value) or not isclose(sum(value), 1.0, rel_tol=0.0, abs_tol=1e-6):
            raise ValueError(
                f"the shares must be positive and sum to 1, they sum to {sum(value):g}"
            )
        return value

    @field_validator("surfaces")
    @classmethod
    def _each_base_but_the_last(cls, value: list[SurfaceLayer] | None) -> list[SurfaceLayer] | None:
        if value is None:
            return None
        names = [layer.name for layer in value]
        if len(set(names)) != len(names):
            raise ValueError(f"two layers have the same name in {names}")
        for layer in value[:-1]:
            if not layer.has_base:
                raise ValueError(
                    f"layer {layer.name!r} needs a thickness, a depth, an altitude or a map"
                )
        if value[-1].has_base:
            raise ValueError(f"layer {names[-1]!r} is the last one, it ends on the aquifer bottom")
        return value


TRAITS = {
    "layers": ("model.layers", lambda layers: layers.surfaces is not None or layers.count > 1),
    "pass_through": (
        "model.layers",
        lambda layers: layers.surfaces is not None and layers.pinch_out == "pass_through",
    ),
}
