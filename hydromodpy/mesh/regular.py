"""The regular engine: a structured grid of square cells, row 0 at the north.

The node arithmetic is the one flopy uses for a StructuredGrid, so the nodes and cells are
equal to the bit to the DISV grid flopy would build from the same rows and columns.
"""

from __future__ import annotations

import numpy as np

from hydromodpy.errors import ConfigError
from hydromodpy.grid import Grid
from hydromodpy.mesh.options import MeshOptions
from hydromodpy.terrain.dem import Site


def quad_grid(
    nrow: int, ncol: int, dx: float, dy: float, xoff: float, yoff: float
) -> tuple[np.ndarray, np.ndarray]:
    """Nodes (row-major, row 0 north) and cells [NW, NE, SE, SW] of a structured grid."""
    x_edges = np.concatenate(([0.0], np.add.accumulate(np.full(ncol, dx))))
    total_dy = np.add.reduce(np.full(nrow, dy))
    y_edges = np.concatenate(([total_dy], total_dy - np.add.accumulate(np.full(nrow, dy))))
    xg, yg = np.meshgrid(x_edges, y_edges)
    xg += xoff
    yg += yoff
    vertices = np.column_stack(((xoff + (xg - xoff)).ravel(), (yoff + (yg - yoff)).ravel()))
    nx = ncol + 1
    j, i = np.divmod(np.arange(nrow * ncol), ncol)
    n00 = j * nx + i
    n01 = (j + 1) * nx + i
    cells = np.column_stack([n00, n00 + 1, n01 + 1, n01]).astype(np.int64)
    return vertices, cells


def regular(options: MeshOptions, site: Site) -> Grid:
    """A regular grid on the box of the site, at the DEM pixel or at a coarser cell size."""
    xmin, ymin, xmax, ymax = site.outline.bounds
    pixel, crs = site.dx, site.crs
    h = pixel if options.cell_size is None else float(options.cell_size)
    if h < pixel * (1 - 1e-9):
        raise ConfigError(
            f"[mesh] cell_size {h} m is finer than the DEM pixel {pixel} m", code="E101"
        )
    if abs(h - pixel) <= 1e-9 * pixel:
        ncol, nrow = round((xmax - xmin) / pixel), round((ymax - ymin) / pixel)
        dx = dy = pixel
    else:
        nrow, ncol = max(1, round((ymax - ymin) / h)), max(1, round((xmax - xmin) / h))
        dx, dy = (xmax - xmin) / ncol, (ymax - ymin) / nrow
    vertices, cells = quad_grid(nrow, ncol, dx, dy, xmin, ymin)
    centres = vertices[cells].mean(axis=1)
    return Grid(
        vertices=vertices,
        cells=cells,
        centres=centres,
        engine="regular",
        shape=(nrow, ncol),
        crs=crs,
    )


ENGINES = {"regular": regular}
