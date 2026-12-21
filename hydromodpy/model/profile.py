"""Depth profile of a field parameter: a factor of the depth under the ground.

`[flow.param.<id>.field_vertical_profile]` multiplies the value of a property by a factor
`f(depth)`. Depth is 0 at the ground and positive downward. A layer reads the factor at one
depth of its own, which `layer_depths` gives from the interfaces of the column.
"""

from __future__ import annotations

from typing import Annotated, Literal

import numpy as np
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from hydromodpy.units import as_length

GRADED = ("characteristic_depth_high", "ground_low", "ground_high")
"""The keys that grade the decay length of an exponential profile with the ground elevation."""


def _length_or_none(value):
    return None if value is None else as_length(value)


OptionalLength = Annotated[float | None, BeforeValidator(_length_or_none)]


class VerticalProfile(BaseModel):
    """[flow.param.<id>.field_vertical_profile] a factor of the depth, set on one property."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["none", "exponential", "tabulated"] = Field(
        "none", description="Depth dependency: none, exponential or tabulated."
    )
    characteristic_depth: OptionalLength = Field(
        None,
        description="Decay length of kind exponential: the factor is exp(-depth / it), in m.",
    )
    min_factor: float | None = Field(
        None, description="Floor of an exponential factor, from 0 to 1."
    )
    characteristic_depth_high: OptionalLength = Field(
        None,
        description="Decay length where the ground stands at or above ground_high, in m. "
        "characteristic_depth holds at or below ground_low.",
    )
    ground_low: OptionalLength = Field(
        None, description="Ground elevation of the short length, in m."
    )
    ground_high: OptionalLength = Field(
        None, description="Ground elevation of the long length, in m."
    )
    depth_at: Literal["middle", "top", "base", "surface_then_base"] = Field(
        "middle",
        description="Where a layer reads the profile: its middle, top or base, or the ground "
        "for the first layer and the base for the others.",
    )
    depths: list[float] | None = Field(
        None, min_length=1, description="Depth nodes of kind tabulated, in m, the first is 0."
    )
    factors: list[float] | None = Field(
        None, min_length=1, description="Factors of kind tabulated at the depths, the first is 1."
    )
    interpolation: Literal["linear", "step"] = Field(
        "linear", description="Interpolation of a tabulated profile between its nodes."
    )

    @model_validator(mode="after")
    def _coherent(self) -> VerticalProfile:
        if self.kind == "none":
            return self
        graded = [getattr(self, key) for key in GRADED]
        if any(v is not None for v in graded):
            if self.kind != "exponential":
                raise ValueError(f"{', '.join(GRADED)} grade an exponential profile only")
            if any(v is None for v in graded):
                raise ValueError(f"vertical_profile needs {', '.join(GRADED)} together")
            if self.ground_high <= self.ground_low:
                raise ValueError("vertical_profile.ground_high must be above ground_low")
        if self.kind == "exponential":
            if self.characteristic_depth is None:
                raise ValueError(
                    "vertical_profile kind='exponential' requires 'characteristic_depth'"
                )
            if not np.isfinite(self.characteristic_depth) or self.characteristic_depth <= 0.0:
                raise ValueError("vertical_profile.characteristic_depth must be > 0")
            if self.min_factor is not None and not 0.0 <= self.min_factor <= 1.0:
                raise ValueError("vertical_profile.min_factor must be in [0, 1]")
            if self.characteristic_depth_high is not None and (
                not np.isfinite(self.characteristic_depth_high)
                or self.characteristic_depth_high <= 0.0
            ):
                raise ValueError("vertical_profile.characteristic_depth_high must be > 0")
            return self
        if self.depths is None:
            raise ValueError("vertical_profile kind='tabulated' requires 'depths'")
        if self.factors is None:
            raise ValueError("vertical_profile kind='tabulated' requires 'factors'")
        depths = np.asarray(self.depths, dtype=float)
        factors = np.asarray(self.factors, dtype=float)
        if depths.size == 0 or factors.size == 0:
            raise ValueError("vertical_profile tabulated depths/factors cannot be empty")
        if depths.size != factors.size:
            raise ValueError("vertical_profile tabulated depths/factors must have the same length")
        if not (np.all(np.isfinite(depths)) and np.all(np.isfinite(factors))):
            raise ValueError("vertical_profile tabulated depths/factors must be finite")
        if np.any(depths < 0.0):
            raise ValueError("vertical_profile depths must be >= 0")
        if np.any(np.diff(depths) <= 0.0):
            raise ValueError("vertical_profile depths must be strictly increasing")
        if not np.isclose(float(depths[0]), 0.0):
            raise ValueError("vertical_profile tabulated first depth must be 0.0")
        if not np.isclose(float(factors[0]), 1.0):
            raise ValueError("vertical_profile tabulated factor at depth 0.0 must be 1.0")
        return self


def vertical_factor(profile: VerticalProfile, depth: np.ndarray) -> np.ndarray:
    """The factor of `profile` at `depth` (an array of depths in m, 0 or more)."""
    depth = np.asarray(depth, dtype=float)
    if profile.kind == "none":
        return np.ones_like(depth)
    if profile.kind == "exponential":
        out = np.exp(-depth / float(profile.characteristic_depth))
        return out if profile.min_factor is None else np.maximum(out, float(profile.min_factor))
    nodes = np.asarray(profile.depths, dtype=float)
    factors = np.asarray(profile.factors, dtype=float)
    if profile.interpolation == "linear":
        return np.interp(depth, nodes, factors, left=float(factors[0]), right=float(factors[-1]))
    index = np.clip(np.searchsorted(nodes, depth, side="right") - 1, 0, nodes.size - 1)
    return factors[index]


def layer_depths(profile: VerticalProfile, interfaces: np.ndarray) -> np.ndarray:
    """The depth at which each layer reads the profile, shape (nlay, n).

    `interfaces` is (nlay + 1, n) in m: the ground, then the base of each layer. A depth is
    never negative. A graded exponential profile scales the depth of each cell by
    characteristic_depth over the decay length of its ground, which goes linearly from
    `ground_low` to `ground_high`, so the factor is exp(-depth / length).
    """
    z = np.asarray(interfaces, dtype=float)
    ground, tops, bases = z[0], z[:-1], z[1:]
    point = {
        "top": tops,
        "middle": 0.5 * (tops + bases),
        "base": bases,
        "surface_then_base": np.vstack([ground[None, :], bases[1:]]),
    }
    depth = np.maximum(0.0, ground - point[profile.depth_at])
    if profile.characteristic_depth_high is None:
        return depth
    low, high = float(profile.characteristic_depth), float(profile.characteristic_depth_high)
    length = np.interp(ground, [float(profile.ground_low), float(profile.ground_high)], [low, high])
    return depth * low / length
