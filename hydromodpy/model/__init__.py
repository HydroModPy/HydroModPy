"""The Model every solver reads, and the options of its sections.

`TRAITS` and `RULES` gather the dicts written at the end of each concept file: a trait
names what a project asks of its solver, a rule refuses sections that do not hold
together. The order of the union is the order a refusal is looked for.
"""

from . import (
    barriers,
    boundaries,
    column,
    estimates,
    initial,
    lakes,
    layers,
    properties,
    recharge,
    soil,
    streams,
    wells,
)
from .boundaries import DrainRule
from .column import COLUMNS, Column, DomainOptions
from .model import FlowOptions, Model, build, changed

BOUNDARIES = boundaries.BOUNDARIES
INITIALS = initial.INITIALS
ESTIMATORS = estimates.ESTIMATORS
TRAITS = (
    boundaries.TRAITS
    | lakes.TRAITS
    | streams.TRAITS
    | initial.TRAITS
    | recharge.TRAITS
    | wells.TRAITS
    | barriers.TRAITS
    | soil.TRAITS
    | properties.TRAITS
    | layers.TRAITS
)
RULES = (
    streams.RULES
    | column.RULES
    | layers.RULES
    | initial.RULES
    | soil.RULES
    | recharge.RULES
    | properties.RULES
    | wells.RULES
)

__all__ = [
    "BOUNDARIES",
    "COLUMNS",
    "ESTIMATORS",
    "INITIALS",
    "RULES",
    "TRAITS",
    "Column",
    "DomainOptions",
    "DrainRule",
    "FlowOptions",
    "Model",
    "build",
    "changed",
]
