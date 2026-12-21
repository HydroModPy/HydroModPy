"""The vocabulary the mesh modules share: constants, data classes and the size at a point.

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
MAP_GRID_M = 1.0e-3  # grid on which the contacts of a vector geology map are noded, in m


@dataclass(frozen=True)
class RasterGrid:
    """The DEM grid a mesh is planned on, row 0 at the north."""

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
    """Target cell size in m at each pixel centre of `grid`, row 0 at the north."""

    values: np.ndarray  # (nrow, ncol) float64, finite and > 0
    grid: RasterGrid


def sample(size: SizeField, xy: np.ndarray) -> np.ndarray:
    """Bilinear size at points (n, 2) from the pixel centres, held constant past the edge."""
    from scipy.ndimage import map_coordinates

    points = np.asarray(xy, dtype=float).reshape(-1, 2)
    g = size.grid
    cols = (points[:, 0] - g.xmin) / g.dx - 0.5
    rows = (g.ymax - points[:, 1]) / g.dy - 0.5
    return map_coordinates(size.values, [rows, cols], order=1, mode="nearest")


@dataclass(frozen=True)
class LineFamily:
    """One family of lines and what the engine does with it."""

    name: str
    intent: Literal["cell", "face"]
    lines: tuple  # shapely LineStrings
    zone_left: tuple[str, ...] = ()
    zone_right: tuple[str, ...] = ()
    closed: bool = False


@dataclass(frozen=True)
class Triangulation:
    """A triangulation read from a gmsh `.msh` file: nodes, triangles, labelled edges."""

    vertices: np.ndarray  # (n, 2) float64
    triangles: np.ndarray  # (m, 3) int64
    edge_labels: dict[str, np.ndarray] = field(default_factory=dict)  # name -> (k, 2) int64


@dataclass(frozen=True)
class MeshInputs:
    """The geometries the planner reads, in the CRS of the project. Wired by the pipeline."""

    domain: object  # shapely Polygon
    grid: RasterGrid
    catchment: object | None = None  # shapely Polygon
    rivers: tuple = ()  # LineStrings, upstream to downstream
    lakes: tuple = ()  # (lake id, Polygon)
    cutoff_walls: tuple = ()  # (wall id, LineString)
    barriers: tuple = ()  # (barrier id, LineString)
    geology: object | None = None  # GeoDataFrame of zone polygons, or GeologyLines
    zones: tuple = ()  # refinement regions of sizing.py
    lake_structures: tuple = ()  # size rules of sizing.py for lake refinement
    triangulation: Triangulation | None = None
    dem: np.ndarray | None = None  # DEM on `grid`, for the height above the streams


@dataclass(frozen=True)
class MeshPlan:
    """What a mesh engine reads."""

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
    """The contacts of a geology map, each with the zone on its left and on its right."""

    lines: tuple
    zone_left: tuple[str, ...]
    zone_right: tuple[str, ...]


def pixel_size(grid: RasterGrid) -> float:
    """The DEM pixel size in m: the larger step, so no cell is finer than a pixel."""
    return max(grid.dx, grid.dy)


def grid_transform(grid: RasterGrid):
    """The affine transform of the grid, row 0 north, as rasterio reads it."""
    from rasterio.transform import Affine

    return Affine(grid.dx, 0.0, grid.xmin, 0.0, -grid.dy, grid.ymax)
