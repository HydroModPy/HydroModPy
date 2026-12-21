"""The data step of a run: load every variable the model will read, once, before the mesh.

A run needs the variables `data.types` declares, plus the ones the rest of the project
reads: a boundary, a lake, the soil balance or a recharge estimate. The planner
(`hydromodpy.data.plan.plan`) lists those with the section that needs each one.

Each variable gets one `Request`: the cache folder `data/<variable>` under the data
root of the call, the box and the CRS of the site, the watershed polygon as a clipping
mask where the variable is spatial, the period (the `date_start`/`date_end` of its
section, else the window of `[simulation.time]` for the dated series), and the DEM
grid the sources rasterise on. Every entry of `[[data.<variable>.sources]]` runs through
its key `SOURCES["<variable>_<source>"]` and the answers merge by appending records,
rasters, gridded fields, features, files and provenance: several sources of one
variable add up.

The DEM is not asked again, the site step already holds it: its raster is recorded under
"dem" as is. A section that sets a `formula` is not fetched: `[data.etp] formula` is
computed from the loaded temperature once every family is in (`computed_etp`), and
`[data.recharge] formula` gives one steady rate from the yearly weather. Then
`[data.volume_closure]` multiplies recharge and runoff by one factor, and
`[recharge_estimates] compare_loaded` sets them aside so the model never reads them. A
planned variable without its section stops the run when it was declared or
`data.inference_mode = "strict"`, and is dropped with a warning when it was inferred
under "warn"; a source that brings back nothing over the domain also gives a warning.
When the call may reach the Hub'Eau host, the delineated catchment area is compared to
the area the gauge publishes (`check_gauge_area`), a warning that never stops the run.
"""

from __future__ import annotations

import warnings
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from hydromodpy.call import Call, permits_host
from hydromodpy.data import SECTIONS, SOURCES
from hydromodpy.data.climate import EtpData
from hydromodpy.data.plan import Plan, plan
from hydromodpy.data.rasters import RasterLoaded
from hydromodpy.data.recharge import RechargeData
from hydromodpy.data.source import Loaded, Request, Window, over_mask
from hydromodpy.data.stations import check_gauge_area
from hydromodpy.errors import ConfigError, DataError, HmpError
from hydromodpy.model.climate import (
    Gridded,
    VolumeClosure,
    basin_series,
    grids_of,
    scaled,
    scenario_of,
    volume_closure,
)
from hydromodpy.model.column import DomainOptions
from hydromodpy.model.estimates import ESTIMATORS, RechargeEstimatesOptions, computed_recharge
from hydromodpy.model.etp import etp_on_grid
from hydromodpy.model.flow import FlowOptions, requested_supports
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
        "substratum",
        "layer_base",
        "property_map",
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
        "lake_levels",
        "lake_inflow",
        "lake_outflow",
        "lake_withdrawal",
        "substratum",
        "layer_base",
        "property_map",
        "soil_capacity",
    }
)
"""Variables loaded without the watershed mask: lake files and user rasters are read whole."""

HUBEAU_HOST = "hubeau.eaufrance.fr"
"""The host the gauge-area check asks for the published catchment area."""


@dataclass(frozen=True)
class DataStep:
    """What the data step of a run loaded, and the plan it followed."""

    loaded: dict[str, Loaded]
    plan: Plan
    closure: VolumeClosure | None = None  # [data.volume_closure], when on
    compared: dict[str, Loaded] | None = None  # set aside by compare_loaded


def data_of(config, site: Site, call: Call) -> DataStep:
    """Load every planned variable of the run, one request each, and return them with the plan.

    `config` is the project, `site` the site the site step built, `call` what the run
    may touch.
    """
    data = config.data
    sections = _sections_of(data)
    the_plan = _plan_of(config, sections)
    window = _window_of(config)
    # An undated run gives its recharge the window of its one sample at the start of
    # the run, so the data step loads it once for a dated and an undated run alike.
    recharge_window = window if window is not None else _undated_window()
    grid = _grid_of(site)
    sources = with_plugins("data.source", SOURCES)
    loaded: dict[str, Loaded] = {}
    strict = data.inference_mode == "strict"
    order = [v for v in the_plan.types if v in TERRAIN_DATA] + [
        v for v in the_plan.types if v not in TERRAIN_DATA
    ]
    for variable in order:
        if variable == "dem":
            # the site step already loaded the DEM: its raster is recorded as is
            loaded["dem"] = Loaded(
                "dem", rasters=(Raster(site.dem, site.transform, site.crs, site.nodata),)
            )
            continue
        if variable not in SECTIONS:
            _warn(f"no [data] section is named '{variable}', the plan entry is ignored")
            continue
        section = sections.get(variable)
        if section is None:
            message = f"the run reads '{variable}' and the project has no [data.{variable}] section"
            if variable in the_plan.inferred and not strict:
                _warn(f"{message}. It goes on without '{variable}'")
                continue
            raise ConfigError(f"{message}, write it", code="E102")
        if isinstance(section, EtpData | RechargeData) and section.formula is not None:
            continue  # a formula is computed from the other families after the load
        request = _request_of(
            variable,
            section,
            site,
            call,
            recharge_window if variable == "recharge" else window,
            grid,
        )
        answer = _load_variable(variable, section, request, call, sources)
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
                "table came back. Check the station codes, the extent and the window, or "
                "remove the section."
            )
        loaded[variable] = answer
    outline = site.polygons.get("watershed")
    if data.etp is not None and data.etp.formula is not None:
        loaded["etp"] = computed_etp(loaded.get("temperature"), data.etp.formula)
    if data.recharge is not None and data.recharge.formula is not None:
        loaded["recharge"] = _formula_recharge(loaded, data.recharge.formula, window, outline)
    closure = None
    if data.volume_closure is not None:
        days = None if window is None else (window[0].date(), window[1].date())
        closure = volume_closure(data.volume_closure, loaded, area_of(site), days, outline)
        for variable in ("recharge", "runoff"):
            if variable in loaded:
                loaded[variable] = scaled(loaded[variable], closure.factor)
        _warn(closure.warning())
    scenario = config.flow.sinks_sources.recharge.scenario
    if scenario is not None and "recharge" in loaded:
        loaded["recharge"] = scenario_of(loaded["recharge"], scenario)
    _check_the_gauge(site, loaded, call)
    estimates = estimates_of(config)
    compared = None
    if estimates is not None and estimates.compare_loaded:
        compared = {v: loaded.pop(v) for v in ("recharge", "runoff") if v in loaded}
    return DataStep(loaded, the_plan, closure, compared)


def estimates_of(config) -> RechargeEstimatesOptions | None:
    """The `[recharge_estimates]` section, None when absent or `enabled = false`."""
    section = config.recharge_estimates
    return section if section is not None and section.enabled else None


def area_of(site: Site) -> float | None:
    """The delineated catchment area in km2, None without a delineation."""
    raw = site.metadata.get("catch_area")
    return float(raw) if raw else None


def _formula_recharge(
    loaded: dict[str, Loaded],
    formula: str,
    window: tuple[datetime, datetime] | None,
    outline: object | None,
) -> Loaded:
    """The steady recharge of `[data.recharge] formula` over the run window, mm/day."""
    rain = basin_series(loaded.get("precipitation"), outline)
    if rain is None:
        raise DataError(
            f'[data.recharge] formula = "{formula}" computes the recharge from '
            "[data.precipitation], which loaded nothing: declare it",
            code="E206",
        )
    steady = computed_recharge(
        formula,
        rain,
        basin_series(loaded.get("temperature"), outline, unit=None),
        window or (rain.index[0], rain.index[-1]),
    )
    return Loaded("recharge", records=(steady.record,))


def computed_etp(temperature: Loaded | None, formula: str) -> Loaded:
    """The daily ETP a `[data.etp] formula` asks for, on the grid and days of the loaded temperature.

    Oudin et al. (2005) or Hamon (1963) from daily mean air temperature, in mm/day on
    the (time, y, x) grid of `[data.temperature]`. The result sits where a loaded ETP
    would, so the soil balance and the evaporation of the model read it like any ETP
    product.
    """
    if temperature is None or not temperature.fields:
        raise DataError(
            f'[data.etp] formula = "{formula}" computes the ETP from [data.temperature], '
            'which loaded no grid: declare it, for instance with source = "sim2"',
            code="E206",
        )
    fields = tuple(_etp_grid(grid, formula) for grid in grids_of(temperature))
    return Loaded("etp", fields=fields)


def _etp_grid(temperature: Gridded, formula: str):
    """The daily ETP dataset of one daily temperature grid, mm/day."""
    import xarray as xr

    grid = temperature
    if grid.stamps is None:
        raise DataError(
            f'[data.etp] formula = "{formula}" needs daily temperature: the grid of '
            "[data.temperature] carries no time axis",
            code="E206",
        )
    etp = etp_on_grid(grid.values, grid.x, grid.y, grid.crs or "", grid.stamps, formula)
    dataset = xr.Dataset(
        {"etp": (("time", "y", "x"), etp)},
        coords={"time": grid.stamps, "y": grid.y, "x": grid.x},
        attrs={"crs": grid.crs, "source": f"formula {formula} on [data.temperature]"},
    )
    dataset["etp"].attrs["units"] = "mm/day"
    return dataset


# -- the plan: which variables the run needs ----------------------------------------------


def _sections_of(data) -> dict[str, Any]:
    """The `[data.<variable>]` sections by variable name; None where the project declares none."""
    return {name: vars(data)[name] for name in SECTIONS}


def _plan_of(config, sections: dict[str, Any]) -> Plan:
    """The variables of the run: the declared `data.types`, then the inferred ones."""
    return plan(
        config.data.types,
        written=(name for name, section in sections.items() if section is not None),
        zone_ids=config.domain.zone_ids,
        providers=_sources_of(config.domain),
        requested_supports=requested_supports(config.flow),
        active_bc=_active_bc(config.flow),
        families_read_by=_families_read_by(config.data, config.flow, estimates_of(config)),
        strict=config.data.inference_mode == "strict",
    )


def _active_bc(flow: FlowOptions) -> tuple[str, ...]:
    """The boundaries the run builds: the enabled `[flow.bc]` entries, plus the lakes and the stream networks."""
    active = [name for name, bc in flow.bc.items() if bc.enabled]
    sinks = flow.sinks_sources
    if any(lake.enabled for lake in sinks.lakes.values()):
        active.append("lake")
    if any(network.enabled for network in sinks.sfr.values()):
        active.append("sfr")
    return tuple(active)


def _sources_of(domain: DomainOptions) -> tuple[str, ...]:
    """The kinds of support `[domain.supports]` declares, in order, without duplicates."""
    kinds: list[str] = []
    for support in domain.supports.values():
        if support.kind not in kinds:
            kinds.append(support.kind)
    return tuple(kinds)


def _families_read_by(data, flow: FlowOptions, estimates) -> dict[str, tuple[str, ...]]:
    """The data families each part of the project reads, keyed by the section that reads them."""
    reads: dict[str, tuple[str, ...]] = {}
    soil = flow.sinks_sources.recharge.soil
    if soil is not None:
        families = ["precipitation", "etp"]
        if soil.snow is not None:
            families.append("temperature")
        reads["[flow.sinks_sources.recharge.soil]"] = tuple(families)
    if data.etp is not None and data.etp.formula is not None:
        reads["[data.etp] formula"] = ("temperature",)
    if data.recharge is not None and data.recharge.formula is not None:
        name = data.recharge.formula
        if name not in ESTIMATORS:
            raise ConfigError(
                f"[data.recharge] formula {name!r} is not one of {', '.join(ESTIMATORS)}",
                code="E101",
            )
        reads["[data.recharge] formula"] = ("recharge", *ESTIMATORS[name][0])
    if estimates is not None:
        families = [family for name in estimates.selected() for family in ESTIMATORS[name][0]]
        if estimates.soil is not None:
            families += ["precipitation", "etp"]
            if estimates.soil.snow is not None:
                families.append("temperature")
        reads["[recharge_estimates]"] = tuple(dict.fromkeys(families))
    return reads


# -- one request per variable -------------------------------------------------------------


def _window_of(config) -> tuple[datetime, datetime] | None:
    """The window `[simulation.time]` gives to a section without its own dates."""
    simulation = config.simulation
    if simulation is None or simulation.time is None:
        return None
    return _day_start(simulation.time.start_datetime), _day_start(simulation.time.end_datetime)


def _undated_window() -> tuple[datetime, datetime]:
    """The window of an undated run: its one sample, at the start of the run."""
    start = datetime.fromisoformat(str(undated().start))
    return start, start


def _day_start(moment: str | datetime) -> datetime:
    """The day a moment falls on, at midnight, naive UTC: the bounds of a request are days."""
    if isinstance(moment, str):
        moment = datetime.fromisoformat(moment)
    if moment.tzinfo is not None:
        moment = moment.astimezone(UTC).replace(tzinfo=None)
    return moment.replace(hour=0, minute=0, second=0, microsecond=0)


def _period_of(variable: str, section, window: tuple[datetime, datetime] | None):
    """The period of one request: the section dates, else the run window for the dated variables."""
    if variable in TERRAIN_DATA:
        return None
    if isinstance(section, Window) and section.date_start and section.date_end:
        return _day_start(section.date_start), _day_start(section.date_end)
    if variable in STATIC or window is None:
        return None
    return window


def _mask_of(variable: str, site: Site):
    """The polygon a spatial variable is clipped to: the watershed, or the buffered box for the geology."""
    if variable == "dem" or variable in UNMASKED:
        return None
    if variable == "geology" and site.rasters.get("watershed_box_buff_dem") is not None:
        return site.polygons.get("watershed_box_buff")
    return site.polygons.get("watershed")


def _grid_of(site: Site) -> Raster:
    """The grid the sources rasterise on: the DEM clipped to the domain, else the site DEM."""
    clipped = site.rasters.get("watershed_dem")
    if clipped is not None:
        return clipped
    return Raster(site.dem, site.transform, site.crs, site.nodata)


def _request_of(variable: str, section, site: Site, call: Call, window, grid: Raster) -> Request:
    """The one request of a variable: its cache folder, the box and CRS of the site, the mask, the period, the grid."""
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
    mask_path = getattr(section, "mask_path", None)
    return request if mask_path is None else over_mask(request, mask_path, call)


def _load_variable(variable: str, section, request: Request, call: Call, sources) -> Loaded:
    """Call every source of the section and merge their answers."""
    if not section.sources:
        return Loaded(variable)
    parts = []
    for entry in section.sources:
        key = f"{variable}_{entry.source}"
        if key not in sources:
            raise ConfigError(
                f"[data.{variable}] source {entry.source!r} is not served, pick one of "
                f"{sorted(k[len(variable) + 1 :] for k in sources if k.startswith(variable + '_'))}",
                code="E101",
            )
        # a station named by its id is read wherever it lies, so no box goes with it
        named = getattr(entry, "station_ids", None)
        asked = replace(request, bbox=None, mask=None) if named else request
        parts.append(sources[key](entry, asked, call))
    return _merge(variable, parts)


# -- the merge of the sources of one variable ---------------------------------------------


@dataclass(frozen=True)
class NamedRaster(Raster):
    """A raster that keeps the `name` its source entry declared (a layer base, a property map)."""

    name: str = ""


def _with_name(raster: Raster, name: str | None) -> Raster:
    """The raster carrying the name of its part, when the part declares one."""
    if name is None or (isinstance(raster, NamedRaster) and raster.name == name):
        return raster
    return NamedRaster(raster.values, raster.transform, raster.crs, raster.nodata, name)


def _concat_features(first, second):
    """Two feature tables of two sources, concatenated, keeping the CRS of the first."""
    import pandas as pd

    frame = pd.concat([first, second], ignore_index=True)
    crs = getattr(first, "crs", None)
    if crs is not None:
        import geopandas as gpd

        return gpd.GeoDataFrame(frame, crs=crs)
    return frame


def _merge(variable: str, parts: list[Loaded]) -> Loaded:
    """The answers of every source of one variable, appended.

    A raster of a named part (a `RasterLoaded` of [data.layer_base]) keeps its `name` on
    the raster itself, so the merge of several sources does not lose it.
    """
    if len(parts) == 1:
        part = parts[0]
        name = part.name if isinstance(part, RasterLoaded) else None
        if name is not None and part.rasters:
            return replace(part, rasters=tuple(_with_name(r, name) for r in part.rasters))
        return part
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
        name = part.name if isinstance(part, RasterLoaded) else None
        rasters.extend(_with_name(r, name) for r in part.rasters)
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


def _check_the_gauge(site: Site, loaded: dict[str, Loaded], call: Call) -> None:
    """Warn when the catchment area is far from the one its gauge publishes.

    The gauge is the one hydrometry station of the run. A gauge that is no Hub'Eau code, a
    run without a delineated area or an offline call is not checked.
    """
    records = loaded.get("hydrometry", Loaded("hydrometry")).records
    if len(records) != 1 or not permits_host(call.bounds, HUBEAU_HOST):
        return
    try:
        check_gauge_area(call, str(records[0].station_id), area_of(site))
    except HmpError as error:  # a cross-check over the network never stops the run
        _warn(f"the area of the gauge could not be checked: {error}")


def _warn(message: str) -> None:
    warnings.warn(message, UserWarning, stacklevel=3)
