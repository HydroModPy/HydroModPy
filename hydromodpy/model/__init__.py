"""The frozen SI `Model` every solver reads, its option sections, traits, and cross-rules.

`TRAITS` and `RULES` gather the registries defined at the end of each concept module.
"""

from . import (
    barriers,
    boundaries,
    data_reads,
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
from .column import COLUMNS, Column
from .model import Model, build, changed
from .options import ModelOptions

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
    boundaries.RULES
    | streams.RULES
    | soil.RULES
    | recharge.RULES
    | properties.RULES
    | wells.RULES
    | data_reads.RULES
)

__all__ = [
    "BOUNDARIES",
    "COLUMNS",
    "ESTIMATORS",
    "INITIALS",
    "RULES",
    "TRAITS",
    "Column",
    "Model",
    "ModelOptions",
    "build",
    "changed",
]
