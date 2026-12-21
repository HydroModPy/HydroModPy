"""[flow] and [flow.sinks_sources]: typed flow model options read by `model.build`."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from hydromodpy.model.barriers import BarrierOptions
from hydromodpy.model.boundaries import BoundaryOptions
from hydromodpy.model.initial import InitialOptions, RestartOptions
from hydromodpy.model.lakes import LakeOptions
from hydromodpy.model.properties import Heterogeneous, ParamOptions
from hydromodpy.model.recharge import EtpOptions, RechargeOptions
from hydromodpy.model.streams_options import ReachNetworkOptions
from hydromodpy.model.wells import WellOptions

_FLAT_IC_KEYS = ("kind", "value", "units", "unit", "description")


class SinksSources(BaseModel):
    """[flow.sinks_sources] recharge, ETP, wells, lakes, streams, and flow barriers."""

    model_config = ConfigDict(extra="forbid")
    recharge: RechargeOptions = Field(default_factory=lambda: RechargeOptions(enabled=False))
    etp: EtpOptions | None = Field(None, description="Evapotranspiration options; off when unset.")
    wells: dict[str, WellOptions] = Field(default_factory=dict)
    lakes: dict[str, LakeOptions] = Field(default_factory=dict)
    sfr: dict[str, ReachNetworkOptions] = Field(default_factory=dict)
    flow_barriers: dict[str, BarrierOptions] = Field(default_factory=dict)


class FlowOptions(BaseModel):
    """[flow] groundwater flow regime, parameters, boundaries, initial state, and sinks/sources."""

    model_config = ConfigDict(extra="forbid")
    flow_regime: Literal["steady", "transient"] = "transient"
    first_period_steady: bool = Field(
        True, description="Solve the first stress period of a transient run as steady."
    )
    param_list: list[str] = Field(default_factory=list)
    param: dict[str, ParamOptions] = Field(default_factory=dict)
    bc: dict[str, BoundaryOptions] = Field(default_factory=dict)
    ic: dict[str, InitialOptions] = Field(default_factory=dict)
    restart_from: RestartOptions | None = None
    sinks_sources: SinksSources = Field(default_factory=SinksSources)

    @model_validator(mode="before")
    @classmethod
    def _flat_ic(cls, value):
        """Accept flat `[flow.ic]` TOML syntax as `[flow.ic.h]`."""
        if not isinstance(value, dict):
            return value
        ic = value.get("ic")
        if isinstance(ic, dict) and "h" not in ic and any(k in ic for k in _FLAT_IC_KEYS):
            return {**value, "ic": {"h": ic}}
        return value


def requested_supports(flow: FlowOptions) -> tuple[str, ...]:
    """The supports a heterogeneous parameter reads, in the order of [flow.param]."""
    found: list[str] = []
    for param in flow.param.values():
        # only a heterogeneous field names a support; a homogeneous value or a raster
        # map covers the whole domain
        if isinstance(param.field, Heterogeneous) and param.field.field_spatial_id:
            sid = param.field.field_spatial_id
            if sid.lower() not in {f.lower() for f in found}:
                found.append(sid)
    return tuple(found)
