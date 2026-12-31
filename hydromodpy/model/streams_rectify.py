"""The reaches of a traced network re-drawn along the cells of the mesh (`rectify_on_mesh`).

A river line drawn on the raster and cut by an unstructured mesh can be braided (clumps of
cells), gapped (connected reaches in cells that do not touch) or stop inside the domain. A
rectified network keeps where the water enters the rivers and re-draws the way down on the
receivers of the descent of the model top (`model/descent.py`):

- one reach per cell, each feeding one reach at most, in the same or a neighbour cell (a face,
  or also a corner on a quad mesh, as the descent steps);
- every path ends at the outlet of the descent or on the shore of a lake, so no cycle;
- side threads and lone cells are left out, their water reaches the channel as routed drainage.

The reach length rlen [m] is the distance from the cell centre to the centre of the receiving
cell, and the cell size sqrt(area) on the last reach. The bed target rtp is the cell top. Width,
slope, Strahler order and drained area come from the traced reach the path started on.
"""

from __future__ import annotations

import numpy as np

from hydromodpy.grid import Grid, neighbours
from hydromodpy.model.column import Column, top_active_layer
from hydromodpy.model.descent import Descent
from hydromodpy.model.streams_options import ReachNetworkOptions


# %% the reaches
def rectify_reaches(
    traced: list[dict],
    options: ReachNetworkOptions,
    grid: Grid,
    column: Column,
    descent: Descent,
    *,
    lake_of_cell: dict[int, int],
    spillway_cells: tuple[int, ...] = (),
) -> tuple[list[dict], list[tuple[int, int]]]:
    """The reaches and the (upstream, downstream) links of the channel on the mesh.

    `traced` are the reaches cut on the cells, in downstream order within each traced line;
    their cells are where the paths start. `lake_of_cell` gives the lake of each lake cell.
    `spillway_cells` are the dam-toe cells: the channel is drawn up to each of them.

    Parameters
    ----------
    traced : list[dict]
        Reaches cut on the cells, in downstream order within each traced line. Set in
        `model.streams.resolve_trace_network`.
    options : ReachNetworkOptions
        Table of the network in `[model.streams]`. Set in `model.model.streams_on_the_mesh`.
    grid : Grid
        Mesh the channel is drawn on, from `pipeline.mesh.mesh_of`.
    column : Column
        Layers of the mesh, with cell tops and active cells. Set in `model.model.build`.
    descent : Descent
        Receivers of the model top, from `model.descent.descent_of`.
    lake_of_cell : dict[int, int]
        Lake number, from 0, of each lake cell. Set in `model.streams.resolve_trace_network`.
    spillway_cells : tuple[int, ...], optional
        Dam-toe cells the channel is drawn up to. Set in `model.model.streams_on_the_mesh`.

    Returns
    -------
    reaches : list[dict]
        One reach per channel cell, as dicts with `cellid`, `rlen` in m and `rtp` in m.
    links : list[tuple[int, int]]
        Pairs (upstream, downstream) of reach indices.
    """
    starts: dict[int, dict] = {}
    for reach in traced:
        if reach["cellid"] is not None:
            starts.setdefault(reach["cellid"][1], reach)
    # -1 ends a path: the outlet of the descent, or a fixed-head cell with no lower neighbour.
    receiver = descent.stopping_receiver

    # 1. One path down from each traced cell, to a lake shore, the outlet or a drawn path.
    downstream: dict[int, int | None] = {}
    source: dict[int, dict] = {}
    lake_of: dict[int, int] = {}
    toes = {int(toe) for toe in spillway_cells}
    for start in starts:
        cell, reach = start, starts[start]
        while cell not in downstream:
            reach = starts.get(cell, reach)
            source[cell] = reach
            below = int(receiver[cell])
            # A dam toe shares a face with its lake, but the dam parts them.
            shore = () if cell in toes else neighbours(grid, cell)
            lake = _lake_reached(column, shore, below, lake_of_cell)
            if lake is not None:
                downstream[cell], lake_of[cell] = None, lake
                break
            downstream[cell] = below if below >= 0 else None
            if below < 0:
                break
            cell = below

    # 2-3. Side threads, then lone pieces.
    kept = _without_side_threads(downstream, grid, options.rectify_stub_max_upstream)
    kept = _without_small_pieces(downstream, kept, options.rectify_min_component_cells)
    downstream = {c: d for c, d in downstream.items() if c in kept}
    # A removed shore cell that a toe path draws again below is no longer on the shore.
    lake_of = {c: lake for c, lake in lake_of.items() if c in kept}

    # 4. The channel up to each dam toe. Lake neighbours are ignored on the way: the dam is a
    # wall, the toe drains away from the lake. A path that enters a lake adds nothing.
    active = top_active_layer(column.idomain) >= 0
    main_stem = max(starts.values(), key=lambda r: r["area_km2"], default=None)
    for toe in toes:
        cell, path = toe, {}
        while cell >= 0 and cell not in downstream and cell not in path:
            if cell in lake_of_cell or not active[cell]:
                path = {}
                break
            path[cell] = int(receiver[cell]) if receiver[cell] >= 0 else None
            cell = int(receiver[cell])
        for new in path:
            source[new] = source.get(cell, main_stem)
        if main_stem is not None:
            downstream.update(path)

    return _reaches_of(downstream, source, lake_of, grid, column)


# %% the steps
def _lake_reached(
    column: Column, shore: np.ndarray | tuple, below: int, lake_of_cell: dict[int, int]
) -> int | None:
    """The lake a channel cell hands its water to, None away from the lakes.

    `shore` are the face neighbours of the cell. A cell sharing a face with a lake is on its
    shore and discharges into it, whatever the descent does further. Between two lakes, the
    lower neighbour takes the water. A quad mesh descent can also step into a lake across a
    corner, from the cell to `below`.

    Parameters
    ----------
    column : Column
        Layers of the mesh, whose cell tops choose between two lakes. Set in `model.model.build`.
    shore : np.ndarray | tuple
        Face neighbours of the cell, empty for a dam toe. Set in
        `model.streams_rectify.rectify_reaches`.
    below : int
        Receiver of the cell, -1 for none. Set in `model.model.build`.
    lake_of_cell : dict[int, int]
        Lake number, from 0, of each lake cell. Set in `model.streams.resolve_trace_network`.

    Returns
    -------
    int | None
        Lake that takes the water of the cell, None away from the lakes.
    """
    lakes = [int(nb) for nb in shore if int(nb) in lake_of_cell]
    if lakes:
        return lake_of_cell[min(lakes, key=lambda nb: (column.top[nb], nb))]
    return lake_of_cell.get(below)


def _upstream_of(downstream: dict[int, int | None]) -> dict[int, list[int]]:
    """The cells feeding each channel cell.

    Parameters
    ----------
    downstream : dict[int, int | None]
        Cell each channel cell feeds, None at the end of a path. Set in
        `model.streams_rectify.rectify_reaches`.

    Returns
    -------
    dict[int, list[int]]
        Channel cells feeding each channel cell.
    """
    upstream: dict[int, list[int]] = {cell: [] for cell in downstream}
    for cell, below in downstream.items():
        if below in upstream:
            upstream[below].append(cell)
    return upstream


def _without_side_threads(
    downstream: dict[int, int | None], grid: Grid, max_upstream: int
) -> set[int]:
    """The channel cells left once the side threads of a braided band are removed.

    A head cell with at most `max_upstream` channel cells above it, sharing a face with a
    cell that drains more and is not the one it feeds, runs beside the channel. Such cells are
    removed from the head down. A negative `max_upstream` keeps every cell.

    Parameters
    ----------
    downstream : dict[int, int | None]
        Cell each channel cell feeds, None at the end of a path. Set in
        `model.streams_rectify.rectify_reaches`.
    grid : Grid
        Mesh that gives the face neighbours. From `Given.grid`.
    max_upstream : int
        Most channel cells above a head cell of a side thread, negative to keep every cell. From
        `ReachNetworkOptions.rectify_stub_max_upstream`.

    Returns
    -------
    set[int]
        Channel cells left.
    """
    upstream = _upstream_of(downstream)
    drained = dict.fromkeys(downstream, 0)
    pending = {cell: len(up) for cell, up in upstream.items()}
    ready = [cell for cell, count in pending.items() if count == 0]
    while ready:
        cell = ready.pop()
        below = downstream[cell]
        if below is not None:
            drained[below] += 1 + drained[cell]
            pending[below] -= 1
            if pending[below] == 0:
                ready.append(below)

    kept = set(downstream)
    removed = True
    while removed:
        removed = False
        for cell in sorted(kept, key=drained.get):
            if drained[cell] > max_upstream or any(up in kept for up in upstream[cell]):
                continue
            if any(
                int(nb) != downstream[cell] and int(nb) in kept and drained[int(nb)] > drained[cell]
                for nb in neighbours(grid, cell)
            ):
                kept.remove(cell)
                removed = True
    return kept


def _without_small_pieces(
    downstream: dict[int, int | None], kept: set[int], min_cells: int
) -> set[int]:
    """The kept cells that belong to a connected piece of at least `min_cells` cells.

    Parameters
    ----------
    downstream : dict[int, int | None]
        Cell each channel cell feeds, None at the end of a path. Set in
        `model.streams_rectify.rectify_reaches`.
    kept : set[int]
        Channel cells that are candidates to stay. Set in `model.streams_rectify.rectify_reaches`.
    min_cells : int
        Fewest cells of a connected piece for it to stay. From
        `ReachNetworkOptions.rectify_min_component_cells`.

    Returns
    -------
    set[int]
        Cells of the large enough pieces.
    """
    linked: dict[int, list[int]] = {cell: [] for cell in kept}
    for cell in kept:
        below = downstream[cell]
        if below in kept:
            linked[cell].append(below)
            linked[below].append(cell)
    seen: set[int] = set()
    large: set[int] = set()
    for start in kept:
        if start in seen:
            continue
        piece, stack = {start}, [start]
        while stack:
            for other in linked[stack.pop()]:
                if other not in piece:
                    piece.add(other)
                    stack.append(other)
        seen |= piece
        if len(piece) >= min_cells:
            large |= piece
    return large


def _reaches_of(
    downstream: dict[int, int | None],
    source: dict[int, dict],
    lake_of: dict[int, int],
    grid: Grid,
    column: Column,
) -> tuple[list[dict], list[tuple[int, int]]]:
    """One reach per channel cell, and the links between them.

    Parameters
    ----------
    downstream : dict[int, int | None]
        Cell each channel cell feeds, None at the end of a path. Set in
        `model.streams_rectify.rectify_reaches`.
    source : dict[int, dict]
        Traced reach whose attributes each channel cell takes. Set in
        `model.streams_rectify.rectify_reaches`.
    lake_of : dict[int, int]
        Lake number of the channel cells that end in a lake. Set in
        `model.streams_rectify.rectify_reaches`.
    grid : Grid
        Mesh that gives the cell centres and areas. From `Given.grid`.
    column : Column
        Layers of the mesh, with cell tops and active cells. Set in `model.model.build`.

    Returns
    -------
    reaches : list[dict]
        One reach per channel cell, as dicts.
    links : list[tuple[int, int]]
        Pairs (upstream, downstream) of reach indices.
    """
    layer = top_active_layer(column.idomain)
    fed = set(downstream.values())
    index = {cell: i for i, cell in enumerate(downstream)}
    reaches = []
    for cell, below in downstream.items():
        length = (
            np.sqrt(grid.area[cell])
            if below is None
            else np.hypot(*(grid.centres[below] - grid.centres[cell]))
        )
        reaches.append(
            {
                **source[cell],
                "cellid": (int(layer[cell]), cell),
                "rlen": float(length),
                "rtp": float(column.top[cell]),
                "is_headwater": cell not in fed,
                "is_terminal_to_lake": cell in lake_of,
                "terminal_lake": lake_of.get(cell),
            }
        )
    links = [(index[c], index[d]) for c, d in downstream.items() if d is not None]
    return reaches, links
