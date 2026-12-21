"""What a mesh engine receives: the domain, the DEM grid, the line families and the sizes.

`MeshInputs` is what the pipeline hands to the planner: plain geometries read by the
terrain and data steps. `plan(options, inputs)` turns them into a `MeshPlan`, the
only argument a mesh engine reads besides its options: `ENGINES[name](options, plan)`.
The planner is the v2 `mesh/planning` folder, written as functions: the line families,
the cleanup of the geometry, the smoothing of the catchment outline, the size field and
the resampling of the lines at the local size.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Literal

import numpy as np

from hydromodpy.errors import ConfigError, MeshError
from hydromodpy.mesh.options import MeshOptions

RIVERS = "rivers"
BARRIERS = "barriers"
FAMILY_NAMES = ("rivers", "geology", "lakes", "barriers", "watershed_boundary")
"""The five line families of the v2, in its order."""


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
    """Target cell size in metres at each pixel centre of `grid`, row 0 at the north."""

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
    """One family of lines and what the engine does with it.

    `intent = "cell"`: the cells along a line form ordered chains (rivers).
    `intent = "face"`: mesh faces follow the line (contacts, lake shores, barriers).
    `zone_left` and `zone_right` name the zone on each side of each oriented line.
    `closed` says the lines are rings (lake shores, catchment boundary).
    """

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
    """Geometries the planner reads, in the CRS of the project. Wired by the pipeline.

    `domain` is the model domain (DEM box, watershed or buffered watershed, or the
    rectangle of a synthetic site). `catchment` is the watershed polygon. The lines
    and polygons come from the terrain step (rivers), the data step (lakes, geology)
    and the model sections (cutoff walls, flow barriers). `zones` holds refinement
    zones already turned into regions by `sizing.py`.
    """

    domain: object  # shapely Polygon
    grid: RasterGrid
    catchment: object | None = None  # shapely Polygon
    rivers: tuple = ()  # LineStrings, upstream to downstream, from the traced network
    lakes: tuple = ()  # (lake id, Polygon)
    cutoff_walls: tuple = ()  # (wall id, LineString)
    barriers: tuple = ()  # (barrier id, LineString)
    geology: object | None = None  # GeoDataFrame of zone polygons, for contact lines
    zones: tuple = ()  # refinement regions of sizing.py
    lake_structures: tuple = ()  # size rules of sizing.py for lake refinement
    triangulation: Triangulation | None = None
    dem: np.ndarray | None = None  # DEM on `grid`, for the height above the streams


@dataclass(frozen=True)
class MeshPlan:
    """What a mesh engine reads: the v2 MeshRequest without its hash."""

    domain: object  # shapely Polygon, valid, area > 0
    grid: RasterGrid
    nominal_size: float  # metres
    lines: tuple[LineFamily, ...] = ()  # sorted by name
    size_field: SizeField | None = None
    seed: int = 0
    triangulation: Triangulation | None = None
    catchment: object | None = None  # shapely Polygon, for the lumped engine
    notes: tuple[str, ...] = ()


# -- the DEM grid ----------------------------------------------------------------


def pixel_size(grid: RasterGrid) -> float:
    """The DEM pixel size in metres: the larger step, so no cell is finer than a pixel."""
    return max(grid.dx, grid.dy)


def grid_transform(grid: RasterGrid):
    """The affine transform of the grid, row 0 north, as rasterio reads it."""
    from rasterio.transform import Affine

    return Affine(grid.dx, 0.0, grid.xmin, 0.0, -grid.dy, grid.ymax)


# -- constants of the planner ----------------------------------------------------

GRADED = frozenset({"triangle", "voronoi"})  # engines that grade their cells on a size field
LUMPED = frozenset(
    {"catchment"}
)  # engines that mesh the catchment as one cell, all families ignored

CLEANUP_PIXEL_SHARE = 0.1  # cleanup tolerance as a share of the DEM pixel
STUB_TOLERANCES = 2.0  # a line end running longer than this many tolerances along another is cut
OUTLINE_CUT_SHARE = 0.5  # a corner of a step is cut at this share of the pixel
OUTLINE_SIMPLIFY_SHARE = 0.5  # Douglas-Peucker tolerance after the cut, in pixels
STAIR_EDGE_SHARE = 2.0  # a corner with an edge this short (pixels) is a step, else a shape corner
MIN_SEGMENT_SHARE = 0.8  # shortest segment between two fixed nodes, in local cells
KINK_TURN_RAD = math.radians(20.0)  # a barrier vertex turning more than this is a fixed node
KINK_MIN_SHARE = 0.5  # ... unless a segment beside it is under this share of the finest size
RIVER_STUB_SHARE = 0.25  # share of a short river part cut back at a lake end
RIVER_MARGIN_SHARE = 0.5  # distance of a river to a lake outline, in river cells
MAP_GRID_M = 1.0e-3  # grid on which the contacts of a vector geology map are noded, in m


# -- the rules of [mesh] ---------------------------------------------------------


def _refuse(message: str) -> ConfigError:
    return ConfigError(message, code="E101")


def check(options: MeshOptions) -> None:
    """Refuse a table, a size or a key that the chosen engine never reads."""
    engine = options.engine
    if 0.0 < options.gap_cells < 1.0:
        raise _refuse(
            f"mesh.gap_cells = {options.gap_cells} asks for less than one cell across a gap: "
            "give 1 or more, or 0 to switch the gap term off."
        )
    if options.regular is not None and engine != "regular":
        raise _refuse(
            f'[mesh.regular] gives the grid shape of the "regular" engine, and mesh.engine '
            f'is {engine!r}: remove [mesh.regular] or set engine = "regular".'
        )
    if options.regular is not None and options.cell_size is not None:
        raise _refuse(
            "[mesh.regular] shape and mesh.cell_size both size the regular grid: keep one."
        )
    if options.triangle is not None and engine not in ("triangle", "voronoi"):
        raise _refuse(
            f"[mesh.triangle] is read by the triangle and voronoi engines, and mesh.engine "
            f"is {engine!r}: remove [mesh.triangle]."
        )
    if options.voronoi is not None and engine != "voronoi":
        raise _refuse(
            f"[mesh.voronoi] is read by the voronoi engine, and mesh.engine is "
            f"{engine!r}: remove [mesh.voronoi]."
        )
    _check_voronoi_seeds(options)
    for zone in options.refinement_zone:
        _check_zone(zone)
    if options.lake_refinement is not None:
        _check_lake_refinement(options.lake_refinement)
    if options.river_cell_size is not None and options.cell_size is not None:
        if options.river_cell_size > options.cell_size:
            raise _refuse(
                f"mesh.river_cell_size ({options.river_cell_size} m) is coarser than "
                f"mesh.cell_size ({options.cell_size} m): the rivers would be meshed coarser "
                "than the rest of the domain."
            )


def _check_zone(zone) -> None:
    """A zone is a layer or a threshold on one field, with the keys that field reads."""
    head = "[[mesh.refinement_zone]]"
    if zone.buffer is not None and zone.buffer < zone.cell_size:
        raise _refuse(
            "buffer must be >= cell_size: a corridor thinner than one target cell slips "
            "between the size-field sampling nodes and silently meshes at the background size."
        )
    if (zone.path is None) == (zone.where is None):
        raise _refuse(
            f"{head} gives either path (a vector layer) or where (a field and its "
            "threshold), and exactly one of them."
        )
    if zone.path is not None:
        given = [key for key in ("below", "above", "run") if getattr(zone, key) is not None]
        if given:
            raise _refuse(
                f"{head} path = {str(zone.path)!r} reads a vector layer, and below, above "
                f"and run only go with where: drop {', '.join(given)}."
            )
        return
    if (zone.below is None) == (zone.above is None):
        raise _refuse(
            f"{head} where = {zone.where!r} needs one threshold: below or above, not both."
        )
    if zone.where == "height_above_stream":
        if zone.above is not None:
            raise _refuse(
                f"{head} where = 'height_above_stream' refines low ground: give below, the "
                "height in metres, instead of above."
            )
        if zone.run is not None:
            raise _refuse(
                f"{head} where = 'height_above_stream' is computed from the DEM and reads no "
                "run: drop run."
            )
    elif zone.run is None:
        raise _refuse(
            f"{head} where = {zone.where!r} reads an earlier run of the project: name it with run."
        )


def _check_lake_refinement(lake) -> None:
    if lake.interior_size is not None and lake.interior_size < lake.cell_size:
        raise _refuse(
            "interior_size refines the lake interior below the shoreline band (cell_size); "
            "set cell_size lower instead."
        )
    if lake.shoreline_band is not None and lake.shoreline_band < lake.cell_size:
        raise _refuse(
            "shoreline_band must be >= cell_size: a band thinner than one target cell slips "
            "between the size-field sampling nodes and silently meshes at the background size."
        )
    if lake.hfb_buffer is not None and lake.hfb_buffer < lake.dam_cell_size:
        raise _refuse(
            "hfb_buffer must be >= dam_cell_size: a corridor thinner than one target cell "
            "slips between the size-field sampling nodes."
        )


def _check_voronoi_seeds(options: MeshOptions) -> None:
    """The generators come from the file read exactly when a file is read."""
    if options.engine != "voronoi":
        return
    path = options.triangle.path if options.triangle is not None else None
    voronoi = options.voronoi
    seeds = voronoi.seeds if voronoi is not None else None
    if seeds == "triangulation" and path is None:
        raise _refuse(
            '[mesh.voronoi] seeds = "triangulation" takes the generators from the '
            "triangulation read from [mesh.triangle] path, and no path is given."
        )
    if voronoi is not None and (seeds == "triangulation" or (seeds is None and path is not None)):
        if voronoi.lloyd_tolerance != type(voronoi).model_fields["lloyd_tolerance"].get_default():
            raise _refuse(
                "[mesh.voronoi] lloyd_tolerance relaxes generated generators, and the "
                "generators are the vertices of the triangulation read: drop it."
            )
    if seeds == "generated" and path is not None:
        raise _refuse(
            '[mesh.voronoi] seeds = "generated" contradicts [mesh.triangle] path: the '
            "generators are the vertices of the file read. Drop seeds or the path."
        )


# -- what the planner changes ----------------------------------------------------


@dataclass
class Cleanup:
    """What the cleanup changed, counted by kind. The counts become notes of the plan."""

    tolerance: float
    merged_vertices: int = 0
    cut_ends: int = 0
    snapped_ends: int = 0
    dropped_holes: int = 0
    smoothed: list[str] = field(default_factory=list)  # one note per smoothed outline
    unsmoothed: list[str] = field(default_factory=list)  # outlines left a staircase

    def notes(self) -> tuple[str, ...]:
        """One note per kind of change made."""
        tol = f"{self.tolerance:g} m"
        pre = "geometry cleanup: "
        notes = list(self.smoothed)
        notes += [
            f"{pre}the {n} outline stayed a staircase, its smoothed polygon was invalid"
            for n in self.unsmoothed
        ]
        if self.merged_vertices:
            notes.append(
                f"{pre}{self.merged_vertices} line vertices closer than {tol} to the previous one were merged"
            )
        if self.cut_ends:
            notes.append(
                f"{pre}{self.cut_ends} line ends that ran within {tol} along another line were cut back"
            )
        if self.snapped_ends:
            notes.append(
                f"{pre}{self.snapped_ends} line ends within {tol} of another line were snapped onto it"
            )
        if self.dropped_holes:
            notes.append(
                f"{self.dropped_holes} holes of the domain, the lakes and the catchment were "
                "smaller than one local cell squared and were dropped"
            )
        return tuple(notes)


@dataclass(frozen=True)
class GeologyLines:
    """The contacts of a geology map, each with the zone on its left and on its right."""

    lines: tuple
    zone_left: tuple[str, ...]
    zone_right: tuple[str, ...]


# -- the planner -------------------------------------------------------------------------


@dataclass(frozen=True)
class _Sizing:
    """The families of a plan as the engine meshes them, and the sizes they follow."""

    families: tuple[LineFamily, ...]
    size_field: SizeField | None
    nominal: float
    notes: tuple[str, ...]


def _size_at(sizing: _Sizing, xy: np.ndarray) -> np.ndarray:
    """The local cell size [m] at points (k, 2): the size field, else the nominal size."""
    if sizing.size_field is None:
        return np.full(len(xy), sizing.nominal)
    return sample(sizing.size_field, xy)


def plan(options: MeshOptions, inputs: MeshInputs, *, outlet=None) -> MeshPlan:
    """The plan the engine of `options` meshes the project inputs with.

    The `[mesh]` cross checks run first. A graded engine then gets the staircase of the
    catchment outline smoothed, where the mesh follows it. Then the geometry is cleaned for
    every engine: the holes of the domain, the lakes and the catchment smaller than one
    local cell squared go, close vertices merge, and loose line ends are cut back and
    snapped at a tenth of the DEM pixel. The sizes are read again on the cleaned geometry.
    A triangulation read is meshed as it is. A lumped engine gets the catchment outline.

    `outlet` is the declared outlet (a shapely Point) when there is one: the smoothing
    keeps it on the catchment outline.
    """
    import shapely

    from hydromodpy.mesh.linework import clean_lines, drop_small_holes

    check(options)
    graded = options.engine in GRADED
    options = _lake_refinement_as_absent(options)
    working = prepare_inputs(inputs)
    triangulation = inputs.triangulation
    pixel = pixel_size(inputs.grid)
    cleanup = Cleanup(tolerance=CLEANUP_PIXEL_SHARE * pixel)
    working = _smoothed_inputs(options, working, cleanup, pixel, outlet, graded=graded)
    domain = working.domain if triangulation is None else _triangulation_domain(triangulation)
    sizing = _sizing(options, working, domain, graded=graded, pixel=pixel)
    if triangulation is None:
        cleaned = drop_small_holes(working, lambda xy: _size_at(sizing, xy), cleanup)
        cleaned = clean_lines(cleaned, options, cleanup)
        if cleaned is not working:
            working = cleaned
            domain = working.domain
            sizing = _sizing(options, working, domain, graded=graded, pixel=pixel)
    if domain.is_empty or domain.geom_type != "Polygon":
        raise MeshError("the mesh domain must be a non-empty shapely Polygon", code="E303")
    # is_valid_reason, unlike is_valid, opens no warnings context (rule 15)
    if shapely.is_valid_reason(domain) != "Valid Geometry" or domain.area <= 0.0:
        raise MeshError("the mesh domain must be a valid polygon with an area > 0", code="E303")
    sized = sizing.size_field is not None
    return MeshPlan(
        domain=domain,
        grid=inputs.grid,
        nominal_size=float(sizing.nominal),
        lines=tuple(sorted(sizing.families, key=lambda family: family.name)),
        size_field=sizing.size_field,
        seed=options.seed,
        triangulation=triangulation,
        catchment=_lumped_catchment(options, working) if options.engine in LUMPED else None,
        notes=(*sizing.notes, *(_zone_notes(working) if sized else ()), *cleanup.notes()),
    )


def smoothed_catchment(options: MeshOptions, inputs: MeshInputs, *, outlet=None):
    """The catchment outline `plan` smooths for `inputs`, None when it does not.

    The mesh follows this outline, so a consumer that reads its cells against the catchment
    reads them against this one. None when the planner leaves the polygon as it is: an
    engine that does not grade its cells, a triangulation read, an outline the mesh does not
    follow, an outline with no step to smooth.
    """
    check(options)
    pixel = pixel_size(inputs.grid)
    cleanup = Cleanup(tolerance=CLEANUP_PIXEL_SHARE * pixel)
    working = prepare_inputs(inputs)
    smooth = _smoothed_inputs(
        _lake_refinement_as_absent(options),
        working,
        cleanup,
        pixel,
        outlet,
        graded=options.engine in GRADED,
    )
    return None if smooth.catchment is working.catchment else smooth.catchment


def resolved_sizes(options: MeshOptions, mesh_plan: MeshPlan) -> dict[str, float]:
    """The sizes [m] the mesh of `mesh_plan` took from the DEM pixel and the rules."""
    pixel = pixel_size(mesh_plan.grid)
    sizes = {"pixel": pixel, "cell_size": float(mesh_plan.nominal_size)}
    if mesh_plan.size_field is not None and any(
        family.name == RIVERS for family in mesh_plan.lines
    ):
        from hydromodpy.mesh.sizing import river_band_m, river_size_m

        sizes["river_cell_size"] = float(river_size_m(options, pixel))
        sizes["river_band"] = float(river_band_m(options, mesh_plan.nominal_size))
    return sizes


def _lake_refinement_as_absent(options: MeshOptions) -> MeshOptions:
    """`options` with a switched-off `[mesh.lake_refinement]` read as absent, as the v2 did."""
    refinement = options.lake_refinement
    if refinement is None or refinement.enabled:
        return options
    return options.model_copy(update={"lake_refinement": None})


def prepare_inputs(inputs: MeshInputs) -> MeshInputs:
    """The inputs as the planner works on them.

    The geology map becomes its contact lines. The cutoff walls of the lakes come first
    among the barrier lines, then the general barriers, as the v2 laid them. The walls
    leave `cutoff_walls`, so no line counts twice.
    """
    from hydromodpy.mesh.linework import contact_lines

    geology = inputs.geology
    if geology is not None and not isinstance(geology, GeologyLines):
        geology = contact_lines(
            zip(geology["zone_key"], geology.geometry, strict=True), grid=MAP_GRID_M
        )
    barriers = tuple(
        (name, line)
        for name, line in (*inputs.cutoff_walls, *inputs.barriers)
        if line is not None and not line.is_empty
    )
    return replace(inputs, geology=geology, barriers=barriers, cutoff_walls=())


def _triangulation_domain(triangulation: Triangulation):
    from hydromodpy.mesh.msh import triangulation_domain

    return triangulation_domain(triangulation)


def _lumped_catchment(options: MeshOptions, inputs: MeshInputs):
    """The outline a lumped engine meshes as one cell: the delineated catchment.

    A synthetic site has no catchment but its domain, so the pipeline passes the domain as
    the catchment there. A real site without a delineated polygon is refused, since the
    domain may be the DEM rectangle or a buffer around the catchment.
    """
    if inputs.catchment is None:
        raise MeshError(
            f"mesh.engine = {options.engine!r} meshes the catchment as one cell, and the run "
            "has no delineated catchment polygon (watershed.shp). Delineate the catchment from "
            "its outlet under [geographic], or use a synthetic support.",
            code="E303",
        )
    return inputs.catchment


def _smoothed_inputs(
    options: MeshOptions,
    inputs: MeshInputs,
    cleanup: Cleanup,
    pixel: float,
    outlet,
    *,
    graded: bool,
) -> MeshInputs:
    """`inputs` with the catchment outline smoothed, for a graded engine that meshes the project."""
    if not graded or inputs.triangulation is not None:
        return inputs
    from hydromodpy.mesh.linework import smooth_catchment

    return smooth_catchment(inputs, options, cleanup, pixel, outlet)


def _sizing(
    options: MeshOptions, inputs: MeshInputs, domain, *, graded: bool, pixel: float
) -> _Sizing:
    """The families, size field and nominal size of `inputs` on `domain`.

    A graded engine gets the size field, its gap terms included, and the families
    resampled on it. A generated Voronoi mesh with lakes first picks the shores it follows
    on the field without gaps, then sizes the gaps of those shores. A barrier line that
    runs along a lake ring gets the ring vertices there. A triangulation read, and a
    non-graded engine, get the raw families and no field.
    """
    from hydromodpy.mesh.linework import (
        follows_shores_by_pairs,
        node_tolerance,
        requested_families,
        resample_families,
        river_margin,
        split_barriers,
        with_shore_rings,
    )

    families, skip_notes = requested_families(options, inputs, domain, pixel=pixel)
    if not graded or inputs.triangulation is not None:
        return _Sizing(
            families=families,
            size_field=None,
            nominal=options.cell_size or pixel,
            notes=(*skip_notes, *_ignored_settings(options, graded=graded)),
        )
    from hydromodpy.mesh import sizing

    h0 = max(options.cell_size or pixel, pixel)
    terms = sizing.refinement_terms(options, inputs, families, h0=h0, pixel=pixel)

    def field(gaps: list) -> SizeField:
        return sizing.build_size_field(
            inputs.grid,
            h0=h0,
            h_floor=pixel,
            terms=[*terms, *gaps],
            outside=sizing.outside_coarsening(options, inputs),
            max_slope=options.max_slope,
        )

    shore_notes: tuple[str, ...] = ()
    if follows_shores_by_pairs(options, inputs):
        # The gaps are those of the shores the mesh follows: an arm the smoothing leaves out
        # needs no cells.
        families, shore_notes = with_shore_rings(
            families, inputs, domain, field([]), margin=river_margin(options, pixel)
        )
    gaps = sizing.line_gap_terms(options, families, domain, h0=h0, pixel=pixel)
    size_field = field(gaps)
    notes = (
        *skip_notes,
        *sizing.gap_notes(gaps, options.gap_cells),
        *sizing.floor_notes([*terms, *gaps], h0, pixel),
        *shore_notes,
    )
    split = split_barriers(
        families,
        node_tolerance(domain),
        shortest=lambda xy: KINK_MIN_SHARE * sample(size_field, xy),
    )
    resampled = resample_families(
        split.families, domain=domain, size_field=size_field, fixed_points=split.fixed_points
    )
    if resampled.short_fixed_edges:
        notes += (
            f"{resampled.short_fixed_edges} line edges between fixed nodes are shorter "
            "than 0.8 local cell and were kept whole",
        )
    return _Sizing(
        families=split.welded(resampled.families), size_field=size_field, nominal=h0, notes=notes
    )


def _ignored_settings(options: MeshOptions, *, graded: bool) -> list[str]:
    """Notes on the grading settings an ungraded engine does not follow."""
    if graded:
        return []
    ignored = [
        name for name in ("river_cell_size", "river_band") if getattr(options, name) is not None
    ]
    if options.refinement_zone:
        ignored.append("refinement_zone")
    if not ignored:
        return []
    return [f"{options.engine} ignores {' and '.join(ignored)}: it does not grade its cells"]


def _zone_notes(inputs: MeshInputs) -> tuple[str, ...]:
    """One note per zone drawn by a threshold: the share of the catchment it covers.

    The share is that of the pixels of the catchment, or of the domain when no catchment is
    known. A zone that selects no pixel refines nothing.
    """
    from rasterio.features import rasterize

    from hydromodpy.mesh.sizing import PixelRegion

    zones = [
        (index, zone)
        for index, zone in enumerate(inputs.zones)
        if isinstance(zone.region, PixelRegion)
    ]
    if not zones:
        return ()
    grid = inputs.grid
    area = inputs.catchment if inputs.catchment is not None else inputs.domain
    name = "catchment" if inputs.catchment is not None else "domain"
    inside = rasterize(
        [(area, 1)],
        out_shape=(grid.nrow, grid.ncol),
        transform=grid_transform(grid),
        fill=0,
        dtype="uint8",
    ).astype(bool)
    total = max(int(inside.sum()), 1)
    notes = []
    for index, zone in zones:
        share = float((zone.region.mask & inside).sum()) / total
        notes.append(
            f"refinement zone {index} ({zone.label}) selects no pixel and refines nothing"
            if zone.region.is_empty
            else f"refinement zone {index} ({zone.label}) covers {100.0 * share:.1f} % of "
            f"the {name}, at {zone.cell_size_m:g} m"
        )
    return tuple(notes)
