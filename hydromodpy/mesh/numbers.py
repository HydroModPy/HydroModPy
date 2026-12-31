"""The numbers of the mesh algorithms, one table per algorithm: `[mesh.lines]`, `[mesh.voronoi]`, ...

Each class is a table of `[mesh]` and holds the numbers one algorithm reads. The classes sit
here and not in the science files, since several files read the same table and all of them read
`MeshOptions`, which gathers the tables. `[mesh.touch]` is in `grid.py`, because every reader
of a grid needs it.

    [mesh.lines]         cleaning the rivers, contacts, shores and barriers, then cutting them
    [mesh.outline]       smoothing the pixel steps of the catchment outline
    [mesh.gaps]          finding two lines close to each other
    [mesh.shores]        leaving out the lake arms narrower than a cell
    [mesh.lakes.sill]    the cells of the land between two lakes
    [mesh.triangle]      what gmsh is given
    [mesh.voronoi]       placing and moving the centres of the Voronoi cells
    [mesh.mirror_pairs]  the pairs of centres that lay the cell sides on a line
    [mesh.quality]       when a mesh is reported as poor

A share has no unit: the description says of what it is a share. A share of the DEM pixel or of
the cell size keeps its meaning when the study changes scale, a length in m does not.
"""

from __future__ import annotations

from hydromodpy.options import Numbers, dev, expert
from hydromodpy.units import Length


# %% lines and outlines
class LineNumbers(Numbers):
    """[mesh.lines] how the lines are cleaned, then cut in segments of about one cell."""

    cleanup: float = expert(
        0.1,
        gt=0,
        le=1,
        unit="DEM pixel",
        description="Two points of the lines closer than this are merged, and a loose end this "
        "close to another line is joined to it. A larger value removes more slivers and moves "
        "the lines further.",
    )
    shortest_segment: float = expert(
        0.8,
        gt=0,
        le=1,
        unit="cell size",
        description="Shortest segment a line is cut in between two fixed points. A smaller "
        "value allows smaller cells along the lines.",
    )
    river_margin: float = expert(
        0.5,
        gt=0,
        unit="river cell",
        description="Distance a river keeps from the outline of a lake on a Voronoi mesh. Under "
        "about half a cell, the river cell and the shore cells take the same place.",
    )
    corner_angle: float = expert(
        20.0,
        gt=0,
        lt=180,
        unit="degrees",
        description="A barrier that turns by more than this has a corner there, which the mesh "
        "keeps. A smaller value keeps more corners and makes smaller cells.",
    )
    corner_segment: float = dev(
        0.5,
        ge=0,
        unit="smallest cell",
        description="A corner of a barrier is kept only when the two segments beside it are "
        "longer than this. An end of a barrier shorter than this past a lake shore is dropped.",
    )
    stub_length: float = dev(
        2.0,
        ge=0,
        unit="cleanup distance",
        description="A river or a contact whose end runs along another line over more than this "
        "is cut back to where it leaves that line.",
    )
    river_stub: float = dev(
        0.25,
        ge=0,
        lt=0.5,
        unit="river length",
        description="Largest share of a short river part that `river_margin` may cut at each end.",
    )
    lake_touch: float = dev(
        1.0e-6,
        gt=0,
        lt=1,
        unit="river margin",
        description="A river end closer than this to a lake flows into it, so it is cut back. "
        "The margin counts as 1 m when it is shorter.",
    )
    ring_segments: int = dev(
        3, ge=3, description="Fewest segments of a closed line, so that a small lake stays a ring."
    )
    samples_per_cell: int = dev(
        4,
        ge=1,
        unit="per smallest cell",
        description="Points where the cell size is read along a line before it is cut. More "
        "points follow a fast change of size better and take longer.",
    )
    map_grid: Length = dev(
        0.001,
        gt=0,
        description="Grid on which the outlines of a vector geology map are rounded, so that two "
        "neighbor polygons share their contact. Raise it when the map has thin gaps.",
    )
    contact_probe: float = dev(
        1.0e-7,
        gt=0,
        lt=1,
        unit="extent of the map",
        description="How far beside a contact the geology is read to know its left and right zones.",
    )
    contact_probe_grids: float = dev(
        2.0,
        ge=1,
        unit="map grid",
        description="Least distance of that reading, so that it passes the rounding of the map.",
    )
    circle_segments: int = dev(
        64,
        ge=2,
        unit="per quarter circle",
        description="Segments of the circles between the rings of [model.zones].",
    )
    direction_step: float = dev(
        0.001,
        gt=0,
        le=0.5,
        unit="line length",
        description="Step along a line that tells whether a part cut from it runs the same way.",
    )
    tangent_step: float = dev(
        1.0e-6,
        gt=0,
        lt=1,
        unit="line length",
        description="Step along a line that gives its direction beside a side of a regular cell.",
    )
    end_snap: float = dev(
        1.0e-7,
        gt=0,
        lt=0.01,
        unit="extent of the domain",
        description="On a regular mesh, a line end this close to the outline of the domain is "
        "joined to it.",
    )
    edge_on_line: Length = dev(
        1.0e-4,
        gt=0,
        description="A side of a triangle read from a file belongs to a line within this "
        "distance. Raise it when the file was written with few digits.",
    )
    cut_warning: float = dev(
        0.001,
        ge=0,
        le=1,
        unit="line length",
        description="A line of a Voronoi mesh that loses more than this outside the domain is "
        "said in a warning.",
    )


class OutlineNumbers(Numbers):
    """[mesh.outline] how the pixel steps of the catchment outline are smoothed."""

    corner_cut: float = expert(
        0.5,
        gt=0,
        le=1,
        unit="DEM pixel",
        description="Length cut on each side of the corner of a pixel step. A larger value gives "
        "a smoother outline, further from the pixels.",
    )
    simplify: float = expert(
        0.5,
        ge=0,
        unit="DEM pixel",
        description="Largest distance between the smoothed outline and the cut one "
        "(Douglas-Peucker). A larger value leaves fewer points.",
    )
    stair_edge: float = dev(
        2.0,
        gt=0,
        unit="DEM pixel",
        description="A corner beside an edge this short is a pixel step. The other corners stay.",
    )
    same_outline: Length = dev(
        1.0e-6,
        ge=0,
        description="The domain and the catchment are one outline when their points agree within "
        "this. They are then smoothed together.",
    )


# %% gaps, sills and shores
class GapNumbers(Numbers):
    """[mesh.gaps] how two lines close to each other are found, for `gap_cells`."""

    detour: float = dev(
        2.0,
        ge=1,
        description="Two points of one line face each other across a gap when the way along the "
        "line is this many times the straight distance. A smaller value takes a plain bend for a "
        "gap.",
    )
    levels: int = dev(
        4,
        ge=1,
        unit="per doubling of size",
        description="Classes of cell size the gaps are grouped in. More classes follow the width "
        "of a gap closer and take longer.",
    )
    simplify: float = dev(
        0.25,
        ge=0,
        unit="DEM pixel",
        description="The lines are simplified by this before the gaps are measured, because a "
        "gap is known to the pixel only.",
    )
    sample: float = dev(
        0.5,
        gt=0,
        unit="DEM pixel",
        description="Distance between two points of a line where the gap is measured. A larger "
        "value is faster and may miss a short narrow place.",
    )


class SillNumbers(Numbers):
    """[mesh.lakes.sill] the cells of the land between two lakes."""

    smallest_cell: Length = expert(
        5.0,
        gt=0,
        description="Smallest cell size asked on the land between two lakes. The mesh is never "
        "finer than the DEM pixel.",
    )
    cell: float = expert(
        0.4,
        gt=0,
        unit="distance between the lakes",
        description="Cell size on the land between two lakes, at most `dam_cell_size`. 0.4 puts "
        "two or three cells across.",
    )
    margin: float = expert(
        1.5,
        gt=0.5,
        unit="distance between the lakes",
        description="Each lake is widened by this, and the refined zone is where the two overlap. "
        "It is at least `dam_cell_size`.",
    )
    simplify: float = dev(
        0.1,
        ge=0,
        unit="sill cell",
        description="The outline of the refined zone is simplified by this, which saves time and "
        "moves no cell.",
    )


class ShoreNumbers(Numbers):
    """[mesh.shores] the lake outline a Voronoi mesh follows, without the arms under a cell."""

    radius: float = expert(
        0.6,
        gt=0,
        unit="largest shore cell",
        description="Arms, necks and gaps of a lake narrower than twice this are left out of the "
        "outline the cell sides follow. Lower it to follow narrower arms, at the risk of an open "
        "shore.",
    )
    smallest_change: float = dev(
        0.5,
        ge=0,
        unit="radius squared",
        description="A change of the outline with an area under this is a rounded corner, and the "
        "lake keeps its own outline there.",
    )
    simplify: float = dev(
        0.1,
        ge=0,
        unit="radius",
        description="The lake outline is simplified by this before it is smoothed.",
    )
    arc_segments: int = dev(
        4,
        ge=1,
        unit="per quarter circle",
        description="Segments of the arcs of the smoothed outline, which is cut again at the "
        "cell size.",
    )
    sample: float = dev(
        0.25,
        gt=0,
        unit="smallest cell",
        description="Distance between two points of the shore where the cell size is read.",
    )


# %% engines
class TriangleNumbers(Numbers):
    """[mesh.triangle] what gmsh is given to make the triangles."""

    edge_per_cell: float | None = expert(
        None,
        gt=0,
        unit="cell size",
        unset="1.62 with delaunay, 1.58 with meshadapt, 1.52 with frontal",
        examples=[1.6],
        description="Length of the side of a triangle asked from gmsh, for one cell size. A cell "
        "size is the side of the square of the same area. A larger value makes fewer triangles.",
    )
    field_nodes: int = expert(
        2_000_000,
        ge=1_000,
        description="Most points of the map of cell sizes given to gmsh. A larger map is made "
        "coarser and keeps the smallest size of each block. Lower it when memory is short.",
    )
    node_on_line: Length = dev(
        1.0e-6,
        gt=0,
        description="A point this close to a line is a point of that line.",
    )


class VoronoiNumbers(Numbers):
    """[mesh.voronoi] how the centres of the Voronoi cells are drawn, moved and closed."""

    lloyd_steps: int = expert(
        25,
        ge=0,
        description="Most times the free centres are moved to the middle of their cell (Lloyd). "
        "They stop before, at `lloyd_tolerance`. More steps give more regular cells.",
    )
    line_distance: float = dev(
        0.6,
        ge=0,
        unit="cell size",
        description="Distance the free centres keep from the centres placed for a line. A larger "
        "value leaves larger cells beside the lines.",
    )
    corner_circle: float = dev(
        1.02,
        ge=1,
        unit="circle of the vertex",
        description="Circle around each point of a line that the free centres stay out of. Under "
        "1, a cell side leaves the line (Berge 2019).",
    )
    link_circle: float = dev(
        0.51,
        ge=0.5,
        unit="distance between two river centres",
        description="Radius of the circle between two river centres that the free centres stay "
        "out of. At 0.5 the two river cells just touch.",
    )
    nearest_circles: int = dev(
        8,
        ge=1,
        description="Circles tested around each free centre. Six can surround a point, more is a "
        "margin.",
    )
    push_passes: int = dev(
        3,
        ge=1,
        description="Times a free centre is pushed out of circles that overlap, at each step.",
    )
    draw_rounds: int = dev(
        1000,
        ge=1,
        description="Rounds of a million random points before the mesh is refused because the "
        "lines leave no room for the free centres.",
    )
    numbering_step: Length = dev(
        1.0,
        gt=0,
        description="Side of the squares that order the free centres, hence the numbers of the "
        "cells. The shape of the cells does not depend on it.",
    )
    outline: float = dev(
        1.0e-6,
        gt=0,
        lt=0.01,
        unit="extent of the domain",
        description="A line or a centre this close to the outline of the domain lies on it.",
    )
    outline_rounds: int = dev(
        3,
        ge=0,
        description="Times a centre is added on the outline for a piece of cell that the outline "
        "cuts from its centre.",
    )
    envelope: float = dev(
        10.0,
        ge=1,
        unit="largest cell",
        description="Least margin of the box the cells are drawn in before the domain cuts them.",
    )
    centre_in_cell: Length = dev(
        1.0e-6,
        gt=0,
        description="A centre further than this from its cell stops the mesh.",
    )


class PairNumbers(Numbers):
    """[mesh.mirror_pairs] the pairs of centres, one on each side of a line, that lay a cell side on it.

    A pair is given up where it has no room, and the cells then cross the line. The numbers say
    when there is no room (Berge 2019 for the construction).
    """

    radius: float = dev(
        0.55,
        gt=0.5,
        lt=1,
        unit="longest segment beside the point",
        description="Distance from a point of a line to the centres around it. At 0.5 the two "
        "centres of a pair meet on the line. A larger value makes wider cells.",
    )
    radius_sweeps: int = dev(
        64,
        ge=1,
        description="Passes that lower these distances until each segment can hold its pair.",
    )
    sector_margin: float = dev(
        10.0,
        ge=0,
        lt=90,
        unit="degrees",
        description="Two segments that meet keep a pair each when the angle between them exceeds "
        "the angles of the two pairs by this. Else they share a centre or give up.",
    )
    narrow_sector: float = dev(
        0.15,
        ge=0,
        unit="shorter segment",
        description="Two segments that meet at a sharper angle than this leaves give up their "
        "pairs. It is the distance from the shared centre to a segment near the corner.",
    )
    conflict: float = dev(
        0.05,
        ge=0,
        lt=1,
        unit="smaller cell",
        description="Of two centres closer than this, one goes: the outline stays first, then a "
        "river, then a pair, then the end of a line.",
    )
    river_clearance: float = dev(
        0.5,
        ge=0,
        lt=1,
        unit="river cell",
        description="A contact gives up its pair when a centre of the pair is closer than this to "
        "a river centre. A lake shore and a barrier keep theirs.",
    )
    shared_river: float = expert(
        0.5,
        ge=0,
        lt=1,
        unit="cell size",
        description="Two river centres closer than this become one cell, as for two streams just "
        "before their junction.",
    )
    crossing_absorb: float = dev(
        0.4,
        ge=0,
        lt=1,
        unit="cell size",
        description="Where a river crosses a line, a point of the line this close to the end of "
        "the crossing side is dropped.",
    )
    outline_corner: float = dev(
        45.0,
        gt=0,
        lt=180,
        unit="degrees",
        description="The outline of the domain has a corner where it turns by more than this, and "
        "a centre is placed there.",
    )
    outline_simplify: float = dev(
        1.0,
        ge=0,
        unit="DEM pixel",
        description="The outline is simplified by this before its corners are looked for.",
    )
    outline_angle: float = dev(
        30.0,
        ge=0,
        lt=90,
        unit="degrees",
        description="Where a line meets the outline, least angle between the line and the two "
        "centres placed on the outline. Under it the line gives up its last pair.",
    )
    outline_sample: float = dev(
        0.25,
        gt=0,
        le=1,
        unit="smallest cell",
        description="Distance between two points of the outline where the cell size is read.",
    )


# %% quality
class QualityNumbers(Numbers):
    """[mesh.quality] when a mesh is reported as poor. Only `river_cover` can stop a run."""

    sharp_angle: float = expert(
        20.0,
        ge=0,
        lt=60,
        unit="degrees",
        description="A triangle with a corner under this is counted in a warning.",
    )
    off_middle: float = expert(
        0.25,
        ge=0,
        unit="side length",
        description="A cell is counted in a warning when the line between two centres crosses "
        "their common side further than this from its middle.",
    )
    right_angle_within: float = expert(
        1.0,
        ge=0,
        lt=90,
        unit="degrees",
        description="A mesh is orthogonal when 95 % of its sides are crossed within this of the "
        "right angle. It then has no warning for `off_middle`.",
    )
    skewed_angle: float = dev(
        30.0,
        ge=0,
        lt=90,
        unit="degrees",
        description="A side crossed further than this from the right angle counts as skewed in "
        "the report a script asks with `quality(grid)`.",
    )
    uneven_cells: float = dev(
        1.5,
        ge=1,
        description="Two neighbor cells count as uneven in the report of a script when the size "
        "of one is more than this many times the other.",
    )
    river_cover: float = expert(
        0.95,
        ge=0,
        le=1,
        unit="river length",
        description="Least part of a river that its Voronoi cells cover, else the mesh is "
        "refused. A good mesh leaves up to 2 % outside where a river crosses a line.",
    )
    open_shore: float = dev(
        1.0e-6,
        ge=0,
        lt=1,
        unit="line length",
        description="Largest part of a line without a cell side on it. Beyond it a lake shore "
        "gives a warning, and another line stops the mesh.",
    )
    straight_corner: float = dev(
        0.1,
        ge=0,
        unit="degrees",
        description="A corner within this of 180 degrees is straight. Beyond it the cell is "
        "concave.",
    )
    shortest_side: Length = dev(
        1.0e-6,
        ge=0,
        description="A side shorter than this is counted as degenerate in the report of a script.",
    )
