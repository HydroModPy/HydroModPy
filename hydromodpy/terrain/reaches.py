"""The stream reach network of the routing, from the flow products of a site.

The stream-link raster, the D8 pointer, the flow accumulation and the model top become an
ordered, explicitly connected table of reaches. The trace follows the D8 pointer, but the
streambed elevation is read on the model top, the surface the solver sees. Nothing here
knows a grid of the solver: a reach is a line in the projected CRS and its attributes, and
the caller maps it onto its cells.

Algorithm, no recursion and no renumbering:

1. Each stream link (one id in the link raster) is one reach candidate.
2. The downstream end of a link is its cell whose D8 receiver leaves the link. Following the
   pointer from there gives the unique downstream reach, the lake or the outlet.
3. A Kahn sort numbers the reaches downstream-increasing (`ifno`, 0-based), so a reach always
   has a smaller `ifno` than the reach it feeds.
4. The geometry of a reach is sampled along its flow path, its top read on the model top.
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


@dataclass(frozen=True)
class Reach:
    """One reach. `line` runs from its head to its outlet in the projected CRS.

    `upstream` and `downstream` hold the 0-based `ifno` of the connected reaches.
    `is_terminal_to_lake` flags the reach whose flow enters a lake, and `terminal_lake` is the
    1-based number of that lake (its position in the lake list), None for a bare outlet.
    `rlen` is in m, `rtp` (streambed top) in m, `rgrd` is a slope, `area_km2` the drainage area.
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
    """Ordered, connected reaches of one network and the WKT of their CRS."""

    reaches: tuple[Reach, ...]
    crs_wkt: str


@dataclass(frozen=True)
class ReachRule:
    """What a network asks of its reaches: a floor on the gradient and on the length."""

    min_slope: float = 1e-4
    min_reach_length_m: float = 0.0


def _downstream_cell(row: int, col: int, d8: np.ndarray) -> tuple[int, int] | None:
    """Return the D8 neighbor of (row, col), or None at a pit / out of bounds."""
    code = int(d8[row, col])
    offset = D8_WBT.get(code)
    if offset is None:
        return None
    nrow, ncol = row + offset[0], col + offset[1]
    if 0 <= nrow < d8.shape[0] and 0 <= ncol < d8.shape[1]:
        return nrow, ncol
    return None


def _trace_downstream_target(
    outlet: tuple[int, int],
    d8: np.ndarray,
    link_id: np.ndarray,
    lake: np.ndarray | None,
    this_link: int,
    max_steps: int = 2000,
) -> tuple[str, tuple[int, int] | None]:
    """Follow the D8 path below a link outlet through non-stream gap cells.

    The WBT stream-link raster can drop cells (a link_id gap) between two links
    or just short of the lake, which would leave the reach a spurious inland
    outlet. Walking the D8 pointer past those gap cells reunites the fragment
    with its true continuation. Returns ('lake', cell), ('link', cell) at the
    first lake cell or different stream link reached, else ('none', None) when
    the path leaves the domain, hits a pit, or cycles.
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
        lid = int(link_id[step])
        if lid > 0 and lid != this_link:
            return "link", step
        step = _downstream_cell(step[0], step[1], d8)
        steps += 1
    return "none", None


def _cell_xy(row: int, col: int, transform) -> tuple[float, float]:
    """Return the projected (x, y) centroid of a raster cell via its affine."""
    x, y = transform @ (col + 0.5, row + 0.5)
    return float(x), float(y)


def _order_link_cells(cells: list[tuple[int, int]], d8: np.ndarray) -> list[tuple[int, int]]:
    """Order one link's cells from headwater to outlet by following the D8 path."""
    cell_set = set(cells)
    # The head cell has no in-link upstream (no other cell points into it).
    has_upstream = set()
    for cell in cells:
        nxt = _downstream_cell(cell[0], cell[1], d8)
        if nxt is not None and nxt in cell_set:
            has_upstream.add(nxt)
    heads = [cell for cell in cells if cell not in has_upstream]
    start = heads[0] if heads else cells[0]
    ordered: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    cur: tuple[int, int] | None = start
    while cur is not None and cur in cell_set and cur not in seen:
        ordered.append(cur)
        seen.add(cur)
        cur = _downstream_cell(cur[0], cur[1], d8)
    # Any cell not reached by the walk (disconnected fragment) is appended stably.
    for cell in cells:
        if cell not in seen:
            ordered.append(cell)
    return ordered


def _link_outlet_cell(
    ordered_cells: list[tuple[int, int]], d8: np.ndarray, cell_set: set[tuple[int, int]]
) -> tuple[int, int]:
    """Return the link's outlet cell (its D8 neighbor leaves the link)."""
    for cell in reversed(ordered_cells):
        nxt = _downstream_cell(cell[0], cell[1], d8)
        if nxt is None or nxt not in cell_set:
            return cell
    return ordered_cells[-1]


def _cells_by_link(link_id: np.ndarray) -> dict[int, list[tuple[int, int]]]:
    """Group the stream cells (``link_id > 0``) by link id, refusing a grid without any."""
    cells_by_link: dict[int, list[tuple[int, int]]] = {}
    rows, cols = np.where(link_id > 0)
    for row, col in zip(rows.tolist(), cols.tolist(), strict=True):
        cells_by_link.setdefault(int(link_id[row, col]), []).append((row, col))
    if not cells_by_link:
        raise TerrainError(
            "no stream cell (link_id > 0) in the stream-link raster. Lower the stream "
            "threshold or check the river network",
            code="E1002",
        )
    return cells_by_link


def _split_links_below_lakes(
    cells_by_link: dict[int, list[tuple[int, int]]],
    link_id: np.ndarray,
    d8: np.ndarray,
    lake: np.ndarray,
) -> np.ndarray:
    """Give the end of each link below a lake a new link id, return the new link raster.

    The cut at the lake would otherwise drop that end, and a release at the dam
    would find no channel to follow (it fell back on a tributary of the lake).
    *cells_by_link* is updated in place; *link_id* is copied, never changed.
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
    cell_area_km2: float,
) -> tuple[dict[int, dict], dict[int, int | None], dict[int, bool], dict[int, int | None]]:
    """The attributes and the downstream connection of every link.

    A link whose flow path enters the lake footprint is truncated at the entry
    cell; a link entirely inside the lake is dropped. Returns the attributes,
    the downstream link, the terminal-to-lake flag and the lake number, by link.
    """
    info: dict[int, dict] = {}
    downstream_link: dict[int, int | None] = {}
    terminal_to_lake: dict[int, bool] = {}
    terminal_lake_of: dict[int, int | None] = {}
    for link, cells in cells_by_link.items():
        ordered, truncation_lake_cell = _cells_before_lake(_order_link_cells(cells, d8), lake)
        if not ordered:
            continue
        truncated_at_lake = truncation_lake_cell is not None
        cell_set = set(ordered)
        outlet = ordered[-1] if truncated_at_lake else _link_outlet_cell(ordered, d8, cell_set)
        reach = _reach_attributes(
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
        down, to_lake, lake_number = _downstream_target(
            link,
            outlet,
            truncation_lake_cell,
            d8=d8,
            link_id=link_id,
            lake=lake,
            lake_label=lake_label,
        )
        downstream_link[link] = down
        terminal_to_lake[link] = to_lake
        if lake_number is not None:
            terminal_lake_of[link] = lake_number
        info[link] = reach
    return info, downstream_link, terminal_to_lake, terminal_lake_of


def _cells_before_lake(
    ordered: list[tuple[int, int]], lake: np.ndarray | None
) -> tuple[list[tuple[int, int]], tuple[int, int] | None]:
    """Cut an ordered link at the first lake cell, return the kept cells and that cell.

    The raster network continues through and below a reservoir, but the reach
    must stop at the shoreline and hand its flow to the lake. A link entirely
    inside the lake keeps no cell.
    """
    if lake is None:
        return ordered, None
    kept: list[tuple[int, int]] = []
    for cell in ordered:
        if lake[cell]:
            return kept, cell
        kept.append(cell)
    return kept, None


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
    """The line, length, bed top, gradient, order and drainage area of one reach."""
    head = ordered[0]
    coords = [_cell_xy(r, c, transform) for r, c in ordered]
    if len(coords) == 1:
        nxt = _downstream_cell(outlet[0], outlet[1], d8)
        tail = (
            _cell_xy(*nxt, transform)
            if nxt is not None
            else (coords[0][0] + dem_res_m, coords[0][1])
        )
        coords = [coords[0], tail]
    from shapely.geometry import LineString

    line = LineString(coords)
    rlen = max(float(line.length), float(dem_res_m))
    top_head = float(top_dem[head])
    top_outlet = float(top_dem[outlet])
    if not (np.isfinite(top_head) and np.isfinite(top_outlet)):
        raise TerrainError(
            f"stream link {link} reads a no-data model top at {head} / {outlet}. "
            "Use a model top that covers the stream network",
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


def _downstream_target(
    link: int,
    outlet: tuple[int, int],
    truncation_lake_cell: tuple[int, int] | None,
    *,
    d8: np.ndarray,
    link_id: np.ndarray,
    lake: np.ndarray | None,
    lake_label: np.ndarray | None,
) -> tuple[int | None, bool, int | None]:
    """Where one reach drains: (downstream link, terminal to a lake, 1-based lake number).

    The lake number tags the specific lake the reach drains into, so the builder
    can route the MVR per terminal reach instead of per network.
    """
    nxt = _downstream_cell(outlet[0], outlet[1], d8)
    is_lake = bool(lake is not None and nxt is not None and lake[nxt])
    if truncation_lake_cell is not None or is_lake:
        lake_cell = truncation_lake_cell if truncation_lake_cell is not None else nxt
        return None, True, _lake_number(lake_label, lake_cell)
    if nxt is not None and int(link_id[nxt]) > 0 and int(link_id[nxt]) != link:
        return int(link_id[nxt]), False, None
    # The immediate D8 neighbor is a non-stream gap cell (or None). Follow
    # the D8 path through the gap: WBT link rasters drop cells between links
    # and short of the lake, so a fragment that looks like an inland outlet
    # usually continues to its true downstream link or to the lake a few
    # cells on. Only a path that genuinely leaves the domain is a true bare
    # outlet, and that leaves the model by EXT-OUTFLOW (not teleported to
    # the lake from mid-catchment).
    kind, target = _trace_downstream_target(outlet, d8, link_id, lake, link)
    if kind == "lake":
        return None, True, _lake_number(lake_label, target)
    if kind == "link":
        return int(link_id[target]), False, None
    # A genuine bare outlet: the D8 path leaves the domain / pits without
    # reaching a link or lake. The solver mover builder decides its fate
    # (nearest lake in a lake-coupled catchment, else EXT-OUTFLOW), where
    # the final reach geometry and the lake cells are known.
    return None, False, None


def _lake_number(lake_label: np.ndarray | None, cell: tuple[int, int] | None) -> int | None:
    """The 1-based lake number at *cell*, ``None`` without a label or a cell."""
    return None if lake_label is None or cell is None else int(lake_label[cell])


def _reach_rows(
    order: list[int],
    info: dict[int, dict],
    downstream_link: dict[int, int | None],
    upstream_links: dict[int, list[int]],
    terminal_to_lake: dict[int, bool],
    terminal_lake_of: dict[int, int | None],
) -> list[Reach]:
    """One row per kept link, its ``ifno`` its rank in *order*."""
    ifno_of = {link: ifno for ifno, link in enumerate(order)}
    reaches: list[Reach] = []
    for link in order:
        data = info[link]
        down = downstream_link.get(link)
        # A downstream link dropped at delineation (entirely inside the lake)
        # leaves no reach to connect to.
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


def _prune_short_links(
    info: dict[int, dict],
    downstream_link: dict[int, int | None],
    terminal_to_lake: dict[int, bool],
    terminal_lake_of: dict[int, int | None],
    min_length_m: float,
) -> None:
    """Drop reaches shorter than ``min_length_m``, re-linking around them."""
    short = [link for link, data in info.items() if data["rlen"] < min_length_m]
    for link in short:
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
    """The links that drain into each kept link."""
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
    """Kahn topological sort so upstream reaches precede their downstream reach."""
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
        # A cycle should not occur on a D8 tree; fall back to a stable order.
        order = list(info)
    return order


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
    min_slope: float = 1e-4,
    min_reach_length_m: float = 0.0,
) -> ReachNetwork:
    """Delineate an ordered reach network from aligned arrays of one grid.

    `link_id` marks stream cells with a positive link id. `acc` is the D8 accumulation in
    cells. `top_dem` is the model top, the only array read for an elevation. `transform` is
    an affine (rasterio order). `lake_mask` labels lake cells with the 1-based lake number,
    0 elsewhere, a boolean mask also works and reads as lake 1.
    """
    if link_id.shape != d8.shape or link_id.shape != top_dem.shape:
        raise TerrainError(
            "link_id, d8 and top_dem must share one grid shape. Build them on one grid",
            code="E1003",
        )
    cell_area_km2 = float(dem_res_m) * float(dem_res_m) / 1_000_000.0
    lake_label = None if lake_mask is None else np.asarray(lake_mask)
    lake = None if lake_label is None else (lake_label > 0)

    cells_by_link = _cells_by_link(link_id)
    # A link that runs through a lake keeps its end below the dam as a link of its own.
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
    values = np.nan_to_num(np.asarray(raster.values), nan=0.0)
    return values.astype(int) if as_int else values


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
    """Return one `ReachNetwork` per network id from the full-grid flow products.

    The four rasters (and `strahler` when given) must share one transform and shape, those of
    the whole DEM and never of a clipped one. `accumulation` is in cells. `top` is the model
    top, its no-data value is read as NaN. `lakes` are the lake polygons in the order the
    caller numbers them, each is burnt with its 1-based position so a terminal reach knows its
    lake. `watershed` polygons keep only the links inside the modelled catchment.
    """
    from affine import Affine

    rasters = {"links": links, "pointer": pointer, "accumulation": accumulation, "top": top}
    if strahler is not None:
        rasters["strahler"] = strahler
    for name, raster in rasters.items():
        if raster.transform != links.transform or raster.shape != links.shape:
            raise TerrainError(
                f"the reach rasters are misaligned, {name!r} does not share the grid of "
                "'links'. Use the full DEM-grid products, never the clipped ones",
                code="E1002",
            )
    transform = Affine(*links.transform)
    shape = links.shape

    lake_mask = None
    polygons = [polygon for polygon in lakes if polygon is not None]
    if polygons:
        # A later lake wins on the rare overlap, harmless for disjoint footprints.
        from rasterio import features

        lake_mask = features.rasterize(
            ((polygon, index) for index, polygon in enumerate(polygons, start=1)),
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

    # A sentinel such as -9999 is finite, a bed read on it would sit kilometres underground.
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
        )
        for network_id, rule in networks.items()
    }


def _wkt(crs: str) -> str:
    from rasterio.crs import CRS

    return CRS.from_user_input(crs).to_wkt()
