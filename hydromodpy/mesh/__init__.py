"""Mesh engines: each one turns a mesh plan into a Grid. `ENGINES[name](options, plan)`."""

from . import catchment, regular, triangle, voronoi
from .options import MeshOptions

ENGINES = regular.ENGINES | triangle.ENGINES | voronoi.ENGINES | catchment.ENGINES

__all__ = ["ENGINES", "MeshOptions"]
