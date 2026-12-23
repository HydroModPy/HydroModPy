"""The catchment engine: the whole catchment as one cell, for lumped solvers."""

from __future__ import annotations

import numpy as np

from hydromodpy.grid import Grid
from hydromodpy.mesh.inputs import MeshPlan
from hydromodpy.mesh.options import MeshOptions


def catchment(options: MeshOptions, plan: MeshPlan) -> Grid:
    """One polygon cell on the catchment of the plan, counter-clockwise, centred inside it.

    Parameters
    ----------
    options : MeshOptions
        Mesh options, from `[mesh]`.
    plan : MeshPlan
        Plan of the mesh, from `mesh.plan.plan`.

    Returns
    -------
    Grid
        Grid of one cell, in the CRS of the plan.
    """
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
        notes=plan.notes,
        touch=options.touch,
    )


ENGINES = {"catchment": catchment}
