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
from pydantic import field_validator, model_validator

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.events import warn
from hydromodpy.options import Options, dev, user
from hydromodpy.units import Length

NODATA_M = -9999.0
"""Elevation of a cell outside the domain, below any land surface."""


@dataclass(frozen=True)
class LayerStack:
    """Layer bottoms (m) and cell activity flags (`idomain`), both shaped (nlay, ...).

    Parameters
    ----------
    botm : np.ndarray
        Bottom elevation of each layer in m, (nlay, ...).
    idomain : np.ndarray
        Activity flag of each cell, (nlay, ...): 1 active, -1 vertical pass-through, 0 outside the
        domain.
    """

    botm: np.ndarray
    idomain: np.ndarray


def layer_proportions(layers: Layers) -> np.ndarray:
    """Cumulative fraction of column thickness reached at the bottom of each layer.

    Parameters
    ----------
    layers : Layers
        Table `[model.layers]`, cut by `n`, `growth` or `shares`.

    Returns
    -------
    np.ndarray
        Cumulative fraction at the bottom of each layer, (nlay,).
    """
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
    """Compute `(nlay + 1, n)` interface elevations (m) clamped between `bottom` and `top`.

    Parameters
    ----------
    top : np.ndarray
        Top elevation of the valid cells in m, (n,). Set in `model.layers.layer_stack`.
    bottom : np.ndarray
        Aquifer base of the valid cells in m, (n,). Set in `model.layers.layer_stack`.
    layers : list[SurfaceLayer]
        Entries of `[model.layers] surfaces`, from the top down. From `Layers.surfaces`.
    bases : dict[str, np.ndarray]
        Altitude maps of the bases in m, by name, NaN where missing. Set in
        `model.layers.layer_stack`.

    Returns
    -------
    np.ndarray
        Interface elevations in m, (nlay + 1, n), from the top down.

    Raises
    ------
    ConfigError
        When the base of a layer is missing on some cells (E101).
    """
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
    """Resolve layers thinner than `min_thickness` (m) on valid cells.

    Parameters
    ----------
    interfaces : np.ndarray
        Interface elevations in m, (nlay + 1, n), from the top down. From
        `model.layers.base_interfaces`.
    min_thickness : list[float]
        Thickness in m under which each layer pinches out. Set in `model.layers.layer_stack`.
    mode : str
        `pass_through` or `keep_min_thickness`, from `[model.layers] pinch_out`.

    Returns
    -------
    LayerStack
        Layer bottoms in m and their `idomain`.
    """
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
    """Build layer bottoms (m) and `idomain` for all cells; invalid cells get nodata and 0.

    Parameters
    ----------
    top : np.ndarray
        Top elevation of the cells in m. Set in `model.column.layered_column`.
    bottom : np.ndarray
        Aquifer base of the cells in m, shaped like `top`. Set in `model.column.layered_column`.
    invalid : np.ndarray
        Mask of the cells outside the domain. Set in `model.column.layered_column`.
    layers : Layers
        Table `[model.layers]`. From `ColumnOptions.layers`.
    bases : dict[str, np.ndarray] | None, optional
        Altitude maps of the layer bases in m, by name, read only with `surfaces`. From
        `model.column._surfaces_on_cells`.

    Returns
    -------
    LayerStack
        Layer bottoms in m and `idomain`, (nlay, ...), invalid cells at `NODATA_M` and 0.
    """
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
    """Refuse columns with no valid cells or with `bottom >= top` on any valid cell.

    Parameters
    ----------
    top : np.ndarray
        Top elevation of the cells in m. Set in `model.column.layered_column`.
    bottom : np.ndarray
        Aquifer base of the cells in m. Set in `model.column.layered_column`.

    Raises
    ------
    ConfigError
        When no cell is valid, or a valid cell has its bottom at or above its top (E101).
    """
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


def warn_of_a_thickness_far_from_the_others(
    thickness: np.ndarray, centres: np.ndarray, ratio: float, least: float
) -> None:
    """Warn when some cells are far thicker than the median.

    A missing value of a raster that is read as an altitude makes a column kilometres deep, and
    the run still converges and closes its balance.

    Parameters
    ----------
    thickness : np.ndarray
        Thickness of the aquifer in each cell in m, (n,), NaN or 0 off the aquifer. Set in
        `model.model.build`.
    centres : np.ndarray
        Centre (x, y) of each cell in m, from `Grid.centres`.
    ratio : float
        Thickness over the median above which a cell is reported, `[model] outlier_ratio`.
    least : float
        Thickness in m under which no cell is reported, `[model] outlier_thickness`.
    """
    active = np.flatnonzero(np.isfinite(thickness) & (thickness > 0.0))
    if not active.size:
        return
    limit = max(ratio * float(np.median(thickness[active])), least)
    outliers = active[thickness[active] > limit]
    if not outliers.size:
        return
    x, y = centres[outliers[np.argmax(thickness[outliers])]]
    warn(
        f"{outliers.size} of {active.size} cells are more than {ratio:g} times thicker than the "
        f"median and thicker than {least:g} m, the thickest one at ({x:.0f}, {y:.0f}). A missing "
        "value read as an altitude does this: check the maps of [model] thickness and bottom"
    )


def check_interfaces(top: np.ndarray, botm: np.ndarray, idomain: np.ndarray) -> None:
    """Verify every active cell (`idomain > 0`) has positive thickness and pass-through `>= 0`.

    Parameters
    ----------
    top : np.ndarray
        Top elevation of the cells in m, (n,). Set in `model.column.layered_column`.
    botm : np.ndarray
        Bottom elevation of each layer in m, (nlay, n). From `LayerStack.botm`.
    idomain : np.ndarray
        Activity flag of each cell, (nlay, n). From `LayerStack.idomain`.

    Raises
    ------
    SolverError
        When an active cell has no thickness or a pass-through cell a negative one (E405).
    """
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

    name: str = user(
        examples=["weathered"],
        description="Name of the layer, the one its properties are given under.",
    )
    thickness: Length | None = user(
        None,
        gt=0,
        unit="m",
        unset="the base is placed another way",
        examples=["10 m"],
        description="Thickness of the layer, which puts its base under the layer above.",
    )
    depth: Length | None = user(
        None,
        gt=0,
        unit="m",
        unset="the base is placed another way",
        examples=["15 m"],
        description="Depth of the base of the layer under the ground.",
    )
    altitude: Length | None = user(
        None,
        unit="m",
        unset="the base is placed another way",
        examples=["40 m"],
        description="Altitude of a flat base of the layer.",
    )
    map: str | None = user(
        None,
        unset="the base is placed another way",
        examples=["fissured_base"],
        description="Name of a map of [data.maps] that gives the altitude of the base, in m.",
    )
    min_thickness: Length = user(
        0.1,
        gt=0,
        unit="m",
        description="Thickness under which the layer pinches out on a cell, see pinch_out.",
    )

    @property
    def has_base(self) -> bool:
        """Whether the entry places its own base."""
        return any(v is not None for v in (self.thickness, self.depth, self.altitude, self.map))


class Layers(Options):
    """[model.layers] how the column is cut in layers between the top and the aquifer bottom."""

    shorthand = "n"
    choices = ({"n": ("growth",), "shares": (), "surfaces": ("pinch_out",)},)

    n: int | None = user(
        None,
        ge=1,
        unit="-",
        unset="1 layer, or as many as shares or surfaces give",
        examples=[3],
        description="Number of layers, of the same thickness unless growth is written.",
    )
    growth: float | None = user(
        None,
        gt=1,
        unit="-",
        unset="the layers have the same thickness",
        examples=[1.5],
        description="Ratio of the thickness of a layer to the one above, for thin layers near the "
        "ground.",
    )
    shares: list[float] | None = user(
        None,
        min_length=1,
        unit="-",
        unset="the layers follow n",
        examples=[[0.2, 0.3, 0.5]],
        description="Share of the thickness each layer takes, from the top down. They sum to 1.",
    )
    shares_tolerance: float = dev(
        1e-6,
        ge=0,
        lt=1,
        unit="-",
        description="Gap to 1 allowed on the sum of shares, for shares written with few digits.",
    )
    surfaces: list[SurfaceLayer] | None = user(
        None,
        min_length=1,
        unset="the layers follow n",
        examples=[[{"name": "weathered", "thickness": "10 m"}, {"name": "fissured"}]],
        description="Named layers from the top down, each with its base. The last one ends on the "
        "bottom of the aquifer.",
    )
    pinch_out: Literal["pass_through", "keep_min_thickness"] = user(
        "pass_through",
        description="What a layer of surfaces becomes where it is thinner than its min_thickness: "
        "it lets the water through, or it keeps min_thickness and pushes the layers under it down.",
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

    @model_validator(mode="after")
    def _shares_of_one_column(self) -> Layers:
        """The shares are positive and sum to 1."""
        value, gap = self.shares, self.shares_tolerance
        if value is None:
            return self
        if any(v <= 0 for v in value) or not isclose(sum(value), 1.0, rel_tol=0.0, abs_tol=gap):
            raise ValueError(
                f"the shares must be positive and sum to 1, they sum to {sum(value):g}"
            )
        return self

    @field_validator("surfaces")
    @classmethod
    def _each_base_but_the_last(cls, value: list[SurfaceLayer] | None) -> list[SurfaceLayer] | None:
        """Each layer of surfaces has its own name and places its base, the last one excepted."""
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
