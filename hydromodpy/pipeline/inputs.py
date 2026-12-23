"""What a run read, kept in the run: the records, the grids of weather, and the days of the soil.

The series go to the table `records` as they were read, at their own dates and in their own unit, with
the observed discharges and heads beside the forcings. So a run is compared with its observations and
drawn without the files it was made from. The grids go to `forcing/<kind>/` of `fields.zarr` and the
soil columns to `soil/`, both on axes of their own.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from hydromodpy.data.source import INTERNAL_UNIT, Loaded
from hydromodpy.model.climate import Gridded, basin_series, grids_of
from hydromodpy.model.soil import SoilProduct
from hydromodpy.runs.zarr_store import FolderStore, blosc
from hydromodpy.terrain.dem import Site
from hydromodpy.units import to_si

CATCHMENT_STATION = "catchment"
"""Station of a series that stands for the whole catchment."""

WATER_KINDS = ("recharge", "runoff")
"""Gridded kinds whose mean over the catchment is a record too: a model in one cell reads that mean."""


def write_inputs(
    store: FolderStore, loaded: dict[str, Loaded], soil: SoilProduct | None, site: Site
) -> None:
    """Write the records, the grids of weather and the soil columns of the run.

    Parameters
    ----------
    store : FolderStore
        Run store to write in. Set in `pipeline.record.record`.
    loaded : dict[str, Loaded]
        Data of the run by kind. From `DataStep.loaded`.
    soil : SoilProduct | None
        Daily soil balance, None without a soil. From `Prepared.soil`.
    site : Site
        Site of the run. From `Prepared.site`.
    """
    records = [_rows(kind, item) for kind, item in loaded.items() if item.records]
    for kind, grids in weather_grids(loaded, soil).items():
        for name, grid in _named(kind, grids, loaded):
            _write_grid(store, name, grid, INTERNAL_UNIT[kind], site.crs)
        if kind in WATER_KINDS and (soil is not None or grids[0].stamps is not None):
            records.append(_catchment_rows(kind, grids, loaded, soil, site))
    if records:
        store.write_table("records", pd.concat(records, ignore_index=True))
    if soil is not None:
        write_soil(store, soil)


# -- the records --------------------------------------------------------------------------------


def _table(kind: str, station: str, stamps, values, unit: str, source: str, x=None, y=None):
    """Build the rows of one series for the table `records`.

    Parameters
    ----------
    kind : str
        Kind of the series. Set in `pipeline.inputs.write_inputs`.
    station : str
        Station identifier.
    stamps : array-like
        Date of each value.
    values : array-like
        Values of the series.
    unit : str
        Unit of the values.
    source : str
        Source of the series.
    x : float, optional
        x coordinate of the station, None when unknown. Set in `pipeline.inputs._rows`.
    y : float, optional
        y coordinate of the station, None when unknown. Set in `pipeline.inputs._rows`.

    Returns
    -------
    DataFrame
        One row per value.
    """
    return pd.DataFrame(
        {
            "variable": kind,
            "station_id": station,
            "time": pd.to_datetime(np.asarray(stamps), utc=True),
            "value": np.asarray(values, dtype=float),
            "unit": unit,
            "source": source,
            "x": np.nan if x is None else float(x),
            "y": np.nan if y is None else float(y),
        }
    )


def _rows(kind: str, item: Loaded) -> pd.DataFrame:
    """The rows of the series of one kind.

    Parameters
    ----------
    kind : str
        Kind of the series. Set in `pipeline.inputs.write_inputs`.
    item : Loaded
        Loaded data of the kind. Set in `pipeline.inputs.write_inputs`.

    Returns
    -------
    pd.DataFrame
        Rows of every record of the kind.
    """
    return pd.concat(
        [
            _table(kind, r.station_id or r.source, r.stamps, r.values, r.unit, r.source, r.x, r.y)
            for r in item.records
        ],
        ignore_index=True,
    )


def _catchment_rows(kind: str, grids, loaded, soil: SoilProduct | None, site: Site):
    """The mean of a grid over the catchment, mm/day.

    Parameters
    ----------
    kind : str
        "recharge" or "runoff". Set in `pipeline.inputs.write_inputs`.
    grids : list
        Grids of the kind. Set in `pipeline.inputs.write_inputs`.
    loaded : dict
        Data of the run by kind. From `DataStep.loaded`.
    soil : SoilProduct | None
        Daily soil balance, None without a soil. From `Prepared.soil`.
    site : Site
        Site whose watershed limits the mean. From `Prepared.site`.

    Returns
    -------
    DataFrame
        Rows of the catchment mean in mm/day.
    """
    if soil is not None:
        weights = soil.columns.basin_weight
        values = getattr(soil.fluxes, kind) @ weights
        return _table(kind, CATCHMENT_STATION, soil.days, values, INTERNAL_UNIT[kind], "soil")
    series = basin_series(loaded[kind], (site.polygons or {}).get("watershed"))
    return _table(
        kind, CATCHMENT_STATION, series.index, series, INTERNAL_UNIT[kind], grids[0].source
    )


# -- the grids ----------------------------------------------------------------------------------


def weather_grids(loaded: dict[str, Loaded], soil: SoilProduct | None) -> dict[str, list[Gridded]]:
    """Give the grids of each kind of weather.

    The water the soil gives takes the place of the loaded one.

    Parameters
    ----------
    loaded : dict[str, Loaded]
        Data of the run by kind. From `DataStep.loaded`.
    soil : SoilProduct | None
        Daily soil balance, None without a soil. From `Prepared.soil`.

    Returns
    -------
    dict[str, list[Gridded]]
        Grids of each kind of weather.
    """
    found = {
        kind: grids_of(item)
        for kind, item in loaded.items()
        if item.fields or (item.rasters and kind in WATER_KINDS)
    }
    if soil is not None:
        for kind in WATER_KINDS:
            values = getattr(soil, kind)
            found[kind] = [Gridded(soil.days, soil.x, soil.y, values, soil.crs, "soil")]
    return found


def _named(kind: str, grids: list[Gridded], loaded: dict[str, Loaded]):
    """The grids kept for a kind. The two radiations are two quantities, each under its name.

    Parameters
    ----------
    kind : str
        Kind of weather. Set in `pipeline.inputs.write_inputs`.
    grids : list[Gridded]
        Grids of the kind. Set in `pipeline.inputs.write_inputs`.
    loaded : dict[str, Loaded]
        Data of the run by kind. From `DataStep.loaded`.

    Returns
    -------
    iterable
        Pairs of name and grid to write.
    """
    if kind == "radiation" and loaded[kind].fields:
        names = [next(iter(field.data_vars)) for field in loaded[kind].fields]
        return dict(zip(names, grids, strict=True)).items()
    return [(kind, grids[0])]


def _write_grid(store: FolderStore, name: str, grid: Gridded, unit: str, crs: str | None) -> None:
    """Write one grid under `forcing/<name>/`, with its own axes.

    A map that holds for the run has no time.

    Parameters
    ----------
    store : FolderStore
        Run store to write in. Set in `pipeline.record.record`.
    name : str
        Folder of the grid under `forcing/`. Set in `pipeline.inputs.write_inputs`.
    grid : Gridded
        Grid of one kind of weather. Set in `pipeline.inputs.write_inputs`.
    unit : str
        Unit of the values.
    crs : str | None
        CRS used when the grid has none. From `Site.crs`.
    """
    place = f"forcing/{name}"
    if grid.stamps is not None:
        _write_time(store, place, grid.stamps)
    for axis in "xy":
        store.write_array(
            f"{place}/{axis}",
            np.asarray(getattr(grid, axis), dtype=float),
            (axis,),
            {"units": "m", "axis": axis.upper(), "standard_name": f"projection_{axis}_coordinate"},
        )
    attrs = {"units": unit, "crs": grid.crs or crs, "source": grid.source}
    store.write_array(
        f"{place}/values",
        np.asarray(grid.values, dtype=float),
        ("y", "x") if grid.stamps is None else ("time", "y", "x"),
        attrs,
        fill_value=float("nan"),
        compressors=[blosc(store.storage.compression_level)],
    )


def _write_time(store: FolderStore, place: str, stamps) -> None:
    """Write a time axis in seconds since 1970.

    Parameters
    ----------
    store : FolderStore
        Run store to write in. Set in `pipeline.record.record`.
    place : str
        Group of the axis.
    stamps : array-like
        Dates of the axis. From `Gridded.stamps` or `SoilProduct.days`.
    """
    attrs = {"units": "seconds since 1970-01-01T00:00:00Z", "standard_name": "time", "axis": "T"}
    seconds = np.asarray(stamps, dtype="datetime64[s]").astype(np.int64)
    store.write_array(f"{place}/time", seconds, ("time",), attrs)


# -- the soil -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class SoilSeries:
    """A daily series of the soil columns: where it is in the product, and what it says.

    Parameters
    ----------
    attribute : str
        Name of the series in the soil fluxes.
    kind : str
        "velocity" for a flux from mm/day, "length" for a storage from mm.
    says : str
        Long name of the series.
    """

    attribute: str
    kind: str  # "velocity" from mm/day, or "length" from mm
    says: str


SOIL_SERIES = {
    "evapotranspiration": SoilSeries("etr", "velocity", "Evapotranspiration of the soil"),
    "unmet_evapotranspiration": SoilSeries("residual_etp", "velocity", "Demand the soil left"),
    "recharge": SoilSeries("recharge", "velocity", "Water sent to the water table"),
    "runoff": SoilSeries(
        "runoff", "velocity", "Runoff of the sealed, curve number and fast shares"
    ),
    "curve_number_runoff": SoilSeries("runoff_cn", "velocity", "Curve number share of the runoff"),
    "fast_runoff": SoilSeries("runoff_quick", "velocity", "Soil excess that runs off on the day"),
    "soil_storage": SoilSeries("soil_storage", "length", "Water in the soil"),
    "transit_storage": SoilSeries("transit_storage", "length", "Water on its way to the table"),
    "runoff_storage": SoilSeries("cn_storage", "length", "Water routed by the runoff reservoir"),
    "delayed_runoff_storage": SoilSeries("lag_storage", "length", "Routed runoff not yet released"),
    "snow_storage": SoilSeries("snow_storage", "length", "Water in the snow pack"),
}
"""The series of the soil under `soil/`, m/s over the day or m at its end."""


def write_soil(store: FolderStore, soil: SoilProduct) -> None:
    """The daily fluxes and storages of each soil column, and where each column is.

    Parameters
    ----------
    store : FolderStore
        Run store to write in. Set in `pipeline.record.record`.
    soil : SoilProduct
        Daily soil balance. From `Prepared.soil`.
    """
    _write_time(store, "soil", soil.days)
    for name, series in SOIL_SERIES.items():
        values = getattr(soil.fluxes, series.attribute)
        if values is None:  # no infiltration ratio, so no fast runoff
            values = np.zeros_like(soil.fluxes.runoff)
        rate = series.kind == "velocity"
        store.write_array(
            f"soil/{name}",
            to_si(np.asarray(values, dtype=float), "mm/day" if rate else "mm", series.kind),
            ("time", "soil_column"),
            {
                "units": "m s-1" if rate else "m",
                "long_name": series.says,
                "cell_methods": "time: mean" if rate else "time: point",
            },
            compressors=[blosc(store.storage.compression_level)],
        )
    columns = soil.columns
    for name, values, unit, says in (
        ("x", columns.x, "m", "Easting of the column"),
        ("y", columns.y, "m", "Northing of the column"),
        ("capacity", to_si(soil.parameters.ru_mm, "mm", "length"), "m", "Water the soil can hold"),
        ("grid_cell", columns.cell_index, "1", "Cell of the weather grid, row by row"),
        ("capacity_class", columns.class_index, "1", "Capacity class inside the cell"),
        ("cell_fraction", columns.cell_fraction, "1", "Share of its cell the column covers"),
        ("catchment_weight", columns.basin_weight, "1", "Share of the catchment it covers"),
    ):
        attrs = {"units": unit, "long_name": says}
        store.write_array(f"soil/{name}", np.asarray(values), ("soil_column",), attrs)
