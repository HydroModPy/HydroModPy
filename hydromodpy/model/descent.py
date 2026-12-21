"""The descent of the ground on the cells, as the v2 build computes it first.

D is a filled copy of the column top with one receiver per routable cell, built before
the drains and the reaches walk it (v2 build.py l. 740-780 and flow_directions.py).
The kernel lives in `terrain/descent.py` and
`terrain/routing.py`; this file wires it on the model grid and keeps the arrays the v2
writes under `hmp|descent|*`.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

import numpy as np

from hydromodpy.errors import ConfigError
from hydromodpy.grid import Grid, geometry
from hydromodpy.model.column import Column, top_active_layer
from hydromodpy.terrain.descent import (
    DEFAULT_EPSILON_M,
    build_descent,
    channel_exits,
    dam_foot_cells,
    descent_basin,
    fill_depressions_on_graph,
    pin_channel,
    read_channel_tree,
    stopping_receiver,
)
from hydromodpy.terrain.descent import (
    Descent as Kernel,
)
from hydromodpy.terrain.routing import (
    cell_adjacency_from_face_connectivity,
    domain_edge_cells,
    resolve_outlet,
)

LINK_RASTERS = ("dem_streams_full", "watershed_direc", "dem_acc_cells")
"""The site rasters of the river network A, on one DEM grid: link, D8 pointer, accumulation."""


@dataclass(frozen=True)
class Descent:
    """The routing copy of the top and its receiver graph, the `hmp|descent|*` arrays.

    `receiver` is -1 at an outlet or off the graph. `base_level` holds the flood seeds
    (the rim, the declared constant-head cells), `constant_head` the subset of them that
    holds a fixed head. `stopping_receiver` follows the receivers through a constant-head
    cell that has no lower neighbour. `lake_of` holds the 0-based lake number of each
    cell, -1 off the lakes. `basin_rule` is the rule the outlet of the basin was found
    by, the one the v2 stamps as the `basin_rule` attribute.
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


def channel_exits_of(grid: Grid, site) -> object | None:
    """The river network A read on the cells of `grid`, None when the run traced none.

    The three rasters of `LINK_RASTERS` are on the site only when the river-network
    step ran for the run. v2: workflow/steps/prepare_solver/model.py `_channel_exits`.
    """
    from hydromodpy.mesh.cells import rasterize_cell_ids

    rasters = getattr(site, "rasters", {}) or {}
    if any(name not in rasters for name in LINK_RASTERS):
        return None
    link, pointer, accumulation = (rasters[name] for name in LINK_RASTERS)
    vertices = np.asarray(grid.vertices, dtype=float)
    bounds = (
        float(vertices[:, 0].min()),
        float(vertices[:, 1].min()),
        float(vertices[:, 0].max()),
        float(vertices[:, 1].max()),
    )
    tree = read_channel_tree(link, pointer, accumulation, bounds)
    if not np.any(tree.link):
        return None
    labels = rasterize_cell_ids(grid, transform=tree.transform, out_shape=tree.link.shape)
    return channel_exits(tree, labels, n_cells=grid.n_cells)


def _watershed_mask(grid: Grid, site) -> np.ndarray | None:
    """The cells whose centre the watershed polygon covers, None without one."""
    from hydromodpy.mesh.cells import vector_cell_mask

    polygon = (getattr(site, "polygons", {}) or {}).get("watershed")
    if polygon is None:
        return None
    mask = vector_cell_mask(
        grid, [polygon], geometry_crs=getattr(site, "crs", None), rule="centroid"
    )
    return mask if mask.any() else None


def descent_of(
    grid: Grid,
    column: Column,
    *,
    lake_of: np.ndarray | None = None,
    constant_head: np.ndarray | None = None,
    site=None,
    domain_extent: str = "box",
    spillway_seeds: dict[str, int] | None = None,
) -> Descent:
    """Build D on the final column: the filled top, the receivers, the basin, the dam feet.

    `lake_of` numbers the lake cells (0-based, in the lake order of the build), -1 off
    them; a column is routable when it is active or holds a lake cell. `constant_head`
    marks the fixed-head cells, the seeds of the flood beside the rim. When the domain is
    the catchment (`domain_extent = "watershed"`), D is flooded twice: once on the rim
    to find the outlet, once seeded at it. `spillway_seeds` maps each lake with a
    spillway to its dam-toe cell. v2: flow_directions.build_solver_mesh_descent +
    catchment_basin.run_basin + build.py `_build_descent_and_dam_feet`.
    """
    if site is not None and grid.crs is None:
        grid = replace(grid, crs=getattr(site, "crs", None))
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
        return build_descent(
            top,
            geo.padded,
            centroids=grid.centres,
            routable=routable,
            base_level=chd,
            lake_of=lakes,
            pinned_receiver=pinned_receiver,
            channel=channel,
            epsilon=DEFAULT_EPSILON_M,
            outlet=outlet,
        )

    near = site.outlet if site is not None else None
    # The v2 reads the polygon of the catchment outline, None for a synthetic
    # geographic (catchment/preprocess/delineated_catchment.py `catchment_outline`).
    within = _watershed_mask(grid, site) if site is not None and not site.synthetic else None
    if within is not None:
        within = within & routable
        if not within.any():
            within = None
    kernel = flood(None)
    seeded = False
    if domain_extent == "watershed" and (near is not None or within is not None):
        outlet = resolve_outlet(
            kernel.metric,
            near=near,
            within=within,
            adjacency=kernel.adjacency,
            cell_area_m2=grid.area,
        )
        kernel = flood(outlet)
        seeded = True
    basin = descent_basin(
        kernel, cell_area_m2=grid.area, near=near, within=within, seeded_at_outlet=seeded
    )
    fraction = None
    if basin.is_catchment and site is not None:
        polygon = (getattr(site, "polygons", {}) or {}).get("watershed")
        if polygon is not None:
            from hydromodpy.mesh.cells import cell_area_fraction

            fraction = cell_area_fraction(grid, [polygon], geometry_crs=getattr(site, "crs", None))
    foot = dam_foot_cells(kernel, spillway_seeds or {})
    return Descent(
        receiver=kernel.receiver,
        surface=kernel.surface,
        base_level=kernel.base_level,
        constant_head=kernel.constant_head,
        raised=kernel.raised,
        channel=kernel.channel,
        pinned=kernel.pinned,
        epsilon=float(DEFAULT_EPSILON_M),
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


def closed_depressions(grid: Grid, column: Column, covered_cells=()) -> np.ndarray:
    """The cells of the top no descent leaves the domain from, the `sink_fill` support.

    A priority flood seeded on every rim cell, on the four shared faces only (the
    neighbours the solver connects), with no epsilon: the mask is the cells it raised.
    Closed columns and the covered cells carry no finite elevation and neither cross
    nor raise. v2: sink_mask.py `closed_depression_mask`.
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
