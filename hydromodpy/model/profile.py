"""Depth profile of a field parameter: a factor of the depth under the ground, exp(-z / zc) or tabulated.

`profile` of a property multiplies its value by a factor `f(depth)`. Depth is 0 at the ground and positive downward. A layer reads the factor at one
depth of its own, which `layer_depths` gives from the interfaces of the column.
"""

from __future__ import annotations

from typing import Literal

import numpy as np
from pydantic import Field, model_validator

from hydromodpy.options import Options
from hydromodpy.units import Length


def vertical_factor(profile: VerticalProfile, depth: np.ndarray) -> np.ndarray:
    """The factor of `profile` at `depth`, an array of depths in m, 0 or more."""
    depth = np.asarray(depth, dtype=float)
    if profile.depth is not None:
        out = np.exp(-depth / float(profile.depth))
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
    never negative. A graded exponential profile reads the depth scaled by the decay length
    of its ground, which goes linearly from `ground_low` to `ground_high`, so the factor is
    exp(-depth / length(ground)).
    """
    z = np.asarray(interfaces, dtype=float)
    ground, tops, bases = z[0], z[:-1], z[1:]
    point = {
        "top": tops,
        "middle": 0.5 * (tops + bases),
        "base": bases,
        "surface_then_base": np.vstack([ground[None, :], bases[1:]]),
    }
    depth = np.maximum(0.0, ground - point[profile.read_at])
    if profile.depth_high is None:
        return depth
    low, high = float(profile.depth), float(profile.depth_high)
    length = np.interp(ground, [float(profile.ground_low), float(profile.ground_high)], [low, high])
    return depth * low / length


class VerticalProfile(Options):
    """`profile` of a property: an exponential decay of length `depth`, or a table of factors.

    With `depth_high`, the decay length grows with the altitude of the ground, from `depth` at
    `ground_low` to `depth_high` at `ground_high`.
    """

    shorthand = "depth"
    choices = (
        {
            "depth": ("min_factor", "depth_high", "ground_low", "ground_high"),
            "depths": ("factors", "interpolation"),
        },
    )

    depth: Length | None = Field(None, gt=0, description="Decay length, m.")
    min_factor: float | None = Field(None, ge=0, le=1, description="Least factor at depth.")
    depth_high: Length | None = Field(None, gt=0, description="Decay length on high ground, m.")
    ground_low: Length | None = Field(None, description="Ground altitude where depth holds, m.")
    ground_high: Length | None = Field(None, description="Ground altitude of depth_high, m.")
    depths: list[Length] | None = Field(
        None, min_length=1, description="Depths of a table, m, from 0."
    )
    factors: list[float] | None = Field(
        None, min_length=1, description="Factors at the depths, from 1."
    )
    interpolation: Literal["linear", "step"] = Field(
        "linear", description="Between two depths of a table."
    )
    read_at: Literal["middle", "top", "base", "surface_then_base"] = Field(
        "middle",
        description="Depth a layer reads: its middle, top or base, or the ground for the first layer and the base for the others.",
    )

    @model_validator(mode="after")
    def _coherent(self) -> VerticalProfile:
        graded = (self.depth_high, self.ground_low, self.ground_high)
        if any(v is not None for v in graded):
            if any(v is None for v in graded):
                raise ValueError("write depth_high, ground_low and ground_high together")
            if self.ground_high <= self.ground_low:
                raise ValueError("ground_high must be above ground_low")
        if self.depth is not None:
            return self
        if self.depths is None or self.factors is None:
            raise ValueError("write the decay length depth, or a table with depths and factors")
        if len(self.depths) != len(self.factors):
            raise ValueError("depths and factors must have the same length")
        if self.depths[0] != 0.0 or np.any(np.diff(self.depths) <= 0.0):
            raise ValueError("depths must start at 0 and increase")
        if not np.isclose(self.factors[0], 1.0):
            raise ValueError("the factor at the ground must be 1, the value of the property itself")
        return self
