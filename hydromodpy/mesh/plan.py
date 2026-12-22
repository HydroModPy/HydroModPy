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
        notes=(*inputs.notes, *sizing.notes),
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
            "from its outlet in [site], or use a synthetic site",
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
    base_note = (
        (
            f"mesh.cell_size asks {options.cell_size:.2f} m, finer than the {pixel:.2f} m "
            f"floor (DEM pixel): the cells are {pixel:.2f} m at best",
        )
        if options.cell_size is not None and options.cell_size < pixel
        else ()
    )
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
        *base_note,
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
    """Refuse a key, a size or a table that the chosen engine never reads."""
    engine = options.engine
    if 0.0 < options.gap_cells < 1.0:
        raise ConfigError(
            f"mesh.gap_cells = {options.gap_cells} is under one cell across a gap: "
            "give 1 or more, or 0 for no gap term",
            code="E101",
        )
    written = options.model_fields_set
    if "shape" in written and engine != "regular":
        raise ConfigError(
            f'mesh.shape is read only by engine = "regular", not {engine!r}: drop it',
            code="E101",
        )
    if "shape" in written and options.cell_size is not None:
        raise ConfigError(
            "mesh.shape and mesh.cell_size both size the regular grid: keep one",
            code="E101",
        )
    if "path" in written and engine not in ("triangle", "voronoi"):
        raise ConfigError(
            f"mesh.path is read by the triangle and voronoi engines, not {engine!r}: drop it",
            code="E101",
        )
    if "algorithm" in written and engine != "triangle":
        raise ConfigError(
            f'mesh.algorithm is read only by engine = "triangle", not {engine!r}: drop it',
            code="E101",
        )
    voronoi_keys = [key for key in ("seeds", "lloyd_tolerance") if key in written]
    if voronoi_keys and engine != "voronoi":
        raise ConfigError(
            f'mesh.{voronoi_keys[0]} is read only by engine = "voronoi", not {engine!r}: drop it',
            code="E101",
        )
    if engine in ("regular", "catchment"):
        for table in ("rivers", "lakes", "wells", "zones"):
            if getattr(options, table):
                raise ConfigError(
                    f"mesh.{table} is read only by a graded engine (triangle, voronoi), not "
                    f"{engine!r}: switch mesh.engine or drop it",
                    code="E101",
                )
    if options.path is not None:
        for table in ("rivers", "lakes", "wells", "zones"):
            if getattr(options, table):
                raise ConfigError(
                    f"mesh.{table} refines a generated mesh, not one read from mesh.path: drop it",
                    code="E101",
                )
    _check_voronoi_seeds(options)
    if options.lakes is not None:
        _check_lakes(options.lakes)
    if (
        options.rivers is not None
        and options.rivers.cell_size is not None
        and options.cell_size is not None
        and options.rivers.cell_size > options.cell_size
    ):
        raise ConfigError(
            f"mesh.rivers.cell_size ({options.rivers.cell_size} m) is coarser than "
            f"mesh.cell_size ({options.cell_size} m): the rivers would mesh coarser than the domain",
            code="E101",
        )


def _check_lakes(lakes) -> None:
    if lakes.interior_size is not None and lakes.interior_size < lakes.cell_size:
        raise ConfigError(
            "mesh.lakes.interior_size is finer than the shore cells: give interior_size "
            ">= cell_size, or lower cell_size",
            code="E101",
        )
    if lakes.shoreline_band is not None and lakes.shoreline_band < lakes.cell_size:
        raise ConfigError(
            "mesh.lakes.shoreline_band is thinner than one cell and slips between the size "
            "nodes: give shoreline_band >= cell_size",
            code="E101",
        )
    if lakes.hfb_buffer is not None and lakes.hfb_buffer < lakes.dam_cell_size:
        raise ConfigError(
            "mesh.lakes.hfb_buffer is thinner than one dam cell and slips between the size "
            "nodes: give hfb_buffer >= dam_cell_size",
            code="E101",
        )


def _check_voronoi_seeds(options: MeshOptions) -> None:
    if options.engine != "voronoi":
        return
    written = options.model_fields_set
    if options.seeds == "triangulation" and options.path is None:
        raise ConfigError(
            '[mesh] seeds = "triangulation" takes the generators from mesh.path: give a path',
            code="E101",
        )
    if options.path is not None and options.seeds == "generated":
        raise ConfigError(
            '[mesh] seeds = "generated" contradicts mesh.path: drop one',
            code="E101",
        )
    if (
        options.path is not None
        and options.seeds in (None, "triangulation")
        and "lloyd_tolerance" in written
    ):
        raise ConfigError(
            "mesh.lloyd_tolerance relaxes generators read from mesh.path: drop it",
            code="E101",
        )
