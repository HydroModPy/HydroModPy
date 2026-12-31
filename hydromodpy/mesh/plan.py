"""The mesh planner: from the geometries of a site to the `MeshPlan` an engine meshes.

`plan` takes the contacts out of the geology map, smooths the catchment for a graded engine, cleans the lines, builds the size field
and resamples the lines on it. The cleanup tolerance is a share of the DEM pixel
(`[mesh.lines] cleanup`), so the geometry never moves by more than this share. All lengths are in metres, in the
CRS of the project.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

import numpy as np

from hydromodpy.errors import MeshError
from hydromodpy.mesh.inputs import (
    GRADED,
    LUMPED,
    GeologyLines,
    LineFamily,
    MeshInputs,
    MeshPlan,
    SizeField,
    pixel_size,
    sample,
)
from hydromodpy.mesh.linework import (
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
from hydromodpy.mesh.numbers import LineNumbers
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


# %% the plan
def plan(options: MeshOptions, inputs: MeshInputs, *, outlet=None) -> MeshPlan:
    """The plan the engine of `options` meshes `inputs` with, in metres, project CRS.

    Parameters
    ----------
    options : MeshOptions
        Mesh options, from `[mesh]`.
    inputs : MeshInputs
        Geometries of the site, from `pipeline.mesh.mesh_inputs`.
    outlet : shapely.geometry.Point, optional
        Declared outlet in m, None without one, from `pipeline.mesh.mesh_inputs`.

    Returns
    -------
    MeshPlan
        Plan the mesh engine reads.

    Raises
    ------
    MeshError
        When the domain is not a valid non-empty polygon with a positive area.
    """
    import shapely

    working = prepare_inputs(inputs, options.lines)
    pixel = pixel_size(inputs.grid)
    tol = options.lines.cleanup * pixel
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


def prepare_inputs(inputs: MeshInputs, lines: LineNumbers = LineNumbers()) -> MeshInputs:
    """Prepare the inputs as the planner works on them.

    The contacts are taken out of the geology map and the walls join the barriers.

    `lines` holds the grid on which the outlines of the map are rounded.

    Parameters
    ----------
    inputs : MeshInputs
        Geometries of the site, from `pipeline.mesh.mesh_inputs`.
    lines : LineNumbers, optional
        Line cleanup numbers, which hold the rounding grid of the map outlines, from `[mesh.lines]`.

    Returns
    -------
    MeshInputs
        Inputs with the geology as contact lines and the cutoff walls among the barriers.
    """
    geology = inputs.geology
    if geology is not None and not isinstance(geology, GeologyLines):
        geology = contact_lines(
            zip(geology["zone_key"], geology.geometry, strict=True),
            grid=lines.map_grid,
            numbers=lines,
        )
    barriers = tuple(
        (name, line)
        for name, line in (*inputs.cutoff_walls, *inputs.barriers)
        if line is not None and not line.is_empty
    )
    return replace(inputs, geology=geology, barriers=barriers, cutoff_walls=())


def _lumped_catchment(options: MeshOptions, inputs: MeshInputs):
    """Return the catchment polygon that a lumped engine meshes.

    Parameters
    ----------
    options : MeshOptions
        Mesh options, from `[mesh]`.
    inputs : MeshInputs
        Prepared inputs, from `mesh.plan.prepare_inputs`.

    Returns
    -------
    shapely.geometry.Polygon
        Delineated catchment.

    Raises
    ------
    MeshError
        When the inputs have no catchment polygon.
    """
    if inputs.catchment is None:
        raise MeshError(
            f"mesh.engine = {options.engine!r} meshes the catchment as one cell, and the run "
            "has no delineated catchment polygon (watershed.shp): delineate the catchment "
            "from its outlet in [site], or use a synthetic site",
            code="E303",
        )
    return inputs.catchment


# %% families and size field
@dataclass(frozen=True)
class _Sizing:
    """The families of a plan as the engine meshes them, and the sizes they follow.

    Parameters
    ----------
    families : tuple[LineFamily, ...]
        Line families as the engine meshes them.
    size_field : SizeField | None
        Target size on the DEM grid, None when the cells are not graded.
    nominal : float
        Nominal cell size, in m.
    notes : tuple[str, ...]
        Notes of the families and of the sizes.
    """

    families: tuple[LineFamily, ...]
    size_field: SizeField | None
    nominal: float
    notes: tuple[str, ...]


def _size_at(sizing: _Sizing, xy: np.ndarray) -> np.ndarray:
    """Sample the target cell size at points.

    Parameters
    ----------
    sizing : _Sizing
        Sizes of the plan, from `mesh.plan._sizing`.
    xy : np.ndarray
        Points (n, 2) of x and y in m.

    Returns
    -------
    np.ndarray
        Size at each point, in m.
    """
    if sizing.size_field is None:
        return np.full(len(xy), sizing.nominal)
    return sample(sizing.size_field, xy)


def _sizing(options: MeshOptions, inputs: MeshInputs, domain, *, pixel: float) -> _Sizing:
    """Build the line families and the size field of a plan.

    Parameters
    ----------
    options : MeshOptions
        Mesh options, from `[mesh]`.
    inputs : MeshInputs
        Prepared inputs, from `mesh.plan.prepare_inputs`.
    domain : shapely.geometry.Polygon
        Area to mesh, from `MeshInputs.domain` or `mesh.msh.triangulation_domain`.
    pixel : float
        DEM pixel size in m, from `mesh.inputs.pixel_size`.

    Returns
    -------
    _Sizing
        Families, size field, nominal size and notes.
    """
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
        """Build the size field with the terms of the line gaps.

        Parameters
        ----------
        gaps : list
            Size terms of the gaps between lines, from `mesh.sizing.line_gap_terms`.

        Returns
        -------
        SizeField
            Target size on the DEM grid.
        """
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
            numbers=options.shores,
        )
        families, shore_notes = with_shore_rings(
            families,
            inputs,
            domain,
            shores,
            margin=river_margin(options, pixel),
            numbers=options.lines,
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
        shortest=lambda xy: options.lines.corner_segment * sample(size_field, xy),
    )
    resampled = resample_families(
        split.families,
        domain=domain,
        size_field=size_field,
        fixed_points=split.fixed_points,
        numbers=options.lines,
    )
    if resampled.short_fixed_edges:
        notes = (
            *notes,
            f"{resampled.short_fixed_edges} line edges between fixed nodes are shorter than "
            f"{options.lines.shortest_segment:g} of the local cell and were kept whole",
        )
    return _Sizing(
        families=split.welded(resampled.families), size_field=size_field, nominal=h0, notes=notes
    )
