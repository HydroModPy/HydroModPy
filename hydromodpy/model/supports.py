"""Spatial supports: the zones a parameter varies on, and the share of each zone in each cell.

A support cuts the domain into named zones: bands along an axis, rings around a point, the
zones of the catchment, or the classes of a geology map. `zone_fractions` gives the share of
each zone in each cell of a grid. The mesh engine zone is trusted when the engine cuts along
its lines, else the exact area of a vector zone is used, else the cell is sampled on a lattice.
`support_contacts` gives the lines between the zones, which a mesh that follows them needs.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from functools import cache
from typing import Annotated, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator

from hydromodpy.errors import ConfigError, MeshError
from hydromodpy.grid import Grid, cell_polygons, cell_type, geometry
from hydromodpy.mesh.linework import band_zones, contact_lines, ring_zones
from hydromodpy.mesh.plan import MAP_GRID_M, GeologyLines
from hydromodpy.mesh.quality import DECLARATIONS
from hydromodpy.units import as_length

CELL_ZONE_AGREEMENT = 0.99
"""Smallest share of cells on which the engine zone must be the majority zone."""

ORIGIN_STEP_M = 1000.0
"""Coordinates are shifted to an origin rounded to the km before any overlay."""


# -- options ---------------------------------------------------------------------------


def _cuts(values: list, mode: str, key: str, kind: str) -> list[float]:
    """The cuts of a bands or rings table: shares in ]0, 1[ when relative, else lengths in m."""
    out = []
    for index, raw in enumerate(values):
        if mode == "relative":
            cut = float(raw)
            if not 0.0 < cut < 1.0:
                raise ValueError(f"Relative {kind} {key} must lie strictly between 0 and 1.")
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
    if cuts != sorted(cuts):
        raise ValueError(f"domain.supports.<id>.{key} must be strictly increasing.")
    if len(set(cuts)) != len(cuts):
        raise ValueError(f"domain.supports.<id>.{key} cannot contain duplicates.")
    if any(not label.strip() for label in labels):
        raise ValueError("domain.supports.<id>.labels cannot contain empty values.")
    if len(labels) != len(cuts) + 1:
        raise ValueError(f"domain.supports.<id>.labels length must be len({key}) + 1.")
    if len({label.strip() for label in labels}) != len(labels):
        raise ValueError("domain.supports.<id>.labels cannot contain duplicates.")


class BandsOptions(BaseModel):
    """[domain.supports.<id>] bands cut along one axis."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["generated_bands"]
    axis: Literal["x", "y"] = Field("x", description="Axis the bands are cut along.")
    coordinate_mode: Literal["relative", "absolute"] = Field(
        "relative", description="Breaks as shares of the domain in ]0, 1[, or as lengths in m."
    )
    breaks: list[float | str] = Field(
        default_factory=list, description="Ordered breaks between consecutive bands."
    )
    labels: list[str] = Field(
        default_factory=list, description="Ordered band labels, one more than breaks."
    )
    default_cell_samples_per_axis: int = Field(
        8, ge=2, description="Sample points per cell axis when the zones are read on a lattice."
    )

    @model_validator(mode="after")
    def _coherent(self) -> BandsOptions:
        _check_cuts(
            _cuts(self.breaks, self.coordinate_mode, "breaks", "generated_bands"),
            self.labels,
            "breaks",
        )
        return self


class RingsOptions(BaseModel):
    """[domain.supports.<id>] concentric rings around one point."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["generated_rings"]
    coordinate_mode: Literal["relative", "absolute"] = Field(
        "relative",
        description="Radii as shares of the largest inscribed circle in ]0, 1[, or lengths in m.",
    )
    radii: list[float | str] = Field(default_factory=list, description="Ordered ring radii.")
    labels: list[str] = Field(
        default_factory=list, description="Ordered ring labels, one more than radii."
    )
    center_x: float | None = Field(
        None, description="x of the centre in m, the domain middle if unset."
    )
    center_y: float | None = Field(
        None, description="y of the centre in m, the domain middle if unset."
    )
    default_cell_samples_per_axis: int = Field(
        8, ge=2, description="Sample points per cell axis when the zones are read on a lattice."
    )

    @model_validator(mode="after")
    def _coherent(self) -> RingsOptions:
        _check_cuts(
            _cuts(self.radii, self.coordinate_mode, "radii", "generated_rings"),
            self.labels,
            "radii",
        )
        return self


class CatchmentZonesOptions(BaseModel):
    """[domain.supports.<id>] the zones of the catchment, from the geographic step."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["catchment_zones"]
    source_zone_id: str = Field("catchment", min_length=1, description="Domain zone to read.")
    default_cell_samples_per_axis: int = Field(
        8, ge=2, description="Sample points per cell axis when the zones are read on a lattice."
    )


class GeologyOptions(BaseModel):
    """[domain.supports.<id>] the classes of the geology map of [data.geology]."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["geology"]


SupportOptions = Annotated[
    BandsOptions | RingsOptions | CatchmentZonesOptions | GeologyOptions,
    Field(discriminator="kind"),
]
"""One entry of `[domain.supports]`, told by its `kind`."""


# -- supports ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Bands:
    """Zones along one axis: zone i lies between cuts i - 1 and i, a point on a cut goes up."""

    id: str
    axis: str
    cuts: tuple[float, ...]  # m
    keys: tuple[str, ...]
    samples: int


@dataclass(frozen=True)
class Rings:
    """Zones around a centre: zone i lies between radii i - 1 and i."""

    id: str
    centre: tuple[float, float]  # m
    cuts: tuple[float, ...]  # radii, m
    keys: tuple[str, ...]
    samples: int


@dataclass(frozen=True)
class RasterZones:
    """Zones read from a class raster. `codes` is (rows, cols), 0 is no zone, row 0 is north."""

    id: str
    codes: np.ndarray
    to_zone: dict[int, str]
    transform: tuple[float, float, float, float, float, float]
    samples: int = 8
    batch: bool = False  # quadrilaterals sampled as a batch, as the geology map is

    @property
    def keys(self) -> tuple[str, ...]:
        """Zone keys by increasing code, a label shared by two codes listed once."""
        return tuple(dict.fromkeys(self.to_zone[code] for code in sorted(self.to_zone)))


@dataclass(frozen=True)
class VectorZones:
    """Zones given as polygons: one row per polygon part, `index` points into `keys`."""

    id: str
    geometries: np.ndarray
    index: np.ndarray
    keys: tuple[str, ...]


Support = Bands | Rings | RasterZones | VectorZones


def raster_zones(
    sid: str,
    codes: np.ndarray,
    to_zone: Mapping[int, str],
    transform: tuple,
    *,
    samples: int = 8,
    batch: bool = False,
) -> RasterZones:
    """Zones of a class raster. Codes are positive, 0 means no zone, labels are not empty."""
    codes = np.asarray(codes, dtype=np.int32)
    table = {int(code): str(label).strip() for code, label in to_zone.items()}
    if codes.ndim != 2 or codes.size == 0:
        raise ConfigError(
            f"support '{sid}': the class raster must be a 2D array. Check the map", code="E101"
        )
    if not table or any(code <= 0 or not label for code, label in table.items()):
        raise ConfigError(
            f"support '{sid}': class codes must be positive and labels not empty. Check the map",
            code="E101",
        )
    return RasterZones(sid, codes, table, tuple(transform), max(2, int(samples)), batch)


def vector_zones(
    sid: str,
    geometries,
    labels,
    keys: tuple[str, ...],
    clip: tuple[float, float, float, float] | None = None,
) -> VectorZones:
    """Zones given as polygons, each (multi)polygon split in parts and cut to `clip` if given.

    An invalid polygon is made valid first, so the exact cut does not stop on it.
    """
    import shapely
    from shapely.strtree import STRtree

    position = {key: index for index, key in enumerate(keys)}
    source = np.asarray(list(geometries), dtype=object)
    invalid = ~shapely.lib.is_valid(source)  # no warnings.catch_warnings, rule 15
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


def build_support(
    sid: str,
    options: BandsOptions | RingsOptions | CatchmentZonesOptions | GeologyOptions,
    bounds: tuple[float, float, float, float],
    zones: Mapping[str, RasterZones | VectorZones] | None = None,
) -> Support:
    """The support of one `[domain.supports.<id>]` entry on a domain of `bounds`.

    `bounds` is (xmin, ymin, xmax, ymax) of the DEM raster. `zones` holds the zones the
    run loaded, by name: the domain zone `source_zone_id` of a catchment support, and
    `"geology"` for a geology support.
    """
    xmin, ymin, xmax, ymax = bounds
    if isinstance(options, BandsOptions):
        low, high = (xmin, xmax) if options.axis == "x" else (ymin, ymax)
        cuts = _cuts(options.breaks, options.coordinate_mode, "breaks", "generated_bands")
        if options.coordinate_mode == "relative":
            cuts = [low + c * (high - low) for c in cuts]
        if any(c <= low or c >= high for c in cuts):
            raise ConfigError(
                f"Generated bands breaks must lie strictly inside the domain {options.axis} "
                f"extent ({low}, {high}). Move the breaks",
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
                "Generated rings center must lie strictly inside the domain extent. "
                "Move center_x and center_y",
                code="E101",
            )
        radii = _cuts(options.radii, options.coordinate_mode, "radii", "generated_rings")
        if options.coordinate_mode == "relative":
            radii = [r * largest for r in radii]
        if any(r >= largest for r in radii):
            raise ConfigError(
                "Generated rings radii must lie strictly inside the largest inscribed circle "
                "around the chosen center. Reduce the radii",
                code="E101",
            )
        labels = tuple(label.strip() for label in options.labels)
        return Rings(sid, (cx, cy), tuple(radii), labels, options.default_cell_samples_per_axis)
    name = options.source_zone_id if isinstance(options, CatchmentZonesOptions) else "geology"
    found = (zones or {}).get(name)
    if found is None:
        if name == "geology":
            raise ConfigError(
                f"[domain.supports.{sid}] kind = 'geology' reads the geology data, and none was "
                "loaded. Declare [data.geology] with a source that covers the domain, and list "
                "'geology' in data.types so a failed load stops the run",
                code="E102",
            )
        raise ConfigError(f"Catchment support '{sid}' requires domain zone '{name}'.", code="E102")
    if isinstance(options, CatchmentZonesOptions):
        found = replace(found, samples=options.default_cell_samples_per_axis)
    return replace(found, id=sid)


def zone_locator(support: Support) -> Callable[[np.ndarray, np.ndarray], np.ndarray]:
    """A function (x, y) -> index into `support.keys` of the zone of each point, -1 for none."""
    if isinstance(support, Bands):
        cuts = np.asarray(support.cuts, dtype=float)
        return lambda x, y: np.searchsorted(cuts, x if support.axis == "x" else y, side="right")
    if isinstance(support, Rings):
        cuts, (cx, cy) = np.asarray(support.cuts, dtype=float), support.centre
        return lambda x, y: np.searchsorted(
            cuts, np.sqrt((x - cx) ** 2 + (y - cy) ** 2), side="right"
        )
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
    raise ConfigError(f"support '{support.id}' holds polygons, which are not sampled", code="E101")


# -- sample points of a cell -------------------------------------------------------------


@cache
def quad_weights(n: int) -> np.ndarray:
    """Barycentric weights of an n x n midpoint lattice over a quadrilateral."""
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
    """Barycentric weights of an n x n midpoint lattice kept inside a triangle."""
    n = max(2, int(n))
    u = (np.arange(n, dtype=float) + 0.5) / float(n)
    uu, vv = np.meshgrid(u, u, indexing="xy")
    inside = (uu + vv) < 1.0
    uu, vv = uu[inside], vv[inside]
    return np.column_stack((1.0 - uu - vv, uu, vv))


def quad_points(vertices: np.ndarray, n: int) -> tuple[np.ndarray, np.ndarray]:
    """Sample points of many quadrilaterals at once, shape (cells, points).

    Summed term by term, so the last bit differs from the one-cell matrix product.
    """
    w = quad_weights(n)
    v = np.asarray(vertices, dtype=float)

    def along(axis: int) -> np.ndarray:
        return (
            w[:, 0][None, :] * v[:, 0, axis : axis + 1]
            + w[:, 1][None, :] * v[:, 1, axis : axis + 1]
            + w[:, 2][None, :] * v[:, 2, axis : axis + 1]
            + w[:, 3][None, :] * v[:, 3, axis : axis + 1]
        )

    return along(0), along(1)


def _triangle_points(verts: np.ndarray, n: int) -> tuple[np.ndarray, np.ndarray]:
    w = triangle_weights(n)
    return w @ verts[:, 0], w @ verts[:, 1]


def _polygon_points(verts: np.ndarray, n: int) -> tuple[np.ndarray, np.ndarray]:
    """A convex polygon fanned from its first vertex, each triangle sampled by its area."""
    k = verts.shape[0]
    if k < 3:
        return verts[:, 0].copy(), verts[:, 1].copy()
    a = verts[0]
    areas = np.empty(k - 2)
    for i in range(1, k - 1):
        b, c = verts[i], verts[i + 1]
        areas[i - 1] = 0.5 * abs((b[0] - a[0]) * (c[1] - a[1]) - (c[0] - a[0]) * (b[1] - a[1]))
    largest = float(areas.max())
    centroid = verts.mean(axis=0)
    if largest <= 0.0:
        return np.asarray([centroid[0]]), np.asarray([centroid[1]])
    xs, ys = [], []
    for i, area in enumerate(areas):
        if area <= 0.0:
            continue
        n_i = max(2, int(round(n * float(np.sqrt(area / largest)))))
        x, y = _triangle_points(np.array([a, verts[i + 1], verts[i + 2]], dtype=float), n_i)
        xs.append(x)
        ys.append(y)
    if not xs:
        return np.asarray([centroid[0]]), np.asarray([centroid[1]])
    return np.concatenate(xs), np.concatenate(ys)


def cell_kind(grid: Grid) -> str:
    """`triangle`, `quadrilateral` or `polygon`: one kind for the whole mesh, as the v2 read it."""
    return "polygon" if grid.engine == "voronoi" else cell_type(grid)


def cell_vertices(grid: Grid, cell: int) -> np.ndarray:
    """The (k, 2) corners of one cell, in the order of the cell."""
    row = np.asarray(grid.cells[cell])
    return np.asarray(grid.vertices, dtype=float)[row[row >= 0], :2]


def sample_points(grid: Grid, cell: int, n: int) -> tuple[np.ndarray, np.ndarray]:
    """The sample points of one cell: a midpoint lattice, or a fan for a polygon."""
    verts, kind = cell_vertices(grid, cell), cell_kind(grid)
    if kind == "quadrilateral":
        w = quad_weights(n)
        return w @ verts[:, 0], w @ verts[:, 1]
    return _triangle_points(verts, n) if kind == "triangle" else _polygon_points(verts, n)


def grid_points(grid: Grid, cells: np.ndarray, n: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Sample points of `cells` (indices): the cell of each point, then x and y.

    Quadrilaterals take the batch path, the other cells one at a time.
    """
    if cell_kind(grid) == "quadrilateral":
        rows = np.asarray(grid.cells)[cells][:, :4]
        x, y = quad_points(np.asarray(grid.vertices, dtype=float)[rows][..., :2], n)
        return np.repeat(cells, x.shape[1]), x.reshape(-1), y.reshape(-1)
    parts = [sample_points(grid, int(cell), n) for cell in cells]
    index = np.concatenate([np.full(p[0].size, c) for p, c in zip(parts, cells, strict=True)])
    return index, np.concatenate([p[0] for p in parts]), np.concatenate([p[1] for p in parts])


# -- zone fractions ---------------------------------------------------------------------


@dataclass(frozen=True)
class ZoneFractions:
    """The share of each zone in each cell. `values` is (n_cells, n_zones) in `keys` order."""

    keys: tuple[str, ...]
    values: np.ndarray
    source: Literal["vector", "sampled"]
    n_engine_cells: int


def _sampled(grid: Grid, support: RasterZones | Bands | Rings) -> np.ndarray:
    """Share of each zone among the sample points of each cell."""
    locate, n = zone_locator(support), support.samples
    nz, n_cells = len(support.keys), len(grid.cells)
    labelled = isinstance(support, RasterZones)
    out = np.zeros((n_cells, nz))
    if isinstance(support, RasterZones) and support.batch and cell_kind(grid) == "quadrilateral":
        for start in range(0, n_cells, 4096):
            cells = np.arange(start, min(start + 4096, n_cells))
            index, x, y = grid_points(grid, cells, n)
            zone = locate(x, y)
            read = zone >= 0
            counts = np.bincount(
                (index[read] - start) * nz + zone[read], minlength=cells.size * nz
            ).reshape(cells.size, nz)
            held = counts.sum(axis=1)
            has = held > 0
            out[cells[has]] = counts[has] / held[has, None]
        return out
    for cell in range(n_cells):
        x, y = sample_points(grid, cell, n)
        zone = locate(x, y)
        read = zone >= 0
        total = max(int(read.sum()) if labelled else zone.size, 1)
        out[cell] = np.bincount(zone[read], minlength=nz) / float(total)
    return out


def _vector(grid: Grid, zones: VectorZones) -> np.ndarray:
    """Exact area of each zone in each cell, over the area the zones cover."""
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
    """The share of each zone of `support` in each cell of `grid`.

    A mesh engine that cuts along its lines gives each cell its zone whole, when that zone is
    the majority zone of the support on at least 99 % of the cells it names. Else polygon
    zones use exact areas and the other supports a sampled lattice.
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
    agree = values[named].argmax(axis=1) == engine_column
    compared = int(np.count_nonzero(covered))
    share = float(np.count_nonzero(agree & covered)) / compared if compared else 1.0
    if share < CELL_ZONE_AGREEMENT:
        raise MeshError(
            f"The mesh engine '{grid.engine}' gives its zone to {named.size} cell(s), but that "
            f"zone is the majority zone of spatial support '{support.id}' on only {share:.1%} of "
            f"them (at least {CELL_ZONE_AGREEMENT:.0%} expected). The mesh was not built on this "
            "map: mesh the domain with the geology the parameters read",
            code="E302",
        )
    whole = values.copy()
    whole[named] = 0.0
    whole[named, engine_column] = 1.0
    return ZoneFractions(keys, whole, source, int(named.size))


# -- contacts ------------------------------------------------------------------------------


def support_contacts(
    options: BandsOptions | RingsOptions | CatchmentZonesOptions | GeologyOptions,
    bounds: tuple[float, float, float, float],
) -> GeologyLines | None:
    """The lines between the zones of a bands or rings support on `bounds`, else None.

    A relative cut is read as `build_support` reads it, so a mesh that follows the contacts
    names the zones the flow parameters read. `bounds` is (xmin, ymin, xmax, ymax) of the DEM.
    """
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
    """The lines between the zones of a vector geology map, rounded on the grid of the map."""
    keys = [zones.keys[i] for i in zones.index]
    return contact_lines(zip(keys, zones.geometries, strict=True), grid=MAP_GRID_M)
