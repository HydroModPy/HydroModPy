"""The Model: what every solver reads, built once from the [flow] and [domain] sections.

The Model is a frozen dataclass in SI units, its arrays read-only: a hypothesis is a new
Model, `dataclasses.replace(model, K=K2)`. The build follows the v2 order
(build.py `run_pre_processing` l. 862-876): column, properties, lake cells,
carved bed, lake mask, fixed heads, descent, reaches, drains, wells, recharge, evaporation,
barriers, lake records, transfers, initial state.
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
from hydromodpy.model.boundaries import (
    Drain,
    DrainRule,
    FixedHead,
    build_boundaries,
)
from hydromodpy.model.climate import Gridded, gridded_of, grids_on_cells, stations_on_cells
from hydromodpy.model.column import Column, DomainOptions, top_active_layer
from hydromodpy.model.descent import Descent, closed_depressions, descent_of
from hydromodpy.model.flow import FlowOptions
from hydromodpy.model.initial import (
    PriorState,
    initial_of,
)
from hydromodpy.model.lake_bed import LakeBed, carve_lake_bed
from hydromodpy.model.lake_cells import (
    apply_lake_mask,
    lake_cells_of_lakes,
    resolve_occupied_layers,
)
from hydromodpy.model.lake_wall import mesh_lines, sealed_pairs, wall_rows
from hydromodpy.model.lakes import Lake, LakeOptions, lake_records, spillway_seeds
from hydromodpy.model.properties import (
    check_params,
    map_properties,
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
from hydromodpy.model.soil import compute_soil
from hydromodpy.model.streams import (
    ReachNetwork,
    drain_cells_of,
    reach_forcings,
    resolve_network,
)
from hydromodpy.model.supports import build_support, raster_zones, vector_zones
from hydromodpy.model.transfers import (
    Transfer,
    check_transfers,
    drainage_transfers,
    outlet_transfers,
    sfr_to_lake_transfers,
)
from hydromodpy.model.wells import Well, build_wells
from hydromodpy.terrain.dem import Site
from hydromodpy.terrain.reaches import ReachRule, reach_traces
from hydromodpy.time import TimeAxis, mean_on_periods
from hydromodpy.units import to_si

MM_DAY_TO_M_S = 1.0e-3 / 86400.0


@dataclass(frozen=True)
class Model:
    """What every solver reads, in SI units. Arrays are read-only."""

    grid: Grid
    column: Column
    ground: np.ndarray  # (n,) m, the surface the solver adds nothing to
    K: np.ndarray | None  # (nlay, n) m/s, None when [flow.param] declares nothing
    K33: np.ndarray | None  # (nlay, n) m/s, the declared Kv; None = K / vka of the solver
    Sy: np.ndarray | None  # (nlay, n) -
    Ss: np.ndarray | None  # (nlay, n) 1/m
    K22: np.ndarray | None = None  # (nlay, n) m/s, None when not declared
    angles: dict[str, np.ndarray] | None = None  # angle1..3 declared, None when none
    time: TimeAxis | None = None
    recharge: np.ndarray | None = None  # (nper, n) m/s
    recharge_deficit: np.ndarray | None = None  # (nper, n) m/s routed to evaporation
    evaporation: Evaporation | None = None  # rate (nper, n), surface (n,), depth
    recharge_native: Native | None = None
    etp: np.ndarray | None = None  # (nper, n) m/s
    initial: object = field(default_factory=lambda: None)
    boundaries: tuple = ()  # FixedHead rows then the Drain, in the v2 merge order
    wells: tuple[Well, ...] = ()
    barriers: tuple[Barrier, ...] = ()  # lake walls first, then the flow barriers
    lakes: tuple[Lake, ...] = ()
    lake_bed: dict[str, LakeBed] = field(default_factory=dict)
    rivers: tuple[ReachNetwork, ...] = ()
    transfers: tuple[Transfer, ...] = ()
    descent: Descent | None = None
    thickness: float | None = None  # the declared thickness of the aquifer, m
    params: dict = field(default_factory=dict)  # declared properties: name -> (SI value, unit)


def frozen(obj):
    """Set every numpy array of a dataclass tree read-only, and return the object."""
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
    """Names of the fields that differ between two models (arrays by value)."""
    out = set()
    for f in fields(Model):
        a, b = getattr(before, f.name), getattr(after, f.name)
        if a is b:
            continue
        if a is None or b is None:
            out.add(f.name)
        elif isinstance(a, np.ndarray) and isinstance(b, np.ndarray):
            if a.shape != b.shape or not np.array_equal(a, b, equal_nan=True):
                out.add(f.name)
        elif a != b:
            out.add(f.name)
    return out


def _zones_of(loaded: dict[str, Loaded]) -> dict:
    """The zone supports the run loaded: the geology map as raster or vector zones."""
    geo = loaded.get("geology")
    if geo is None:
        return {}
    if geo.features is not None and not geo.features.empty:
        labels = geo.features.columns
        key = next((c for c in ("zone_key", "zone", "id", "label") if c in labels), None)
        return {
            "geology": vector_zones(
                "geology",
                geo.features.geometry,
                geo.features[key] if key else list(range(len(geo.features))),
                tuple(sorted(set(geo.features[key].tolist()))) if key else tuple(),
            )
        }
    if geo.rasters:
        raster = geo.rasters[0]
        return {
            "geology": raster_zones(
                "geology",
                raster.values,
                {int(c): str(c) for c in np.unique(raster.values) if c > 0},
                raster.transform,
            )
        }
    return {}


def _maps_of(loaded: dict[str, Loaded]) -> dict:
    """The property maps of [data.property_map], by file stem."""
    item = loaded.get("property_map")
    if item is None:
        return {}
    return {Path(p).stem: r for p, r in zip(item.files, item.rasters, strict=False)}


def _cells_of(loaded, variable, time, grid, options, policy) -> tuple:
    """The loaded forcing of one variable as (record, (nper, n) cells), in m/s."""
    item = loaded.get(variable) if loaded else None
    if item is None:
        return None, None
    grids = [gridded_of(f, variable) for f in item.fields]
    if grids and options.spatial_mode != "homogeneous":
        cells = grids_on_cells(
            grids,
            time,
            grid,
            options.interpolation_method,
            policy=policy,
            peak_label=f"[data.{variable}]",
        )
        return None, cells
    records = item.records
    if options.spatial_mode == "heterogeneous" and records:
        return None, stations_on_cells(
            records, time, grid, options.interpolation_method, policy=policy
        )
    return records or None, None


def _soil_cells(loaded, soil, time, grid, site, method, policy) -> tuple:
    """The soil reservoir run over the simulation window, as (recharge, residual ETP) m/s on cells."""
    precip = [gridded_of(f, "precipitation") for f in loaded["precipitation"].fields]
    etp = [gridded_of(f, "etp") for f in loaded["etp"].fields]
    n_days = int(
        (
            np.asarray(time.ends[-1], dtype="datetime64[D]")
            - np.asarray(time.start, dtype="datetime64[D]")
        ).astype(int)
    )
    days = np.asarray(time.start, dtype="datetime64[D]") + np.arange(n_days).astype(
        "timedelta64[D]"
    )
    temperature = None
    if "temperature" in loaded and loaded["temperature"].fields:
        temperature = gridded_of(loaded["temperature"].fields[0], "temperature").values
    capacity = (
        loaded["soil_capacity"].rasters[0]
        if loaded.get("soil_capacity") and loaded["soil_capacity"].rasters
        else None
    )
    maps = {
        family: loaded[family].rasters[0]
        for family in ("impervious", "infiltration_ratio", "curve_number")
        if loaded.get(family) and loaded[family].rasters
    }
    product = compute_soil(
        precip[0].values,
        etp[0].values,
        soil,
        days.astype("datetime64[ns]"),
        precip[0].x,
        precip[0].y,
        site.crs,
        bbox=site.bounds,
        temperature=temperature,
        capacity=capacity,
        outline=(site.polygons or {}).get("watershed"),
        maps=maps or None,
    )

    def on_cells_m_s(values_mm_day) -> np.ndarray:
        grid_mm = Gridded(product.days, product.x, product.y, values_mm_day, site.crs)
        return grids_on_cells([grid_mm], time, grid, method, policy=policy)

    recharge = on_cells_m_s(product.recharge)
    residual = on_cells_m_s(product.residual_etp)
    return np.asarray(recharge, dtype=float), np.asarray(residual, dtype=float)


def _traces_of(site, flow, polygons) -> dict:
    """The traced reaches of each enabled network, from the river network of the site."""
    rasters = site.rasters
    names = ("dem_stream_link_id_full", "watershed_direc", "dem_acc_cells")
    if any(name not in rasters for name in names):
        return {}
    networks = {
        sid: ReachRule(min_slope=opts.min_slope, min_reach_length_m=opts.min_reach_length)
        for sid, opts in flow.sinks_sources.sfr.items()
        if opts.enabled and not opts.reaches
    }
    if not networks:
        return {}
    from hydromodpy.terrain.dem import Raster

    return reach_traces(
        links=rasters["dem_stream_link_id_full"],
        pointer=rasters["watershed_direc"],
        accumulation=rasters["dem_acc_cells"],
        top=Raster(site.dem, site.transform, site.crs, site.nodata),
        networks=networks,
        strahler=rasters.get("dem_stream_order_strahler_full"),
        lakes=[
            polygons.get(lid)
            for lid in flow.sinks_sources.lakes
            if flow.sinks_sources.lakes[lid].enabled
        ],
        watershed=[site.polygons["watershed"]]
        if site.polygons.get("watershed") is not None
        else (),
    )


LAKE_CHRONICLES = {"lake_inflow": "inflow", "lake_withdrawal": "withdrawal"}
"""Each loaded per-lake chronicle family and the lake forcing keyword it feeds (m3/s)."""


def lake_series_of(
    loaded: dict[str, Loaded], time: TimeAxis, lakes: dict[str, LakeOptions]
) -> dict[str, dict[str, list[float]]]:
    """The loaded per-lake chronicles on the stress periods, SI (m3/s) per period.

    `lake_inflow` and `lake_withdrawal` feed the inflow and withdrawal forcings of the
    lake named by the station id, aggregated on the periods with the mean, as the v2
    build binds them (boundaries/lakes.py `apply_lake_flux_forcings_to_flow`). A
    chronicle whose station is no enabled lake cannot be bound and is refused.
    """
    out: dict[str, dict[str, list[float]]] = {}
    for variable, keyword in LAKE_CHRONICLES.items():
        item = loaded.get(variable)
        if item is None:
            continue
        for record in item.records:
            lake_id = str(record.station_id or "")
            if lake_id not in lakes:
                raise ConfigError(
                    f"[data.{variable}] holds a chronicle for station '{lake_id}', and no "
                    "enabled lake of [flow.sinks_sources.lakes] has that id, so it cannot "
                    "be bound to a lake forcing. Name the station as the lake id, or drop "
                    "the source from [data]",
                    code="E101",
                )
            values = to_si(record.values, record.unit, "discharge")
            out.setdefault(lake_id, {})[keyword] = [
                float(v) for v in mean_on_periods(time, record.stamps, values)
            ]
    return out


def with_sea_level(bc: dict, oceanic: Loaded | None) -> dict:
    """The [flow.bc] table with the ocean value the loaded sea level sets (v2 `apply_oceanic_to_flow`).

    A constant mean sea level wins, else the mean of a tide gauge series.
    """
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
    """The Model of the sections, on the grid, in the v2 build order.

    `loaded` is the `DataStep.loaded` dict of the run, `folder` the project folder a
    section file resolves against, `prior` the state a restart read, `vka` the vertical
    anisotropy ratio of the solver, `domain_extent` the `geographic.domain_extent` value,
    `traces` the traced reaches per stream network (built from the site when absent).
    """
    loaded = loaded or {}
    folder = Path(folder)
    n = grid.n_cells
    ss = flow.sinks_sources
    lakes_opts = {lid: o for lid, o in ss.lakes.items() if o.enabled}
    bc = with_sea_level(flow.bc, loaded.get("oceanic"))

    # 1. The column, on the rule the solver names.
    column = column_rule(grid, site, domain, substratum=substratum, layer_bases=layer_bases)

    # 2. The properties on the ground G, before the lake carving. A flow with no
    # parameter at all is left alone: it describes no aquifer yet, so the Model
    # holds no K and a solver that reads K refuses it (v2 flow_config.py l. 188-195).
    if flow.param or flow.param_list:
        param_list = check_params(flow.param_list, flow.param)
        params = flow.param
        if flow.flow_regime == "transient":
            param_list, params = with_transient_storage(param_list, params)
        supports = {
            sid: build_support(sid, options, site.bounds, _zones_of(loaded))
            for sid, options in domain.supports.items()
        }
        props = map_properties(
            params, param_list, grid, column, supports=supports, maps=_maps_of(loaded), vka=vka
        )
    else:
        param_list, params = [], {}
        props = {}
    angles = {pid: props[pid] for pid in ("angle1", "angle2", "angle3") if pid in props} or None
    k0 = props["K"][0] if "K" in props else np.zeros(n)

    # 3. The lake cells, 4. the carved bed, 5. the lake mask.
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
            covered += [int(c) for c in cells]
    dem_mask = top_active_layer(column.idomain) < 0
    dem_mask[np.asarray(covered, dtype=np.int64)] = True

    # 6. The fixed heads (the CHD supports: ocean, stream, sides).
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

    # 7. The descent D, seeded on the rim and the fixed-head cells.
    lake_of = np.full(n, -1, dtype=np.int64)
    for number, cells in enumerate(cells_by_lake.values()):
        lake_of[np.asarray(list(cells), dtype=np.int64)] = number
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

    # 8. The reaches, resolved on the final column and D.
    if traces is None:
        traces = _traces_of(site, flow, lines.polygons)
    lake_number_of = {
        int(c): number for number, cells in enumerate(cells_by_lake.values()) for c in cells
    }
    rivers = []
    for sid, opts in ss.sfr.items():
        if not opts.enabled:
            continue
        trace = traces.get(sid)
        parents = None if trace is None else trace.reaches
        net = resolve_network(
            grid,
            column,
            opts,
            parents,
            name=sid,
            location=f"flow.sinks_sources.sfr.{sid}",
            lake_cell2d=frozenset(lake_number_of),
            lake_number_of=lake_number_of,
        )
        for keyword, values in reach_forcings(
            opts,
            net,
            time,
            folder,
            location=f"flow.sinks_sources.sfr.{sid}",
            coverage_policy=coverage_policy,
        ).items():
            net = dataclasses.replace(net, **{keyword: values})
        rivers.append(net)
    reach_cells = np.zeros(n, dtype=bool)
    for net in rivers:
        reach_cells[drain_cells_of(net)] = True

    # 9. The drains, dropping the lake, ocean, stream and reach cells.
    drop = lake_cells | reach_cells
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
        drop_mask=drop,
        sink=sink,
    )

    # 10. The wells.
    wells = build_wells(ss.wells, grid, column, time, folder, coverage_policy)

    # 11. The recharge and its deficit, none on the lake cells.
    rch = ss.recharge
    soil = rch.soil
    record, cells = _cells_of(loaded, "recharge", time, grid, rch, coverage_policy)
    if soil is not None:
        cells, residual = _soil_cells(
            loaded, soil, time, grid, site, rch.interpolation_method, coverage_policy
        )
    else:
        residual = None
    rates = recharge_rates(
        rch, time, n, record, cells=cells, no_recharge=lake_cells, policy=coverage_policy
    )
    native = (
        native_rates(record, time, rch.factor)
        if rch.enabled and record is not None and soil is None
        else None
    )

    # 12. The evaporation: the ETP section, the routed deficit, or the soil residual.
    etp_opts = ss.etp
    etp_record, etp_cells = (
        _cells_of(loaded, "etp", time, grid, etp_opts, coverage_policy)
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
    if soil is not None:
        evaporation = soil_evaporation(
            residual,
            column,
            skip,
            etp_opts or EtpOptions(enabled=False),
            band_depth=drain_rule.band_depth,
            drain_active=any(isinstance(b, Drain) for b in boundaries),
        )
    else:
        evaporation = etp_evaporation(etp, rates.deficit, column, etp_opts)
        if evaporation is not None and skip.any():
            rate = np.array(evaporation.rate, dtype=float, copy=True)
            rate[:, skip] = 0.0
            evaporation = dataclasses.replace(evaporation, rate=rate)

    # 13. The barriers: the lake walls first, then the flow barriers.
    walls = wall_rows(lines.walls, grid, column, cells_by_lake)
    entries = [
        (sid, barrier_line(options, folder, crs=site.crs), options)
        for sid, options in ss.flow_barriers.items()
        if options.enabled
    ]
    barriers = walls + barrier_rows(entries, grid, column)

    # 14. The lake records.
    sealed = {
        lid: sealed_pairs(grid, wall.line, cells_by_lake.get(lid, ()), wall.trace)
        for lid, wall in lines.walls.items()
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
        series_values=lake_series_of(loaded, time, lakes_opts),
        coverage_policy=coverage_policy,
        chd_cells=set(chd_rows),
    )

    # 15. The transfers, in the v2 order: the drainage routing, the lake outlet
    # movers, the stream-to-lake movers.
    rows: list[Transfer] = []
    if rivers and any(ss.sfr[net.name].route_drainage for net in rivers):
        drain = next(b for b in boundaries if isinstance(b, Drain))
        geo = geometry(grid)
        face_adjacency = [
            set(
                geo.adjacency_indices[
                    geo.adjacency_indptr[i] : geo.adjacency_indptr[i + 1]
                ].tolist()
            )
            for i in range(n)
        ]
        rows += drainage_transfers(
            drain.cells,
            descent.stopping_receiver,
            descent.constant_head,
            descent.basin,
            face_adjacency,
            column.top,
            {int(net.cell[i]): i for net in rivers for i in range(net.n) if net.cell[i] >= 0},
            lake_number_of,
        )
    for lake in lakes:
        rows += outlet_transfers(
            [
                (o.index, o.mover_receiver, o.mover_id, o.mover_type, o.mover_value)
                for o in lake.outlets
                if o.mover_receiver is not None
            ],
            location=f"flow.sinks_sources.lakes.{lake.id}.outlets",
        )
    for net in rivers:
        opts = ss.sfr[net.name]
        rows += sfr_to_lake_transfers(
            reach_cell=net.cell,
            terminal=net.terminal,
            terminal_lake=net.terminal_lake,
            has_downstream=np.array([net.down_ptr[i] < net.down_ptr[i + 1] for i in range(net.n)]),
            centroids=grid.centres,
            lake_cells_by_number={
                number: cells for number, cells in enumerate(cells_by_lake.values())
            },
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

    # 16. The initial state.
    initial = initial_of(flow.ic, prior)
    declared = {
        name: (float(props[name][0, 0]), params[name].field.unit)
        for name in param_list
        if name in props
    }
    model = Model(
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
        initial=initial,
        boundaries=boundaries,
        wells=wells,
        barriers=barriers,
        lakes=lakes,
        lake_bed=beds,
        rivers=tuple(rivers),
        transfers=tuple(rows),
        descent=descent,
        thickness=getattr(domain.depth_model, "thickness", None),
        params=declared,
    )
    return frozen(model)
