"""The vocabulary the mesh modules share: names, data classes and the size at a point.

The planner, the line work, the size field and the engines all read these names, so they
sit below them. `MeshInputs` is what the pipeline hands to the planner, `MeshPlan` what an
engine reads back: the domain polygon, the constraint line families with their zones, and
for a graded engine the size field on the DEM grid. All lengths are in metres, in the CRS of the project. A raster has its
row 0 at the north.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

import numpy as np

RIVERS = "rivers"
BARRIERS = "barriers"
FAMILY_NAMES = ("rivers", "geology", "lakes", "barriers", "watershed_boundary")
"""The five line families, in their order."""

GRADED = frozenset({"triangle", "voronoi"})  # engines that grade their cells on a size field
LUMPED = frozenset({"catchment"})  # engine that meshes the catchment as one cell


@dataclass(frozen=True)
class RasterGrid:
    """The DEM grid a mesh is planned on, row 0 at the north.

    Parameters
    ----------
    xmin : float
        West edge, in m, from `Site.xmin`.
    xmax : float
        East edge in m, `xmin` plus `ncol` pixels.
    ymin : float
        South edge in m, `ymax` minus `nrow` pixels.
    ymax : float
        North edge, in m, from `Site.ymax`.
    dx : float
        Width of a pixel along x, in m, from `Site.dx`.
    dy : float
        Height of a pixel along y, in m, from `Site.dy`.
    nrow : int
        Number of rows of the DEM.
    ncol : int
        Number of columns of the DEM.
    crs : str | None
        CRS of the grid, from `Site.crs`.
    """

    xmin: float
    xmax: float
    ymin: float
    ymax: float
    dx: float
    dy: float
    nrow: int
    ncol: int
    crs: str | None


@dataclass(frozen=True)
class SizeField:
    """Target cell size in m at each pixel centre of `grid`, row 0 at the north.

    Parameters
    ----------
    values : np.ndarray
        Target cell size in m, (nrow, ncol) float64, finite and positive.
    grid : RasterGrid
        DEM grid of the values, from `pipeline.mesh.raster_grid`.
    """

    values: np.ndarray  # (nrow, ncol) float64, finite and > 0
    grid: RasterGrid


def sample(size: SizeField, xy: np.ndarray) -> np.ndarray:
    """Bilinear size at points (n, 2) from the pixel centres, held constant past the edge.

    Parameters
    ----------
    size : SizeField
        Target cell size on the DEM grid.
    xy : np.ndarray
        Points (n, 2) of x and y in m.

    Returns
    -------
    np.ndarray
        Size at each point, in m.
    """
    from scipy.ndimage import map_coordinates

    points = np.asarray(xy, dtype=float).reshape(-1, 2)
    g = size.grid
    cols = (points[:, 0] - g.xmin) / g.dx - 0.5
    rows = (g.ymax - points[:, 1]) / g.dy - 0.5
    return map_coordinates(size.values, [rows, cols], order=1, mode="nearest")


@dataclass(frozen=True)
class LineFamily:
    """One family of lines and what the engine does with it.

    Parameters
    ----------
    name : str
        Name of the family, such as `rivers` or `barriers`.
    intent : Literal['cell', 'face']
        What the lines shape, "cell" or "face".
    lines : tuple
        Shapely LineStrings of the family, in m.
    zone_left : tuple[str, ...], optional
        Zone on the left of each line, empty when the family carries none.
    zone_right : tuple[str, ...], optional
        Zone on the right of each line, empty when the family carries none.
    closed : bool, optional
        Whether the lines are closed rings.
    """

    name: str
    intent: Literal["cell", "face"]
    lines: tuple  # shapely LineStrings
    zone_left: tuple[str, ...] = ()
    zone_right: tuple[str, ...] = ()
    closed: bool = False


@dataclass(frozen=True)
class Triangulation:
    """A triangulation read from a gmsh `.msh` file: nodes, triangles, labelled edges.

    Parameters
    ----------
    vertices : np.ndarray
        Node coordinates, (n, 2) float64.
    triangles : np.ndarray
        Node ids of each triangle, (m, 3) int64.
    edge_labels : dict[str, np.ndarray], optional
        Node pairs (k, 2) int64 of the labelled edges, by label.
    """

    vertices: np.ndarray  # (n, 2) float64
    triangles: np.ndarray  # (m, 3) int64
    edge_labels: dict[str, np.ndarray] = field(default_factory=dict)  # name -> (k, 2) int64


@dataclass(frozen=True)
class MeshInputs:
    """The geometries the planner reads, in the CRS of the project. Wired by the pipeline.

    Parameters
    ----------
    domain : object
        Shapely Polygon of the area to mesh, from `pipeline.mesh.domain_of`.
    grid : RasterGrid
        DEM grid, from `pipeline.mesh.raster_grid`.
    catchment : object | None, optional
        Shapely Polygon of the catchment, None when the mesh reads none.
    rivers : tuple, optional
        River LineStrings, upstream to downstream, from `terrain.streams.river_trace`.
    river_orders : np.ndarray | None, optional
        Strahler order of the river pixels of `grid`, 0 or less elsewhere, None when no size reads
        it. From `Site.rasters`.
    lakes : tuple, optional
        Pairs (lake id, Polygon), from `model.lake_wall.mesh_lines`.
    cutoff_walls : tuple, optional
        Pairs (wall id, LineString), from `model.lake_wall.mesh_lines`.
    barriers : tuple, optional
        Pairs (barrier id, LineString), from `model.barriers.barrier_line`.
    geology : object | None, optional
        GeoDataFrame of zone polygons or `GeologyLines`, None without contacts, from
        `pipeline.mesh.contacts_of`.
    zones : tuple, optional
        Refinement regions, from `mesh.sizing.refinement_regions` and the disks around the wells.
    lake_structures : tuple, optional
        Size rules of the lake refinement, from `mesh.sizing.lake_structures`.
    triangulation : Triangulation | None, optional
        Triangulation read from a `.msh` file, None for a generated mesh, from
        `pipeline.mesh.triangulation_of`.
    notes : tuple[str, ...], optional
        Notes gathered while preparing the inputs.
    """

    domain: object  # shapely Polygon
    grid: RasterGrid
    catchment: object | None = None  # shapely Polygon
    rivers: tuple = ()  # LineStrings, upstream to downstream
    river_orders: np.ndarray | None = None  # (nrow, ncol) of grid, 0 or less off the rivers
    lakes: tuple = ()  # (lake id, Polygon)
    cutoff_walls: tuple = ()  # (wall id, LineString)
    barriers: tuple = ()  # (barrier id, LineString)
    geology: object | None = None  # GeoDataFrame of zone polygons, or GeologyLines
    zones: tuple = ()  # refinement regions of sizing.py
    lake_structures: tuple = ()  # size rules of sizing.py for lake refinement
    triangulation: Triangulation | None = None
    notes: tuple[str, ...] = ()  # notes gathered while preparing the inputs


@dataclass(frozen=True)
class MeshPlan:
    """What a mesh engine reads.

    Parameters
    ----------
    domain : object
        Shapely Polygon to mesh, valid and of positive area.
    grid : RasterGrid
        DEM grid, from `MeshInputs.grid`.
    nominal_size : float
        Nominal cell size, in m.
    lines : tuple[LineFamily, ...], optional
        Line families, sorted by name.
    size_field : SizeField | None, optional
        Target size on the DEM grid, None when the engine grades no cell size.
    seed : int, optional
        Seed of the mesh generation, from `[mesh]`.
    triangulation : Triangulation | None, optional
        Triangulation read from a `.msh` file, None for a generated mesh.
    catchment : object | None, optional
        Shapely Polygon of the catchment, for the lumped engine, else None.
    notes : tuple[str, ...], optional
        Notes of the inputs and of the planner.
    """

    domain: object  # shapely Polygon, valid, area > 0
    grid: RasterGrid
    nominal_size: float  # m
    lines: tuple[LineFamily, ...] = ()  # sorted by name
    size_field: SizeField | None = None
    seed: int = 0
    triangulation: Triangulation | None = None
    catchment: object | None = None  # shapely Polygon, for the lumped engine
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class GeologyLines:
    """The contacts of a geology map, each with the zone on its left and on its right.

    Parameters
    ----------
    lines : tuple
        Contact LineStrings of the geology map.
    zone_left : tuple[str, ...]
        Zone on the left of each line.
    zone_right : tuple[str, ...]
        Zone on the right of each line.
    """

    lines: tuple
    zone_left: tuple[str, ...]
    zone_right: tuple[str, ...]


def pixel_size(grid: RasterGrid) -> float:
    """The DEM pixel size in m: the larger step, so no cell is finer than a pixel.

    Parameters
    ----------
    grid : RasterGrid
        DEM grid, from `pipeline.mesh.raster_grid`.

    Returns
    -------
    float
        Larger pixel step, in m.
    """
    return max(grid.dx, grid.dy)


def grid_transform(grid: RasterGrid):
    """The affine transform of the grid, row 0 north, as rasterio reads it.

    Parameters
    ----------
    grid : RasterGrid
        DEM grid, from `pipeline.mesh.raster_grid`.

    Returns
    -------
    affine.Affine
        Affine transform of the grid.
    """
    from rasterio.transform import Affine

    return Affine(grid.dx, 0.0, grid.xmin, 0.0, -grid.dy, grid.ymax)
