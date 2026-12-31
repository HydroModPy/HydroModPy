"""The [mesh] section: the engine, the cell size, the refinements, the line families.

A bare number is SI (m). A length written with another unit is a text ("75 m"). `path` reads
a mesh file, `shape` fixes the regular grid, `algorithm`, `seeds` and `lloyd_tolerance` go to
their engine. A refinement that is present is on: `rivers`, `lakes`, `wells`, `zones`.

The numbers inside the algorithms are in the last tables, `[mesh.lines]` to `[mesh.touch]`. Their
classes are in `numbers.py`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

from pydantic import ConfigDict, Field, PositiveInt, field_validator, model_validator

from hydromodpy.grid import TouchNumbers
from hydromodpy.mesh.numbers import (
    GapNumbers,
    LineNumbers,
    OutlineNumbers,
    PairNumbers,
    QualityNumbers,
    ShoreNumbers,
    SillNumbers,
    TriangleNumbers,
    VoronoiNumbers,
)
from hydromodpy.options import Options, dev, expert, needs, needs_one, refuses, rises, user
from hydromodpy.terrain.descent import DescentNumbers
from hydromodpy.units import Length, as_length, as_rate

# %% constants
THIN = "a band thinner than one cell slips between the points where the size is read"
ONE_SIZE = "these engines have cells of one size"
ITS_CELLS = "a mesh read from a file keeps its cells"


# %% refinements
class ZoneOptions(Options):
    """[[mesh.zones]] one region meshed at its own cell_size."""

    model_config = ConfigDict(allow_inf_nan=False)

    choices = (
        {
            "polygon": ("buffer",),
            "run": ("field", "below", "above", "buffer"),
            "above_stream": ("buffer",),
        },
        {"below": (), "above": ()},
    )
    """The three ways to draw the zone, `cell_size` is read by every way; the two thresholds."""

    ties = (
        needs_one(None, "polygon", "run", "above_stream", why="to draw the zone"),
        needs("run", "field"),
        needs_one("run", "below", "above"),
        needs("fill_rise", "above_stream"),
        rises("cell_size", "buffer", equal=True, why=THIN),
    )

    polygon: Path | None = user(
        None,
        unset="the zone is drawn by `run` or `above_stream`",
        examples=["gis/wetland.gpkg"],
        description="Vector layer of the zone (gpkg, shp, GeoJSON): polygons refine as "
        "they are, points and lines become corridors of `buffer`.",
    )
    run: str | None = user(
        None,
        unset="the zone is drawn by `polygon` or `above_stream`",
        examples=["first-run"],
        description="A previous run whose field draws the zone, outlined in polygons.",
    )
    field: Literal["water_table_depth", "seepage"] | None = user(
        None,
        unset="no field, for a zone without `run`",
        examples=["water_table_depth"],
        description="The field of `run` that draws the zone.",
    )
    below: float | str | None = user(
        None,
        unset="no lower threshold",
        unit="m or m/s",
        examples=["2 m"],
        description="The zone holds the cells where the field went below this at some step: "
        'm for water_table_depth, a rate like "0.5 mm/day" for seepage.',
    )
    above: float | str | None = user(
        None,
        unset="no upper threshold",
        unit="m or m/s",
        examples=["0.5 mm/day"],
        description="The zone holds the cells where the field went above this at some step.",
    )
    above_stream: Length | None = user(
        None,
        gt=0,
        unset="the zone is drawn by `polygon` or `run`",
        examples=["2 m"],
        description="Height above the stream below which the ground refines, computed "
        "from the DEM and the traced river network.",
    )
    fill_rise: Length = dev(
        DescentNumbers().fill_rise,
        gt=0,
        description="Rise from one pixel to the next where a hollow of the DEM is filled, so that "
        "the ground of `above_stream` drains to a stream.",
    )
    cell_size: Length = Field(gt=0, examples=["25 m"], description="Cell size inside the zone.")
    buffer: Length | None = expert(
        None,
        gt=0,
        unset="twice `cell_size`",
        examples=["100 m"],
        description="Distance over which the size grows back outside the zone, and corridor "
        "half-width of the points and lines of `polygon`.",
    )

    @model_validator(mode="after")
    def _si_thresholds(self) -> ZoneOptions:
        """`below` and `above` have the unit of `field`, `below` is over 0 and `above` 0 or more."""
        if self.run is not None:
            parse = as_length if self.field == "water_table_depth" else as_rate
            self.below = None if self.below is None else parse(self.below)
            self.above = None if self.above is None else parse(self.above)
            if (self.below is not None and self.below <= 0) or (self.above or 0) < 0:
                raise ValueError("[[mesh.zones]] below is above 0, and above is 0 or more")
        return self


class RiversOptions(Options):
    """[mesh.rivers] finer cells along the rivers."""

    shorthand = "cell_size"
    ties = (refuses("by_order", "cell_size", why="which is one size for every river"),)

    cell_size: Length | None = user(
        None,
        gt=0,
        unset="the sizes of `by_order`, else the DEM pixel",
        examples=["25 m"],
        description="Cell size along the rivers, never finer than the DEM pixel.",
    )
    by_order: dict[Annotated[int, Field(ge=1)], Annotated[Length, Field(gt=0.0)]] | None = user(
        None,
        min_length=1,
        unit="m",
        unset="one size for every river, `cell_size`",
        examples=[{1: "10 m", 2: "15 m", 3: "20 m"}],
        description="Cell size along the rivers of each Strahler order, never finer than the DEM "
        "pixel. An order that is not written takes the size of the order below it.",
    )
    band: Length | None = expert(
        None,
        gt=0,
        unset="twice the `cell_size` of [mesh]",
        examples=["200 m"],
        description="Distance over which the size grows back from a river.",
    )


class LakesOptions(Options):
    """[mesh.lakes] finer cells on the lake shores, dams and cutoff walls."""

    shorthand = "cell_size"

    ties = (
        rises("cell_size", "interior_size", equal=True, why="the shore holds the finest cells"),
        rises("cell_size", "shoreline_band", equal=True, why=THIN),
        rises("dam_cell_size", "hfb_buffer", equal=True, why=THIN),
    )

    cell_size: Length = Field(40.0, gt=0, description="Cell size on the lake shores.")
    shoreline_band: Length | None = expert(
        None,
        gt=0,
        unset="twice `cell_size`",
        examples=["80 m"],
        description="Distance over which the size grows back from the lake shores.",
    )
    buffer: Length = expert(
        200.0,
        ge=0,
        description="Distance over which the size grows from `interior_size` back to the size "
        "of the mesh, outside the lake.",
    )
    interior_size: Length | None = user(
        None,
        gt=0,
        unset="no size of its own, the cells grow from the shore",
        examples=["80 m"],
        description="Cell size inside the lakes, at least the size on the shores.",
    )
    dam_cell_size: Length = Field(
        30.0, gt=0, description="Cell size on the dams and the cutoff walls."
    )
    dam_buffer: Length = expert(
        150.0,
        gt=0,
        description="Radius of the refined disk on a dam, and distance over which the size "
        "then grows back.",
    )
    hfb_buffer: Length | None = expert(
        None,
        gt=0,
        unset="twice `dam_buffer`",
        examples=["300 m"],
        description="Half-width of the corridor around the cutoff walls.",
    )
    dam_outlet_disk: bool | None = expert(
        None,
        unset="a disk when no wall reaches the outlet",
        examples=[True],
        description="Refine a disk at the outlet of the lake.",
    )
    sill: SillNumbers = expert(SillNumbers(), description="Cells of the land between two lakes.")


class WellsOptions(Options):
    """[mesh.wells] finer cells around each well of [model.wells]."""

    shorthand = "cell_size"

    cell_size: Length = Field(
        gt=0, examples=["10 m"], description="Cell size inside the disk around each well."
    )
    radius: Length | None = expert(
        None,
        gt=0,
        unset="twice `cell_size`",
        examples=["50 m"],
        description="Radius of the disk around each well, and distance over which the size "
        "then grows back.",
    )


# %% line families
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


# %% the [mesh] section
REFINEMENTS = ("rivers", "lakes", "wells", "zones")
"""The tables that ask for finer cells in some place."""


class MeshOptions(Options):
    """[mesh] the cells of the model."""

    model_config = ConfigDict(allow_inf_nan=False)

    choices = ({"shape": (), "cell_size": ()},)
    """Two ways to size the regular grid."""

    ties = (
        needs("shape", ("engine", "regular")),
        needs("path", ("engine", ("triangle", "voronoi"))),
        needs("algorithm", ("engine", "triangle")),
        needs("triangle", ("engine", "triangle")),
        needs("seeds", ("engine", "voronoi")),
        needs(("seeds", "triangulation"), "path"),
        needs("lloyd_tolerance", ("engine", "voronoi")),
        needs("shores", ("engine", "voronoi")),
        needs("voronoi", ("engine", "voronoi")),
        needs("mirror_pairs", ("engine", "voronoi")),
        *(refuses(key, ("engine", ("regular", "catchment")), why=ONE_SIZE) for key in REFINEMENTS),
        *(refuses(key, "path", why=ITS_CELLS) for key in (*REFINEMENTS, "lloyd_tolerance")),
        refuses(("seeds", "generated"), "path", why=ITS_CELLS),
    )

    engine: str = Field(
        "regular",
        description="Mesh engine: regular (squares), triangle, voronoi, or catchment (one cell).",
    )
    cell_size: Length | None = user(
        None,
        gt=0,
        unset="the DEM pixel",
        examples=["75 m"],
        description="Cell size, the side of the square of the same area. Never finer than the "
        "DEM pixel.",
    )
    path: Path | None = user(
        None,
        unset="the mesh is generated",
        examples=["gis/mesh.msh"],
        description="A mesh file (.msh, or a bundle folder) read instead of generated.",
    )
    algorithm: Literal["delaunay", "frontal", "meshadapt"] = expert(
        "delaunay",
        description="Algorithm of gmsh. frontal makes the most regular triangles, meshadapt "
        "bears the most crowded lines.",
    )
    shape: tuple[PositiveInt, PositiveInt] | None = user(
        None,
        unset="from `cell_size`",
        examples=[[120, 150]],
        description="Rows and columns of the regular grid.",
    )
    seeds: Literal["generated", "triangulation"] | None = expert(
        None,
        unset="the triangulation when there is a `path`, else generated",
        examples=["triangulation"],
        description="Where the centres of the Voronoi cells come from: generated, or the "
        "points of the triangulation of `path`.",
    )
    lloyd_tolerance: float = expert(
        0.01,
        gt=0,
        unit="cell size",
        description="The Voronoi centres stop moving when their mean move is under this. A "
        "smaller value gives more regular cells and takes longer.",
    )
    rivers: RiversOptions | None = user(
        None,
        unset="no finer cells asked there",
        examples=[{"cell_size": "25 m"}],
        description="Refinement along the rivers, on when present.",
    )
    lakes: LakesOptions | None = user(
        None,
        unset="no finer cells asked there",
        examples=[{"cell_size": "40 m"}],
        description="Refinement on the lake shores, dams and cutoff walls, on when present.",
    )
    wells: WellsOptions | None = user(
        None,
        unset="no finer cells asked there",
        examples=[{"cell_size": "10 m"}],
        description="Refinement around each well of [model.wells], on when present.",
    )
    zones: list[ZoneOptions] = Field(
        default_factory=list,
        examples=[[{"polygon": "gis/wetland.gpkg", "cell_size": "25 m"}]],
        description="Regions meshed at their own cell_size.",
    )
    families: Families = Field(
        default_factory=Families, description="Which line families the mesh follows."
    )
    seed: int = expert(
        0,
        ge=0,
        description="Random seed of the engines that draw. Another seed gives another mesh of "
        "the same quality, which shows how much a result depends on the mesh.",
    )
    outside_factor: float = expert(
        2.0,
        ge=1,
        description="How many times larger the cells are outside the catchment. 1 keeps one size.",
    )
    transition_distance: Length = expert(
        500.0, ge=0, description="Distance from the catchment where the outside size is reached."
    )
    max_slope: float = expert(
        0.5,
        gt=0,
        le=1,
        unit="m of size per m",
        description="Fastest growth of the cell size with distance. A smaller value gives a "
        "smoother mesh with more cells.",
    )
    gap_cells: float = expert(
        2.0,
        ge=0,
        unit="cells",
        description="Cells the size keeps across a gap between two lines, 0 for none.",
    )
    lines: LineNumbers = expert(
        LineNumbers(), description="How the lines are cleaned, then cut at the cell size."
    )
    outline: OutlineNumbers = expert(
        OutlineNumbers(), description="How the pixel steps of the catchment outline are smoothed."
    )
    gaps: GapNumbers = dev(
        GapNumbers(), description="How two lines close to each other are found, for `gap_cells`."
    )
    shores: ShoreNumbers = expert(
        ShoreNumbers(), description="The lake outline a Voronoi mesh follows."
    )
    triangle: TriangleNumbers = expert(
        TriangleNumbers(), description="What gmsh is given to make the triangles."
    )
    voronoi: VoronoiNumbers = expert(
        VoronoiNumbers(), description="How the centres of the Voronoi cells are placed."
    )
    mirror_pairs: PairNumbers = dev(
        PairNumbers(), description="The pairs of Voronoi centres that lay cell sides on a line."
    )
    quality: QualityNumbers = expert(
        QualityNumbers(), description="When a mesh is reported as poor."
    )
    touch: TouchNumbers = dev(
        TouchNumbers(), description="When a point or a line lies on a side of a cell."
    )

    @field_validator("gap_cells")
    @classmethod
    def _a_whole_cell_or_none(cls, value: float) -> float:
        """`gap_cells` is 1 or more, or 0 to leave the gaps out."""
        if 0.0 < value < 1.0:
            raise ValueError("give 1 cell or more across a gap, or 0 for none")
        return value

    @model_validator(mode="after")
    def _rivers_are_the_finer_ones(self) -> MeshOptions:
        """The cells along the rivers are not larger than those of the mesh: rivers.cell_size and
        each size of rivers.by_order <= cell_size."""
        if self.rivers is None or self.cell_size is None:
            return self
        written = {"cell_size": self.rivers.cell_size} if self.rivers.cell_size else {}
        written |= {f"by_order.{n}": size for n, size in (self.rivers.by_order or {}).items()}
        for key, fine in written.items():
            if fine > self.cell_size:
                raise ValueError(
                    f"rivers.{key} ({fine:g} m) is larger than cell_size ({self.cell_size:g} m)"
                )
        return self
