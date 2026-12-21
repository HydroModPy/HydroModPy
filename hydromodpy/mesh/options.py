"""The [mesh] section: the engine, the cell sizes, the line families and the refinement."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt


class RefinementZone(BaseModel):
    """[[mesh.refinement_zone]] a region meshed at a finer size."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    path: Path | None = Field(None, description="Polygons, points or lines of the zone.")
    where: Literal["height_above_stream", "watertable_depth", "seepage"] | None = Field(
        None, description="A field whose threshold draws the zone, instead of a path."
    )
    below: float | None = Field(None, gt=0, description="Threshold the field stays under.")
    above: float | None = Field(None, ge=0, description="Threshold the field stays above.")
    run: str | None = Field(None, description="Earlier sealed run whose fields are read.")
    cell_size: float = Field(gt=0, description="Cell size inside the zone, in m.")
    buffer: float | None = Field(
        None, gt=0, description="Transition width around the zone in m, 2 cell sizes by default."
    )


class LakeRefinement(BaseModel):
    """[mesh.lake_refinement] finer cells on lake shores, dams and cutoff walls."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    enabled: bool
    cell_size: float = Field(40.0, gt=0, description="Cell size on the shoreline, in m.")
    shoreline_band: float | None = Field(
        None, gt=0, description="Width of the shoreline band in m, 2 cell sizes by default."
    )
    buffer: float = Field(200.0, gt=0, description="Transition width around the band, in m.")
    interior_size: float | None = Field(None, gt=0, description="Cell size inside the lake, in m.")
    dam_cell_size: float = Field(30.0, gt=0, description="Cell size at a dam, in m.")
    dam_buffer: float = Field(150.0, gt=0, description="Transition width around a dam, in m.")
    hfb_buffer: float | None = Field(
        None, gt=0, description="Band around a cutoff wall in m, 2 dam buffers by default."
    )
    dam_outlet_disk: bool | None = Field(
        None, description="Refine a disk at the dam outlet; auto when unset."
    )


class Families(BaseModel):
    """[mesh.families] which line families the mesh follows."""

    model_config = ConfigDict(extra="forbid")
    rivers: Literal["cell", "none"] = "cell"
    geology: Literal["face", "none"] = "face"
    lakes: Literal["face", "none"] = "face"
    barriers: Literal["face", "none"] = "face"
    watershed_boundary: Literal["none", "face"] = "none"


class TriangleOptions(BaseModel):
    """[mesh.triangle] a triangulation read from a file, or the gmsh algorithm."""

    model_config = ConfigDict(extra="forbid")
    path: Path | None = Field(None, description="A gmsh .msh file (format 2.2) to read.")
    algorithm: Literal["delaunay", "frontal", "meshadapt"] = "delaunay"


class VoronoiOptions(BaseModel):
    """[mesh.voronoi] where the generators come from."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    seeds: Literal["generated", "triangulation"] | None = Field(
        None, description="generated, or the nodes of [mesh.triangle] path; auto when unset."
    )
    lloyd_tolerance: float = Field(0.01, gt=0, description="Stop of the Lloyd iterations.")


class RegularOptions(BaseModel):
    """[mesh.regular] the shape of a regular grid."""

    model_config = ConfigDict(extra="forbid")
    shape: tuple[PositiveInt, PositiveInt] = Field(description="(rows, columns) of the grid.")


class MeshOptions(BaseModel):
    """[mesh] the engine and the size of the cells."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    engine: str = Field("regular", description="Mesh engine, a key of ENGINES.")
    cell_size: float | None = Field(
        None, gt=0, description="Cell size in m, the DEM pixel by default."
    )
    river_cell_size: float | None = Field(
        None, gt=0, description="Cell size along the rivers in m, the DEM pixel by default."
    )
    river_band: float | None = Field(
        None, gt=0, description="Width of the river band in m, 2 cell sizes by default."
    )
    refinement_zone: list[RefinementZone] = Field(default_factory=list)
    lake_refinement: LakeRefinement | None = None
    families: Families = Field(default_factory=Families)
    triangle: TriangleOptions | None = None
    voronoi: VoronoiOptions | None = None
    regular: RegularOptions | None = None
    seed: int = Field(0, ge=0, description="Seed of the generated meshes.")
    outside_factor: float = Field(2.0, ge=1, description="Coarsening outside the catchment.")
    transition_distance: float = Field(
        500.0, ge=0, description="Width of the coarsening outside the catchment, in m."
    )
    max_slope: float = Field(0.5, gt=0, le=1, description="Largest slope of the size field.")
    gap_cells: float = Field(2.0, ge=0, description="Cells kept across a gap between lines.")
    export: list[str] = Field(default_factory=list, description="Mesh exports (later lot).")
