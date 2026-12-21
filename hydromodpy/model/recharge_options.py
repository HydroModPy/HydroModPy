"""Pydantic options and cross-section refusal rules for recharge and ETP.

Covers ``[flow.sinks_sources.recharge]``, ``[flow.sinks_sources.recharge.scenario]``,
and ``[flow.sinks_sources.etp]``.
"""

from __future__ import annotations

from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hydromodpy.mesh.inputs import LUMPED
from hydromodpy.model.climate import MAX_PLAUSIBLE_MM_DAY
from hydromodpy.model.soil_options import SoilOptions
from hydromodpy.units import Length, to_si

Method = Literal["nearest", "linear", "idw", "area"]
Mode = Literal["auto", "homogeneous", "heterogeneous"]
_RECHARGE = "flow.sinks_sources.recharge"
_ETP = "flow.sinks_sources.etp"


def _parse_first_clim(value):
    if isinstance(value, str) and value.strip().lower() in ("mean", "first"):
        return value.strip().lower()
    if not isinstance(value, bool) and isinstance(value, int | float):
        return float(value)
    raise ValueError("first_clim must be 'mean', 'first', or a numeric value.")


def _flat(values) -> np.ndarray:
    items = list(values.values()) if isinstance(values, dict) else values
    return np.atleast_1d(np.asarray(items, dtype=float)).reshape(-1)


def _check_finite(values, label: str):
    arr = _flat(values)
    if arr.size == 0 or not np.all(np.isfinite(arr)):
        raise ValueError(f"{label} must contain at least one finite numeric value.")
    return values


class ScenarioOptions(BaseModel):
    """Mean-year scenario with an optional block of consecutive dry years."""

    model_config = ConfigDict(extra="forbid")
    dry_years: list[int] = Field(default_factory=list, description="Reference dry years.")
    repeat: int = Field(0, ge=0, le=50, description="Consecutive dry years to insert.")
    start: int | None = Field(None, description="First calendar year of dry block.")

    @model_validator(mode="after")
    def _together(self) -> ScenarioOptions:
        has_dry = bool(self.dry_years)
        if has_dry != (self.repeat > 0) or has_dry != (self.start is not None):
            raise ValueError("dry_years, repeat and start must be set together or all omitted.")
        return self


class RechargeOptions(BaseModel):
    """Configuration of ``[flow.sinks_sources.recharge]``."""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = Field(description="Whether recharge is active. Required.")
    values: float | list[float] | dict[int, float] = Field(0.0, description="Rate in `units`.")
    factor: float = Field(1.0, gt=0.0, description="Rate multiplier, -.")
    soil: SoilOptions | None = Field(None, description="Optional daily soil reservoir.")
    scenario: ScenarioOptions | None = Field(None, description="Optional mean-year scenario.")
    first_clim: Literal["mean", "first"] | float = Field("mean", description="Steady-period rule.")
    units: str = Field("mm/day", description="Velocity unit of `values`.")
    negative_to_evt: bool = Field(True, description="Route negative rates to EVT.")
    spatial_mode: Mode = Field("auto", description="Grid/station spatial mapping mode.")
    interpolation_method: Method = Field("nearest", description="Interpolation onto cells.")

    @field_validator("first_clim", mode="before")
    @classmethod
    def _clim(cls, v):
        return _parse_first_clim(v)

    @field_validator("values")
    @classmethod
    def _values(cls, v):
        return _check_finite(v, f"{_RECHARGE}.values")

    @field_validator("units")
    @classmethod
    def _units(cls, v):
        to_si(1.0, v, "velocity")
        return v

    @model_validator(mode="after")
    def _policy(self) -> RechargeOptions:
        if not self.negative_to_evt:
            if np.any(_flat(self.values) < 0.0):
                raise ValueError(
                    f"{_RECHARGE}.values must be non-negative when negative_to_evt is false."
                )
            if isinstance(self.first_clim, float) and self.first_clim < 0.0:
                raise ValueError(
                    f"{_RECHARGE}.first_clim = {self.first_clim} is negative with negative_to_evt = false."
                )
        if self.soil is not None:
            if "values" in self.model_fields_set:
                raise ValueError(
                    f"{_RECHARGE}.values is ignored beside [{_RECHARGE}.soil]; remove one."
                )
            if self.scenario is not None:
                raise ValueError(
                    f"[{_RECHARGE}.scenario] conflicts with [{_RECHARGE}.soil]; remove one."
                )
            if self.factor != 1.0:
                raise ValueError(
                    f"{_RECHARGE}.factor = {self.factor!r} is unused beside [{_RECHARGE}.soil]."
                )
        return self


class EtpOptions(BaseModel):
    """Configuration of ``[flow.sinks_sources.etp]``."""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = Field(description="Whether direct groundwater ETP is active. Required.")
    values: float | list[float] | dict[int, float] = Field(
        0.0, description="Rate in `units`, >= 0."
    )
    first_clim: Literal["mean", "first"] | float = Field("mean", description="Steady-period rule.")
    units: str = Field("mm/day", description="Velocity unit of `values`.")
    surface_offset: Length = Field(2.0, ge=0.0, description="EVT surface depth below top, m.")
    extinction_depth: float = Field(2.0, gt=0.0, description="EVT extinction depth, m.")
    spatial_mode: Mode = Field("auto", description="Grid/station spatial mapping mode.")
    interpolation_method: Method = Field("nearest", description="Interpolation onto cells.")

    @field_validator("first_clim", mode="before")
    @classmethod
    def _clim(cls, v):
        return _parse_first_clim(v)

    @field_validator("values")
    @classmethod
    def _values(cls, v):
        _check_finite(v, f"{_ETP}.values")
        if np.any(_flat(v) < 0.0):
            raise ValueError(f"{_ETP}.values must be non-negative.")
        return v

    @field_validator("units")
    @classmethod
    def _units(cls, v):
        to_si(1.0, v, "velocity")
        return v


def refuse_a_recharge_the_model_would_not_read(flow, data) -> str | None:
    """Refuse an implausible rate or scalar values overwritten by loaded recharge."""
    recharge = flow.sinks_sources.recharge
    if recharge is None:
        return None
    peak = (
        float(np.max(np.abs(_flat(recharge.values))))
        * recharge.factor
        * (to_si(1.0, recharge.units, "velocity") / to_si(1.0, "mm/day", "velocity"))
    )
    if peak > MAX_PLAUSIBLE_MM_DAY:
        return (
            f"{_RECHARGE}.values reaches {peak:g} mm/day, beyond any daily rainfall; check units."
        )
    formula = data.recharge.formula if data.recharge is not None else None
    loaded = "recharge" in set(data.types) or formula is not None
    if recharge.scenario is not None and data.recharge is None and not loaded:
        return (
            f"[{_RECHARGE}.scenario] rewrites the loaded recharge and none is loaded; "
            "declare [data.recharge] or remove the scenario."
        )
    if recharge.soil is None and loaded and peak != 0.0:
        return (
            f"{_RECHARGE}.values = {recharge.values!r} is overwritten by [data.recharge]; "
            'remove values or remove "recharge" from data.types.'
        )
    return None


def refuse_a_recharge_formula_the_run_cannot_take(flow, data) -> str | None:
    """Refuse an annual recharge formula in a transient run or beside soil/scenario."""
    formula = data.recharge.formula if data.recharge is not None else None
    if formula is None:
        return None
    tag = f'[data.recharge] formula = "{formula}"'
    recharge = flow.sinks_sources.recharge
    if flow.flow_regime != "steady":
        return f'{tag} yields one annual rate; use flow_regime = "steady" or daily forcing.'
    if recharge is not None and recharge.soil is not None:
        return f"{tag} and [{_RECHARGE}.soil] both supply recharge; remove one."
    if recharge is not None and recharge.scenario is not None:
        return f"{tag} conflicts with [{_RECHARGE}.scenario]; remove the scenario."
    return None


def refuse_a_volume_closure_the_run_cannot_take(flow, data) -> str | None:
    """Refuse ``[data.volume_closure]`` beside soil, factor != 1, or a recharge formula."""
    if data.volume_closure is None:
        return None
    recharge = flow.sinks_sources.recharge
    if recharge is not None and recharge.soil is not None:
        return f"[data.volume_closure] conflicts with [{_RECHARGE}.soil]; remove one."
    if recharge is not None and recharge.factor != 1.0:
        return f"[data.volume_closure] and {_RECHARGE}.factor = {recharge.factor!r} both scale recharge."
    if data.recharge is not None and data.recharge.formula is not None:
        return "[data.volume_closure] is bypassed by [data.recharge] formula; remove one."
    return None


def refuse_a_point_method_under_a_lumped_mesh(flow, mesh) -> str | None:
    """Refuse a point interpolation method explicitly set on a one-cell lumped mesh."""
    if mesh.engine not in LUMPED:
        return None
    for section, path in (
        (flow.sinks_sources.recharge, _RECHARGE),
        (flow.sinks_sources.etp, _ETP),
    ):
        if section is None or "interpolation_method" not in section.model_fields_set:
            continue
        if section.interpolation_method != "area":
            return (
                f"{path}.interpolation_method = {section.interpolation_method!r} on {mesh.engine!r}, "
                'which meshes the catchment as one cell: Set "area" or choose a distributed mesh.'
            )
    return None
