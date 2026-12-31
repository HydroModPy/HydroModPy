"""Ordered stream-reach routing network extracted from full-DEM flow products.

Stream links, D8 flow directions (O'Callaghan and Mark, 1984), upstream cell accumulation and
the model top elevation are assembled into an acyclic, explicitly connected reach network:

    rlen     = max(line_length_m, dem_res_m)                            [m]
    rtp      = top_dem[outlet]                                          [m]
    rgrd     = max((top_dem[head] - top_dem[outlet]) / rlen, min_slope) [m/m]
    area_km2 = acc[outlet] * dem_res_m^2 / 1e6                          [km2]

Method, in calculation order:

1. Group stream cells (`link_id > 0`) by link id; split links crossing a lake so the channel
   below a dam keeps its own link id.
2. Order each link's cells headwater-to-outlet along the D8 pointer, truncate at the first
   lake cell, and trace downstream (walking across non-stream gap cells when needed) to find
   the receiving reach, lake or domain outlet.
3. Optionally prune reaches shorter than `min_reach_length_m` while re-linking tributaries.
4. Number reaches downstream-increasing (`ifno`, 0-based) by Kahn's topological sort
   (Kahn, 1962), so every reach feeds a strictly larger `ifno`.

Assumptions and units: aligned regular DEM rasters in a projected CRS, Whitebox D8 pointer
codes (`D8_WBT`), lengths and elevations in m, slopes dimensionless (m/m), areas in km2.
Streambed top is read on the model top so routing matches the groundwater surface.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import numpy as np

from hydromodpy.errors import TerrainError
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.engine import D8_WBT
from hydromodpy.terrain.lakes import burn
from hydromodpy.terrain.streams import SQUARE_METRES_PER_KM2


# %% reaches and their rule
@dataclass(frozen=True)
class Reach:
    """One stream reach running headwater-to-outlet in the projected CRS.

    `ifno` is the 0-based downstream-increasing index, `upstream` and `downstream` hold
    connected `ifno` values, `rlen` is length (m), `rtp` is outlet streambed top (m), `rgrd`
    is floored slope (m/m), `area_km2` is outlet drainage area (km2), and `terminal_lake` is
    the lake a reach ends in, from 0 in the order of `lakes`, when `is_terminal_to_lake` is True.

    Parameters
    ----------
    ifno : int
        Index of the reach, from 0, increasing downstream.
    line : object
        Line from headwater to outlet (shapely), in the projected CRS.
    rlen : float
        Length of the reach, in m.
    rtp : float
        Streambed top at the outlet, in m.
    rgrd : float
        Slope of the streambed, in m/m, at least the minimum slope.
    strahler : int
        Strahler order at the outlet, 1 without an order raster.
    area_km2 : float
        Drainage area at the outlet, in km2.
    upstream : tuple[int, ...]
        `ifno` of the reaches that drain into this one.
    downstream : tuple[int, ...]
        `ifno` of the receiving reach, empty when none.
    is_terminal_to_lake : bool
        True when the reach ends in a lake.
    terminal_lake : int | None, optional
        Index from 0 of the lake the reach ends in, in the order of `lakes`, None when there is no
        such lake or its index is unknown.
    """

    ifno: int
    line: object
    rlen: float
    rtp: float
    rgrd: float
    strahler: int
    area_km2: float
    upstream: tuple[int, ...]
    downstream: tuple[int, ...]
    is_terminal_to_lake: bool
    terminal_lake: int | None = None


@dataclass(frozen=True)
class ReachNetwork:
    """Topologically ordered stream reaches and the WKT string of their projected CRS.

    Parameters
    ----------
    reaches : tuple[Reach, ...]
        Reaches in downstream order.
    crs_wkt : str
        WKT string of the projected CRS.
    """

    reaches: tuple[Reach, ...]
    crs_wkt: str


@dataclass(frozen=True)
class ReachRule:
    """Constraints on the reaches, the keys of a [model.streams.<name>] table.

    Parameters
    ----------
    min_slope : float, optional
        Smallest bed slope, in m/m, the `min_slope` key.
    min_reach_length_m : float, optional
        Shortest reach kept, in m, the `min_reach_length` key.
    max_gap_cells : int, optional
        Largest number of cells walked below a reach, past cells of no river, before it ends with
        nothing downstream.
    """

    min_slope: float = 1.0e-4
    min_reach_length_m: float = 0.0
    # cells walked below a reach, past cells of no river, before it ends with nothing downstream
    max_gap_cells: int = 2000


# %% the cells of a link
def _downstream_cell(row: int, col: int, d8: np.ndarray) -> tuple[int, int] | None:
    """Return the D8 receiver `(row, col)` of `(row, col)`, or None at a pit or grid border.

    Parameters
    ----------
    row : int
        Row of the cell.
    col : int
        Column of the cell.
    d8 : np.ndarray
        D8 pointer grid in the Whitebox codes. From `terrain.reaches._array`.

    Returns
    -------
    tuple[int, int] | None
        Receiver (row, col), or None at a pit or grid border.
    """
    offset = D8_WBT.get(int(d8[row, col]))
    if offset is None:
        return None
    next_row, next_col = row + offset[0], col + offset[1]
    if 0 <= next_row < d8.shape[0] and 0 <= next_col < d8.shape[1]:
        return next_row, next_col
    return None


def _cell_xy(row: int, col: int, transform) -> tuple[float, float]:
    """Projected `(x, y)` centre (m) of raster cell `(row, col)`.

    Parameters
    ----------
    row : int
        Row of the cell.
    col : int
        Column of the cell.
    transform : affine.Affine
        Affine transform of the grid.

    Returns
    -------
    x : float
        Easting of the cell centre, in m.
    y : float
        Northing of the cell centre, in m.
    """
    x, y = transform @ (col + 0.5, row + 0.5)
    return float(x), float(y)


def _order_link_cells(cells: list[tuple[int, int]], d8: np.ndarray) -> list[tuple[int, int]]:
    """Order the cells of one stream link from headwater to outlet along the D8 pointer.

    Parameters
    ----------
    cells : list[tuple[int, int]]
        Cells (row, col) of one stream link. From `terrain.reaches._cells_by_link` or set in
        `terrain.reaches._link_reaches`.
    d8 : np.ndarray
        D8 pointer grid in the Whitebox codes. From `terrain.reaches._array`.

    Returns
    -------
    list[tuple[int, int]]
        The same cells from headwater to outlet, the cells off that path last.
    """
    cell_set = set(cells)
    has_upstream: set[tuple[int, int]] = set()
    for cell in cells:
        next_cell = _downstream_cell(cell[0], cell[1], d8)
        if next_cell is not None and next_cell in cell_set:
            has_upstream.add(next_cell)
    heads = [cell for cell in cells if cell not in has_upstream]
    start = heads[0] if heads else cells[0]
    ordered: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    current: tuple[int, int] | None = start
    while current is not None and current in cell_set and current not in seen:
        ordered.append(current)
        seen.add(current)
        current = _downstream_cell(current[0], current[1], d8)
    ordered.extend(cell for cell in cells if cell not in seen)
    return ordered


def _link_outlet_cell(
    ordered_cells: list[tuple[int, int]], d8: np.ndarray, cell_set: set[tuple[int, int]]
) -> tuple[int, int]:
    """Return the link cell whose D8 receiver leaves the link.

    Parameters
    ----------
    ordered_cells : list[tuple[int, int]]
        Cells of the link from headwater to outlet. Set in `terrain.reaches._link_reaches`.
    d8 : np.ndarray
        D8 pointer grid in the Whitebox codes. From `terrain.reaches._array`.
    cell_set : set[tuple[int, int]]
        Cells of the link. Set in `terrain.reaches._link_reaches`.

    Returns
    -------
    row : int
        Row of the outlet cell.
    col : int
        Column of the outlet cell.
    """
    for cell in reversed(ordered_cells):
        next_cell = _downstream_cell(cell[0], cell[1], d8)
        if next_cell is None or next_cell not in cell_set:
            return cell
    return ordered_cells[-1]


def _cells_by_link(link_id: np.ndarray) -> dict[int, list[tuple[int, int]]]:
    """Group positive stream-link cells by link id, refusing grids with no stream cell.

    Parameters
    ----------
    link_id : np.ndarray
        Stream link id of each cell, 0 or less off the streams. Set in
        `terrain.reaches.reach_network`.

    Returns
    -------
    dict[int, list[tuple[int, int]]]
        Cells (row, col) of each link id.

    Raises
    ------
    TerrainError
        When the raster holds no stream cell.
    """
    cells_by_link: dict[int, list[tuple[int, int]]] = {}
    rows, cols = np.where(link_id > 0)
    for row, col in zip(rows.tolist(), cols.tolist(), strict=True):
        cells_by_link.setdefault(int(link_id[row, col]), []).append((row, col))
    if not cells_by_link:
        raise TerrainError(
            "no stream cell (link_id > 0) in stream-link raster; lower the stream threshold",
            code="E1002",
        )
    return cells_by_link


def _split_links_below_lakes(
    cells_by_link: dict[int, list[tuple[int, int]]],
    link_id: np.ndarray,
    d8: np.ndarray,
    lake: np.ndarray,
) -> np.ndarray:
    """Assign a fresh link id to the segment of any link continuing downstream of a lake.

    Without splitting, truncating the link at the lake shoreline would drop the channel below
    the dam. Updates `cells_by_link` in place and returns a copied link-id raster.

    Parameters
    ----------
    cells_by_link : dict[int, list[tuple[int, int]]]
        Cells of each link id, updated in place. From `terrain.reaches._cells_by_link`.
    link_id : np.ndarray
        Stream link id raster. Set in `terrain.reaches.reach_network`.
    d8 : np.ndarray
        D8 pointer grid in the Whitebox codes. From `terrain.reaches._array`.
    lake : np.ndarray
        Boolean mask of the lake cells. Set in `terrain.reaches.reach_network`.

    Returns
    -------
    np.ndarray
        Copy of the link id raster with the new ids.
    """
    link_id = link_id.copy()
    next_link = int(link_id.max()) + 1
    for link in list(cells_by_link):
        ordered_cells = _order_link_cells(cells_by_link[link], d8)
        lake_positions = [i for i, cell in enumerate(ordered_cells) if lake[cell]]
        if not lake_positions:
            continue
        below = [cell for cell in ordered_cells[lake_positions[-1] + 1 :] if not lake[cell]]
        if not below:
            continue
        below_set = set(below)
        cells_by_link[link] = [cell for cell in cells_by_link[link] if cell not in below_set]
        cells_by_link[next_link] = below
        for cell in below:
            link_id[cell] = next_link
        next_link += 1
    return link_id


# %% attributes and downstream links
def _reach_attributes(
    link: int,
    ordered: list[tuple[int, int]],
    outlet: tuple[int, int],
    *,
    d8: np.ndarray,
    acc: np.ndarray,
    top_dem: np.ndarray,
    transform,
    dem_res_m: float,
    strahler: np.ndarray | None,
    min_slope: float,
    cell_area_km2: float,
) -> dict:
    """Compute geometry, length (m), bed top (m), slope (m/m), Strahler order and area (km2).

    Parameters
    ----------
    link : int
        Link id, named in the refusal. Set in `terrain.reaches._link_reaches`.
    ordered : list[tuple[int, int]]
        Cells of the link from headwater to outlet. Set in `terrain.reaches._link_reaches`.
    outlet : tuple[int, int]
        Outlet cell (row, col) of the link. Set in `terrain.reaches._link_reaches`.
    d8 : np.ndarray
        D8 pointer grid in the Whitebox codes. From `terrain.reaches._array`.
    acc : np.ndarray
        Flow accumulation, in cells. From `terrain.reaches._array`.
    top_dem : np.ndarray
        Model top elevation, in m, NaN on no-data. Set in `terrain.reaches.reach_traces`.
    transform : affine.Affine
        Affine transform of the grid. Set in `terrain.reaches.reach_traces`.
    dem_res_m : float
        Side of a pixel, in m. From `Raster.dx`.
    strahler : np.ndarray | None
        Strahler order raster, None for order 1 everywhere. Set in `terrain.reaches.reach_traces`.
    min_slope : float
        Smallest bed slope, in m/m. Set in `terrain.reaches.reach_traces`.
    cell_area_km2 : float
        Area of a pixel, in km2. Set in `terrain.reaches.reach_network`.

    Returns
    -------
    dict
        Line, length, bed top, slope, Strahler order and area of the reach.

    Raises
    ------
    TerrainError
        When the model top has no data at the head or the outlet.
    """
    from shapely.geometry import LineString

    head = ordered[0]
    coords = [_cell_xy(row, col, transform) for row, col in ordered]
    if len(coords) == 1:
        next_cell = _downstream_cell(outlet[0], outlet[1], d8)
        tail = (
            _cell_xy(*next_cell, transform)
            if next_cell is not None
            else (coords[0][0] + dem_res_m, coords[0][1])
        )
        coords = [coords[0], tail]
    line = LineString(coords)
    rlen = max(float(line.length), float(dem_res_m))
    top_head = float(top_dem[head])
    top_outlet = float(top_dem[outlet])
    if not (np.isfinite(top_head) and np.isfinite(top_outlet)):
        raise TerrainError(
            f"stream link {link} reads no-data top at {head} or {outlet}; "
            "provide a model top covering the streams",
            code="E1002",
        )
    rgrd = max((top_head - top_outlet) / rlen, float(min_slope))
    order_val = 1 if strahler is None else int(max(1, int(strahler[outlet])))
    area_km2 = float(acc[outlet]) * cell_area_km2
    return {
        "line": line,
        "rlen": rlen,
        "rtp": top_outlet,
        "rgrd": rgrd,
        "strahler": order_val,
        "area_km2": area_km2,
    }


def _trace_downstream_target(
    outlet: tuple[int, int],
    d8: np.ndarray,
    link_id: np.ndarray,
    lake: np.ndarray | None,
    this_link: int,
    max_steps: int,
) -> tuple[str, tuple[int, int] | None]:
    """Walk the D8 pointer past non-stream gap cells to the next lake or distinct stream link.

    Parameters
    ----------
    outlet : tuple[int, int]
        Outlet cell (row, col) of the link. Set in `terrain.reaches._link_reaches`.
    d8 : np.ndarray
        D8 pointer grid in the Whitebox codes. From `terrain.reaches._array`.
    link_id : np.ndarray
        Stream link id raster. Set in `terrain.reaches.reach_network`.
    lake : np.ndarray | None
        Boolean mask of the lake cells, None without lakes. Set in `terrain.reaches.reach_network`.
    this_link : int
        Id of the link that is left. Set in `terrain.reaches._link_reaches`.
    max_steps : int
        Largest number of cells walked. Set in `terrain.reaches.reach_traces`.

    Returns
    -------
    kind : str
        `lake`, `link` or `none`.
    target : tuple[int, int] | None
        Cell (row, col) reached, None when `kind` is `none`.
    """
    step = _downstream_cell(outlet[0], outlet[1], d8)
    seen: set[tuple[int, int]] = set()
    steps = 0
    while step is not None and steps < max_steps:
        if step in seen:
            break
        seen.add(step)
        if lake is not None and lake[step]:
            return "lake", step
        cell_link = int(link_id[step])
        if cell_link > 0 and cell_link != this_link:
            return "link", step
        step = _downstream_cell(step[0], step[1], d8)
        steps += 1
    return "none", None


def _downstream_target(
    link: int,
    outlet: tuple[int, int],
    truncation_lake_cell: tuple[int, int] | None,
    *,
    d8: np.ndarray,
    link_id: np.ndarray,
    lake: np.ndarray | None,
    lake_label: np.ndarray | None,
    max_steps: int,
) -> tuple[int | None, bool, int | None]:
    """Determine `(downstream_link, is_terminal_to_lake, lake_index)` for one link outlet.

    Parameters
    ----------
    link : int
        Link id. Set in `terrain.reaches._link_reaches`.
    outlet : tuple[int, int]
        Outlet cell (row, col) of the link. Set in `terrain.reaches._link_reaches`.
    truncation_lake_cell : tuple[int, int] | None
        Lake cell where the link was cut, None when it was not. Set in
        `terrain.reaches._link_reaches`.
    d8 : np.ndarray
        D8 pointer grid in the Whitebox codes. From `terrain.reaches._array`.
    link_id : np.ndarray
        Stream link id raster. Set in `terrain.reaches.reach_network`.
    lake : np.ndarray | None
        Boolean mask of the lake cells, None without lakes. Set in `terrain.reaches.reach_network`.
    lake_label : np.ndarray | None
        Lake label of each cell, from 1, 0 off the lakes, None without lakes. Set in
        `terrain.reaches.reach_network`.
    max_steps : int
        Largest number of gap cells walked. Set in `terrain.reaches.reach_traces`.

    Returns
    -------
    downstream_link : int | None
        Id of the receiving link, None when none.
    is_terminal_to_lake : bool
        True when the link drains into a lake.
    lake_index : int | None
        Index of that lake from 0, None otherwise.
    """
    next_cell = _downstream_cell(outlet[0], outlet[1], d8)
    is_lake = bool(lake is not None and next_cell is not None and lake[next_cell])
    if truncation_lake_cell is not None or is_lake:
        lake_cell = truncation_lake_cell if truncation_lake_cell is not None else next_cell
        index = None if lake_label is None or lake_cell is None else int(lake_label[lake_cell]) - 1
        return None, True, index
    if next_cell is not None and int(link_id[next_cell]) > 0 and int(link_id[next_cell]) != link:
        return int(link_id[next_cell]), False, None
    # Immediate receiver is a non-stream gap cell; follow D8 until a stream link or lake.
    kind, target = _trace_downstream_target(outlet, d8, link_id, lake, link, max_steps)
    if kind == "lake":
        index = None if lake_label is None else int(lake_label[target]) - 1
        return None, True, index
    if kind == "link":
        return int(link_id[target]), False, None
    return None, False, None


def _link_reaches(
    cells_by_link: dict[int, list[tuple[int, int]]],
    *,
    link_id: np.ndarray,
    d8: np.ndarray,
    acc: np.ndarray,
    top_dem: np.ndarray,
    transform,
    dem_res_m: float,
    strahler: np.ndarray | None,
    lake: np.ndarray | None,
    lake_label: np.ndarray | None,
    min_slope: float,
    max_gap_cells: int,
    cell_area_km2: float,
) -> tuple[dict[int, dict], dict[int, int | None], dict[int, bool], dict[int, int | None]]:
    """Build reach attributes and downstream links, truncating links at lake shorelines.

    Parameters
    ----------
    cells_by_link : dict[int, list[tuple[int, int]]]
        Cells of each link id. From `terrain.reaches._cells_by_link`.
    link_id : np.ndarray
        Stream link id raster. Set in `terrain.reaches.reach_network`.
    d8 : np.ndarray
        D8 pointer grid in the Whitebox codes. From `terrain.reaches._array`.
    acc : np.ndarray
        Flow accumulation, in cells. From `terrain.reaches._array`.
    top_dem : np.ndarray
        Model top elevation, in m, NaN on no-data. Set in `terrain.reaches.reach_traces`.
    transform : affine.Affine
        Affine transform of the grid. Set in `terrain.reaches.reach_traces`.
    dem_res_m : float
        Side of a pixel, in m. From `Raster.dx`.
    strahler : np.ndarray | None
        Strahler order raster, None for order 1 everywhere. Set in `terrain.reaches.reach_traces`.
    lake : np.ndarray | None
        Boolean mask of the lake cells, None without lakes. Set in `terrain.reaches.reach_network`.
    lake_label : np.ndarray | None
        Lake label of each cell, from 1, 0 off the lakes, None without lakes. Set in
        `terrain.reaches.reach_network`.
    min_slope : float
        Smallest bed slope, in m/m. Set in `terrain.reaches.reach_traces`.
    max_gap_cells : int
        Largest number of gap cells walked. Set in `terrain.reaches.reach_traces`.
    cell_area_km2 : float
        Area of a pixel, in km2. Set in `terrain.reaches.reach_network`.

    Returns
    -------
    info : dict[int, dict]
        Attributes of each kept link.
    downstream_link : dict[int, int | None]
        Receiving link of each link, None when none.
    terminal_to_lake : dict[int, bool]
        Whether each link drains into a lake.
    terminal_lake_of : dict[int, int | None]
        Lake index of the links with a known lake.
    """
    info: dict[int, dict] = {}
    downstream_link: dict[int, int | None] = {}
    terminal_to_lake: dict[int, bool] = {}
    terminal_lake_of: dict[int, int | None] = {}
    for link, cells in cells_by_link.items():
        ordered = _order_link_cells(cells, d8)
        truncation_lake_cell = None
        if lake is not None:
            kept: list[tuple[int, int]] = []
            for cell in ordered:
                if lake[cell]:
                    truncation_lake_cell = cell
                    break
                kept.append(cell)
            ordered = kept
        if not ordered:
            continue
        cell_set = set(ordered)
        outlet = (
            ordered[-1]
            if truncation_lake_cell is not None
            else _link_outlet_cell(ordered, d8, cell_set)
        )
        info[link] = _reach_attributes(
            link,
            ordered,
            outlet,
            d8=d8,
            acc=acc,
            top_dem=top_dem,
            transform=transform,
            dem_res_m=dem_res_m,
            strahler=strahler,
            min_slope=min_slope,
            cell_area_km2=cell_area_km2,
        )
        down, to_lake, lake_index = _downstream_target(
            link,
            outlet,
            truncation_lake_cell,
            d8=d8,
            link_id=link_id,
            lake=lake,
            lake_label=lake_label,
            max_steps=max_gap_cells,
        )
        downstream_link[link] = down
        terminal_to_lake[link] = to_lake
        if lake_index is not None:
            terminal_lake_of[link] = lake_index
    return info, downstream_link, terminal_to_lake, terminal_lake_of


# %% pruning and ordering
def _prune_short_links(
    info: dict[int, dict],
    downstream_link: dict[int, int | None],
    terminal_to_lake: dict[int, bool],
    terminal_lake_of: dict[int, int | None],
    min_length_m: float,
) -> None:
    """Drop links shorter than `min_length_m` (m) and reconnect their tributaries downstream.

    Parameters
    ----------
    info : dict[int, dict]
        Attributes of each link, updated in place. From `terrain.reaches._link_reaches`.
    downstream_link : dict[int, int | None]
        Receiving link of each link, updated in place. From `terrain.reaches._link_reaches`.
    terminal_to_lake : dict[int, bool]
        Lake flag of each link, updated in place. From `terrain.reaches._link_reaches`.
    terminal_lake_of : dict[int, int | None]
        Lake index of each link, updated in place. From `terrain.reaches._link_reaches`.
    min_length_m : float
        Shortest reach kept, in m. Set in `terrain.reaches.reach_traces`.
    """
    for link in [link for link, data in info.items() if data["rlen"] < min_length_m]:
        down = downstream_link.get(link)
        for upstream, target in downstream_link.items():
            if target == link:
                downstream_link[upstream] = down
                if down is None:
                    terminal_to_lake[upstream] = terminal_to_lake.get(link, False)
                    terminal_lake_of[upstream] = terminal_lake_of.get(link)
        info.pop(link, None)
        downstream_link.pop(link, None)
        terminal_to_lake.pop(link, None)
        terminal_lake_of.pop(link, None)


def _upstream_links(
    info: dict[int, dict], downstream_link: dict[int, int | None]
) -> dict[int, list[int]]:
    """Map each kept link id to the list of kept link ids draining into it.

    Parameters
    ----------
    info : dict[int, dict]
        Attributes of each kept link. From `terrain.reaches._link_reaches`.
    downstream_link : dict[int, int | None]
        Receiving link of each link, None when none. From `terrain.reaches._link_reaches`.

    Returns
    -------
    dict[int, list[int]]
        Links that drain into each kept link.
    """
    upstream_links: dict[int, list[int]] = {link: [] for link in info}
    for link, down in downstream_link.items():
        if down is not None and down in upstream_links:
            upstream_links[down].append(link)
    return upstream_links


def _topological_downstream_order(
    info: dict[int, dict],
    downstream_link: dict[int, int | None],
    upstream_links: dict[int, list[int]],
) -> list[int]:
    """Kahn (1962) topological sort ordering every upstream link before its receiver.

    Parameters
    ----------
    info : dict[int, dict]
        Attributes of each kept link. From `terrain.reaches._link_reaches`.
    downstream_link : dict[int, int | None]
        Receiving link of each link, None when none. From `terrain.reaches._link_reaches`.
    upstream_links : dict[int, list[int]]
        Links that drain into each link. From `terrain.reaches._upstream_links`.

    Returns
    -------
    list[int]
        Link ids, each one before its receiver.

    Raises
    ------
    TerrainError
        When the reaches form a cycle.
    """
    indegree = {link: len(upstream_links[link]) for link in info}
    queue = deque(sorted(link for link, deg in indegree.items() if deg == 0))
    order: list[int] = []
    while queue:
        link = queue.popleft()
        order.append(link)
        down = downstream_link.get(link)
        if down is not None and down in indegree:
            indegree[down] -= 1
            if indegree[down] == 0:
                queue.append(down)
    if len(order) != len(info):
        cyclic = sorted(set(info) - set(order))
        raise TerrainError(
            f"stream reach graph holds a cycle among link(s) {cyclic}; "
            "condition the DEM before building reaches",
            code="E1002",
        )
    return order


def _reach_rows(
    order: list[int],
    info: dict[int, dict],
    downstream_link: dict[int, int | None],
    upstream_links: dict[int, list[int]],
    terminal_to_lake: dict[int, bool],
    terminal_lake_of: dict[int, int | None],
) -> list[Reach]:
    """Convert ordered link dicts into immutable `Reach` rows numbered 0..n-1.

    Parameters
    ----------
    order : list[int]
        Link ids from upstream to downstream. From `terrain.reaches._topological_downstream_order`.
    info : dict[int, dict]
        Attributes of each link. From `terrain.reaches._link_reaches`.
    downstream_link : dict[int, int | None]
        Receiving link of each link, None when none. From `terrain.reaches._link_reaches`.
    upstream_links : dict[int, list[int]]
        Links that drain into each link. From `terrain.reaches._upstream_links`.
    terminal_to_lake : dict[int, bool]
        Whether each link drains into a lake. From `terrain.reaches._link_reaches`.
    terminal_lake_of : dict[int, int | None]
        Lake index of the links with a known lake. From `terrain.reaches._link_reaches`.

    Returns
    -------
    list[Reach]
        Reaches numbered from 0 in that order.
    """
    ifno_of = {link: ifno for ifno, link in enumerate(order)}
    reaches: list[Reach] = []
    for link in order:
        data = info[link]
        down = downstream_link.get(link)
        downstream_ids = () if down is None or down not in ifno_of else (ifno_of[down],)
        upstream_ids = tuple(sorted(ifno_of[u] for u in upstream_links[link]))
        reaches.append(
            Reach(
                ifno=ifno_of[link],
                line=data["line"],
                rlen=data["rlen"],
                rtp=data["rtp"],
                rgrd=data["rgrd"],
                strahler=data["strahler"],
                area_km2=data["area_km2"],
                upstream=upstream_ids,
                downstream=downstream_ids,
                is_terminal_to_lake=bool(terminal_to_lake.get(link, False)),
                terminal_lake=terminal_lake_of.get(link),
            )
        )
    return reaches


# %% the network
def reach_network(
    *,
    link_id: np.ndarray,
    d8: np.ndarray,
    acc: np.ndarray,
    top_dem: np.ndarray,
    transform,
    crs_wkt: str,
    dem_res_m: float,
    strahler: np.ndarray | None = None,
    lake_mask: np.ndarray | None = None,
    min_slope: float = ReachRule.min_slope,
    min_reach_length_m: float = 0.0,
    max_gap_cells: int = ReachRule.max_gap_cells,
) -> ReachNetwork:
    """Delineate an ordered `ReachNetwork` from aligned 2-D flow arrays on one regular grid.

    `link_id` marks stream cells (> 0), `d8` holds Whitebox D8 pointer codes, `acc` is
    upstream accumulation in cells, `top_dem` is model top elevation (m), `dem_res_m` is
    pixel side (m), and `lake_mask` labels the lakes 1..k, 0 off the lakes (a boolean mask is
    one lake). The reaches count them from 0, so label 1 is lake 0.

    Parameters
    ----------
    link_id : np.ndarray
        Stream link id of each pixel, positive on the streams. Set in
        `terrain.reaches.reach_traces`.
    d8 : np.ndarray
        D8 pointer in the Whitebox codes. From `terrain.reaches._array`.
    acc : np.ndarray
        Flow accumulation, in cells. From `terrain.reaches._array`.
    top_dem : np.ndarray
        Model top elevation, in m. Set in `terrain.reaches.reach_traces`.
    transform : affine.Affine
        Affine transform of the grid. Set in `terrain.reaches.reach_traces`.
    crs_wkt : str
        WKT string of the projected CRS. Set in `terrain.reaches.reach_traces`.
    dem_res_m : float
        Side of a pixel, in m. From `Raster.dx`.
    strahler : np.ndarray | None, optional
        Strahler order raster, None for order 1 everywhere. Set in `terrain.reaches.reach_traces`.
    lake_mask : np.ndarray | None, optional
        Lake labels 1 to k, 0 off the lakes, a boolean mask being one lake, None without lakes. Set
        in `terrain.reaches.reach_traces`.
    min_slope : float, optional
        Smallest bed slope, in m/m. Set in `terrain.reaches.reach_traces`.
    min_reach_length_m : float, optional
        Shortest reach kept, in m, 0 to keep all. Set in `terrain.reaches.reach_traces`.
    max_gap_cells : int, optional
        Largest number of gap cells walked below a reach. Set in `terrain.reaches.reach_traces`.

    Returns
    -------
    ReachNetwork
        Ordered reaches and their CRS.

    Raises
    ------
    TerrainError
        When the grids differ in shape, no cell is a stream, the model top has no data or the
        reaches form a cycle.
    """
    if link_id.shape != d8.shape or link_id.shape != top_dem.shape:
        raise TerrainError(
            "link_id, d8 and top_dem must share one grid shape; align rasters on the full DEM",
            code="E1003",
        )
    cell_area_km2 = float(dem_res_m) * float(dem_res_m) / SQUARE_METRES_PER_KM2
    lake_label = None if lake_mask is None else np.asarray(lake_mask)
    lake = None if lake_label is None else (lake_label > 0)

    cells_by_link = _cells_by_link(link_id)
    if lake is not None:
        link_id = _split_links_below_lakes(cells_by_link, link_id, d8, lake)
    info, downstream_link, terminal_to_lake, terminal_lake_of = _link_reaches(
        cells_by_link,
        link_id=link_id,
        d8=d8,
        acc=acc,
        top_dem=top_dem,
        transform=transform,
        dem_res_m=dem_res_m,
        strahler=strahler,
        lake=lake,
        lake_label=lake_label,
        min_slope=min_slope,
        max_gap_cells=max_gap_cells,
        cell_area_km2=cell_area_km2,
    )
    if float(min_reach_length_m) > 0.0:
        _prune_short_links(
            info, downstream_link, terminal_to_lake, terminal_lake_of, float(min_reach_length_m)
        )
    upstream_links = _upstream_links(info, downstream_link)
    order = _topological_downstream_order(info, downstream_link, upstream_links)
    reaches = _reach_rows(
        order, info, downstream_link, upstream_links, terminal_to_lake, terminal_lake_of
    )
    return ReachNetwork(reaches=tuple(reaches), crs_wkt=str(crs_wkt))


def _array(raster: Raster, *, as_int: bool = False) -> np.ndarray:
    """Extract a raster's numpy array, replacing NaN with zero.

    Parameters
    ----------
    raster : Raster
        Raster to read.
    as_int : bool, optional
        True to cast the values to int.

    Returns
    -------
    np.ndarray
        Values with NaN replaced by 0.
    """
    values = np.nan_to_num(np.asarray(raster.values), nan=0.0)
    return values.astype(int) if as_int else values


def _wkt(crs: str) -> str:
    """Convert a CRS specification into its WKT string.

    Parameters
    ----------
    crs : str
        CRS in any form rasterio reads. From `Raster.crs`.

    Returns
    -------
    str
        WKT string.
    """
    from rasterio.crs import CRS

    return CRS.from_user_input(crs).to_wkt()


def reach_traces(
    *,
    links: Raster,
    pointer: Raster,
    accumulation: Raster,
    top: Raster,
    networks: Mapping[str, ReachRule],
    strahler: Raster | None = None,
    lakes: Sequence[object] = (),
    watershed: Sequence[object] = (),
) -> dict[str, ReachNetwork]:
    """Build one `ReachNetwork` per entry in `networks` from aligned full-DEM rasters.

    `links`, `pointer`, `accumulation` (cells), `top` (m) and optional `strahler` must share
    the exact shape and affine transform of the full DEM. `terminal_lake` of a reach
    is a place in `lakes`, where None is a lake without an outline. `watershed` restricts the
    stream links to the modelled catchment.

    Parameters
    ----------
    links : Raster
        Stream link id raster of the full DEM. From `Site.rasters`.
    pointer : Raster
        D8 pointer of the full DEM, from `Site.pointer`.
    accumulation : Raster
        Flow accumulation of the full DEM, in cells. From `Site.rasters`.
    top : Raster
        Elevations that give the streambed top, in m, from `Site.routed`.
    networks : Mapping[str, ReachRule]
        Constraints of each stream network, by name, from `[model.streams.<name>]`.
    strahler : Raster | None, optional
        Strahler order raster of the full DEM, None for order 1 everywhere. Set in
        `model.model.traces_on_the_dem`.
    lakes : Sequence[object], optional
        Polygon of each lake, None for a lake without an outline. Set in
        `model.model.traces_on_the_dem`.
    watershed : Sequence[object], optional
        Polygons of the modelled catchment that limit the stream cells, empty for no limit. Set in
        `model.model.traces_on_the_dem`.

    Returns
    -------
    dict[str, ReachNetwork]
        One reach network per entry of `networks`.

    Raises
    ------
    TerrainError
        When a raster does not match the grid of `links`, or `terrain.reaches.reach_network` refuses
        the arrays.
    """
    from affine import Affine

    rasters = {"links": links, "pointer": pointer, "accumulation": accumulation, "top": top}
    if strahler is not None:
        rasters["strahler"] = strahler
    for name, raster in rasters.items():
        if raster.transform != links.transform or raster.shape != links.shape:
            raise TerrainError(
                f"reach raster {name!r} does not match the grid of 'links'; pass full-DEM products",
                code="E1002",
            )
    transform = Affine(*links.transform)
    shape = links.shape

    lake_mask = None
    outlined = [(polygon, i + 1) for i, polygon in enumerate(lakes) if polygon is not None]
    if outlined:
        from rasterio import features

        lake_mask = features.rasterize(
            outlined,
            out_shape=shape,
            transform=transform,
            fill=0,
            dtype="int32",
        )

    link_id = _array(links, as_int=True)
    catchment = [polygon for polygon in watershed if polygon is not None]
    if catchment:
        inside = burn(((polygon, 1) for polygon in catchment), shape, transform).astype(bool)
        link_id = np.where(inside, link_id, 0)

    # Replace numeric nodata sentinels (such as -9999) with NaN so invalid bed tops fail loudly.
    top_dem = np.asarray(top.values).astype(float)
    if top.nodata is not None:
        top_dem = np.where(top_dem == float(top.nodata), np.nan, top_dem)
    crs_wkt = "" if links.crs is None else _wkt(links.crs)

    return {
        network_id: reach_network(
            link_id=link_id,
            d8=_array(pointer, as_int=True),
            acc=_array(accumulation),
            top_dem=top_dem,
            transform=transform,
            crs_wkt=crs_wkt,
            dem_res_m=links.dx,
            strahler=None if strahler is None else _array(strahler, as_int=True),
            lake_mask=lake_mask,
            min_slope=rule.min_slope,
            min_reach_length_m=rule.min_reach_length_m,
            max_gap_cells=rule.max_gap_cells,
        )
        for network_id, rule in networks.items()
    }
