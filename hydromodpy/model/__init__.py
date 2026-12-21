"""The frozen SI `Model` every solver reads, its option sections, traits, and cross-rules.

`TRAITS` and `RULES` gather the registries defined at the end of each concept module.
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
