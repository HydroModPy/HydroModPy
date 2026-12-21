"""Spatial supports: domain zone partitions and area fractions per mesh cell.

A support divides the model extent into named zones via axis bands, concentric rings,
catchment zones, or raster/polygon geology maps. `zone_fractions` computes the share of each
zone inside every cell of a grid:
- meshes conforming to zone boundaries (`exact_faces`) assign each cell whole to its engine
  zone once majority agreement reaches `CELL_ZONE_AGREEMENT`;
- polygon supports (`VectorZones`) compute exact cell-polygon intersection areas;
- bands, rings, and class rasters sample each cell on a uniform midpoint lattice.

Coordinates are shifted to a kilometre-rounded origin before geometric overlays to preserve
floating-point precision in projected CRS. Lengths are in metres.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from functools import cache
from typing import Annotated, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator

from hydromodpy.data.geology import classes_of
from hydromodpy.data.source import Loaded
from hydromodpy.errors import ConfigError, MeshError
from hydromodpy.grid import Grid, cell_polygons, cell_type, geometry
from hydromodpy.mesh.inputs import MAP_GRID_M, GeologyLines
from hydromodpy.mesh.linework import band_zones, contact_lines, ring_zones
from hydromodpy.mesh.quality import DECLARATIONS
from hydromodpy.units import as_length

CELL_ZONE_AGREEMENT = 0.99  # min cell share where engine zone must match majority support zone
ORIGIN_STEP_M = 1000.0  # km-rounded origin shift for numerically stable polygon overlays
CELLS_PER_BATCH = 4096  # cells evaluated per batch during midpoint lattice sampling


@dataclass(frozen=True)
class Bands:
    """Axis-aligned bands: zone i spans [cuts[i - 1], cuts[i]), cut boundaries go up."""

    id: str
    axis: str
    cuts: tuple[float, ...]  # m
    keys: tuple[str, ...]
    samples: int


@dataclass(frozen=True)
class Rings:
    """Concentric rings around `centre` (m): zone i spans radii [cuts[i - 1], cuts[i])."""

    id: str
    centre: tuple[float, float]  # m
    cuts: tuple[float, ...]  # radii, m
    keys: tuple[str, ...]
    samples: int


@dataclass(frozen=True)
class RasterZones:
    """Zones from a 2D integer class raster (row 0 at north, 0 = no zone)."""

    id: str
    codes: np.ndarray
    to_zone: dict[int, str]
    transform: tuple[float, float, float, float, float, float]
    samples: int = 8

    @property
    def keys(self) -> tuple[str, ...]:
        """Unique zone labels ordered by ascending raster class code."""
        return tuple(dict.fromkeys(self.to_zone[code] for code in sorted(self.to_zone)))


@dataclass(frozen=True)
class VectorZones:
    """Zones from polygon geometries; `index` maps each polygon part to `keys`."""

    id: str
    geometries: np.ndarray
    index: np.ndarray
    keys: tuple[str, ...]


Support = Bands | Rings | RasterZones | VectorZones


@dataclass(frozen=True)
class ZoneFractions:
    """Zone shares per cell: `values` has shape (n_cells, n_zones) in `keys` order."""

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
    samples: int = 8,
) -> RasterZones:
    """Build a `RasterZones` support from a 2D class array and positive code-to-label map."""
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
    """Build a `VectorZones` support, repairing invalid polygons, clipping, and exploding multipolygons."""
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
    """The zones of the geology map the data step loaded, None without one."""
    if geology is None:
        return None
    if geology.features is not None and not geology.features.empty:
        labels = geology.features["zone_key"]
        keys = tuple(sorted(set(labels)))
        return vector_zones("geology", geology.features.geometry, labels, keys)
    if geology.rasters:
        raster = geology.rasters[0]
        return raster_zones("geology", raster.values, classes_of(raster), raster.transform)
    return None


def zone_locator(support: Support) -> Callable[[np.ndarray, np.ndarray], np.ndarray]:
    """Return a vectorized point locator `(x, y) -> zone index` (-1 outside any zone)."""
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
    """Bilinear weights (n^2, 4) of an n x n midpoint lattice over a quadrilateral."""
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
    """Barycentric weights of an n x n midpoint lattice clipped inside a triangle."""
    n = max(2, int(n))
    u = (np.arange(n, dtype=float) + 0.5) / float(n)
    uu, vv = np.meshgrid(u, u, indexing="xy")
    inside = (uu + vv) < 1.0
    uu, vv = uu[inside], vv[inside]
    return np.column_stack((1.0 - uu - vv, uu, vv))


def _polygon_points(verts: np.ndarray, n: int) -> tuple[np.ndarray, np.ndarray]:
    """Sample a convex polygon by fanning triangles from vertex 0 with density ~ sqrt(area)."""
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
    """Sample points for `cells`: returns `(cell_index, x, y)` flat arrays in metres."""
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
    """Fraction of each zone among the sampled points of every cell."""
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
    """Exact area fraction of each polygon zone inside every cell, normalized by covered area."""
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


def zone_fractions(grid: Grid, support: Support) -> ZoneFractions:
    """Compute zone shares `(n_cells, n_zones)` of `support` on `grid`.

    Meshes declaring `exact_faces` assign each named cell whole to its engine zone once
    majority agreement reaches `CELL_ZONE_AGREEMENT`; otherwise raises MeshError (E302).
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
    if share < CELL_ZONE_AGREEMENT:
        raise MeshError(
            f"Mesh engine {grid.engine!r} zone agrees with support {support.id!r} on only "
            f"{share:.1%} of cells (< {CELL_ZONE_AGREEMENT:.0%}); rebuild mesh on this support.",
            code="E302",
        )
    whole = values.copy()
    whole[named] = 0.0
    whole[named, engine_column] = 1.0
    return ZoneFractions(keys, whole, source, int(named.size))


# -- options, builders and contacts ------------------------------------------------------


def _cuts(values: list, mode: str, key: str, kind: str) -> list[float]:
    out = []
    for index, raw in enumerate(values):
        if mode == "relative":
            cut = float(raw)
            if not 0.0 < cut < 1.0:
                raise ValueError(f"Relative {kind} {key} must lie in (0, 1).")
        else:
            try:
                cut = as_length(raw)
            except ValueError as error:
                raise ValueError(f"domain.supports.{key}[{index}]: {error}") from error
            if not cut > 0.0:
                raise ValueError(f"Absolute {kind} {key} must be > 0.")
        out.append(cut)
    return out


def _check_cuts(cuts: list[float], labels: list[str], key: str) -> None:
    if cuts != sorted(cuts) or len(set(cuts)) != len(cuts):
        raise ValueError(
            f"domain.supports.<id>.{key} must be strictly increasing without duplicates."
        )
    if any(not label.strip() for label in labels):
        raise ValueError("domain.supports.<id>.labels cannot contain empty values.")
    if len(labels) != len(cuts) + 1:
        raise ValueError(f"domain.supports.<id>.labels must have length len({key}) + 1.")
    if len({label.strip() for label in labels}) != len(labels):
        raise ValueError("domain.supports.<id>.labels cannot contain duplicates.")


class BandsOptions(BaseModel):
    """[domain.supports.<id>] axis-aligned zone bands."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["generated_bands"]
    axis: Literal["x", "y"] = "x"
    coordinate_mode: Literal["relative", "absolute"] = "relative"
    breaks: list[float | str] = Field(default_factory=list)
    labels: list[str] = Field(default_factory=list)
    default_cell_samples_per_axis: int = Field(8, ge=2)

    @model_validator(mode="after")
    def _coherent(self) -> BandsOptions:
        _check_cuts(
            _cuts(self.breaks, self.coordinate_mode, "breaks", "generated_bands"),
            self.labels,
            "breaks",
        )
        return self


class RingsOptions(BaseModel):
    """[domain.supports.<id>] concentric zone rings around a centre."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["generated_rings"]
    coordinate_mode: Literal["relative", "absolute"] = "relative"
    radii: list[float | str] = Field(default_factory=list)
    labels: list[str] = Field(default_factory=list)
    center_x: float | None = Field(None, description="Centre easting, m.")
    center_y: float | None = Field(None, description="Centre northing, m.")
    default_cell_samples_per_axis: int = Field(8, ge=2)

    @model_validator(mode="after")
    def _coherent(self) -> RingsOptions:
        _check_cuts(
            _cuts(self.radii, self.coordinate_mode, "radii", "generated_rings"),
            self.labels,
            "radii",
        )
        return self


class CatchmentZonesOptions(BaseModel):
    """[domain.supports.<id>] zones from the geographic catchment step."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["catchment_zones"]
    source_zone_id: str = Field("catchment", min_length=1)
    default_cell_samples_per_axis: int = Field(8, ge=2)


class GeologyOptions(BaseModel):
    """[domain.supports.<id>] classes of `[data.geology]`."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["geology"]


SupportOptions = Annotated[
    BandsOptions | RingsOptions | CatchmentZonesOptions | GeologyOptions,
    Field(discriminator="kind"),
]


def build_support(
    sid: str,
    options: BandsOptions | RingsOptions | CatchmentZonesOptions | GeologyOptions,
    bounds: tuple[float, float, float, float],
    zones: Mapping[str, RasterZones | VectorZones] | None = None,
) -> Support:
    """Resolve one `[domain.supports.<id>]` entry on DEM `bounds = (xmin, ymin, xmax, ymax)`."""
    xmin, ymin, xmax, ymax = bounds
    if isinstance(options, BandsOptions):
        low, high = (xmin, xmax) if options.axis == "x" else (ymin, ymax)
        cuts = _cuts(options.breaks, options.coordinate_mode, "breaks", "generated_bands")
        if options.coordinate_mode == "relative":
            cuts = [low + c * (high - low) for c in cuts]
        if any(c <= low or c >= high for c in cuts):
            raise ConfigError(
                f"Band breaks must lie strictly inside {options.axis} extent ({low}, {high}).",
                code="E101",
            )
        labels = tuple(label.strip() for label in options.labels)
        return Bands(sid, options.axis, tuple(cuts), labels, options.default_cell_samples_per_axis)
    if isinstance(options, RingsOptions):
        cx = 0.5 * (xmin + xmax) if options.center_x is None else float(options.center_x)
        cy = 0.5 * (ymin + ymax) if options.center_y is None else float(options.center_y)
        largest = min(cx - xmin, xmax - cx, cy - ymin, ymax - cy)
        if largest <= 0.0:
            raise ConfigError(
                "Ring centre must lie strictly inside the domain extent.", code="E101"
            )
        radii = _cuts(options.radii, options.coordinate_mode, "radii", "generated_rings")
        if options.coordinate_mode == "relative":
            radii = [r * largest for r in radii]
        if any(r >= largest for r in radii):
            raise ConfigError(
                "Ring radii must lie strictly inside the largest inscribed circle.", code="E101"
            )
        labels = tuple(label.strip() for label in options.labels)
        return Rings(sid, (cx, cy), tuple(radii), labels, options.default_cell_samples_per_axis)
    name = options.source_zone_id if isinstance(options, CatchmentZonesOptions) else "geology"
    found = (zones or {}).get(name)
    if found is None:
        if name == "geology":
            raise ConfigError(
                f"[domain.supports.{sid}] requires [data.geology] listed in data.types.",
                code="E102",
            )
        raise ConfigError(f"Catchment support {sid!r} requires domain zone {name!r}.", code="E102")
    if isinstance(options, CatchmentZonesOptions):
        found = replace(found, samples=options.default_cell_samples_per_axis)
    return replace(found, id=sid)


def support_contacts(
    options: BandsOptions | RingsOptions | CatchmentZonesOptions | GeologyOptions,
    bounds: tuple[float, float, float, float],
) -> GeologyLines | None:
    """Zone contact lines for bands or rings on `bounds`, or None for external supports."""
    if isinstance(options, BandsOptions):
        breaks = _cuts(options.breaks, options.coordinate_mode, "breaks", "generated_bands")
        zones = band_zones(
            options.axis,
            breaks,
            [label.strip() for label in options.labels],
            bounds,
            relative=options.coordinate_mode == "relative",
        )
    elif isinstance(options, RingsOptions):
        radii = _cuts(options.radii, options.coordinate_mode, "radii", "generated_rings")
        zones = ring_zones(
            radii,
            [label.strip() for label in options.labels],
            bounds,
            centre=(options.center_x, options.center_y),
            relative=options.coordinate_mode == "relative",
        )
    else:
        return None
    return contact_lines(zones)


def vector_contacts(zones: VectorZones) -> GeologyLines:
    """The shared edges between the polygons of a vector geology map, noded on the map grid."""
    keys = [zones.keys[i] for i in zones.index]
    return contact_lines(zip(keys, zones.geometries, strict=True), grid=MAP_GRID_M)
