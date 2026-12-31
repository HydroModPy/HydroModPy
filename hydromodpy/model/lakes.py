"""[model.lakes.<name>]: options of one lake, and the frozen `Lake` records.

A lake takes its footprint polygon from `[data] lake_geometry`, optional bed carving from
`[data] lake_bathymetry` reconciled to `[data] lake_abacus`, a bed leakance `bed_leakance`
[1/s], an initial stage [m], hydraulic outlets (weir, Manning channel, specified release, gate)
and `Series` forcings. Cells, carved bed and mask live in `lake_cells.py` and `lake_bed.py`.

Each `Lake` holds one row per aquifer cell connection: VERTICAL through the bed or
HORIZONTAL through the bank (band `belev`-`telev`, flow length `connlen`, face width
`connwidth` in m), the stage-volume-area table, outlets, and per-period SI forcings
(Langevin et al. 2017, mf6io.pdf, LAK package).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, NamedTuple

import numpy as np
from pydantic import Field, field_validator, model_validator

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.events import warn
from hydromodpy.grid import Grid, edge_ids, geometry, neighbours
from hydromodpy.model.barriers import Leakance, WallOptions
from hydromodpy.model.boundaries import check_series
from hydromodpy.model.column import Column, top_active_layer
from hydromodpy.model.dated import RateSeries, Series, period_values
from hydromodpy.model.streams_options import TransferRule, transfer_amount
from hydromodpy.options import Numbers, Options, dev, expert, needs, needs_one, user
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.lakes import lake_catchments
from hydromodpy.time import TimeAxis
from hydromodpy.units import Days, Length, to_si

if TYPE_CHECKING:
    from shapely.geometry import LineString

    from hydromodpy.model.lake_bed import LakeBed


# %% options
FORCING_KINDS = {
    "rainfall": "velocity",
    "evaporation": "velocity",
    "runoff": "discharge",
    "inflow": "discharge",
    "withdrawal": "discharge",
}
"""Each lake forcing and its unit kind: flux per unit surface or volumetric discharge."""

MANAGED_FORCINGS = ("inflow", "withdrawal")
"""Managed transfers, zeroed on steady spin-up periods."""


GATE_SERIES = {"opening": "fraction", "target": "length", "minimum": "discharge"}
"""The kind of each series of a gate."""


class LakeTolerances(Numbers):
    """[model.lakes.<name>.tolerances] differences that are too small to matter."""

    thinnest_bank: Length = dev(
        1e-3,
        ge=0.0,
        description="Least height of a layer that faces the lake for the bank to exchange water.",
    )
    same_crest: Length = dev(
        1e-3,
        ge=0.0,
        description="Two weirs that spill into each other are refused when their crests are "
        "closer than this.",
    )
    dead_volume: float = dev(
        0.05,
        gt=0.0,
        lt=1.0,
        unit="-",
        description="A warning says when this share of the volume of the abacus is under the "
        "lowest point of the lake on the mesh, where it cannot leave, or when the mesh goes "
        "deeper than the abacus by this share of its height.",
    )


class OutletMoverOptions(Options):
    """`mover` of an outlet: a controlled transfer of its outflow (MF6 MVR)."""

    choices = ({"lake": (), "reach": (), "downstream_reach": ("discharge_at",)},)
    ties = (needs_one(None, "lake", "reach", "downstream_reach"),)

    lake: str | None = user(
        None,
        unset="the receiver is a reach",
        examples=["downstream_pond"],
        description="Name of the lake of [model.lakes] that receives the water.",
    )
    reach: int | None = user(
        None,
        ge=1,
        unset="the receiver is a lake, or the reach at the dam foot",
        examples=[12],
        description="Stream reach that receives the water, counted from 1.",
    )
    downstream_reach: Literal[True] | None = user(
        None,
        unset="the receiver is named by lake or reach",
        examples=[True],
        description="Send the water to the stream reach at the foot of the dam, found by itself.",
    )
    discharge_at: tuple[float, float] | None = user(
        None,
        unit="m",
        unset="the outlet of [site]",
        examples=[[331250.0, 6785400.0]],
        description="Point [x, y] where the spillway gives its water back to the stream.",
    )
    rule: TransferRule = user(
        "factor",
        description="What moves: a share of the outflow (factor), the outflow up to a cap (upto), "
        "the part above a flow (excess), or all of it above a flow (threshold).",
    )
    value: float | str = user(
        1.0,
        unit="- or m3/s",
        examples=["0.05 m3/s"],
        description="Amount the rule reads: a share between 0 and 1 for factor, a discharge for "
        "the others.",
    )

    @model_validator(mode="after")
    def _amount_of_its_rule(self) -> OutletMoverOptions:
        """value is a share between 0 and 1 for the rule factor, and a discharge for the others."""
        self.value = transfer_amount(self.rule, self.value)
        return self


class _OutletBase(Options):
    """Where the water of an outlet goes: straight to a lake, or through a mover."""

    choices = ({"to": (), "mover": ()},)

    to: str | None = user(
        None,
        unset="the water leaves the model",
        examples=["downstream_pond"],
        description="Name of the lake of [model.lakes] that receives the whole outflow.",
    )
    mover: OutletMoverOptions | None = user(
        None,
        unset="no transfer to a stream, and none by a rule",
        examples=[{"downstream_reach": True}],
        description="Transfer of the outflow to a lake or to a stream reach, whole or in part.",
    )


class WeirOutlet(_OutletBase):
    """Sharp-crest weir: Q = 2/3 Cd width sqrt(2 g) (stage - crest)^(3/2), Cd = 0.61.

    MODFLOW 6 fixes Cd, so Q = 1.801 width h^(3/2). For a known law Q = C h^(3/2), write
    width = C / 1.801.
    """

    ties = (needs("drowned", "to"),)

    type: Literal["weir"] = user("weir", description="An outlet over the crest of a weir.")
    crest: Length = user(
        examples=[84.5], description="Altitude of the crest. The lake spills above it."
    )
    width: Length = user(
        gt=0.0, examples=["12 m"], description="Width of the crest across the flow."
    )
    drowned: bool = user(
        False,
        description="Let the lake below drown the crest: the water goes from the higher lake to the "
        "lower one, both ways, above the crest. For a forebay whose sill the reservoir covers.",
    )


class ManningOutlet(_OutletBase):
    """Wide Manning channel: Q = width / manning depth^(5/3) sqrt(slope)."""

    type: Literal["manning"] = user("manning", description="An outlet by an open channel.")
    invert: Length = user(
        examples=[83.2], description="Altitude of the bed of the channel where it leaves the lake."
    )
    width: Length = user(
        gt=0.0, examples=["3 m"], description="Width of the channel across the flow."
    )
    manning: float = user(
        gt=0.0,
        unit="s/m^(1/3)",
        examples=[0.035],
        description="Roughness of the channel, the n of Manning. A rougher bed lets less water out.",
    )
    slope: float = user(
        gt=0.0, unit="m/m", examples=[0.002], description="Slope of the bed of the channel."
    )


class SpecifiedOutlet(_OutletBase):
    """A release the operator sets: a gate or a pumped discharge."""

    type: Literal["specified"] = user("specified", description="A discharge that is written.")
    rate: Series = user(
        unit="m3/s",
        examples=[-0.05, {"path": "release.csv", "unit": "m3/day"}],
        description="Discharge of the outlet. A negative one leaves the lake.",
    )

    @field_validator("rate")
    @classmethod
    def _a_discharge(cls, series: Series) -> Series:
        """rate is a discharge."""
        check_series(series, "discharge")
        return series


class GateLaw(Options):
    """`law` of a gate: Q = coefficient (stage - origin)^exponent, 0 under the origin."""

    coefficient: float = user(
        gt=0.0,
        unit="m3/s per m^exponent",
        examples=[2.27],
        description="Discharge of the gate fully open under 1 m of water.",
    )
    origin: Length = user(
        examples=["71.8 m"], description="Altitude the head on the gate is counted from."
    )
    exponent: float = user(
        0.5,
        gt=0.0,
        description="Power of the head: 0.5 for a gate under water, 1.5 for a crest or a flap.",
    )


class GateOutlet(_OutletBase):
    """A gate the operator moves: its discharge follows the stage computed at each step.

    Fully open it lets out `law` or `curve`, times `opening`. With a `target` it opens only as
    much as it takes to bring the lake back to that stage, between `minimum` and fully open.
    """

    choices = ({"law": (), "curve": ()},)
    ties = (
        needs_one(None, "law", "curve"),
        needs("minimum", "target"),
        needs("response", "target"),
    )

    type: Literal["gate"] = user("gate", description="A gate whose discharge follows the stage.")
    law: GateLaw | None = user(
        None,
        unset="the discharge is read in curve",
        examples=[{"coefficient": 2.27, "origin": "71.8 m", "exponent": 0.5}],
        description="Formula of the discharge of the gate fully open.",
    )
    curve: list[tuple[float, float]] | None = user(
        None,
        min_length=2,
        unit="m, m3/s",
        unset="the discharge follows law",
        examples=[[[59.0, 0.0], [61.0, 54.0], [61.5, 74.0]]],
        description="Discharge of the gate fully open against the stage, as pairs [stage, "
        "discharge]. Linear between two pairs, constant past the ends.",
    )
    opening: Series | None = user(
        None,
        unset="the gate can open fully",
        examples=[0.5, {"path": "opening.csv"}],
        description="Share of the full discharge the gate can let out, between 0 and 1.",
    )
    target: Series | None = user(
        None,
        unit="m",
        unset="the gate stays at its opening",
        examples=[
            "84.6 m",
            {"by_season": {"winter": 84.6, "spring": 85.1, "summer": 85.3, "autumn": 84.6}},
        ],
        description="Stage the operator wants. Above it the gate releases what stands over it.",
    )
    response: Days = user(
        5.0,
        gt=0.0,
        unit="days",
        description="Time the operator takes to bring the lake back to its target.",
    )
    minimum: Series | None = user(
        None,
        unit="m3/s",
        unset="the gate closes under the target",
        examples=["0.09 m3/s"],
        description="Discharge the gate always lets out, the reserved flow, as far as it can.",
    )

    @field_validator("curve")
    @classmethod
    def _curve_rises(cls, curve):
        """The stages of curve go up, and its discharges are positive and never go down."""
        if curve is not None:
            stage, discharge = np.asarray(curve, dtype=float).T
            if (
                np.any(np.diff(stage) <= 0.0)
                or discharge[0] < 0.0
                or np.any(np.diff(discharge) < 0.0)
            ):
                raise ValueError(
                    "write the pairs by rising stage, with a discharge that does not go down"
                )
        return curve

    @field_validator("opening", "target", "minimum")
    @classmethod
    def _of_its_kind(cls, series: Series | None, info) -> Series | None:
        """opening is a share, target a stage and minimum a discharge."""
        if series is not None:
            check_series(series, GATE_SERIES[info.field_name])
        return series


OutletOptions = Annotated[
    WeirOutlet | ManningOutlet | SpecifiedOutlet | GateOutlet, Field(discriminator="type")
]
"""One outlet of a lake."""


class LakeBedOptions(Options):
    """`bed`: the bathymetry of [data] lake_bathymetry carved into the column."""

    ties = (needs("exposed_band_runoff", "dynamic_area"),)

    reconcile_to_abacus: bool = expert(
        True,
        description="Move the bed so that the area flooded at each stage is the one of [data] "
        "lake_abacus. The shape of the bathymetry is kept, not its altitudes.",
    )
    dynamic_area: bool = user(
        False,
        description="Keep the cells of the lake active, so that the lake shrinks and grows with "
        "its stage.",
    )
    exposed_band_runoff: bool = expert(
        False, description="Send the runoff of the bed that has come out of the water to the lake."
    )
    bank_seepage: bool = expert(
        True,
        description="Let water pass by the banks too, not by the bed alone. Read with "
        "dynamic_area.",
    )
    min_thickness: Length = expert(
        0.5,
        gt=0.0,
        description="Least thickness a layer keeps when the bed is carved. A bed that is too deep "
        "for it is raised.",
    )
    bed_shift: Length = dev(
        0.01,
        ge=0.0,
        description="A warning says when min_thickness moves the bed by more than this.",
    )
    min_pixels: int = dev(
        1,
        ge=1,
        unit="pixels",
        description="Fewest pixels of the bathymetry in a cell for their mean to be taken. Under "
        "it, the value is read at the centre of the cell.",
    )
    area_gap: float = expert(
        0.05,
        ge=0.0,
        unit="-",
        description="Difference between the area of the lake on the mesh and its largest area in "
        "the abacus, as a share, above which a warning is written.",
    )

    short_form = {"const": True}

    @classmethod
    def expand(cls, value: Any) -> Any:
        """`bed = true` carves with the defaults.

        Parameters
        ----------
        value : Any
            Value written for the bed option.

        Returns
        -------
        Any
            Empty table for True, else the value unchanged.
        """
        return {} if value is True else value


class LakeFootprint(Numbers):
    """[model.lakes.<name>.footprint] which cells belong to the lake, from its polygon."""

    covered_share: float = dev(
        0.5,
        gt=0.0,
        lt=1.0,
        unit="-",
        description="A cell of a mesh that follows the shore is in the lake when the polygon "
        "covers more than this share of it.",
    )
    sliver_share: float = dev(
        1e-6,
        ge=0.0,
        lt=1.0,
        unit="-",
        description="On another mesh every cell the polygon touches is in the lake, but for an "
        "overlap under this share of the cell. A larger share leaves out cells of the shore.",
    )
    open_shore: float = dev(
        1e-6,
        ge=0.0,
        lt=1.0,
        unit="-",
        description="Share of the length of the shores that the faces of the mesh may miss for "
        "the shores to count as closed. The lake is then what they enclose.",
    )


class WallLaying(Numbers):
    """[model.lakes.<name>.cutoff_wall.laying] how the wall is laid on the shore and checked."""

    facing_angle: float = expert(
        45.0,
        gt=0.0,
        le=90.0,
        unit="degrees",
        description="Largest angle between the shortest way to the shore and the normal of the "
        "trace for the trace to face the shore there. A larger angle lays the wall on more shore.",
    )
    trace_points: int = dev(
        2000,
        ge=2,
        unit="points",
        description="Points read along the trace to find the shore it faces.",
    )
    finest_step: Length = dev(
        0.05, gt=0.0, description="Least distance between two of these points, on a short trace."
    )
    direction_step: float = dev(
        1e-6,
        gt=0.0,
        lt=0.1,
        unit="-",
        description="Distance between the two points that give the direction of the wall at a "
        "place, as a share of its length. A longer one rounds its corners.",
    )
    leak_reach: float = dev(
        3.0,
        gt=0.0,
        unit="faces",
        description="Distance from the wall, in lengths of its longest face, where the check looks "
        "for a way around the wall. A longer one also finds the ways far from the dam.",
    )


class DamAxis(Numbers):
    """[model.lakes.<name>.cutoff_wall.dam_axis] how `auto` draws the axis of the dam.

    The axis is the width of the lake across the way to the outlet, a little behind the shore.
    """

    setback: Length = expert(
        15.0,
        ge=0.0,
        description="Distance from the shore to where the width of the lake is read, inside the "
        "lake. Too short, it reads a bay of the shore.",
    )
    extension: float = expert(
        1.12,
        ge=1.0,
        unit="-",
        description="Length of the axis over the width of the lake, so that the dam passes both "
        "banks.",
    )
    half_length: Length = expert(
        8000.0,
        gt=0.0,
        description="Half of the length of the line that reads the width. It must be longer than "
        "the lake is wide.",
    )


class CutoffWallOptions(WallOptions):
    """`cutoff_wall`: a dam wall laid on the lake shore."""

    choices = ({"line": (), "auto": ()},)
    ties = (needs_one(None, "line", "auto"), needs("dam_axis", "auto"))

    auto: Literal[True] | None = user(
        None,
        unset="the trace is written in line",
        examples=[True],
        description="Draw the dam by itself, on the shore nearest to the outlet of [site].",
    )
    snap_tolerance: Length = user(
        50.0,
        ge=0.0,
        description="Largest distance between the trace and the shore. The wall is moved onto the "
        "shore within it, and refused beyond.",
    )
    laying: WallLaying = expert(
        WallLaying(), description="How the wall is laid on the shore, and how its seal is checked."
    )
    dam_axis: DamAxis = expert(
        DamAxis(), description="How auto draws the axis of the dam across the lake."
    )


class LakeOptions(Options):
    """[model.lakes.<name>] one lake or reservoir."""

    bed_leakance: Leakance = user(
        ge=0.0,
        unit="1/s",
        examples=["1e-2 1/day"],
        description="Conductivity of the bed over its thickness. It sets how fast the lake and the "
        "aquifer exchange water, and 0 seals the bed.",
        fit="log",
        words="bedleak lakebed",
    )
    initial_stage: Length = user(
        examples=[82.0], description="Altitude of the water at the start of the run."
    )
    steady_stage_hold: bool = user(
        False,
        description="Hold the water at initial_stage during the steady periods, instead of "
        "computing its level.",
    )
    occupied_layers: int = user(
        1,
        ge=1,
        unit="layers",
        description="Layers from the top that the lake fills. One active layer stays under it.",
    )
    fill_enclosed_cells: bool = user(
        False, description="Fill the islands of the footprint, which are then under the lake."
    )
    surface_depression: Length | None = expert(
        None,
        ge=0.0,
        unset="the solver takes 0.1 m",
        examples=[0.1],
        description="Water depth under which the exchange by the bed fades out. A larger depth "
        "helps the solver when parts of the lake dry.",
    )
    tolerances: LakeTolerances = dev(
        LakeTolerances(), description="Heights under which two altitudes are the same."
    )
    footprint: LakeFootprint = dev(
        LakeFootprint(), description="Which cells belong to the lake, from its polygon."
    )
    bed: LakeBedOptions | None = user(
        None,
        unset="the lake lies flat on the layers it fills",
        examples=[True, {"dynamic_area": True}],
        description="Carve the bathymetry of [data] lake_bathymetry in the model: true, or a "
        "table.",
    )
    outlets: list[OutletOptions] = user(
        default_factory=list,
        examples=[[{"type": "weir", "crest": 84.5, "width": 12.0}]],
        description="Ways the water leaves the lake: weirs, channels and written releases.",
    )
    cutoff_wall: CutoffWallOptions | None = user(
        None,
        unset="no wall under the dam",
        examples=[{"auto": True, "depth": 20.0, "K": "1e-9 m/s", "thickness": "1 m"}],
        description="Wall in the ground under the dam, laid on the shore of the lake.",
    )
    rainfall: RateSeries | None = user(
        None,
        unset="the rain on the catchment when it is loaded, else none",
        examples=["2 mm/day"],
        description="Rain on the water of the lake.",
    )
    evaporation: RateSeries | None = user(
        None,
        unset="the potential evapotranspiration of the catchment when it is loaded, else none",
        examples=["3 mm/day"],
        description="Evaporation from the water of the lake.",
    )
    runoff: Series | None = user(
        None,
        unit="m3/s",
        unset="the runoff of the ground that drains to the lake when it is loaded, else none",
        examples=[{"path": "runoff.csv", "unit": "m3/day"}],
        description="Runoff from the land into the lake.",
    )
    inflow: Series | None = user(
        None,
        unit="m3/s",
        unset="the record of [data] lake_inflow when it is loaded, else none",
        examples=[0.02],
        description="Other water brought to the lake, by a pipe or a stream outside the model.",
    )
    withdrawal: Series | None = user(
        None,
        unit="m3/s",
        unset="the record of [data] lake_withdrawal when it is loaded, else none",
        examples=[0.1],
        description="Water taken from the lake, written positive.",
    )

    @field_validator(*FORCING_KINDS)
    @classmethod
    def _rate_of_zero_or_more(cls, series, info):
        """The rain, the evaporation, the runoff, the inflow and the withdrawal are 0 or more."""
        if series is not None:
            check_series(series, FORCING_KINDS[info.field_name], non_negative=True)
        return series


# %% the Lake record
@dataclass(frozen=True)
class Gate:
    """The law of one gate, in SI. Its series are in `Lake.forcings`, under `gate_key`.

    Parameters
    ----------
    coefficient : float
        Discharge fully open under 1 m of water in m3/s, 0 when `stage` and `discharge` give it.
    origin : float
        Altitude the head is counted from in m.
    exponent : float
        Power of the head.
    stage : np.ndarray
        Stages of the curve in m, ascending, empty with a formula.
    discharge : np.ndarray
        Discharge fully open at each stage in m3/s, empty with a formula.
    response : float
        Time to come back to the target in s.
    """

    coefficient: float
    origin: float
    exponent: float
    stage: np.ndarray
    discharge: np.ndarray
    response: float


@dataclass(frozen=True)
class Outlet:
    """One lake outlet.

    `index` is the global outlet number (lakes in table order, then the outlets of each),
    `lake` the 0-based lake index, `receiver` the direct destination (-1 leaves the model,
    else a 0-based lake index). A mover outlet carries `mover_receiver` ("lake"/"reach"),
    `mover_id` (0-based, -1 when `downstream_reach` leaves the reach to the stream step),
    `mover_type` and `mover_value`. The discharge of a SPECIFIED outlet is a series of its
    lake, `Lake.forcings[release_key(index)]`. A `GATE` and a drowned weir follow the stages
    of the step before, set by the solver at each step.

    Parameters
    ----------
    index : int
        Global outlet number, lakes in table order then the outlets of each.
    lake : int
        Index of the lake, from 0.
    kind : str
        `WEIR`, `MANNING`, `SPECIFIED`, `GATE`, or `BACKFLOW` for the way back over a drowned weir.
    invert : float
        Crest of a weir or bed of a channel, as an altitude in m, 0 for a specified outlet.
    width : float
        Width of the outlet across the flow in m, 0 for a specified outlet.
    rough : float
        Manning roughness of a channel in s/m^(1/3), 0 for the other outlets.
    slope : float
        Bed slope of a channel in m/m, 0 for the other outlets.
    receiver : int
        Index of the lake that receives the water, from 0, -1 when it leaves the model.
    mover_receiver : str | None, optional
        `lake` or `reach` for a mover outlet, None without mover.
    mover_id : int | None, optional
        Index of the receiver from 0, -1 when the reach at the dam foot is left to the stream step.
    mover_type : str, optional
        Rule of the transfer, such as `FACTOR`.
    mover_value : float, optional
        Amount the rule reads, a share for `FACTOR`, a discharge for the other rules.
    drowned_by : int | None, optional
        Index of the lake on the other side of a drowned weir, None for a free fall.
    gate : Gate | None, optional
        Law of a `GATE`, None for the other outlets.
    """

    index: int
    lake: int
    kind: str
    invert: float
    width: float
    rough: float
    slope: float
    receiver: int
    mover_receiver: str | None = None
    mover_id: int | None = None
    mover_type: str = "FACTOR"
    mover_value: float = 1.0
    drowned_by: int | None = None
    gate: Gate | None = None


@dataclass(frozen=True)
class Lake:
    """One lake of the Model, in SI.

    `cells` are the lake cell ids, ascending. The connections are one array per row field,
    described by `LakeConnections`. The table is stage (m), volume (m3) and surface area
    (m2), sorted by stage. `forcings` holds every series of the lake, (nper,): each declared
    or loaded forcing, in m/s on the lake surface or in m3/s (inflow and withdrawal are zero
    on the steady periods), and the discharge of each specified outlet under `release_key`,
    in m3/s, positive into the lake. `band_runoff_rate` is the overland runoff of the catchment in m/s,
    (nper,), that the emerged bed sheds to the pool at each step on top of
    `forcings["runoff"]`; None when the lake does not ask for it.

    Parameters
    ----------
    id : str
        Name of the lake in `[model.lakes]`.
    cells : np.ndarray
        Cell ids of the lake, ascending, (n,).
    conn_layer : np.ndarray
        Layer of each aquifer connection, (m,).
    conn_cell : np.ndarray
        Cell of each connection, (m,).
    conn_kind : np.ndarray
        `VERTICAL` through the bed or `HORIZONTAL` through the bank, (m,).
    conn_bedleak : np.ndarray
        Bed leakance of each connection in 1/s, (m,).
    conn_belev : np.ndarray
        Bottom altitude of each bank band in m, (m,), 0 on a bed row.
    conn_telev : np.ndarray
        Top altitude of each bank band in m, (m,), 0 on a bed row.
    conn_len : np.ndarray
        Flow length of each bank connection in m, (m,), 0 on a bed row.
    conn_width : np.ndarray
        Face width of each bank connection in m, (m,), 0 on a bed row.
    table_stage : np.ndarray
        Stages of the table in m, ascending, (k,).
    table_volume : np.ndarray
        Volume at each stage in m3, (k,).
    table_sarea : np.ndarray
        Surface area at each stage in m2, (k,).
    start_stage : float
        Stage at the start of the run in m.
    surfdep : float | None
        Depth under which the exchange by the bed fades out in m, None for the solver default.
    outlets : tuple[Outlet, ...]
        Outlets of the lake.
    forcings : dict[str, np.ndarray]
        Series of the lake by name, (nper,), rates in m/s and discharges in m3/s.
    steady_hold : bool
        True to hold the start stage during the steady periods.
    band_runoff_rate : np.ndarray | None, optional
        Overland runoff rate that the emerged bed sheds to the pool in m/s, (nper,), or None.
    """

    id: str
    cells: np.ndarray  # (n,) int64
    conn_layer: np.ndarray  # (m,) int64
    conn_cell: np.ndarray  # (m,) int64
    conn_kind: np.ndarray  # (m,) "VERTICAL" | "HORIZONTAL"
    conn_bedleak: np.ndarray  # (m,) float64, 1/s
    conn_belev: np.ndarray  # (m,) float64
    conn_telev: np.ndarray  # (m,) float64
    conn_len: np.ndarray  # (m,) float64
    conn_width: np.ndarray  # (m,) float64
    table_stage: np.ndarray  # (k,) float64
    table_volume: np.ndarray  # (k,) float64
    table_sarea: np.ndarray  # (k,) float64
    start_stage: float  # m
    surfdep: float | None  # m; the solver takes the max over lakes, default 0.1
    outlets: tuple[Outlet, ...]
    forcings: dict[str, np.ndarray]  # keyword -> (nper,) SI
    steady_hold: bool
    band_runoff_rate: np.ndarray | None = None  # (nper,) m/s, `exposed_band_runoff`


# %% connections to the aquifer
def _cell_faces(grid: Grid, cell: int) -> list[tuple[int, int, int, float]]:
    """Interior faces of one cell in vertex order: (neighbour, node_a, node_b, length).

    Parameters
    ----------
    grid : Grid
        Mesh of the model. From `Given.grid`.
    cell : int
        Cell id. Set in `model.lakes.lake_connections`.

    Returns
    -------
    list[tuple[int, int, int, float]]
        One (neighbour, node_a, node_b, length) tuple per interior face, length in m.
    """
    geo = geometry(grid)
    row = geo.padded[cell]
    nodes = row[row >= 0].astype(np.int64)
    following = np.roll(nodes, -1)
    keep = nodes != following
    node_a = np.minimum(nodes, following)[keep]
    node_b = np.maximum(nodes, following)[keep]
    edges = edge_ids(grid, node_a, node_b)
    pairs = geo.edge_cells[edges]
    nbrs = np.where(pairs[:, 0] == cell, pairs[:, 1], pairs[:, 0])
    return [
        (int(nb), int(a), int(b), float(length))
        for nb, a, b, length in zip(nbrs, node_a, node_b, geo.edge_length[edges], strict=True)
        if nb >= 0
    ]


def point_to_segment_distance(point: np.ndarray, seg_a: np.ndarray, seg_b: np.ndarray) -> float:
    """Perpendicular distance from `point` to the supporting line of segment `(seg_a, seg_b)`.

    Parameters
    ----------
    point : np.ndarray
        Point (x, y). From `Grid.centres`.
    seg_a : np.ndarray
        First end (x, y) of the segment. From `Grid.vertices`.
    seg_b : np.ndarray
        Second end (x, y) of the segment. From `Grid.vertices`.

    Returns
    -------
    float
        Distance to the line of the segment.
    """
    ab = seg_b - seg_a
    length_sq = float(ab[0] ** 2 + ab[1] ** 2)
    if length_sq == 0.0:
        return float(np.hypot(point[0] - seg_a[0], point[1] - seg_a[1]))
    ap = point - seg_a
    cross = float(ab[0] * ap[1] - ab[1] * ap[0])
    return abs(cross) / float(np.sqrt(length_sq))


def _first_active_layer_below(
    idomain: np.ndarray, cell_id: int, occupied_layers: int, nlay: int
) -> int | None:
    """First active layer below the lake's occupied cap, or None.

    Parameters
    ----------
    idomain : np.ndarray
        Activity flag of each cell, (nlay, n). From `Column.idomain`.
    cell_id : int
        Cell id. Set in `model.lakes.lake_connections`.
    occupied_layers : int
        Number of top layers the lake fills. Set in `model.lakes.lake_connections`.
    nlay : int
        Number of layers. From `Column.idomain`.

    Returns
    -------
    int | None
        Index of the layer, or None.
    """
    for lay in range(occupied_layers, nlay):
        if int(idomain[lay, cell_id]) > 0:
            return lay
    return None


class LakeConnections(NamedTuple):
    """Aquifer connection rows of one lake, one array per field, in row order (SI)."""

    conn_layer: np.ndarray  # (m,) int64
    conn_cell: np.ndarray  # (m,) int64
    conn_kind: np.ndarray  # (m,) "VERTICAL" | "HORIZONTAL"
    conn_bedleak: np.ndarray  # (m,) float64, 1/s
    conn_belev: np.ndarray  # (m,) float64, m
    conn_telev: np.ndarray  # (m,) float64, m
    conn_len: np.ndarray  # (m,) float64, m
    conn_width: np.ndarray  # (m,) float64, m


def _vertical_connection(
    idomain: np.ndarray,
    cell_id: int,
    occupied_layers: int,
    *,
    dynamic_area: bool,
    lake_index: int,
) -> tuple[int, int] | None:
    """(layer, cell) of the bed row of one lake cell, or None when none exists.

    Fixed-area carve: first active layer below the occupied cap. Dynamic-area carve:
    top active layer, whose top is the carved bed.

    Parameters
    ----------
    idomain : np.ndarray
        Activity flag of each cell, (nlay, n). From `Column.idomain`.
    cell_id : int
        Cell id. Set in `model.lakes.lake_connections`.
    occupied_layers : int
        Number of top layers the lake fills. Set in `model.lakes.lake_connections`.
    dynamic_area : bool
        True when the cell stays active with its top on the bed. Set in `model.lakes.lake_records`.
    lake_index : int
        Index of the lake, used in messages. Set in `model.lakes.lake_records`.

    Returns
    -------
    tuple[int, int] | None
        Layer and cell of the bed connection, or None.

    Raises
    ------
    SolverError
        When the column of a moving shore has no active layer (E405).
    """
    nlay = int(idomain.shape[0])
    if dynamic_area:
        top_active = top_active_layer(idomain)
        if int(top_active[cell_id]) < 0:
            raise SolverError(
                f"Lake {int(lake_index)} (moving shore): column {int(cell_id)} has no active layer; "
                "keep the lake polygon inside the active domain.",
                code="E405",
            )
        return int(top_active[cell_id]), int(cell_id)
    below = _first_active_layer_below(idomain, cell_id, occupied_layers, nlay)
    return None if below is None else (int(below), int(cell_id))


def _horizontal_rows(
    grid: Grid,
    idomain: np.ndarray,
    top: np.ndarray,
    botm: np.ndarray,
    *,
    cell_id: int,
    lake_cells: set[int],
    lake_top: float,
    lake_bottom: float,
    bedleak: float,
    dynamic_area: bool,
    sealed_pairs: set[tuple[int, int]],
    thinnest_bank: float,
) -> list[tuple[int, int, str, float, float, float, float, float]]:
    """HORIZONTAL bank rows for one lake cell to active non-lake neighbours.

    Emits one row per layer and shared face whose vertical overlap exceeds
    `thinnest_bank` (m), skipping faces sealed by a cutoff wall.

    Parameters
    ----------
    grid : Grid
        Mesh of the model. From `Given.grid`.
    idomain : np.ndarray
        Activity flag of each cell, (nlay, n). From `Column.idomain`.
    top : np.ndarray
        Top altitude of the cells in m. From `Column.top`.
    botm : np.ndarray
        Bottom altitude of each layer in m, (nlay, n). From `Column.botm`.
    cell_id : int
        Lake cell. Set in `model.lakes.lake_connections`.
    lake_cells : set[int]
        Every cell of the lake. Set in `model.lakes.lake_connections`.
    lake_top : float
        Top altitude of the lake cell in m. From `Column.top`.
    lake_bottom : float
        Bottom altitude of the layers the lake fills on this cell, in m. From `Column.botm`.
    bedleak : float
        Bed leakance in 1/s. Set in `model.lakes.lake_records`.
    dynamic_area : bool
        True when the cell stays active with its top on the bed. Set in `model.lakes.lake_records`.
    sealed_pairs : set[tuple[int, int]]
        Cell pairs (smaller id first) closed by a cutoff wall. Set in
        `model.lakes.lake_connections`.
    thinnest_bank : float
        Least height in m of a shared band for the bank to exchange water. From
        `LakeTolerances.thinnest_bank`.

    Returns
    -------
    list[tuple[int, int, str, float, float, float, float, float]]
        One row (layer, cell, kind, bedleak, belev, telev, length, width) per bank connection.
    """
    nlay = int(botm.shape[0])
    vertices = np.asarray(grid.vertices, dtype=float)
    centroids = np.asarray(grid.centres, dtype=float)
    rows: list[tuple[int, int, str, float, float, float, float, float]] = []
    for lay in range(nlay):
        for neighbour, node_a, node_b, width in _cell_faces(grid, cell_id):
            if width <= 0.0 or neighbour in lake_cells or int(idomain[lay, neighbour]) <= 0:
                continue
            cell_top = float(top[neighbour]) if lay == 0 else float(botm[lay - 1, neighbour])
            if dynamic_area:
                belev = max(float(botm[lay, neighbour]), lake_top)
                telev = min(cell_top, float(top[neighbour]))
            else:
                belev = max(float(botm[lay, neighbour]), lake_bottom)
                telev = min(cell_top, lake_top)
            if telev - belev <= thinnest_bank:
                continue
            if (min(cell_id, neighbour), max(cell_id, neighbour)) in sealed_pairs:
                continue
            connlen = point_to_segment_distance(
                centroids[neighbour], vertices[node_a], vertices[node_b]
            )
            if connlen <= 0.0:
                continue
            rows.append(
                (
                    lay,
                    neighbour,
                    "HORIZONTAL",
                    float(bedleak),
                    float(belev),
                    float(telev),
                    float(connlen),
                    float(width),
                )
            )
    return rows


def lake_connections(
    grid: Grid,
    column: Column,
    *,
    lake_index: int,
    lake_id: str,
    cells: Sequence[int],
    bedleak: float,
    occupied_layers: int = 1,
    occupied_layers_by_cell: Mapping[int, int] | None = None,
    dynamic_area: bool = False,
    bank_seepage: bool = True,
    sealed_faces: Collection[tuple[int, int]] | None = None,
    tolerances: LakeTolerances = LakeTolerances(),
) -> LakeConnections:
    """All aquifer connection rows of one lake, in ascending lake-cell order.

    Per lake cell: one VERTICAL bed row, then (unless disabled on a dynamic-area bed) the
    HORIZONTAL bank rows to active non-lake neighbours.

    Parameters
    ----------
    grid : Grid
        Mesh of the model. From `Given.grid`.
    column : Column
        Column of the model, after the bed carving and the lake mask. Set in `model.model.build`.
    lake_index : int
        Index of the lake, from 0. Set in `model.lakes.lake_records`.
    lake_id : str
        Name of the lake. Set in `model.lakes.lake_records`.
    cells : Sequence[int]
        Cell ids of the lake. Set in `model.lakes.lake_records`.
    bedleak : float
        Bed leakance in 1/s, the `bed_leakance` of the lake. Set in `model.lakes.lake_records`.
    occupied_layers : int, optional
        Number of top layers the lake fills. Set in `model.lakes.lake_records`.
    occupied_layers_by_cell : Mapping[int, int] | None, optional
        Number of layers per cell id, which wins over `occupied_layers`. Set in
        `model.lakes.lake_records`.
    dynamic_area : bool, optional
        True when the cells stay active with their top on the bed. Set in
        `model.lakes.lake_records`.
    bank_seepage : bool, optional
        False drops the bank rows of a moving shore. Set in `model.lakes.lake_records`.
    sealed_faces : Collection[tuple[int, int]] | None, optional
        Cell pairs a cutoff wall closes, from `model.lake_wall.sealed_pairs`.
    tolerances : LakeTolerances, optional
        Heights under which two altitudes are the same. Set in `model.lakes.lake_records`.

    Returns
    -------
    LakeConnections
        Connection rows of the lake, one array per field.

    Raises
    ------
    ConfigError
        When the lake has no cell (E101).
    SolverError
        When the leakance is negative or no connection exists (E405).
    """
    if float(bedleak) < 0.0:
        raise SolverError(f"model.lakes bed_leakance must be >= 0, got {bedleak}.", code="E405")
    lake_cells = {int(c) for c in cells}
    if not lake_cells:
        raise ConfigError("lake_connections requires at least one lake cell.", code="E101")
    idomain = column.idomain
    top = np.asarray(column.top, dtype=float)
    botm = np.asarray(column.botm, dtype=float)
    sealed_pairs = set(sealed_faces or ())
    rows: list[tuple[int, int, str, float, float, float, float, float]] = []
    for cid in sorted(lake_cells):
        occ = (
            int(occupied_layers_by_cell.get(cid, occupied_layers))
            if occupied_layers_by_cell is not None
            else int(occupied_layers)
        )
        lake_top = float(top[cid])
        lake_bottom = float(botm[occ - 1, cid])
        vertical = _vertical_connection(
            idomain, cid, occ, dynamic_area=dynamic_area, lake_index=lake_index
        )
        if vertical is not None:
            rows.append((vertical[0], vertical[1], "VERTICAL", float(bedleak), 0.0, 0.0, 0.0, 0.0))
        if (not dynamic_area) or bank_seepage:
            rows += _horizontal_rows(
                grid,
                idomain,
                top,
                botm,
                cell_id=cid,
                lake_cells=lake_cells,
                lake_top=lake_top,
                lake_bottom=lake_bottom,
                bedleak=float(bedleak),
                dynamic_area=dynamic_area,
                sealed_pairs=sealed_pairs,
                thinnest_bank=tolerances.thinnest_bank,
            )
    if not rows:
        raise SolverError(
            "Lake has no aquifer connection: every neighbour is inactive or another lake cell; "
            "check the lake footprint and active domain.",
            code="E405",
        )
    return LakeConnections(
        conn_layer=np.asarray([r[0] for r in rows], dtype=np.int64),
        conn_cell=np.asarray([r[1] for r in rows], dtype=np.int64),
        conn_kind=np.asarray([r[2] for r in rows], dtype="<U10"),
        conn_bedleak=np.asarray([r[3] for r in rows], dtype=float),
        conn_belev=np.asarray([r[4] for r in rows], dtype=float),
        conn_telev=np.asarray([r[5] for r in rows], dtype=float),
        conn_len=np.asarray([r[6] for r in rows], dtype=float),
        conn_width=np.asarray([r[7] for r in rows], dtype=float),
    )


# %% the abacus
def _abacus_rows(lake_id: str, abacus: object) -> list[tuple[float, float, float]]:
    """One abacus as `(stage, volume, sarea)` rows.

    Parameters
    ----------
    lake_id : str
        Name of the lake, used in messages. Set in `model.lakes.lake_records`.
    abacus : object
        Mapping of the `stage`, `volume` and `sarea` columns, or (stage, volume, sarea) rows. Set in
        `model.lakes.lake_records`.

    Returns
    -------
    list[tuple[float, float, float]]
        One (stage, volume, sarea) row per level.

    Raises
    ------
    ConfigError
        When the abacus is missing or badly shaped (E101).
    """
    where = f"model.lakes.{lake_id}.abacus"
    if abacus is None:
        raise ConfigError(f"{where} is required; declare [data] lake_abacus.", code="E101")
    if isinstance(abacus, Mapping):
        stage = np.asarray(abacus["stage"], dtype=float).ravel()
        volume = np.asarray(abacus["volume"], dtype=float).ravel()
        sarea = np.asarray(abacus["sarea"], dtype=float).ravel()
        if not (stage.size == volume.size == sarea.size):
            raise ConfigError(
                f"{where} stage, volume and sarea columns must have the same length.", code="E101"
            )
        return [
            (float(s), float(v), float(a)) for s, v, a in zip(stage, volume, sarea, strict=True)
        ]
    if not isinstance(abacus, Sequence):
        raise ConfigError(
            f"{where} must be a mapping of stage/volume/sarea columns or (stage, volume, sarea) rows.",
            code="E101",
        )
    rows = []
    for entry in abacus:
        triple = tuple(float(x) for x in entry)
        if len(triple) != 3:
            raise ConfigError(f"{where} rows must be (stage, volume, sarea).", code="E101")
        rows.append((triple[0], triple[1], triple[2]))
    return rows


def lake_table(lake_id: str, abacus: object) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Sort the stage, volume and sarea of one lake and refuse a bad table.

    Stage and volume rise strictly, the area never decreases.

    Parameters
    ----------
    lake_id : str
        Name of the lake, used in messages. Set in `model.lakes.lake_records`.
    abacus : object
        Stage, volume and sarea of the lake, from `data.lakes.lake_abacus`.

    Returns
    -------
    stage : np.ndarray
        Stages in m.
    volume : np.ndarray
        Volume at each stage in m3.
    sarea : np.ndarray
        Surface area at each stage in m2.

    Raises
    ------
    ConfigError
        When the table has under 2 rows, a negative value or is not monotonic (E101).
    """
    where = f"model.lakes.{lake_id}.abacus"
    rows = _abacus_rows(lake_id, abacus)
    if len(rows) < 2:
        raise ConfigError(f"{where} needs at least two rows to bracket stage.", code="E101")
    rows.sort(key=lambda r: r[0])
    table: list[tuple[float, float, float]] = []
    prev_stage = prev_volume = prev_sarea = None
    for stage, volume, sarea in rows:
        if prev_stage is not None and stage <= prev_stage:
            raise ConfigError(
                f"{where} stage must be strictly increasing; got {stage} after {prev_stage}.",
                code="E101",
            )
        if volume < 0.0 or sarea < 0.0:
            raise ConfigError(
                f"{where} volume and sarea must be >= 0; got volume={volume}, sarea={sarea}.",
                code="E101",
            )
        if prev_volume is not None and volume <= prev_volume:
            raise ConfigError(
                f"{where} volume must strictly increase; got {volume} after {prev_volume}. "
                "Drop dead-storage rows.",
                code="E101",
            )
        if prev_sarea is not None and sarea < prev_sarea:
            raise ConfigError(
                f"{where} surface area must not decrease; got {sarea} after {prev_sarea}.",
                code="E101",
            )
        table.append((float(stage), float(volume), float(sarea)))
        prev_stage, prev_volume, prev_sarea = stage, volume, sarea
    stage, volume, sarea = np.asarray(table, dtype=float).T
    return stage, volume, sarea


# %% outlets
def _outlet_geometry(outlet: OutletOptions) -> tuple[float, float, float, float]:
    """`(invert, width, rough, slope)` of one outlet in SI.

    Parameters
    ----------
    outlet : OutletOptions
        One entry of the `outlets` of a lake. Set in `model.lakes.lake_outlets`.

    Returns
    -------
    invert : float
        Crest or bed altitude in m.
    width : float
        Width in m.
    rough : float
        Manning roughness in s/m^(1/3).
    slope : float
        Bed slope in m/m.
    """
    if isinstance(outlet, SpecifiedOutlet | GateOutlet):
        return 0.0, 0.0, 0.0, 0.0
    if isinstance(outlet, ManningOutlet):
        return (
            float(outlet.invert),
            float(outlet.width),
            float(outlet.manning),
            float(outlet.slope),
        )
    return float(outlet.crest), float(outlet.width), 0.0, 0.0


def _mover_fields(
    outlet: OutletOptions, lake_index_by_id: Mapping[str, int]
) -> tuple[str | None, int | None, str, float]:
    """Mover of one outlet as `(receiver kind, 0-based id, rule, amount)`.

    Parameters
    ----------
    outlet : OutletOptions
        One entry of the `outlets` of a lake. Set in `model.lakes.lake_outlets`.
    lake_index_by_id : Mapping[str, int]
        Index of each lake by name. Set in `model.lakes.lake_outlets`.

    Returns
    -------
    receiver : str | None
        `lake`, `reach` or None.
    id : int | None
        Index of the receiver from 0, -1 for the reach at the dam foot, or None.
    rule : str
        Rule of the transfer in capitals.
    amount : float
        Amount the rule reads.
    """
    mover = outlet.mover
    if mover is None:
        return None, None, "FACTOR", 1.0
    rule, val = mover.rule.upper(), float(mover.value)
    if mover.downstream_reach:
        return "reach", -1, rule, val
    if mover.reach is not None:
        return "reach", int(mover.reach) - 1, rule, val
    return "lake", lake_index_by_id[mover.lake], rule, val


def release_key(outlet_index: int) -> str:
    """The name of the discharge of one specified outlet among the series of its lake.

    Parameters
    ----------
    outlet_index : int
        Global outlet number. Set in `model.lakes.lake_releases` or
        `solvers.modflow6.lakes._lak_period_rows`.

    Returns
    -------
    str
        Key of the series in `Lake.forcings`.
    """
    return f"release.{outlet_index}"


def gate_key(outlet_index: int, name: str) -> str:
    """The name of one series of a gate among the series of its lake.

    Parameters
    ----------
    outlet_index : int
        Global outlet number. Set in `model.lakes.lake_releases` or
        `solvers.modflow6.lakes.lake_rules`.
    name : str
        `opening`, `target` or `minimum`.

    Returns
    -------
    str
        Key of the series in `Lake.forcings`.
    """
    return f"gate.{outlet_index}.{name}"


def _gate_of(outlet: OutletOptions) -> Gate | None:
    """The law of a gate in SI, None for another outlet.

    Parameters
    ----------
    outlet : OutletOptions
        One entry of the `outlets` of a lake. Set in `model.lakes.lake_outlets`.

    Returns
    -------
    Gate | None
        Law of the gate.
    """
    if not isinstance(outlet, GateOutlet):
        return None
    law = outlet.law
    stage, discharge = np.asarray(outlet.curve or np.zeros((0, 2)), dtype=float).T
    return Gate(
        coefficient=0.0 if law is None else float(law.coefficient),
        origin=0.0 if law is None else float(law.origin),
        exponent=1.0 if law is None else float(law.exponent),
        stage=stage,
        discharge=discharge,
        response=float(to_si(outlet.response, "days", "time")),
    )


def lake_outlets(lakes: Mapping[str, LakeOptions]) -> tuple[Outlet, ...]:
    """The outlets of the lakes, in table order then outlet order.

    A drowned weir works both ways, so the lake below takes one more outlet after its own, which
    spills back over the same crest.

    Parameters
    ----------
    lakes : Mapping[str, LakeOptions]
        Lake options by id, from `[model.lakes]`.

    Returns
    -------
    tuple[Outlet, ...]
        Every outlet with its global number.
    """
    lake_index_by_id = {lake_id: idx for idx, lake_id in enumerate(lakes)}
    drowned = [
        (lake_index_by_id[outlet.to], lake_index, outlet)
        for lake_index, options in enumerate(lakes.values())
        for outlet in options.outlets
        if isinstance(outlet, WeirOutlet) and outlet.drowned and outlet.to is not None
    ]
    out: list[Outlet] = []
    for lake_index, options in enumerate(lakes.values()):
        for outlet in options.outlets:
            invert, width, rough, slope = _outlet_geometry(outlet)
            receiver = -1 if outlet.to is None else lake_index_by_id[outlet.to]
            mover_receiver, mover_id, mover_type, mover_value = _mover_fields(
                outlet, lake_index_by_id
            )
            out.append(
                Outlet(
                    index=len(out),
                    lake=lake_index,
                    kind=outlet.type.upper(),
                    invert=invert,
                    width=width,
                    rough=rough,
                    slope=slope,
                    receiver=receiver,
                    mover_receiver=mover_receiver,
                    mover_id=mover_id,
                    mover_type=mover_type,
                    mover_value=mover_value,
                    drowned_by=receiver
                    if isinstance(outlet, WeirOutlet) and outlet.drowned
                    else None,
                    gate=_gate_of(outlet),
                )
            )
        for below, above, outlet in drowned:
            if below == lake_index:
                invert, width, rough, slope = _outlet_geometry(outlet)
                out.append(
                    Outlet(
                        index=len(out),
                        lake=below,
                        kind="BACKFLOW",
                        invert=invert,
                        width=width,
                        rough=rough,
                        slope=slope,
                        receiver=above,
                        drowned_by=above,
                    )
                )
    _refuse_reciprocal_weirs(
        out, list(lakes), [lake.tolerances.same_crest for lake in lakes.values()]
    )
    _warn_of_lakes_in_a_loop(out, list(lakes))
    return tuple(out)


def lake_releases(
    options: LakeOptions,
    lake_id: str,
    outlets: Sequence[Outlet],
    time: TimeAxis,
    folder: Path,
    *,
    coverage_policy: str = "refuse",
) -> dict[str, np.ndarray]:
    """The series of the specified outlets and of the gates of one lake, (nper,) in SI.

    They are named by `release_key` and `gate_key`. `outlets` are the resolved outlets of this
    lake, in the order of its `outlets` tables, then the ones that spill back over a drowned weir.

    Parameters
    ----------
    options : LakeOptions
        Options of the lake. Set in `model.lakes.lake_records`.
    lake_id : str
        Name of the lake. Set in `model.lakes.lake_records`.
    outlets : Sequence[Outlet]
        Resolved outlets of this lake. Set in `model.lakes.lake_records`.
    time : TimeAxis
        Stress periods of the run. From `Given.time`.
    folder : Path
        Folder where the relative paths of the options start. From `Given.folder`.
    coverage_policy : str, optional
        `refuse`, `warn` or `ignore` for a period a series does not cover. From `Given.policy`.

    Returns
    -------
    dict[str, np.ndarray]
        Discharge of each specified outlet in m3/s, opening, target in m and minimum in m3/s of
        each gate, (nper,).

    Raises
    ------
    ConfigError
        When an opening is not a share, a minimum is negative, or a gate meets a steady period in
        which its lake is not held (E101).
    """
    named: list[tuple[str, Series, str, str]] = []
    where = f"model.lakes.{lake_id}.outlets"
    for declared, outlet in zip(options.outlets, outlets[: len(options.outlets)], strict=True):
        if isinstance(declared, SpecifiedOutlet):
            named.append((release_key(outlet.index), declared.rate, "discharge", "rate"))
        elif isinstance(declared, GateOutlet):
            if np.any(time.steady) and not options.steady_stage_hold:
                raise ConfigError(
                    f"{where}: a gate opens after the stage of the step before, which a steady "
                    "period does not have, set steady_stage_hold = true",
                    code="E101",
                )
            for name, kind in GATE_SERIES.items():
                if (series := getattr(declared, name)) is not None:
                    named.append((gate_key(outlet.index, name), series, kind, name))
    values = {
        key: period_values(
            series,
            time,
            kind,
            folder,
            coverage_policy=coverage_policy,
            label=f"{where}.{name}",
        )
        for key, series, kind, name in named
    }
    for key, series in values.items():
        if key.endswith(".opening") and (series.min() < 0.0 or series.max() > 1.0):
            raise ConfigError(
                f"{where}.opening goes from {series.min():g} to {series.max():g}, write a share "
                "between 0 and 1",
                code="E101",
            )
        if key.endswith(".minimum") and series.min() < 0.0:
            raise ConfigError(
                f"{where}.minimum goes down to {series.min():g} m3/s, a gate lets no water in: "
                "write 0 or more",
                code="E101",
            )
    return values


# %% warnings and refusals
def _refuse_reciprocal_weirs(
    outlets: Sequence[Outlet], lake_ids: Sequence[str], same_crest: Sequence[float]
) -> None:
    """Refuse two weir outlets that spill into each other over the same crest.

    `same_crest` is the height (m) of each lake under which two crests are one.

    Parameters
    ----------
    outlets : Sequence[Outlet]
        Every outlet of the model. Set in `model.lakes.lake_outlets`.
    lake_ids : Sequence[str]
        Name of each lake, by index. From `Given.options`.
    same_crest : Sequence[float]
        Height in m of each lake under which two crests are one. Set in `model.lakes.lake_outlets`.

    Raises
    ------
    ConfigError
        When two weirs spill into each other over the same crest (E101).
    """

    def name(index: int) -> str:
        """Return the name of a lake from its index.

        Parameters
        ----------
        index : int
            Index of the lake. Set in `model.lakes._refuse_reciprocal_weirs`.

        Returns
        -------
        str
            Name of the lake, or `lake<index>` out of range.
        """
        return lake_ids[index] if 0 <= index < len(lake_ids) else f"lake{index}"

    weirs = [o for o in outlets if o.kind == "WEIR" and o.receiver >= 0]
    for position, first in enumerate(weirs):
        for second in weirs[position + 1 :]:
            if (
                first.lake == second.receiver
                and first.receiver == second.lake
                and abs(first.invert - second.invert)
                <= max(same_crest[first.lake], same_crest[second.lake])
            ):
                raise ConfigError(
                    f"Reciprocal weir outlets at the same crest: outlet {first.index} of "
                    f"'{name(first.lake)}' spills into '{name(first.receiver)}' and outlet "
                    f"{second.index} of '{name(second.lake)}' spills back at {first.invert:.3f} m; "
                    "keep one outlet or give them different crests.",
                    code="E101",
                )


def _warn_of_lakes_in_a_loop(outlets: Sequence[Outlet], lake_ids: Sequence[str]) -> None:
    """Warn when the outlets of some lakes send the water back to where it comes from.

    An outlet with a specified discharge and a drowned weir are transfers the user chose, and are
    left out.

    Parameters
    ----------
    outlets : Sequence[Outlet]
        Every outlet of the model. Set in `model.lakes.lake_outlets`.
    lake_ids : Sequence[str]
        Name of each lake, by index. Set in `model.lakes.lake_outlets`.
    """
    below: dict[int, set[int]] = {}
    for outlet in outlets:
        receiver = outlet.mover_id if outlet.mover_receiver == "lake" else outlet.receiver
        chosen = outlet.kind == "SPECIFIED" or outlet.drowned_by is not None
        if not chosen and receiver >= 0:
            below.setdefault(outlet.lake, set()).add(receiver)
    looped = []
    for lake in below:
        seen, ahead = set(), set(below[lake])
        while ahead:
            here = ahead.pop()
            seen.add(here)
            ahead |= below.get(here, set()) - seen
        if lake in seen:
            looped.append(lake_ids[lake])
    if looped:
        warn(
            f"[model.lakes] the outlets of {', '.join(looped)} send the water round in a loop. The "
            "balance closes, but their outflow and their stage hold water that only turns: send "
            "one of them to the stream or out of the model"
        )


def _warn_of_an_abacus_off_the_mesh(
    lake_id: str,
    conn: LakeConnections,
    column: Column,
    stage: np.ndarray,
    volume: np.ndarray,
    limit: float,
) -> None:
    """Warn when the lowest point of the lake on the mesh is far from the bottom of its abacus.

    The solver never lowers the stage under the lowest connection of the lake.

    Parameters
    ----------
    lake_id : str
        Name of the lake. Set in `model.lakes.lake_records`.
    conn : LakeConnections
        Connections of the lake, from `model.lakes.lake_connections`.
    column : Column
        Column of the model, after the bed carving. Set in `model.model.build`.
    stage : np.ndarray
        Stages of the abacus in m, from `model.lakes.lake_table`.
    volume : np.ndarray
        Volume at each stage in m3, from `model.lakes.lake_table`.
    limit : float
        Share above which the difference is said, `dead_volume` of the tolerances.
    """
    layer, cell = conn.conn_layer, conn.conn_cell
    if not layer.size:
        return
    top = np.where(layer == 0, column.top[cell], column.botm[np.maximum(layer - 1, 0), cell])
    band = np.where(conn.conn_belev == conn.conn_telev, column.botm[layer, cell], conn.conn_belev)
    floor = float(np.where(conn.conn_kind == "VERTICAL", top, band).min())
    dead = (np.interp(floor, stage, volume) - volume[0]) / (volume[-1] - volume[0])
    where = f"[model.lakes.{lake_id}] the lake goes down to {floor:.2f} m on the mesh"
    if dead > limit:
        warn(
            f"{where} and to {stage[0]:.2f} m in its abacus: {100 * dead:.0f} % of its volume is "
            "under the mesh and never leaves. Carve the bathymetry with bed = true, or raise "
            "occupied_layers"
        )
    elif stage[0] - floor > limit * (stage[-1] - stage[0]):
        warn(
            f"{where}, under the bottom of its abacus, {stage[0]:.2f} m: the volume there is "
            "extrapolated. Add the lower stages to [data.lake_abacus], or lower occupied_layers"
        )


# %% forcings
def lake_forcings(
    options: LakeOptions,
    lake_id: str,
    time: TimeAxis,
    folder: Path,
    *,
    series_values: Mapping[str, Sequence[float]] | None = None,
    coverage_policy: str = "refuse",
) -> dict[str, np.ndarray]:
    """Per-period SI values `(nper,)` of each declared or loaded lake forcing.

    A declared rain, evaporation or runoff replaces the catchment climate of `series_values`.
    An inflow or withdrawal both declared and loaded is refused: it would be counted once,
    from a source the user cannot see. Negative values are refused. Inflow and withdrawal
    are managed transfers, zero on the steady spin-up periods.

    Parameters
    ----------
    options : LakeOptions
        Options of the lake. Set in `model.lakes.lake_records`.
    lake_id : str
        Name of the lake. Set in `model.lakes.lake_records`.
    time : TimeAxis
        Stress periods of the run. From `Given.time`.
    folder : Path
        Folder where the relative paths of the options start. From `Given.folder`.
    series_values : Mapping[str, Sequence[float]] | None, optional
        Values per period of this lake by forcing name, from the records and the climate. Set in
        `model.lakes.lake_records`.
    coverage_policy : str, optional
        `refuse`, `warn` or `ignore` for a period a series does not cover. From `Given.policy`.

    Returns
    -------
    dict[str, np.ndarray]
        Values per period of each forcing, rates in m/s and discharges in m3/s, (nper,).

    Raises
    ------
    ConfigError
        When an inflow or withdrawal is both declared and loaded (E101).
    SolverError
        When a forcing has a negative value (E405).
    """
    out: dict[str, np.ndarray] = {}
    for keyword, kind in FORCING_KINDS.items():
        forcing = getattr(options, keyword)
        label = f"model.lakes.{lake_id}.{keyword}"
        loaded = series_values is not None and keyword in series_values
        if forcing is not None and loaded and keyword in MANAGED_FORCINGS:
            raise ConfigError(
                f"{label} and [data] lake_{keyword} say the same thing, keep one", code="E101"
            )
        if forcing is not None:
            values = period_values(
                forcing, time, kind, folder, coverage_policy=coverage_policy, label=label
            )
        elif loaded:
            values = np.asarray(series_values[keyword], dtype=float)
        else:
            continue
        negative = np.flatnonzero(values < 0.0)
        if negative.size:
            raise SolverError(
                f"{label} is {values[negative[0]]:g} in period {negative[0] + 1}; write {keyword} "
                "as a rate of 0 or more",
                code="E405",
            )
        if keyword in MANAGED_FORCINGS:
            steady = np.asarray(time.steady, dtype=bool)
            mask = np.zeros(values.size, dtype=bool)
            n = min(mask.size, steady.size)
            mask[:n] = steady[:n]
            values = np.where(mask, 0.0, values)
        out[keyword] = np.asarray(values, dtype=float)
    return out


def lake_runoff_areas(
    lake_ids: Sequence[str],
    land_area: float,
    pointer: Raster | None,
    polygons: Mapping[str, object],
    watershed: object | None,
) -> dict[str, float]:
    """The area in m2 whose overland runoff each lake takes when no stream routes it.

    `land_area` is the basin without its lakes. A lone lake takes it whole. Several lakes
    each take the ground whose D8 path meets them first, scaled down when these areas exceed
    `land_area`, so the runoff is never counted twice. Without a D8 pointer or a polygon per
    lake, `land_area` is split evenly.

    Parameters
    ----------
    lake_ids : Sequence[str]
        Names of the lakes. From `ModelOptions.lakes`.
    land_area : float
        Area of the basin without its lakes in m2. Set in `model.model.build`.
    pointer : Raster | None
        D8 pointer of the routed grid, from `Site.pointer`.
    polygons : Mapping[str, object]
        Footprint of each lake by id. From `LakeMeshLines.polygons`.
    watershed : object | None
        Catchment polygon. Set in `model.model.lake_climate_of`.

    Returns
    -------
    dict[str, float]
        Area that sends runoff to each lake in m2.
    """
    if len(lake_ids) == 1:
        return {lake_ids[0]: land_area}
    if pointer is None or any(lake_id not in polygons for lake_id in lake_ids):
        warn(
            "no D8 pointer or polygon to give each lake its drainage area: the basin runoff "
            f"is split evenly between {len(lake_ids)} lakes",
        )
        return dict.fromkeys(lake_ids, land_area / len(lake_ids))
    areas = lake_catchments(pointer, {i: polygons[i] for i in lake_ids}, [watershed])
    total = sum(areas.values())
    scale = land_area / total if total > land_area else 1.0
    return {lake_id: area * scale for lake_id, area in areas.items()}


def catchment_lake_series(
    lake_ids: Sequence[str],
    rainfall: np.ndarray | None,
    evaporation: np.ndarray | None,
    runoff_rate: np.ndarray | None,
    runoff_areas: Mapping[str, float],
) -> dict[str, dict[str, np.ndarray]]:
    """The forcings the climate of the catchment gives each lake, `(nper,)` in SI.

    Rain and potential evaporation are rates in m/s on the lake surface. Runoff is
    `runoff_rate` (m/s) times the area of the lake in `runoff_areas` (m2), in m3/s; a lake
    with no area there gets no direct runoff.

    Parameters
    ----------
    lake_ids : Sequence[str]
        Names of the lakes. From `ModelOptions.lakes`.
    rainfall : np.ndarray | None
        Rain on the catchment in m/s, (nper,), from `model.climate.catchment_rate`.
    evaporation : np.ndarray | None
        Potential evaporation in m/s, (nper,), from `model.climate.catchment_rate`.
    runoff_rate : np.ndarray | None
        Overland runoff of the catchment in m/s, (nper,). From `Climate.runoff_rate`.
    runoff_areas : Mapping[str, float]
        Runoff area of each lake in m2, from `model.lakes.lake_runoff_areas`.

    Returns
    -------
    dict[str, dict[str, np.ndarray]]
        Series of each lake by name, rain and evaporation in m/s, runoff in m3/s.
    """
    out: dict[str, dict[str, np.ndarray]] = {}
    for lake_id in lake_ids:
        series = {"rainfall": rainfall, "evaporation": evaporation}
        if runoff_rate is not None and lake_id in runoff_areas:
            series["runoff"] = runoff_rate * runoff_areas[lake_id]
        out[lake_id] = {k: v for k, v in series.items() if v is not None}
    return out


# %% the foot of the dam
def _downstream_spillway_ref(
    options: LakeOptions, outlet_xy: tuple[float, float] | None
) -> tuple[float, float] | None:
    """Dam-foot reference point of a lake with an auto spillway, else None.

    Parameters
    ----------
    options : LakeOptions
        Options of the lake. Set in `model.lakes.spillway_seeds`.
    outlet_xy : tuple[float, float] | None
        Catchment outlet (x, y) in m, from `Site.outlet`.

    Returns
    -------
    tuple[float, float] | None
        Point of `discharge_at`, else the outlet, or None without a `downstream_reach` mover.
    """
    for outlet in options.outlets:
        mover = outlet.mover
        if mover is not None and mover.downstream_reach:
            if mover.discharge_at is not None:
                return (float(mover.discharge_at[0]), float(mover.discharge_at[1]))
            return outlet_xy
    return None


def spillway_seeds(
    grid: Grid,
    column: Column,
    cells_by_lake: Mapping[str, Sequence[int]],
    lakes: Mapping[str, LakeOptions],
    wall_lines: Mapping[str, LineString] | None = None,
    outlet_xy: tuple[float, float] | None = None,
) -> dict[str, int]:
    """Find the dam-foot seed cell of each lake with `downstream_reach = true`.

    The seed is the lowest-top active non-lake neighbour of the lake cell nearest the discharge
    point, downstream of any wall.

    Parameters
    ----------
    grid : Grid
        Mesh of the model. From `Prepared.grid` or set in `pipeline.trial._of_trial`.
    column : Column
        Column of the model. Set in `model.model.build`.
    cells_by_lake : Mapping[str, Sequence[int]]
        Cells of each lake by id, from `model.lake_cells.lake_cells_of_lakes`.
    lakes : Mapping[str, LakeOptions]
        Lake options by id, from `[model.lakes]`.
    wall_lines : Mapping[str, LineString] | None, optional
        Snapped wall of each lake by id. From `model.model.dig_the_lakes`.
    outlet_xy : tuple[float, float] | None, optional
        Catchment outlet (x, y) in m, from `Site.outlet`.

    Returns
    -------
    dict[str, int]
        Seed cell of each lake, by id.

    Raises
    ------
    ConfigError
        When no active cell lies downstream of the wall on the shore (E101).
    """
    from hydromodpy.model.lake_cells import downstream_of_wall

    seeds: dict[str, int] = {}
    centroids = np.asarray(grid.centres, dtype=float)
    top = np.asarray(column.top, dtype=float).reshape(-1)
    active0 = top_active_layer(column.idomain) >= 0
    all_lake_cells = {int(c) for cells in cells_by_lake.values() for c in cells}
    for lake_id, options in lakes.items():
        ref = _downstream_spillway_ref(options, outlet_xy)
        if ref is None:
            continue
        ox, oy = ref
        cells = [int(c) for c in cells_by_lake.get(lake_id, [])]
        wall = (wall_lines or {}).get(lake_id)
        below = None
        if wall is not None and not wall.is_empty:
            laid = options.cutoff_wall
            laying = WallLaying() if laid is None else laid.laying
            below = downstream_of_wall(wall, centroids, laying)

        def foot_cells(cell: int, below=below) -> list[int]:
            """List the active non-lake neighbours of a cell, downstream of the wall.

            Parameters
            ----------
            cell : int
                Lake cell. Set in `model.lakes.spillway_seeds`.
            below : np.ndarray | None, optional
                Mask of the cells downstream of the wall, None without wall.

            Returns
            -------
            list[int]
                Ids of the neighbour cells.
            """
            return [
                int(nb)
                for nb in neighbours(grid, cell)
                if int(nb) not in all_lake_cells
                and bool(active0[nb])
                and (below is None or bool(below[nb]))
            ]

        shore = [c for c in cells if foot_cells(c)]
        if not shore:
            if below is not None and cells:
                raise ConfigError(
                    f"model.lakes.{lake_id} spillway downstream_reach found no active cell "
                    "downstream of the wall on the lake shore; check the wall trace and its "
                    "orientation (lake on its left).",
                    code="E101",
                )
            continue
        dam = min(shore, key=lambda c: float(np.hypot(centroids[c][0] - ox, centroids[c][1] - oy)))
        seeds[lake_id] = int(min(foot_cells(dam), key=lambda c: float(top[c])))
    return seeds


# %% every lake of the Model
def _refuse_chd_connections(
    lake_id: str,
    conn_layer: np.ndarray,
    conn_cell: np.ndarray,
    chd_cells: Collection[tuple[int, int]],
) -> None:
    """Refuse a lake connected to a constant-head cell.

    Parameters
    ----------
    lake_id : str
        Name of the lake. Set in `model.lakes.lake_records`.
    conn_layer : np.ndarray
        Layer of each connection. From `LakeConnections.conn_layer`.
    conn_cell : np.ndarray
        Cell of each connection. From `LakeConnections.conn_cell`.
    chd_cells : Collection[tuple[int, int]]
        (layer, cell) pairs with a fixed head. From `model.model.held_cells`.

    Raises
    ------
    SolverError
        When a connection falls on a fixed head cell (E405).
    """
    hit = sorted(
        {(int(lay), int(c)) for lay, c in zip(conn_layer, conn_cell, strict=True)} & set(chd_cells)
    )
    if hit:
        raise SolverError(
            f"model.lakes.{lake_id} connects to {len(hit)} constant-head cell(s) (first {hit[0]}); "
            "move the boundary or the lake polygon.",
            code="E405",
        )


def lake_records(
    lakes: Mapping[str, LakeOptions],
    grid: Grid,
    column: Column,
    cells_by_lake: Mapping[str, Sequence[int]],
    abacus: Mapping[str, Mapping[str, list[float]]],
    *,
    time: TimeAxis,
    folder: Path,
    beds: Mapping[str, LakeBed] | None = None,
    sealed_faces: Mapping[str, Collection[tuple[int, int]]] | None = None,
    series_values: Mapping[str, Mapping[str, Sequence[float]]] | None = None,
    coverage_policy: str = "refuse",
    chd_cells: Collection[tuple[int, int]] | None = None,
    runoff_rate: np.ndarray | None = None,
) -> tuple[Lake, ...]:
    """Every declared lake as a frozen `Lake`, in table order.

    Parameters
    ----------
    lakes : Mapping[str, LakeOptions]
        Lake options by id, from `[model.lakes]`.
    grid : Grid
        Mesh of the model. From `Given.grid`.
    column : Column
        Column of the model, after the bed carving and the lake mask. Set in `model.model.build`.
    cells_by_lake : Mapping[str, Sequence[int]]
        Cells of each lake by id, from `model.lake_cells.lake_cells_of_lakes`.
    abacus : Mapping[str, Mapping[str, list[float]]]
        Columns of `[data] lake_abacus` by lake id, from `data.lakes.lake_abacus`.
    time : TimeAxis
        Stress periods of the run. From `Given.time`.
    folder : Path
        Folder where the relative paths of the options start. From `Given.folder`.
    beds : Mapping[str, LakeBed] | None, optional
        Carved bed of each lake by id, from `model.lake_bed.carve_lake_bed`.
    sealed_faces : Mapping[str, Collection[tuple[int, int]]] | None, optional
        Cell pairs each wall closes, by lake id, from `model.lake_wall.sealed_pairs`.
    series_values : Mapping[str, Mapping[str, Sequence[float]]] | None, optional
        Values per period of each lake in SI, from the records and the climate. From
        `model.model.water_of_the_lakes`.
    coverage_policy : str, optional
        `refuse`, `warn` or `ignore` for a period a series does not cover. From `Given.policy`.
    chd_cells : Collection[tuple[int, int]] | None, optional
        (layer, cell) pairs with a fixed head. From `model.model.held_cells`.
    runoff_rate : np.ndarray | None, optional
        Overland runoff of the catchment per period in m/s, read with `bed.exposed_band_runoff`.
        From `Climate.runoff_rate`.

    Returns
    -------
    tuple[Lake, ...]
        One `Lake` per declared lake, in table order.

    Raises
    ------
    ConfigError
        When a lake has no cell or lacks the runoff it asks for (E101).
    """
    all_outlets = lake_outlets(lakes)
    records: list[Lake] = []
    for lake_index, (lake_id, options) in enumerate(lakes.items()):
        cells = sorted(int(c) for c in cells_by_lake.get(lake_id, ()))
        if not cells:
            raise ConfigError(
                f"model.lakes.{lake_id} resolved to no grid cell; check the lake polygon extent.",
                code="E101",
            )
        bed = (beds or {}).get(lake_id)
        bed_cfg = options.bed
        conn = lake_connections(
            grid,
            column,
            lake_index=lake_index,
            lake_id=lake_id,
            cells=cells,
            bedleak=float(options.bed_leakance),
            occupied_layers=options.occupied_layers,
            occupied_layers_by_cell=None if bed is None else bed.occupied_by_cell,
            dynamic_area=bool(bed_cfg is not None and bed_cfg.dynamic_area),
            bank_seepage=bool(bed_cfg is None or bed_cfg.bank_seepage),
            sealed_faces=(sealed_faces or {}).get(lake_id),
            tolerances=options.tolerances,
        )
        if chd_cells:
            _refuse_chd_connections(lake_id, conn.conn_layer, conn.conn_cell, chd_cells)
        stage, volume, sarea = lake_table(lake_id, abacus.get(lake_id))
        _warn_of_an_abacus_off_the_mesh(
            lake_id, conn, column, stage, volume, options.tolerances.dead_volume
        )
        start_stage = float(options.initial_stage)
        free_start = bool(time.steady[0]) and not np.all(time.steady)
        if free_start and "steady_stage_hold" not in options.model_fields_set:
            warn(
                f"[model.lakes.{lake_id}] the first period is steady and computes its own stage, so "
                "the transient does not start from initial_stage. Write steady_stage_hold = true "
                "to hold it, or false to keep the computed one"
            )
        band = bool(bed is not None and bed.moving_shore and bed_cfg.exposed_band_runoff)
        if band and runoff_rate is None:
            raise ConfigError(
                f"model.lakes.{lake_id} sets bed.exposed_band_runoff but the run has no catchment "
                "runoff; declare [data] runoff or set it to false.",
                code="E101",
            )
        outlets = tuple(o for o in all_outlets if o.lake == lake_index)
        forcings = lake_forcings(
            options,
            lake_id,
            time,
            folder,
            series_values=(series_values or {}).get(lake_id),
            coverage_policy=coverage_policy,
        ) | lake_releases(options, lake_id, outlets, time, folder, coverage_policy=coverage_policy)
        for key, series in forcings.items():
            if key.startswith("gate.") and key.endswith(".target") and series.max() > stage[-1]:
                raise ConfigError(
                    f"model.lakes.{lake_id}.outlets.target goes up to {series.max():g} m, over the "
                    f"last stage of the table of the lake, {stage[-1]:g} m: lower it, or give a "
                    "table that goes higher",
                    code="E101",
                )
        records.append(
            Lake(
                id=lake_id,
                cells=np.asarray(cells, dtype=np.int64),
                conn_layer=conn.conn_layer,
                conn_cell=conn.conn_cell,
                conn_kind=conn.conn_kind,
                conn_bedleak=conn.conn_bedleak,
                conn_belev=conn.conn_belev,
                conn_telev=conn.conn_telev,
                conn_len=conn.conn_len,
                conn_width=conn.conn_width,
                table_stage=stage,
                table_volume=volume,
                table_sarea=sarea,
                start_stage=start_stage,
                surfdep=None
                if options.surface_depression is None
                else float(options.surface_depression),
                outlets=outlets,
                forcings=forcings,
                steady_hold=bool(options.steady_stage_hold),
                band_runoff_rate=runoff_rate if band else None,
            )
        )
    return tuple(records)


# %% registry
TRAITS = {
    "lake": ("model.lakes", bool),
    "cutoff_wall": (
        "model.lakes",
        lambda lakes: any(o.cutoff_wall is not None for o in lakes.values()),
    ),
}
