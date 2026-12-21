"""The mesh planner: from the geometries of a site to the `MeshPlan` an engine meshes.

`plan` refuses the options the engine never reads, takes the contacts out of the geology
map, smooths the catchment for a graded engine, cleans the lines, builds the size field
and resamples the lines on it. The cleanup tolerance is a share of the DEM pixel, so the
geometry never moves by more than a tenth of a pixel. All lengths are in metres, in the
CRS of the project.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

import numpy as np

from hydromodpy.errors import ConfigError, MeshError
from hydromodpy.mesh.inputs import (
    GRADED,
    LUMPED,
    MAP_GRID_M,
    GeologyLines,
    LineFamily,
    MeshInputs,
    MeshPlan,
    SizeField,
    pixel_size,
    sample,
)
from hydromodpy.mesh.linework import (
    CLEANUP_PIXEL_SHARE,
    KINK_MIN_SHARE,
    MIN_SEGMENT_SHARE,
    barrier_shapes,
    clean_lines,
    contact_lines,
    drop_small_holes,
    follows_shores_by_pairs,
    lake_shapes,
    node_tolerance,
    requested_families,
    resample_families,
    river_margin,
    smooth_catchment,
    split_barriers,
    with_shore_rings,
)
from hydromodpy.mesh.options import MeshOptions
from hydromodpy.mesh.sizing import (
    build_size_field,
    floor_notes,
    gap_notes,
    line_gap_terms,
    outside_coarsening,
    refinement_terms,
    shore_rings,
)


def plan(options: MeshOptions, inputs: MeshInputs, *, outlet=None) -> MeshPlan:
    """The plan the engine of `options` meshes `inputs` with, in metres, project CRS."""
    import shapely

    check(options)
    if options.lake_refinement is not None and not options.lake_refinement.enabled:
        options = options.model_copy(update={"lake_refinement": None})
    working = prepare_inputs(inputs)
    pixel = pixel_size(inputs.grid)
    tol = CLEANUP_PIXEL_SHARE * pixel
    if options.engine in GRADED and inputs.triangulation is None:
        working = smooth_catchment(working, options, pixel, outlet)
    triangulation = inputs.triangulation
    if triangulation is not None:
        from hydromodpy.mesh.msh import triangulation_domain

        domain = triangulation_domain(triangulation)
    else:
        domain = working.domain
    sizing = _sizing(options, working, domain, pixel=pixel)
    if triangulation is None:
        cleaned = drop_small_holes(working, lambda xy: _size_at(sizing, xy))
        cleaned = clean_lines(cleaned, options, tol)
        if cleaned is not working:
            working = cleaned
            domain = working.domain
            sizing = _sizing(options, working, domain, pixel=pixel)
    if (
        domain.is_empty
        or domain.geom_type != "Polygon"
        or shapely.is_valid_reason(domain) != "Valid Geometry"
        or domain.area <= 0.0
    ):
        raise MeshError(
            "the mesh domain must be a valid non-empty polygon with an area > 0", code="E303"
        )
    return MeshPlan(
        domain=domain,
        grid=inputs.grid,
        nominal_size=float(sizing.nominal),
        lines=tuple(sorted(sizing.families, key=lambda family: family.name)),
        size_field=sizing.size_field,
        seed=options.seed,
        triangulation=triangulation,
        catchment=_lumped_catchment(options, working) if options.engine in LUMPED else None,
        notes=sizing.notes,
    )


def prepare_inputs(inputs: MeshInputs) -> MeshInputs:
    """The inputs as the planner works on them: contacts out of the geology map, walls in the barriers."""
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


def _lumped_catchment(options: MeshOptions, inputs: MeshInputs):
    if inputs.catchment is None:
        raise MeshError(
            f"mesh.engine = {options.engine!r} meshes the catchment as one cell, and the run "
            "has no delineated catchment polygon (watershed.shp): delineate the catchment "
            "from its outlet under [geographic], or use a synthetic support",
            code="E303",
        )
    return inputs.catchment


@dataclass(frozen=True)
class _Sizing:
    """The families of a plan as the engine meshes them, and the sizes they follow."""

    families: tuple[LineFamily, ...]
    size_field: SizeField | None
    nominal: float
    notes: tuple[str, ...]


def _size_at(sizing: _Sizing, xy: np.ndarray) -> np.ndarray:
    if sizing.size_field is None:
        return np.full(len(xy), sizing.nominal)
    return sample(sizing.size_field, xy)


def _sizing(options: MeshOptions, inputs: MeshInputs, domain, *, pixel: float) -> _Sizing:
    families, notes = requested_families(options, inputs, domain, pixel=pixel)
    if options.engine not in GRADED or inputs.triangulation is not None:
        return _Sizing(families, None, options.cell_size or pixel, notes)

    h0 = max(options.cell_size or pixel, pixel)
    terms = refinement_terms(options, inputs, families, h0=h0, pixel=pixel)

    def field(gaps: list) -> SizeField:
        return build_size_field(
            inputs.grid,
            h0=h0,
            h_floor=pixel,
            terms=[*terms, *gaps],
            outside=outside_coarsening(options, inputs),
            max_slope=options.max_slope,
        )

    shore_notes: tuple[str, ...] = ()
    if follows_shores_by_pairs(options, inputs):
        # The gaps are those of the shores the mesh follows: an arm the smoothing leaves out
        # needs no cells.
        ungapped = field([])
        shores = shore_rings(
            lake_shapes(inputs),
            lambda xy: sample(ungapped, xy),
            barriers=tuple(barrier_shapes(inputs)),
            rivers=tuple(inputs.rivers),
            finest=float(ungapped.values.min()),
        )
        families, shore_notes = with_shore_rings(
            families, inputs, domain, shores, margin=river_margin(options, pixel)
        )
    gaps = line_gap_terms(options, families, domain, h0=h0, pixel=pixel)
    size_field = field(gaps)
    notes = (
        *notes,
        *gap_notes(gaps, options.gap_cells),
        *floor_notes([*terms, *gaps], h0, pixel),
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
        notes = (
            *notes,
            f"{resampled.short_fixed_edges} line edges between fixed nodes are shorter than "
            f"{MIN_SEGMENT_SHARE:g} of the local cell and were kept whole",
        )
    return _Sizing(
        families=split.welded(resampled.families), size_field=size_field, nominal=h0, notes=notes
    )


def check(options: MeshOptions) -> None:
    """Refuse a table, a size or a key that the chosen engine never reads."""
    engine = options.engine
    if 0.0 < options.gap_cells < 1.0:
        raise ConfigError(
            f"mesh.gap_cells = {options.gap_cells} is under one cell across a gap: "
            "give 1 or more, or 0 for no gap term",
            code="E101",
        )
    if options.regular is not None and engine != "regular":
        raise ConfigError(
            f'[mesh.regular] is read only by engine = "regular", not {engine!r}: drop it',
            code="E101",
        )
    if options.regular is not None and options.cell_size is not None:
        raise ConfigError(
            "[mesh.regular] and mesh.cell_size both size the regular grid: keep one",
            code="E101",
        )
    if options.triangle is not None and engine not in ("triangle", "voronoi"):
        raise ConfigError(
            f"[mesh.triangle] is read by the triangle and voronoi engines, not {engine!r}: drop it",
            code="E101",
        )
    if options.voronoi is not None and engine != "voronoi":
        raise ConfigError(
            f'[mesh.voronoi] is read only by engine = "voronoi", not {engine!r}: drop it',
            code="E101",
        )
    _check_voronoi_seeds(options)
    for zone in options.refinement_zone:
        _check_zone(zone)
    if options.lake_refinement is not None:
        _check_lake_refinement(options.lake_refinement)
    if (
        options.river_cell_size is not None
        and options.cell_size is not None
        and options.river_cell_size > options.cell_size
    ):
        raise ConfigError(
            f"mesh.river_cell_size ({options.river_cell_size} m) is coarser than "
            f"mesh.cell_size ({options.cell_size} m): the rivers would mesh coarser than the domain",
            code="E101",
        )


def _check_zone(zone) -> None:
    head = "[[mesh.refinement_zone]]"
    if zone.buffer is not None and zone.buffer < zone.cell_size:
        raise ConfigError(
            f"{head} buffer is thinner than one cell and slips between the size nodes: "
            "give buffer >= cell_size",
            code="E101",
        )
    if (zone.path is None) == (zone.where is None):
        raise ConfigError(f"{head} takes path or where, exactly one", code="E101")
    if zone.path is not None:
        if zone.below is not None or zone.above is not None or zone.run is not None:
            raise ConfigError(
                f"{head} path reads a vector layer: drop below, above and run", code="E101"
            )
        return
    if (zone.below is None) == (zone.above is None):
        raise ConfigError(
            f"{head} where = {zone.where!r} takes one threshold: below or above", code="E101"
        )
    if zone.where == "height_above_stream":
        if zone.above is not None:
            raise ConfigError(
                f"{head} where = 'height_above_stream' refines low ground: give below (m), not above",
                code="E101",
            )
        if zone.run is not None:
            raise ConfigError(
                f"{head} where = 'height_above_stream' reads no run: drop run", code="E101"
            )
    elif zone.run is None:
        raise ConfigError(
            f"{head} where = {zone.where!r} reads an earlier run: name it with run", code="E101"
        )


def _check_lake_refinement(lake) -> None:
    if lake.interior_size is not None and lake.interior_size < lake.cell_size:
        raise ConfigError(
            "lake_refinement.interior_size is finer than the shore cells: give interior_size "
            ">= cell_size, or lower cell_size",
            code="E101",
        )
    if lake.shoreline_band is not None and lake.shoreline_band < lake.cell_size:
        raise ConfigError(
            "lake_refinement.shoreline_band is thinner than one cell and slips between the size "
            "nodes: give shoreline_band >= cell_size",
            code="E101",
        )
    if lake.hfb_buffer is not None and lake.hfb_buffer < lake.dam_cell_size:
        raise ConfigError(
            "lake_refinement.hfb_buffer is thinner than one dam cell and slips between the size "
            "nodes: give hfb_buffer >= dam_cell_size",
            code="E101",
        )


def _check_voronoi_seeds(options: MeshOptions) -> None:
    if options.engine != "voronoi":
        return
    path = options.triangle.path if options.triangle is not None else None
    voronoi = options.voronoi
    seeds = voronoi.seeds if voronoi is not None else None
    if seeds == "triangulation" and path is None:
        raise ConfigError(
            '[mesh.voronoi] seeds = "triangulation" takes the generators from [mesh.triangle] path: give a path',
            code="E101",
        )
    if voronoi is not None and (seeds == "triangulation" or (seeds is None and path is not None)):
        if voronoi.lloyd_tolerance != type(voronoi).model_fields["lloyd_tolerance"].get_default():
            raise ConfigError(
                "[mesh.voronoi] lloyd_tolerance relaxes generators read from a file: drop it",
                code="E101",
            )
    if seeds == "generated" and path is not None:
        raise ConfigError(
            '[mesh.voronoi] seeds = "generated" contradicts [mesh.triangle] path: drop one',
            code="E101",
        )
