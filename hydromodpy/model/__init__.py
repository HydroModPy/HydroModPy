"""The Model every solver reads, and the options of its sections."""

from . import boundaries, initial
from .boundaries import DrainRule
from .column import COLUMNS, Column, DomainOptions
from .model import FlowOptions, Model, build, changed

BOUNDARIES = boundaries.BOUNDARIES
INITIALS = initial.INITIALS

__all__ = [
    "BOUNDARIES",
    "COLUMNS",
    "INITIALS",
    "Column",
    "DomainOptions",
    "DrainRule",
    "FlowOptions",
    "Model",
    "build",
    "changed",
]
