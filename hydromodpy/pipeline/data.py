"""The data step of a run: load every kind of data written in [data], once, before the mesh.

Each kind gets one `Request`: the cache folder `data/<kind>` under the data root of the
call, the box and the CRS of the site, the watershed polygon as a clipping mask where the
kind is spatial, the period (`start` and `end` of its section, else those of [run] for the
dated series), and the DEM grid the sources rasterise on. Every source of a section runs
through its key `SOURCES["<kind>_<source>"]` and the answers merge by appending records,
rasters, gridded fields, features, files and provenance: several sources of one kind add up.

The DEM is not asked again, the site step already holds it. A `formula` is not fetched:
`[data.pet] formula` is computed from the loaded temperature once every kind is in, and
`[data.recharge] formula` gives one steady rate from the yearly weather. Then the closure
multiplies recharge and runoff by one factor, the scenario and the factor of the recharge
apply, and `[model.recharge_estimates] compare_loaded` sets recharge and runoff aside. A
source that brings back nothing over the domain gives a warning. A run that stops here keeps going
without a source that is refused, as `[run] refused_data` says. When the call may reach the
Hub'Eau host, the catchment area is compared with the one its gauge publishes.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from functools import partial
from typing import Any
from urllib.parse import urlsplit

from hydromodpy.call import Call, permits_host
from hydromodpy.data import SOURCES, http
from hydromodpy.data.climate import PetData
from hydromodpy.data.geology import GeologyLoaded
from hydromodpy.data.rasters import MapEntry
from hydromodpy.data.recharge import RechargeData
from hydromodpy.data.source import Loaded, Request, StationSearch, Window, over_mask
from hydromodpy.data.stations import check_gauge_area
from hydromodpy.errors import ConfigError, DataError, HmpError, NotFoundError
from hydromodpy.events import note, warn
from hydromodpy.model.climate import (
    Gridded,
    VolumeClosure,
    WeatherLimits,
    basin_series,
    grids_of,
    on_each_day,
    scaled,
    scenario_of,
    volume_closure,
)
from hydromodpy.model.estimates import RechargeEstimatesOptions, computed_recharge
from hydromodpy.model.etp import etp_on_grid
from hydromodpy.registry import with_plugins
from hydromodpy.terrain.dem import Raster, Site
from hydromodpy.time import undated

TERRAIN_DATA = ("dem", "geology", "hydrography")
"""The spatial data of the domain, loaded before the dated series: the DEM, the geology, the stream network."""

STATIC = frozenset(
    {
        "lake_geometry",
        "lake_bathymetry",
        "lake_abacus",
        "soil_capacity",
        "impervious",
        "infiltration_ratio",
        "curve_number",
        "crossings",
    }
)
"""Variables with no time axis (maps, tables, lake geometry): the run window does not apply to them."""

UNMASKED = frozenset(
    {
        "lake_geometry",
        "lake_bathymetry",
        "lake_abacus",
        "lake_level",
        "lake_inflow",
        "lake_outflow",
        "lake_withdrawal",
        "soil_capacity",
    }
)
"""Variables loaded without the watershed mask: lake files and user rasters are read whole."""

GAUGED = ("discharge", "recharge", "runoff")
"""Variables whose station is the one of the catchment."""

GRIDS = (".nc", ".tif", ".tiff")
"""Suffixes of the files that hold a grid."""


@dataclass(frozen=True)
class DataStep:
    """What the data step of a run loaded, and the kinds [data] wrote.

    Parameters
    ----------
    loaded : dict[str, Loaded]
        What each kind of data loaded, by kind.
    kinds : tuple[str, ...]
        Kinds that `[data]` wrote.
    closure : VolumeClosure | None, optional
        Factor of `[data] closure`, None when it is not written.
    compared : dict[str, Loaded] | None, optional
        Recharge and runoff that `compare_loaded` sets aside, None without it.
    refused : dict[str, str], optional
        Why each kind that did not load is missing, empty unless `[run] refused_data` keeps going.
    """

    loaded: dict[str, Loaded]
    kinds: tuple[str, ...]
    closure: VolumeClosure | None = None  # [data] closure, when written
    compared: dict[str, Loaded] | None = None  # set aside by compare_loaded
    refused: dict[str, str] = field(default_factory=dict)  # kind -> why it did not load


def data_of(config, site: Site, call: Call) -> DataStep:
    """Load every kind written in [data], one request each.

    `config` is the project, `site` the site the site step built, `call` what the run
    may touch.

    Parameters
    ----------
    config : ProjectBase
        Project, read for `[data]`, `[run]`, `[site]` and `[model]`.
    site : Site
        Site built by the site step. From `Prepared.site` or set in `pipeline.trial._of_trial`.
    call : Call
        What the run may touch.

    Returns
    -------
    DataStep
        Loaded data, kinds, closure, data set aside and data refused.
    """
    data = config.data
    call = replace(call, network=data.network)  # the sources read [data.network] from the call
    kinds = data.declared_kinds()
    window = _window_of(config)
    # An undated run gives its recharge the window of its one sample at the start of
    # the run, so the data step loads it once for a dated and an undated run alike.
    recharge_window = window if window is not None else _undated_window()
    grid = _grid_of(site)
    sources = with_plugins("data.source", SOURCES)
    loaded: dict[str, Loaded] = {}
    keeps_going = config.run.last_step == "data" and config.run.refused_data == "warn"
    refused: dict[str, str] = {}

    def of(kind: str, load: Callable[[], Any], *, derived: bool = False) -> Any:
        """What `load` gives. When the run keeps going, None with a warning for a refusal.

        A wrong key always stops the run. A `derived` kind reads other ones, so it may also miss the
        one that was refused before it.
        """
        try:
            return load()
        except HmpError as error:
            if not keeps_going or not (
                isinstance(error, DataError | NotFoundError) or (derived and refused)
            ):
                raise
            refused[kind] = " ".join(str(error).split())
            _warn(f"[data.{kind}] is missing, the run goes on without it: {refused[kind]}")
            return None

    # the maps of the domain first, then the dated series
    for variable in sorted(kinds, key=lambda kind: kind not in TERRAIN_DATA):
        section = getattr(data, variable)
        note(f"reading {variable}")
        if variable == "dem":
            # the site step already loaded the DEM: its raster is recorded as is
            loaded["dem"] = Loaded(
                "dem",
                rasters=(Raster(site.dem, site.transform, site.crs, site.nodata),),
                files=site.files,
                provenance=site.provenance,
            )
            continue
        if isinstance(section, PetData | RechargeData) and not section.sources:
            continue  # nothing to fetch: a formula is computed after the load
        dates = recharge_window if variable == "recharge" else window
        request = _request_of(variable, section, site, call, dates, grid)
        entries = _at_the_station(variable, section, config.site.gauge)
        answer = of(variable, partial(_load_variable, variable, entries, request, call, sources))
        if answer is None:
            continue
        if isinstance(answer, GeologyLoaded):
            answer = replace(answer, samples=section.samples)
        empty = not (
            answer.records
            or answer.rasters
            or answer.fields
            or answer.features is not None
            or answer.files
        )
        if empty:
            _warn(
                f"[data.{variable}] loaded nothing over this domain: no station, grid or "
                "table came back. Check the stations, the mask and the period, or remove "
                "the section."
            )
        loaded[variable] = answer
    if data.maps:
        maps = of("maps", partial(_named_maps, data.maps, site, call, sources))
        loaded |= {} if maps is None else {"maps": maps}
    outline = site.polygons.get("watershed")
    if data.pet is not None and data.pet.formula is not None:
        limits = config.model.weather_limits
        make = partial(computed_pet, loaded.get("temperature"), data.pet.formula, limits)
        pet = of("pet", make, derived=True)
        loaded |= {} if pet is None else {"pet": pet}
    if data.recharge is not None and data.recharge.formula is not None:
        make = partial(_formula_recharge, loaded, data.recharge.formula, window, outline)
        recharge = of("recharge", make, derived=True)
        loaded |= {} if recharge is None else {"recharge": recharge}
    closure = None
    if data.closure is not None:
        days = None if window is None else (window[0].date(), window[1].date())
        make = partial(
            volume_closure,
            data.closure,
            loaded,
            area_of(site),
            days,
            outline,
            config.site.gauge,
        )
        closure = of("closure", make, derived=True)
        if closure is None:
            refused["closure"] += ". Recharge and runoff are kept as they were read"
    if closure is not None:
        for variable in ("recharge", "runoff"):
            if variable in loaded:
                loaded[variable] = scaled(loaded[variable], closure.factor)
        _warn(closure.warning())
    record = data.recharge
    if record is not None and "recharge" in loaded:
        if record.scenario is not None:
            loaded["recharge"] = scenario_of(loaded["recharge"], record.scenario)
        if record.factor != 1.0:
            loaded["recharge"] = scaled(loaded["recharge"], record.factor, "[data.recharge] factor")
    if "discharge" not in refused:
        _check_the_gauge(config, site, loaded, call)
    estimates = estimates_of(config)
    compared = None
    if estimates is not None and estimates.compare_loaded:
        compared = {v: loaded.pop(v) for v in ("recharge", "runoff") if v in loaded}
    note(", ".join(k for k in kinds if k not in refused) or "nothing loaded")
    return DataStep(loaded, kinds, closure, compared, refused)


def estimates_of(config) -> RechargeEstimatesOptions | None:
    """The `[model.recharge_estimates]` section, None when absent.

    Parameters
    ----------
    config : ProjectBase
        Project to read.

    Returns
    -------
    RechargeEstimatesOptions | None
        The section, None when absent.
    """
    return config.model.recharge_estimates


def area_of(site: Site) -> float | None:
    """The delineated catchment area in km2, None without a delineation.

    Parameters
    ----------
    site : Site
        Site to read. From `Prepared.site` or set in `pipeline.trial._of_trial`.

    Returns
    -------
    float | None
        Catchment area in km2, None without a delineation.
    """
    raw = site.metadata.get("catch_area")
    return float(raw) if raw else None


def _formula_recharge(
    loaded: dict[str, Loaded],
    formula: str,
    window: tuple[datetime, datetime] | None,
    outline: object | None,
) -> Loaded:
    """The steady recharge of `[data.recharge] formula` over the run window, mm/day.

    Parameters
    ----------
    loaded : dict[str, Loaded]
        Data of the run by kind, read for precipitation and temperature. Set in
        `pipeline.data.data_of`.
    formula : str
        Name of the recharge formula, from `[data.recharge]`.
    window : tuple[datetime, datetime] | None
        Start and end of the run, None to take the extent of the rain. From
        `pipeline.data._window_of`.
    outline : object | None
        Polygon of the catchment, None when there is none. Set in `pipeline.data.data_of`.

    Returns
    -------
    Loaded
        Steady recharge as loaded data, in mm/day.

    Raises
    ------
    DataError
        When no precipitation is loaded.
    """
    rain = on_each_day(basin_series(loaded.get("precipitation"), outline))
    if rain is None:
        raise DataError(
            f'[data.recharge] formula = "{formula}" computes the recharge from '
            "[data.precipitation], which loaded nothing: declare it",
            code="E206",
        )
    steady = computed_recharge(
        formula,
        rain,
        on_each_day(basin_series(loaded.get("temperature"), outline, unit=None)),
        window or (rain.index[0], rain.index[-1]),
    )
    return Loaded("recharge", records=(steady.record,))


def computed_pet(
    temperature: Loaded | None, formula: str, limits: WeatherLimits = WeatherLimits()
) -> Loaded:
    """The daily potential evapotranspiration of a `[data.pet] formula`, mm/day.

    Oudin et al. (2005) or Hamon (1963) from the daily mean air temperature, on the
    (time, y, x) grid of `[data.temperature]`. The result sits where a loaded pet would,
    so the soil balance and the evaporation of the model read it like any product.

    Parameters
    ----------
    temperature : Loaded | None
        Loaded daily mean air temperature, None when it is not declared. Set in
        `pipeline.data.data_of`.
    formula : str
        Name of the PET formula, from `[data.pet]`.
    limits : WeatherLimits, optional
        Limits of the weather values, from `[model] weather_limits`.

    Returns
    -------
    Loaded
        Daily PET grids in mm/day, on the grids of the temperature.

    Raises
    ------
    DataError
        When no temperature grid is loaded.
    """
    if temperature is None or not temperature.fields:
        raise DataError(
            f'[data.pet] formula = "{formula}" computes the pet from [data.temperature], '
            'which loaded no grid: write temperature = "sim2" or a NetCDF',
            code="E206",
        )
    fields = tuple(_pet_grid(grid, formula, limits) for grid in grids_of(temperature))
    return Loaded("pet", fields=fields)


def _pet_grid(temperature: Gridded, formula: str, limits: WeatherLimits):
    """The daily pet dataset of one daily temperature grid, mm/day.

    Parameters
    ----------
    temperature : Gridded
        One grid of daily temperature. Set in `pipeline.data.computed_pet`.
    formula : str
        Name of the PET formula, from `[data.pet]`.
    limits : WeatherLimits
        Limits of the weather values, from `[model] weather_limits`.

    Returns
    -------
    Dataset
        Dataset of the daily PET in mm/day, (time, y, x).

    Raises
    ------
    DataError
        When the grid has no time axis.
    """
    import xarray as xr

    grid = temperature
    if grid.stamps is None:
        raise DataError(
            f'[data.pet] formula = "{formula}" needs daily temperature: the grid of '
            "[data.temperature] carries no time axis",
            code="E206",
        )
    pet = etp_on_grid(grid.values, grid.x, grid.y, grid.crs or "", grid.stamps, formula, limits)
    dataset = xr.Dataset(
        {"pet": (("time", "y", "x"), pet)},
        coords={"time": grid.stamps, "y": grid.y, "x": grid.x},
        attrs={"crs": grid.crs, "source": f"formula {formula} on [data.temperature]"},
    )
    dataset["pet"].attrs["units"] = "mm/day"
    return dataset


# -- one request per variable -------------------------------------------------------------


def _window_of(config) -> tuple[datetime, datetime] | None:
    """The window `[run]` gives to a section without its own dates.

    Parameters
    ----------
    config : ProjectBase
        Project, read for `[run]`.

    Returns
    -------
    tuple[datetime, datetime] | None
        Start and end of the run at midnight, None for a run without a start.
    """
    if config.run.start is None:
        return None
    return _day_start(config.run.start), _day_start(config.run.end)


def _undated_window() -> tuple[datetime, datetime]:
    """The window of an undated run: its one sample, at the start of the run.

    Returns
    -------
    start : datetime
        Start of the undated time axis.
    end : datetime
        The same moment.
    """
    start = datetime.fromisoformat(str(undated().start))
    return start, start


def _day_start(moment: str | date) -> datetime:
    """The day a moment falls on, at midnight, naive UTC: the bounds of a request are days.

    Parameters
    ----------
    moment : str | date
        Date, date and time, or ISO text.

    Returns
    -------
    datetime
        Midnight of the day, without time zone, in UTC.
    """
    if isinstance(moment, str):
        moment = datetime.fromisoformat(moment)
    if not isinstance(moment, datetime):
        return datetime(moment.year, moment.month, moment.day)
    if moment.tzinfo is not None:
        moment = moment.astimezone(UTC).replace(tzinfo=None)
    return moment.replace(hour=0, minute=0, second=0, microsecond=0)


def _period_of(variable: str, section, window: tuple[datetime, datetime] | None):
    """The period of one request: each bound of the section, else the one of the run.

    Parameters
    ----------
    variable : str
        Kind of data. Set in `pipeline.data.data_of`.
    section : BaseModel
        Section `[data.<variable>]`. Set in `pipeline.data.data_of`.
    window : tuple[datetime, datetime] | None
        Start and end of the run, None for none. Set in `pipeline.data.data_of`.

    Returns
    -------
    tuple
        Start and end of the request, None for terrain data or an open bound.
    """
    if variable in TERRAIN_DATA:
        return None
    first, last = (None, None) if window is None or variable in STATIC else window
    if isinstance(section, Window):
        first = first if section.start is None else _day_start(section.start)
        last = last if section.end is None else _day_start(section.end)
    return None if first is None or last is None else (first, last)


def _mask_of(variable: str, site: Site):
    """Give the polygon a spatial variable is clipped to.

    It is the watershed, or the buffered box for the geology.

    Parameters
    ----------
    variable : str
        Kind of data. Set in `pipeline.data.data_of`.
    site : Site
        Site whose polygons clip the data. From `Prepared.site` or set in
        `pipeline.trial._of_trial`.

    Returns
    -------
    Polygon
        Clipping polygon, None for a variable read whole.
    """
    if variable == "dem" or variable in UNMASKED:
        return None
    if variable == "geology" and site.rasters.get("watershed_box_buff_dem") is not None:
        return site.polygons.get("watershed_box_buff")
    return site.polygons.get("watershed")


def _grid_of(site: Site) -> Raster | None:
    """The grid the sources rasterise on: the DEM clipped to the domain, else the site DEM.

    Parameters
    ----------
    site : Site
        Site to read. From `Prepared.site` or set in `pipeline.trial._of_trial`.

    Returns
    -------
    Raster | None
        DEM clipped to the watershed, else the DEM of the site, None for a site without a DEM.
    """
    if site.without_ground:
        return None
    clipped = site.rasters.get("watershed_dem")
    if clipped is not None:
        return clipped
    return Raster(site.dem, site.transform, site.crs, site.nodata)


def _request_of(variable: str, section, site: Site, call: Call, window, grid) -> Request:
    """Make the one request of a variable.

    It holds its cache folder, the box and CRS of the site, the mask, the period and the grid.

    Parameters
    ----------
    variable : str
        Kind of data. Set in `pipeline.data.data_of`.
    section : BaseModel
        Section `[data.<variable>]`. Set in `pipeline.data.data_of`.
    site : Site
        Site that gives the box, the CRS and the mask. From `Prepared.site` or set in
        `pipeline.trial._of_trial`.
    call : Call
        What the run may touch. Set in `pipeline.data.data_of`.
    window : tuple
        Start and end of the run, None for none. Set in `pipeline.data.data_of`.
    grid : Raster | None
        DEM grid the sources rasterise on, None without a DEM. From `pipeline.data._grid_of`.

    Returns
    -------
    Request
        Request of the variable.
    """
    period = _period_of(variable, section, window)
    start, end = period if period is not None else (None, None)
    request = Request(
        variable=variable,
        folder=call.data_root / "data" / variable,
        bbox=site.bounds,
        crs=site.crs,
        mask=_mask_of(variable, site),
        start=start,
        end=end,
        grid=grid,
    )
    mask = getattr(section, "mask", None)
    return request if mask is None else over_mask(request, mask, call)


def _at_the_station(variable: str, section, gauge: str | None) -> list:
    """The sources of a section, those of a catchment series reading its one station alone.

    The station is `station` of the section, else [site] gauge. A source that names other stations
    is refused, and one that reads a grid has none.

    Parameters
    ----------
    variable : str
        Kind of data. Set in `pipeline.data.data_of`.
    section : BaseModel
        Section `[data.<variable>]`. Set in `pipeline.data.data_of`.
    gauge : str | None
        Station of `[site] gauge`, None when it is not written.

    Returns
    -------
    list
        Source entries, set to the one station for a catchment series.

    Raises
    ------
    ConfigError
        When a source names other stations.
    """
    if variable not in GAUGED:
        return section.sources
    key, station = f"[data.{variable}] station", getattr(section, "station", None)
    if station is None:
        key, station = "[site] gauge", gauge
    entries = []
    for entry in section.sources:
        if station is None or not _reads_stations(entry):
            entries.append(entry)
        elif entry.stations and station not in entry.stations:
            raise ConfigError(
                f"{key} is {station} and a source of [data.{variable}] reads "
                f"{', '.join(entry.stations)}: remove its stations, or write {station} in them",
                code="E101",
            )
        else:
            entries.append(entry.model_copy(update={"stations": [station]}))
    return entries


def _reads_stations(entry) -> bool:
    """Whether a source reads chronicles by station, and not a grid.

    Parameters
    ----------
    entry : BaseModel
        One source entry of a section. Set in `pipeline.data._at_the_station`.

    Returns
    -------
    bool
        True when the source reads chronicles by station.
    """
    if isinstance(entry, StationSearch):
        return True
    file = str(getattr(entry, "path", None) or getattr(entry, "url", None) or "")
    return entry.source in ("file", "url") and not file.lower().endswith(GRIDS)


def _load_variable(variable: str, entries: list, request: Request, call: Call, sources) -> Loaded:
    """Call every source of a section and merge their answers.

    Parameters
    ----------
    variable : str
        Kind of data. Set in `pipeline.data.data_of`.
    entries : list
        Source entries of the section. From `pipeline.data._at_the_station`.
    request : Request
        Request of the variable. From `pipeline.data._request_of`.
    call : Call
        What the run may touch. Set in `pipeline.data.data_of`.
    sources : Mapping
        Data sources by `<kind>_<source>` name. From `registry.with_plugins`.

    Returns
    -------
    Loaded
        Merged data of every source.

    Raises
    ------
    ConfigError
        When a source is not served.
    """
    if not entries:
        return Loaded(variable)
    parts = []
    for entry in entries:
        key = f"{variable}_{entry.source}"
        if key not in sources:
            raise ConfigError(
                f"[data.{variable}] source {entry.source!r} is not served, pick one of "
                f"{sorted(k[len(variable) + 1 :] for k in sources if k.startswith(variable + '_'))}",
                code="E101",
            )
        # a station named by its id is read wherever it lies, so no box goes with it
        named = getattr(entry, "stations", None)
        asked = replace(request, bbox=None, mask=None) if named else request
        parts.append(sources[key](entry, asked, call))
    return _merge(variable, parts)


# -- the merge of the sources of one variable ---------------------------------------------


def _named_maps(maps: dict[str, MapEntry], site: Site, call: Call, sources) -> Loaded:
    """The rasters of [data.maps], each under the name the project gives it.

    Parameters
    ----------
    maps : dict[str, MapEntry]
        Entry of each map, from `[data.maps]`.
    site : Site
        Site that gives the box and the CRS. From `Prepared.site` or set in
        `pipeline.trial._of_trial`.
    call : Call
        What the run may touch. Set in `pipeline.data.data_of`.
    sources : Mapping
        Data sources by `<kind>_<source>` name. From `registry.with_plugins`.

    Returns
    -------
    Loaded
        Maps as one loaded set, each raster under its name.
    """
    request = Request("maps", call.data_root / "data" / "maps", site.bounds, site.crs)
    parts = {
        name: sources[f"maps_{spec.source}"](spec, request, call) for name, spec in maps.items()
    }
    return replace(
        _merge("maps", list(parts.values())),
        rasters=tuple(replace(p.rasters[0], name=name) for name, p in parts.items()),
    )


def _concat_features(first, second):
    """Two feature tables of two sources, concatenated, keeping the CRS of the first.

    Parameters
    ----------
    first : GeoDataFrame
        First feature table, whose CRS the result keeps. Set in `pipeline.data._merge`.
    second : GeoDataFrame
        Second feature table. Set in `pipeline.data._merge`.

    Returns
    -------
    DataFrame
        Concatenated table.
    """
    import pandas as pd

    frame = pd.concat([first, second], ignore_index=True)
    crs = getattr(first, "crs", None)
    if crs is not None:
        import geopandas as gpd

        return gpd.GeoDataFrame(frame, crs=crs)
    return frame


def _merge(variable: str, parts: list[Loaded]) -> Loaded:
    """The answers of every source of one variable, appended.

    Parameters
    ----------
    variable : str
        Kind of data.
    parts : list[Loaded]
        Loaded data of each source. Set in `pipeline.data._load_variable` or
        `pipeline.data._named_maps`.

    Returns
    -------
    Loaded
        One loaded set with every record, raster, field, feature and file.
    """
    if len(parts) == 1:
        return parts[0]
    records: list = []
    rasters: list = []
    fields: list = []
    files: list = []
    dropped: list = []
    notes: list = []
    provenance: list = []
    features = None
    for part in parts:
        records.extend(part.records)
        rasters.extend(part.rasters)
        fields.extend(part.fields)
        files.extend(part.files)
        dropped.extend(part.dropped)
        notes.extend(part.warnings)
        provenance.extend(part.provenance)
        if part.features is not None:
            features = (
                part.features if features is None else _concat_features(features, part.features)
            )
    return Loaded(
        variable,
        tuple(records),
        tuple(rasters),
        tuple(fields),
        features,
        tuple(files),
        tuple(dropped),
        tuple(notes),
        tuple(provenance),
    )


# -- the gauge-area cross-check -----------------------------------------------------------


def _check_the_gauge(config, site: Site, loaded: dict[str, Loaded], call: Call) -> None:
    """Compare [site] gauge with the discharge stations of the run, and check the area.

    The gauge is the station the catchment area is checked against (`check_gauge_area`).
    A gauge that names no station of [data.discharge] is refused, and so is a gauge of a
    run that loads no discharge record at all. A gauge that is no Hub'Eau code, a run
    without a delineated area or an offline call is not checked.

    Parameters
    ----------
    config : ProjectBase
        Project, read for `[site] gauge` and `[data.discharge]`.
    site : Site
        Site that gives the delineated area. From `Prepared.site` or set in
        `pipeline.trial._of_trial`.
    loaded : dict[str, Loaded]
        Data of the run by kind. Set in `pipeline.data.data_of`.
    call : Call
        What the run may touch. Set in `pipeline.data.data_of`.

    Raises
    ------
    ConfigError
        When the gauge names no loaded discharge station.
    """
    records = loaded.get("discharge", Loaded("discharge")).records
    gauge = config.site.gauge
    if gauge is not None:
        if not records:
            raise ConfigError(
                f"site.gauge = {gauge!r} names a station, but the run loads no discharge "
                "record: add [data.discharge] sources, or drop gauge",
                code="E102",
            )
        stations = {str(record.station_id).strip().upper() for record in records}
        if stations != {gauge.strip().upper()}:
            raise ConfigError(
                f"site.gauge = {gauge!r} names no station of [data.discharge] "
                f"(loaded: {', '.join(sorted(stations))}), fix one of the two",
                code="E101",
            )
    station = (
        gauge if gauge is not None else str(records[0].station_id) if len(records) == 1 else None
    )
    hubeau = urlsplit(http.network_of(call).addresses.hubeau).hostname
    if station is None or not permits_host(call.bounds, hubeau):
        return
    gap = config.data.discharge.area_warning_gap
    try:
        check_gauge_area(call, station, area_of(site), warn_relative_gap=gap)
    except HmpError as error:  # a cross-check over the network never stops the run
        _warn(f"the area of the gauge could not be checked: {error}")


def _warn(message: str) -> None:
    """Issue a warning that points at the caller.

    Parameters
    ----------
    message : str
        Text of the warning. Set in `pipeline.data._check_the_gauge` or `pipeline.data.data_of`.
    """
    warn(message, stacklevel=3)
