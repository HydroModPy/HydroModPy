"""What a MODFLOW 6 run returns: heads, period means of the flows, lakes, reaches, balance.

MODFLOW 6 computes the flows of every time step k. A run keeps one value per stress period p,
the mean weighted by the length of the steps,

    Q_p = sum(dt_k Q_k) / sum(dt_k),    k in p

so Q_p times the length of the period is the exact volume. A state (head, lake stage, lake
volume, depth of a reach) keeps its value at the end of the period. With
`output_level = "step"` every time step is kept instead.

`average_periods` reads the steps as MODFLOW 6 computes them. It holds the sums of one period
only, and appends each finished mean to one file per flow, in the folder `period_means` of
the simulation. `write` then hands these files to the store by blocks of periods, and
`observe` reads the few values a script or a calibration asks for.

A flow is positive when water enters the aquifer (into the lake or the reach for their own
exchange with the aquifer). Units: m, m3, m3/s, s; specific discharge in m/s.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from hydromodpy.budget import outflow_per_cell, percent_error, water_table_altitude
from hydromodpy.errors import SolverError
from hydromodpy.events import warn
from hydromodpy.fields import FIELDS
from hydromodpy.grid import cell_polygons
from hydromodpy.grid import locate as cell_at
from hydromodpy.model import Model
from hydromodpy.model.boundaries import FixedHead
from hydromodpy.model.column import top_active_layer as top_active_layers
from hydromodpy.model.properties import k33_of
from hydromodpy.solvers import Request, Sim
from hydromodpy.solvers.modflow_files import listing_discrepancies, saved_heads
from hydromodpy.store import mask_sentinels

MEANS_FOLDER = "period_means"
BLOCK_BYTES = 1 << 26
"""Memory a flow takes while it goes to the store, 64 MiB."""

SPECIFIC_DISCHARGE_FIELDS = (
    "specific_discharge_x",
    "specific_discharge_y",
    "specific_discharge_z",
)

NO_OBSERVATION = 1.0e29
"""MODFLOW 6 writes 3e30 for an observation it cannot compute, such as a dry connection."""

SAME_TIME = 1.0e-9
"""Relative difference under which two end times are the same step."""

FLOW_UNIT = "m3 s-1"
UNITS = {"stage": "m", "reach_depth": "m", "lake_volume": "m3", "lake_area": "m2"}
"""The observed states and their unit. Every other observation is a flow."""

LAKE_CONNECTION_FLOW = "lake_connection_flow"
"""The mean flow of each lake connection: `lake_series` reads it, the run does not keep it."""

RAW_STATES = frozenset({"stage", "depth", "volume", "surface_area"})
"""MODFLOW 6 OBS6 quantity tags that are instantaneous states (sampled at interval end)."""

LAK_SERIES_NAMES = {
    "volume": "lake_volume",
    "surface_area": "lake_area",
    "ext_outflow": "external_outflow",
    "outlet": "outlet_outflow",
    "to_mvr": "to_mover",
    "from_mvr": "from_mover",
}
SFR_SERIES_NAMES = {
    "depth": "reach_depth",
    "downstream_flow": "discharge",
    "ext_inflow": "external_inflow",
    "ext_outflow": "external_outflow",
    "gw_exchange": "aquifer_to_stream",
    "to_mvr": "to_mover",
    "from_mvr": "from_mover",
}
REACH_COLUMNS = {
    "cell2d": "face",
    "rtp": "bed_top",
    "rbth": "bed_thickness",
    "rlen": "length",
    "rwid": "width",
    "rgrd": "slope",
    "rhk": "bed_conductivity",
    "ustrf": "upstream_fraction",
}

LEAVES_THE_LAKE = {"ext_outflow", "outlet", "to_mvr"}
LEAVES_THE_REACH = {"downstream_flow", "ext_outflow", "to_mvr", "gw_exchange"}
"""Observations that MODFLOW 6 signs the other way round from the series we keep."""


# --- the steps and the mean of each period --------------------------------------------------


@dataclass(frozen=True)
class Step:
    """What MODFLOW 6 computed over one time step.

    Parameters
    ----------
    kstp : int
        Time step in the period, from 0.
    kper : int
        Stress period, from 0.
    dt : float
        Length of the step, in s.
    time : float
        End of the step, in s since the start of the run.
    head : np.ndarray | None
        Head of each cell, (nlay, n), in m, NaN where inactive, None when not read.
    terms : dict[str, np.ndarray]
        Flow of each budget term, (nlay, n), in m3/s, by term name.
    others : dict[str, np.ndarray]
        Other flows by name: face_flow (m,) in m3/s, saturation and discharge (nlay, n).
    """

    kstp: int  # step in the period, from 0
    kper: int  # stress period, from 0
    dt: float  # s
    time: float  # s since the start of the run, end of the step
    head: np.ndarray | None  # (nlay, n) m, NaN where inactive, None when not read
    terms: dict[str, np.ndarray]  # budget term -> (nlay, n) m3/s
    others: dict[str, np.ndarray]  # face_flow (m,) m3/s, saturation and discharge (nlay, n)


@dataclass(frozen=True)
class PeriodMeans:
    """The flows `average_periods` kept. `mean_of` opens one of them.

    Parameters
    ----------
    shapes : dict[str, tuple[int, ...]]
        Shape of one period of each flow, by field name.
    seconds : np.ndarray
        Length of each kept period or step, (T,), in s.
    kper : np.ndarray
        Stress period of each, (T,), from 0.
    step_ends : np.ndarray
        End of every time step, (steps,), in s.
    connections : np.ndarray
        The two cells of each face flow, (m, 2), the smaller index first.
    balance : list[tuple]
        Rows (t, zone, term, inflow, outflow), flows in m3/s.
    """

    shapes: dict[str, tuple[int, ...]]  # field -> shape of one period
    seconds: np.ndarray  # (T,) length of each kept period or step, s
    kper: np.ndarray  # (T,) stress period of each, from 0
    step_ends: np.ndarray  # (steps,) end of every time step, s
    connections: np.ndarray  # (m, 2) the two cells of each face flow, smaller index first
    balance: list[tuple]  # (t, zone, term, inflow, outflow) m3/s


def average_periods(
    steps: Iterable[Step],
    folder: Path,
    grb: Path,
    catchment: np.ndarray | None = None,
    every_step: bool = False,
) -> PeriodMeans:
    """Average the flows of the steps over each stress period and write them in `folder`.

    `grb` is the grid file MODFLOW 6 writes when it starts, for the order of its
    connections. The balance adds the inflows and the outflows of the cells separately, over
    the domain and over the `catchment` cells, before the mean: a cell that stores then
    releases water in one period counts on both sides.

    Parameters
    ----------
    steps : Iterable[Step]
        Time steps of the run, in order. Set in `solvers.modflow6.flow.run`.
    folder : Path
        Folder of the simulation, where the folder `period_means` is made. From `Sim.folder`.
    grb : Path
        Binary grid file that MODFLOW 6 writes, for the order of its connections. Set in
        `solvers.modflow6.flow.run`.
    catchment : np.ndarray | None, optional
        Cells of the catchment in a layer, None for no catchment zone in the balance. From
        `model.descent.catchment_cells`.
    every_step : bool, optional
        True keeps each time step instead of each stress period. From `Sim.options`.

    Returns
    -------
    PeriodMeans
        Shapes, lengths, faces and balance of the kept means.
    """
    out = folder / MEANS_FOLDER
    out.mkdir(exist_ok=True)
    zones = {"domain": slice(None)} | ({} if catchment is None else {"catchment": catchment})
    shapes: dict[str, tuple[int, ...]] = {}
    files: dict[str, object] = {}
    seconds: list[float] = []
    kper: list[int] = []
    step_ends: list[float] = []
    balance: list[tuple] = []
    connections, slots = np.zeros((0, 2), dtype=np.int64), None
    try:
        same_period = (lambda s: (s.kper, s.kstp)) if every_step else (lambda s: s.kper)
        for t, (_, period) in enumerate(itertools.groupby(steps, same_period)):
            duration = 0.0
            volume: dict[str, np.ndarray] = {}
            in_out: dict[tuple[str, str], np.ndarray] = {}
            for step in period:
                duration += step.dt
                step_ends.append(step.time)
                flows = step.terms | step.others
                if "connection_flow" in flows:
                    if slots is None:
                        connections, slots = connection_pairs(*grid_connections(grb))
                    flows["connection_flow"] = flows["connection_flow"][slots]
                for name, flow in flows.items():
                    volume[name] = volume.get(name, 0.0) + step.dt * flow
                for zone, cells in zones.items():
                    for term, flow in step.terms.items():
                        q = flow[:, cells]
                        both = np.array([q[q > 0.0].sum(), -q[q < 0.0].sum()])
                        in_out[zone, term] = in_out.get((zone, term), 0.0) + step.dt * both
            for name, total in volume.items():
                if name not in files:
                    files[name] = (out / f"{name}.f64").open("wb")
                    shapes[name] = total.shape
                (total / duration).tofile(files[name])
            balance += [
                (t, zone, term, *(in_out[zone, term] / duration))
                for zone, term in sorted(in_out, key=_balance_order)
            ]
            seconds.append(duration)
            kper.append(step.kper)
    finally:
        for file in files.values():
            file.close()
    return PeriodMeans(
        shapes, np.array(seconds), np.array(kper), np.array(step_ends), connections, balance
    )


def _balance_order(row: tuple[str, str]) -> tuple[bool, bool, str]:
    """The domain before the catchment, the storage before the other terms, then by name.

    Parameters
    ----------
    row : tuple[str, str]
        Zone and budget term.

    Returns
    -------
    not_domain : bool
        False for the domain, to sort it before the catchment.
    not_storage : bool
        False for a storage term, to sort it before the others.
    term : str
        Name of the term.
    """
    zone, term = row
    return zone != "domain", not term.startswith("budget_storage"), term


def mean_of(sim: Sim, name: str) -> np.ndarray:
    """The period means (T, ...) of one flow, read from the disk when it is used.

    Parameters
    ----------
    sim : Sim
        Solved run.
    name : str
        Name of a flow held in the means.

    Returns
    -------
    np.ndarray
        Means of the flow, (T, ...), mapped from the disk, zeros when its shape is empty.

    Raises
    ------
    SolverError
        When the run does not hold the flow.
    """
    means = sim.native["means"]
    if name not in means.shapes:
        raise SolverError(
            f"this run has no {name}; it holds {sorted(means.shapes)}, "
            "enable the process or keep the field",
            code="E406",
        )
    shape = (means.seconds.size, *means.shapes[name])
    if 0 in shape:
        return np.zeros(shape)  # a grid of one cell has no face, and an empty file cannot be mapped
    path = Path(sim.folder) / MEANS_FOLDER / f"{name}.f64"
    return np.memmap(path, dtype=np.float64, mode="r", shape=shape)


def read_heads(sim: Sim) -> None:
    """Put the saved heads, their times and their stamps in `sim.native`.

    Parameters
    ----------
    sim : Sim
        Solved run.
    """
    native = sim.native
    heads = saved_heads(sim.folder / f"{native['name']}.hds", *sim.model.column.botm.shape)
    native["heads"], native["times"], native["stamps"] = heads


def grid_connections(grb: Path) -> tuple[np.ndarray, np.ndarray]:
    """The connections of the grid in MODFLOW 6 order: row pointer `ia`, cell `ja`, from 0.

    Parameters
    ----------
    grb : Path
        Binary grid file that MODFLOW 6 writes. Set in `solvers.modflow6.flow.run`.

    Returns
    -------
    ia : np.ndarray
        Row pointer of the connections, from 0.
    ja : np.ndarray
        Cell of each connection, from 0.
    """
    from flopy.mf6.utils import MfGrdFile

    grid = MfGrdFile(str(grb), verbose=False)
    return np.asarray(grid.ia, dtype=np.int64), np.asarray(grid.ja, dtype=np.int64)


def connection_pairs(ia: np.ndarray, ja: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """The cells (a, b) of each face with a < b, and the slot of its flow in FLOW-JA-FACE.

    MODFLOW 6 stores each face twice, once per cell, positive into the cell of the row. The
    slot kept is the one of row b, so the flow is positive from a to b.

    Parameters
    ----------
    ia : np.ndarray
        Row pointer of the connections, from `solvers.modflow6.results.grid_connections`.
    ja : np.ndarray
        Cell of each connection, from `solvers.modflow6.results.grid_connections`.

    Returns
    -------
    pairs : np.ndarray
        Cells (a, b) of each face with a < b, (m, 2).
    slots : np.ndarray
        Position of the flow of each face in FLOW-JA-FACE, positive from a to b.
    """
    row = np.repeat(np.arange(ia.size - 1), np.diff(ia))
    slots = np.flatnonzero(ja < row)
    slots = slots[np.lexsort((row[slots], ja[slots]))]
    return np.column_stack([ja[slots], row[slots]]), slots


# --- the store ------------------------------------------------------------------------------


def write(sim: Sim, store, keep: frozenset[str] | None = None) -> None:
    """Hand every result of a run to the store, or only the fields named in `keep`.

    Parameters
    ----------
    sim : Sim
        Solved run.
    store : Store
        Store of the run that receives the results.
    keep : frozenset[str] | None, optional
        Names of the fields to keep, None for all.

    Raises
    ------
    SolverError
        When the Sim did not run.
    """
    import pandas as pd

    def kept(name: str) -> bool:
        """Tell whether a field is stored.

        Parameters
        ----------
        name : str
            Name of a field.

        Returns
        -------
        bool
            True when `keep` is None or holds the name.
        """
        return keep is None or name in keep

    model, native = sim.model, sim.native
    if "heads" not in native:
        raise SolverError(f"{native['name']} did not run yet, call run first", code="E406")
    means = native["means"]
    start = int(model.time.start.astype("datetime64[s]").astype(np.int64))
    ends = start + np.rint(native["times"]).astype(np.int64)
    starts = np.concatenate([[start], ends[:-1]]) if ends.size else np.zeros(0, dtype=np.int64)
    bounds = np.column_stack([starts, ends]) if ends.size else np.zeros((0, 2), dtype=np.int64)
    steady = np.asarray(model.time.steady, dtype=np.int8)[means.kper]
    store.write_time(ends, bounds, steady, dated=model.time.dated)

    if kept("head"):
        store.write_field("head", native["heads"])
    if kept("water_table_altitude"):
        wt = water_table_altitude(mask_sentinels(native["heads"]), model.column.botm)
        store.write_field("water_table_altitude", wt)
    wrote_connection = False
    for name, shape in means.shapes.items():
        if kept(name) and name != LAKE_CONNECTION_FLOW:
            flow = mean_of(sim, name)
            block = max(1, BLOCK_BYTES // (8 * int(np.prod(shape)) or 1))
            for first in range(0, flow.shape[0], block):
                store.write_field(name, flow[first : first + block], start=first)
            if name == "connection_flow":
                wrote_connection = True
    stream = _stream_head_cells(model)
    if stream.size and "budget_constant_head" in means.shapes and kept("constant_head_stream"):
        into_stream = np.zeros((means.seconds.size, *means.shapes["budget_constant_head"]))
        into_stream[..., stream] = mean_of(sim, "budget_constant_head")[..., stream]
        store.write_field("constant_head_stream", into_stream)
    if wrote_connection:
        store.write_field("connection_cells", means.connections.astype(np.int32))
    for name, values in _model_fields(sim).items():
        if kept(name):
            store.write_field(name, values)
    if hasattr(store, "write_budget_policy"):
        kept_terms = sorted(n for n in means.shapes if kept(n) and n.startswith("budget_"))
        store.write_budget_policy("all" if keep is None else "subset", kept_terms)

    if means.balance:
        columns = ["timestep", "zone_id", "term", "flux_in", "flux_out"]
        frame = pd.DataFrame(means.balance, columns=columns)
        store.write_table("budgets", frame.assign(unit=FLOW_UNIT))
    listing = Path(sim.folder) / f"{native['sim_name']}.lst"
    store.write_table("mass_balance", listing_balance(listing, means.step_ends, native["times"]))
    checks = _run_metrics(sim, listing)
    if checks:
        store.write_table(
            "checks",
            pd.DataFrame(list(checks.items()), columns=["name", "value"]).assign(
                solver="modflow6", unit="%"
            ),
        )

    dates = ends.astype("datetime64[s]").astype("datetime64[ms]") if model.time.dated else None
    lakes, reaches = lake_series(sim), reach_series(sim)
    for series in (lakes, reaches):
        if series:
            store.write_table("timeseries", _series_table(series, dates))
    for lake in model.lakes:
        station = f"lake:{lake.id}"
        store.write_table(
            "budgets", _exchange(station, "aquifer_to_lake", lakes[station, "aquifer_to_lake"])
        )
    for river in model.rivers:
        total = sum(q for (_, variable), q in reaches.items() if variable == "aquifer_to_stream")
        store.write_table(
            "budgets",
            _exchange(
                f"sfr:{river.name}", "aquifer_to_stream", total + np.zeros(means.seconds.size)
            ),
        )
        store.write_table("stream_reaches", _reach_table(sim))

    at = {"at": str(model.time.ends[-1].astype("datetime64[s]")) if model.time.dated else None}
    store.write_state("head", native["heads"][-1], at, ("layer", "face"))
    for kind, stages in (("lake", final_lake_stages(sim)), ("reach", final_reach_stages(sim))):
        if stages:
            store.write_state(kind, np.array(list(stages), dtype=str), dimension_names=(kind,))
            levels = np.array(list(stages.values()), dtype=np.float64)
            store.write_state(f"{kind}_stage", levels, {"units": "m"}, (kind,))


def _stream_head_cells(model: Model) -> np.ndarray:
    """The cells where a stream is a fixed head.

    Parameters
    ----------
    model : Model
        Model of the run. From `Sim.model`.

    Returns
    -------
    np.ndarray
        Cell numbers, sorted.
    """
    cells = [b.cells for b in model.boundaries if isinstance(b, FixedHead) and b.name == "stream"]
    return np.unique(np.concatenate(cells)) if cells else np.zeros(0, dtype=np.int64)


def tensor_angles(model: Model) -> dict[str, np.ndarray]:
    """The angles of the conductivity tensor that MODFLOW 6 takes, degrees.

    It wants the three of them as soon as the tensor is tilted; a missing one is zero.

    Parameters
    ----------
    model : Model
        Model of the run.

    Returns
    -------
    dict[str, np.ndarray]
        Angles in degrees by name, the three of them when the tensor is tilted.
    """
    angles = {name: np.asarray(a, dtype=float) for name, a in (model.angles or {}).items()}
    if "angle2" in angles or "angle3" in angles:
        level = np.zeros(np.shape(model.K))
        angles = {name: angles.get(name, level) for name in ("angle1", "angle2", "angle3")}
    return angles


def _model_fields(sim: Sim) -> dict[str, np.ndarray]:
    """The mesh and the hydraulic properties the run used, per layer and cell, in SI.

    Parameters
    ----------
    sim : Sim
        Solved run.

    Returns
    -------
    dict[str, np.ndarray]
        Arrays by field name, per layer and cell, in SI.
    """
    model = sim.model
    top = np.asarray(model.column.top, dtype=np.float64).reshape(-1)
    botm = np.atleast_2d(np.asarray(model.column.botm, dtype=np.float64))
    fields = {
        "cell_activity": np.asarray(model.column.idomain, dtype=np.int8),
        "layer_top": np.vstack([top.reshape(1, -1), botm[:-1]]),
        "layer_bottom": botm,
        "hydraulic_conductivity": model.K,
        "hydraulic_conductivity_k33": k33_of(model.K, model.K33, model.K_over_Kv),
        "specific_yield": model.Sy,
        "specific_storage": model.Ss,
    }
    if model.K22 is not None:
        fields["hydraulic_conductivity_k22"] = model.K22
    for name, angle in tensor_angles(model).items():
        fields[f"conductivity_tensor_{name}"] = angle
    return fields


def _run_metrics(sim: Sim, listing: Path) -> dict[str, float]:
    """The water budget discrepancy of the listing and the share of the pumping obtained, %.

    Parameters
    ----------
    sim : Sim
        Solved run.
    listing : Path
        Listing file of the simulation. Set in `solvers.modflow6.results.write`.

    Returns
    -------
    dict[str, float]
        Water budget discrepancies and share of the pumping obtained, in %, by check name.
    """
    metrics = {}
    if found := listing_discrepancies(listing):
        metrics["water_budget_percent_discrepancy"] = found[-1]
        metrics["water_budget_worst_percent_discrepancy"] = max(found, key=abs)
    warn_of_dry_wells(sim)
    pumped = wells_pumped_percent(sim)
    if pumped is not None:
        metrics["wells_pumped_percent"] = pumped
    return metrics


def pumping_of_wells(sim: Sim) -> dict[str, tuple[float, float]]:
    """The volume each well asked for and the one it got, m3, by name.

    MODFLOW 6 reduces a pumping rate when the cell gets dry. Its budget is per cell, so the wells of
    one cell are one row, under their names.

    Parameters
    ----------
    sim : Sim
        Solved run.

    Returns
    -------
    dict[str, tuple[float, float]]
        Volume asked and volume got, positive, without the wells that ask for nothing. Empty when the
        run did not keep the flow of the wells.
    """
    wells, means = sim.model.wells, sim.native["means"]
    if not wells or "budget_well" not in means.shapes:
        return {}
    in_cell: dict[tuple[int, int], list] = {}
    for well in wells:
        in_cell.setdefault((int(well.layer), int(well.cell)), []).append(well)
    flow = mean_of(sim, "budget_well")
    found = {}
    for (layer, cell), here in in_cell.items():
        asked = abs(sum(float(well.rate[means.kper] @ means.seconds) for well in here))
        if asked > 0.0:
            got = abs(float(flow[:, layer, cell] @ means.seconds))
            found[" + ".join(well.name for well in here)] = (asked, got)
    return found


def wells_pumped_percent(sim: Sim) -> float | None:
    """Volume the wells exchanged over the volume they asked for, %.

    Parameters
    ----------
    sim : Sim
        Solved run.

    Returns
    -------
    float | None
        Volume exchanged over volume asked, in %, None without a well or without a pumping.
    """
    volumes = pumping_of_wells(sim).values()
    if not volumes:
        return None
    return 100.0 * sum(got for _, got in volumes) / sum(asked for asked, _ in volumes)


def warn_of_dry_wells(sim: Sim) -> None:
    """Warn of the wells that got less water than they asked for.

    The share itself is in the metric `wells_pumped_percent`: a calibration would say one more
    sentence per trial with it.

    Parameters
    ----------
    sim : Sim
        Solved run.
    """
    least = sim.options.pumped_share
    short = [name for name, (asked, got) in pumping_of_wells(sim).items() if got < least * asked]
    if short:
        warn(
            f"[model.wells] {', '.join(short)} got less than {100 * least:g} % of the water asked for, "
            "because the cell gets dry. Lower the rate, or put the well in a deeper layer"
        )


# --- the listing ----------------------------------------------------------------------------


def listing_balance(listing: Path, step_ends: np.ndarray, saved_ends: np.ndarray):
    """The water balance MODFLOW 6 prints at each step, averaged per kept period, m3/s.

    The listing prints its times with six digits, so the exact ends of the steps are given.

    Parameters
    ----------
    listing : Path
        Listing file of the simulation. Set in `solvers.modflow6.results.write`.
    step_ends : np.ndarray
        End of every time step, (steps,), in s, from `solvers.modflow6.results.average_periods`.
    saved_ends : np.ndarray
        End of each kept period, (T,), in s. From `Sim.native`.

    Returns
    -------
    pandas.DataFrame
        Rows of `mass_balance`, one per kept period, in m3/s.

    Raises
    ------
    SolverError
        When the listing has another number of budgets than there are time steps.
    """
    import flopy
    import pandas as pd

    steps, _ = flopy.utils.Mf6ListBudget(str(listing)).get_budget()
    names = [n for n in steps.dtype.names if n not in ("totim", "time_step", "stress_period")]
    values = np.column_stack([steps[n] for n in names]).astype(float)
    if values.shape[0] != len(step_ends):
        raise SolverError(
            f"{listing} has {values.shape[0]} budgets for {len(step_ends)} time steps, "
            "run the simulation again",
            code="E406",
        )
    _, means = on_saved_times(step_ends, values, saved_ends)
    mean = dict(zip(names, means.T, strict=True))
    none = np.zeros(means.shape[0])
    total_in, total_out = mean["TOTAL_IN"], mean["TOTAL_OUT"]
    return pd.DataFrame(
        {
            "timestep": np.arange(means.shape[0]),
            "quantity": "water",
            "total_in": total_in,
            "total_out": total_out,
            "storage_in": mean.get("STO-SS_IN", none) + mean.get("STO-SY_IN", none),
            "storage_out": mean.get("STO-SS_OUT", none) + mean.get("STO-SY_OUT", none),
            "percent_error": [
                percent_error(i, o, d)
                for i, o, d in zip(total_in, total_out, mean["IN-OUT"], strict=True)
            ],
            "unit": FLOW_UNIT,
        }
    )


def on_saved_times(
    step_ends: np.ndarray, values: np.ndarray, saved_ends: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Values (steps, k) at the end of each kept period, and their mean over the period.

    A step belongs to the first kept time at or after its end. A kept time that no step
    reaches means that the two outputs are not of the same run, so it is refused.

    Parameters
    ----------
    step_ends : np.ndarray
        End of every time step, (steps,), in s, increasing. From `Sim.native` or set in
        `solvers.modflow6.results._observed`.
    values : np.ndarray
        Values of each step, (steps, k).
    saved_ends : np.ndarray
        End of each kept period, (T,), in s. From `Sim.native`.

    Returns
    -------
    at_end : np.ndarray
        Values of the last step of each kept period, (T, k).
    means : np.ndarray
        Mean over each kept period, weighted by the length of the steps, (T, k).

    Raises
    ------
    SolverError
        When the steps do not reach the kept times.
    """
    step_ends, saved_ends = np.asarray(step_ends, dtype=float), np.asarray(saved_ends, dtype=float)
    stops = np.searchsorted(step_ends, saved_ends * (1.0 + SAME_TIME), side="right")
    reached = step_ends[np.maximum(stops, 1) - 1] if step_ends.size else np.zeros(stops.size)
    if not np.allclose(reached, saved_ends, rtol=1e-6, atol=1e-3):
        raise SolverError(
            "the steps MODFLOW 6 wrote do not reach the times of the saved heads, "
            "run the simulation again",
            code="E406",
        )
    dt = np.diff(step_ends, prepend=0.0)
    means = [
        dt[first:stop] @ values[first:stop] / dt[first:stop].sum()
        for first, stop in zip([0, *stops[:-1]], stops, strict=True)
    ]
    return values[stops - 1], np.array(means)


# --- the observations of the lakes and the rivers --------------------------------------------


def read_obs(path: Path) -> tuple[list[str], np.ndarray]:
    """A binary observation file of MODFLOW 6: its column names, TIME first, and its rows.

    Parameters
    ----------
    path : Path
        Binary observation file of MODFLOW 6. Set in `solvers.modflow6.results._observed`.

    Returns
    -------
    header : list[str]
        Column names in upper case, TIME first.
    rows : np.ndarray
        Values, (records, columns).
    """
    from flopy.utils import Mf6Obs

    rows = Mf6Obs(str(path), isBinary=True).get_data()
    header = ["TIME", *(name.strip().upper() for name in rows.dtype.names[1:])]
    return header, np.column_stack([rows[name] for name in rows.dtype.names])


def _observed(sim: Sim, package: str) -> list[tuple[dict, np.ndarray]]:
    """The values (T,) of each observation of the `lakes` or the `streams`, with its entry.

    A state is taken at the end of the period and a flow is averaged. A flow without
    observation is zero (a dry connection), a state without observation is NaN.

    Parameters
    ----------
    sim : Sim
        Solved run.
    package : str
        "lakes" or "streams".

    Returns
    -------
    list[tuple[dict, np.ndarray]]
        Each observation entry with its values, (T,), empty when the run has no such package.
    """
    record = sim.native[package]
    if record is None:
        return []
    header, rows = read_obs(Path(sim.folder) / record["obs_file"])
    is_state = np.zeros(len(header), dtype=bool)
    column = {name: i for i, name in enumerate(header)}
    for entry in record["entries"]:
        is_state[column[entry["obsname"].upper()]] = entry["quantity"] in RAW_STATES
    rows = np.where(np.abs(rows) < NO_OBSERVATION, rows, np.where(is_state, np.nan, 0.0))
    at_end, mean = on_saved_times(rows[:, 0], rows, sim.native["times"])
    values = np.where(is_state, at_end, mean)
    return [(e, values[:, column[e["obsname"].upper()]]) for e in record["entries"]]


def _series_table(series: dict[tuple[str, str], np.ndarray], dates: np.ndarray | None):
    """The rows of `timeseries` for simulated series; a value without observation has none.

    Parameters
    ----------
    series : dict[tuple[str, str], np.ndarray]
        Values (T,) by (station, variable). Set in `solvers.modflow6.results.write`.
    dates : np.ndarray | None
        End date of each period, (T,), None for an undated run. Set in
        `solvers.modflow6.results.write`.

    Returns
    -------
    pandas.DataFrame
        Rows of `timeseries` with source "simulated", without the missing values.
    """
    import pandas as pd

    n = next(iter(series.values())).size
    stations, variables = zip(*series, strict=True)
    return pd.DataFrame(
        {
            "station_id": np.repeat(stations, n),
            "variable": np.repeat(variables, n),
            "source": "simulated",
            "component": None,
            "timestep": np.tile(np.arange(n), len(series)),
            "time": None if dates is None else np.tile(dates, len(series)),
            "value": np.concatenate(list(series.values())),
            "unit": np.repeat([UNITS.get(variable, FLOW_UNIT) for variable in variables], n),
        }
    ).dropna(subset="value")


def _exchange(zone: str, term: str, flow: np.ndarray):
    """The rows of `budgets` for the exchange of a lake or a network with the aquifer.

    Parameters
    ----------
    zone : str
        Zone of the rows, such as `lake:<id>` or `sfr:<name>`. Set in
        `solvers.modflow6.results.write`.
    term : str
        Name of the budget term.
    flow : np.ndarray
        Exchange of each period, (T,), in m3/s. Its positive part is `flux_in`, its negative part
        `flux_out`. From `solvers.modflow6.results.lake_series` or set in
        `solvers.modflow6.results.write`.

    Returns
    -------
    pandas.DataFrame
        Rows of `budgets`.
    """
    import pandas as pd

    return pd.DataFrame(
        {
            "timestep": np.arange(flow.size),
            "zone_id": zone,
            "term": term,
            "unit": FLOW_UNIT,
            "flux_in": np.maximum(flow, 0.0),
            "flux_out": np.maximum(-flow, 0.0),
        }
    )


# --- the lakes (LAK) -------------------------------------------------------------------------


def lake_series(sim: Sim) -> dict[tuple[str, str], np.ndarray]:
    """The water balance of each lake, (station, variable) -> (T,), station `lake:<id>`.

    `aquifer_to_lake` is what the aquifer gives to the lake, summed over its connections, and
    `lake_bed_vertical_exchange` the part that crosses the bed. `cutoff_wall_flow` is the flow
    under or through the wall of the dam, from the lake side outwards, total and per 0-based layer.

    Parameters
    ----------
    sim : Sim
        Solved run.

    Returns
    -------
    dict[tuple[str, str], np.ndarray]
        Values (T,) by (station, variable), empty without a lake.
    """
    record = sim.native["lakes"] or {}
    series: dict[tuple[str, str], np.ndarray] = {}

    def add(station: str, variable: str, values: np.ndarray) -> None:
        """Add values to the series of one station and variable.

        Parameters
        ----------
        station : str
            Station of the lake, `lake:<id>` or `lake:<id>:layer<n>`. Set in
            `solvers.modflow6.results.lake_series`.
        variable : str
            Name of the series.
        values : np.ndarray
            Values to add, (T,). Set in `solvers.modflow6.results.lake_series`.
        """
        series[station, variable] = series.get((station, variable), 0.0) + values

    for entry, values in _observed(sim, "lakes"):
        name = LAK_SERIES_NAMES.get(entry["quantity"], entry["quantity"])
        leaves = entry["quantity"] in LEAVES_THE_LAKE
        add(f"lake:{entry['lake_id']}", name, -values if leaves else values)
    if record:
        # Not the `lak` observations: they count too much inflow through a side connection above
        # the stage (MODFLOW 6 issue 3323). The flows of the budget are right.
        into_lake = -mean_of(sim, LAKE_CONNECTION_FLOW)
        for lake_id, vertical in record["connections"].items():
            rows, into_lake = np.split(into_lake, [len(vertical)], axis=1)
            add(f"lake:{lake_id}", "aquifer_to_lake", rows.sum(axis=1))
            add(f"lake:{lake_id}", "lake_bed_vertical_exchange", rows[:, vertical].sum(axis=1))
    if record.get("cutoff_walls") and "connection_flow" in sim.native["means"].shapes:
        flow, faces = mean_of(sim, "connection_flow"), sim.native["means"].connections
        nlay, n = sim.model.column.botm.shape
        slot_of = {(int(a), int(b)): slot for slot, (a, b) in enumerate(faces)}
        for lake_id, wall in record["cutoff_walls"].items():
            for layer in range(nlay):
                for inside, outside in wall:
                    a, b = layer * n + inside, layer * n + outside
                    slot = slot_of.get((min(a, b), max(a, b)))
                    if slot is not None:  # an inactive cell has no face
                        outwards = flow[:, slot] if a < b else -flow[:, slot]
                        add(f"lake:{lake_id}", "cutoff_wall_flow", outwards)
                        add(f"lake:{lake_id}:layer{layer}", "cutoff_wall_flow", outwards)
    return series


def final_lake_stages(sim: Sim) -> dict[str, float]:
    """The stage of each lake at the end of the run, m.

    Parameters
    ----------
    sim : Sim
        Solved run.

    Returns
    -------
    dict[str, float]
        Stage of each lake at the end of the run, in m, by lake id.
    """
    return {
        entry["lake_id"]: float(values[-1])
        for entry, values in _observed(sim, "lakes")
        if entry["quantity"] == "stage"
    }


# --- the rivers (SFR) ------------------------------------------------------------------------


def reach_series(sim: Sim) -> dict[tuple[str, str], np.ndarray]:
    """The observations of each reach, (station, variable) -> (T,), station `<network>:<n>`.

    n counts from 0. `aquifer_to_stream` is positive when the aquifer feeds the reach.

    Parameters
    ----------
    sim : Sim
        Solved run.

    Returns
    -------
    dict[tuple[str, str], np.ndarray]
        Values (T,) by (station, variable), empty without a river.
    """
    return {
        (
            f"{entry['network_id']}:{entry['reach']}",
            SFR_SERIES_NAMES.get(entry["quantity"], entry["quantity"]),
        ): (-values if entry["quantity"] in LEAVES_THE_REACH else values)
        for entry, values in _observed(sim, "streams")
    }


def _reach_table(sim: Sim):
    """The geometry of each reach as MODFLOW 6 received it; reaches and layers count from 0.

    Parameters
    ----------
    sim : Sim
        Solved run.

    Returns
    -------
    pandas.DataFrame
        Rows of `stream_reaches`.
    """
    import pandas as pd

    record = sim.native["streams"]
    network = record["network_id"]
    return pd.DataFrame(
        [
            {REACH_COLUMNS.get(k, k): v for k, v in reach.items() if k != "ifno"}
            | {
                "reach_id": f"{network}:{reach['ifno']}",
                "network_id": network,
                "reach": reach["ifno"],
                "downstream": [int(d) for d in reach["downstream"]],
            }
            for reach in record["reaches"]
        ]
    )


def final_reach_stages(sim: Sim) -> dict[str, float]:
    """The stage of each reach at the end of the run, m, the top of its bed when it is dry.

    Parameters
    ----------
    sim : Sim
        Solved run.

    Returns
    -------
    dict[str, float]
        Stage of each reach at the end of the run, in m, by id `<network>:<n>`.
    """
    beds = [float(bed) for river in sim.model.rivers for bed in river.rtp]
    ends = {
        f"{entry['network_id']}:{entry['reach']}": float(values[-1])
        for entry, values in _observed(sim, "streams")
        if entry["quantity"] == "stage"
    }
    return {
        reach: max(stage, bed) if np.isfinite(stage) else bed
        for (reach, stage), bed in zip(ends.items(), beds, strict=True)
    }


# --- the values a script asks for -----------------------------------------------------------


def observe(sim: Sim, requests: Iterable[Request]) -> dict[str, np.ndarray]:
    """The series of each request, by its id: heads in m, flows in m3/s.

    Parameters
    ----------
    sim : Sim
        Solved run.
    requests : Iterable[Request]
        Quantities asked of the run.

    Returns
    -------
    dict[str, np.ndarray]
        Series of each request, by its id.
    """
    return {request.id: _observation(sim, request) for request in requests}


def _observation(sim: Sim, request: Request) -> np.ndarray:
    """Read the series of one request from a solved run.

    Parameters
    ----------
    sim : Sim
        Solved run.
    request : Request
        Quantity asked, with its support and its times. Set in `solvers.modflow6.results.observe`.

    Returns
    -------
    np.ndarray
        Values at the asked times.

    Raises
    ------
    SolverError
        When the cell is missing or outside the mesh, the run does not hold the quantity or MODFLOW
        6 cannot observe it on this support.
    """
    times = {"all": slice(None), "last": slice(-1, None)}
    at = times[request.times] if isinstance(request.times, str) else list(request.times)
    name, support = request.name, request.support
    at_cell = support in ("cell", "station")
    if at_cell and request.cell is None:
        raise SolverError(f"{request.id}: {name} at a {support} needs its cell", code="E407")
    if name == "head" and at_cell:
        layer, cell = request.cell[0], _flat_cell(sim, request.cell)
        return mask_sentinels(sim.native["heads"][at, layer, cell])
    if name == "discharge" and support == "domain":
        drained = mean_of(sim, "budget_drain")[at]
        if "budget_drain_to_mover" in sim.native["means"].shapes:
            drained = drained + mean_of(sim, "budget_drain_to_mover")[at]
        return outflow_per_cell(drained).sum(axis=-1)
    if support in ("lake", "reach"):
        lake = support == "lake"
        series = lake_series(sim) if lake else reach_series(sim)
        station = f"lake:{request.key}" if lake else _reach_station(sim, str(request.key))
        variable = name
        if (station, variable) not in series:
            raise SolverError(
                f"no {name} for {support} {request.key!r}; "
                f"this run has {sorted({s for s, _ in series})}",
                code="E406",
            )
        return series[station, variable][at]
    if name in FIELDS and name.startswith("budget_"):
        flow = mean_of(sim, name)[at]
        if support == "domain":
            return flow.sum(axis=(1, 2))
        if at_cell:
            return flow[:, :, _flat_cell(sim, request.cell)].sum(axis=1)
    raise SolverError(f"MODFLOW 6 cannot observe {name!r} on a {support!r}", code="E407")


def _reach_station(sim: Sim, key: str) -> str:
    """The station of a reach given as `<network>:<n>` or `<n>`.

    Parameters
    ----------
    sim : Sim
        Solved run.
    key : str
        Reach given as `<network>:<n>` or `<n>`. Set in `solvers.modflow6.results.observe`.

    Returns
    -------
    str
        Station `<network>:<n>`.
    """
    return key if ":" in key or not sim.model.rivers else f"{sim.model.rivers[0].name}:{key}"


def _flat_cell(sim: Sim, cell: tuple[int, int, int]) -> int:
    """The index in its layer of a cell (layer, row, col); row is 0 on a mesh without rows.

    Parameters
    ----------
    sim : Sim
        Solved run.
    cell : tuple[int, int, int]
        Cell (layer, row, col), row 0 on a mesh without rows. Set in
        `solvers.modflow6.results.observe`.

    Returns
    -------
    int
        Index of the cell in its layer.

    Raises
    ------
    SolverError
        When the cell is outside the mesh.
    """
    _, row, col = cell
    nrow, ncol = sim.model.grid.shape or (1, sim.model.grid.n_cells)
    if not (0 <= row < nrow and 0 <= col < ncol):
        raise SolverError(
            f"cell (row {row}, column {col}) is outside the {nrow} x {ncol} mesh", code="E407"
        )
    return row * ncol + col


def locate(sim: Sim, x: float, y: float) -> tuple[int, int, int] | None:
    """The cell (layer, row, col) that holds a point, in its top active layer.

    On a mesh without rows the row is 0 and the column is the cell.

    A point outside the mesh takes the nearest cell within one cell width, because a station
    on the edge of the catchment often falls just out. None farther.

    Parameters
    ----------
    sim : Sim
        Solved run.
    x : float
        Coordinate of the point in the CRS of the mesh.
    y : float
        Coordinate of the point in the CRS of the mesh.

    Returns
    -------
    tuple[int, int, int] | None
        Cell (layer, row, col), None when the point is farther than one cell width from the mesh.
    """
    import shapely
    from scipy.spatial import cKDTree

    grid = sim.model.grid
    point = np.array([[float(x), float(y)]])
    cell = int(cell_at(grid, point)[0])
    if cell < 0:
        cell = int(cKDTree(grid.centres).query(point)[1][0])
        polygon = cell_polygons(grid.vertices, grid.cells)[cell]
        if shapely.distance(polygon, shapely.points(*point[0])) > np.sqrt(grid.area[cell]):
            return None
    layer = max(int(top_active_layers(sim.model.column.idomain)[cell]), 0)
    return (layer, *divmod(cell, grid.shape[1] if grid.shape else grid.n_cells))


def top_active_layer(sim: Sim, row: int, col: int) -> int | None:
    """The top active layer of the column (row, col), None outside the mesh.

    Parameters
    ----------
    sim : Sim
        Solved run.
    row : int
        Row of the column, 0 on a mesh without rows.
    col : int
        Column, or cell number on a mesh without rows.

    Returns
    -------
    int | None
        Top active layer, 0 for an inactive column, None outside the mesh.
    """
    nrow, ncol = sim.model.grid.shape or (1, sim.model.grid.n_cells)
    if not (0 <= row < nrow and 0 <= col < ncol):
        return None
    return max(int(top_active_layers(sim.model.column.idomain)[row * ncol + col]), 0)
