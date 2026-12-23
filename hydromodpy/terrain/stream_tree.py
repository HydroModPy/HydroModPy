"""The river network as a tree of cells: prune it, order it, number its links, draw its lines.

The stream cells and the D8 pointer make a tree. It starts at the headwaters, the stream cells
that no other stream cell drains to, and joins at the confluences. Each function walks this
tree downstream. Lengths are in m, between cell centres.

Only the stream cells are visited, one cell in a hundred or less, so plain Python is fast enough.

Sources
-------
Adapted from WhiteboxTools, by John Lindsay, MIT License (see NOTICE), at commit 3d7c73cf.
Each file below is in
https://github.com/jblindsay/whitebox-tools/tree/3d7c73cf562b6c58d2649c37f570e3e9a90322f2/whitebox-tools-app/src/tools/stream_network_analysis

- `remove_short_streams` from remove_short_streams.rs
- `stream_links` from stream_link_id.rs
- `streams_to_lines` from raster_streams_to_vector.rs

Translated from Rust to Python around one shared tree, results unchanged. `strahler_order` is
written from the definition of Strahler (1957) and copies no code.

Strahler, A. N. (1957). Quantitative analysis of watershed geomorphology. Transactions of the
American Geophysical Union, 38, 913-920.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from math import hypot
from typing import Any

import numpy as np

from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.engine import D8_WBT, NODATA


@dataclass(frozen=True)
class StreamTree:
    """The stream cells of a grid, by flat index."""

    downstream: dict[int, int]
    """Stream cell -> the stream cell it drains to, -1 when it drains to none."""
    donors: dict[int, int]
    """Stream cell -> how many stream cells drain to it: 0 at a headwater, 2 or more at a
    confluence."""

    @property
    def headwaters(self) -> list[int]:
        """The cells where a stream starts, in the order of the rows."""
        return [cell for cell, count in self.donors.items() if count == 0]


def _stream_cells(streams: Raster) -> np.ndarray:
    """Mask of the stream cells: a positive value that is not no-data."""
    values = streams.values
    mask = values > 0
    return mask if streams.nodata is None else mask & (values != streams.nodata)


def stream_tree(pointer: Raster, streams: Raster) -> StreamTree:
    """The tree of the stream cells, joined by the D8 pointer."""
    mask = _stream_cells(streams)
    rows, cols = mask.shape
    downstream: dict[int, int] = {}
    for row, col in np.argwhere(mask).tolist():
        to = -1
        if (code := int(pointer.values[row, col])) in D8_WBT:
            to_row, to_col = row + D8_WBT[code][0], col + D8_WBT[code][1]
            if 0 <= to_row < rows and 0 <= to_col < cols and mask[to_row, to_col]:
                to = to_row * cols + to_col
        downstream[row * cols + col] = to
    donors = dict.fromkeys(downstream, 0)
    for to in downstream.values():
        if to >= 0:
            donors[to] += 1
    return StreamTree(downstream, donors)


def _downstream(tree: StreamTree) -> Iterator[tuple[int, int, int]]:
    """Each stream cell that drains to another, with that cell and its donors not visited yet.

    A cell comes after all its donors. The last headwater comes first, and its stream is
    followed as far down as its confluences allow."""
    waiting = dict(tree.donors)
    ready = tree.headwaters
    while ready:
        cell = ready.pop()
        to = tree.downstream[cell]
        if to >= 0:
            yield cell, to, waiting[to]
            waiting[to] -= 1
            if waiting[to] == 0:
                ready.append(to)


def _grid(cells: dict[int, int], background: np.ndarray, dtype) -> np.ndarray:
    """The values of the stream cells written on a background grid."""
    out = background.astype(dtype)
    out.ravel()[list(cells)] = list(cells.values())
    return out


def remove_short_streams(pointer: Raster, streams: Raster, min_length: float) -> Raster:
    """The streams without the ones that are `min_length` m long or less.

    At a confluence the longest stream goes on and the others end there. The length of a stream
    is measured from its headwater to the cell where it ends."""
    tree = stream_tree(pointer, streams)
    cols = pointer.shape[1]
    dx, dy = abs(pointer.transform[0]), abs(pointer.transform[4])
    stream_of = {cell: cell for cell in tree.headwaters}  # cell -> headwater of its stream
    travelled = dict.fromkeys(stream_of, 0.0)  # cell -> m from that headwater
    length_of = dict.fromkeys(stream_of, 0.0)  # headwater -> m at the end of its stream
    for cell, to, _ in _downstream(tree):
        drow, dcol = to // cols - cell // cols, to % cols - cell % cols
        length = travelled[cell] + hypot(drow * dy, dcol * dx)
        length_of[stream_of[cell]] = length
        if length > travelled.get(to, -1.0):
            travelled[to] = length
            stream_of[to] = stream_of[cell]
    kept = streams.values.copy()
    background = 0 if np.any(kept == 0) else streams.nodata
    short = [cell for cell, stream in stream_of.items() if length_of[stream] <= min_length]
    kept.ravel()[short] = background
    return Raster(kept, streams.transform, streams.crs, streams.nodata)


def strahler_order(pointer: Raster, streams: Raster) -> Raster:
    """The Strahler order of each stream cell, 0 elsewhere, no-data off the pointer.

    A headwater has order 1. Where streams meet, the order is the highest of theirs, plus one
    when two of them or more have it."""
    tree = stream_tree(pointer, streams)
    order = dict.fromkeys(tree.headwaters, 1)
    met: dict[int, list[int]] = {}  # confluence -> the orders that reached it
    for cell, to, still_to_come in _downstream(tree):
        met.setdefault(to, []).append(order[cell])
        if still_to_come == 1:
            highest = max(met[to])
            order[to] = highest + (met[to].count(highest) >= 2)
    return Raster(
        _grid(order, _background(pointer), np.int16), streams.transform, streams.crs, float(NODATA)
    )


def stream_links(pointer: Raster, streams: Raster) -> Raster:
    """The number of the link of each stream cell, 0 elsewhere, no-data off the pointer.

    A link runs from a headwater or a confluence to the next confluence. The numbers are
    distinct and some are not used."""
    tree = stream_tree(pointer, streams)
    link = {cell: number for number, cell in enumerate(tree.headwaters, start=1)}
    last = len(link) + 1
    for cell, to, still_to_come in _downstream(tree):
        if still_to_come > 1:
            last += 1
            link[to] = last
        elif to not in link:
            link[to] = link[cell]
    return Raster(
        _grid(link, _background(pointer), np.int32), streams.transform, streams.crs, float(NODATA)
    )


def _background(pointer: Raster) -> np.ndarray:
    """0 on the cells of the pointer, no-data elsewhere."""
    return np.where(pointer.values == pointer.nodata, NODATA, 0)


def streams_to_lines(streams: Raster, pointer: Raster, all_vertices: bool, clip: Any = None) -> Any:
    """The links as lines in the CRS of `pointer`, from cell centre to cell centre, cut by the
    polygon `clip` when given. A line keeps a vertex where it turns, or at every cell when
    `all_vertices`."""
    import geopandas as gpd
    from shapely.geometry import LineString

    from hydromodpy.terrain import vectors

    tree = stream_tree(pointer, streams)
    rows, cols = pointer.shape
    codes = pointer.values.ravel()
    a, _, c, _, e, f = pointer.transform

    def centre(row: int, col: int) -> tuple[float, float]:
        return c + (col + 0.5) * a, f + (row + 0.5) * e

    lines = []
    drawn: set[int] = set()
    starts = tree.headwaters
    while starts:
        cell = starts.pop()
        if cell in drawn:
            continue
        drawn.add(cell)
        points, previous = [], None
        while True:
            code = int(codes[cell])
            row, col = divmod(cell, cols)
            if all_vertices or code != previous:
                points.append(centre(row, col))
            previous = code
            to = tree.downstream[cell]
            if to < 0:
                points.append(_end(code, row, col, rows, cols, centre))
                break
            cell = to
            if tree.donors[cell] != 1:  # a confluence ends the line and starts the next one
                points.append(centre(*divmod(cell, cols)))
                starts.append(cell)
                break
        if points[-1] == points[-2]:
            points.pop()
        if len(points) > 1:
            lines.append(LineString(points))
    frame = gpd.GeoDataFrame(geometry=lines, crs=pointer.crs)
    return vectors.clip_lines(frame, clip) if clip is not None else frame


def _end(code: int, row: int, col: int, rows: int, cols: int, centre) -> tuple[float, float]:
    """The last point of a line whose last stream cell is (row, col): the cell it drains to
    beyond the streams, or its own centre when it drains nowhere."""
    if code in D8_WBT:
        row, col = row + D8_WBT[code][0], col + D8_WBT[code][1]
    return centre(row, col)
