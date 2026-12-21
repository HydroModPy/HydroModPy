"""The catchment engine: the whole catchment as one cell, for lumped solvers."""

from __future__ import annotations

import numpy as np

from hydromodpy.grid import Grid
from hydromodpy.mesh.options import MeshOptions
from hydromodpy.mesh.plan import MeshPlan


def catchment(options: MeshOptions, plan: MeshPlan) -> Grid:
    """One polygon cell on the catchment of the plan, counter-clockwise, its centre inside it."""
    import shapely
    from shapely.geometry import Polygon
    from shapely.geometry.polygon import orient

    shell = orient(shapely.remove_repeated_points(Polygon(plan.catchment.exterior)), sign=1.0)
    ring = np.asarray(shell.exterior.coords, dtype=np.float64)[:-1, :2]
    centre = np.asarray(shapely.point_on_surface(shell).coords, dtype=np.float64).reshape(1, 2)
    cells = np.arange(len(ring), dtype=np.int32)[None, :]
    return Grid(
        vertices=ring,
        cells=cells,
        centres=centre,
        engine="catchment",
        crs=plan.grid.crs,
        center_kind="interior_point",
    )


ENGINES = {"catchment": catchment}
