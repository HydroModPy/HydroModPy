"""The frozen SI `Model` every solver reads, and `build` that assembles it in physical order.

`Model` is a frozen dataclass with read-only NumPy arrays in SI units (m, s, m/s, m3/s) and
no methods: a modelling hypothesis is created via `dataclasses.replace(model, K=...)`.

`build` assembles each physical component in dependency order: vertical column, hydraulic
properties on uncarved ground, lake footprints and carved bathymetry, fixed-head boundaries,
surface drainage descent, stream networks, top drains, wells, recharge/soil and evaporation,
the catchment climate on streams and lakes, flow barriers, lake records, inter-package water transfers, and initial state.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path

import numpy as np

from hydromodpy.data.lakes import lake_abacus, lake_bathymetry, lake_polygons
from hydromodpy.data.source import Loaded
from hydromodpy.errors import ConfigError
from hydromodpy.grid import Grid, geometry
from hydromodpy.model.barriers import Barrier, barrier_line, barrier_rows
from hydromodpy.model.boundaries import Drain, DrainRule, FixedHead, build_boundaries
from hydromodpy.model.climate import (
    Gridded,
    catchment_rate,
    grids_of,
    grids_on_cells,
    stations_on_cells,
    uniform_grid,
)
from hydromodpy.model.column import Column, ConstantThickness, DomainOptions, top_active_layer
from hydromodpy.model.descent import Descent, closed_depressions, descent_of
from hydromodpy.model.flow import FlowOptions
from hydromodpy.model.initial import PriorState, initial_of
from hydromodpy.model.lake_bed import LakeBed, carve_lake_bed
from hydromodpy.model.lake_cells import (
    apply_lake_mask,
    lake_cells_of_lakes,
    resolve_occupied_layers,
)
from hydromodpy.model.lake_wall import check_wall_seal, mesh_lines, sealed_pairs, wall_rows
from hydromodpy.model.lakes import (
    Lake,
    LakeOptions,
    catchment_lake_series,
    lake_records,
    lake_runoff_areas,
    spillway_seeds,
)
from hydromodpy.model.properties import (
    check_params,
    declared_values,
    map_properties,
    require_positive_storage,
    with_transient_storage,
)
from hydromodpy.model.recharge import (
    EtpOptions,
    Evaporation,
    Native,
    etp_evaporation,
    etp_rates,
    native_rates,
    recharge_rates,
    soil_evaporation,
)
from hydromodpy.model.soil import soil_of
from hydromodpy.model.streams import (
    ReachNetwork,
    diversion_records,
    drain_cells_of,
    reach_forcings,
    resolve_network,
    route_catchment_runoff,
)
from hydromodpy.model.supports import build_support, geology_zones
from hydromodpy.model.transfers import (
    Transfer,
    check_transfers,
    dam_foot_reach,
    drainage_transfers,
    outlet_transfers,
    sfr_to_lake_transfers,
)
from hydromodpy.model.wells import Well, build_wells
from hydromodpy.terrain.dem import Site
from hydromodpy.terrain.reaches import ReachRule, reach_traces
from hydromodpy.time import TimeAxis, mean_on_periods
from hydromodpy.units import to_si

LAKE_CHRONICLES = {"lake_inflow": "inflow", "lake_withdrawal": "withdrawal"}


@dataclass(frozen=True)
class Model:
    """Frozen hydrogeological model in SI units read by every solver (arrays are read-only)."""

    grid: Grid
    column: Column
    ground: np.ndarray  # (n,) m
    K: np.ndarray | None  # (nlay, n) m/s
    K33: np.ndarray | None  # (nlay, n) m/s; None uses K / vka
    Sy: np.ndarray | None  # (nlay, n) -
    Ss: np.ndarray | None  # (nlay, n) 1/m
    K22: np.ndarray | None = None  # (nlay, n) m/s
    angles: dict[str, np.ndarray] | None = None  # angle1..3 (deg)
    time: TimeAxis | None = None
    recharge: np.ndarray | None = None  # (nper, n) m/s
    recharge_deficit: np.ndarray | None = None  # (nper, n) m/s
    evaporation: Evaporation | None = None
    recharge_native: Native | None = None
    etp: np.ndarray | None = None  # (nper, n) m/s
    initial: object = field(default_factory=lambda: None)
    boundaries: tuple = ()  # FixedHead rows then Drain
    wells: tuple[Well, ...] = ()
    barriers: tuple[Barrier, ...] = ()  # lake cutoff walls then flow barriers
    lakes: tuple[Lake, ...] = ()
    lake_bed: dict[str, LakeBed] = field(default_factory=dict)
    rivers: tuple[ReachNetwork, ...] = ()
    transfers: tuple[Transfer, ...] = ()
    descent: Descent | None = None
    thickness: float | None = None  # uniform aquifer thickness, m
    # what the user declared, before the vertical profile: {property: {zone: SI value}}
    params: dict[str, dict[str, float]] = field(default_factory=dict)


def frozen(obj):
    """Mark every NumPy array inside a dataclass/container tree read-only and return `obj`."""
    if isinstance(obj, np.ndarray):
        obj.setflags(write=False)
    elif is_dataclass(obj) and not isinstance(obj, type):
        for f in fields(obj):
            frozen(getattr(obj, f.name))
    elif isinstance(obj, (tuple, list)):
        for item in obj:
            frozen(item)
    elif isinstance(obj, dict):
        for item in obj.values():
            frozen(item)
    return obj


def changed(before: Model, after: Model) -> set[str]:
    """Field names that differ between two `Model` instances (arrays compared by value)."""
    out = set()
    for f in fields(Model):
        a, b = getattr(before, f.name), getattr(after, f.name)
        if a is b:
            continue
        if not _same(a, b):
            out.add(f.name)
    return out


def _same(a, b) -> bool:
    """Whether two values are equal, arrays inside dataclasses, dicts and tuples included."""
    if a is b:
        return True
    if isinstance(a, np.ndarray) or isinstance(b, np.ndarray):
        a, b = np.asarray(a), np.asarray(b)
        nan_too = a.dtype.kind == "f" and b.dtype.kind == "f"
        return a.shape == b.shape and np.array_equal(a, b, equal_nan=nan_too)
    if type(a) is not type(b):
        return False
    if dataclasses.is_dataclass(a):
        return all(_same(getattr(a, f.name), getattr(b, f.name)) for f in fields(a))
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, tuple | list):
        return len(a) == len(b) and all(map(_same, a, b))
    return bool(a == b)


def _maps_of(loaded: dict[str, Loaded]) -> dict:
    item = loaded.get("property_map")
    return (
        {}
        if item is None
        else {Path(p).stem: r for p, r in zip(item.files, item.rasters, strict=False)}
    )


def _cells_of(loaded, variable, time, grid, options, policy, outline) -> tuple:
    """The records of a loaded family or its rates on the cells, as `spatial_mode` says.

    `homogeneous` gives every cell the catchment mean of the grids.
    """
    item = loaded.get(variable) if loaded else None
    if item is None:
        return None, None
    grids = grids_of(item)
    if options.spatial_mode == "homogeneous":
        grids = [uniform_grid(g, outline) for g in grids]
    if grids:
        cells = grids_on_cells(
            grids,
            time,
            grid,
            options.interpolation_method,
            policy=policy,
            peak_label=f"[data.{variable}]",
        )
        return None, cells
    if options.spatial_mode == "heterogeneous" and item.records:
        return None, stations_on_cells(
            item.records, time, grid, options.interpolation_method, policy=policy
        )
    return item.records or None, None


def _soil_cells(
    loaded, soil, time, grid, site, method, policy
) -> tuple[np.ndarray, np.ndarray, Gridded]:
    """The recharge and the unmet ETP of the soil balance on the cells, and its gridded runoff."""
    product = soil_of(loaded, soil, time, site)

    def on_cells(arr: np.ndarray) -> np.ndarray:
        g = Gridded(product.days, product.x, product.y, arr, site.crs)
        return np.asarray(grids_on_cells([g], time, grid, method, policy=policy), dtype=float)

    runoff = Gridded(product.days, product.x, product.y, product.runoff, site.crs)
    return on_cells(product.recharge), on_cells(product.residual_etp), runoff


def _traces_of(site: Site, flow: FlowOptions, polygons: dict) -> dict:
    rasters = site.rasters
    if any(k not in rasters for k in ("dem_stream_link_id_full", "dem_acc_cells")):
        return {}
    networks = {
        sid: ReachRule(min_slope=opts.min_slope, min_reach_length_m=opts.min_reach_length)
        for sid, opts in flow.sinks_sources.sfr.items()
        if opts.enabled and not opts.reaches
    }
    if not networks:
        return {}
    return reach_traces(
        links=rasters["dem_stream_link_id_full"],
        pointer=site.pointer,
        accumulation=rasters["dem_acc_cells"],
        top=site.routed,
        networks=networks,
        strahler=rasters.get("dem_stream_order_strahler_full"),
        lakes=[polygons.get(lid) for lid, o in flow.sinks_sources.lakes.items() if o.enabled],
        watershed=[site.polygons["watershed"]]
        if site.polygons.get("watershed") is not None
        else (),
    )


def lake_series_of(
    loaded: dict[str, Loaded], time: TimeAxis, lakes: dict[str, LakeOptions]
) -> dict[str, dict[str, list[float]]]:
    """Period-averaged SI discharge series (m3/s) for loaded `lake_inflow` and `lake_withdrawal`."""
    out: dict[str, dict[str, list[float]]] = {}
    for variable, keyword in LAKE_CHRONICLES.items():
        item = loaded.get(variable)
        if item is None:
            continue
        for record in item.records:
            lake_id = str(record.station_id or "")
            if lake_id not in lakes:
                raise ConfigError(
                    f"[data.{variable}] station {lake_id!r} matches no enabled lake; "
                    "rename the station to a lake id or remove the source.",
                    code="E101",
                )
            values = to_si(record.values, record.unit, "discharge")
            out.setdefault(lake_id, {})[keyword] = [
                float(v) for v in mean_on_periods(time, record.stamps, values)
            ]
    return out


def land_area_of(site: Site, lake_area: float) -> float:
    """The catchment area in m2 that gives overland runoff: the basin without the lakes.

    The rain on a lake is its rainfall, and the runoff of its emerged bed is added by
    `exposed_band_runoff`. Counting the lakes here would count that water twice.
    """
    return max(float(site.metadata["catch_area"]) * 1.0e6 - lake_area, 0.0)


def lake_climate_of(
    loaded: dict[str, Loaded],
    time: TimeAxis,
    lake_ids: list[str],
    site: Site,
    polygons: dict,
    runoff_rate: np.ndarray | None,
    land_area: float,
    *,
    routed: bool,
    policy: str,
) -> dict[str, dict[str, np.ndarray]]:
    """The loaded rain, potential evaporation and runoff of each lake, per period, SI.

    `routed` says a stream network takes the catchment runoff: the lakes then get no
    direct runoff, the same water reaches them through the reaches.
    """
    if not lake_ids:
        return {}
    watershed = site.polygons.get("watershed")
    areas = {}
    if runoff_rate is not None and not routed:
        areas = lake_runoff_areas(
            lake_ids,
            land_area,
            site.pointer,
            polygons,
            watershed,
        )
    return catchment_lake_series(
        lake_ids,
        catchment_rate(time, loaded.get("precipitation"), "precipitation", policy, watershed),
        catchment_rate(time, loaded.get("etp"), "etp", policy, watershed),
        runoff_rate,
        areas,
    )


def with_sea_level(bc: dict, oceanic: Loaded | None) -> dict:
    """Update the `ocean` boundary head (m) from loaded mean sea level or tide-gauge mean."""
    ocean = bc.get("ocean")
    if oceanic is None or ocean is None:
        return bc
    constant = [r for r in oceanic.records if r.variable == "mean_sea_level"]
    gauges = [r for r in oceanic.records if r.variable in ("sea_level", "oceanic")]
    if constant:
        level = float(constant[0].values[0])
    elif gauges:
        level = float(np.nanmean(gauges[0].values))
    else:
        return bc
    return {**bc, "ocean": ocean.model_copy(update={"value": level})}


def build(
    flow: FlowOptions,
    domain: DomainOptions,
    time: TimeAxis,
    grid: Grid,
    site: Site,
    column_rule,
    drain_rule: DrainRule = DrainRule(),
    *,
    vka: float = 1.0,
    loaded: dict[str, Loaded] | None = None,
    folder: Path = Path("."),
    prior: PriorState | None = None,
    coverage_policy: str = "error",
    domain_extent: str = "box",
    traces: dict | None = None,
    substratum: np.ndarray | None = None,
    layer_bases: dict[str, np.ndarray] | None = None,
) -> Model:
    """Assemble the frozen SI `Model` from typed `[flow]` and `[domain]` sections."""
    loaded, folder, n = loaded or {}, Path(folder), grid.n_cells
    ss = flow.sinks_sources
    lakes_opts = {lid: o for lid, o in ss.lakes.items() if o.enabled}
    bc = with_sea_level(flow.bc, loaded.get("oceanic"))

    # 1-2. Column and hydraulic properties on uncarved ground.
    column = column_rule(grid, site, domain, substratum=substratum, layer_bases=layer_bases)
    if flow.param or flow.param_list:
        param_list = check_params(flow.param_list, flow.param)
        params = flow.param
        if flow.flow_regime == "transient":
            param_list, params = with_transient_storage(param_list, params)
        geology = geology_zones(loaded.get("geology"))
        zones = {} if geology is None else {"geology": geology}
        supports = {
            sid: build_support(sid, o, site.bounds, zones) for sid, o in domain.supports.items()
        }
        props = map_properties(
            params, param_list, grid, column, supports=supports, maps=_maps_of(loaded), vka=vka
        )
        if not np.all(time.steady):
            # The solvers of the tree read every cell as convertible (iconvert = 1), so the
            # confined branch of the storage check is empty today; the mask keeps the law.
            active = np.asarray(column.idomain) > 0
            require_positive_storage(
                props.get("Sy"),
                props.get("Ss"),
                active=active,
                convertible=active,
                steady=time.steady,
                params=params,
            )
    else:
        param_list, params, props = [], {}, {}
    angles = {pid: props[pid] for pid in ("angle1", "angle2", "angle3") if pid in props} or None
    k0 = props["K"][0] if "K" in props else np.zeros(n)

    # 3. Lake cells, carved bathymetry, and occupied-layer mask.
    def lake_var(name: str) -> list:
        return [loaded[name]] if name in loaded else []

    polygons = lake_polygons(lake_var("lake_geometry"), list(lakes_opts))
    lines = mesh_lines(ss.lakes, polygons, folder, site.outlet, crs=site.crs)
    cells_by_lake, area_by_lake = lake_cells_of_lakes(
        grid,
        column,
        lines.polygons,
        wall_lines=lines.walls,
        fill_enclosed={lid: bool(o.fill_enclosed_cells) for lid, o in ss.lakes.items()},
    )
    column, beds = carve_lake_bed(
        column,
        grid,
        cells_by_lake,
        area_by_lake,
        ss.lakes,
        bathymetry=lake_bathymetry(lake_var("lake_bathymetry"), list(lakes_opts)),
        abacus=lake_abacus(lake_var("lake_abacus")),
    )
    marnage = {lid for lid, bed in beds.items() if bed.marnage}
    column = apply_lake_mask(
        column,
        {lid: cells for lid, cells in cells_by_lake.items() if lid not in marnage},
        occupied_layers_by_lake=resolve_occupied_layers(ss.lakes),
        occupied_layers_by_cell={lid: bed.occupied_by_cell for lid, bed in beds.items()},
    )
    lake_cells = np.zeros(n, dtype=bool)
    covered: list[int] = []
    for lid, cells in cells_by_lake.items():
        lake_cells[np.asarray(list(cells), dtype=np.int64)] = True
        if lid not in marnage:
            covered.extend(int(c) for c in cells)
    dem_mask = top_active_layer(column.idomain) < 0
    dem_mask[np.asarray(covered, dtype=np.int64)] = True

    # 4-5. Fixed heads and surface drainage descent graph.
    heads = build_boundaries(
        bc,
        grid,
        column.ground,
        k0,
        drain_rule,
        column=column,
        time=time,
        folder=folder,
        coverage_policy=coverage_policy,
        dem_mask=dem_mask,
    )
    chd_rows = [
        (int(lay), int(c))
        for b in heads
        if isinstance(b, FixedHead)
        for lay, c in zip(b.layers, b.cells, strict=True)
    ]
    chd_cells = np.zeros(n, dtype=bool)
    if chd_rows:
        chd_cells[np.array([c for _, c in chd_rows], dtype=np.int64)] = True
    lake_of = np.full(n, -1, dtype=np.int64)
    for num, cells in enumerate(cells_by_lake.values()):
        lake_of[np.asarray(list(cells), dtype=np.int64)] = num
    seeds = spillway_seeds(grid, column, cells_by_lake, ss.lakes, lines.walls, site.outlet)
    descent = descent_of(
        grid,
        column,
        lake_of=lake_of,
        constant_head=chd_cells,
        site=site,
        domain_extent=domain_extent,
        spillway_seeds=seeds,
    )
    sink = closed_depressions(grid, column, covered) if drain_rule.sink_fill else None

    # 6-8. Stream networks, top drains, and wells.
    if traces is None:
        traces = _traces_of(site, flow, lines.polygons)
    lake_number_of = {
        int(c): num for num, cells in enumerate(cells_by_lake.values()) for c in cells
    }
    rivers: list[ReachNetwork] = []
    for sid, opts in ss.sfr.items():
        if not opts.enabled:
            continue
        trace = traces.get(sid)
        net = resolve_network(
            grid,
            column,
            opts,
            None if trace is None else trace.reaches,
            name=sid,
            location=f"flow.sinks_sources.sfr.{sid}",
            lake_cell2d=frozenset(lake_number_of),
            # a reach names its lake from 1, -1 being a reach that ends in no lake
            lake_number_of={cell: num + 1 for cell, num in lake_number_of.items()},
            descent=descent,
            spillway_cells=tuple(seeds.values()),
        )
        forcings = reach_forcings(
            opts,
            net,
            time,
            folder,
            location=f"flow.sinks_sources.sfr.{sid}",
            coverage_policy=coverage_policy,
        )
        forcings |= diversion_records(
            opts,
            net,
            time,
            folder,
            location=f"flow.sinks_sources.sfr.{sid}",
            coverage_policy=coverage_policy,
        )
        rivers.append(dataclasses.replace(net, **forcings) if forcings else net)
    reach_cells = np.zeros(n, dtype=bool)
    for net in rivers:
        reach_cells[drain_cells_of(net)] = True
    boundaries = build_boundaries(
        bc,
        grid,
        column.ground,
        k0,
        drain_rule,
        column=column,
        time=time,
        folder=folder,
        coverage_policy=coverage_policy,
        dem_mask=dem_mask,
        drop_mask=lake_cells | reach_cells,
        sink=sink,
    )
    wells = build_wells(ss.wells, grid, column, time, folder, coverage_policy)

    # 9. Recharge, soil water balance, and evapotranspiration.
    rch, outline = ss.recharge, site.polygons.get("watershed")
    record, cells = _cells_of(loaded, "recharge", time, grid, rch, coverage_policy, outline)
    soil_runoff = None
    if rch.soil is not None:
        cells, residual, soil_runoff = _soil_cells(
            loaded, rch.soil, time, grid, site, rch.interpolation_method, coverage_policy
        )
    else:
        residual = None
    rates = recharge_rates(
        rch, time, n, record, cells=cells, no_recharge=lake_cells, policy=coverage_policy
    )
    native = (
        native_rates(record, time, rch.factor)
        if rch.enabled and record is not None and rch.soil is None
        else None
    )
    etp_opts = ss.etp
    etp_record, etp_cells = (
        _cells_of(loaded, "etp", time, grid, etp_opts, coverage_policy, outline)
        if etp_opts
        else (None, None)
    )
    etp = (
        etp_rates(etp_opts, time, n, etp_record, cells=etp_cells, policy=coverage_policy)
        if etp_opts is not None and etp_opts.enabled
        else None
    )
    skip = lake_cells.copy()
    for b in boundaries:
        if isinstance(b, FixedHead) and b.name in ("ocean", "stream"):
            skip[np.asarray(b.cells, dtype=np.int64)] = True
    if rch.soil is not None:
        evaporation = soil_evaporation(
            residual,
            column,
            skip,
            etp_opts or EtpOptions(enabled=False),
            band_depth=drain_rule.band_depth,
            drain_active=any(isinstance(b, Drain) for b in boundaries),
        )
    else:
        evaporation = etp_evaporation(etp, rates.deficit, column, etp_opts, skip)

    # 10. The catchment climate on the streams and the lakes. The runoff of the soil
    # balance replaces the loaded one.
    runoff_rate = None
    if lakes_opts or rivers:
        source = soil_runoff if soil_runoff is not None else loaded.get("runoff")
        runoff_rate = catchment_rate(time, source, "runoff", coverage_policy, outline)
    lake_cells = np.unique([c for cells in cells_by_lake.values() for c in cells]).astype(int)
    land_area = 0.0
    if runoff_rate is not None:
        land_area = land_area_of(site, float(geometry(grid).areas[lake_cells].sum()))
    routed = bool(rivers)
    if routed and runoff_rate is not None:
        rivers = list(route_catchment_runoff(rivers, runoff_rate * land_area))
    lake_series = lake_series_of(loaded, time, lakes_opts)
    climate = lake_climate_of(
        loaded,
        time,
        list(lakes_opts),
        site,
        lines.polygons,
        runoff_rate,
        land_area,
        routed=routed,
        policy=coverage_policy,
    )
    for lid, series in climate.items():
        lake_series[lid] = series | lake_series.get(lid, {})

    # 11-12. Barriers, lakes, transfers, and initial state.
    walls = wall_rows(lines.walls, grid, column, cells_by_lake)
    barrier_entries = [
        (sid, barrier_line(opt, folder, crs=site.crs), opt)
        for sid, opt in ss.flow_barriers.items()
        if opt.enabled
    ]
    barriers = walls + barrier_rows(barrier_entries, grid, column)
    sealed = {
        lid: sealed_pairs(grid, w.line, cells_by_lake.get(lid, ()), w.trace)
        for lid, w in lines.walls.items()
    }
    lakes = lake_records(
        ss.lakes,
        grid,
        column,
        cells_by_lake,
        lake_abacus(lake_var("lake_abacus")),
        time=time,
        folder=folder,
        beds=beds,
        sealed_faces=sealed,
        series_values=lake_series,
        coverage_policy=coverage_policy,
        chd_cells=set(chd_rows),
        runoff_rate=runoff_rate,
    )
    check_wall_seal(grid, column, cells_by_lake, lines.walls, lakes, barriers)
    rows: list[Transfer] = []
    drain = next((b for b in boundaries if isinstance(b, Drain)), None)
    if drain is not None and any(ss.sfr[net.name].route_drainage for net in rivers):
        geo = geometry(grid)
        adj = [
            set(
                geo.adjacency_indices[
                    geo.adjacency_indptr[i] : geo.adjacency_indptr[i + 1]
                ].tolist()
            )
            for i in range(n)
        ]
        reach_by_cell = {
            int(net.cell[i]): i for net in rivers for i in range(net.n) if net.cell[i] >= 0
        }
        rows += drainage_transfers(
            drain.cells,
            descent.stopping_receiver,
            descent.constant_head,
            descent.basin,
            adj,
            column.top,
            reach_by_cell,
            lake_number_of,
        )
    for number, lake in enumerate(lakes, start=1):
        foot = None
        if any(o.mover_receiver == "reach" and o.mover_id < 0 for o in lake.outlets):
            foot = dam_foot_reach(lake.id, number, seeds.get(lake.id), rivers)
        rows += outlet_transfers(
            [
                (
                    o.index,
                    o.mover_receiver,
                    foot if o.mover_receiver == "reach" and o.mover_id < 0 else o.mover_id,
                    o.mover_type,
                    o.mover_value,
                )
                for o in lake.outlets
                if o.mover_receiver is not None
            ],
            location=f"flow.sinks_sources.lakes.{lake.id}.outlets",
        )
    lake_cells_by_num = dict(enumerate(cells_by_lake.values()))
    for net in rivers:
        opts = ss.sfr[net.name]
        rows += sfr_to_lake_transfers(
            reach_cell=net.cell,
            terminal=net.terminal,
            terminal_lake=net.terminal_lake,
            has_downstream=np.array([net.down_ptr[i] < net.down_ptr[i + 1] for i in range(net.n)]),
            centroids=grid.centres,
            lake_cells_by_number=lake_cells_by_num,
            outlet_xy=site.outlet,
            outflow_to_lake=opts.outflow_to_lake,
            rule=opts.outflow_mvrtype,
            value=opts.outflow_value,
            feeder_snap_m=float(opts.lake_feeder_snap),
            keepout_m=float(opts.outlet_keepout),
            location=f"flow.sinks_sources.sfr.{net.name}",
        )
    check_transfers(
        rows, n_reaches=sum(net.n for net in rivers) or None, n_lakes=len(lakes) or None
    )

    declared = declared_values({name: params[name] for name in param_list})
    thickness = (
        float(domain.depth_model.thickness)
        if isinstance(domain.depth_model, ConstantThickness)
        else None
    )
    return frozen(
        Model(
            grid=grid,
            column=column,
            ground=np.asarray(column.ground, dtype=float),
            K=props.get("K"),
            K33=props["K33"] if "Kv" in param_list else None,
            Sy=props.get("Sy"),
            Ss=props.get("Ss"),
            K22=props.get("K22"),
            angles=angles,
            time=time,
            recharge=rates.recharge,
            recharge_deficit=rates.deficit,
            evaporation=evaporation,
            recharge_native=native,
            etp=etp,
            initial=initial_of(flow.ic, prior),
            boundaries=boundaries,
            wells=wells,
            barriers=barriers,
            lakes=lakes,
            lake_bed=beds,
            rivers=tuple(rivers),
            transfers=tuple(rows),
            descent=descent,
            thickness=thickness,
            params=declared,
        )
    )
