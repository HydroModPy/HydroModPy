"""A triangulation, its Voronoi dual and the connection angles (edge_nonorthogonality)."""

import matplotlib.pyplot as plt
import numpy as np
from scipy.spatial import Delaunay
from shapely.geometry import Polygon

from hydromodpy.grid import Grid, geometry
from hydromodpy.mesh.quality import edge_nonorthogonality
from hydromodpy.mesh import voronoi, voronoi_lines


def triangles(vertices, cells):
    vertices, cells = np.asarray(vertices, float), np.asarray(cells, int)
    return Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine="triangle",
        crs="EPSG:2154",
    )


def voronoi_grid(seeds, domain):
    """The Voronoi cells of `seeds` cut by `domain`, one Grid cell per seed."""
    frame = voronoi_lines.local_frame(domain)
    outline = frame.to_local(domain)
    cells = voronoi.voronoi_cells(frame.to_local(seeds), outline, voronoi.voronoi_envelope(outline, 0.0))
    topology = voronoi.cell_topology(cells, frame)
    return Grid(
        vertices=np.asarray(frame.to_world(topology.vertices), float),
        cells=voronoi.padded(topology.rings),
        centres=np.asarray(seeds, float),
        engine="voronoi",
        crs="EPSG:2154",
    )


def max_angle(grid, centres):
    """Largest connection angle (deg) over the interior edges of the grid."""
    vertices = np.asarray(grid.vertices, float)[:, :2]
    geo = geometry(grid)
    keep = (geo.edge_cells[:, 1] >= 0) & (geo.edge_length > 0.0)
    return float(np.nanmax(edge_nonorthogonality(centres, vertices, geo, keep)))


fig, (pair, lattice) = plt.subplots(1, 2, figsize=(6.4, 3.4))

# Two triangles: a 2 x 1 rectangle cut along its diagonal.
corners = np.array([[0.0, 0.0], [2.0, 0.0], [2.0, 1.0], [0.0, 1.0]])
two = triangles(corners, [[0, 1, 3], [1, 2, 3]])
for cell, color in (([0, 1, 3], "C5"), ([1, 2, 3], "C0")):
    pair.fill(*corners[cell].T, fc=(color, 0.25), ec="C6", lw=1.0)
pair.plot(*corners[[1, 3]].T, color="C1", lw=2.5)
c1, c2 = corners[[0, 1, 3]].mean(axis=0), corners[[1, 2, 3]].mean(axis=0)
pair.annotate("", c2, c1, arrowprops={"arrowstyle": "-|>", "color": "C0", "lw": 1.6})
mid = 0.5 * (corners[1] + corners[3])
pair.set_title(
    rf"Two triangles: $\varphi_{{nm}}$ = {max_angle(two, two.centres):.1f}°", fontsize=10
)

# 36 seeds on a 6 x 6 lattice, the 16 inner ones moved at random.
grid = np.linspace(0.0, 5.0, 6)
seeds = np.array([[x, y] for y in grid for x in grid])
inner = (seeds[:, 0] > 0) & (seeds[:, 0] < 5) & (seeds[:, 1] > 0) & (seeds[:, 1] < 5)
seeds[inner] += np.random.default_rng(3).uniform(-0.35, 0.35, (int(inner.sum()), 2))
tri = triangles(seeds, Delaunay(seeds).simplices)
domain = Polygon([(0.0, 0.0), (5.0, 0.0), (5.0, 5.0), (0.0, 5.0)])
dual = voronoi_grid(seeds, domain)
for cell in tri.cells:
    lattice.fill(*seeds[cell].T, fc="none", ec="C6", lw=0.6, ls=":")
for cell in dual.cells:
    verts = np.asarray(dual.vertices)
    lattice.fill(*verts[cell[cell >= 0]].T, fc=("C5", 0.25), ec="C0", lw=1.4)
lattice.plot(*seeds.T, "o", color="C6", ms=3)
lattice.set_title(f"{tri.n_cells} triangles, {dual.n_cells} dual cells\nlargest angle "
                  f"{max_angle(tri, tri.centres):.0f}° and {max_angle(dual, seeds):.0f}°", fontsize=10)
for ax in (pair, lattice):
    ax.set(aspect="equal", xticks=[], yticks=[])
fig.tight_layout()
