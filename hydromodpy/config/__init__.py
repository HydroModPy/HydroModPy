"""Load a project file and validate it against the options classes."""

from . import check
from .load import from_dict, load

__all__ = ["RULES", "from_dict", "load"]

RULES = check.RULES
"""The rules on [run], by name."""
