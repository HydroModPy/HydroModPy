"""Terrain: the DEM of a site, its conditioning, D8 routing and delineation, on two engines."""

from . import numpy_d8, whitebox
from . import vectors as vectors

TERRAIN_ENGINES = whitebox.TERRAIN_ENGINES | numpy_d8.TERRAIN_ENGINES
