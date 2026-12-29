"""Depth profile of a field parameter: a factor of the depth under the ground, exp(-z / zc) or tabulated.

`profile` of a property multiplies its value by a factor `f(depth)`. Depth is 0 at the ground and positive downward. A layer reads the factor at one
depth of its own, which `layer_depths` gives from the interfaces of the column.
"""

from __future__ import annotations

from typing import Literal

import numpy as np
from pydantic import model_validator

from hydromodpy.options import Options, expert, needs, needs_one, rises, user
from hydromodpy.units import Length


def vertical_factor(profile: VerticalProfile, depth: np.ndarray) -> np.ndarray:
    """The factor of `profile` at `depth`, an array of depths in m, 0 or more.

    Parameters
    ----------
    profile : VerticalProfile
        Depth profile of the property, from its `profile` table. From `PropertyValue.profile` or set
        in `model.properties.warn_a_k_profile_on_few_layers`.
    depth : np.ndarray
        Depths under the ground in m, 0 at the ground and positive downward. From
        `model.profile.layer_depths` or set in `model.properties._map_one`.

    Returns
    -------
    np.ndarray
        Factor on the property, same shape as `depth`.
    """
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

    Parameters
    ----------
    profile : VerticalProfile
        Depth profile of the property, from its `profile` table. From `PropertyValue.profile` or set
        in `model.properties.warn_a_k_profile_on_few_layers`.
    interfaces : np.ndarray
        Elevations in m of the ground, then of the base of each layer, (nlay + 1, n). Set in
        `model.properties._profile_transmissivity_error_pct` or `model.properties.map_properties`.

    Returns
    -------
    np.ndarray
        Depth in m at which each layer reads the profile, (nlay, n), never negative and scaled by
        the decay length of the ground when the profile is graded.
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
    ties = (
        needs_one(None, "depth", "depths"),
        needs("depths", "factors"),
        needs("depth_high", "ground_low", "ground_high"),
        needs("ground_low", "depth_high"),
        needs("ground_high", "depth_high"),
        rises("ground_low", "ground_high"),
    )

    depth: Length | None = user(
        None,
        gt=0,
        unit="m",
        unset="the factors come from depths and factors",
        examples=["20 m"],
        description="Depth over which the property is divided by 2.7: the factor is "
        "exp(-z / depth). A larger one gives a property that falls more slowly.",
        fit="log",
    )
    min_factor: float | None = user(
        None,
        ge=0,
        le=1,
        unit="-",
        unset="the property falls to nothing at depth",
        examples=[0.01],
        description="Least factor, reached at depth: the property of the fresh rock over the one "
        "at the ground.",
        fit="linear",
    )
    depth_high: Length | None = user(
        None,
        gt=0,
        unit="m",
        unset="the same decay length everywhere",
        examples=["40 m"],
        description="Decay length where the ground is at ground_high. Between ground_low and "
        "ground_high it goes in a straight line from depth to depth_high.",
    )
    ground_low: Length | None = user(
        None,
        unit="m",
        unset="the same decay length everywhere",
        examples=["40 m"],
        description="Altitude of the ground at and under which the decay length is depth.",
    )
    ground_high: Length | None = user(
        None,
        unit="m",
        unset="the same decay length everywhere",
        examples=["180 m"],
        description="Altitude of the ground at and over which the decay length is depth_high.",
    )
    depths: list[Length] | None = user(
        None,
        min_length=1,
        unit="m",
        unset="the factor is an exponential of depth",
        examples=[[0.0, 10.0, 30.0]],
        description="Depths of a table of factors, from 0 at the ground.",
    )
    factors: list[float] | None = user(
        None,
        min_length=1,
        unit="-",
        unset="the factor is an exponential of depth",
        examples=[[1.0, 0.5, 0.05]],
        description="Factor on the property at each of depths, from 1 at the ground.",
    )
    interpolation: Literal["linear", "step"] = user(
        "linear",
        description="Between two depths of the table, the factor goes in a straight line, or keeps "
        "the value of the depth above.",
    )
    read_at: Literal["middle", "top", "base", "surface_then_base"] = expert(
        "middle",
        description="Depth at which a layer reads the factor: its middle, its top or its base, or "
        "the ground for the first layer and the base for the others.",
    )
    fewest_layers: int = expert(
        5,
        ge=1,
        unit="-",
        description="A profile of K on fewer layers than this gives a warning, because each layer "
        "reads one factor. Five equal layers over 2.5 times depth give the transmissivity within "
        "about 1 %.",
    )

    @model_validator(mode="after")
    def _coherent(self) -> VerticalProfile:
        """The table has one factor per depth, its depths go up from 0 and its first factor is 1."""
        if self.depth is not None:
            return self
        if len(self.depths) != len(self.factors):
            raise ValueError("depths and factors must have the same length")
        if self.depths[0] != 0.0 or np.any(np.diff(self.depths) <= 0.0):
            raise ValueError("depths must start at 0 and increase")
        if not np.isclose(self.factors[0], 1.0):
            raise ValueError("the factor at the ground must be 1, the value of the property itself")
        return self
