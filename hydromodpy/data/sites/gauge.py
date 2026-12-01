"""``[site] gauge`` as the station of the series sources of a catchment.

The station of a catchment is written once, in ``[site] gauge``. A series
source keyed by station (``custom`` chronicles, or a registered source that
declares the ``station_ids`` selector) of the variables in
:data:`GAUGE_VARIABLES` takes the station of its section when its
``station_ids`` is empty: ``data.<variable>.station`` when the section writes
one, the gauge otherwise. A list that leaves that station out is refused with
the name of the key. Without a gauge and with exactly one station loaded, that
station is the gauge of the run.

Such a source with a folder path reads the chronicle of each catchment's own
station in it, so :func:`reads_the_station_of_its_site` tells a ``[sites]``
project that a folder shared by every site is no mistake.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hydromodpy.core.exceptions import DataRequestError
from hydromodpy.core.site.config import GaugeConflictError, SiteConfig, resolve_gauge
from hydromodpy.data.source.registry import data_sources

if TYPE_CHECKING:
    from hydromodpy.core.runtime.bounds import Bounds

GAUGE_VARIABLES: tuple[str, ...] = ("hydrometry", "recharge", "runoff")
"""The ``[data.<variable>]`` sections whose stations are the catchment station."""

_GRID_SUFFIXES = frozenset({".nc", ".tif", ".tiff"})


def apply_site_gauge(data: Any, site: SiteConfig | None) -> None:
    """Fill the empty ``station_ids`` of the station sources with the station of their section.

    ``data`` is the ``[data]`` section of a project. The station of a section is
    its ``station`` key when it has one, else ``site.gauge``. A source that lists
    stations without it raises :class:`GaugeConflictError` naming both keys, such
    as ``data.hydrometry.sources[0].station_ids``. A source that reads a grid
    file is left alone.
    """
    if data is None:
        return
    for variable in GAUGE_VARIABLES:
        section = getattr(data, variable, None)
        if section is None:
            continue
        station = getattr(section, "station", None)
        for index, source in enumerate(section.sources):
            if not _keyed_by_station(source, variable):
                continue
            declared = source.station_ids
            field = f"data.{variable}.sources[{index}].station_ids"
            if station is None:
                chosen = resolve_gauge(site, declared, field=field)
            else:
                chosen = _station_of_the_section(station, declared, variable, field)
            if not declared and chosen is not None:
                source.station_ids = [chosen]


def reads_the_station_of_its_site(variable: str, source: Mapping[str, Any]) -> bool:
    """Whether a raw source of ``[data.<variable>]`` reads the station of each site.

    It is a station source of :data:`GAUGE_VARIABLES` that writes no
    ``station_ids``, so each case fills them with the station of its own
    catchment. A path shared by every site is then a folder each one finds its
    own chronicle in. A chronicle of one station named for every site is still
    refused, by the station check of the load.
    """
    if variable not in GAUGE_VARIABLES or not isinstance(source, Mapping):
        return False
    return not source.get("station_ids") and _keyed_by_station(source, variable)


def _station_of_the_section(
    station: str, declared: list[str] | None, variable: str, field: str
) -> str:
    """Return ``data.<variable>.station``, or refuse a list of stations without it."""
    if not declared or station in declared:
        return station
    raise GaugeConflictError(
        f"data.{variable}.station = {station!r} but {field} = {list(declared)!r}. The "
        f"station of the section is the one its sources read: remove {field} to take "
        "it, or write it in the list."
    )


def gauge_of_run(site: SiteConfig | None, hydrometry: Any) -> str | None:
    """Return the gauge a run records: ``site.gauge``, else its single station.

    ``hydrometry`` is the ``LoadResult`` of ``[data.hydrometry]``, or None. With
    no gauge declared and exactly one station loaded, that station is the
    gauge; with none or several, the run has no gauge.
    """
    if site is not None and site.gauge is not None:
        return site.gauge
    points = list(getattr(hydrometry, "points", None) or ())
    if len(points) != 1:
        return None
    return str(points[0].station_id)


def check_run_gauge_area(
    site: SiteConfig | None,
    hydrometry: Any,
    catchment_area_km2: float | None,
    *,
    bounds: Bounds,
) -> None:
    """Warn when the delineated area disagrees with the one the run's gauge publishes.

    The gauge is :func:`gauge_of_run`. A run with several stations and no
    ``[site] gauge`` has none, so nothing is checked. The request to Hub'Eau
    obeys the *bounds* of the call.
    """
    from hydromodpy.core.io.fetch import open_client
    from hydromodpy.data.variables.hydrometry.catchment_area_check import check_gauge_area

    gauge = gauge_of_run(site, hydrometry)
    if gauge is None or not catchment_area_km2:
        return
    with open_client(bounds) as client:
        check_gauge_area(gauge, catchment_area_km2, client=client)


def _selects_by_station(source_name: Any, variable: str) -> bool:
    """True when ``source_name`` is ``file``/``custom`` or selects stations by id.

    The declaration is read on the registered class, so no list of source
    names lives here. A name the registry does not know is not keyed: the
    section validator is the one that refuses it, and a source that cannot
    be served cannot take a gauge either.
    """
    if source_name in ("file", "custom"):
        return True
    try:
        source_cls = data_sources.get(variable, source_name)
    except DataRequestError:
        return False
    return "station_ids" in getattr(source_cls, "selectors", ())


def _keyed_by_station(source: Any, variable: str) -> bool:
    """True for a source whose ``station_ids`` selects catchment stations.

    *source* is a validated source or its raw table.
    """
    if not _selects_by_station(_key(source, "source"), variable):
        return False
    path = _key(source, "path")
    return path is None or Path(str(path)).suffix.lower() not in _GRID_SUFFIXES


def _key(source: Any, name: str) -> Any:
    if isinstance(source, Mapping):
        return source.get(name)
    return getattr(source, name, None)


__all__ = [
    "GAUGE_VARIABLES",
    "apply_site_gauge",
    "check_run_gauge_area",
    "gauge_of_run",
    "reads_the_station_of_its_site",
]
