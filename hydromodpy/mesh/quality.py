"""Quality report of a grid, computed by one routine for every engine.

The non-orthogonality of a connection is the angle between the line of the two cell
centres and the normal of the face they share. The two-point flux of a finite-volume flow
solver is exact at 0 degrees on an isotropic medium, and a multi-point correction fixes
the error that grows with the angle. Reference: Provost, Langevin and Hughes (2017),
USGS TM 6-A56.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from hydromodpy.errors import MeshError
from hydromodpy.events import warn
from hydromodpy.grid import (
    Chain,
    FaceTable,
    Geometry,
    Grid,
    cell_polygons,
    edge_between,
    edge_ids,
    geometry,
)
from hydromodpy.mesh.cells import side_center_offset_m
from hydromodpy.mesh.families import LAKE_FAMILY_NAME
from hydromodpy.mesh.numbers import QualityNumbers

# %% constants
DECLARATION_KEYS = frozenset({"graded", "exact_faces", "deterministic"})
"""Engine statements every QA carries."""

DEFAULT_DECLARATIONS = {"graded": False, "exact_faces": False, "deterministic": False}
"""Neutral declarations for an external mesh engine that states none."""

DECLARATIONS = {
    "regular": {"graded": False, "exact_faces": False, "deterministic": True},
    "triangle": {"graded": True, "exact_faces": True, "deterministic": False},
    "voronoi": {"graded": True, "exact_faces": True, "deterministic": True},
    "catchment": {
        "graded": False,
        "exact_faces": False,
        "deterministic": True,
    },
}
"""What each engine states about its mesh, by engine name."""

SIDE_OFFSET_KEY = "side_center_offset_m_p50"
"""Key of the median side-centre distance in `MeshQA.extras`."""


AREA_TOLERANCE_REL = 1.0e-9
"""Largest relative gap between the sum of cell areas and the domain area.

Double-precision shoelace sums on metre-scale local coordinates agree to 1e-12..1e-10
after the 1 mm vertex merge; a gap above 1e-9 means a missing sliver, an overlap, or an
unclipped cell.
"""


# %% the measures of a mesh
@dataclass(frozen=True)
class MeshQA:
    """Geometric quality and engine statements of one planar cell mesh.

    Lengths in meters, areas in square meters, angles in degrees. Quantile dictionaries
    are keyed ``p5``, ``p50`` ... ``min``, ``max``. ``bisection_offset`` holds the
    quantiles over the measured faces and ``n_cells_off_middle`` the cells above
    `off_middle` of `[mesh.quality]`. ``min_angle_deg["n_sharp_triangles"]`` counts the
    triangles with a corner under `sharp_angle`. ``n_concave_cells`` counts the cells with a
    corner beyond 180 degrees plus `straight_corner`. ``share_skewed`` is the share of the
    faces above `skewed_angle`, ``share_uneven`` the one above `uneven_cells`.

    Parameters
    ----------
    n_cells : int
        Number of cells.
    area_sum_m2 : float
        Sum of the cell areas, in m2.
    domain_area_m2 : float | None
        Area of the domain, in m2, None without a domain.
    area_sum_rel_error : float | None
        Relative gap between the two areas, None without a domain.
    area_quantiles_m2 : dict[str, float]
        Quantiles of the cell areas, in m2.
    size_quantiles_m : dict[str, float]
        Quantiles of the cell sizes, in m.
    neighbour_ratio : dict[str, float]
        Quantiles of the size ratio of neighbor cells, with `share_uneven`.
    center_offset : dict[str, float]
        Quantiles of the distance from centre to area centroid over the cell size.
    nonorthogonality_deg : dict[str, float]
        Quantiles of the non-orthogonality angles, in degrees, with `share_skewed`.
    bisection_offset : dict[str, float]
        Quantiles of the bisection offsets, with `n_cells_off_middle`.
    min_angle_deg : dict[str, float]
        Quantiles of the smallest corner of each cell, in degrees, with `n_sharp_triangles`.
    max_angle_deg : dict[str, float]
        Quantiles of the largest corner of each cell, in degrees.
    n_concave_cells : int
        Number of concave cells.
    min_face_length_m : float
        Length above which a face is measured, in m.
    n_degenerate_faces : int
        Number of faces shorter than `shortest_side`.
    n_duplicate_vertices_in_cells : int
        Number of repeated corners in the cells.
    families : dict[str, dict[str, float]]
        Counts and lengths of each line family, by name.
    declarations : dict[str, bool]
        What the engine states about its mesh.
    notes : tuple[str, ...], optional
        Notes of the grid.
    extras : dict[str, float], optional
        Other measures, such as the median distance of the side cells to their side.
    """

    n_cells: int
    area_sum_m2: float
    domain_area_m2: float | None
    area_sum_rel_error: float | None
    area_quantiles_m2: dict[str, float]
    size_quantiles_m: dict[str, float]
    neighbour_ratio: dict[str, float]
    center_offset: dict[str, float]
    nonorthogonality_deg: dict[str, float]
    bisection_offset: dict[str, float]
    min_angle_deg: dict[str, float]
    max_angle_deg: dict[str, float]
    n_concave_cells: int
    min_face_length_m: float
    n_degenerate_faces: int
    n_duplicate_vertices_in_cells: int
    families: dict[str, dict[str, float]]
    declarations: dict[str, bool]
    notes: tuple[str, ...] = ()
    extras: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Check that the engine stated each declaration, and only those.

        Raises
        ------
        ValueError
            When `declarations` does not hold exactly the keys of `DECLARATION_KEYS`.
        """
        if set(self.declarations) != DECLARATION_KEYS:
            raise ValueError(
                f"declarations must state exactly {sorted(DECLARATION_KEYS)}, "
                f"got {sorted(self.declarations)}"
            )


def _stats(values: np.ndarray, keys: Sequence[str]) -> dict[str, float]:
    """Return the named percentiles (``pNN``), ``min`` and ``max`` of ``values``.

    Parameters
    ----------
    values : np.ndarray
        Values to summarize.
    keys : Sequence[str]
        Statistics to give, "pNN", "min" or "max". Set in `mesh.quality._cell_shape_qa` or
        `mesh.quality.quality`.

    Returns
    -------
    dict[str, float]
        Value by key, NaN for no value.
    """
    values = np.asarray(values, dtype=float)
    if values.size == 0:
        return {key: float("nan") for key in keys}
    out: dict[str, float] = {}
    for key in keys:
        if key == "min":
            out[key] = float(values.min())
        elif key == "max":
            out[key] = float(values.max())
        else:
            out[key] = float(np.percentile(values, float(key[1:])))
    return out


# %% edges and angles
def _n_duplicate_corners(padded: np.ndarray) -> int:
    """Count the corners that repeat a vertex already in the same cell.

    Parameters
    ----------
    padded : np.ndarray
        Node ids of each cell, -1 padded, from `grid.geometry`.

    Returns
    -------
    int
        Number of repeated corners.
    """
    rows = np.sort(padded, axis=1)
    repeated = (rows[:, 1:] == rows[:, :-1]) & (rows[:, 1:] >= 0)
    return int(repeated.sum())


def edge_size_ratio(geo: Geometry) -> np.ndarray:
    """Per edge, the larger over the smaller side (square root of the area) of its cells.

    ``NaN`` on a boundary edge, which has one cell only.

    Parameters
    ----------
    geo : Geometry
        Edge table of the mesh, from `grid.geometry`.

    Returns
    -------
    np.ndarray
        Ratio of each edge.
    """
    size = np.sqrt(geo.areas)
    interior = geo.edge_cells[:, 1] >= 0
    pairs = geo.edge_cells[interior]
    ratio = np.full(geo.edge_cells.shape[0], np.nan)
    ratio[interior] = np.maximum(size[pairs[:, 0]], size[pairs[:, 1]]) / np.minimum(
        size[pairs[:, 0]], size[pairs[:, 1]]
    )
    return ratio


def edge_nonorthogonality(
    centres: np.ndarray, vertices: np.ndarray, geo: Geometry, keep: np.ndarray
) -> np.ndarray:
    """Per kept edge, the angle [deg] between the centre-to-centre vector and the face normal.

    ``NaN`` on every other edge and where the two centres coincide.

    Parameters
    ----------
    centres : np.ndarray
        Cell centres (n_cells, 2), in m. From `Grid.centres` or set in
        `mesh.quality.nonorthogonality_summary`.
    vertices : np.ndarray
        Node coordinates (n_nodes, 2), in m. From `Grid.vertices`.
    geo : Geometry
        Edge table of the mesh, from `grid.geometry`.
    keep : np.ndarray
        Boolean per edge, True for the interior edges to measure.

    Returns
    -------
    np.ndarray
        Angle of each edge, in degrees.
    """
    cells = geo.edge_cells[keep]
    nodes = geo.edge_nodes[keep]
    tangent = vertices[nodes[:, 1]] - vertices[nodes[:, 0]]
    tangent /= geo.edge_length[keep][:, None]
    joint = centres[cells[:, 1]] - centres[cells[:, 0]]
    along = np.abs(joint[:, 0] * tangent[:, 0] + joint[:, 1] * tangent[:, 1])
    across = np.abs(joint[:, 0] * tangent[:, 1] - joint[:, 1] * tangent[:, 0])
    seen = (along > 0.0) | (across > 0.0)
    angles = np.full(keep.shape[0], np.nan)
    measured = np.flatnonzero(keep)[seen]
    angles[measured] = np.degrees(np.arctan2(along[seen], across[seen]))
    return angles


def _vertex_mean(grid: Grid) -> np.ndarray:
    """(n_cells, 2): the mean of the corners of each cell.

    Parameters
    ----------
    grid : Grid
        Mesh of the model cells.

    Returns
    -------
    np.ndarray
        Mean of the corners, (n_cells, 2).
    """
    rows = geometry(grid).padded
    xy = np.asarray(grid.vertices, dtype=float)[:, :2]
    held = rows >= 0
    total = np.where(held[..., None], xy[np.where(held, rows, 0)], 0.0).sum(axis=1)
    return total / held.sum(axis=1)[:, None]


def nonorthogonality_summary(
    grid: Grid,
    *,
    centres: np.ndarray | None = None,
    skewed_angle: float = QualityNumbers().skewed_angle,
) -> dict[str, float]:
    """Count, median, p95, p99, max and share above `skewed_angle` deg of the connection angles.

    `centres` are the (n_cells, 2) cell centres, the vertex mean of each cell when None.
    Every entry is zero on a grid without a measured connection.

    Parameters
    ----------
    grid : Grid
        Mesh of the model cells.
    centres : np.ndarray | None, optional
        Cell centres (n_cells, 2) in m, None for the mean of the corners.
    skewed_angle : float, optional
        Angle above which a connection counts as skewed, in degrees.

    Returns
    -------
    dict[str, float]
        Statistics by name.
    """
    if grid.n_cells == 0:
        angles = np.empty(0, dtype=float)
    else:
        geo = geometry(grid)
        vertices = np.asarray(grid.vertices, dtype=float)[:, :2]
        if centres is None:
            centres = _vertex_mean(grid)
        keep = (geo.edge_cells[:, 1] >= 0) & (geo.edge_length > 0.0)
        angles = edge_nonorthogonality(centres, vertices, geo, keep)
        angles = angles[~np.isnan(angles)]
    if angles.size == 0:
        return {"n": 0.0, "median": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0, "share_skewed": 0.0}
    return {
        "n": float(angles.size),
        "median": float(np.median(angles)),
        "p95": float(np.percentile(angles, 95)),
        "p99": float(np.percentile(angles, 99)),
        "max": float(angles.max()),
        "share_skewed": float(np.mean(angles > skewed_angle)),
    }


def edge_bisection_offset(
    centres: np.ndarray, vertices: np.ndarray, geo: Geometry, keep: np.ndarray
) -> np.ndarray:
    """Per kept edge, how far from the face middle the centre-to-centre line crosses it.

    The distance runs along the face, from its middle to the crossing point, over the face
    length: 0 when the line bisects the face, 0.5 when it passes through a face end.
    ``NaN`` where the line of the centres is parallel to the face.

    Parameters
    ----------
    centres : np.ndarray
        Cell centres (n_cells, 2), in m. From `Grid.centres`.
    vertices : np.ndarray
        Node coordinates (n_nodes, 2), in m. From `Grid.vertices`.
    geo : Geometry
        Edge table of the mesh, from `grid.geometry`.
    keep : np.ndarray
        Boolean per edge, True for the interior edges to measure. Set in
        `mesh.quality._cell_shape_qa` or `mesh.quality.cell_quality`.

    Returns
    -------
    np.ndarray
        Offset of each edge, as a share of its length.
    """
    cells = geo.edge_cells[keep]
    nodes = geo.edge_nodes[keep]
    length = geo.edge_length[keep]
    start = vertices[nodes[:, 0]]
    tangent = (vertices[nodes[:, 1]] - start) / length[:, None]
    first = centres[cells[:, 0]] - start
    second = centres[cells[:, 1]] - start
    side_first = tangent[:, 0] * first[:, 1] - tangent[:, 1] * first[:, 0]
    side_second = tangent[:, 0] * second[:, 1] - tangent[:, 1] * second[:, 0]
    along_first = first[:, 0] * tangent[:, 0] + first[:, 1] * tangent[:, 1]
    along_second = second[:, 0] * tangent[:, 0] + second[:, 1] * tangent[:, 1]
    gap = side_first - side_second
    crossing = gap != 0.0
    along = along_first[crossing] + (along_second[crossing] - along_first[crossing]) * (
        side_first[crossing] / gap[crossing]
    )
    offsets = np.full(keep.shape[0], np.nan)
    offsets[np.flatnonzero(keep)[crossing]] = (
        np.abs(along - 0.5 * length[crossing]) / length[crossing]
    )
    return offsets


def _cell_corner_angles(padded: np.ndarray, vertices: np.ndarray) -> np.ndarray:
    """The interior angle [deg] at each corner of each cell, in the padded layout.

    The angle at a reflex corner exceeds 180. ``NaN`` on the padding, at a corner next to
    a zero-length edge and in a cell of zero area.

    Parameters
    ----------
    padded : np.ndarray
        Node ids of each cell, -1 padded, from `grid.geometry`.
    vertices : np.ndarray
        Node coordinates (n_nodes, 2), in m. From `Grid.vertices`.

    Returns
    -------
    np.ndarray
        Angle of each corner, in degrees.
    """
    padded = np.asarray(padded, dtype=np.int64)
    count = (padded >= 0).sum(axis=1)
    column = np.arange(padded.shape[1])[None, :]
    held = column < count[:, None]
    last = np.maximum(count - 1, 0)[:, None]
    before = np.where(held, np.where(column == 0, last, column - 1), 0)
    after = np.where(held, np.where(column == last, 0, column + 1), 0)
    nodes = np.where(padded >= 0, padded, 0)
    corner = vertices[nodes]
    previous = vertices[np.take_along_axis(nodes, before, axis=1)]
    following = vertices[np.take_along_axis(nodes, after, axis=1)]
    # Relative to the first corner: in Lambert-93 the absolute shoelace loses the sign.
    here = corner - corner[:, :1]
    there = following - corner[:, :1]
    shoelace = here[..., 0] * there[..., 1] - there[..., 0] * here[..., 1]
    orientation = np.sign(np.where(held, shoelace, 0.0).sum(axis=1))
    incoming = corner - previous
    outgoing = following - corner
    cross = incoming[..., 0] * outgoing[..., 1] - incoming[..., 1] * outgoing[..., 0]
    dot = incoming[..., 0] * outgoing[..., 0] + incoming[..., 1] * outgoing[..., 1]
    angles = 180.0 - np.degrees(np.arctan2(cross, dot)) * orientation[:, None]
    flat = (np.hypot(incoming[..., 0], incoming[..., 1]) == 0.0) | (
        np.hypot(outgoing[..., 0], outgoing[..., 1]) == 0.0
    )
    return np.where(held & ~flat & (orientation != 0.0)[:, None], angles, np.nan)


def cell_angle_range(padded: np.ndarray, vertices: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """The smallest and the largest interior angle [deg] of each cell.

    Parameters
    ----------
    padded : np.ndarray
        Node ids of each cell, -1 padded, from `grid.geometry`.
    vertices : np.ndarray
        Node coordinates (n_nodes, 2), in m. From `Grid.vertices`.

    Returns
    -------
    smallest : np.ndarray
        Smallest angle of each cell, in degrees.
    largest : np.ndarray
        Largest angle of each cell, in degrees.
    """
    angles = _cell_corner_angles(padded, vertices)
    measured = ~np.isnan(angles)
    smallest = np.where(measured, angles, np.inf).min(axis=1)
    largest = np.where(measured, angles, -np.inf).max(axis=1)
    none = ~measured.any(axis=1)
    smallest[none] = np.nan
    largest[none] = np.nan
    return smallest, largest


def cell_edge_max(geo: Geometry, per_edge: np.ndarray) -> np.ndarray:
    """The largest value of ``per_edge`` over the interior edges of each cell.

    Parameters
    ----------
    geo : Geometry
        Edge table of the mesh, from `grid.geometry`.
    per_edge : np.ndarray
        One value per edge, NaN where there is none.

    Returns
    -------
    np.ndarray
        Value of each cell, NaN without any.
    """
    valid = ~np.isnan(per_edge) & (geo.edge_cells[:, 1] >= 0)
    cells = geo.edge_cells[valid]
    values = per_edge[valid]
    largest = np.full(geo.n_cells, -np.inf)
    np.maximum.at(largest, cells[:, 0], values)
    np.maximum.at(largest, cells[:, 1], values)
    largest[np.isinf(largest)] = np.nan
    return largest


def _cell_shape_qa(
    centres: np.ndarray,
    vertices: np.ndarray,
    geo: Geometry,
    min_face_length_m: float,
    numbers: QualityNumbers,
) -> dict[str, Any]:
    """The shape entries of the QA: bisection offsets and corner angles.

    Parameters
    ----------
    centres : np.ndarray
        Cell centres (n_cells, 2), in m. From `Grid.centres`.
    vertices : np.ndarray
        Node coordinates (n_nodes, 2), in m. From `Grid.vertices`.
    geo : Geometry
        Edge table of the mesh, from `grid.geometry`.
    min_face_length_m : float
        Length above which a face is measured, in m. Set in `mesh.quality.quality`.
    numbers : QualityNumbers
        Quality thresholds, from `[mesh.quality]`.

    Returns
    -------
    dict[str, Any]
        Entries of `MeshQA` for the shapes.
    """
    interior = geo.edge_cells[:, 1] >= 0
    offsets = edge_bisection_offset(
        centres, vertices, geo, interior & (geo.edge_length > min_face_length_m)
    )
    bisection = _stats(offsets[~np.isnan(offsets)], ("p50", "p95", "p99", "max"))
    bisection["n_cells_off_middle"] = float(
        np.count_nonzero(cell_edge_max(geo, offsets) > numbers.off_middle)
    )
    padded = geo.padded
    smallest, largest = cell_angle_range(padded, vertices)
    measured = ~np.isnan(smallest)
    min_angle = _stats(smallest[measured], ("min", "p1", "p5", "p50"))
    triangles = (padded >= 0).sum(axis=1) == 3
    min_angle["n_sharp_triangles"] = float(
        np.count_nonzero(triangles & measured & (smallest < numbers.sharp_angle))
    )
    return {
        "bisection_offset": bisection,
        "min_angle_deg": min_angle,
        "max_angle_deg": _stats(largest[measured], ("p50", "p95", "p99", "max")),
        "n_concave_cells": int(
            np.count_nonzero(measured & (largest - 180.0 > numbers.straight_corner))
        ),
    }


# %% warnings and notes
def quality_warnings(qa: MeshQA, numbers: QualityNumbers = QualityNumbers()) -> tuple[str, ...]:
    """Return one sentence per quality threshold the mesh crosses.

    The sentences go to the build log. `numbers` are the ones `quality` measured with. A mesh is never refused for them.

    Parameters
    ----------
    qa : MeshQA
        Report of the mesh, from `mesh.quality.quality`.
    numbers : QualityNumbers, optional
        Quality thresholds, from `[mesh.quality]`.

    Returns
    -------
    tuple[str, ...]
        Sentences.
    """
    warnings = []
    sharp = int(qa.min_angle_deg["n_sharp_triangles"])
    if sharp:
        warnings.append(
            f"{sharp} of {qa.n_cells} cells are triangles with a corner under "
            f"{numbers.sharp_angle:g} degrees (smallest {qa.min_angle_deg['min']:.1f})."
        )
    # On an orthogonal mesh the two-point flux stays consistent wherever the line of
    # the centres crosses the face, so the offset alone is no reason to warn.
    skewed = int(qa.bisection_offset["n_cells_off_middle"])
    orthogonal = qa.nonorthogonality_deg.get("p95", float("inf")) < numbers.right_angle_within
    if skewed and not orthogonal:
        warnings.append(
            f"{skewed} of {qa.n_cells} cells have a face crossed by the line of the two "
            f"centres more than {numbers.off_middle:g} of its length from its middle "
            f"(largest {qa.bisection_offset['max']:.2f})."
        )
    if qa.n_concave_cells:
        warnings.append(
            f"{qa.n_concave_cells} of {qa.n_cells} cells are concave "
            f"(largest corner {qa.max_angle_deg['max']:.1f} degrees)."
        )
    return tuple(warnings)


_ENGINE_STATEMENTS = (
    "a side head applies to ",
    "generated by gmsh ",
    "triangle read the input triangulation",
    "the triangulation was read",
    "voronoi generators are the vertices",
    "voronoi dual faces do not follow",
)


def note_warnings(notes: Sequence[str]) -> tuple[str, ...]:
    """Notes of a grid that tell the user something changed or was skipped.

    Constant engine statements (side-head placement, gmsh reproducibility, read-mesh
    descriptions) stay on `grid.notes` without warning on every ordinary run.

    Parameters
    ----------
    notes : Sequence[str]
        Notes of a grid, from `Grid.notes`.

    Returns
    -------
    tuple[str, ...]
        Notes without the constant engine statements.
    """
    return tuple(note for note in notes if not note.startswith(_ENGINE_STATEMENTS))


# %% quality per cell
def cell_quality(
    grid: Grid,
    *,
    min_face_length_m: float | None = None,
    numbers: QualityNumbers = QualityNumbers(),
) -> dict[str, np.ndarray]:
    """Per-cell quality measures of a grid, one 1D float64 array of length `grid.n_cells` each.

    Returns `cell_area` [m2], `neighbour_ratio` [-], `center_offset` [-],
    `nonorthogonality` [deg], `bisection_offset` [-], `min_angle` [deg], `max_angle` [deg]
    and `concavity` [deg] (reflex excess above 180 deg, 0 for convex cells).

    Parameters
    ----------
    grid : Grid
        Mesh of the model cells.
    min_face_length_m : float | None, optional
        Length above which a face is measured, in m, None for `short_side` of the median face
        length.
    numbers : QualityNumbers, optional
        Quality thresholds, from `[mesh.quality]`.

    Returns
    -------
    dict[str, np.ndarray]
        Array by measure name.
    """
    geo = geometry(grid)
    vertices = np.asarray(grid.vertices, dtype=float)[:, :2]
    centres = np.asarray(grid.centres, dtype=float)
    areas = geo.areas
    size = np.sqrt(areas)
    face_tolerance = grid.touch.short_side * float(np.median(geo.edge_length))
    threshold = face_tolerance if min_face_length_m is None else float(min_face_length_m)
    interior = geo.edge_cells[:, 1] >= 0
    keep = interior & (geo.edge_length > threshold)
    smallest, largest = cell_angle_range(geo.padded, vertices)
    excess = largest - 180.0
    return {
        "cell_area": areas.copy(),
        "neighbour_ratio": cell_edge_max(geo, edge_size_ratio(geo)),
        "center_offset": np.hypot(*(centres - geo.area_centroids).T) / size,
        "nonorthogonality": cell_edge_max(geo, edge_nonorthogonality(centres, vertices, geo, keep)),
        "bisection_offset": cell_edge_max(geo, edge_bisection_offset(centres, vertices, geo, keep)),
        "min_angle": smallest,
        "max_angle": largest,
        "concavity": np.where(np.isnan(excess) | (excess > numbers.straight_corner), excess, 0.0),
    }


# %% quality of the families
def _is_member(sorted_keys: np.ndarray, probe: np.ndarray) -> np.ndarray:
    """Element-wise, whether `probe` is in the non-empty sorted array `sorted_keys`.

    Parameters
    ----------
    sorted_keys : np.ndarray
        Sorted keys, not empty. Set in `mesh.quality._chain_qa`.
    probe : np.ndarray
        Keys to look up. Set in `mesh.quality._chain_qa`.

    Returns
    -------
    np.ndarray
        Boolean per probed key.
    """
    found = np.minimum(np.searchsorted(sorted_keys, probe), sorted_keys.size - 1)
    return sorted_keys[found] == probe


def _chain_qa(grid: Grid, chains: Sequence[Chain]) -> dict[str, float]:
    """Breaks and face-step share of the cell chains of one family.

    Parameters
    ----------
    grid : Grid
        Mesh of the model cells. Set in `pipeline.mesh.mesh_of`.
    chains : Sequence[Chain]
        Cell chains of one family. Set in `mesh.quality.quality`.

    Returns
    -------
    dict[str, float]
        Counts of chains, cells and breaks, and share of face steps.
    """
    geo = geometry(grid)
    n_cells, n_nodes = geo.n_cells, geo.n_nodes
    starts = [chain.cells[:-1] for chain in chains]
    stops = [chain.cells[1:] for chain in chains]
    src = np.concatenate(starts) if starts else np.empty(0, dtype=np.int64)
    dst = np.concatenate(stops) if stops else np.empty(0, dtype=np.int64)
    moves = src != dst
    src, dst = src[moves], dst[moves]

    by_face = edge_between(grid, src, dst) >= 0

    padded = geo.padded.astype(np.int64)
    corner_cell = np.broadcast_to(np.arange(n_cells, dtype=np.int64)[:, None], padded.shape)
    corner_keys = np.sort((corner_cell * n_nodes + padded)[padded >= 0])
    probe = src[:, None] * n_nodes + padded[dst]
    by_vertex = (_is_member(corner_keys, probe) & (padded[dst] >= 0)).any(axis=1)

    cells = np.unique(np.concatenate([chain.cells for chain in chains]))
    return {
        "chains": float(len(chains)),
        "cells": float(cells.size),
        "breaks": float(np.count_nonzero(~by_face & ~by_vertex)),
        "face_step_share": float(by_face.mean()) if by_face.size else float("nan"),
    }


def mixed_cells(
    source: object, geo: Geometry, vertices: np.ndarray, tolerance_m: float, crossed_share: float
) -> np.ndarray:
    """Ids of the cells whose interior the lines of `source` cross.

    Each cell is shrunk by `tolerance_m` first, so a line that follows a cell edge within
    the tolerance (a conformal face) is not a crossing. A cell is crossed when the length of
    `source` inside it exceeds `crossed_share` of its side.

    Parameters
    ----------
    source : object
        Shapely lines, in the frame of the vertices. Set in `mesh.voronoi._mixed_cells`.
    geo : Geometry
        Edge table of the mesh, from `grid.geometry`.
    vertices : np.ndarray
        Node coordinates (n_nodes, 2), in m. From `Grid.vertices`.
    tolerance_m : float
        Distance by which each cell is shrunk, in m. Set in `mesh.voronoi._mixed_cells`.
    crossed_share : float
        Least length inside a cell, as a share of its side, from `[mesh.touch]`.

    Returns
    -------
    np.ndarray
        Ids of the crossed cells.
    """
    import shapely
    from shapely.strtree import STRtree

    padded = geo.padded.astype(np.int64)
    valid = padded >= 0
    x = vertices[np.where(valid, padded, 0), 0]
    y = vertices[np.where(valid, padded, 0), 1]
    boxes = shapely.box(
        np.where(valid, x, np.inf).min(axis=1),
        np.where(valid, y, np.inf).min(axis=1),
        np.where(valid, x, -np.inf).max(axis=1),
        np.where(valid, y, -np.inf).max(axis=1),
    )
    near = np.unique(STRtree(boxes).query(source, predicate="intersects"))
    if near.size == 0:
        return near
    polygons = shapely.buffer(cell_polygons(vertices, padded[near]), -tolerance_m)
    inside = shapely.length(shapely.intersection(polygons, source))
    return near[inside > crossed_share * np.sqrt(geo.areas[near])]


def _face_family_qa(rows: np.ndarray, table: FaceTable, vertices: np.ndarray) -> dict[str, float]:
    """Face count and total length [m] of one face family.

    Parameters
    ----------
    rows : np.ndarray
        Rows of one family in the face table. Set in `mesh.quality.quality`.
    table : FaceTable
        Face table of the mesh, from `Grid.faces`.
    vertices : np.ndarray
        Node coordinates (n_nodes, 2), in m. From `Grid.vertices`.

    Returns
    -------
    dict[str, float]
        Number of faces and total length in m.
    """
    start = vertices[table.node_a[rows]]
    stop = vertices[table.node_b[rows]]
    length = np.hypot(*(stop - start).T)
    return {"faces": float(rows.size), "length_m": float(length.sum())}


# %% the quality of a grid
def quality(
    grid: Grid,
    domain: object | None = None,
    *,
    declarations: Mapping[str, bool] | None = None,
    min_face_length_m: float | None = None,
    numbers: QualityNumbers = QualityNumbers(),
) -> MeshQA:
    """Measure the quality of a grid.

    `domain` is the shapely polygon the grid must cover, for the area check. `declarations`
    default to the table of the engine, or neutral False values for an external engine. Non-
    orthogonality and bisection offset count the interior faces longer than
    `min_face_length_m` (default `grid.touch.short_side` of the median face length). The notes of the grid are
    the notes of the report, and the median distance of the side cells to their side is
    added to `extras`.

    Parameters
    ----------
    grid : Grid
        Mesh of the model cells. Set in `pipeline.mesh.mesh_of`.
    domain : object | None, optional
        Area the grid must cover, for the area check, from `MeshInputs.domain`.
    declarations : Mapping[str, bool] | None, optional
        Statements of the engine, None for the table of the engine. Set in `pipeline.mesh.mesh_of`.
    min_face_length_m : float | None, optional
        Length above which a face is measured, in m, None for `short_side` of the median face
        length.
    numbers : QualityNumbers, optional
        Quality thresholds, from `[mesh.quality]`.

    Returns
    -------
    MeshQA
        Report of the mesh.
    """
    if declarations is None:
        declarations = DECLARATIONS.get(grid.engine, DEFAULT_DECLARATIONS)
    geo = geometry(grid)
    centres = np.asarray(grid.centres, dtype=float)
    vertices = np.asarray(grid.vertices, dtype=float)[:, :2]
    areas = geo.areas
    size = np.sqrt(areas)
    face_tolerance = grid.touch.short_side * float(np.median(geo.edge_length))
    threshold = face_tolerance if min_face_length_m is None else float(min_face_length_m)

    interior = geo.edge_cells[:, 1] >= 0
    ratio = edge_size_ratio(geo)[interior]
    offset = np.hypot(*(centres - geo.area_centroids).T) / size
    angles = edge_nonorthogonality(centres, vertices, geo, interior & (geo.edge_length > threshold))
    angles = angles[~np.isnan(angles)]

    neighbour = _stats(ratio, ("p50", "p95", "p99", "max"))
    neighbour["share_uneven"] = (
        float((ratio > numbers.uneven_cells).mean()) if ratio.size else float("nan")
    )
    nonorthogonality = _stats(angles, ("p50", "p95", "p99", "max"))
    nonorthogonality["share_skewed"] = (
        float((angles > numbers.skewed_angle).mean()) if angles.size else float("nan")
    )

    families: dict[str, dict[str, float]] = {}
    for name in dict.fromkeys(chain.family for chain in grid.chains):
        family_chains = [chain for chain in grid.chains if chain.family == name]
        families[name] = _chain_qa(grid, family_chains)
    if grid.faces is not None:
        for index, name in enumerate(grid.faces.names):
            rows = np.flatnonzero(grid.faces.family == index)
            families.setdefault(name, {}).update(_face_family_qa(rows, grid.faces, vertices))

    extra: dict[str, float] = {}
    sides = side_center_offset_m(grid)
    if sides.size:
        extra[SIDE_OFFSET_KEY] = float(np.median(sides))
    domain_area = None if domain is None else float(domain.area)
    area_sum = float(areas.sum())
    return MeshQA(
        n_cells=int(areas.size),
        area_sum_m2=area_sum,
        domain_area_m2=domain_area,
        area_sum_rel_error=(
            None if domain_area is None else abs(area_sum - domain_area) / domain_area
        ),
        area_quantiles_m2=_stats(areas, ("p5", "p50", "p95", "min", "max")),
        size_quantiles_m=_stats(size, ("p5", "p50", "p95")),
        neighbour_ratio=neighbour,
        center_offset=_stats(offset, ("p50", "p95", "max")),
        nonorthogonality_deg=nonorthogonality,
        **_cell_shape_qa(centres, vertices, geo, threshold, numbers),
        min_face_length_m=threshold,
        n_degenerate_faces=int(np.count_nonzero(geo.edge_length < numbers.shortest_side)),
        n_duplicate_vertices_in_cells=_n_duplicate_corners(geo.padded),
        families=families,
        declarations={key: bool(value) for key, value in declarations.items()},
        notes=tuple(grid.notes),
        extras=extra,
    )


# %% checks: coverage of the domain
def _world_xy(point: np.ndarray, origin: tuple[float, float]) -> tuple[float, float]:
    """Shift a local point (x, y) [m] by `origin` into the project CRS.

    Parameters
    ----------
    point : np.ndarray
        Local point (x, y), in m.
    origin : tuple[float, float]
        Shift (x, y) of the local frame in the project CRS, in m. From `LocalFrame.origin`.

    Returns
    -------
    x : float
        x in the project CRS, in m.
    y : float
        y in the project CRS, in m.
    """
    return float(point[0]) + origin[0], float(point[1]) + origin[1]


def _coverage_fault_xy(
    grid: Grid, domain: object, origin: tuple[float, float]
) -> tuple[float, float]:
    """Locate a gap, overhang or overlap in project CRS [m]; called only on refusal.

    Parameters
    ----------
    grid : Grid
        Mesh of the model cells, which does not cover the domain. Set in
        `mesh.voronoi._dual_tessellation` or `mesh.voronoi._grid_of_seeds`.
    domain : object
        Area to cover. Set in `mesh.voronoi._generated` or `mesh.voronoi.dual`.
    origin : tuple[float, float]
        Shift (x, y) of the local frame in the project CRS, in m. From `LocalFrame.origin`.

    Returns
    -------
    x : float
        x of the fault, in m.
    y : float
        y of the fault, in m.
    """
    import shapely
    from shapely.strtree import STRtree

    polys = cell_polygons(grid.vertices, grid.cells)
    valid = [poly for poly in polys if poly is not None]
    gap = domain.symmetric_difference(shapely.union_all(valid)) if valid else domain
    if not gap.is_empty:
        return _world_xy(
            np.asarray([gap.representative_point().x, gap.representative_point().y]), origin
        )
    if len(valid) > 1:
        pairs = STRtree(valid).query(valid, predicate="intersects")
        for a, b in pairs.T.tolist():
            if a < b:
                inter = valid[a].intersection(valid[b])
                if not inter.is_empty and inter.area > 0.0:
                    pt = inter.representative_point()
                    return _world_xy(np.asarray([pt.x, pt.y]), origin)
    pt = domain.representative_point()
    return _world_xy(np.asarray([pt.x, pt.y]), origin)


def _convex_cells(padded: np.ndarray, vertices: np.ndarray) -> np.ndarray:
    """True per cell whose corners all turn the same way, i.e. a convex ring.

    Parameters
    ----------
    padded : np.ndarray
        Node ids of each cell, -1 padded, from `grid.geometry`.
    vertices : np.ndarray
        Node coordinates (n_nodes, 2), in m. From `Grid.vertices`.

    Returns
    -------
    np.ndarray
        Boolean per cell.
    """
    rows = np.asarray(padded, dtype=np.int64)
    held = rows >= 0
    count = held.sum(axis=1)
    column = np.arange(rows.shape[1])[None, :]
    last = np.maximum(count - 1, 0)[:, None]
    previous = np.where(held, np.where(column == 0, last, column - 1), 0)
    following = np.where(held, np.where(column == last, 0, column + 1), 0)
    nodes = np.where(held, rows, 0)
    here = vertices[nodes]
    incoming = here - vertices[np.take_along_axis(nodes, previous, axis=1)]
    outgoing = vertices[np.take_along_axis(nodes, following, axis=1)] - here
    cross = incoming[..., 0] * outgoing[..., 1] - incoming[..., 1] * outgoing[..., 0]
    cross = np.where(held, cross, 0.0)
    return ~((cross > 0.0).any(axis=1) & (cross < 0.0).any(axis=1))


def check_domain_coverage(
    grid: Grid,
    domain: object,
    *,
    origin: tuple[float, float] = (0.0, 0.0),
) -> None:
    """Verify that the cells cover `domain` and that every cell is a sound polygon.

    No cell has a zero or negative area, every cell ring is simple (a cell cut by the
    outline may be concave, an interior one is convex), and the cell areas sum to the
    domain area to `AREA_TOLERANCE_REL`. `grid` and `domain` are in the same frame;
    `origin` shifts reported coordinates into the project CRS [m]. Refuses with
    `MeshError` (E301) naming the first fault location and remediation.

    Parameters
    ----------
    grid : Grid
        Mesh of the model cells, in the local frame. Set in `mesh.voronoi._dual_tessellation` or
        `mesh.voronoi._grid_of_seeds`.
    domain : object
        Area the cells must cover, in the same frame. Set in `mesh.voronoi._generated` or
        `mesh.voronoi.dual`.
    origin : tuple[float, float], optional
        Shift (x, y) of this frame in the project CRS, in m. From `LocalFrame.origin`.

    Raises
    ------
    MeshError
        When a cell is degenerate, invalid or wrongly concave, or the areas do not add up.
    """
    import shapely

    geo = geometry(grid)
    areas = geo.areas
    corners = (geo.padded >= 0).sum(axis=1)
    bad = np.flatnonzero(~np.isfinite(areas) | (areas <= 0.0) | (corners < 3))
    if bad.size:
        idx = int(bad[0])
        x, y = _world_xy(np.asarray(grid.centres[idx], dtype=float), origin)
        raise MeshError(
            f"{int(bad.size)} cell(s) have zero or negative area, first cell {idx} at "
            f"({x:.3f}, {y:.3f}): raise cell_size there or move constraint lines apart",
            code="E301",
        )
    domain_area = float(domain.area)
    if domain_area <= 0.0:
        raise MeshError(
            "the mesh domain has zero or negative area: check the catchment polygon",
            code="E301",
        )
    area_sum = float(areas.sum())
    area_rel = abs(area_sum - domain_area) / domain_area
    if area_rel > AREA_TOLERANCE_REL:
        x, y = _coverage_fault_xy(grid, domain, origin)
        raise MeshError(
            f"cells cover {area_sum:.3f} m2 for a domain of {domain_area:.3f} m2 "
            f"(relative gap {area_rel:.2e} > {AREA_TOLERANCE_REL:.0e}) near ({x:.3f}, {y:.3f}): "
            "check domain rings for touching holes or raise cell_size",
            code="E301",
        )
    # A moved interior vertex conserves the area sum, so the cells are checked one by one.
    # A cell cut by the domain outline can be concave, an interior Voronoi cell cannot.
    vertices = np.asarray(grid.vertices, dtype=float)[:, :2]
    polygons = cell_polygons(grid.vertices, grid.cells, keep_invalid=True)
    sound = shapely.lib.is_valid(polygons) & ~shapely.is_empty(polygons)
    on_boundary = np.zeros(areas.size, dtype=bool)
    on_boundary[geo.edge_cells[geo.edge_cells[:, 1] < 0, 0]] = True
    sound &= _convex_cells(geo.padded, vertices) | on_boundary
    bad = np.flatnonzero(~sound)
    if bad.size:
        idx = int(bad[0])
        x, y = _world_xy(np.asarray(grid.centres[idx], dtype=float), origin)
        raise MeshError(
            f"{int(bad.size)} cell(s) are not valid polygons or not convex away from the "
            f"boundary, first cell {idx} at ({x:.3f}, {y:.3f}): move the constraint lines "
            "apart or raise cell_size there",
            code="E301",
        )


# %% checks: stream chains
def check_stream_chains(
    grid: Grid,
    *,
    chains: Sequence[Chain] | None = None,
    lines: Mapping[str, Sequence] | None = None,
    origin: tuple[float, float] = (0.0, 0.0),
    river_cover: float = QualityNumbers().river_cover,
) -> None:
    """Verify the stream chains: face adjacency, cell ids in range, and line coverage.

    Consecutive distinct cells of every chain share a mesh face, every cell id lies in
    ``0..n_cells-1`` (a wrong number is a refusal, not an `IndexError`), and, when `lines`
    is given, each chain covers its own line: the chains of a family are paired with its
    lines in order, and a chain whose cells cover less than `river_cover` of its
    line is refused. `lines` maps a family name to its lines in chain order, in the same
    frame as `grid`; `origin` shifts reported coordinates into the project CRS [m].
    Refuses with `MeshError` (E301) naming the first fault and its coordinates.

    Parameters
    ----------
    grid : Grid
        Mesh of the model cells, in the local frame. Set in `mesh.voronoi._grid_of_seeds`.
    chains : Sequence[Chain] | None, optional
        Cell chains to check, None for those of the grid. From `ConstraintPlan.chains`.
    lines : Mapping[str, Sequence] | None, optional
        Lines of each family in chain order, in the frame of the grid, None to skip the coverage.
        From `ConstraintPlan.source_lines`.
    origin : tuple[float, float], optional
        Shift (x, y) of this frame in the project CRS, in m. From `LocalFrame.origin`.
    river_cover : float, optional
        Least share of its line a chain must cover, from `[mesh.quality]`.

    Raises
    ------
    MeshError
        When a cell id is out of range, two chain cells share no face or a line is poorly covered.
    """
    import shapely

    chain_list = grid.chains if chains is None else chains
    if not chain_list:
        return
    n_cells = grid.n_cells
    for chain in chain_list:
        ids = np.asarray(chain.cells, dtype=np.int64)
        bad = np.flatnonzero((ids < 0) | (ids >= n_cells))
        if bad.size:
            family_lines = lines.get(chain.family, ()) if lines is not None else ()
            ref = next((ln for ln in family_lines if ln.length > 0.0), None)
            if ref is not None:
                x, y = _world_xy(np.asarray(_line_point(ref)), origin)
            else:
                x, y = origin
            raise MeshError(
                f"{chain.family!r} chain {chain.chain_id} names cell {int(ids[bad[0]])} "
                f"outside 0..{n_cells - 1} near ({x:.3f}, {y:.3f}): fix the chain cells",
                code="E301",
            )
    starts, stops, owner = [], [], []
    for index, chain in enumerate(chain_list):
        ids = np.asarray(chain.cells, dtype=np.int64)
        if ids.size < 2:
            continue
        step = ids[:-1] != ids[1:]
        if step.any():
            starts.append(ids[:-1][step])
            stops.append(ids[1:][step])
            owner.append(np.full(int(step.sum()), index, dtype=np.int64))
    if starts:
        src = np.concatenate(starts)
        dst = np.concatenate(stops)
        chain_of = np.concatenate(owner)
        linked = edge_between(grid, src, dst) >= 0
        bad = np.flatnonzero(~linked)
        if bad.size:
            first = int(bad[0])
            chain = chain_list[int(chain_of[first])]
            c_a, c_b = int(src[first]), int(dst[first])
            mid = 0.5 * (
                np.asarray(grid.centres[c_a], dtype=float)
                + np.asarray(grid.centres[c_b], dtype=float)
            )
            x, y = _world_xy(mid, origin)
            raise MeshError(
                f"{int(bad.size)} stream link(s) share no face, first on {chain.family!r} chain "
                f"{chain.chain_id} between cells {c_a} and {c_b} near ({x:.3f}, {y:.3f}): "
                "refine cell_size along the stream or move nearby lines apart",
                code="E301",
            )
    if lines is None:
        return
    by_family: dict[str, list] = {}
    for chain in chain_list:
        by_family.setdefault(chain.family, []).append(chain)
    for name, family_chains in by_family.items():
        family_lines = [ln for ln in lines.get(name, ()) if ln.length > 0.0]
        for chain, line in zip(family_chains, family_lines, strict=False):
            ids = np.asarray(chain.cells, dtype=np.int64)
            if ids.size:
                polys = [p for p in cell_polygons(grid.vertices, grid.cells[ids]) if p is not None]
                cells_union = shapely.union_all(polys) if polys else None
            else:
                cells_union = None
            uncovered = (
                line
                if cells_union is None
                else line.difference(shapely.buffer(cells_union, grid.touch.vertex_merge))
            )
            share = 1.0 - float(uncovered.length) / float(line.length)
            if share < river_cover:
                pt = uncovered.representative_point() if not uncovered.is_empty else None
                if pt is None:
                    pt = line.interpolate(0.5, normalized=True)
                x, y = _world_xy(np.asarray([pt.x, pt.y]), origin)
                raise MeshError(
                    f"{name!r} chain {chain.chain_id} covers only {100.0 * share:.1f}% of its "
                    f"{line.length:.1f} m line, first gap at ({x:.3f}, {y:.3f}): refine "
                    "cell_size along the stream or move nearby lines apart",
                    code="E301",
                )


# %% checks: imposed faces
def _line_point(geom: object) -> tuple[float, float]:
    """One representative point (x, y) [m] on a line or multi-line geometry.

    Parameters
    ----------
    geom : object
        LineString or MultiLineString. Set in `mesh.quality.check_imposed_faces` or
        `mesh.quality.check_stream_chains`.

    Returns
    -------
    x : float
        x of the point, in m.
    y : float
        y of the point, in m.
    """
    if geom.geom_type == "LineString" and geom.length > 0.0:
        pt = geom.interpolate(0.5, normalized=True)
    else:
        pt = geom.representative_point()
    return float(pt.x), float(pt.y)


def _warn_open_shore(x: float, y: float, share: float) -> None:
    """The one `UserWarning` of an open lake shore, with its place in the project CRS.

    Parameters
    ----------
    x : float
        x of the first gap, in the project CRS, in m. From `mesh.quality._world_xy`.
    y : float
        y of the first gap, in the project CRS, in m. From `mesh.quality._world_xy`.
    share : float
        Share of the shore followed by faces, in [0, 1].
    """
    warn(
        f"lakes: shore left open ({100.0 * share:.1f}% followed, first at ({x:.3f}, {y:.3f})): "
        "refine mesh.lakes.cell_size to close narrow arms",
        stacklevel=3,
    )


def check_imposed_faces(
    grid: Grid,
    lines: Mapping[str, Sequence],
    *,
    committed: Mapping[str, Sequence] | None = None,
    origin: tuple[float, float] = (0.0, 0.0),
    open_shore: float = QualityNumbers().open_shore,
) -> None:
    """Verify that the imposed face families in `lines` are followed by mesh faces in `grid`.

    Every face recorded for a family must be an edge of `grid` whose two cells are the
    two cells of that edge (a boundary row where the edge is a boundary edge), sit within
    `grid.touch.vertex_merge` [m] of the imposed lines, and cover them without gaps, but
    for `open_shore` of their length. A gap on
    `lakes` emits a `UserWarning` with its coordinates; any other gap or misplaced face
    raises `MeshError` (E301) with its coordinates and remediation.

    `committed` optionally maps a family to the stretches its faces must cover, default
    the lines themselves; the build passes the conformal stretches there, because a
    lower-priority line may yield to a river over part of its length. Pass the resampled
    lines clipped to the domain: with a raw coarse ring a right mesh can read as off the
    line, and a line that extends outside the domain reads as a gap. `grid` and `lines`
    are in the same frame; `origin` shifts reported coordinates into the project CRS [m].

    Parameters
    ----------
    grid : Grid
        Mesh of the model cells, in the local frame. Set in `mesh.voronoi._grid_of_seeds`.
    lines : Mapping[str, Sequence]
        Imposed face lines by family, in the frame of the grid. Set in `mesh.voronoi._generated`.
    committed : Mapping[str, Sequence] | None, optional
        Stretches the faces of a family must cover, default the lines, from
        `mesh.voronoi.imposed_face_lines`.
    origin : tuple[float, float], optional
        Shift (x, y) of this frame in the project CRS, in m. From `LocalFrame.origin`.
    open_shore : float, optional
        Largest share of a line without a face, from `[mesh.quality]`.

    Raises
    ------
    MeshError
        When a family has no faces, a face is not a sound mesh edge or lies off its line, or a line
        other than a lake has a gap.
    """
    import shapely

    vertices = np.asarray(grid.vertices, dtype=float)[:, :2]
    table = grid.faces
    for name, family_lines in lines.items():
        source_list = [ln for ln in family_lines if not ln.is_empty and ln.length > 0.0]
        if not source_list:
            continue
        source = shapely.union_all(source_list)
        if committed is not None and name in committed:
            committed_list = [ln for ln in committed[name] if not ln.is_empty and ln.length > 0.0]
            cover_source = shapely.union_all(committed_list) if committed_list else source
        else:
            cover_source = source
        rows = (
            np.flatnonzero(table.family == table.names.index(name))
            if table is not None and name in table.names
            else np.empty(0, dtype=np.int64)
        )
        if not rows.size:
            x, y = _world_xy(np.asarray(_line_point(source)), origin)
            if name == LAKE_FAMILY_NAME:
                _warn_open_shore(x, y, 0.0)
                continue
            raise MeshError(
                f"imposed line family {name!r} has no mesh faces near ({x:.3f}, {y:.3f}): "
                "refine cell_size along the line or check the line geometry",
                code="E301",
            )
        _faces_exist(grid, name, rows, vertices)
        _faces_on_line(grid, name, rows, source, vertices, origin)
        _faces_cover(grid, name, rows, cover_source, vertices, origin, open_shore)


def _faces_exist(grid: Grid, name: str, rows: np.ndarray, vertices: np.ndarray) -> None:
    """Every face row is a mesh edge, its cells are the two cells of that edge, its zones fit.

    Parameters
    ----------
    grid : Grid
        Mesh of the model cells. Set in `mesh.voronoi._grid_of_seeds`.
    name : str
        Name of the family. Set in `mesh.quality.check_imposed_faces`.
    rows : np.ndarray
        Rows of the family in the face table. Set in `mesh.quality.check_imposed_faces`.
    vertices : np.ndarray
        Node coordinates (n_nodes, 2), in m. From `Grid.vertices`.

    Raises
    ------
    MeshError
        When a face is not a mesh edge, or its cells, boundary mark or zones disagree with the grid.
    """
    table = grid.faces
    node_a, node_b = table.node_a[rows], table.node_b[rows]
    edges = edge_ids(grid, node_a, node_b)
    missing = np.flatnonzero(edges < 0)
    if missing.size:
        k = int(missing[0])
        mid = 0.5 * (vertices[node_a[k]] + vertices[node_b[k]])
        raise MeshError(
            f"{int(missing.size)} {name!r} face(s) are not edges of the mesh, first at "
            f"({mid[0]:.3f}, {mid[1]:.3f}): rebuild the mesh",
            code="E301",
        )
    cell_a, cell_b = table.cell_a[rows], table.cell_b[rows]
    inner = cell_b >= 0
    if inner.any():
        shared = edge_between(grid, cell_a[inner], cell_b[inner])
        wrong = np.flatnonzero(shared != edges[inner])
        if wrong.size:
            k = int(np.flatnonzero(inner)[wrong[0]])
            mid = 0.5 * (vertices[node_a[k]] + vertices[node_b[k]])
            raise MeshError(
                f"{int(wrong.size)} {name!r} face(s) do not join their own cells, first at "
                f"({mid[0]:.3f}, {mid[1]:.3f}): rebuild the mesh",
                code="E301",
            )
    outer = np.flatnonzero(~inner)
    if outer.size and not (geometry(grid).edge_cells[edges[outer], 1] < 0).all():
        k = int(outer[0])
        mid = 0.5 * (vertices[node_a[k]] + vertices[node_b[k]])
        raise MeshError(
            f"{name!r} face at ({mid[0]:.3f}, {mid[1]:.3f}) is marked as on the domain "
            "boundary but is an interior edge: rebuild the mesh",
            code="E301",
        )
    zone = grid.cell_zone
    if zone is not None:
        zone_left, zone_right = table.zone_left[rows], table.zone_right[rows]
        right_cell = np.where(inner, cell_b, 0)
        wrong = (zone_left >= 0) & (zone[cell_a] >= 0) & (zone_left != zone[cell_a])
        wrong |= (
            (zone_right >= 0) & inner & (zone[right_cell] >= 0) & (zone_right != zone[right_cell])
        )
        hit = np.flatnonzero(wrong)
        if hit.size:
            k = int(hit[0])
            mid = 0.5 * (vertices[node_a[k]] + vertices[node_b[k]])
            raise MeshError(
                f"{name!r} face at ({mid[0]:.3f}, {mid[1]:.3f}) carries a zone its cell does "
                "not have: rebuild the mesh",
                code="E301",
            )


def _faces_on_line(
    grid: Grid, name: str, rows: np.ndarray, source: object, vertices: np.ndarray, origin: tuple
) -> None:
    """Every face row touches its imposed line within `grid.touch.vertex_merge` [m].

    A row that only crosses the line at one end can bridge a degenerate stretch (a
    pinched shore); a row wholly off the line is a misplaced face.

    Parameters
    ----------
    grid : Grid
        Mesh of the model cells. Set in `mesh.voronoi._grid_of_seeds`.
    name : str
        Name of the family. Set in `mesh.quality.check_imposed_faces`.
    rows : np.ndarray
        Rows of the family in the face table. Set in `mesh.quality.check_imposed_faces`.
    source : object
        Imposed lines of the family. Set in `mesh.quality.check_imposed_faces`.
    vertices : np.ndarray
        Node coordinates (n_nodes, 2), in m. From `Grid.vertices`.
    origin : tuple
        Shift (x, y) of the local frame in the project CRS, in m. From `LocalFrame.origin`.

    Raises
    ------
    MeshError
        When a face lies farther than `vertex_merge` from its line.
    """
    import shapely

    table = grid.faces
    row_lines = shapely.linestrings(
        np.stack([vertices[table.node_a[rows]], vertices[table.node_b[rows]]], axis=1)
    )
    offsets = shapely.distance(row_lines, source)
    off = np.flatnonzero(offsets > grid.touch.vertex_merge)
    if off.size:
        k = int(off[0])
        mid = 0.5 * (vertices[table.node_a[rows[k]]] + vertices[table.node_b[rows[k]]])
        x, y = _world_xy(mid, origin)
        raise MeshError(
            f"{name!r} face lies {offsets[k]:.2e} m off its imposed line (tolerance "
            f"{grid.touch.vertex_merge:.0e} m) at ({x:.3f}, {y:.3f}): refine cell_size or rebuild",
            code="E301",
        )


def _faces_cover(
    grid: Grid,
    name: str,
    rows: np.ndarray,
    source: object,
    vertices: np.ndarray,
    origin: tuple,
    open_shore: float,
) -> None:
    """The imposed lines are covered by the face rows; a lake gap warns, any other refuses.

    Parameters
    ----------
    grid : Grid
        Mesh of the model cells. Set in `mesh.voronoi._grid_of_seeds`.
    name : str
        Name of the family. Set in `mesh.quality.check_imposed_faces`.
    rows : np.ndarray
        Rows of the family in the face table. Set in `mesh.quality.check_imposed_faces`.
    source : object
        Lines the faces must cover. Set in `mesh.quality.check_imposed_faces`.
    vertices : np.ndarray
        Node coordinates (n_nodes, 2), in m. From `Grid.vertices`.
    origin : tuple
        Shift (x, y) of the local frame in the project CRS, in m. From `LocalFrame.origin`.
    open_shore : float
        Largest share of the line without a face. From `QualityNumbers.open_shore`.

    Raises
    ------
    MeshError
        When a line other than a lake shore has a gap.
    """
    import shapely

    table = grid.faces
    start, stop = vertices[table.node_a[rows]], vertices[table.node_b[rows]]
    face_lines = shapely.multilinestrings(shapely.linestrings(np.stack([start, stop], axis=1)))
    uncovered = source.difference(shapely.buffer(face_lines, grid.touch.vertex_merge))
    covered_share = 1.0 - float(uncovered.length) / float(source.length)
    if covered_share < 1.0 - open_shore:
        pt = (
            uncovered.representative_point()
            if not uncovered.is_empty
            else source.representative_point()
        )
        x, y = _world_xy(np.asarray([pt.x, pt.y]), origin)
        if name == LAKE_FAMILY_NAME:
            _warn_open_shore(x, y, covered_share)
        else:
            raise MeshError(
                f"imposed line family {name!r} has a face gap ({100.0 * covered_share:.1f}% "
                f"followed) at ({x:.3f}, {y:.3f}): refine cell_size there or move nearby lines apart",
                code="E301",
            )
