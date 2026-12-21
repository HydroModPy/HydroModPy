"""Mesh engines: each one turns a site into a Grid. `ENGINES[name](options, site)`."""

from . import catchment, regular
from .options import MeshOptions

ENGINES = regular.ENGINES | catchment.ENGINES

__all__ = ["ENGINES", "MeshOptions"]
