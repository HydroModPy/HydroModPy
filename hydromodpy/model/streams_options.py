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
from hydromodpy.options import Numbers, Options, dev, expert, needs, needs_one, refuses, user
from hydromodpy.units import Length, read_si

# %% constants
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


# %% widths and depths
def transfer_amount(rule: str, value: float | str) -> float:
    """The amount of a transfer rule: a share in [0, 1] for `factor`, else a discharge in m3/s.

    Parameters
    ----------
    rule : str
        Transfer rule, "factor", "upto", "excess" or "threshold".
    value : float | str
        Number or text with its unit, a share for "factor" and a discharge for the others.

    Returns
    -------
    float
        Share in [0, 1] for "factor", else a discharge in m3/s.

    Raises
    ------
    ValueError
        When the amount is negative or a factor exceeds 1.
    """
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
    ties = (needs_one(None, "value", "by_order", "coef"), needs("exp", "coef"))

    value: Length | None = user(
        None,
        gt=0.0,
        unset="the width follows by_order or coef",
        examples=["2 m"],
        description="One width for every reach.",
    )
    by_order: dict[Annotated[int, Field(ge=1)], Annotated[Length, Field(gt=0.0)]] | None = user(
        None,
        min_length=1,
        unit="m",
        unset="the width follows value or coef",
        examples=[{1: 0.5, 2: 1.0, 3: 2.0}],
        description="Width of the reaches of each Strahler order. An order that is not written "
        "takes the width of the order below it.",
    )
    coef: float | None = user(
        None,
        gt=0.0,
        unit="m",
        unset="the width follows value or by_order",
        examples=[1.2],
        description="Width of a reach that drains 1 km2, in the law coef * area ^ exp.",
    )
    exp: float = user(
        0.5,
        unit="-",
        description="Exponent of the drained area (km2) in the law coef * area ^ exp. At 0.5 the "
        "width doubles when the area is four times larger.",
    )


class BedIncision(Options):
    """Depth of the bed under the ground: one length (`"0.5 m"`), or one per Strahler order."""

    shorthand = "value"
    choices = ({"value": (), "by_order": ()},)
    ties = (needs_one(None, "value", "by_order"),)

    value: Length | None = user(
        None,
        ge=0.0,
        unit="m",
        unset="the depth follows by_order",
        examples=["0.5 m"],
        description="One depth for every reach. 0 keeps the altitude of the DEM, as in version 2.",
    )
    by_order: dict[Annotated[int, Field(ge=1)], Annotated[Length, Field(ge=0.0)]] | None = user(
        None,
        min_length=1,
        unit="m",
        unset="the depth follows value",
        examples=[{1: 0.3, 2: 0.5, 3: 1.0}],
        description="Depth of the bed of each Strahler order. An order that is not written takes "
        "the depth of the order below it.",
    )

    @property
    def depths(self) -> dict[int, float]:
        """The depth in m by Strahler order, one value being the one of order 1 and above."""
        return self.by_order if self.by_order is not None else {1: float(self.value)}


# %% an explicit network
class ReachOptions(Options):
    """One explicit reach of `[model.streams.<name>.reaches]`."""

    ties = (needs("layer", "cell"),)

    cell: tuple[int, int] | None = user(
        None,
        unset="the reach carries water and exchanges none with the aquifer",
        examples=[[4, 12]],
        description="Cell [row, col] under the reach, counted from 0, on a regular mesh.",
    )
    layer: int = user(
        0, ge=0, unit="layers", description="Layer the reach exchanges with, counted from 0."
    )
    length: Length = user(
        gt=0.0, examples=["120 m"], description="Length of the channel along the reach."
    )
    width: Length = user(
        gt=0.0, examples=["2 m"], description="Width of the channel across the flow."
    )
    slope: float = user(
        gt=0.0, unit="m/m", examples=[0.005], description="Slope of the bed along the reach."
    )
    top: Length = user(examples=[78.4], description="Altitude of the top of the streambed.")
    upstream: list[int] = user(
        default_factory=list,
        examples=[[1, 2]],
        description="Numbers of the reaches that flow into this one. The first reach of the list "
        "is 1.",
    )
    downstream: list[int] = user(
        default_factory=list,
        examples=[[4]],
        description="Numbers of the reaches this one flows into.",
    )
    upstream_fraction: float = user(
        1.0,
        ge=0.0,
        le=1.0,
        unit="-",
        description="Share of the outflow of the reach above that comes into this one, where the "
        "stream splits.",
    )


class DiversionOptions(Options):
    """Controlled split from one explicit reach into one of its downstream reaches.

    Give the target reach `upstream_fraction = 0` when it receives only diverted water.
    """

    reach: int = user(
        ge=1, examples=[3], description="Number of the reach the water is taken from."
    )
    to_reach: int = user(
        ge=1, examples=[5], description="Number of the downstream reach that receives the water."
    )
    rule: Literal["fraction", "excess", "threshold", "upto"] = user(
        "fraction",
        description="What is taken: a share of the outflow (fraction), the part above a flow "
        "(excess), all of a flow when it is there (threshold), or the outflow up to a cap (upto).",
    )
    value: Series | None = user(
        None,
        unit="- or m3/s",
        unset="nothing is taken",
        examples=[0.3, "0.05 m3/s"],
        description="Amount the rule reads: a share between 0 and 1 for fraction, a discharge for "
        "the others.",
    )

    @model_validator(mode="after")
    def _value_of_its_rule(self) -> DiversionOptions:
        """value is a share for the rule fraction, and a discharge for the others."""
        if self.value is not None:
            check_series(self.value, "fraction" if self.rule == "fraction" else "discharge")
        return self


# %% the [model.streams] section
class ReachTolerances(Numbers):
    """[model.streams.<name>.tolerances] what is too small to count in a network."""

    shortest_piece: Length = dev(
        1e-6,
        ge=0.0,
        description="Least length of stream inside a cell for a reach. A shorter one only touches "
        "the corner of the cell.",
    )
    split_sum: float = dev(
        1e-6,
        ge=0.0,
        lt=1.0,
        unit="-",
        description="Where a reach splits, difference allowed between 1 and the sum of the "
        "upstream_fraction of the reaches below.",
    )
    longest_gap: int = dev(
        2000,
        ge=1,
        unit="cells",
        description="Cells of the DEM walked down below a reach to find the next one. A reach that "
        "finds none ends there, with nothing downstream.",
    )


class ReachNetworkOptions(Options):
    """[model.streams.<name>] one stream network, traced from the DEM or explicit."""

    ties = (
        needs("rectify_on_mesh", "connected_to_aquifer"),
        refuses("rectify_on_mesh", "reaches", why="which are not traced"),
        needs("diversions", "reaches", why="because a traced reach has no number to write"),
        refuses("bed_incision", "reaches", why="whose top is the altitude of their bed"),
    )

    min_reach_length: Length = expert(
        0.0,
        ge=0.0,
        description="Traced reaches shorter than this are removed. 0 keeps them all.",
    )
    manning: float = user(
        0.035,
        gt=0.0,
        unit="s/m^(1/3)",
        description="Roughness of the channel, the n of Manning. A rougher channel holds a deeper "
        "water for the same flow.",
        fit="linear",
    )
    bed_K: Conductivity = user(
        1e-6,
        ge=0.0,
        unit="m/s",
        description="Hydraulic conductivity of the streambed. It sets how fast the stream and the "
        "aquifer exchange water, and 0 stops it.",
        fit="log",
    )
    bed_thickness: Length = user(
        1.0, gt=0.0, description="Thickness of the streambed the exchange goes through."
    )
    min_slope: float = expert(
        1e-4,
        gt=0.0,
        unit="m/m",
        description="Least slope of the bed. A flatter reach of the DEM takes this one.",
    )
    bed_incision: BedIncision = user(
        default_factory=lambda: BedIncision(value=0.5),
        examples=["0.5 m", {"by_order": {1: 0.3, 2: 0.5, 3: 1.0}}],
        description="Least depth of the bed under the top of its cell, one for the network or one "
        "per Strahler order. A bed the DEM already puts lower does not move. 0 keeps the altitude "
        "of the DEM, as in version 2.",
        fit="linear",
    )
    max_bed_sag: Length = expert(
        5.0,
        ge=0.0,
        description="How much lower than the altitude the DEM and bed_incision give the bed may go "
        "to keep its slope downstream. Read where bed_incision is above 0.",
    )
    bed_clearance: Length = expert(
        0.1,
        ge=0.0,
        description="Least height between the bottom of the streambed and the bottom of its cell, "
        "so that some aquifer stays under the stream.",
    )
    width: ReachWidth = user(
        default_factory=lambda: ReachWidth(value=1.0),
        examples=["2 m", {"coef": 1.2, "exp": 0.5}],
        description="Width of the reaches: one length, one per Strahler order, or a law of the "
        "drained area.",
    )
    connected_to_aquifer: bool = user(
        True,
        description="Let the stream and the aquifer exchange water. false only carries the water "
        "downstream.",
    )
    widest_drain_ratio: float = dev(
        5.0,
        gt=0.0,
        unit="-",
        description="A warning says when the drain a reach replaces lets out this many times more "
        "water than the bed. The ratio is an estimate from the file. The height of the water "
        "table above the ground also follows the recharge the bed has to let out.",
    )
    route_drainage: bool = user(
        True, description="Send the water the drains take at the ground into the network."
    )
    bank_drain: bool = user(
        True,
        description="Keep the drain of the ground in the cells the stream crosses, for the valley "
        "floor beside the channel. route_drainage sends its water to the reach. false leaves the bed "
        "as the only exit of these cells, as in version 2, and the water table may then stand above "
        "the ground when bed_K is low.",
    )
    storage: bool = user(
        False,
        description="Keep the water the channel holds from one step to the next. "
        "False: what enters the network leaves it within the step.",
    )
    headwater_inflow: Series | None = user(
        None,
        unit="m3/s",
        unset="nothing enters at the heads of the network",
        examples=[0.01],
        description="Water that enters at the first reaches of the network.",
    )
    runoff: Series | None = user(
        None,
        unit="m3/s",
        unset="the runoff of the catchment when it is loaded or computed, else none",
        examples=[{"path": "runoff.csv", "unit": "m3/day"}],
        description="Runoff into the whole network, shared by the length of the reaches.",
    )
    rainfall: RateSeries | None = user(
        None,
        unset="no rain on the channel",
        examples=["2 mm/day"],
        description="Rain on the water of the channel.",
    )
    evaporation: RateSeries | None = user(
        None,
        unset="no evaporation from the channel",
        examples=["3 mm/day"],
        description="Evaporation from the water of the channel.",
    )
    reaches: list[ReachOptions] | None = user(
        None,
        unset="the network is traced from the DEM",
        examples=[
            [{"cell": [4, 12], "length": "120 m", "width": "2 m", "slope": 0.005, "top": 78.4}]
        ],
        description="Reaches written one by one, in place of the network of the DEM.",
    )
    diversions: list[DiversionOptions] = user(
        default_factory=list,
        examples=[[{"reach": 1, "to_reach": 2, "value": 0.3}]],
        description="Water taken from a reach to another one, by a rule.",
    )
    outflow_to_lake: str | None = user(
        None,
        min_length=1,
        unset="the last reach leaves the model",
        examples=["reservoir"],
        description="Name of the lake of [model.lakes] the last reach flows into.",
    )
    outflow_rule: TransferRule = expert(
        "factor",
        description="What the lake receives: a share of the outflow (factor), the outflow up to a "
        "cap (upto), the part above a flow (excess), or all of it above a flow (threshold).",
    )
    outflow_value: float | str = expert(
        1.0,
        unit="- or m3/s",
        examples=["0.05 m3/s"],
        description="Amount outflow_rule reads: a share between 0 and 1 for factor, a discharge "
        "for the others.",
    )
    lake_feeder_snap: Length = expert(
        300.0,
        ge=0.0,
        description="A stream that ends without a reach below it flows into a lake whose shore is "
        "closer than this.",
    )
    lake_feeder_near_miss: float = dev(
        3.0,
        ge=1.0,
        unit="-",
        description="A warning says when a stream ends short of a lake, by up to this many times "
        "lake_feeder_snap. One that ends further away is taken to flow elsewhere.",
    )
    outlet_keepout: Length = expert(
        1000.0,
        ge=0.0,
        description="Around the outlet, within this distance, no stream is joined to a lake.",
    )
    rectify_on_mesh: bool = expert(
        False,
        description="Draw the traced reaches again along the cells, one cell wide, so that the "
        "stream follows the lowest way down the mesh.",
    )
    rectify_stub_max_upstream: int = dev(
        2,
        unit="cells",
        description="With rectify_on_mesh, a branch that runs beside the channel is removed when at "
        "most this many cells feed it. A negative number keeps every branch.",
    )
    rectify_min_component_cells: int = dev(
        2,
        ge=1,
        unit="cells",
        description="With rectify_on_mesh, fewest cells of a piece of stream for it to be kept.",
    )
    tolerances: ReachTolerances = dev(
        ReachTolerances(), description="What is too small to count when the network is built."
    )

    @field_validator(*STREAM_FORCINGS)
    @classmethod
    def _rate_of_zero_or_more(cls, series, info):
        """The inflow, the runoff, the rain and the evaporation are 0 or more."""
        if series is not None:
            check_series(series, STREAM_FORCINGS[info.field_name], non_negative=True)
        return series

    @model_validator(mode="after")
    def _amount_of_the_outflow_rule(self) -> ReachNetworkOptions:
        """outflow_value is a share for the rule factor, and a discharge for the others."""
        self.outflow_value = transfer_amount(self.outflow_rule, self.outflow_value)
        return self
