"""The descent of the ground on the cells: the routing copy of the top and its receiver graph.

The kernel lives in `terrain/descent.py` and `terrain/routing.py`; this file wires it on the
model grid and exposes the arrays the drains and the reaches walk: one receiver per routable
cell, the flood seeds, the basin and the dam feet.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

import numpy as np

from hydromodpy.errors import ConfigError
from hydromodpy.events import warn
from hydromodpy.grid import Grid, geometry
from hydromodpy.model.column import Column, top_active_layer
from hydromodpy.terrain.dem import Site
from hydromodpy.terrain.descent import (
    Descent as Kernel,
)
from hydromodpy.terrain.descent import (
    build_descent,
    channel_exits,
    dam_foot_cells,
    descent_basin,
    fill_depressions_on_graph,
    pin_channel,
    read_channel_tree,
    stopping_receiver,
)
from hydromodpy.terrain.network import catchment_mismatch
from hydromodpy.terrain.routing import (
    DescentNumbers,
    accumulate_on_downhill_graph,
    cell_adjacency_from_face_connectivity,
    domain_edge_cells,
    resolve_outlet,
)
from hydromodpy.terrain.streams import ACCUMULATION, active_channel


# %% the descent
@dataclass(frozen=True)
class Descent:
    """The routing copy of the top and its receiver graph.

    Parameters
    ----------
    receiver : np.ndarray
        Receiver of each cell, (n,), -1 at an outlet or off the graph.
    surface : np.ndarray
        Filled routing copy of the top, (n,).
    base_level : np.ndarray
        Flood seeds, the rim and the declared constant-head cells, (n,).
    constant_head : np.ndarray
        Seeds that hold a fixed head, (n,).
    raised : np.ndarray
        True where the flood raised the cell, (n,).
    channel : np.ndarray
        True on the channel cells, (n,).
    pinned : np.ndarray
        True on the channel cells whose receiver is their pin, (n,).
    epsilon : float
        Rise of the flood between a cell and its receiver, in m.
    dam_foot : np.ndarray
        Cells below the dams, (k,).
    n_raised : int
        Number of cells the flood raised.
    max_raise_m : float
        Largest raise, in m.
    n_lake_flooded : int
        Number of lake cells the flood raised.
    max_lake_flood_m : float
        Largest raise of a lake cell, in m.
    n_pinned_raised : int
        Number of pinned cells the flood raised.
    max_pinned_raise_m : float
        Largest raise of a pinned cell, in m.
    basin : np.ndarray | None
        Cells that drain through the outlet, (n,).
    basin_outlet : int | None
        Cell id of the outlet of the basin.
    basin_rule : str
        Rule that found the outlet, `near_point`, `within_polygon` or `largest_basin`.
    basin_area_m2 : float | None
        Area of the basin, in m2.
    basin_seeded_at_outlet : bool
        True when the flood was seeded at the outlet.
    catchment_fraction : np.ndarray | None
        Share of each cell area inside the watershed polygon, (n,), None without a catchment.
    stopping_receiver : np.ndarray
        Receiver that is -1 on constant head, where water leaves the model, (n,).
    lake_of : np.ndarray
        0-based lake number of each cell, (n,), -1 off the lakes.
    """

    receiver: np.ndarray  # int64 (n,)
    surface: np.ndarray  # float64 (n,)
    base_level: np.ndarray  # bool (n,)
    constant_head: np.ndarray  # bool (n,)
    raised: np.ndarray  # bool (n,)
    channel: np.ndarray  # bool (n,)
    pinned: np.ndarray  # bool (n,)
    epsilon: float  # m
    dam_foot: np.ndarray  # int64 (k,)
    n_raised: int
    max_raise_m: float
    n_lake_flooded: int
    max_lake_flood_m: float
    n_pinned_raised: int
    max_pinned_raise_m: float
    basin: np.ndarray | None  # bool (n,)
    basin_outlet: int | None
    basin_rule: str  # how the outlet was found: near_point, within_polygon, largest_basin
    basin_area_m2: float | None
    basin_seeded_at_outlet: bool
    catchment_fraction: np.ndarray | None  # float64 (n,), None without a catchment
    stopping_receiver: np.ndarray  # int64 (n,)
    lake_of: np.ndarray  # int64 (n,), -1 off the lakes


def catchment_cells(descent: Descent | None) -> np.ndarray | None:
    """The cells that drain to the outlet, bool (n,), the support of what a gauge sees.

    None without a delineated catchment: the largest basin of a synthetic domain has no gauge.

    Parameters
    ----------
    descent : Descent | None
        Descent of the model, from `model.descent.descent_of`.

    Returns
    -------
    np.ndarray | None
        Boolean mask (n,) of these cells, or None.
    """
    if descent is None or descent.basin is None or descent.basin_rule == "largest_basin":
        return None
    return descent.basin if descent.basin.any() else None


def channel_exits_of(grid: Grid, site: Site) -> object | None:
    """The river network A read on the cells of `grid`, None when the run traced none.

    A is the active network, pruned when pruning is on, with its D8 pointer and its
    accumulation on the same DEM grid.

    Parameters
    ----------
    grid : Grid
        Mesh of the model. Set in `model.descent.descent_of`.
    site : Site
        Site with its stream rasters and D8 pointer. From `pipeline.prepare.model_site_of`.

    Returns
    -------
    object | None
        Exits of the channel on the cells, or None.
    """
    from hydromodpy.mesh.cells import rasterize_cell_ids

    rasters = site.rasters
    link, accumulation = active_channel(site), rasters.get(ACCUMULATION)
    if link is None or accumulation is None:
        return None
    vertices = np.asarray(grid.vertices, dtype=float)
    bounds = (
        float(vertices[:, 0].min()),
        float(vertices[:, 1].min()),
        float(vertices[:, 0].max()),
        float(vertices[:, 1].max()),
    )
    tree = read_channel_tree(link, site.pointer, accumulation, bounds)
    if not np.any(tree.link):
        return None
    labels = rasterize_cell_ids(grid, transform=tree.transform, out_shape=tree.link.shape)
    return channel_exits(tree, labels, n_cells=grid.n_cells)


def _watershed_mask(grid: Grid, site: Site) -> np.ndarray | None:
    """The cells whose centre the watershed polygon covers, None without one.

    Parameters
    ----------
    grid : Grid
        Mesh of the model. Set in `model.descent.descent_of`.
    site : Site
        Site with its outline polygons. From `pipeline.prepare.model_site_of`.

    Returns
    -------
    np.ndarray | None
        Boolean mask (n,), or None.
    """
    from hydromodpy.mesh.cells import vector_cell_mask

    polygon = site.polygons.get("watershed")
    if polygon is None:
        return None
    mask = vector_cell_mask(grid, [polygon], geometry_crs=site.crs, rule="centroid")
    return mask if mask.any() else None


def descent_of(
    grid: Grid,
    column: Column,
    *,
    lake_of: np.ndarray | None = None,
    constant_head: np.ndarray | None = None,
    site: Site | None = None,
    extent: str = "box",
    spillway_seeds: dict[str, int] | None = None,
    numbers: DescentNumbers = DescentNumbers(),
) -> Descent:
    """Build the descent on the final column.

    It gives the filled top, the receivers, the basin and the dam feet.

    `lake_of` numbers the lake cells (0-based, in the lake order of the build), -1 off
    them; a column is routable when it is active or holds a lake cell. `constant_head`
    marks the fixed-head cells, the seeds of the flood beside the rim. When the domain is
    the catchment (`extent = "catchment"`), the descent is flooded twice: once on
    the rim to find the outlet, once seeded at it. `spillway_seeds` maps each lake with a
    spillway to its dam-toe cell.

    Parameters
    ----------
    grid : Grid
        Mesh of the model. From `Prepared.grid` or set in `pipeline.trial._of_trial`.
    column : Column
        Final column of the model. Set in `model.model.build`.
    lake_of : np.ndarray | None, optional
        0-based lake number of each cell, -1 off the lakes, None without lakes. From
        `model.model.dig_the_lakes`.
    constant_head : np.ndarray | None, optional
        True on the fixed-head cells, None for none. From `model.model._mask`.
    site : Site | None, optional
        Site with its streams, outlet and polygons, None for none. From
        `pipeline.prepare.model_site_of`.
    extent : str, optional
        `box`, or `catchment` to flood a second time from the outlet. From `Prepared.project` or
        `config.load.project_of`.
    spillway_seeds : dict[str, int] | None, optional
        Dam-toe cell of each lake with a spillway, by lake name. From `model.lakes.spillway_seeds`.
    numbers : DescentNumbers, optional
        Fill rise and outlet snap rings of the descent. From `Prepared.project` or
        `config.load.project_of`.

    Returns
    -------
    Descent
        Descent of the ground on the cells.
    """
    if site is not None and grid.crs is None:
        grid = replace(grid, crs=site.crs)
    n = grid.n_cells
    lakes = (
        np.full(n, -1, dtype=np.int64)
        if lake_of is None
        else np.asarray(lake_of, dtype=np.int64).reshape(-1)
    )
    routable = (np.asarray(column.idomain) > 0).any(axis=0) | (lakes >= 0)
    chd = np.zeros(n, dtype=bool) if constant_head is None else np.asarray(constant_head, bool)
    exits = channel_exits_of(grid, site) if site is not None else None
    pinned_receiver = channel = None
    if exits is not None:
        pinned_receiver, channel = pin_channel(exits, routable=routable, lake_of=lakes)
    geo = geometry(grid)
    top = np.asarray(column.top, dtype=float).reshape(-1)

    def flood(outlet: int | None) -> Kernel:
        """Flood the descent with a given outlet.

        Parameters
        ----------
        outlet : int | None
            Cell id of the outlet seed, None to seed on the rim. From
            `terrain.routing.resolve_outlet`.

        Returns
        -------
        Kernel
            Filled descent of `terrain.descent.build_descent`.
        """
        return build_descent(
            top,
            geo.padded,
            centroids=grid.centres,
            routable=routable,
            base_level=chd,
            lake_of=lakes,
            pinned_receiver=pinned_receiver,
            channel=channel,
            epsilon=numbers.fill_rise,
            outlet=outlet,
        )

    near = site.outlet if site is not None else None
    # The catchment outline polygon, None for a synthetic geographic.
    within = _watershed_mask(grid, site) if site is not None and not site.synthetic else None
    if within is not None:
        within = within & routable
        if not within.any():
            within = None
    kernel = flood(None)
    seeded = False
    if extent == "catchment" and (near is not None or within is not None):
        outlet = resolve_outlet(
            kernel.metric,
            near=near,
            within=within,
            adjacency=kernel.adjacency,
            rings=numbers.snap_rings,
            cell_area_m2=grid.area,
        )
        kernel = flood(outlet)
        seeded = True
    basin = descent_basin(
        kernel,
        cell_area_m2=grid.area,
        near=near,
        within=within,
        seeded_at_outlet=seeded,
        rings=numbers.snap_rings,
    )
    if within is not None and basin.is_catchment:
        limit = numbers.basin_mismatch
        _warn_of_another_basin(kernel, basin.mask, within, grid.area, limit, near is not None)
    fraction = None
    if basin.is_catchment and site is not None:
        polygon = site.polygons.get("watershed")
        if polygon is not None:
            from hydromodpy.mesh.cells import cell_area_fraction

            fraction = cell_area_fraction(grid, [polygon], geometry_crs=site.crs)
    foot = dam_foot_cells(kernel, spillway_seeds or {})
    return Descent(
        receiver=kernel.receiver,
        surface=kernel.surface,
        base_level=kernel.base_level,
        constant_head=kernel.constant_head,
        raised=kernel.raised,
        channel=kernel.channel,
        pinned=kernel.pinned,
        epsilon=float(numbers.fill_rise),
        dam_foot=foot,
        n_raised=kernel.n_raised,
        max_raise_m=kernel.max_raise_m,
        n_lake_flooded=kernel.n_lake_flooded,
        max_lake_flood_m=kernel.max_lake_flood_m,
        n_pinned_raised=kernel.n_pinned_raised,
        max_pinned_raise_m=kernel.max_pinned_raise_m,
        basin=basin.mask,
        basin_outlet=int(basin.outlet),
        basin_rule=str(basin.rule),
        basin_area_m2=float(basin.area_m2),
        basin_seeded_at_outlet=bool(basin.seeded_at_outlet),
        catchment_fraction=fraction,
        stopping_receiver=stopping_receiver(kernel),
        lake_of=lakes,
    )


def _warn_of_another_basin(
    kernel: Kernel,
    basin: np.ndarray,
    within: np.ndarray,
    area: np.ndarray,
    limit: float,
    outlet_known: bool,
) -> None:
    """Warn when the basin on the mesh is not the catchment read on the DEM.

    Parameters
    ----------
    kernel : Kernel
        Filled descent of the ground. Set in `model.descent.descent_of`.
    basin : np.ndarray
        True on the cells that drain to the outlet on the mesh, (n,). From `DescentBasin.mask`.
    within : np.ndarray
        True on the cells of the catchment of the DEM, (n,). From `model.descent._watershed_mask`.
    area : np.ndarray
        Area of each cell in m2, from `Grid.area`.
    limit : float
        Share of the area above which the difference is said, `[site.descent] basin_mismatch`.
    outlet_known : bool
        True when the site has an outlet. Without one, the basin is the one of the largest exit.
    """
    mismatch = catchment_mismatch(within, basin, area)
    if not mismatch > limit:
        return
    whole = float(area[within].sum())
    extra, missing = (float(area[cells].sum()) for cells in (basin & ~within, within & ~basin))
    held = kernel.constant_head & (kernel.receiver < 0) & within & ~basin
    inside = np.where(within, area, 0.0)
    lost = float(np.nansum(accumulate_on_downhill_graph(kernel.metric.graph, inside)[held]))
    if lost > missing - lost:
        why = f"{100 * lost / whole:.0f} % of it end in fixed heads that have no lower cell beside them"
    elif not outlet_known and missing > extra:
        why = "the site has no outlet and its water leaves by several places, so only the basin of "
        why += "the largest one is kept"
    else:
        why = "the outlet may be on another branch, or the cells too wide for the valleys"
    warn(
        f"the basin of the mesh misses {100 * missing / whole:.0f} % of the area that [site] draws "
        f"and takes {100 * extra / whole:.0f} % more outside it, so the discharge and the balance of "
        f"the catchment are the ones of another area: {why}"
    )


# %% closed depressions
def closed_depressions(grid: Grid, column: Column, covered_cells=()) -> np.ndarray:
    """The cells of the top no descent leaves the domain from, the `sink_fill` support.

    A priority flood seeded on every rim cell, on the four shared faces only (the
    neighbours the solver connects), with no epsilon: the mask is the cells it raised.
    Closed columns and the covered cells carry no finite elevation and neither cross
    nor raise.

    Parameters
    ----------
    grid : Grid
        Mesh of the model. From `Given.grid`.
    column : Column
        Column of the model. Set in `model.model.build`.
    covered_cells : Iterable[int], optional
        Cell ids covered by lakes, left out of the flood. From `LakesOnMesh.covered`.

    Returns
    -------
    np.ndarray
        Boolean mask (n,) of the raised cells.

    Raises
    ------
    ConfigError
        When no active cell has a finite top or no cell holds a boundary edge (E101).
    """
    geo = geometry(grid)
    top = np.asarray(column.top, dtype=float).reshape(-1)
    closed = top_active_layer(column.idomain) < 0
    cells = np.fromiter((int(c) for c in covered_cells), dtype=np.int64)
    closed[cells] = True
    surface = np.where(~closed & np.isfinite(top), top, np.nan)
    finite = np.isfinite(surface)
    if not finite.any():
        raise ConfigError(
            "sink_fill is on but the top carries no active cell with a finite elevation, "
            "so its closed depressions cannot be measured",
            code="E101",
        )
    seeds = domain_edge_cells(geo.padded, finite)
    if not seeds.any():
        raise ConfigError(
            "sink_fill is on but no cell of the top holds a boundary edge, so water cannot "
            "leave the domain and a flood would raise every cell",
            code="E101",
        )
    adjacency = cell_adjacency_from_face_connectivity(geo.padded, n_cells=surface.size)
    report = fill_depressions_on_graph(surface, adjacency, seeds, epsilon=0.0)
    return finite & (report.surface > surface)
