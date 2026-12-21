"""The data step of a run: which variables load, one Request each, in the v2 order.

`data_of(config, site, call)` plans the variables of the run with `data.plan.plan`
(the v2 `DataPlanner.build`, workflow/steps/data.py:129, data/loading/planner.py:44),
then loads each one in the v2 order: dem, geology and hydrography first in plan order
(the sequential types of `DataLoader.load_all`, data/loading/loader.py:109), then the
others in plan order. The DEM is already loaded by the site step
(`pipeline/site.py` `dem_of`, the v2 `_load_dem_data` loader.py:267), so it is not
asked again: its raster comes from the site.

Each variable gets one `Request`: the folder `data/<variable>` under the data root,
the box of the site and its CRS, the watershed polygon as mask where the v2 fills
`mask_path` from `geographic.watershed_shp` (`_apply_default_masks` loader.py:223, dem
:267, geology `_geology_request_mask` :343 which prefers the buffered box, hydrography
:378), the period from the section dates or the simulation window when the v2 applies
it (`_apply_simulation_window_dates` :459, `period_source="simulation_or_overview"` for
water_quality, `_dispatch.py`), and the DEM grid (hydrography `base_raster` =
`geographic.watershed_dem`). Every source of `[[data.<variable>.sources]]` is called
through `SOURCES["<variable>_<source>"]` and the answers merge as the v2 appends them
(`grids.py` `load` :65, `stations.py` `load` :99). A section with a `formula` is not
fetched (loader.py:182). A planned variable without its section stops the run when it
is declared or the mode is strict, and is dropped with a warning when it was inferred
under "warn" (`_handle_missing_data_section` :418, `_is_required_data_type` :447).

`check_gauge_area` (data/stations.py:930, the v2 data/sites/gauge.py:104
`check_run_gauge_area` over data/variables/hydrometry/catchment_area_check.py:147)
stays a warning that never raises and needs the network: it runs only when the call
allows the Hub'Eau host, and its warnings come back in the result.

The plan inputs are plain names, the data layer does not read the model: `families_read_by`
is the v2 config/data_reads.py:14, `active_bc` the v2 model/flow_config.py:625.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from hydromodpy.call import Call, permits_host
from hydromodpy.data import SECTIONS, SOURCES
from hydromodpy.data.plan import Plan, plan
from hydromodpy.data.source import Loaded, Request
from hydromodpy.errors import ConfigError
from hydromodpy.registry import with_plugins
from hydromodpy.terrain.dem import Raster, Site
from hydromodpy.time import undated

SEQUENTIAL = ("dem", "geology", "hydrography")
"""The variables the v2 loads first, those with a `loader_method` in `_dispatch.py`."""

NO_WINDOW = frozenset(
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
"""The specs with `apply_simulation_window=False` and `period_source="config"`."""

NO_MASK = frozenset(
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
"""The variables whose v2 config declares no `mask_path`: lakes and user rasters."""

HUBEAU_HOST = "hubeau.eaufrance.fr"
"""The host `check_gauge_area` asks, the v2 `open_client(bounds)` of gauge.py:118."""


@dataclass(frozen=True)
class DataStep:
    """What the data step of a run loaded: the variables, the plan and the warnings.

    The brief asks for `dict[str, Loaded]` keyed by variable name and the Plan for the
    record of the run; both travel in this one frozen dataclass, `loaded` is the dict.
    """

    loaded: dict[str, Loaded]
    plan: Plan
    warnings: tuple[str, ...] = ()


def _field(obj: Any, name: str, default: Any = None) -> Any:
    """One key of a section, read on a mapping or on an options object."""
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _data_of(config: Any) -> Any:
    """The `[data]` section, validated when the caller passed the raw TOML dict."""
    from hydromodpy.config.schema import data_class

    data = _field(config, "data", None)
    if data is None:
        return data_class().model_validate({})
    if isinstance(data, Mapping):
        return data_class().model_validate(dict(data))
    return data


def _naive(moment: Any) -> datetime:
    """A datetime as naive UTC, the date at midnight the v2 `to_date_bounds` gives."""
    if isinstance(moment, str):
        moment = datetime.fromisoformat(moment)
    if moment.tzinfo is not None:
        moment = moment.astimezone(UTC).replace(tzinfo=None)
    return moment.replace(hour=0, minute=0, second=0, microsecond=0)


def _window_of(config: Any) -> tuple[datetime, datetime] | None:
    """The simulation window a section without its own dates inherits, the v2 window."""
    time = _field(_field(config, "simulation", None), "time", None)
    if time is None:
        return None
    start, end = _field(time, "start_datetime"), _field(time, "end_datetime")
    if start is None or end is None:
        return None
    return _naive(start), _naive(end)


def _undated_window() -> tuple[datetime, datetime]:
    """The window an undated run gives its recharge: one sample at the start of the run.

    The start is the one `time.undated()` puts the run at, 1970-01-01.
    """
    start = datetime.fromisoformat(str(undated().start))
    return start, start


def _period_of(variable: str, section: Any, window: tuple[datetime, datetime] | None):
    """The period of one request: the section dates, else the window the v2 applies."""
    if variable in SEQUENTIAL:
        return None  # the v2 loader methods get no project_period (store.py:114)
    start, end = _field(section, "date_start"), _field(section, "date_end")
    if start and end:
        return _naive(start), _naive(end)
    if variable in NO_WINDOW or window is None:
        return None
    return window


def _mask_of(variable: str, site: Site) -> Any:
    """The watershed polygon of the request, where the v2 fills `mask_path`."""
    if variable == "dem" or variable in NO_MASK:
        return None
    if variable == "geology" and site.rasters.get("watershed_box_buff_dem") is not None:
        return site.polygons.get("watershed_box_buff")
    return site.polygons.get("watershed")


def _grid_of(site: Site) -> Raster:
    """The DEM grid of the requests, the v2 `base_raster` of the hydrography load."""
    clipped = site.rasters.get("watershed_dem")
    if clipped is not None:
        return clipped
    return Raster(site.dem, site.transform, site.crs, site.nodata)


def _active_bc(flow: Any) -> tuple[str, ...]:
    """The active boundaries, the v2 `FlowConfig.active_bc` (model/flow_config.py:625)."""
    bc = _field(flow, "bc", {}) or {}
    active = [key for key, entry in bc.items() if _field(entry, "enabled", True)]
    sinks = _field(flow, "sinks_sources", {}) or {}
    lakes = _field(sinks, "lakes", {}) or {}
    if any(_field(entry, "enabled", False) for entry in lakes.values()):
        active.append("lake")
    networks = _field(sinks, "sfr", {}) or {}
    if any(_field(entry, "enabled", False) for entry in networks.values()):
        active.append("sfr")
    return tuple(active)


def _sources_of(domain: Any) -> tuple[str, ...]:
    """The provider names of `[domain.supports]`, the v2 `support_provider_names`."""
    supports = _field(domain, "supports", {}) or {}
    names: list[str] = []
    for entry in supports.values():
        kind = str(_field(entry, "kind", "")).strip().lower()
        if kind and kind not in names:
            names.append(kind)
    return tuple(names)


def _requested_supports_of(flow: Any) -> tuple[str, ...]:
    """The support ids the heterogeneous flow parameters name, the v2 collector."""
    params = _field(flow, "param", {}) or {}
    out: list[str] = []
    for entry in params.values():
        field = _field(entry, "field", None)
        if field is None or str(_field(field, "kind", "")).lower() != "heterogeneous":
            continue
        sid = _field(field, "field_spatial_id")
        if sid and sid not in out:
            out.append(sid)
    return tuple(out)


def _families_read_by(data: Any, flow: Any, config: Any) -> dict[str, tuple[str, ...]]:
    """The families each section reads, the v2 `families_read_by` (config/data_reads.py)."""
    reads: dict[str, tuple[str, ...]] = {}
    sinks = _field(flow, "sinks_sources", {}) or {}
    recharge = _field(sinks, "recharge", None)
    soil = _field(recharge, "soil", None) if recharge is not None else None
    if soil is not None:
        families = ["precipitation", "etp"]
        snow = _field(soil, "snow", None)
        if snow is not None and _field(snow, "enabled", True):
            families.append("temperature")
        reads["[flow.sinks_sources.recharge.soil]"] = tuple(families)
    etp = _field(data, "etp", None)
    if etp is not None and _field(etp, "formula", None) is not None:
        reads["[data.etp] formula"] = ("temperature",)
    section = _field(data, "recharge", None)
    if section is not None and _field(section, "formula", None) is not None:
        from hydromodpy.model.estimates import ESTIMATORS

        name = str(_field(section, "formula"))
        if name not in ESTIMATORS:
            raise ConfigError(
                f"[data.recharge] formula {name!r} is not one of {', '.join(ESTIMATORS)}",
                code="E101",
            )
        reads["[data.recharge] formula"] = ("recharge", *ESTIMATORS[name][0])
    estimates = _field(config, "recharge_estimates", None)
    if estimates is not None:
        from hydromodpy.model.estimates import ESTIMATORS

        methods = _field(estimates, "methods", "all")
        names = tuple(ESTIMATORS) if methods == "all" else tuple(methods or ())
        families = [family for name in names for family in ESTIMATORS[name][0]]
        if _field(estimates, "soil", None) is not None:
            families += ["precipitation", "etp"]
            if _field(_field(estimates, "soil"), "snow", None) is not None:
                families.append("temperature")
        reads["[recharge_estimates]"] = tuple(dict.fromkeys(families))
    return reads


def _plan_of(config: Any, data: Any) -> Plan:
    """The variables of the run, declared first then inferred, the v2 `DataPlanner.build`."""
    domain, flow = _field(config, "domain", None), _field(config, "flow", None)
    return plan(
        _field(data, "types", ()),
        written=(name for name in SECTIONS if _field(data, name) is not None),
        zone_ids=_field(domain, "zone_ids", ()),
        providers=_sources_of(domain),
        requested_supports=_requested_supports_of(flow),
        active_bc=_active_bc(flow),
        families_read_by=_families_read_by(data, flow, config),
        strict=_field(data, "inference_mode") == "strict",
    )


def _concat_features(first: Any, second: Any) -> Any:
    """Two feature tables of two sources, concatenated as the v2 hydrography does."""
    import pandas as pd

    frame = pd.concat([first, second], ignore_index=True)
    crs = getattr(first, "crs", None)
    if crs is not None:
        import geopandas as gpd

        return gpd.GeoDataFrame(frame, crs=crs)
    return frame


@dataclass(frozen=True)
class NamedRaster(Raster):
    """A raster that keeps the `name` its source entry declared (a layer base, a property map)."""

    name: str = ""


def _with_name(raster: Raster, name: str | None) -> Raster:
    """The raster carrying the name of its part, when the part declares one."""
    if name is None or getattr(raster, "name", None) == name:
        return raster
    return NamedRaster(raster.values, raster.transform, raster.crs, raster.nodata, name)


def _merge(variable: str, parts: list[Loaded]) -> Loaded:
    """The answers of every source of one variable, appended as the v2 does.

    A raster of a named part (a `RasterLoaded` of [data.layer_base]) keeps its `name`
    on the raster itself, so the merge of several sources does not lose it.
    """
    if len(parts) == 1:
        part = parts[0]
        name = getattr(part, "name", None)
        if name is not None and part.rasters:
            return replace(part, rasters=tuple(_with_name(r, name) for r in part.rasters))
        return part
    records: list = []
    rasters: list = []
    fields: list = []
    files: list = []
    dropped: list = []
    notes: list = []
    features = None
    for part in parts:
        records.extend(part.records)
        name = getattr(part, "name", None)
        rasters.extend(_with_name(r, name) for r in part.rasters)
        fields.extend(part.fields)
        files.extend(part.files)
        dropped.extend(part.dropped)
        notes.extend(part.warnings)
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
    )


def _request_of(
    variable: str, section: Any, site: Site, call: Call, window, grid: Raster
) -> Request:
    """The one request of a variable: folder, box and CRS of the site, mask, period, grid."""
    period = _period_of(variable, section, window)
    start, end = period if period is not None else (None, None)
    return Request(
        variable=variable,
        folder=call.data_root / "data" / variable,
        bbox=site.bounds,
        crs=site.crs,
        mask=_mask_of(variable, site),
        start=start,
        end=end,
        grid=grid,
    )


def _load_variable(variable: str, section: Any, request: Request, call: Call, sources) -> Loaded:
    """Call every source of the section and merge their answers."""
    entries = list(_field(section, "sources", ()) or ())
    if not entries:
        return Loaded(variable)
    parts = []
    for entry in entries:
        name = str(_field(entry, "source"))
        key = f"{variable}_{name}"
        if key not in sources:
            raise ConfigError(
                f"[data.{variable}] source {name!r} is not served, pick one of "
                f"{sorted(k[len(variable) + 1 :] for k in sources if k.startswith(variable + '_'))}",
                code="E101",
            )
        parts.append(sources[key](entry, request, call))
    return _merge(variable, parts)


def _gauge_warnings(config: Any, site: Site, loaded: dict[str, Loaded], call: Call) -> list[str]:
    """The warning of `check_gauge_area`, when the call may reach the Hub'Eau host.

    The check never raises; a gauge that is no Hub'Eau code, or a run without an area,
    gives no warning. Offline calls skip it entirely.
    """
    if not permits_host(call.bounds, HUBEAU_HOST):
        return []
    from hydromodpy.data.stations import DEFAULT_WARN_RELATIVE_GAP, check_gauge_area

    gauge = _field(_field(config, "site", None), "gauge", None)
    if gauge is None:
        records = loaded.get("hydrometry", Loaded("hydrometry")).records
        if len(records) == 1:
            gauge = records[0].station_id
    if gauge is None:
        return []
    raw = site.metadata.get("catch_area")
    area = float(raw) if raw else None
    # The check warns by itself; the step keeps the gap as a note, and never touches the
    # warning filters of the process (two runs may share it).
    try:
        gap = check_gauge_area(call, str(gauge), area)
    except Exception as error:  # the guard is only a cross-check, never a refusal
        return [f"check_gauge_area did not run: {error}"]
    if gap is None or abs(gap) <= DEFAULT_WARN_RELATIVE_GAP:
        return []
    return [f"catchment area of gauge {gauge} differs from the published one by {gap:+.1%}"]


def data_of(config: Any, site: Site, call: Call) -> DataStep:
    """Load every planned variable of the run, in the v2 order, one Request each.

    `config` is the project (a `ProjectConfig`, or a namespace whose `domain` and
    `flow` are still raw dicts while their lots are ported), `site` the site the site
    step built, `call` what the run may touch. The DEM is not reloaded: when the plan
    lists it, the raster of the site is recorded under `"dem"`.
    """
    data = _data_of(config)
    the_plan = _plan_of(config, data)
    window = _window_of(config)
    # An undated run gives its recharge the window of its one sample at the start of
    # the run, so the data step loads it once for a dated and an undated run alike.
    recharge_window = window if window is not None else _undated_window()
    grid = _grid_of(site)
    sources = with_plugins("data.source", SOURCES)
    loaded: dict[str, Loaded] = {}
    notes: list[str] = []
    strict = _field(data, "inference_mode") == "strict"
    order = [v for v in the_plan.types if v in SEQUENTIAL] + [
        v for v in the_plan.types if v not in SEQUENTIAL
    ]
    for variable in order:
        if variable == "dem":
            if "dem" in the_plan.types:
                loaded["dem"] = Loaded(
                    "dem",
                    rasters=(Raster(site.dem, site.transform, site.crs, site.nodata),),
                )
            continue
        if variable not in SECTIONS:
            notes.append(f"Unsupported data type '{variable}' in plan.")
            continue
        section = _field(data, variable)
        if section is None:
            message = f"Data variable '{variable}' is active but missing [data.{variable}] section."
            if variable in the_plan.inferred and not strict:
                notes.append(f"{message} The run goes on without '{variable}'.")
                continue
            raise ConfigError(message, code="E102")
        if _field(section, "formula") is not None:
            continue  # computed from the other families after the load (loader.py:182)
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
            notes.append(
                f"[data.{variable}] loaded nothing over this domain: no station, grid or "
                "table came back. Check the station codes, the extent and the window, or "
                "remove the section."
            )
        loaded[variable] = answer
    notes.extend(_gauge_warnings(config, site, loaded, call))
    return DataStep(loaded, the_plan, tuple(notes))
