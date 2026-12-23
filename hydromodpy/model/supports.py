"""Spatial supports: domain zone partitions and area fractions per mesh cell.

A support divides the model extent into named zones: bands, concentric rings, or the classes
of a raster or polygon geology map. `zone_fractions` computes the share of each
zone inside every cell of a grid:
- meshes conforming to zone boundaries (`exact_faces`) assign each cell whole to its engine
  zone once their agreement with the support reaches `zone_agreement`;
- polygon supports (`VectorZones`) compute exact cell-polygon intersection areas;
- bands, rings, and class rasters sample each cell on a uniform midpoint lattice.

Coordinates are shifted to a kilometre-rounded origin before geometric overlays to preserve
floating-point precision in projected CRS. Lengths are in metres.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import cache
from itertools import pairwise
from typing import Literal

import numpy as np
from pydantic import model_validator

from hydromodpy.data.geology import classes_of
from hydromodpy.data.source import Loaded
from hydromodpy.errors import ConfigError, MeshError
from hydromodpy.grid import Grid, cell_polygons, cell_type, geometry
from hydromodpy.mesh.inputs import GeologyLines
from hydromodpy.mesh.linework import band_zones, contact_lines, ring_zones
from hydromodpy.mesh.numbers import LineNumbers
from hydromodpy.mesh.quality import DECLARATIONS
from hydromodpy.options import Numbers, Options, dev, expert, needs_one, rises, user
from hydromodpy.units import as_length, kind_of, parse, read_si

ORIGIN_STEP_M = 1000.0  # km-rounded origin shift for numerically stable polygon overlays
CELLS_PER_BATCH = 4096  # cells evaluated per batch during midpoint lattice sampling


class CellSampling(Numbers):
    """`sampling` of a property: how a cell reads the pixels of a map, or the zones it holds.

    A map is read at points spread evenly over the cell, `points_per_pixel` along each pixel,
    between `fewest_points` and `most_points` along a side of the cell.
    """

    ties = (rises("fewest_points", "most_points", equal=True),)

    points_per_pixel: float = dev(
        2.0,
        gt=0,
        unit="-",
        description="Points along the side of a pixel. More of them weigh the pixels a cell cuts "
        "more exactly.",
    )
    fewest_points: int = dev(
        4, ge=2, unit="-", description="Fewest points along the side of a cell."
    )
    most_points: int = dev(
        16,
        ge=2,
        unit="-",
        description="Most points along the side of a cell. A cell over many pixels reads some of "
        "them only, which keeps a large cell as fast as a small one.",
    )
    zone_agreement: float = dev(
        0.99,
        ge=0,
        le=1,
        unit="-",
        description="Share of the cells whose zone in a mesh cut along the zones must be the zone "
        "that covers most of them. Under it the mesh was cut on other zones and is refused.",
    )


@dataclass(frozen=True)
class Bands:
    """Axis-aligned bands: zone i spans [cuts[i - 1], cuts[i]), cut boundaries go up.

    Parameters
    ----------
    id : str
        Name of the support, the entry of `[model.zones]`.
    axis : str
        Axis the bands are cut along, "x" or "y".
    cuts : tuple[float, ...]
        Coordinates of the boundaries along the axis, in m, increasing.
    keys : tuple[str, ...]
        Zone names in the order of the bands, one more than `cuts`.
    samples : int
        Points along the side of a cell that measure the share of each zone, from `[model.zones]`.
    """

    id: str
    axis: str
    cuts: tuple[float, ...]  # m
    keys: tuple[str, ...]
    samples: int


@dataclass(frozen=True)
class Rings:
    """Concentric rings around `centre` (m): zone i spans radii [cuts[i - 1], cuts[i]).

    Parameters
    ----------
    id : str
        Name of the support, the entry of `[model.zones]`.
    centre : tuple[float, float]
        Centre (x, y) of the rings, in m.
    cuts : tuple[float, ...]
        Radii of the boundaries, in m, increasing.
    keys : tuple[str, ...]
        Zone names from the centre outwards, one more than `cuts`.
    samples : int
        Points along the side of a cell that measure the share of each zone, from `[model.zones]`.
    """

    id: str
    centre: tuple[float, float]  # m
    cuts: tuple[float, ...]  # radii, m
    keys: tuple[str, ...]
    samples: int


@dataclass(frozen=True)
class RasterZones:
    """Zones from a 2D integer class raster (row 0 at north, 0 = no zone).

    Parameters
    ----------
    id : str
        Name of the support.
    codes : np.ndarray
        2D array of integer classes, row 0 at the north, 0 for no zone.
    to_zone : dict[int, str]
        Zone name of each positive class code.
    transform : tuple[float, float, float, float, float, float]
        Affine transform in rasterio order (a, b, c, d, e, f).
    samples : int
        Points along the side of a cell that measure the share of each zone.
    """

    id: str
    codes: np.ndarray
    to_zone: dict[int, str]
    transform: tuple[float, float, float, float, float, float]
    samples: int

    @property
    def keys(self) -> tuple[str, ...]:
        """Unique zone labels ordered by ascending raster class code."""
        return tuple(dict.fromkeys(self.to_zone[code] for code in sorted(self.to_zone)))


@dataclass(frozen=True)
class VectorZones:
    """Zones from polygon geometries; `index` maps each polygon part to `keys`.

    Parameters
    ----------
    id : str
        Name of the support.
    geometries : np.ndarray
        Polygons of the zones (shapely), one per part.
    index : np.ndarray
        Zone of each polygon, as an index into `keys`.
    keys : tuple[str, ...]
        Zone names.
    """

    id: str
    geometries: np.ndarray
    index: np.ndarray
    keys: tuple[str, ...]


Support = Bands | Rings | RasterZones | VectorZones


@dataclass(frozen=True)
class ZoneFractions:
    """Zone shares per cell: `values` has shape (n_cells, n_zones) in `keys` order.

    Parameters
    ----------
    keys : tuple[str, ...]
        Zone names, the columns of `values`.
    values : np.ndarray
        Share of each zone in each cell, (n_cells, n_zones), a row of zeros for a cell no zone
        covers.
    source : Literal['vector', 'sampled']
        "vector" for exact polygon intersections, "sampled" for a point lattice.
    n_engine_cells : int
        Number of cells assigned whole to the zone the mesh engine gave them, 0 when none is.
    """

    keys: tuple[str, ...]
    values: np.ndarray
    source: Literal["vector", "sampled"]
    n_engine_cells: int


def raster_zones(
    sid: str,
    codes: np.ndarray,
    to_zone: Mapping[int, str],
    transform: tuple,
    *,
    samples: int,
) -> RasterZones:
    """Build a `RasterZones` support from a 2D class array and positive code-to-label map.

    Parameters
    ----------
    sid : str
        Name of the support.
    codes : np.ndarray
        2D array of classes, row 0 at the north, 0 for no zone. From `Loaded.rasters`.
    to_zone : Mapping[int, str]
        Zone name of each positive class code. From `data.geology.classes_of`.
    transform : tuple
        Affine transform in rasterio order (a, b, c, d, e, f). From `Loaded.rasters`.
    samples : int
        Points along the side of a cell, raised to 2 when smaller. Set in
        `model.model.hydraulic_properties` or `pipeline.mesh.contacts_of`.

    Returns
    -------
    RasterZones
        Support with stripped zone names and int32 codes.

    Raises
    ------
    ConfigError
        When the class array is empty or not 2D, or a code is not positive or a name is empty
        (E101).
    """
    codes = np.asarray(codes, dtype=np.int32)
    table = {int(code): str(label).strip() for code, label in to_zone.items()}
    if codes.ndim != 2 or codes.size == 0:
        raise ConfigError(
            f"Support {sid!r}: class raster must be a non-empty 2D array.", code="E101"
        )
    if not table or any(code <= 0 or not label for code, label in table.items()):
        raise ConfigError(
            f"Support {sid!r}: class codes must be positive and labels non-empty.", code="E101"
        )
    return RasterZones(sid, codes, table, tuple(transform), max(2, int(samples)))


def vector_zones(
    sid: str,
    geometries,
    labels,
    keys: tuple[str, ...],
    clip: tuple[float, float, float, float] | None = None,
) -> VectorZones:
    """Build a `VectorZones` support from polygons.

    Invalid polygons are repaired, then clipped, and multipolygons are exploded.

    Parameters
    ----------
    sid : str
        Name of the support.
    geometries : Iterable
        Polygons or multipolygons (shapely), one per feature. From `Loaded.features`.
    labels : Iterable
        Zone name of each feature, each found in `keys`. From `Loaded.features`.
    keys : tuple[str, ...]
        Zone names, in the order of the zone indices. Set in `model.supports.geology_zones`.
    clip : tuple[float, float, float, float] | None, optional
        Box (xmin, ymin, xmax, ymax) the polygons are clipped to, None to keep them whole.

    Returns
    -------
    VectorZones
        Support of valid single polygons, each with the index of its zone.
    """
    import shapely
    from shapely.strtree import STRtree

    position = {key: idx for idx, key in enumerate(keys)}
    source = np.asarray(list(geometries), dtype=object)
    invalid = ~shapely.lib.is_valid(source)  # avoids warnings.catch_warnings for thread safety
    if invalid.any():
        source[invalid] = shapely.make_valid(source[invalid])
    owner_zone = np.asarray([position[str(label)] for label in labels], dtype=np.int64)
    if clip is not None and source.size:
        hits = np.sort(STRtree(source).query(shapely.box(*clip)))
        source, owner_zone = shapely.clip_by_rect(source[hits], *clip), owner_zone[hits]
    parts, owner = shapely.get_parts(source, return_index=True)
    nested = shapely.get_type_id(parts) == shapely.GeometryType.MULTIPOLYGON.value
    if nested.any():
        inner, inner_owner = shapely.get_parts(parts[nested], return_index=True)
        parts = np.concatenate([parts[~nested], inner])
        owner = np.concatenate([owner[~nested], owner[nested][inner_owner]])
    keep = (shapely.get_type_id(parts) == shapely.GeometryType.POLYGON.value) & ~shapely.is_empty(
        parts
    )
    return VectorZones(sid, parts[keep], owner_zone[owner[keep]], tuple(keys))


def geology_zones(geology: Loaded | None) -> RasterZones | VectorZones | None:
    """The zones of the geology map the data step loaded, None without one.

    Parameters
    ----------
    geology : Loaded | None
        Geology map of `[data.geology]`, None when it was not loaded. Set in
        `model.model.hydraulic_properties` or `pipeline.mesh.contacts_of`.

    Returns
    -------
    RasterZones | VectorZones | None
        Polygon zones from the features, else class zones from the first raster, None without
        either.
    """
    if geology is None:
        return None
    if geology.features is not None and not geology.features.empty:
        labels = geology.features["zone_key"]
        keys = tuple(sorted(set(labels)))
        return vector_zones("geology", geology.features.geometry, labels, keys)
    if geology.rasters:
        raster = geology.rasters[0]
        return raster_zones(
            "geology", raster.values, classes_of(raster), raster.transform,
            samples=geology.samples,
        )  # fmt: skip
    return None


def zone_locator(support: Support) -> Callable[[np.ndarray, np.ndarray], np.ndarray]:
    """Return a vectorized point locator `(x, y) -> zone index` (-1 outside any zone).

    Parameters
    ----------
    support : Support
        Bands, rings or class raster to locate points in. Set in `model.properties.map_properties`.

    Returns
    -------
    Callable[[np.ndarray, np.ndarray], np.ndarray]
        Function that maps arrays of x and y to zone indices.

    Raises
    ------
    ConfigError
        When the support holds polygons (E101).
    """
    if isinstance(support, Bands):
        cuts = np.asarray(support.cuts, dtype=float)
        return lambda x, y: np.searchsorted(cuts, x if support.axis == "x" else y, side="right")
    if isinstance(support, Rings):
        cuts, (cx, cy) = np.asarray(support.cuts, dtype=float), support.centre
        return lambda x, y: np.searchsorted(cuts, np.hypot(x - cx, y - cy), side="right")
    if isinstance(support, RasterZones):
        keys = support.keys
        table = np.full(max(support.to_zone) + 1, -1, dtype=np.int64)
        for code, label in support.to_zone.items():
            table[code] = keys.index(label)
        a, _, c, _, e, f = support.transform
        nrows, ncols = support.codes.shape

        def locate(x: np.ndarray, y: np.ndarray) -> np.ndarray:
            """Return the zone index of each point of a class raster.

            Parameters
            ----------
            x : np.ndarray
                x coordinates of the points, in the CRS of the raster.
            y : np.ndarray
                y coordinates of the points, in the CRS of the raster.

            Returns
            -------
            np.ndarray
                Index into the zone names of each point, -1 outside the raster or on a code without
                a zone.
            """
            col = np.floor((x - c) / abs(a)).astype(np.int64)
            row = np.floor((f - y) / abs(e)).astype(np.int64)
            inside = (row >= 0) & (row < nrows) & (col >= 0) & (col < ncols)
            code = np.zeros(x.shape, dtype=np.int64)
            code[inside] = support.codes[row[inside], col[inside]]
            known = (code > 0) & (code < table.size)
            out = np.full(x.shape, -1, dtype=np.int64)
            out[known] = table[code[known]]
            return out

        return locate
    raise ConfigError(
        f"Support {support.id!r} holds polygons; use exact overlay instead.", code="E101"
    )


# -- cell sampling lattices --------------------------------------------------------------


@cache
def quad_weights(n: int) -> np.ndarray:
    """Bilinear weights (n^2, 4) of an n x n midpoint lattice over a quadrilateral.

    Parameters
    ----------
    n : int
        Number of points along each side, raised to 2 when smaller. From
        `model.raster.points_per_side` or set in `model.properties.map_properties`.

    Returns
    -------
    np.ndarray
        Weights of the four corners at each point, (n^2, 4).
    """
    n = max(2, int(n))
    u = (np.arange(n, dtype=float) + 0.5) / float(n)
    uu, vv = np.meshgrid(u, u, indexing="xy")
    return np.column_stack(
        (
            ((1.0 - uu) * (1.0 - vv)).ravel(),
            (uu * (1.0 - vv)).ravel(),
            (uu * vv).ravel(),
            ((1.0 - uu) * vv).ravel(),
        )
    )


@cache
def triangle_weights(n: int) -> np.ndarray:
    """Barycentric weights of an n x n midpoint lattice clipped inside a triangle.

    Parameters
    ----------
    n : int
        Number of points along each side of the lattice, raised to 2 when smaller.

    Returns
    -------
    np.ndarray
        Barycentric weights of the points inside the triangle, one row of 3 per point.
    """
    n = max(2, int(n))
    u = (np.arange(n, dtype=float) + 0.5) / float(n)
    uu, vv = np.meshgrid(u, u, indexing="xy")
    inside = (uu + vv) < 1.0
    uu, vv = uu[inside], vv[inside]
    return np.column_stack((1.0 - uu - vv, uu, vv))


def _polygon_points(verts: np.ndarray, n: int) -> tuple[np.ndarray, np.ndarray]:
    """Sample a convex polygon by fanning triangles from vertex 0 with density ~ sqrt(area).

    Parameters
    ----------
    verts : np.ndarray
        Corners (x, y) of a convex polygon, (n_corners, 2). From `Grid.vertices`.
    n : int
        Lattice density of the largest triangle of the fan. The others have a density proportional
        to the square root of their area. From `model.raster.points_per_side` or set in
        `model.properties.map_properties`.

    Returns
    -------
    x : np.ndarray
        x coordinates of the points, the centroid alone for a polygon of zero area.
    y : np.ndarray
        y coordinates of the points.
    """
    if verts.shape[0] < 3:
        return verts[:, 0].copy(), verts[:, 1].copy()
    a, b, c = verts[0], verts[1:-1], verts[2:]
    areas = 0.5 * np.abs((b[:, 0] - a[0]) * (c[:, 1] - a[1]) - (c[:, 0] - a[0]) * (b[:, 1] - a[1]))
    largest = float(areas.max())
    if largest <= 0.0:
        centroid = verts.mean(axis=0)
        return np.asarray([centroid[0]]), np.asarray([centroid[1]])
    xs, ys = [], []
    for i, area in enumerate(areas):
        if area <= 0.0:
            continue
        w = triangle_weights(max(2, int(round(n * float(np.sqrt(area / largest))))))
        tri = np.array([a, verts[i + 1], verts[i + 2]], dtype=float)
        xs.append(w @ tri[:, 0])
        ys.append(w @ tri[:, 1])
    return np.concatenate(xs), np.concatenate(ys)


def grid_points(grid: Grid, cells: np.ndarray, n: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Sample points for `cells`: returns `(cell_index, x, y)` flat arrays in metres.

    Parameters
    ----------
    grid : Grid
        Mesh whose cells are sampled, from `pipeline.mesh.mesh_of`.
    cells : np.ndarray
        Indices of the cells to sample. Set in `model.raster.raster_cells` or
        `model.supports._sampled`.
    n : int
        Number of points along a side of a cell. From `model.raster.points_per_side` or set in
        `model.properties.map_properties`.

    Returns
    -------
    cell_index : np.ndarray
        Cell of each point.
    x : np.ndarray
        x coordinate of each point, in m.
    y : np.ndarray
        y coordinate of each point, in m.
    """
    kind = "polygon" if grid.engine == "voronoi" else cell_type(grid)
    verts_all = np.asarray(grid.vertices, dtype=float)
    if kind == "quadrilateral":
        w = quad_weights(n)
        v = verts_all[np.asarray(grid.cells)[cells][:, :4]][..., :2]
        x, y = v[:, :, 0] @ w.T, v[:, :, 1] @ w.T
        return np.repeat(cells, x.shape[1]), x.reshape(-1), y.reshape(-1)
    parts = []
    for cell in cells:
        row = np.asarray(grid.cells[int(cell)])
        verts = verts_all[row[row >= 0], :2]
        if kind == "triangle":
            w = triangle_weights(n)
            parts.append((w @ verts[:, 0], w @ verts[:, 1]))
        else:
            parts.append(_polygon_points(verts, n))
    index = np.concatenate([np.full(p[0].size, c) for p, c in zip(parts, cells, strict=True)])
    return index, np.concatenate([p[0] for p in parts]), np.concatenate([p[1] for p in parts])


# -- zone fractions ----------------------------------------------------------------------


def _sampled(grid: Grid, support: RasterZones | Bands | Rings) -> np.ndarray:
    """Fraction of each zone among the sampled points of every cell.

    Parameters
    ----------
    grid : Grid
        Mesh whose cells are sampled, from `pipeline.mesh.mesh_of`.
    support : RasterZones | Bands | Rings
        Bands, rings or class raster. Set in `model.properties.map_properties`.

    Returns
    -------
    np.ndarray
        Share of each zone in each cell, (n_cells, n_zones). Points outside every zone are left out
        for a class raster only.
    """
    locate, n = zone_locator(support), support.samples
    nz, n_cells = len(support.keys), len(grid.cells)
    labelled = isinstance(support, RasterZones)
    out = np.zeros((n_cells, nz))
    for start in range(0, n_cells, CELLS_PER_BATCH):
        cells = np.arange(start, min(start + CELLS_PER_BATCH, n_cells))
        index, x, y = grid_points(grid, cells, n)
        zone = locate(x, y)
        read = zone >= 0
        counts = np.bincount(
            (index[read] - start) * nz + zone[read], minlength=cells.size * nz
        ).reshape(cells.size, nz)
        totals = (
            counts.sum(axis=1) if labelled else np.bincount(index - start, minlength=cells.size)
        )
        has = totals > 0
        out[cells[has]] = counts[has] / totals[has, None]
    return out


def _vector(grid: Grid, zones: VectorZones) -> np.ndarray:
    """Exact area fraction of each polygon zone inside every cell, normalized by covered area.

    Parameters
    ----------
    grid : Grid
        Mesh whose cells are intersected, from `pipeline.mesh.mesh_of`.
    zones : VectorZones
        Polygon zones. Set in `model.properties.map_properties`.

    Returns
    -------
    np.ndarray
        Share of each zone in the covered area of each cell, (n_cells, n_zones).
    """
    import shapely
    from shapely.strtree import STRtree

    areas = np.zeros((len(grid.cells), len(zones.keys)))
    if zones.geometries.size == 0:
        return areas
    origin = np.floor(np.asarray(grid.centres).min(axis=0) / ORIGIN_STEP_M) * ORIGIN_STEP_M
    vertices = np.asarray(grid.vertices, dtype=float)[:, :2] - origin
    cells = cell_polygons(vertices, geometry(grid).padded, keep_invalid=True)
    parts = shapely.transform(zones.geometries, lambda xy: xy - origin)
    cell_hit, part_hit = STRtree(parts).query(cells)
    shapely.prepare(parts)
    inside = shapely.contains_properly(parts[part_hit], cells[cell_hit])
    shared = np.where(inside, shapely.area(cells)[cell_hit], 0.0)
    rest = np.flatnonzero(~inside)
    cut = rest[shapely.intersects(parts[part_hit[rest]], cells[cell_hit[rest]])]
    shared[cut] = shapely.area(shapely.intersection(cells[cell_hit[cut]], parts[part_hit[cut]]))
    np.add.at(areas, (cell_hit, zones.index[part_hit]), shared)
    covered = areas.sum(axis=1)
    reached = covered > 0.0
    areas[reached] /= covered[reached, None]
    return areas


def zone_fractions(
    grid: Grid, support: Support, sampling: CellSampling = CellSampling()
) -> ZoneFractions:
    """Compute zone shares `(n_cells, n_zones)` of `support` on `grid`.

    Meshes declaring `exact_faces` assign each named cell whole to its engine zone once
    majority agreement reaches `zone_agreement`; otherwise raises MeshError (E302).

    Parameters
    ----------
    grid : Grid
        Mesh that receives the shares, from `pipeline.mesh.mesh_of`.
    support : Support
        Zones to measure on the cells. Set in `model.properties.map_properties`.
    sampling : CellSampling, optional
        How a cell reads the zones, of which only `zone_agreement` is used here. From
        `PropertyValue.sampling`.

    Returns
    -------
    ZoneFractions
        Shares of each zone per cell.

    Raises
    ------
    MeshError
        When the zones of a mesh cut along the zones agree with the support on less than
        `zone_agreement` of the cells (E302).
    """
    keys = support.keys
    vector = isinstance(support, VectorZones)
    values = _vector(grid, support) if vector else _sampled(grid, support)
    source = "vector" if vector else "sampled"
    exact = DECLARATIONS.get(grid.engine, {}).get("exact_faces", False)
    names = grid.zone_names
    if not exact or grid.cell_zone is None or not names or not set(names) <= set(keys):
        return ZoneFractions(keys, values, source, 0)
    column_of_name = np.asarray([keys.index(name) for name in names])
    named = np.flatnonzero(grid.cell_zone >= 0)
    engine_column = column_of_name[np.asarray(grid.cell_zone)[named]]
    covered = values[named].sum(axis=1) > 0.0
    compared = int(np.count_nonzero(covered))
    agree = values[named].argmax(axis=1) == engine_column
    share = float(np.count_nonzero(agree & covered)) / compared if compared else 1.0
    if share < sampling.zone_agreement:
        raise MeshError(
            f"Mesh engine {grid.engine!r} zone agrees with support {support.id!r} on only "
            f"{share:.1%} of cells (< {sampling.zone_agreement:.0%}); rebuild mesh on this support.",
            code="E302",
        )
    whole = values.copy()
    whole[named] = 0.0
    whole[named, engine_column] = 1.0
    return ZoneFractions(keys, whole, source, int(named.size))


# -- options, builders and contacts ------------------------------------------------------


class ZoneOptions(Options):
    """[model.zones.<name>] zones cut by lines or by circles, and the name of each zone.

    `x` and `y` cut bands across the domain and `radii` cuts rings around `centre`. A cut is a
    coordinate or a radius in m, or a share of the extent of the domain as a text ("30 %"); the
    share of a radius is of the largest circle inside the domain.
    """

    choices = ({"x": (), "y": (), "radii": ("centre",)},)
    ties = (needs_one(None, "x", "y", "radii"),)

    x: list[float | str] | None = user(
        None,
        min_length=1,
        unit="m",
        unset="the zones are cut another way",
        examples=[["30 %", "60 %"]],
        description="Eastings of the lines that cut the domain, from west to east: coordinates, or "
        "shares of its width.",
    )
    y: list[float | str] | None = user(
        None,
        min_length=1,
        unit="m",
        unset="the zones are cut another way",
        examples=[["50 %"]],
        description="Northings of the lines that cut the domain, from south to north: coordinates, "
        "or shares of its height.",
    )
    radii: list[float | str] | None = user(
        None,
        min_length=1,
        unit="m",
        unset="the zones are cut another way",
        examples=[["200 m", "500 m"]],
        description="Radii of the circles that cut the domain, from the centre out: lengths, or "
        "shares of the largest circle inside the domain.",
    )
    centre: tuple[float, float] | None = user(
        None,
        unit="m",
        unset="the centre of the domain",
        examples=[[352000.0, 6790000.0]],
        description="Easting and northing of the centre of the circles.",
    )
    names: list[str] = user(
        examples=[["valley", "slope", "plateau"]],
        description="Name of each zone, in the order of the cuts, one more than them.",
    )
    samples: int = expert(
        8,
        ge=2,
        unit="-",
        description="Points along the side of a cell that measure the share of each zone in it. "
        "More of them follow the cuts more closely.",
    )

    @model_validator(mode="after")
    def _one_name_per_zone(self) -> ZoneOptions:
        """The cuts go up, a share is between 0 and 100 %, and each zone has its own name."""
        cuts = self.cuts
        _within((0.0, 1.0), cuts, "the domain")
        if len(self.names) != len(cuts) + 1 or len(set(self.names)) != len(self.names):
            raise ValueError(f"{len(cuts)} cuts make {len(cuts) + 1} zones, give each its own name")
        return self

    @property
    def cuts(self) -> list[float | str]:
        """The cuts as written."""
        return self.x or self.y or self.radii or []


def _within(span: tuple[float, float], cuts: list[float | str], what: str) -> list[float]:
    """The cuts in m, a share (`"30 %"`) read along `span`. They increase, strictly inside it.

    A length is checked against the span only when the span is the one of the domain.

    Parameters
    ----------
    span : tuple[float, float]
        Low and high end of the extent, in m, (0.0, 1.0) when the extent is not known yet. Set in
        `model.supports.ZoneOptions._one_name_per_zone` or `model.supports.build_support`.
    cuts : list[float | str]
        Cuts as written, each a coordinate or radius in m or a share of the extent as a text.
    what : str
        Name of the extent in the refusal message.

    Returns
    -------
    list[float]
        Cuts in m, a share being read along `span`.

    Raises
    ------
    ValueError
        When a cut is outside `span` or the cuts do not increase.
    """
    low, high = span
    found, known = [], span != (0.0, 1.0)
    for cut in cuts:
        share = isinstance(cut, str) and kind_of(parse(cut)[1]) == "fraction"
        value = low + read_si(cut, "fraction") * (high - low) if share else as_length(cut)
        if (share or known) and not low < value < high:
            raise ValueError(f"the cut {cut!r} is outside {what}, from {low:g} to {high:g}")
        found.append((value, share))
    for one, two in pairwise(found):
        # A share and a length compare only once the span of the domain is known.
        if (known or one[1] == two[1]) and one[0] >= two[0]:
            raise ValueError(f"the cuts {cuts} must increase")
    return [value for value, _ in found]


def build_support(
    name: str, options: ZoneOptions, bounds: tuple[float, float, float, float]
) -> Bands | Rings:
    """The bands or the rings of one [model.zones] entry on the domain `(xmin, ymin, xmax, ymax)`.

    Parameters
    ----------
    name : str
        Name of the entry of `[model.zones]`. Set in `model.model.hydraulic_properties` or
        `pipeline.mesh.contacts_of`.
    options : ZoneOptions
        Cuts and zone names of the entry, from `[model.zones]`.
    bounds : tuple[float, float, float, float]
        Extent of the domain (xmin, ymin, xmax, ymax), in m. From `Site.bounds` or set in
        `pipeline.mesh.contacts_of`.

    Returns
    -------
    Bands | Rings
        Bands along x or y, or rings around the centre.

    Raises
    ------
    ConfigError
        When a cut or the centre does not fit the domain (E101).
    """
    xmin, ymin, xmax, ymax = bounds
    try:
        if options.radii is None:
            axis = "x" if options.x is not None else "y"
            span = (xmin, xmax) if axis == "x" else (ymin, ymax)
            cuts = _within(span, options.cuts, "the domain")
            return Bands(name, axis, tuple(cuts), tuple(options.names), options.samples)
        cx, cy = options.centre or (0.5 * (xmin + xmax), 0.5 * (ymin + ymax))
        largest = min(cx - xmin, xmax - cx, cy - ymin, ymax - cy)
        if largest <= 0.0:
            raise ValueError(f"the centre ({cx:g}, {cy:g}) is outside the domain")
        radii = _within((0.0, largest), options.cuts, "the largest circle of the domain")
    except ValueError as error:
        raise ConfigError(f"[model.zones.{name}] {error}, change it", code="E101") from None
    return Rings(name, (cx, cy), tuple(radii), tuple(options.names), options.samples)


def support_contacts(
    support: Bands | Rings,
    bounds: tuple[float, float, float, float],
    numbers: LineNumbers = LineNumbers(),
) -> GeologyLines:
    """The lines between the bands or the rings of a support, on `bounds`.

    Parameters
    ----------
    support : Bands | Rings
        Bands or rings, from `model.supports.build_support`.
    bounds : tuple[float, float, float, float]
        Extent of the domain (xmin, ymin, xmax, ymax), in m. Set in `pipeline.mesh.contacts_of`.
    numbers : LineNumbers, optional
        Numbers of the line drawing, from `[mesh.lines]`.

    Returns
    -------
    GeologyLines
        Lines where two zones meet.
    """
    if isinstance(support, Bands):
        return contact_lines(
            band_zones(support.axis, support.cuts, support.keys, bounds, relative=False),
            numbers=numbers,
        )
    return contact_lines(
        ring_zones(
            support.cuts,
            support.keys,
            bounds,
            centre=support.centre,
            relative=False,
            circle_segments=numbers.circle_segments,
        ),
        numbers=numbers,
    )


def vector_contacts(zones: VectorZones, numbers: LineNumbers = LineNumbers()) -> GeologyLines:
    """The shared edges between the polygons of a vector geology map, noded on the map grid.

    Parameters
    ----------
    zones : VectorZones
        Polygon zones of a geology map, from `model.supports.geology_zones`.
    numbers : LineNumbers, optional
        Numbers of the line drawing, from `[mesh.lines]`.

    Returns
    -------
    GeologyLines
        Shared edges between the polygons, snapped to the `map_grid` of `numbers`.
    """
    keys = [zones.keys[i] for i in zones.index]
    return contact_lines(
        zip(keys, zones.geometries, strict=True), grid=numbers.map_grid, numbers=numbers
    )
