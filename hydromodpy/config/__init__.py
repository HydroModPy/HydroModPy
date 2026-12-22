"""Load a project file and validate it against the options classes."""

from . import check
from .load import load

__all__ = ["RULES", "load"]

RULES = check.RULES
"""The rules on [run], by name."""
