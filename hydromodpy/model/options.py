"""[model]: what the aquifer model is made of, gathered from the file of each concept."""

from __future__ import annotations

from typing import Annotated

from pydantic import BeforeValidator, Field, field_validator

from hydromodpy.model.barriers import BarrierOptions
from hydromodpy.model.boundaries import (
    BoundaryOptions,
    DrainOptions,
    check_boundaries,
    drain_or_none,
)
from hydromodpy.model.column import ColumnOptions
from hydromodpy.model.estimates import RechargeEstimatesOptions
from hydromodpy.model.initial import InitialOptions
from hydromodpy.model.lakes import LakeOptions
from hydromodpy.model.properties import PropertyOptions
from hydromodpy.model.recharge_options import EtpOptions, RechargeOptions
from hydromodpy.model.soil_options import SoilOptions
from hydromodpy.model.streams_options import ReachNetworkOptions
from hydromodpy.model.supports import ZoneOptions
from hydromodpy.model.wells import WellOptions


class ModelOptions(ColumnOptions, PropertyOptions):
    """[model] the aquifer: its column, its properties, what flows in and out, and its first head."""

    zones: dict[str, ZoneOptions] = Field(
        default_factory=dict, description="Zones a property reads."
    )
    recharge: RechargeOptions | None = Field(
        None, description="Recharge rate, or how the record of [data.recharge] is read."
    )
    soil: SoilOptions | None = Field(
        None, description="Daily soil water balance that computes the recharge."
    )
    evapotranspiration: EtpOptions | None = Field(None, description="Uptake from the water table.")
    boundaries: dict[str, BoundaryOptions] = Field(
        default_factory=dict, description="Fixed heads, one table per place."
    )
    drain: Annotated[DrainOptions | None, BeforeValidator(drain_or_none)] = Field(
        None, description="Drainage at the ground: true, a conductance, or a table."
    )
    wells: dict[str, WellOptions] = Field(default_factory=dict, description="Wells, by name.")
    streams: dict[str, ReachNetworkOptions] = Field(
        default_factory=dict, description="Stream networks whose flow is routed, by name."
    )
    lakes: dict[str, LakeOptions] = Field(
        default_factory=dict, description="Lakes with a level of their own, by name."
    )
    barriers: dict[str, BarrierOptions] = Field(
        default_factory=dict, description="Walls and faults that hold the flow back, by name."
    )
    initial: InitialOptions = Field(
        default_factory=lambda: InitialOptions(at="top"), description="Head the run starts from."
    )
    recharge_estimates: RechargeEstimatesOptions | None = Field(
        None, description="Recharge read from the records, compared with the one of the model."
    )

    _places = field_validator("boundaries")(check_boundaries)
