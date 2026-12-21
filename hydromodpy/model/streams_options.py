"""The [flow.sinks_sources.sfr.<id>] section: one stream network, traced or explicit.

The laws of the network (cells, lengths, bed profile, numbering) live in `streams.py`;
this file holds the TOML section and its refusals. SFR of MODFLOW 6 reads the reaches
through `packagedata` (cellid, rlen, rwid, rgrd, rtp, rbth, rhk, man, ustrf) and their
connections through `connectiondata`.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hydromodpy.model.dated import (
    ConstantForcing,
    DatedForcing,
    PiecewiseForcing,
    SeasonalForcing,
)
from hydromodpy.model.wells import WellLocation
from hydromodpy.units import Length, parse, to_si

SFR_DIRECTED_FORCINGS = ("headwater_inflow", "runoff", "rainfall", "evaporation")
"""Forcings whose name says the direction of the water: each declares zero or more."""


class ReachWidthConstant(BaseModel):
    """A uniform reach width."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["constant"] = "constant"
    value: Length = Field(description="Uniform reach width rwid [m] for all reaches.")


class ReachWidthByOrder(BaseModel):
    """A width per Strahler stream order."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["by_order"] = "by_order"
    widths: dict[int, Length] = Field(description="Reach width rwid [m] per Strahler order.")

    @field_validator("widths")
    @classmethod
    def _non_empty(cls, value: dict[int, Length]) -> dict[int, Length]:
        if not value:
            raise ValueError(
                "flow.sinks_sources.sfr width 'by_order' needs at least one Strahler order"
            )
        return value


class ReachWidthPowerLaw(BaseModel):
    """A hydraulic-geometry width: rwid = coef * area_km2 ** exp [m]."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["power_law"] = "power_law"
    coef: float = Field(gt=0.0, description="Width [m] of a reach that drains 1 km2.")
    exp: float = Field(0.5, description="Exponent of the drained area in km2.")


ReachWidth = Annotated[
    ReachWidthConstant | ReachWidthByOrder | ReachWidthPowerLaw, Field(discriminator="kind")
]
"""The reach-width laws of `width`."""


class ReachOptions(BaseModel):
    """One explicit reach of `reaches`."""

    model_config = ConfigDict(extra="forbid")
    cell: WellLocation | None = Field(None, description="Cell of the reach; None = routing only.")
    length: Length = Field(description="Length along the channel rlen [m].")
    width: Length = Field(description="Channel width rwid [m].")
    slope: float = Field(gt=0.0, description="Bed slope rgrd, m of drop per m.")
    top: Length = Field(description="Streambed top rtp [m].")
    upstream: list[int] = Field(default_factory=list, description="1-based ids of the feeders.")
    downstream: list[int] = Field(default_factory=list, description="1-based ids of the fed.")
    ustrf: float = Field(1.0, ge=0.0, description="Share of the upstream flow received, 0 to 1.")


class DiversionOptions(BaseModel):
    """A controlled split from one reach into one of its downstream reaches.

    Give the target ustrf = 0 when it receives the diverted water only.
    """

    model_config = ConfigDict(extra="forbid")
    reach: int = Field(ge=1, description="1-based id of the reach the diversion leaves.")
    to_reach: int = Field(ge=1, description="1-based id of the receiving downstream reach.")
    cprior: Literal["FRACTION", "EXCESS", "THRESHOLD", "UPTO"] = "FRACTION"
    divflow: DatedForcing | None = Field(
        None,
        description="Per period: a share of the outflow in [0, 1] for FRACTION, else m3/s.",
    )


def _declared_values(forcing: object) -> list[float]:
    """The values a forcing declares in the file, before any csv is read."""
    if isinstance(forcing, ConstantForcing):
        value = forcing.value
        return [parse(value)[0] if isinstance(value, str) else float(value)]
    if isinstance(forcing, SeasonalForcing):
        mapping = forcing.by_month if forcing.by_month is not None else forcing.by_season or {}
        return [float(value) for value in mapping.values()]
    if isinstance(forcing, PiecewiseForcing):
        return [v for seg in forcing.segments for v in _declared_values(seg.forcing)]
    return []


class ReachNetworkOptions(BaseModel):
    """[flow.sinks_sources.sfr.<id>] one stream network, traced or explicit."""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = Field(description="Whether this network is built. Required.")
    min_reach_length: Length = Field(0.0, description="Prune reaches shorter than this [m].")
    manning: float = Field(0.035, gt=0.0, description="Manning roughness n, s/m^(1/3).")
    streambed_k: float = Field(
        1e-6, ge=0.0, description="Streambed conductivity rhk, in streambed_k_unit."
    )
    streambed_k_unit: str = Field(
        "m/s", description="Unit of streambed_k, a velocity (m/s, m/day)."
    )
    streambed_thickness: Length = Field(1.0, description="Streambed thickness rbth [m], > 0.")
    min_slope: float = Field(1e-4, gt=0.0, description="Smallest bed slope rgrd, m/m.")
    bed_incision: Length | None = Field(
        None, description="Depth [m] of rtp below the reach's cell top."
    )
    max_bed_sag: Length = Field(
        5.0, description="How far [m] below cell top - incision the bed may sink."
    )
    width: ReachWidth = Field(
        default_factory=lambda: ReachWidthConstant(value=1.0), description="The reach-width law."
    )
    connected_to_aquifer: bool = Field(True, description="False: no aquifer cell on any reach.")
    route_drainage: bool = Field(True, description="Route the hillslope drainage into the network.")
    storage: bool = Field(False, description="Enable the channel-storage term.")
    headwater_inflow: DatedForcing | None = Field(
        None, description="Inflow at the headwaters [m3/s]."
    )
    runoff: DatedForcing | None = Field(
        None, description="Runoff into the network [m3/s], shared by length."
    )
    rainfall: DatedForcing | None = Field(None, description="Rainfall on the channel [m/s].")
    evaporation: DatedForcing | None = Field(
        None, description="Evaporation from the channel [m/s]."
    )
    reaches: list[ReachOptions] | None = Field(
        None, description="Explicit reaches; None traces the network."
    )
    diversions: list[DiversionOptions] = Field(
        default_factory=list, description="Reach-to-reach splits."
    )
    outflow_to_lake: int | None = Field(
        None, ge=1, description="1-based lake the last reach feeds."
    )
    outflow_mvrtype: Literal["FACTOR", "UPTO", "EXCESS", "THRESHOLD"] = Field(
        "FACTOR", description="Rule of the outflow transfer to the lake."
    )
    outflow_value: float = Field(
        1.0, ge=0.0, description="Amount of the rule: share for FACTOR, m3/s else."
    )
    lake_feeder_snap: Length = Field(
        300.0, description="Max [m] from a shore a dead end snaps to a lake."
    )
    outlet_keepout: Length = Field(
        1000.0, description="Min [m] from the outlet a feeder must keep."
    )
    rectify_on_mesh: bool = Field(
        False, description="Re-derive the reach cells as a single-flow channel."
    )
    rectify_stub_max_upstream: int = Field(2, description="Max upstream cells of a pruned stub.")
    rectify_min_component_cells: int = Field(2, description="Min cells of a kept component.")

    @model_validator(mode="after")
    def _refuse_negative_forcings(self) -> ReachNetworkOptions:
        for keyword in SFR_DIRECTED_FORCINGS:
            negative = [v for v in _declared_values(getattr(self, keyword)) if v < 0.0]
            if negative:
                raise ValueError(
                    f"Stream network {keyword} = {negative[0]:g} is negative. The name says "
                    "the direction of the water, so the value is a rate of zero or more. "
                    f"Write {keyword} as a positive rate."
                )
        return self

    @field_validator("streambed_k_unit")
    @classmethod
    def _velocity_unit(cls, value: str) -> str:
        try:
            to_si(1.0, value, "velocity")
        except ValueError as exc:
            raise ValueError(
                f"streambed_k_unit {value!r} is not a velocity unit (m/s, m/day, m/h): {exc}"
            ) from None
        return value

    @model_validator(mode="after")
    def _validate_outflow(self) -> ReachNetworkOptions:
        if (
            self.outflow_to_lake is not None
            and self.outflow_mvrtype == "FACTOR"
            and not 0.0 <= self.outflow_value <= 1.0
        ):
            raise ValueError(
                "flow.sinks_sources.sfr outflow_value must be in [0, 1] for a FACTOR coupling"
            )
        return self
