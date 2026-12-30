"""The `Model`: an aquifer and its water as arrays of numbers, and `build`, which assembles it.

A solver reads a `Model` and nothing else, so everything the run knows of the site is here.
The file reads from top to bottom: the `Model`, then `build` and the order of its steps, then
the functions these steps call, in that same order. The laws themselves are in the other files of the
folder (`column`, `properties`, `lake_bed`, `descent`, `streams`, `recharge`, ...).

Units. Everything is in SI: m, s, m/s, m2/s, m3/s, 1/m. The angles of K are in degrees. A
value per period has the periods first: (nper, n) is a value per period and per cell.

Counting. Layers, cells, lakes, lake outlets and reaches are counted from 0, and -1 means
none. A lake has the place of its name in `[model.lakes]`. MODFLOW counts from 1: the
number is raised when its files are written, never here. Only the reaches the user writes in
the TOML are counted from 1, as in the manual of MODFLOW.

Which cells take what. Five groups of cells matter. `on_lake` and `no_ground` are kept in
`LakesOnMesh`, and the others are found where they are used:

    on_lake       a lake can stand, the part that dries when it falls included
    no_ground     no layer is active, or a lake with a fixed shore covers the ground
    fixed_head    a boundary holds the head in one layer at least
    on_reach      a stream reach runs
    open_water    a lake, the sea or a boundary named `stream` holds the water

`on_lake` cells get no recharge, because the rain falls on the lake. `open_water` cells give no
evaporation from the aquifer. `no_ground` cells get no boundary. A drain is written where the
ground is neither `no_ground`, nor `on_lake`, nor `on_reach`, nor held by the sea or by a named
fixed head, because another feature already takes the water there. `[model.drain] cells` can
keep fewer of them.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path

import numpy as np

from hydromodpy.data.lakes import lake_abacus, lake_bathymetry, lake_polygons
from hydromodpy.data.source import Loaded
from hydromodpy.errors import ConfigError
from hydromodpy.events import warn
from hydromodpy.grid import Grid, geometry, neighbours
from hydromodpy.mesh.inputs import LUMPED
from hydromodpy.model.barriers import Barrier, barrier_line, barrier_rows
from hydromodpy.model.boundaries import Drain, FixedHead, build_boundaries
from hydromodpy.model.climate import (
    Gridded,
    catchment_rate,
    catchment_records,
    grids_of,
    grids_on_cells,
    on_periods,
    stations_on_cells,
    uniform_grid,
)
from hydromodpy.model.column import Column, top_active_layer, warn_of_cells_cut_off
from hydromodpy.model.descent import Descent, catchment_cells, closed_depressions, descent_of
from hydromodpy.model.initial import PriorState, initial_of
from hydromodpy.model.lake_bed import LakeBed, carve_lake_bed
from hydromodpy.model.lake_cells import (
    apply_lake_mask,
    lake_cells_of_lakes,
    resolve_occupied_layers,
)
from hydromodpy.model.lake_wall import (
    LakeMeshLines,
    check_wall_seal,
    mesh_lines,
    sealed_pairs,
    wall_rows,
)
from hydromodpy.model.lakes import (
    Lake,
    LakeOptions,
    catchment_lake_series,
    lake_records,
    lake_runoff_areas,
    spillway_seeds,
)
from hydromodpy.model.layers import warn_of_a_thickness_far_from_the_others
from hydromodpy.model.options import ModelOptions
from hydromodpy.model.properties import (
    declared_values,
    map_properties,
    properties_of,
    require_positive_storage,
)
from hydromodpy.model.recharge import (
    Evaporation,
    Native,
    Rates,
    etp_evaporation,
    etp_rates,
    native_rates,
    recharge_rates,
    soil_evaporation,
)
from hydromodpy.model.recharge_options import EtpOptions, RechargeOptions
from hydromodpy.model.soil import SoilProduct, soil_of
from hydromodpy.model.streams import (
    ReachNetwork,
    catchment_reaches,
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
    stream_to_lake_transfers,
)
from hydromodpy.model.wells import Well, build_wells, warn_of_wells_on_a_fixed_head
from hydromodpy.terrain.dem import Site
from hydromodpy.terrain.reaches import ReachRule, reach_traces
from hydromodpy.terrain.routing import DescentNumbers
from hydromodpy.time import TimeAxis
from hydromodpy.units import to_si

LAKE_RECORDS = {"lake_inflow": "inflow", "lake_withdrawal": "withdrawal"}
"""Section of `[data]` -> the forcing of the lake its records give."""

ANGLES = ("angle1", "angle2", "angle3")
"""The three rotations of the K tensor, applied in this order."""


# --- the Model ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Model:
    """The numbers every solver reads, in SI. Its fields and its arrays are read-only.

    To try another hypothesis, make a new one: `dataclasses.replace(model, K=...)`.
    n is the number of cells of a layer, nlay the number of layers, nper of periods.

    Parameters
    ----------
    grid : Grid
        Mesh of the model.
    column : Column
        Top and bottom of each layer in m, and the active cells.
    ground : np.ndarray
        Ground altitude of each cell in m, (n,).
    K : np.ndarray | None
        Hydraulic conductivity in m/s, (nlay, n).
    K33 : np.ndarray | None
        Vertical conductivity in m/s, (nlay, n), None uses `K / K_over_Kv`.
    Sy : np.ndarray | None
        Specific yield, dimensionless, (nlay, n).
    Ss : np.ndarray | None
        Specific storage in 1/m, (nlay, n).
    K22 : np.ndarray | None, optional
        Second horizontal conductivity in m/s, (nlay, n).
    angles : dict[str, np.ndarray] | None, optional
        Rotations `angle1` to `angle3` of the K tensor in degrees, by name.
    time : TimeAxis | None, optional
        Stress periods of the run.
    recharge : np.ndarray | None, optional
        Recharge rate in m/s, (nper, n).
    recharge_deficit : np.ndarray | None, optional
        Recharge deficit in m/s, (nper, n).
    evaporation : Evaporation | None, optional
        What the aquifer can lose by evaporation.
    recharge_native : Native | None, optional
        Recharge on the dates of its record.
    etp : np.ndarray | None, optional
        Potential evapotranspiration in m/s, (nper, n).
    runoff : np.ndarray | None, optional
        Land runoff in m3/s, (nper,), None when a lake or a stream of the catchment takes it.
    catchment_runoff : np.ndarray | None, optional
        Land runoff in m3/s, (nper,), whatever routes it.
    initial : object, optional
        Start state, one of those of `model.initial`.
    boundaries : tuple, optional
        Fixed head boundaries then the drain.
    wells : tuple[Well, ...], optional
        Pumping and injection wells.
    barriers : tuple[Barrier, ...], optional
        Lake cutoff walls then flow barriers.
    lakes : tuple[Lake, ...], optional
        Lakes of the model, in table order.
    lake_bed : dict[str, LakeBed], optional
        Carved bed of each lake, by id.
    rivers : tuple[ReachNetwork, ...], optional
        Stream networks.
    transfers : tuple[Transfer, ...], optional
        Water that one feature hands to another.
    descent : Descent | None, optional
        Paths of the water on the ground.
    K_over_Kv : float, optional
        Ratio of horizontal to vertical conductivity.
    thickness : float | None, optional
        Uniform aquifer thickness in m, None when a bottom is given.
    params : dict[str, dict[str, float]], optional
        Declared values before the vertical profile, as {property: {zone: SI value}}.
    """

    # the ground
    grid: Grid
    column: Column  # top and bottom of each layer (m), and the active cells
    ground: np.ndarray  # (n,) m
    K: np.ndarray | None  # (nlay, n) m/s
    K33: np.ndarray | None  # (nlay, n) m/s; None uses K / K_over_Kv
    Sy: np.ndarray | None  # (nlay, n) -
    Ss: np.ndarray | None  # (nlay, n) 1/m
    K22: np.ndarray | None = None  # (nlay, n) m/s
    angles: dict[str, np.ndarray] | None = None  # angle1..3 (deg)
    # the time and the climate
    time: TimeAxis | None = None
    recharge: np.ndarray | None = None  # (nper, n) m/s
    recharge_deficit: np.ndarray | None = None  # (nper, n) m/s
    evaporation: Evaporation | None = None
    recharge_native: Native | None = None  # the recharge on the dates of its record
    etp: np.ndarray | None = None  # (nper, n) m/s
    runoff: np.ndarray | None = None  # (nper,) m3/s, land runoff that no lake or stream takes
    catchment_runoff: np.ndarray | None = None  # (nper,) m3/s, the same, whatever routes it
    # the start and the features
    initial: object = None  # one of the start states of `model/initial.py`
    boundaries: tuple = ()  # FixedHead and GeneralHead rows, then Drain
    wells: tuple[Well, ...] = ()
    barriers: tuple[Barrier, ...] = ()  # lake cutoff walls then flow barriers
    lakes: tuple[Lake, ...] = ()
    lake_bed: dict[str, LakeBed] = field(default_factory=dict)
    rivers: tuple[ReachNetwork, ...] = ()
    transfers: tuple[Transfer, ...] = ()  # the water one feature hands to another
    descent: Descent | None = None  # the paths of the water on the ground
    # what the user declared, `params` before the vertical profile: {property: {zone: SI value}}
    K_over_Kv: float = 1.0
    thickness: float | None = None  # uniform aquifer thickness, m
    params: dict[str, dict[str, float]] = field(default_factory=dict)


# --- how it is assembled --------------------------------------------------------------------


@dataclass(frozen=True)
class Given:
    """What `build` receives and each of its steps reads.

    Parameters
    ----------
    options : ModelOptions
        Section `[model]`.
    time : TimeAxis
        Stress periods of the run.
    grid : Grid
        Mesh of the model.
    site : Site
        Terrain of the site.
    loaded : dict[str, Loaded]
        Data by the name of its section of `[data]`.
    folder : Path
        Folder where the relative paths of the options start.
    policy : str
        The `outside_record` of `[run]`, for a period a record does not cover.
    """

    options: ModelOptions
    time: TimeAxis
    grid: Grid
    site: Site
    loaded: dict[str, Loaded]  # the data, by the name of its section of [data]
    folder: Path  # where the relative paths of the options start
    policy: str  # `outside_record` of [run]: what to do with a period a record does not cover

    def data(self, name: str) -> list[Loaded]:
        """The data of one section of `[data]` as a list, empty when it is not declared.

        Parameters
        ----------
        name : str
            Section of `[data]`, such as `maps`.

        Returns
        -------
        list[Loaded]
            Loaded item in a list, empty when the section is not declared.
        """
        return [self.loaded[name]] if name in self.loaded else []

    @property
    def watershed(self) -> object | None:
        """The outline of the catchment, None when the site has none."""
        return self.site.polygons.get("watershed")


def build(
    options: ModelOptions,
    time: TimeAxis,
    grid: Grid,
    site: Site,
    column_rule,
    *,
    loaded: dict[str, Loaded] | None = None,
    surfaces: dict[str, np.ndarray] | None = None,
    folder: Path = Path("."),
    prior: PriorState | None = None,
    coverage_policy: str = "refuse",
    extent: str = "box",
    traces: dict | None = None,
    before: Model | None = None,
    soil: SoilProduct | None = None,
    descent_numbers: DescentNumbers = DescentNumbers(),
) -> Model:
    """Assemble the `Model` of a site from the `[model]` section and the data of the run.

    Each step needs the ones before it. The lakes come before the boundaries, because the sea
    does not enter a cell that a lake with a fixed shore covers. The paths of the water come after both, because the
    water stops in a lake and at a fixed head. The streams end in the lakes. The drains come
    after the streams, which take the water of their cells.

    `surfaces` holds the maps the column reads, on the DEM grid of the site. `before` is a Model of
    the same site: the paths of the water on the ground are its own when the ground is the same.
    `soil` is the daily balance of `[model.soil]` when the caller has computed it already.

    Parameters
    ----------
    options : ModelOptions
        Section `[model]`.
    time : TimeAxis
        Stress periods of the run.
    grid : Grid
        Mesh of the model.
    site : Site
        Terrain of the site.
    column_rule : Callable
        Function that cuts the column in layers, the `COLUMN` of the solver or
        `model.column.layered_column`.
    loaded : dict[str, Loaded] | None, optional
        Data by the name of its section of `[data]`.
    surfaces : dict[str, np.ndarray] | None, optional
        Maps the column reads, on the DEM grid of the site.
    folder : Path, optional
        Folder where the relative paths of the options start.
    prior : PriorState | None, optional
        State of the run to start from.
    coverage_policy : str, optional
        `refuse`, `warn` or `ignore` for an uncovered period, the `outside_record` of `[run]`.
    extent : str, optional
        Extent of the site, from `[site]`.
    traces : dict | None, optional
        Lines of the stream reaches by network, read on the DEM when None.
    before : Model | None, optional
        Model of the same site, whose water paths are reused when the ground is the same.
    soil : SoilProduct | None, optional
        Daily soil balance of `[model.soil]` when already computed, from `model.soil.soil_of`.
    descent_numbers : DescentNumbers, optional
        Numbers of the water paths, from `[site.descent]`.

    Returns
    -------
    Model
        Model with read-only arrays.
    """
    given = Given(options, time, grid, site, loaded or {}, Path(folder), coverage_policy)
    heads = with_sea_level(options.boundaries, given.loaded.get("sea_level"), time, coverage_policy)

    # 1. The layers, on the ground as the DEM gives it, and what they are made of.
    column = column_rule(grid, site, options, surfaces)
    warn_of_a_thickness_far_from_the_others(
        np.nansum(np.where(column.idomain > 0, column.thickness, 0.0), axis=0),
        grid.centres,
        options.outlier_ratio,
        options.outlier_thickness,
    )
    declared, properties = hydraulic_properties(given, column)
    K = properties.get("K", np.zeros(column.idomain.shape))

    # 2. The lakes, dug into the layers.
    column, on_mesh = dig_the_lakes(given, column)
    warn_of_cells_cut_off(grid, column.idomain, on_mesh.cells.values())

    # 3. The heads that are held. The drains are not there yet: they need the streams.
    held = held_cells(boundaries_of(given, heads, column, K, on_mesh))

    # 4. The paths of the water on the ground.
    spillways = spillway_seeds(
        grid, column, on_mesh.cells, options.lakes, on_mesh.wall_lines, site.outlet
    )
    if before is not None and not on_mesh.cells and _same_ground(before, grid, column, held):
        descent = before.descent
    else:
        descent = descent_of(
            grid,
            column,
            lake_of=on_mesh.lake_of,
            constant_head=_mask(grid, [cell for _, cell in held]),
            site=site,
            extent=extent,
            spillway_seeds=spillways,
            numbers=descent_numbers,
        )

    # 5. The streams, then the drains on the ground that is left, then the wells.
    rivers = streams_on_the_mesh(given, column, on_mesh, descent, spillways, traces)
    boundaries = boundaries_of(given, heads, column, K, on_mesh, rivers=rivers, drain=options.drain)
    wells = build_wells(options.wells, grid, column, time, given.folder, coverage_policy)
    warn_of_wells_on_a_fixed_head(wells, held)

    # 6. The climate on the aquifer: recharge, evaporation, and the runoff it leaves on the land.
    climate = climate_on_the_aquifer(given, column, on_mesh, boundaries, soil)

    # 7. The runoff of the land goes to the streams of the catchment, else to the lakes, else out of
    #    the model.
    basin = catchment_cells(descent)
    routed = any(catchment_reaches(net, basin).any() for net in rivers)
    land_area, runoff = 0.0, None
    if climate.runoff_rate is not None:
        land_area = land_area_of(site, float(geometry(grid).areas[on_mesh.on_lake].sum()))
        runoff = climate.runoff_rate * land_area
        if routed:
            rivers = route_catchment_runoff(rivers, runoff, basin)
        elif rivers:
            warn(
                "no reach of [model.streams] is in the catchment, so its runoff does not go through "
                "the streams. Lower the threshold of site.streams, or check the outlet"
            )
    lake_series = water_of_the_lakes(given, on_mesh, climate, land_area, routed=routed)

    # 8. The lakes themselves, and the walls that hold their water or cut the aquifer.
    lakes, barriers = lakes_and_walls(given, column, on_mesh, lake_series, held, climate)

    # 9. The water the drains, the lakes and the streams hand to each other.
    drain = next((b for b in boundaries if isinstance(b, Drain)), None)
    transfers = (
        drains_to_streams_and_lakes(given, column, on_mesh, drain, rivers, descent)
        + lakes_to_streams_and_lakes(lakes, spillways, rivers)
        + streams_to_lakes(given, on_mesh, rivers)
    )
    check_transfers(transfers, n_reaches=sum(net.n for net in rivers), n_lakes=len(lakes))

    thickness = None
    if options.bottom is None:
        given_thickness = options.thickness is not None
        thickness = options.thickness.value if given_thickness else options.assumed_thickness
    return frozen(
        Model(
            grid=grid,
            column=column,
            ground=np.asarray(column.ground, dtype=float),
            K=properties.get("K"),
            K33=properties.get("K33"),
            Sy=properties.get("Sy"),
            Ss=properties.get("Ss"),
            K22=properties.get("K22"),
            angles={name: properties[name] for name in ANGLES if name in properties} or None,
            time=time,
            recharge=climate.rates.recharge,
            recharge_deficit=climate.rates.deficit,
            evaporation=climate.evaporation,
            recharge_native=climate.native,
            etp=climate.etp,
            runoff=runoff if not options.lakes and not routed else None,
            catchment_runoff=runoff,
            initial=initial_of(options.initial, prior),
            boundaries=boundaries,
            wells=wells,
            barriers=barriers,
            lakes=lakes,
            lake_bed=on_mesh.beds,
            rivers=tuple(rivers),
            transfers=tuple(transfers),
            descent=descent,
            K_over_Kv=options.K_over_Kv or 1.0,
            thickness=thickness,
            params=declared_values(declared, given.folder),
        )
    )


def _mask(grid: Grid, cells: Iterable[int]) -> np.ndarray:
    """True on `cells`, (n,).

    Parameters
    ----------
    grid : Grid
        Mesh of the model.
    cells : Iterable[int]
        Cell ids. Set in `model.model.build` or `model.model.dig_the_lakes`.

    Returns
    -------
    np.ndarray
        Boolean array (n,), True on `cells`.
    """
    mask = np.zeros(grid.n_cells, dtype=bool)
    mask[np.asarray(list(cells), dtype=np.int64)] = True
    return mask


# --- 1. the hydraulic properties ------------------------------------------------------------


def hydraulic_properties(given: Given, column: Column) -> tuple[dict, dict[str, np.ndarray]]:
    """The properties as the user declared them, and their values on the cells, (nlay, n) SI.

    A property is a number, a map or a value per zone. The zones are the ones of
    `[model.zones]` and the geology. Both are empty when `[model]` declares no property. A
    transient run needs a storage above zero on each active cell.

    Parameters
    ----------
    given : Given
        Inputs of `build`. Set in `model.model.build`.
    column : Column
        Layers of the model. Set in `model.model.build`.

    Returns
    -------
    declared : dict
        Properties as the user declared them.
    values : dict[str, np.ndarray]
        Values of each property on the cells in SI, (nlay, n).
    """
    options = given.options
    transient = not np.all(given.time.steady)
    declared = properties_of(options, transient=transient)
    if not declared:
        return declared, {}
    supports = {
        name: build_support(name, zone, given.site.bounds) for name, zone in options.zones.items()
    }
    geology = geology_zones(given.loaded.get("geology"))
    if geology is not None:
        supports["geology"] = geology
    # a property names its map by the name its source declares, whatever the file is called
    maps = {raster.name: raster for item in given.data("maps") for raster in item.rasters}
    values = map_properties(
        declared, given.grid, column, supports=supports, maps=maps, folder=given.folder
    )
    if transient:
        # The solvers of the tree read every cell as convertible (iconvert = 1), so the
        # confined branch of the storage check is empty today; the mask keeps the law.
        active = np.asarray(column.idomain) > 0
        require_positive_storage(
            values.get("Sy"),
            values.get("Ss"),
            active=active,
            convertible=active,
            steady=given.time.steady,
            properties=declared,
        )
    return declared, values


# --- 2. the lakes on the mesh ---------------------------------------------------------------


@dataclass(frozen=True)
class LakesOnMesh:
    """Where the lakes stand, once their walls are laid and their beds are dug.

    A lake has a fixed shore, or a moving one with `bed.dynamic_area`. Under a fixed shore the
    first layers are closed. Behind a moving shore the cells stay in the aquifer, because the
    bed dries when the lake falls.

    Parameters
    ----------
    cells : dict[str, list[int]]
        Cell ids of each lake, by name.
    lake_of : np.ndarray
        Lake index of each cell, (n,), -1 off the lakes.
    on_lake : np.ndarray
        True where a lake can stand, (n,).
    covered : np.ndarray
        Ids of the cells under the lakes with a fixed shore.
    no_ground : np.ndarray
        True where no layer is active or a fixed-shore lake covers the ground, (n,).
    beds : dict[str, LakeBed]
        Carved bed of each lake, by id.
    lines : LakeMeshLines
        Outlines and walls the mesh follows.
    """

    cells: dict[str, list[int]]  # the cells of each lake, by its name
    lake_of: np.ndarray  # (n,) the lake of each cell, -1 off the lakes
    on_lake: np.ndarray  # (n,) bool
    covered: np.ndarray  # the cells under the lakes with a fixed shore
    no_ground: np.ndarray  # (n,) bool
    beds: dict[str, LakeBed]
    lines: LakeMeshLines  # the outlines and the walls the mesh follows

    @property
    def wall_lines(self) -> dict[str, object]:
        """The line of the cutoff wall of each lake that has one."""
        return {name: wall.line for name, wall in self.lines.walls.items()}

    @property
    def lake_of_cell(self) -> dict[int, int]:
        """The lake of each cell that has one."""
        return {int(cell): int(self.lake_of[cell]) for cell in np.flatnonzero(self.on_lake)}


def dig_the_lakes(given: Given, column: Column) -> tuple[Column, LakesOnMesh]:
    """Find the cells of each lake, dig its bed, and close the layers a fixed lake fills.

    Parameters
    ----------
    given : Given
        Inputs of `build`. Set in `model.model.build`.
    column : Column
        Layers of the model before the lakes. Set in `model.model.build`.

    Returns
    -------
    column : Column
        Column with the beds carved and the fixed-shore lake layers closed.
    lakes : LakesOnMesh
        Where the lakes stand on the mesh.
    """
    grid, site, options = given.grid, given.site, given.options.lakes
    names = list(options)
    outlines = lake_polygons(given.data("lake_geometry"), names)
    lines = mesh_lines(options, outlines, given.folder, site.outlet, crs=site.crs)
    # `abacus` below is the table of the stage of the lake, its area and its volume
    cells, areas = lake_cells_of_lakes(
        grid,
        column,
        lines.polygons,
        wall_lines={name: wall.line for name, wall in lines.walls.items()},
        fill_enclosed={name: bool(lake.fill_enclosed_cells) for name, lake in options.items()},
        footprints={name: lake.footprint for name, lake in options.items()},
        layings={name: wall.options.laying for name, wall in lines.walls.items()},
    )
    column, beds = carve_lake_bed(
        column,
        grid,
        cells,
        areas,
        options,
        bathymetry=lake_bathymetry(given.data("lake_bathymetry"), names),
        abacus=lake_abacus(given.data("lake_abacus")),
    )
    fixed_shore = {
        name: own for name, own in cells.items() if name not in beds or not beds[name].moving_shore
    }
    column = apply_lake_mask(
        column,
        fixed_shore,
        occupied_layers_by_lake=resolve_occupied_layers(options),
        occupied_layers_by_cell={name: bed.occupied_by_cell for name, bed in beds.items()},
    )
    lake_of = np.full(grid.n_cells, -1, dtype=np.int64)
    for index, own in enumerate(cells.values()):
        lake_of[np.asarray(own, dtype=np.int64)] = index
    covered = np.array([cell for own in fixed_shore.values() for cell in own], dtype=np.int64)
    closed = top_active_layer(column.idomain) < 0
    return column, LakesOnMesh(
        cells=cells,
        lake_of=lake_of,
        on_lake=lake_of >= 0,
        covered=covered,
        no_ground=closed | _mask(grid, covered),
        beds=beds,
        lines=lines,
    )


# --- 3. the fixed heads and the drains ------------------------------------------------------


def with_sea_level(bc: dict, oceanic: Loaded | None, time: TimeAxis, policy: str) -> dict:
    """Give the ocean of `[model.boundaries]` the sea level (m) of the loaded record.

    `level = "mean"` holds the mean of the record over the whole run. `level = "record"` takes its
    mean on each period. A steady period stands for no date, so it takes the mean of the record.

    Parameters
    ----------
    bc : dict
        Table `[model.boundaries]`, by name. From `ModelOptions.boundaries`.
    oceanic : Loaded | None
        Loaded `[data.sea_level]`, None without it. Set in `model.model.build`.
    time : TimeAxis
        Stress periods of the run. From `pipeline.prepare.time_of`.
    policy : str
        `refuse`, `warn` or `ignore` for a period the record does not cover. From `Prepared.project`
        or `config.load.project_of`.

    Returns
    -------
    dict
        Same table where the `ocean` boundary holds the sea level in m.
    """
    ocean = bc.get("ocean")
    if oceanic is None or ocean is None or ocean.level is None:
        return bc
    constant = [r for r in oceanic.records if r.variable == "mean_sea_level"]
    gauges = [r for r in oceanic.records if r.variable == "sea_level"]
    if not constant and not gauges:
        return bc
    record = (constant or gauges)[0]
    kept = np.isfinite(record.values)
    mean = float(record.values[0] if constant else record.values[kept].mean())
    update = {"level": None, "value": mean}
    if ocean.level == "record" and not np.all(time.steady):
        label = "the [data.sea_level] record"
        means = on_periods(time, record.stamps[kept], record.values[kept], policy, label)
        update = {"level": None, "values": np.where(time.steady, mean, means).tolist()}
    return {**bc, "ocean": ocean.model_copy(update=update)}


def boundaries_of(
    given: Given,
    heads: dict,
    column: Column,
    K: np.ndarray,
    lakes: LakesOnMesh,
    *,
    rivers: Iterable[ReachNetwork] = (),
    drain=None,
) -> tuple:
    """The fixed heads of `heads`, then the drains of `drain` where no lake nor reach is.

    A network with `bank_drain = false` loses the drains of its cells.

    Parameters
    ----------
    given : Given
        Inputs of `build`. Set in `model.model.build`.
    heads : dict
        Boundaries of `[model.boundaries]`, from `model.model.with_sea_level`.
    column : Column
        Layers of the model. Set in `model.model.build`.
    K : np.ndarray
        Hydraulic conductivity in m/s, (nlay, n). Set in `model.model.build`.
    lakes : LakesOnMesh
        Where the lakes stand, from `model.model.dig_the_lakes`.
    rivers : Iterable[ReachNetwork], optional
        Stream networks, whose cells get no drain when `bank_drain` is false. Set in `model.model.build`.
    drain : DrainOptions | None, optional
        Table of the drain of `[model]`, None for no drain. From `ModelOptions.drain`.

    Returns
    -------
    tuple
        Fixed heads then drains.
    """
    on_reach = np.zeros(given.grid.n_cells, dtype=bool)
    for network in rivers:
        if not given.options.streams[network.name].bank_drain:
            on_reach[drain_cells_of(network)] = True
    depressions = None
    if drain is not None and drain.skip_depressions:
        depressions = closed_depressions(given.grid, column, lakes.covered)
    return build_boundaries(
        heads,
        given.grid,
        column.ground,
        K,
        drain,
        column=column,
        time=given.time,
        folder=given.folder,
        coverage_policy=given.policy,
        dem_mask=lakes.no_ground,
        drop_mask=lakes.on_lake | on_reach,
        sink=depressions,
    )


def held_cells(boundaries: Iterable[object]) -> set[tuple[int, int]]:
    """The (layer, cell) a fixed head holds.

    Parameters
    ----------
    boundaries : Iterable[object]
        Boundaries of the model, from `model.model.boundaries_of`.

    Returns
    -------
    set[tuple[int, int]]
        (layer, cell) pairs held by a fixed head.
    """
    return {
        (int(layer), int(cell))
        for boundary in boundaries
        if isinstance(boundary, FixedHead)
        for layer, cell in zip(boundary.layers, boundary.cells, strict=True)
    }


# --- 4. the paths of the water on the ground ------------------------------------------------


def _same_ground(before: Model, grid: Grid, column: Column, held: set) -> bool:
    """Check whether the water runs on the ground of `before` as on this one.

    The cells, tops and fixed heads must match and `before` must hold no lake. The caller has
    checked that this one has none.

    Parameters
    ----------
    before : Model
        Model of the same site built before. From `Prepared.model`.
    grid : Grid
        Mesh of the model. From `Prepared.grid` or set in `pipeline.trial._of_trial`.
    column : Column
        Layers of the model. Set in `model.model.build`.
    held : set
        (layer, cell) pairs held by a fixed head, from `model.model.held_cells`.

    Returns
    -------
    bool
        True when the water paths of `before` can be reused.
    """
    return (
        before.descent is not None
        and before.grid is grid
        and not before.lakes
        and np.array_equal(before.column.top, column.top, equal_nan=True)
        and np.array_equal(before.column.idomain, column.idomain)
        and held_cells(before.boundaries) == held
    )


# --- 5. the streams -------------------------------------------------------------------------


def streams_on_the_mesh(
    given: Given,
    column: Column,
    lakes: LakesOnMesh,
    descent: Descent,
    spillways: dict[str, int],
    traces: dict | None = None,
) -> list[ReachNetwork]:
    """The reaches of each network of `[model.streams]`, with their inflow, rain and diversions.

    `traces` are the lines of the reaches by network, read on the DEM when they are not given.
    `spillways` is the cell under the dam of each lake, where a reach must start.

    Parameters
    ----------
    given : Given
        Inputs of `build`. Set in `model.model.build`.
    column : Column
        Layers of the model. Set in `model.model.build`.
    lakes : LakesOnMesh
        Where the lakes stand, from `model.model.dig_the_lakes`.
    descent : Descent
        Paths of the water on the ground, from `model.descent.descent_of`.
    spillways : dict[str, int]
        Cell under the dam of each lake, from `model.lakes.spillway_seeds`.
    traces : dict | None, optional
        Lines of the reaches by network, read on the DEM when None.

    Returns
    -------
    list[ReachNetwork]
        One reach network per table of `[model.streams]`.
    """
    if traces is None:
        traces = traces_on_the_dem(given, lakes)
    lake_of_cell = lakes.lake_of_cell
    rivers: list[ReachNetwork] = []
    for name, options in given.options.streams.items():
        location = f"model.streams.{name}"
        trace = traces.get(name)
        network = resolve_network(
            given.grid,
            column,
            options,
            None if trace is None else trace.reaches,
            name=name,
            location=location,
            lake_cell2d=frozenset(lake_of_cell),
            lake_of_cell=lake_of_cell,
            descent=descent,
            spillway_cells=tuple(spillways.values()),
        )
        rules = {"location": location, "coverage_policy": given.policy}
        forcings = reach_forcings(options, network, given.time, given.folder, **rules)
        forcings |= diversion_records(options, network, given.time, given.folder, **rules)
        rivers.append(dataclasses.replace(network, **forcings) if forcings else network)
    return rivers


def traces_on_the_dem(given: Given, lakes: LakesOnMesh) -> dict:
    """The line of each reach of the networks that are read on the DEM, empty without a routed DEM.

    A network with its own `reaches` is written by the user, so nothing is traced for it.

    Parameters
    ----------
    given : Given
        Inputs of `build`. Set in `model.model.build`.
    lakes : LakesOnMesh
        Where the lakes stand, from `model.model.dig_the_lakes`.

    Returns
    -------
    dict
        Reach lines by network name, empty without a routed DEM or a traced network.
    """
    rasters, site = given.site.rasters, given.site
    if any(k not in rasters for k in ("dem_stream_link_id_full", "dem_acc_cells")):
        return {}
    rules = {
        name: ReachRule(
            min_slope=stream.min_slope,
            min_reach_length_m=stream.min_reach_length,
            max_gap_cells=stream.tolerances.longest_gap,
        )
        for name, stream in given.options.streams.items()
        if not stream.reaches
    }
    if not rules:
        return {}
    return reach_traces(
        links=rasters["dem_stream_link_id_full"],
        pointer=site.pointer,
        accumulation=rasters["dem_acc_cells"],
        top=site.routed,
        networks=rules,
        strahler=rasters.get("dem_stream_order_strahler_full"),
        lakes=[lakes.lines.polygons.get(name) for name in given.options.lakes],
        watershed=[] if given.watershed is None else [given.watershed],
    )


# --- 6. the climate on the aquifer ----------------------------------------------------------


@dataclass(frozen=True)
class Climate:
    """What the climate gives to the aquifer and takes from it, and what runs off the land.

    Parameters
    ----------
    rates : Rates
        Recharge and deficit in m/s, (nper, n).
    native : Native | None
        Recharge on the dates of its record.
    etp : np.ndarray | None
        Potential rate of evapotranspiration in m/s, (nper, n).
    evaporation : Evaporation | None
        What the aquifer can lose.
    runoff_rate : np.ndarray | None
        Runoff on the land of the catchment in m/s, (nper,).
    """

    rates: Rates  # recharge and deficit, (nper, n) m/s
    native: Native | None  # the recharge on the dates of its record
    etp: np.ndarray | None  # (nper, n) m/s, the potential rate
    evaporation: Evaporation | None  # what the aquifer can lose
    runoff_rate: np.ndarray | None  # (nper,) m/s on the land of the catchment


def climate_on_the_aquifer(
    given: Given,
    column: Column,
    lakes: LakesOnMesh,
    boundaries: tuple,
    soil: SoilProduct | None = None,
) -> Climate:
    """The recharge, the evaporation and the overland runoff of each period.

    With `[model.soil]` the three come from the daily balance of the soil: its drainage is the
    recharge, the demand it did not meet goes to the aquifer, and its runoff replaces the loaded
    one. Without it, each comes from its own section.

    Parameters
    ----------
    given : Given
        Inputs of `build`. Set in `model.model.build`.
    column : Column
        Layers of the model. Set in `model.model.build`.
    lakes : LakesOnMesh
        Where the lakes stand, from `model.model.dig_the_lakes`.
    boundaries : tuple
        Boundaries of the model, from `model.model.boundaries_of`.
    soil : SoilProduct | None, optional
        Daily soil balance when already computed. Set in `pipeline.prepare.model_step`.

    Returns
    -------
    Climate
        Recharge, evaporation and runoff of each period.

    Raises
    ------
    ConfigError
        When `[model.evapotranspiration]` has no rate and takes no water (E102).
    """
    options, time, n = given.options, given.time, given.grid.n_cells
    rule = options.recharge or RechargeOptions()
    record, on_cells = _records_or_cells(given, "recharge", rule)
    soil_runoff = unmet_etp = None
    if options.soil is not None:
        balance = soil or soil_of(
            given.loaded, options.soil, time, given.site, options.weather_limits
        )
        on_cells, unmet_etp, soil_runoff = _soil_on_cells(given, balance, rule)
    rates = recharge_rates(
        rule,
        time,
        n,
        record,
        cells=on_cells,
        no_recharge=lakes.on_lake,
        folder=given.folder,
        policy=given.policy,
        limits=options.weather_limits,
    )
    native = None
    if record is not None and options.soil is None:
        native = native_rates(record, time)
    if native is not None:
        native = dataclasses.replace(native, periods=rates.recharge)

    etp_options, etp = options.evapotranspiration, None
    no_rate = etp_options is not None and etp_options.rate is None and "pet" not in given.loaded
    if no_rate and options.soil is None and rates.deficit is None:
        raise ConfigError(
            "[model.evapotranspiration] has no rate and takes no water: write its rate, "
            "[data] pet or [model.soil], or remove it",
            code="E102",
        )
    if etp_options is not None and not no_rate:
        etp_record, etp_cells = _records_or_cells(given, "pet", etp_options)
        etp = etp_rates(etp_options, time, n, etp_record, etp_cells, given.folder, given.policy)
    open_water = lakes.on_lake.copy()
    for boundary in boundaries:
        if isinstance(boundary, FixedHead) and boundary.name in ("ocean", "stream"):
            open_water[np.asarray(boundary.cells, dtype=np.int64)] = True
    if options.soil is not None:
        band = 0.0 if options.drain is None else options.drain.band_depth
        evaporation = soil_evaporation(
            unmet_etp, column, open_water, etp_options or EtpOptions(), band
        )
    else:
        evaporation = etp_evaporation(etp, rates.deficit, column, etp_options, open_water)

    runoff = soil_runoff if soil_runoff is not None else given.loaded.get("runoff")
    runoff_rate = catchment_rate(time, runoff, "runoff", given.policy, given.watershed)
    return Climate(rates, native, etp, evaporation, runoff_rate)


def _records_or_cells(given: Given, variable: str, options) -> tuple:
    """One variable of the climate, as (its station records, None) or (None, its rates on cells).

    `spread` of the section decides. `uniform` gives every cell the catchment mean of the grids.
    `distributed` gives each cell the value of its place. A mesh of one cell takes the area mean
    over the catchment, as records that keep the steps of the grids.

    Parameters
    ----------
    given : Given
        Inputs of `build`. Set in `model.model.build`.
    variable : str
        Section of `[data]` of the variable, `recharge` or `pet`.
    options : RechargeOptions | EtpOptions
        Section of `[model]` of the variable, whose `spread` and `interpolation` are read. From
        `Given.options` or set in `model.model.climate_on_the_aquifer`.

    Returns
    -------
    tuple
        Station records and None, or None and the rates on the cells.
    """
    time, grid, outline, policy = given.time, given.grid, given.watershed, given.policy
    item = given.loaded.get(variable)
    if item is None:
        return None, None
    grids = grids_of(item)
    lumped = grid.engine in LUMPED
    if lumped and grids and all(g.stamps is not None for g in grids):
        return catchment_records(grids, grid, outline, variable), None
    if options.spread == "uniform" or lumped:
        grids = [uniform_grid(g, outline) for g in grids]
    if grids:
        label = f"[data.{variable}]"
        return None, grids_on_cells(
            grids,
            time,
            grid,
            options.interpolation,
            policy=policy,
            peak_label=label,
            idw=options.idw,
            limits=given.options.weather_limits,
        )
    if options.spread == "distributed" and item.records and not lumped:
        return None, stations_on_cells(
            item.records, time, grid, options.interpolation, policy=policy, idw=options.idw
        )
    return item.records or None, None


def _soil_on_cells(
    given: Given, balance: SoilProduct, rule: RechargeOptions
) -> tuple[np.ndarray, np.ndarray, Gridded]:
    """The recharge and the unmet ETP of the soil balance on the cells, and its gridded runoff.

    Parameters
    ----------
    given : Given
        Inputs of `build`. Set in `model.model.build`.
    balance : SoilProduct
        Daily soil balance on its grid. Set in `model.model.climate_on_the_aquifer`.
    rule : RechargeOptions
        Section `[model.recharge]`. Set in `model.model.climate_on_the_aquifer`.

    Returns
    -------
    recharge : np.ndarray
        Recharge of the balance on the cells, per period.
    unmet : np.ndarray
        Unmet ETP on the cells, per period.
    runoff : Gridded
        Gridded runoff of the balance.
    """

    def gridded(values: np.ndarray) -> Gridded:
        """Wrap one daily array of the balance as a grid.

        Parameters
        ----------
        values : np.ndarray
            Daily values on the grid of the balance.

        Returns
        -------
        Gridded
            Grid with its days, pixel centres and the CRS of the site.
        """
        return Gridded(balance.days, balance.x, balance.y, values, given.site.crs)

    def on_cells(values: np.ndarray) -> np.ndarray:
        """Average one daily array of the balance onto the cells and periods.

        Parameters
        ----------
        values : np.ndarray
            Daily values on the grid of the balance. From `SoilProduct.recharge` or
            `SoilProduct.residual_etp`.

        Returns
        -------
        np.ndarray
            Rate of each cell and period.
        """
        rates = grids_on_cells(
            [gridded(values)],
            given.time,
            given.grid,
            rule.interpolation,
            policy=given.policy,
            idw=rule.idw,
        )
        return np.asarray(rates, dtype=float)

    return on_cells(balance.recharge), on_cells(balance.residual_etp), gridded(balance.runoff)


# --- 7. the runoff of the land and the water of the lakes -----------------------------------


def land_area_of(site: Site, lake_area: float) -> float:
    """The catchment area in m2 that gives overland runoff: the basin without the lakes.

    The rain on a lake is counted as its own rainfall, so counting the lakes here would count
    that water twice. The bed a falling lake uncovers gives runoff with `exposed_band_runoff` only.

    Parameters
    ----------
    site : Site
        Terrain of the site, whose `catch_area` is in km2. From `pipeline.prepare.model_site_of`.
    lake_area : float
        Area of the cells under the lakes in m2. Set in `model.model.build`.

    Returns
    -------
    float
        Area in m2, 0 at least.
    """
    return max(float(site.metadata["catch_area"]) * 1.0e6 - lake_area, 0.0)


def water_of_the_lakes(
    given: Given, lakes: LakesOnMesh, climate: Climate, land_area: float, *, routed: bool
) -> dict[str, dict]:
    """The series of each lake, per period, SI. A record of the lake wins over the climate.

    Parameters
    ----------
    given : Given
        Inputs of `build`. Set in `model.model.build`.
    lakes : LakesOnMesh
        Where the lakes stand, from `model.model.dig_the_lakes`.
    climate : Climate
        Climate on the aquifer, from `model.model.climate_on_the_aquifer`.
    land_area : float
        Land area that gives runoff in m2, from `model.model.land_area_of`.
    routed : bool
        True when a stream network of the catchment takes its runoff. Set in `model.model.build`.

    Returns
    -------
    dict[str, dict]
        Series of each lake by name, per period, in SI.
    """
    options, time = given.options.lakes, given.time
    records = lake_series_of(given.loaded, time, options, given.policy)
    from_climate = lake_climate_of(
        given.loaded,
        time,
        list(options),
        given.site,
        lakes.lines.polygons,
        climate.runoff_rate,
        land_area,
        routed=routed,
        policy=given.policy,
    )
    return records | {name: series | records.get(name, {}) for name, series in from_climate.items()}


def lake_series_of(
    loaded: dict[str, Loaded], time: TimeAxis, lakes: dict[str, LakeOptions], policy: str
) -> dict[str, dict[str, list[float]]]:
    """Period-averaged SI discharge series (m3/s) for loaded `lake_inflow` and `lake_withdrawal`.

    A blank day is no sample. A period the record does not cover follows `policy`.

    Parameters
    ----------
    loaded : dict[str, Loaded]
        Data by the name of its section of `[data]`. From `Given.loaded`.
    time : TimeAxis
        Stress periods of the run. From `Given.time`.
    lakes : dict[str, LakeOptions]
        Lake options by id, from `[model.lakes]`.
    policy : str
        `refuse`, `warn` or `ignore` for a period a record does not cover. From `Given.policy`.

    Returns
    -------
    dict[str, dict[str, list[float]]]
        Discharge series in m3/s of each lake, by id and forcing name.

    Raises
    ------
    ConfigError
        When a record station names no lake (E101).
    """
    out: dict[str, dict[str, list[float]]] = {}
    for variable, keyword in LAKE_RECORDS.items():
        item = loaded.get(variable)
        if item is None:
            continue
        for record in item.records:
            lake_id = str(record.station_id or "")
            if lake_id not in lakes:
                raise ConfigError(
                    f"[data.{variable}] station {lake_id!r} names no lake of [model.lakes]; "
                    "rename the station or remove the source.",
                    code="E101",
                )
            values = to_si(record.values, record.unit, "discharge")
            kept = np.isfinite(values)
            label = f"the [data.{variable}] record of lake {lake_id!r}"
            means = on_periods(time, record.stamps[kept], values[kept], policy, label)
            out.setdefault(lake_id, {})[keyword] = [float(v) for v in means]
    return out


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

    Parameters
    ----------
    loaded : dict[str, Loaded]
        Data by the name of its section of `[data]`. From `Given.loaded`.
    time : TimeAxis
        Stress periods of the run. From `Given.time`.
    lake_ids : list[str]
        Names of the lakes. From `ModelOptions.lakes`.
    site : Site
        Terrain of the site. From `Given.site`.
    polygons : dict
        Footprint of each lake by id. From `LakeMeshLines.polygons`.
    runoff_rate : np.ndarray | None
        Runoff on the land of the catchment in m/s, (nper,). From `Climate.runoff_rate`.
    land_area : float
        Land area that gives runoff in m2, from `model.model.land_area_of`.
    routed : bool
        True when a stream network takes the catchment runoff, so the lakes get no direct runoff.
        Set in `model.model.build`.
    policy : str
        `refuse`, `warn` or `ignore` for a period a record does not cover. From `Given.policy`.

    Returns
    -------
    dict[str, dict[str, np.ndarray]]
        Rain, potential evaporation and runoff of each lake, per period, in SI.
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
        catchment_rate(time, loaded.get("pet"), "pet", policy, watershed),
        runoff_rate,
        areas,
    )


# --- 8. the lakes and the walls -------------------------------------------------------------


def lakes_and_walls(
    given: Given,
    column: Column,
    on_mesh: LakesOnMesh,
    series: dict[str, dict],
    held: set[tuple[int, int]],
    climate: Climate,
) -> tuple[tuple[Lake, ...], tuple[Barrier, ...]]:
    """The lakes with their exchange with the aquifer, and the cutoff walls then the barriers.

    A cutoff wall stands on the shore of its lake, so the bank it seals exchanges no water. The
    last check refuses a wall that a lake or a gap goes around.

    Parameters
    ----------
    given : Given
        Inputs of `build`. Set in `model.model.build`.
    column : Column
        Layers of the model. Set in `model.model.build`.
    on_mesh : LakesOnMesh
        Where the lakes stand, from `model.model.dig_the_lakes`.
    series : dict[str, dict]
        Series of each lake, from `model.model.water_of_the_lakes`.
    held : set[tuple[int, int]]
        (layer, cell) pairs held by a fixed head, from `model.model.held_cells`.
    climate : Climate
        Climate on the aquifer, from `model.model.climate_on_the_aquifer`.

    Returns
    -------
    lakes : tuple[Lake, ...]
        Lake records.
    barriers : tuple[Barrier, ...]
        Cutoff walls then flow barriers.
    """
    options, grid, site, folder = given.options, given.grid, given.site, given.folder
    walls = on_mesh.lines.walls
    lines = [
        (name, barrier_line(barrier, folder, crs=site.crs), barrier)
        for name, barrier in options.barriers.items()
    ]
    barriers = wall_rows(walls, grid, column, on_mesh.cells) + barrier_rows(lines, grid, column)
    sealed = {
        name: sealed_pairs(
            grid, wall.line, on_mesh.cells.get(name, ()), wall.trace, wall.options.laying
        )
        for name, wall in walls.items()
    }
    lakes = lake_records(
        options.lakes,
        grid,
        column,
        on_mesh.cells,
        lake_abacus(given.data("lake_abacus")),
        time=given.time,
        folder=folder,
        beds=on_mesh.beds,
        sealed_faces=sealed,
        series_values=series,
        coverage_policy=given.policy,
        chd_cells=held,
        runoff_rate=climate.runoff_rate,
    )
    check_wall_seal(grid, column, on_mesh.cells, walls, lakes, barriers)
    return lakes, barriers


# --- 9. the water one feature hands to another ----------------------------------------------


def drains_to_streams_and_lakes(
    given: Given,
    column: Column,
    lakes: LakesOnMesh,
    drain: Drain | None,
    rivers: Iterable[ReachNetwork],
    descent: Descent,
) -> list[Transfer]:
    """The seepage of each drain, to the first reach or lake its path on the ground meets.

    Nothing is routed without a network that asks for it (`route_drainage`): the drains then
    take the water out of the model.

    Parameters
    ----------
    given : Given
        Inputs of `build`. Set in `model.model.build`.
    column : Column
        Layers of the model. Set in `model.model.build`.
    lakes : LakesOnMesh
        Where the lakes stand, from `model.model.dig_the_lakes`.
    drain : Drain | None
        Drain of the model, None without one. Set in `model.model.build`.
    rivers : Iterable[ReachNetwork]
        Stream networks. Set in `model.model.build`.
    descent : Descent
        Paths of the water on the ground. Set in `model.model.build`.

    Returns
    -------
    list[Transfer]
        Transfers of the drain seepage, empty when no network routes drainage.
    """
    grid, streams = given.grid, given.options.streams
    if drain is None or not any(streams[network.name].route_drainage for network in rivers):
        return []
    reach_of_cell = {
        int(network.cell[reach]): reach
        for network in rivers
        for reach in range(network.n)
        if network.cell[reach] >= 0
    }
    return drainage_transfers(
        drain.cells,
        descent.stopping_receiver,
        descent.constant_head,
        descent.basin,
        [set(neighbours(grid, cell).tolist()) for cell in range(grid.n_cells)],
        column.top,
        reach_of_cell,
        lakes.lake_of_cell,
    )


def lakes_to_streams_and_lakes(
    lakes: Iterable[Lake], spillways: dict[str, int], rivers: Iterable[ReachNetwork]
) -> list[Transfer]:
    """What each lake outlet releases, to the reach or the lake it names.

    An outlet with `downstream_reach` names no reach. It feeds the reach under its dam.

    Parameters
    ----------
    lakes : Iterable[Lake]
        Lake records. From `model.model.lakes_and_walls`.
    spillways : dict[str, int]
        Cell under the dam of each lake, from `model.lakes.spillway_seeds`.
    rivers : Iterable[ReachNetwork]
        Stream networks. Set in `model.model.build`.

    Returns
    -------
    list[Transfer]
        One transfer per mover outlet.
    """
    transfers: list[Transfer] = []
    for index, lake in enumerate(lakes):
        rows = []
        for outlet in lake.outlets:
            if outlet.mover_receiver is None:
                continue
            receiver = outlet.mover_id
            if outlet.mover_receiver == "reach" and receiver < 0:
                receiver = dam_foot_reach(lake.id, index, spillways.get(lake.id), rivers)
            rows.append(
                (
                    outlet.index,
                    outlet.mover_receiver,
                    receiver,
                    outlet.mover_type,
                    outlet.mover_value,
                )
            )
        transfers += outlet_transfers(rows, location=f"model.lakes.{lake.id}.outlets")
    return transfers


def streams_to_lakes(
    given: Given, lakes: LakesOnMesh, rivers: Iterable[ReachNetwork]
) -> list[Transfer]:
    """The outflow of the last reaches of each network, to the lake they end in.

    Parameters
    ----------
    given : Given
        Inputs of `build`. Set in `model.model.build`.
    lakes : LakesOnMesh
        Where the lakes stand, from `model.model.dig_the_lakes`.
    rivers : Iterable[ReachNetwork]
        Stream networks. Set in `model.model.build`.

    Returns
    -------
    list[Transfer]
        Transfers from the last reaches to the lake they end in.
    """
    index_of = {name: index for index, name in enumerate(given.options.lakes)}
    transfers: list[Transfer] = []
    for network in rivers:
        options = given.options.streams[network.name]
        named = options.outflow_to_lake
        transfers += stream_to_lake_transfers(
            reach_cell=network.cell,
            terminal=network.terminal,
            terminal_lake=network.terminal_lake,
            has_downstream=network.down_ptr[:-1] < network.down_ptr[1:],
            centroids=given.grid.centres,
            lake_cells=list(lakes.cells.values()),
            outlet_xy=given.site.outlet,
            outflow_to_lake=None if named is None else index_of[named],
            rule=options.outflow_rule,
            value=options.outflow_value,
            feeder_snap_m=float(options.lake_feeder_snap),
            keepout_m=float(options.outlet_keepout),
            near_miss=options.lake_feeder_near_miss,
            location=f"model.streams.{network.name}",
        )
    return transfers


# --- to freeze and to compare Models --------------------------------------------------------


def frozen(obj):
    """Mark every NumPy array inside a dataclass/container tree read-only and return `obj`.

    Parameters
    ----------
    obj : object
        Array, dataclass or container to walk. Set in `model.model.build`.

    Returns
    -------
    object
        Same object.
    """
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
    """Field names that differ between two `Model` instances (arrays compared by value).

    Parameters
    ----------
    before : Model
        First Model.
    after : Model
        Second Model.

    Returns
    -------
    set[str]
        Names of the fields that differ.
    """
    out = set()
    for f in fields(Model):
        a, b = getattr(before, f.name), getattr(after, f.name)
        if a is b:
            continue
        if not _same(a, b):
            out.add(f.name)
    return out


def _same(a, b) -> bool:
    """Whether two values are equal, arrays inside dataclasses, dicts and tuples included.

    Parameters
    ----------
    a : object
        First value. Set in `model.model.changed`.
    b : object
        Second value. Set in `model.model.changed`.

    Returns
    -------
    bool
        True when both are equal.
    """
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
