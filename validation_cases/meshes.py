"""The meshes of the validation cases: a box at any cell size h, and a mesh around given points.

Every length is in metres. A strip case needs a mesh that is the same on every row, and a radial
one needs rings at an exact radius, so these meshes are built here node by node. The engines of
`hydromodpy.mesh` place their own nodes and have their own cases.
"""

from __future__ import annotations

import numpy as np

from hydromodpy.grid import Grid, geometry


def box_grid(engine: str, lx: float, ly: float, h: float, x0: float = 0.0, y0: float = 0.0) -> Grid:
    """A mesh of cell size ``h`` over the box ``[x0, x0+lx] x [y0, y0+ly]``, one engine.

    ``regular`` is the structured grid of the box, ``triangle`` its split: each square is
    cut into two triangles along a checkerboard diagonal, so a 1D strip case stays uniform
    in y and a side cell centroid sits a third of a cell inside the face. ``voronoi`` is
    the Voronoi dual of a square lattice of pitch h whose seeds sit on the box faces, so a
    boundary cell is centred on the face.
    """
    from hydromodpy.mesh.regular import quad_grid

    ncol = max(1, round(lx / h))
    nrow = max(1, round(ly / h))
    dx, dy = lx / ncol, ly / nrow
    if engine == "regular":
        vertices, cells = quad_grid(nrow, ncol, dx, dy, x0, y0)
        return Grid(
            vertices=vertices,
            cells=cells,
            centres=vertices[cells].mean(axis=1),
            engine="regular",
            shape=(nrow, ncol),
            crs="EPSG:2154",
        )
    vertices, quads = quad_grid(nrow, ncol, dx, dy, x0, y0)
    if engine == "triangle":
        cells = []
        for j, (nw, ne, se, sw) in enumerate(quads):
            if (j // ncol + j % ncol) % 2 == 0:  # diagonal south-west to north-east
                cells.append((sw, se, ne))
                cells.append((sw, ne, nw))
            else:  # south-east to north-west
                cells.append((sw, se, nw))
                cells.append((se, ne, nw))
        cells = np.asarray(cells, dtype=np.int64)
        return Grid(
            vertices=vertices,
            cells=cells,
            centres=vertices[cells].mean(axis=1),
            engine="triangle",
            crs="EPSG:2154",
        )
    if engine == "voronoi":
        from shapely.geometry import Polygon

        seeds = np.asarray(
            [(x0 + i * dx, y0 + j * dy) for j in range(nrow + 1) for i in range(ncol + 1)],
            dtype=float,
        )
        domain = Polygon([(x0, y0), (x0 + lx, y0), (x0 + lx, y0 + ly), (x0, y0 + ly)])
        return voronoi_of(seeds, domain)
    raise ValueError(f"engine must be regular, triangle or voronoi, got {engine!r}")


def generated_voronoi(lx: float, ly: float, h: float, x0: float = 0.0, y0: float = 0.0) -> Grid:
    """The box meshed by the Voronoi engine of the library: seeds on the faces, free inside."""
    from shapely.geometry import box

    from hydromodpy.mesh import ENGINES, MeshOptions
    from hydromodpy.mesh.inputs import MeshInputs, RasterGrid
    from hydromodpy.mesh.plan import plan

    domain = box(x0, y0, x0 + lx, y0 + ly)
    ncol, nrow = max(1, round(lx / h)), max(1, round(ly / h))
    raster = RasterGrid(x0, x0 + lx, y0, y0 + ly, lx / ncol, ly / nrow, nrow, ncol, "EPSG:2154")
    options = MeshOptions(engine="voronoi", cell_size=h)
    return ENGINES["voronoi"](
        options, plan(options, MeshInputs(domain=domain, grid=raster, catchment=domain))
    )


def boundary_sides(grid: Grid) -> dict[str, np.ndarray]:
    """The cells that own a boundary edge on each side of the vertex box, west/east/south/north."""
    geo = geometry(grid)
    edge = geo.edge_cells
    mid = geo.edge_midpoint
    bnd = edge[:, 1] < 0
    verts = np.asarray(grid.vertices, dtype=float)
    xmin, xmax = verts[:, 0].min(), verts[:, 0].max()
    ymin, ymax = verts[:, 1].min(), verts[:, 1].max()
    tol = 1e-9 * max(xmax - xmin, ymax - ymin, 1.0)
    mx, my = mid[bnd, 0], mid[bnd, 1]
    cells = edge[bnd, 0].astype(int)
    return {
        side: cells[mask]
        for side, mask in (
            ("west", np.isclose(mx, xmin, rtol=0.0, atol=tol)),
            ("east", np.isclose(mx, xmax, rtol=0.0, atol=tol)),
            ("south", np.isclose(my, ymin, rtol=0.0, atol=tol)),
            ("north", np.isclose(my, ymax, rtol=0.0, atol=tol)),
        )
        if mask.any()
    }


def triangles_of(vertices: np.ndarray) -> Grid:
    """The Delaunay triangles of `vertices` [m]."""
    from scipy.spatial import Delaunay

    cells = Delaunay(vertices).simplices.astype(np.int64)
    return Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine="triangle",
        crs="EPSG:2154",
    )


def voronoi_of(seeds: np.ndarray, domain) -> Grid:
    """The Voronoi cells of `seeds` [m], cut by the polygon `domain`. Cell i is the one of seed i."""
    from hydromodpy.mesh.voronoi import cell_topology, padded, voronoi_cells, voronoi_envelope
    from hydromodpy.mesh.voronoi_lines import local_frame

    frame = local_frame(domain)
    outline = frame.to_local(domain)
    cells = voronoi_cells(frame.to_local(seeds), outline, voronoi_envelope(outline, 0.0))
    topology = cell_topology(cells, frame)
    return Grid(
        vertices=np.asarray(frame.to_world(topology.vertices), dtype=float),
        cells=padded(topology.rings),
        centres=np.asarray(seeds, dtype=float),
        engine="voronoi",
        crs="EPSG:2154",
    )
