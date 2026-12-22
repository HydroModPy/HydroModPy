"""The [mesh] section: the engine, the cell size, the refinements, the line families.

A bare number is SI (m). A length written with another unit is a text ("75 m"). The
keys of one engine sit in the table of [mesh] itself: `path` reads a mesh file, `shape`
fixes the regular grid, `algorithm`, `seeds` and `lloyd_tolerance` go to their engine.
A refinement that is present is on: `rivers`, `lakes`, `wells`, `zones`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import ConfigDict, Field, PositiveInt, model_validator

from hydromodpy.options import Options
from hydromodpy.units import Length, as_length, as_rate


class ZoneOptions(Options):
    """[[mesh.zones]] one region meshed at its own cell_size."""

    model_config = ConfigDict(allow_inf_nan=False)

    choices = (
        {
            "polygon": ("buffer",),
            "run": ("field", "below", "above", "buffer"),
            "above_stream": ("buffer",),
        },
    )
    """The three ways to draw the zone; `cell_size` is read by every way."""

    polygon: Path | None = Field(
        None,
        description="Vector layer of the zone (gpkg, shp, GeoJSON): polygons refine as "
        "they are, points and lines become corridors of `buffer`.",
    )
    run: str | None = Field(
        None, description="A previous run whose field draws the zone, outlined in polygons."
    )
    field: Literal["water_table_depth", "seepage"] | None = Field(
        None, description="The field of `run` that draws the zone."
    )
    below: float | str | None = Field(
        None,
        description="The zone holds the cells where the field went below this at some step: "
        'm for water_table_depth, a rate like "0.5 mm/day" for seepage.',
    )
    above: float | str | None = Field(
        None,
        description="The zone holds the cells where the field went above this at some step.",
    )
    above_stream: Length | None = Field(
        None,
        gt=0,
        description="Height in m above the stream below which the ground refines, computed "
        "from the DEM and the traced river network.",
    )
    cell_size: Length = Field(gt=0, description="Cell size inside the zone, m.")
    buffer: Length | None = Field(
        None,
        gt=0,
        description="Distance over which the size ramps back outside the zone, and corridor "
        "half-width of `polygon`. Default 2 * cell_size.",
    )

    @model_validator(mode="after")
    def _one_source_and_si_thresholds(self) -> ZoneOptions:
        if self.polygon is None and self.run is None and self.above_stream is None:
            raise ValueError(
                '[[mesh.zones]] draws the zone with one of polygon = "file", '
                'run = "name" or above_stream = "2 m"'
            )
        if self.run is not None:
            if self.field is None:
                raise ValueError(
                    f'[[mesh.zones]] run = {self.run!r} takes field = "water_table_depth" '
                    'or "seepage"'
                )
            if (self.below is None) == (self.above is None):
                raise ValueError(
                    f"[[mesh.zones]] run = {self.run!r} takes one threshold: below or above"
                )
            parse = as_length if self.field == "water_table_depth" else as_rate
            self.below = None if self.below is None else parse(self.below)
            self.above = None if self.above is None else parse(self.above)
            if (self.below is not None and self.below <= 0) or (self.above or 0) < 0:
                raise ValueError("[[mesh.zones]] below is above 0, and above is 0 or more")
        if self.buffer is not None and self.buffer < self.cell_size:
            raise ValueError(
                "[[mesh.zones]] buffer is thinner than one cell and slips between the size "
                "nodes: give buffer >= cell_size"
            )
        return self


class RiversOptions(Options):
    """[mesh.rivers] finer cells along the rivers."""

    shorthand = "cell_size"

    cell_size: Length | None = Field(
        None, gt=0, description="Cell size along the rivers, m; default the pixel of the DEM."
    )
    band: Length | None = Field(
        None,
        gt=0,
        description="Distance over which the size ramps back from a river, m. "
        "Default 2 * cell_size of [mesh].",
    )


class LakesOptions(Options):
    """[mesh.lakes] finer cells on the lake shores, dams and cutoff walls."""

    shorthand = "cell_size"

    cell_size: Length = Field(40.0, gt=0, description="Cell size on the lake shores, m.")
    shoreline_band: Length | None = Field(
        None, gt=0, description="Width of the shore band, m. Default 2 * cell_size."
    )
    buffer: Length = Field(200.0, ge=0, description="Ramp from the lake interior size, m.")
    interior_size: Length | None = Field(
        None, gt=0, description="Cell size inside the lakes, m; none leaves the shore size."
    )
    dam_cell_size: Length = Field(30.0, gt=0, description="Cell size on the dams, m.")
    dam_buffer: Length = Field(150.0, gt=0, description="Ramp around the dams, m.")
    hfb_buffer: Length | None = Field(
        None,
        gt=0,
        description="Half-width of the corridor around the cutoff walls, m. "
        "Default 2 * dam_buffer.",
    )
    dam_outlet_disk: bool | None = Field(
        None,
        description="Refine a disk at the outlet of the lake, default when no wall reaches it.",
    )


class WellsOptions(Options):
    """[mesh.wells] finer cells around each well of [model.wells]."""

    shorthand = "cell_size"

    cell_size: Length = Field(gt=0, description="Cell size inside the disk around each well, m.")
    radius: Length | None = Field(
        None, gt=0, description="Radius of the disk around each well, m. Default 2 * cell_size."
    )


class Families(Options):
    """[mesh.families] which line families the mesh follows."""

    rivers: Literal["cell", "none"] = Field(
        "cell", description="Mapped streams: cells centred on them, or none."
    )
    geology: Literal["face", "none"] = Field(
        "face", description="Geological contacts: cell sides along them, or none."
    )
    lakes: Literal["face", "none"] = Field(
        "face", description="Lake shores: cell sides along them, or none."
    )
    barriers: Literal["face", "none"] = Field(
        "face", description="Flow barriers: cell sides along them, or none."
    )
    watershed_boundary: Literal["none", "face"] = Field(
        "none", description="Outline of the watershed: cell sides along it, or none."
    )


class MeshOptions(Options):
    """[mesh] the cells of the model."""

    model_config = ConfigDict(allow_inf_nan=False)

    engine: str = Field(
        "regular", description="Mesh engine: regular, triangle, voronoi, catchment."
    )
    cell_size: Length | None = Field(
        None, gt=0, description="Cell size in m; default the pixel of the DEM."
    )
    path: Path | None = Field(
        None,
        description="A mesh file (.msh, or a bundle folder) read instead of generated; "
        "triangle and voronoi engines.",
    )
    algorithm: Literal["delaunay", "frontal", "meshadapt"] = Field(
        "delaunay", description="gmsh algorithm of the triangle engine."
    )
    shape: tuple[PositiveInt, PositiveInt] | None = Field(
        None, description="[rows, cols] of a regular grid; regular engine."
    )
    seeds: Literal["generated", "triangulation"] | None = Field(
        None,
        description="Where the voronoi generators come from: generated, or the "
        "triangulation of `path`.",
    )
    lloyd_tolerance: float = Field(
        0.01, gt=0, description="Lloyd relaxation tolerance of the voronoi engine."
    )
    rivers: RiversOptions | None = Field(
        None, description="Refinement along the rivers, on when present."
    )
    lakes: LakesOptions | None = Field(
        None, description="Refinement on the lake shores, dams and cutoff walls, on when present."
    )
    wells: WellsOptions | None = Field(
        None, description="Refinement around each well of [model.wells], on when present."
    )
    zones: list[ZoneOptions] = Field(
        default_factory=list, description="Regions meshed at their own cell_size."
    )
    families: Families = Field(
        default_factory=Families, description="Which line families the mesh follows."
    )
    seed: int = Field(0, ge=0, description="Random seed of the engines that draw.")
    outside_factor: float = Field(2.0, ge=1, description="Coarsening factor outside the catchment.")
    transition_distance: Length = Field(
        500.0, ge=0, description="Distance over which the outside size ramps back, m."
    )
    max_slope: float = Field(
        0.5, gt=0, le=1, description="Largest slope of a size ramp, size per distance."
    )
    gap_cells: float = Field(
        2.0, ge=0, description="Cells the size follows across a gap between face lines, 0 for none."
    )
