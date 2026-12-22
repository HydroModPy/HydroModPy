"""The two assumptions of the two-point flux on one face: angle and bisection offset.

Left: two Voronoi cells whose generators sit off the middle of their face. Right:
the two triangles of the angle example. Both measures come from mesh/quality.py.
"""

import matplotlib.pyplot as plt
import numpy as np
from shapely.geometry import box

from hydromodpy.grid import Grid, geometry
from hydromodpy.mesh.quality import edge_bisection_offset, edge_nonorthogonality
from hydromodpy.mesh.voronoi import cell_topology, padded, voronoi_cells, voronoi_envelope
from hydromodpy.mesh.voronoi_lines import local_frame


def voronoi_grid(seeds, domain):
    """The Voronoi cells of `seeds` cut by `domain`, one Grid cell per seed."""
    frame = local_frame(domain)
    outline = frame.to_local(domain)
    cells = voronoi_cells(frame.to_local(seeds), outline, voronoi_envelope(outline, 0.0))
    topo = cell_topology(cells, frame)
    return Grid(
        vertices=np.asarray(frame.to_world(topo.vertices), float),
        cells=padded(topo.rings),
        centres=np.asarray(seeds, float),
        engine="voronoi",
        crs="EPSG:2154",
    )


def draw(ax, grid, title, centres):
    """Draw the two cells, the interior face and the centers, with both measures."""
    vertices = np.asarray(grid.vertices, float)[:, :2]
    geo = geometry(grid)
    keep = geo.edge_cells[:, 1] >= 0
    face = int(np.flatnonzero(keep)[0])
    phi = edge_nonorthogonality(centres, vertices, geo, keep)[face]
    beta = edge_bisection_offset(centres, vertices, geo, keep)[face]
    nodes = vertices[geo.edge_nodes[face]]
    for cell, color in zip(grid.cells, ("C5", "C0"), strict=True):
        ax.fill(*vertices[cell[cell >= 0]].T, fc=(color, 0.2), ec="C6", lw=0.8)
    ax.plot(*nodes.T, color="C1", lw=2.5)
    ax.annotate(
        "", centres[1], centres[0], arrowprops={"arrowstyle": "-|>", "color": "C0", "lw": 1.6}
    )
    ax.plot(*centres.T, "o", color="C0", ms=5)
    ax.plot(*nodes.mean(axis=0), "s", color="C1", ms=5)
    ax.set_title(
        f"{title}\n" + rf"$\varphi_{{nm}}$ = {phi:.1f}°, $\beta$ = {beta:.2f}", fontsize=10
    )
    ax.set_aspect("equal")
    ax.axis("off")
    return nodes, nodes.mean(axis=0)


fig, (pebi, tri) = plt.subplots(1, 2, figsize=(6.4, 3.0))
seeds = np.array([[1.0, 1.6], [3.0, 1.6]])  # generators 0.6 above the face middle
face, middle = draw(pebi, voronoi_grid(seeds, box(0.0, 0.0, 4.0, 2.0)), "Voronoi cells", seeds)
pebi.annotate(
    "", [2.15, 1.6], [middle[0] + 0.15, middle[1]], arrowprops={"arrowstyle": "<->", "lw": 1.0}
)
pebi.text(*(middle + [0.22, 0.2]), r"$\beta L$", fontsize=10)
pebi.text(*(face[0] + [0.08, 0.05]), "face, length $L$", color="C1", fontsize=8)

corners = np.array([[0.0, 0.0], [2.0, 0.0], [2.0, 1.0], [0.0, 1.0]])
cells = np.array([[0, 1, 3], [1, 2, 3]])  # a 2 x 1 rectangle cut along its diagonal
tri_grid = Grid(
    vertices=corners,
    cells=cells,
    centres=corners[cells].mean(axis=1),
    engine="triangle",
    crs="EPSG:2154",
)
draw(tri, tri_grid, "Two triangles", corners[cells].mean(axis=1))
fig.tight_layout()
