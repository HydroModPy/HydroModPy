"""The Model: what every solver reads, built once from the [flow] and [domain] sections.

The Model is a frozen dataclass in SI units. Its arrays are set read-only, so a hypothesis
is a new Model, `dataclasses.replace(model, K=K2)`, and the first one stays as it was.
The column (top, bottoms, activity) follows the rule the solver names.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields, is_dataclass
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from hydromodpy.grid import Grid
from hydromodpy.model.boundaries import BoundaryOptions, DrainRule, build_boundaries
from hydromodpy.model.column import Column, DomainOptions
from hydromodpy.model.initial import HeadRule, InitialOptions, SteadyStart, initial_of
from hydromodpy.model.properties import ParamOptions, properties
from hydromodpy.model.recharge import Native, RechargeOptions, native_rates, period_rates
from hydromodpy.terrain.dem import Site
from hydromodpy.time import TimeAxis


class SinksSources(BaseModel):
    """[flow.sinks_sources] recharge, and the families later lots fill."""

    model_config = ConfigDict(extra="forbid")
    recharge: RechargeOptions = Field(default_factory=lambda: RechargeOptions(enabled=False))
    wells: dict = Field(default_factory=dict)
    lakes: dict = Field(default_factory=dict)
    sfr: dict = Field(default_factory=dict)
    flow_barriers: dict = Field(default_factory=dict)


class FlowOptions(BaseModel):
    """[flow] the groundwater flow model."""

    model_config = ConfigDict(extra="forbid")
    flow_regime: Literal["steady", "transient"] = "steady"
    first_period_steady: bool = Field(
        True, description="Solve the first period of a transient run as steady."
    )
    param_list: list[str] = Field(default_factory=list)
    param: dict[str, ParamOptions] = Field(default_factory=dict)
    bc: dict[str, BoundaryOptions] = Field(default_factory=dict)
    ic: dict[str, InitialOptions] = Field(default_factory=dict)
    sinks_sources: SinksSources = Field(default_factory=SinksSources)


@dataclass(frozen=True)
class Model:
    """What every solver reads, in SI units. Arrays are read-only."""

    grid: Grid
    column: Column
    K: np.ndarray  # (nlay, n) m/s
    Sy: np.ndarray  # (nlay, n) -
    Ss: np.ndarray  # (nlay, n) 1/m
    time: TimeAxis
    recharge: np.ndarray  # (nper, n) m/s
    recharge_native: Native | None = None
    etp: np.ndarray | None = None
    initial: HeadRule | SteadyStart = HeadRule("top")
    boundaries: tuple = ()
    barriers: tuple = ()
    wells: tuple = ()
    lakes: tuple = ()
    rivers: object | None = None
    thickness: float | None = None  # the declared thickness of the aquifer, m
    params: dict = field(default_factory=dict)  # declared properties: name -> (SI value, unit)


def frozen(obj):
    """Set every numpy array of a dataclass tree read-only, and return the object."""
    if isinstance(obj, np.ndarray):
        obj.setflags(write=False)
    elif is_dataclass(obj) and not isinstance(obj, type):
        for f in fields(obj):
            frozen(getattr(obj, f.name))
    elif isinstance(obj, (tuple, list)):
        for item in obj:
            frozen(item)
    return obj


def build(
    flow: FlowOptions,
    domain: DomainOptions,
    time: TimeAxis,
    grid: Grid,
    site: Site,
    column_rule,
    recharge_record=None,
    drain_rule: DrainRule = DrainRule(),
) -> Model:
    """The Model of the sections, on the grid, with the column rule of the solver."""
    column = column_rule(grid, site, domain)
    nlay, n = column.botm.shape
    props = properties(flow.param, nlay, n)
    rch = flow.sinks_sources.recharge
    native = (
        native_rates(recharge_record, time, rch.factor)
        if recharge_record is not None and rch.enabled
        else None
    )
    declared = {
        name: (float(props[name][0, 0]), p.field.unit)
        for name, p in flow.param.items()
        if name in props
    }
    model = Model(
        grid=grid,
        column=column,
        K=props["K"],
        Sy=props["Sy"],
        Ss=props["Ss"],
        time=time,
        recharge=period_rates(rch, time, n, recharge_record),
        recharge_native=native,
        initial=initial_of(flow.ic),
        boundaries=build_boundaries(flow.bc, grid, column.ground, props["K"][0], drain_rule),
        thickness=getattr(domain.depth_model, "thickness", None),
        params=declared,
    )
    return frozen(model)


def changed(before: Model, after: Model) -> set[str]:
    """Names of the fields that differ between two models (arrays by value)."""
    out = set()
    for f in fields(Model):
        a, b = getattr(before, f.name), getattr(after, f.name)
        if a is b:
            continue
        if isinstance(a, np.ndarray) and isinstance(b, np.ndarray):
            if a.shape != b.shape or not np.array_equal(a, b, equal_nan=True):
                out.add(f.name)
        elif a != b:
            out.add(f.name)
    return out
