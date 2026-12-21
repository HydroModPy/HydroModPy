"""Hydraulic properties of the aquifer, [flow.param]: K, Sy and Ss of every cell and layer."""

from __future__ import annotations

from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from hydromodpy.units import to_si

DEFAULTS = {"K": np.nan, "Sy": 0.0, "Ss": 0.0}
"""Value of a property the TOML does not set. K has none (NaN): it belongs to the site, and
a solver that reads it refuses a NaN."""

KINDS = {"K": "velocity", "Sy": "fraction", "Ss": "inverse_length"}
"""Unit kind of each property, read by units.to_si."""


class FieldParam(BaseModel):
    """[flow.param.<name>.field] one property, homogeneous in this version."""

    model_config = ConfigDict(extra="forbid")
    id: str
    kind: Literal["homogeneous"] = "homogeneous"
    unit: str = Field("", description="Unit of `value`, SI when empty or '-'.")
    value: float = Field(description="Value of the property, in `unit`.")


class ParamOptions(BaseModel):
    """[flow.param.<name>]"""

    model_config = ConfigDict(extra="forbid")
    field: FieldParam


def property_value(param: FieldParam) -> float:
    """The SI value of a homogeneous property."""
    unit = "" if param.unit in ("", "-", "1") else param.unit
    return float(to_si(param.value, unit or None, KINDS.get(param.id)))


def properties(params: dict[str, ParamOptions], nlay: int, n: int) -> dict[str, np.ndarray]:
    """K, Sy and Ss as (nlay, n) float64 arrays in SI units."""
    out = {}
    for name, default in DEFAULTS.items():
        value = property_value(params[name].field) if name in params else default
        out[name] = np.full((nlay, n), value, dtype=float)
    return out
