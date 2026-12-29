"""[model]: what the aquifer model is made of, gathered from the file of each concept."""

from __future__ import annotations

from typing import Annotated

from pydantic import BeforeValidator, field_validator, model_validator

from hydromodpy.model.barriers import BarrierOptions
from hydromodpy.model.boundaries import (
    BoundaryOptions,
    DrainOptions,
    check_boundaries,
    drain_or_none,
)
from hydromodpy.model.climate import WeatherLimits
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
from hydromodpy.options import expert, user


class ModelOptions(ColumnOptions, PropertyOptions):
    """[model] the aquifer: its column, its properties, what flows in and out, and its first head."""

    zones: dict[str, ZoneOptions] = user(
        default_factory=dict,
        examples=[{"slope": {"x": ["40 %"], "names": ["valley", "plateau"]}}],
        description="Zones of the aquifer, by name. A property can then take one value per zone.",
    )
    recharge: RechargeOptions | None = user(
        None,
        unset="the recharge of [model.soil] or of [data.recharge], else none",
        examples=["250 mm/year", {"values": [30.0, 20.0, 0.0], "unit": "mm/month"}],
        description="Recharge rate, or how the record of [data.recharge] is read.",
        fit="linear",
    )
    soil: SoilOptions | None = user(
        None,
        unset="the recharge is written or loaded",
        examples=["150 mm"],
        description="Daily water balance of the soil, which computes the recharge and the runoff "
        "from the rain and the potential evapotranspiration.",
    )
    evapotranspiration: EtpOptions | None = user(
        None,
        unset="only a negative recharge and the demand a soil left are taken",
        examples=[{"rate": {"value": 2.0, "unit": "mm/day"}, "extinction_depth": "2 m"}],
        description="Water the plants and the air take from the water table.",
    )
    weather_limits: WeatherLimits = expert(
        WeatherLimits(),
        description="Values no daily weather reaches. A record past them is refused, because its "
        "unit is most often wrong.",
    )
    boundaries: dict[str, BoundaryOptions] = user(
        default_factory=dict,
        examples=[{"west": 12.0}, {"ocean": {"level": "mean"}}],
        description="Fixed heads, one table per place: the sea, a side of the model, a stream.",
    )
    drain: Annotated[DrainOptions | None, BeforeValidator(drain_or_none)] = user(
        None,
        unset="the water table does not leave by the ground",
        examples=[True, {"conductance": "1e-3 m2/s"}],
        description="Drainage at the ground, where the water table reaches it: true, a "
        "conductance, or a table.",
    )
    wells: dict[str, WellOptions] = user(
        default_factory=dict,
        examples=[{"P1": {"at": [331250.0, 6785400.0], "rate": "-50 m3/day"}}],
        description="Wells that pump or inject, by name.",
    )
    streams: dict[str, ReachNetworkOptions] = user(
        default_factory=dict,
        examples=[{"main": {"width": "2 m"}}],
        description="Stream networks that carry their water downstream and exchange it with the "
        "aquifer, by name.",
    )
    lakes: dict[str, LakeOptions] = user(
        default_factory=dict,
        examples=[{"reservoir": {"bed_leakance": "1e-2 1/day", "initial_stage": 82.0}}],
        description="Lakes whose level is computed from their water balance, by name.",
    )
    barriers: dict[str, BarrierOptions] = user(
        default_factory=dict,
        examples=[{"fault": {"line": "fault.gpkg", "depth": 50.0, "leakance": "1e-9 1/s"}}],
        description="Walls and faults that hold the flow back, by name.",
    )
    initial: InitialOptions = user(
        default_factory=lambda: InitialOptions(at="top"),
        examples=["steady", {"depth": "3 m"}],
        description="Head the run starts from: top, bottom, steady, cycles, or a table.",
    )
    recharge_estimates: RechargeEstimatesOptions | None = user(
        None,
        unset="no comparison",
        examples=[{"methods": ["wallingford"]}],
        description="Recharge estimated from the records by other methods, and compared with the "
        "one of the model.",
    )

    _places = field_validator("boundaries")(check_boundaries)

    @model_validator(mode="after")
    def _recharge_is_a_rain(self) -> ModelOptions:
        """The rate of [model] recharge stays under weather_limits.max_rain."""
        if self.recharge is not None:
            self.recharge.refuse_beyond(self.weather_limits)
        return self
