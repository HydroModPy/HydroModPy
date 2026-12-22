"""Where and when the particles of a PRT run are released, from the `Model` and the options.

A release point is one cell of the mesh: the particle starts at the cell centre, in its top
active layer, at `local_z` of the water column. The zones name which cells: `domain` takes
every active cell, the `nonriver` ones take them minus the river cells, `upstream` takes the
cells whose ground is in the top quantile of the active cells, `outlet` the lowest quantile
of the river cells (or of all the cells without rivers), `river` the river cells, and `custom`
the cells `cells` lists.

`max_particles` keeps a spread of the zone, not the first cells: the kept cells are the ones
that are the farthest apart, picked one per round (a farthest-point walk on the cell centres).
"""

from __future__ import annotations

import numpy as np

from hydromodpy.errors import SolverError
from hydromodpy.model import Model
from hydromodpy.model.boundaries import FixedHead
from hydromodpy.model.column import top_active_layer
from hydromodpy.model.streams import drain_cells_of
from hydromodpy.time import lengths

RELEASE_DELAY_S = 1.0e-3
"""Delay of a release after the start of the run, s: far under the time a particle needs to move."""

TRACK_TIME_TOLERANCE_S = 1.0e-9 * 86400.0
"""Seconds of rounding allowed when the last regular track time is clipped to stop_time."""


def river_mask(model: Model) -> np.ndarray:
    """The cells the flow holds as rivers, (n,) bool.

    The Model holds them as the cells of a `stream` fixed head and as the cells of the SFR
    reaches. When the run traced no reach and holds no stream head, the channel of the
    descent is the river.
    """
    n = model.grid.n_cells
    mask = np.zeros(n, dtype=bool)
    for boundary in model.boundaries:
        if isinstance(boundary, FixedHead) and boundary.name == "stream":
            mask[np.asarray(boundary.cells, dtype=np.int64)] = True
    for network in model.rivers:
        mask[drain_cells_of(network)] = True
    if not mask.any() and model.descent is not None:
        mask |= np.asarray(model.descent.channel, dtype=bool)
    return mask


def active_planar(model: Model) -> np.ndarray:
    """The cells with at least one active layer, (n,) bool."""
    return (np.asarray(model.column.idomain) > 0).any(axis=0)


def _upstream_mask(model: Model, active: np.ndarray, quantile: float) -> np.ndarray:
    """The active cells whose ground is at or above the `quantile` of the active grounds."""
    ground = np.asarray(model.ground, dtype=float)
    valid = active & np.isfinite(ground)
    if not valid.any():
        raise SolverError(
            "the upstream release zone has no active cell with a ground elevation",
            code="E405",
        )
    cutoff = float(np.nanpercentile(ground[valid], 100.0 * float(quantile)))
    return active & (ground >= cutoff)


def _custom_cells(model: Model, cells: list[int], active: np.ndarray) -> np.ndarray:
    """The cells `cells` lists, refused when they are not active cells."""
    ids = np.asarray(cells, dtype=np.int64)
    n = model.grid.n_cells
    outside = (ids < 0) | (ids >= n)
    if outside.any():
        raise SolverError(
            f"cells holds cell ids outside the mesh (0 to {n - 1}): "
            f"{sorted(set(ids[outside].tolist()))}",
            code="E405",
        )
    inactive = ids[~active[ids]]
    if inactive.size:
        raise SolverError(
            f"cells holds cells with no active layer: {inactive.tolist()}",
            code="E405",
        )
    return np.unique(ids)


def spread_over(cells: np.ndarray, centres: np.ndarray, count: int) -> np.ndarray:
    """The `count` cells of `cells` that are the farthest apart, one per round.

    Each round takes the cell that has the largest distance to the ones already chosen, so
    the kept cells cover the zone instead of sitting in one corner of it.
    """
    cells = np.asarray(cells, dtype=np.int64)
    if cells.size <= count:
        return cells
    coords = np.asarray(centres, dtype=float)[cells]
    chosen = [int(np.argmin(((coords - coords.mean(axis=0)) ** 2).sum(axis=1)))]
    nearest_d2 = ((coords - coords[chosen[0]]) ** 2).sum(axis=1)
    while len(chosen) < count:
        farthest = int(np.argmax(nearest_d2))
        chosen.append(farthest)
        nearest_d2 = np.minimum(nearest_d2, ((coords - coords[farthest]) ** 2).sum(axis=1))
    return cells[chosen]


def release_cells(
    model: Model,
    zone: str,
    *,
    cells: list[int] | None = None,
    upstream_top_quantile: float = 0.9,
    outlet_bottom_quantile: float = 0.1,
    every: int | None = None,
    max_particles: int | None = None,
) -> np.ndarray:
    """The cells the particles are released from, one particle per cell, in cell order.

    `zone` is the `release` of the section; the other arguments are its keys of the same name.
    """
    active = active_planar(model)
    rivers = river_mask(model)
    ground = np.asarray(model.ground, dtype=float)
    if zone == "custom":
        selected = _custom_cells(model, cells or [], active)
    elif zone == "river":
        selected = np.flatnonzero(rivers & active)
    elif zone == "domain":
        selected = np.flatnonzero(active)
    elif zone == "domain_nonriver":
        selected = np.flatnonzero(active & ~rivers)
    elif zone == "upstream":
        selected = np.flatnonzero(_upstream_mask(model, active, upstream_top_quantile))
    elif zone == "upstream_nonriver":
        selected = np.flatnonzero(_upstream_mask(model, active, upstream_top_quantile) & ~rivers)
    else:  # outlet: the lowest cells of the rivers, or of the domain without rivers
        candidate = active & rivers
        if not candidate.any():
            candidate = active
        with_ground = candidate & np.isfinite(ground)
        cutoff = float(np.nanpercentile(ground[with_ground], 100.0 * float(outlet_bottom_quantile)))
        selected = np.flatnonzero(candidate & (ground <= cutoff))
    if every is not None:
        selected = selected[:: int(every)]
    if max_particles is not None and selected.size > int(max_particles):
        selected = spread_over(selected, model.grid.centres, int(max_particles))
    if selected.size == 0:
        raise SolverError(f"release {zone!r} selected no cell", code="E405")
    return np.asarray(selected, dtype=np.int64)


def packagedata(model: Model, cells: np.ndarray, local_z: float) -> list[tuple]:
    """The PRP packagedata rows: (index, (layer, cell), x, y, local_z, name) per release cell.

    The point is the cell centre, in its top active layer. A cell of three vertices is the
    exception: PRT splits a cell into sub-triangles that all meet at the centre, and a point
    exactly there is on the edge of each of them, which MODFLOW 6.8.2 still refuses ("initial
    triangle not found"); the point then moves inside one sub-triangle.
    """
    grid = model.grid
    centres = np.asarray(grid.centres, dtype=float)
    vertices = np.asarray(grid.vertices, dtype=float)
    rings = np.asarray(grid.cells, dtype=np.int64)
    layers = top_active_layer(model.column.idomain)
    rows = []
    for index, cell in enumerate(np.asarray(cells, dtype=np.int64)):
        nodes = rings[cell][rings[cell] >= 0]
        if nodes.size == 3:
            point = 0.5 * centres[cell] + 0.25 * vertices[nodes[0]] + 0.25 * vertices[nodes[1]]
        else:
            point = centres[cell]
        rows.append(
            (
                index,
                (int(layers[int(cell)]), int(cell)),
                float(point[0]),
                float(point[1]),
                float(local_z),
                f"prt_{int(cell)}",
            )
        )
    return rows


def release_times_s(model: Model, release_times: list[float] | None) -> list[float]:
    """The times the particles are released at, in s from the start of the run, sorted.

    Unset, one release at the start of the run. MODFLOW 6 takes a time that falls between two
    steps in both of them and releases the particle twice under one number, so a release after
    the start is moved by `RELEASE_DELAY_S`, inside the step that begins there.
    """
    if release_times is None:
        return [0.0]
    end = float(lengths(model.time).sum())
    times = np.unique(np.asarray(release_times, dtype=float))
    if times[-1] + RELEASE_DELAY_S >= end:
        raise SolverError(
            f"release_times holds {times[-1] / 86400.0:g} d and the run ends at "
            f"{end / 86400.0:g} d, no water moves after it; release before the end",
            code="E405",
        )
    return [0.0 if t == 0.0 else float(t) + RELEASE_DELAY_S for t in times]


def track_times_s(
    track_times: list[float] | None, track_time_step: float | None, stop_time: float | None
) -> list[float] | None:
    """The times the positions are written at, in s and sorted, None for the solver's own.

    `track_times` wins over `track_time_step`, which spaces regular times from 0 to
    `stop_time`.
    """
    if track_times is not None:
        return [float(t) for t in np.unique(track_times)]
    if track_time_step is None:
        return None
    step, stop = float(track_time_step), float(stop_time)
    values = np.arange(0.0, stop + 0.5 * step, step, dtype=float)
    values = values[values <= stop + TRACK_TIME_TOLERANCE_S]
    if not np.isclose(values[-1], stop):
        values = np.append(values, stop)
    return [float(value) for value in values]
