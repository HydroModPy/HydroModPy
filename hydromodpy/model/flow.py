"""[flow] and [flow.sinks_sources]: the options of the model sections the build reads."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from hydromodpy.model.barriers import BarrierOptions
from hydromodpy.model.boundaries import BoundaryOptions
from hydromodpy.model.initial import InitialOptions, RestartOptions
from hydromodpy.model.lakes import LakeOptions
from hydromodpy.model.properties import ParamOptions
from hydromodpy.model.recharge import EtpOptions, RechargeOptions
from hydromodpy.model.streams import ReachNetworkOptions
from hydromodpy.model.wells import WellOptions


class SinksSources(BaseModel):
    """[flow.sinks_sources] the recharge, the ETP and the row families of the run."""

    model_config = ConfigDict(extra="forbid")
    recharge: RechargeOptions = Field(default_factory=lambda: RechargeOptions(enabled=False))
    etp: EtpOptions | None = Field(None, description="[flow.sinks_sources.etp], off when absent.")
    wells: dict[str, WellOptions] = Field(default_factory=dict)
    lakes: dict[str, LakeOptions] = Field(default_factory=dict)
    sfr: dict[str, ReachNetworkOptions] = Field(default_factory=dict)
    flow_barriers: dict[str, BarrierOptions] = Field(default_factory=dict)


class FlowOptions(BaseModel):
    """[flow] the groundwater flow model."""

    model_config = ConfigDict(extra="forbid")
    flow_regime: Literal["steady", "transient"] = "transient"
    first_period_steady: bool = Field(
        True, description="Solve the first period of a transient run as steady."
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
        """Read the flat [flow.ic] form, the TOML shape, as the payload of `h`."""
        if not isinstance(value, dict):
            return value
        ic = value.get("ic")
        if (
            isinstance(ic, dict)
            and "h" not in ic
            and any(key in ic for key in ("kind", "value", "units", "unit", "description"))
        ):
            return {**value, "ic": {"h": ic}}
        return value
