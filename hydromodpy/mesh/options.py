"""The [mesh] section: the engine, the cell sizes in m, the line families, the refinement."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt


class RefinementZone(BaseModel):
    """[[mesh.refinement_zone]] a region meshed at `cell_size` m."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    path: Path | None = None
    where: Literal["height_above_stream", "watertable_depth", "seepage"] | None = None
    below: float | None = Field(None, gt=0)
    above: float | None = Field(None, ge=0)
    run: str | None = None
    cell_size: float = Field(gt=0)
    buffer: float | None = Field(None, gt=0)


class LakeRefinement(BaseModel):
    """[mesh.lake_refinement] finer cells on lake shores, dams and cutoff walls, in m."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    enabled: bool
    cell_size: float = Field(40.0, gt=0)
    shoreline_band: float | None = Field(None, gt=0)
    buffer: float = Field(200.0, gt=0)
    interior_size: float | None = Field(None, gt=0)
    dam_cell_size: float = Field(30.0, gt=0)
    dam_buffer: float = Field(150.0, gt=0)
    hfb_buffer: float | None = Field(None, gt=0)
    dam_outlet_disk: bool | None = None


class Families(BaseModel):
    """[mesh.families] which line families the mesh follows."""

    model_config = ConfigDict(extra="forbid")
    rivers: Literal["cell", "none"] = "cell"
    geology: Literal["face", "none"] = "face"
    lakes: Literal["face", "none"] = "face"
    barriers: Literal["face", "none"] = "face"
    watershed_boundary: Literal["none", "face"] = "none"


class TriangleOptions(BaseModel):
    """[mesh.triangle] a gmsh .msh file to read, or the gmsh algorithm."""

    model_config = ConfigDict(extra="forbid")
    path: Path | None = None
    algorithm: Literal["delaunay", "frontal", "meshadapt"] = "delaunay"


class VoronoiOptions(BaseModel):
    """[mesh.voronoi] where the generators come from."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    seeds: Literal["generated", "triangulation"] | None = None
    lloyd_tolerance: float = Field(0.01, gt=0)


class RegularOptions(BaseModel):
    """[mesh.regular] the (rows, columns) shape of a regular grid."""

    model_config = ConfigDict(extra="forbid")
    shape: tuple[PositiveInt, PositiveInt]


class MeshOptions(BaseModel):
    """[mesh] the engine and the cell sizes in m; a bare number is SI (m)."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    engine: str = "regular"
    cell_size: float | None = Field(None, gt=0)
    river_cell_size: float | None = Field(None, gt=0)
    river_band: float | None = Field(None, gt=0)
    refinement_zone: list[RefinementZone] = Field(default_factory=list)
    lake_refinement: LakeRefinement | None = None
    families: Families = Field(default_factory=Families)
    triangle: TriangleOptions | None = None
    voronoi: VoronoiOptions | None = None
    regular: RegularOptions | None = None
    seed: int = Field(0, ge=0)
    outside_factor: float = Field(2.0, ge=1)
    transition_distance: float = Field(500.0, ge=0)
    max_slope: float = Field(0.5, gt=0, le=1)
    gap_cells: float = Field(2.0, ge=0)
    export: list[str] = Field(default_factory=list)
