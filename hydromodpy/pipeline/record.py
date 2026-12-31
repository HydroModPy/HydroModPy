"""What a run writes in its folder: the static layers, the results of each solver, the series.

The fields go to `fields.zarr` and the last state to `final_state.zarr`, both through the `read` of
the solver. The tables go to `tables/`: the budgets, the series at the stations, the parameters, the
lines the mesh follows, and the layers of the catchment as GeoParquet. A solver writes straight in the
run folder, so a long run can be read while it is solved.
"""

from __future__ import annotations

import shutil
from collections.abc import Collection
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from hydromodpy.budget import catchment_series
from hydromodpy.call import Clock, profile_table
from hydromodpy.config.load import keys_of
from hydromodpy.errors import ConfigError
from hydromodpy.fields import FIELDS, SERIES
from hydromodpy.mesh.layout import cell_family_rows, face_family_rows
from hydromodpy.model import Model, ModelOptions
from hydromodpy.model.outlet import catchment_exits
from hydromodpy.model.properties import CATCHMENT, KINDS, properties_of
from hydromodpy.pipeline.fields import write_fields
from hydromodpy.pipeline.inputs import CATCHMENT_STATION, write_inputs
from hydromodpy.pipeline.prepare import Prepared
from hydromodpy.runs.folder import RunFolder, refuse_a_sealed_run
from hydromodpy.runs.options import PointOptions
from hydromodpy.runs.zarr_store import FolderStore, write_layer
from hydromodpy.solvers import Request, Sim, module_of, read
from hydromodpy.terrain.delineate import geographic_tables
from hydromodpy.terrain.streams import network_in_crs, network_table, table_name
from hydromodpy.time import ends_epoch_s
from hydromodpy.units import SI_SPELLING


# %% the results of a run
def record(
    folder: RunFolder, prepared: Prepared, sim: Sim, fitted: Collection[str] = ()
) -> FolderStore:
    """Write the results of the solved flow. Return the store, open for the transports.

    `fitted` has the keys of the project whose values a calibration found.

    Parameters
    ----------
    folder : RunFolder
        Run folder to write in. Set in `pipeline.run._play`.
    prepared : Prepared
        Project with its site, data and Model. Set in `pipeline.run._fill`.
    sim : Sim
        Solved simulation of the flow. Set in `pipeline.run._solve_and_record`.
    fitted : Collection[str], optional
        Keys of the project whose values a calibration found. Set in
        `pipeline.run._solve_and_record`.

    Returns
    -------
    FolderStore
        Store of the run, open for the transports.
    """
    project, model = prepared.project, prepared.model
    folder.facts |= {"solver": project.solver.name}
    # The generic writer runs first, so a solver that rewrites a field from its own files
    # (a text grid file carries fewer digits than the model) has the last word on it.
    store = record_prepared(folder, prepared, fitted)
    if project.model.drain is not None:
        # where a cell seeps depends on it, see `runs/derive.py`
        band = {"drain_band_depth": project.model.drain.band_depth}
        store.root()["ground_altitude"].attrs.update(band)
    read(sim, store, kept_fields(project.run.fields, sim))
    write_catchment_series(folder, store, model)
    write_points(store, prepared, sim)
    return store


def record_prepared(
    folder: RunFolder, prepared: Prepared, fitted: Collection[str] = ()
) -> FolderStore:
    """Write what the steps before the solve made: the catchment, the data, the mesh, the model.

    A step after `[run] until` leaves nothing: after `site` the run holds the terrain and the
    layers of the catchment, and no cell.

    Parameters
    ----------
    folder : RunFolder
        Folder of the run, which must not be sealed.
    prepared : Prepared
        Project and what its steps made.
    fitted : Collection[str], optional
        Dotted keys a calibration found, for the table `parameters`.

    Returns
    -------
    FolderStore
        Store of the run, open for the results.
    """
    refuse_a_sealed_run(folder.path)
    project, grid, model = prepared.project, prepared.grid, prepared.model
    if model is not None:
        grid = model.grid
    n_cells = 0 if grid is None else int(grid.n_cells)
    folder.facts |= {"cells": n_cells or None}
    store = FolderStore(
        folder.path,
        folder.run_id,
        n_cells=n_cells,
        n_layers=0 if model is None else int(np.asarray(model.column.botm).shape[0]),
        precision=project.run.precision,
        storage=project.run.storage,
        study=project.study.model_copy(update={"site": project.study.site or project.site.name}),
        footer={"run": folder.name} | ({} if model is None else {"solver": project.solver.name}),
    )
    write_fields(store, prepared.site, grid, model)
    if model is not None:
        store.write_table("parameters", parameters(model, project.model, fitted))
    if grid is not None and grid.faces is not None:
        store.write_table("line_edges", face_family_rows(grid))
    if grid is not None and grid.chains:
        store.write_table("line_cells", cell_family_rows(grid))
    write_layers(folder, prepared)
    if prepared.step is not None:
        write_inputs(store, prepared.step.loaded, prepared.soil, prepared.site)
    return store


def kept_fields(asked: list[str] | None, sim: Sim) -> frozenset[str] | None:
    """The fields the solver stores: all of them unless `[run] fields` names some.

    Parameters
    ----------
    asked : list[str] | None
        Field names of `[run] fields`, None when it is not written. From `Prepared.project`.
    sim : Sim
        Solved simulation of the flow. Set in `pipeline.run._solve_and_record`.

    Returns
    -------
    frozenset[str] | None
        Fields to store, None for all of them.

    Raises
    ------
    ConfigError
        When a name is not written by the solver.
    """
    if asked is None:
        return None
    writes = [name for name in module_of(sim.solver).WRITES if name in FIELDS]
    unknown = [name for name in asked if name not in writes]
    if unknown:
        raise ConfigError(
            f"[run] fields names {', '.join(unknown)}, which the solver does not write: it writes "
            f"{', '.join(writes)}",
            code="E101",
        )
    # the head and the water table are what every other reading starts from
    return frozenset(asked) | {"head", "water_table_altitude"}


def parameters(model: Model, options: ModelOptions, fitted: Collection[str] = ()) -> pd.DataFrame:
    """The parameters of the run in SI, one row per zone of each property.

    A value is calibrated when a key of `fitted` writes it: alone, for its zone, or by its factor.

    Parameters
    ----------
    model : Model
        Model of the run. From `Prepared.model`.
    options : ModelOptions
        Section `[model]`. From `Prepared.project`.
    fitted : Collection[str], optional
        Keys of the project whose values a calibration found. Set in
        `pipeline.run._solve_and_record`.

    Returns
    -------
    pd.DataFrame
        One row per zone of each property, in SI.
    """
    declared = properties_of(options, transient=True)

    def form(name: str) -> str:
        """Tell how a property is declared.

        Parameters
        ----------
        name : str
            Name of the property. Set in `pipeline.record.parameters`.

        Returns
        -------
        str
            "map", "zones" or "value".
        """
        field = declared[name]
        return "map" if field.map is not None else "zones" if field.zones is not None else "value"

    rows = [
        (name, zone, value, SI_SPELLING[KINDS[name]], form(name))
        for name, zones in model.params.items()
        for zone, value in zones.items()
    ]
    if model.thickness is not None:
        rows.append(("thickness", CATCHMENT, model.thickness, SI_SPELLING["length"], "value"))
    names = ["param_name", "zone_id", "value", "unit", "parameterization"]
    keys = {keys_of(key) for key in fitted}
    found = [
        not keys.isdisjoint(
            ("model", name, *end) for end in ((), ("value",), ("factor",), ("values", zone))
        )
        for name, zone, *_ in rows
    ]
    return pd.DataFrame(rows, columns=names).assign(
        valid_from=pd.Timestamp(datetime.now(UTC)),
        origin=["calibrated" if one else "declared" for one in found],
        calibrated=found,
    )


# %% layers, series and points
def write_layers(folder: RunFolder, prepared: Prepared) -> None:
    """The catchment and the river networks, traced and observed, as GeoParquet tables.

    Parameters
    ----------
    folder : RunFolder
        Run folder to write in. Set in `pipeline.run._play`.
    prepared : Prepared
        Project with its site and data. Set in `pipeline.run._fill`.
    """
    site = prepared.site
    layers = geographic_tables(site)
    layers[table_name("generated")] = network_table(site)
    observed = None if prepared.step is None else prepared.step.loaded.get("hydrography")
    if observed is not None and observed.features is not None and site.crs:
        layers[table_name("reference")] = network_in_crs(observed.features, site.crs)
    for name, frame in layers.items():
        if frame is not None:
            write_layer(folder.path, name, frame)


def series_rows(station: str, variable: str, stamps: np.ndarray, values) -> pd.DataFrame:
    """The rows of a simulated series in the table `timeseries`, one per saved step.

    Parameters
    ----------
    station : str
        Station identifier.
    variable : str
        Name of the series.
    stamps : np.ndarray
        End of each saved step, in s since 1970. From `MemoryStore.time` or
        `pipeline.record.saved_stamps`.
    values : array-like
        Simulated values, one per saved step. Set in `pipeline.record.catchment_rows` or
        `pipeline.record.write_points`.

    Returns
    -------
    pd.DataFrame
        Rows of the table `timeseries`.
    """
    return pd.DataFrame(
        {
            "station_id": station,
            "variable": variable,
            "source": "simulated",
            "timestep": np.arange(len(values)),
            "time": pd.to_datetime(stamps[: len(values)], unit="s", utc=True),
            "value": np.asarray(values, dtype=float),
            "unit": SERIES[variable].units,
        }
    )


def saved_stamps(store: FolderStore) -> np.ndarray:
    """The end of each saved step, s since 1970. A run saved by step has more than its periods.

    Parameters
    ----------
    store : FolderStore
        Run store to read. Set in `pipeline.record.record`.

    Returns
    -------
    np.ndarray
        End of each saved step, in s since 1970.
    """
    return np.asarray(store.root()["time"][:])


def write_catchment_series(folder: RunFolder, store: FolderStore, model: Model) -> None:
    """The discharge of the catchment and the net flow of its wells, from the budgets.

    Parameters
    ----------
    folder : RunFolder
        Run folder that holds the tables. Set in `pipeline.run._play`.
    store : FolderStore
        Run store to write in. Set in `pipeline.record.record`.
    model : Model
        Model of the run. From `Prepared.model`.
    """
    tables = {
        name: pd.read_parquet(file)
        for name in ("budgets", "timeseries")
        if (file := folder.path / "tables" / f"{name}.parquet").is_file()
    }
    for rows in catchment_rows(tables, saved_stamps(store), model):
        store.write_table("timeseries", rows)


def catchment_rows(tables: dict, stamps: np.ndarray, model: Model) -> list[pd.DataFrame]:
    """The rows of the series of the whole catchment, from the tables the solver gave.

    Parameters
    ----------
    tables : dict
        Tables `budgets` and `timeseries` that the solver gave, by name. From `MemoryStore.tables`
        or set in `pipeline.record.write_catchment_series`.
    stamps : np.ndarray
        End of each saved step, in s since 1970. From `MemoryStore.time` or
        `pipeline.record.saved_stamps`.
    model : Model
        Model of the run. From `Prepared.model`.

    Returns
    -------
    list[pd.DataFrame]
        Rows of each catchment series, empty without budgets or when the solver gave them.
    """
    series = tables.get("timeseries")
    if "budgets" not in tables or (
        # the lumped reservoir gives its own discharge, it has no cell to sum
        series is not None and (series["station_id"] == CATCHMENT_STATION).any()
    ):
        return []
    runoff = model.runoff
    if runoff is not None and stamps.size != runoff.size:
        # several saved steps in a period: each one carries the runoff of its period
        runoff = runoff[np.searchsorted(ends_epoch_s(model.time), stamps, side="left")]
    found = catchment_series(tables["budgets"], series, runoff, catchment_exits(model))
    return [
        series_rows(CATCHMENT_STATION, variable, stamps, values)
        for variable, values in found.items()
    ]


def _layer_of(name: str, point: PointOptions, model: Model, face: int, first: int) -> int:
    """The layer of a point: its number, the one at its depth, else the first active one.

    Parameters
    ----------
    name : str
        Name of the point in `[run.points]`. Set in `pipeline.record.write_points`.
    point : PointOptions
        Layer or depth of the point, from `[run.points.<name>]`.
    model : Model
        Model of the run. From `Sim.model`.
    face : int
        Flat cell index of the point. Set in `pipeline.record.write_points`.
    first : int
        Layer taken when the point gives neither layer nor depth. Set in
        `pipeline.record.write_points`.

    Returns
    -------
    int
        Layer of the point, from 0.

    Raises
    ------
    ConfigError
        When the layer does not exist or the depth is under the aquifer.
    """
    botm = np.asarray(model.column.botm).reshape(len(model.column.botm), -1)[:, face]
    if point.depth is None:
        layer = first if point.layer is None else point.layer
        if layer >= botm.size:
            raise ConfigError(
                f"[run.points.{name}] is in layer {layer}, the last one is {botm.size - 1}",
                code="E101",
            )
        return layer
    altitude = np.asarray(model.column.top).ravel()[face] - point.depth
    under = np.flatnonzero(botm <= altitude)
    if not under.size:
        raise ConfigError(
            f"[run.points.{name}] is {point.depth:g} m deep, under the bottom of the aquifer",
            code="E101",
        )
    return int(under[0])


def write_points(store: FolderStore, prepared: Prepared, sim: Sim) -> None:
    """The head at each point of `[run.points]`, unrounded, and the cell it was read in.

    Parameters
    ----------
    store : FolderStore
        Run store to write in. Set in `pipeline.record.record`.
    prepared : Prepared
        Project of the run. Set in `pipeline.run._fill`.
    sim : Sim
        Solved simulation of the flow. Set in `pipeline.run._solve_and_record`.

    Raises
    ------
    ConfigError
        When a point is outside the mesh.
    """
    points = prepared.project.run.points
    if not points:
        return
    module, grid = module_of(sim.solver), sim.model.grid
    requests, rows = [], []
    for name, point in points.items():
        found = module.locate(sim, *point.at)
        if found is None:
            raise ConfigError(f"[run.points.{name}] is outside the mesh", code="E101")
        flat = found[1] * (grid.shape[1] if grid.shape else 1) + found[2]
        layer = _layer_of(name, point, sim.model, flat, found[0])
        requests.append(Request(name, "head", "cell", cell=(layer, *found[1:])))
        rows.append((name, "point", name, *point.at, layer, flat))
    columns = ["station_id", "kind", "name", "x", "y", "layer", "face"]
    store.write_table("stations", pd.DataFrame(rows, columns=columns))
    stamps = saved_stamps(store)
    for name, heads in module.observe(sim, requests).items():
        store.write_table("timeseries", series_rows(name, "groundwater_level", stamps, heads))


# %% the files of the solver
def keep_solver(
    folder: RunFolder, work: Path | None, *, keep: bool, label: str = ""
) -> Path | None:
    """Move or delete the work folder of a solver.

    It moves to `solver/<name>` of the run.

    The `label` of a transport is added to the name, because two solutes share it.

    Parameters
    ----------
    folder : RunFolder
        Run folder. Set in `pipeline.run._play`.
    work : Path | None
        Work folder of the solver, None for none. Set in `pipeline.run._fill` or
        `pipeline.run._solve_and_record`.
    keep : bool
        True to keep the folder, False to delete it.
    label : str, optional
        Label of a transport, added to the folder name. Set in `pipeline.run._fill` or
        `pipeline.run._solve_and_record`.

    Returns
    -------
    Path | None
        New folder, None when nothing is kept.
    """
    if work is None or not Path(work).exists():
        return None
    target = None
    if keep:
        target = folder.path / "solver" / "_".join(filter(None, (Path(work).name, label)))
        target.parent.mkdir(exist_ok=True)
        shutil.move(work, target)
    shutil.rmtree(Path(work).parent, ignore_errors=True)
    return target


LAST_LINES = 8
"""Lines of the output of a solver that the log of a failed run keeps."""


def last_lines(folder: Path | None) -> str:
    """The end of what a solver printed, else of its newest listing: it says why it stopped.

    Parameters
    ----------
    folder : Path | None
        Folder of the solver files, None for none. From `pipeline.record.keep_solver`.

    Returns
    -------
    str
        Last lines of its newest output, "" when there is none.
    """
    if folder is None:
        return ""
    listings = sorted(folder.glob("*.l*st"), key=lambda path: path.stat().st_mtime)
    said = [*folder.glob("*.stdout")] or listings
    if not said:
        return ""
    newest = said[-1]
    lines = [one for one in newest.read_text(errors="replace").splitlines() if one.strip()]
    return "\n".join([f"the last lines of {newest.name}", *lines[-LAST_LINES:]])


def write_profile(folder: RunFolder, clock: Clock) -> None:
    """profile.parquet: the time each step took.

    Parameters
    ----------
    folder : RunFolder
        Run folder. Set in `pipeline.run._play`.
    clock : Clock
        Clock that timed the steps, from `Call.clock`.
    """
    profile_table(clock).to_parquet(folder.path / "profile.parquet")
