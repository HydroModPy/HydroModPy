"""The `[model.streams.<name>]` section: one stream network, traced from the DEM or explicit.

The network laws (cell splitting, Kahn numbering, bed profile, forcings) live in `streams.py`;
this module holds the TOML section and its load-time refusals.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator

from hydromodpy.model.barriers import Conductivity
from hydromodpy.model.boundaries import check_series
from hydromodpy.model.dated import RateSeries, Series
from hydromodpy.options import Options
from hydromodpy.units import Length, read_si

STREAM_FORCINGS = {
    "headwater_inflow": "discharge",
    "runoff": "discharge",
    "rainfall": "velocity",
    "evaporation": "velocity",
}
"""The forcings of a network and their unit kind. Each name says which way the water goes."""

TransferRule = Literal["factor", "upto", "excess", "threshold"]
"""How much of an outflow moves to its receiver: a share, a cap, the excess over
a flow, or all of it above a flow."""


def transfer_amount(rule: str, value: float | str) -> float:
    """The amount of a transfer rule: a share in [0, 1] for `factor`, else a discharge in m3/s."""
    amount = read_si(value, "fraction" if rule == "factor" else "discharge")
    if rule == "factor" and not 0.0 <= amount <= 1.0:
        raise ValueError(f"a factor transfer moves a share in [0, 1], got {value}")
    if amount < 0.0:
        raise ValueError(f"the amount of a transfer is 0 or more, got {value}")
    return amount


class ReachWidth(Options):
    """Channel width law: one length (`"2 m"`), per Strahler order, or `coef * area_km2 ** exp`."""

    shorthand = "value"
    choices = ({"value": (), "by_order": (), "coef": ("exp",)},)

    value: Length | None = Field(None, gt=0.0, description="Uniform channel width, m.")
    by_order: dict[Annotated[int, Field(ge=1)], Annotated[Length, Field(gt=0.0)]] | None = Field(
        None, min_length=1, description="Channel width per Strahler order, m."
    )
    coef: float | None = Field(None, gt=0.0, description="Width of a reach draining 1 km2, m.")
    exp: float = Field(0.5, description="Exponent of the drained area in km2.")

    @model_validator(mode="after")
    def _one_law(self) -> ReachWidth:
        if self.value is None and self.by_order is None and self.coef is None:
            raise ValueError("give a width, by_order, or coef")
        if "exp" in self.model_fields_set and self.coef is None:
            raise ValueError("exp goes with coef")
        return self


class ReachOptions(Options):
    """One explicit reach of `[model.streams.<name>.reaches]`."""

    cell: tuple[int, int] | None = Field(
        None, description="Regular-grid cell [row, col]; unset = routing only."
    )
    layer: int = Field(0, ge=0, description="0-based layer of cell.")
    length: Length = Field(gt=0.0, description="Channel length along the reach, m.")
    width: Length = Field(gt=0.0, description="Channel width, m.")
    slope: float = Field(gt=0.0, description="Streambed slope, m/m.")
    top: Length = Field(description="Streambed top altitude, m.")
    upstream: list[int] = Field(default_factory=list, description="1-based ids of feeding reaches.")
    downstream: list[int] = Field(default_factory=list, description="1-based ids of fed reaches.")
    upstream_fraction: float = Field(
        1.0, ge=0.0, le=1.0, description="Share of upstream flow received, 0 to 1."
    )

    @model_validator(mode="after")
    def _layer_needs_cell(self) -> ReachOptions:
        if "layer" in self.model_fields_set and self.cell is None:
            raise ValueError("layer goes with cell")
        return self


class DiversionOptions(Options):
    """Controlled split from one explicit reach into one of its downstream reaches.

    Give the target reach `upstream_fraction = 0` when it receives only diverted water.
    """

    reach: int = Field(ge=1, description="1-based id of the reach the diversion leaves.")
    to_reach: int = Field(ge=1, description="1-based id of the receiving downstream reach.")
    rule: Literal["fraction", "excess", "threshold", "upto"] = Field(
        "fraction", description="Split rule: share of the outflow, excess, threshold or cap."
    )
    value: Series | None = Field(
        None, description="Per-period share in [0, 1] for fraction, else discharge in m3/s."
    )

    @model_validator(mode="after")
    def _value_of_its_rule(self) -> DiversionOptions:
        if self.value is not None:
            check_series(self.value, "fraction" if self.rule == "fraction" else "discharge")
        return self


class ReachNetworkOptions(Options):
    """[model.streams.<name>] one stream network, traced from the DEM or explicit."""

    min_reach_length: Length = Field(0.0, ge=0.0, description="Prune reaches shorter than this, m.")
    manning: float = Field(0.035, gt=0.0, description="Manning roughness n, s/m^(1/3).")
    bed_K: Conductivity = Field(
        1e-6, ge=0.0, description="Streambed hydraulic conductivity, m/s; 0 is pure routing."
    )
    bed_thickness: Length = Field(1.0, gt=0.0, description="Streambed thickness, m.")
    min_slope: float = Field(1e-4, gt=0.0, description="Smallest bed slope, m/m.")
    bed_incision: Length | None = Field(
        None, ge=0.0, description="Depth of streambed top below cell top, m."
    )
    max_bed_sag: Length = Field(
        5.0, ge=0.0, description="Max depth below cell top - bed_incision, m."
    )
    width: ReachWidth = Field(
        default_factory=lambda: ReachWidth(value=1.0),
        description='Reach width: one length ("2 m"), by_order, or { coef, exp }.',
    )
    connected_to_aquifer: bool = Field(
        True, description="False disconnects every reach from the aquifer (routing only)."
    )
    route_drainage: bool = Field(True, description="Route hillslope drainage into the network.")
    storage: bool = Field(
        False,
        description="Keep the water the channel holds from one step to the next. "
        "False: what enters the network leaves it within the step.",
    )
    headwater_inflow: Series | None = Field(None, description="Inflow at headwater reaches, m3/s.")
    runoff: Series | None = Field(
        None, description="Runoff into the network, m3/s, shared by length."
    )
    rainfall: RateSeries | None = Field(
        None, description="Rainfall on the channel, m/s (text with unit)."
    )
    evaporation: RateSeries | None = Field(
        None, description="Evaporation from the channel, m/s (text with unit)."
    )
    reaches: list[ReachOptions] | None = Field(
        None, description="Explicit reaches; unset traces the network from the DEM."
    )
    diversions: list[DiversionOptions] = Field(
        default_factory=list, description="Reach-to-reach splits (requires explicit reaches)."
    )
    outflow_to_lake: str | None = Field(
        None,
        min_length=1,
        description="Name of the lake in [model.lakes] the terminal reach feeds.",
    )
    outflow_rule: TransferRule = Field("factor", description="Rule of the transfer to the lake.")
    outflow_value: float | str = Field(
        1.0, description="Amount: share in [0, 1] for factor, else discharge in m3/s."
    )
    lake_feeder_snap: Length = Field(
        300.0, ge=0.0, description="Max distance from a shore a dead end snaps to a lake, m."
    )
    outlet_keepout: Length = Field(
        1000.0, ge=0.0, description="Min distance from the outlet a lake feeder keeps, m."
    )
    rectify_on_mesh: bool = Field(
        False, description="Re-draw traced reaches as a single-flow channel on the mesh."
    )
    rectify_stub_max_upstream: int = Field(
        2, description="Max upstream cells of a pruned side stub when rectify_on_mesh is on."
    )
    rectify_min_component_cells: int = Field(
        2, ge=1, description="Min cells of a kept component when rectify_on_mesh is on."
    )

    @field_validator(*STREAM_FORCINGS)
    @classmethod
    def _rate_of_zero_or_more(cls, series, info):
        if series is not None:
            check_series(series, STREAM_FORCINGS[info.field_name], non_negative=True)
        return series

    @model_validator(mode="after")
    def _amount_of_the_outflow_rule(self) -> ReachNetworkOptions:
        self.outflow_value = transfer_amount(self.outflow_rule, self.outflow_value)
        return self
