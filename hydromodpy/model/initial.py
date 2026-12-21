"""The initial head, [flow.ic.<name>]: a rule on the column, a value, or a steady start."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from hydromodpy.errors import ConfigError
from hydromodpy.units import read_si


class InitialOptions(BaseModel):
    """[flow.ic.h] how the first head is set."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["top", "top_offset", "custom", "bottom", "steady_state"] = "top"
    value: float | str | None = Field(
        None, description="Head (custom) or depth under the top (top_offset), in m."
    )
    units: str = ""
    description: str = ""
    source: Literal["mean_recharge"] = "mean_recharge"
    recharge_statistic: Literal["time_mean"] = "time_mean"
    boundary_condition_policy: Literal["first_period"] = "first_period"


@dataclass(frozen=True)
class HeadRule:
    """A start head read on the column: top, top minus an offset, bottom, or a value."""

    kind: str = "top"
    value: float = 0.0


@dataclass(frozen=True)
class SteadyStart:
    """Start from the steady state of the mean recharge."""

    statistic: str = "time_mean"


def initial_of(ic: dict[str, InitialOptions]) -> HeadRule | SteadyStart:
    """The initial state of the model from the [flow.ic] section, `top` when empty."""
    if not ic:
        return HeadRule("top")
    if len(ic) > 1:
        raise ConfigError(f"[flow.ic] holds {len(ic)} initial conditions, one is read", code="E101")
    o = next(iter(ic.values()))
    if o.kind == "steady_state":
        return SteadyStart(o.recharge_statistic)
    if o.kind in ("custom", "top_offset"):
        if o.value is None:
            raise ConfigError(f"[flow.ic] kind {o.kind!r} needs a value", code="E101")
        text = o.value if isinstance(o.value, str) or not o.units else f"{o.value} {o.units}"
        return HeadRule(o.kind, read_si(text, "length"))
    return HeadRule(o.kind)


def start_heads(rule: HeadRule, top: np.ndarray, botm: np.ndarray) -> np.ndarray:
    """(nlay, n) start heads of a head rule."""
    shape = botm.shape
    if rule.kind == "top":
        return np.broadcast_to(top, shape).astype(float)
    if rule.kind == "top_offset":
        return np.broadcast_to(top - rule.value, shape).astype(float)
    if rule.kind == "custom":
        return np.full(shape, rule.value, dtype=float)
    return np.broadcast_to(botm[-1], shape).astype(float)


INITIALS = {
    "top": HeadRule,
    "top_offset": HeadRule,
    "custom": HeadRule,
    "bottom": HeadRule,
    "steady_state": SteadyStart,
}
