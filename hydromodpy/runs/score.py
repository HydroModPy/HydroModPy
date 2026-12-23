"""The score of a run against what was measured, at a gauge, in a well, on a lake.

    run.score("discharge", metric="nse_log", period=("2016-01-01", "2020-12-31"))
    run.score("head", station="W1", metric="rmse")
    run.score("discharge", metric=lambda sim, obs: abs(sim.sum() / obs.sum() - 1))

No score is computed unless it is asked. The simulated series is read at a `Place`, the observations
are put on the steps of the run (`time.observed_on_periods`), and the pairs that hold both go to a
metric of `scoring.py` or to a function of the pairs.

A calibration scores its trials with the same functions. A trial has no folder, so what a score
reads is an `Outputs`, which a run folder gives (`outputs_of_run`) as well as a solve still in
memory (`outputs_of_store`). The score of a trial is then the one of the run it becomes.

The discharge at a gauge inside the catchment is the water the aquifer releases in the cells that
drain to it, plus its share of the runoff of the land. Units: heads and stages in m, flows in m3/s.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

import numpy as np

from hydromodpy.budget import RELEASE_TERMS, SURFACE_TERMS, release_per_cell
from hydromodpy.errors import NotFoundError, ResultsError
from hydromodpy.events import warn
from hydromodpy.fields import FIELDS, SERIES
from hydromodpy.grid import Grid, locate
from hydromodpy.model import Model
from hydromodpy.model.descent import catchment_cells
from hydromodpy.scoring import METRICS, MetricNumbers, compute
from hydromodpy.terrain.descent import descent_graph
from hydromodpy.terrain.routing import accumulate_on_downhill_graph
from hydromodpy.time import observed_on_periods
from hydromodpy.units import to_si

if TYPE_CHECKING:
    import pandas as pd

    from hydromodpy.runs.run import Run
    from hydromodpy.store import MemoryStore

DAY_S = 86400.0

STATES = {
    "head": "groundwater_level",
    "stage": "lake_level",
    "lake_volume": None,
    "lake_area": None,
}
"""The variables read at an instant, the end of a step, and the kind of record that observes them.
Every other variable is a flow, a mean over the step."""

CATCHMENT = "catchment"
"""The station of the discharge of the whole catchment."""


@dataclass(frozen=True)
class Outputs:
    """What a score reads of a run, from its folder or from a solve that was not recorded.

    Parameters
    ----------
    name : str
        Name of the run or of the trial, quoted in errors.
    starts : np.ndarray | None
        Start of each saved step, datetime64[s] (time,), None for a run without dates.
    ends : np.ndarray | None
        End of each saved step, datetime64[s] (time,), None for a run without dates.
    field : Callable[[str], np.ndarray]
        Function that gives a field of `FIELDS`, time first.
    table : Callable[[str], pd.DataFrame]
        Function that gives a table by name.
    """

    name: str
    starts: np.ndarray | None  # datetime64[s] (time,), None for a run without dates
    ends: np.ndarray | None
    field: Callable[[str], np.ndarray]  # a field of FIELDS, time first
    table: Callable[[str], pd.DataFrame]

    def series(self, station: str, variable: str) -> np.ndarray:
        """A series the solver gives at a station: the catchment, a lake, a reach.

        Parameters
        ----------
        station : str
            Station of the table `timeseries`: the catchment, a lake or a reach.
        variable : str
            Variable of the series.

        Returns
        -------
        np.ndarray
            Values ordered by timestep.

        Raises
        ------
        NotFoundError
            When the station has no such variable.
        """
        frame = self.table("timeseries")
        rows = frame[(frame["station_id"] == station) & (frame["variable"] == variable)]
        if rows.empty:
            known = frame.loc[frame["variable"] == variable, "station_id"].unique()
            raise NotFoundError(
                f"{self.name} has no {variable} at {station}, it has it at "
                f"{', '.join(map(str, known)) or 'no station'}",
                code="E002",
            )
        return rows.sort_values("timestep")["value"].to_numpy(dtype=float)


def outputs_of_run(run: Run) -> Outputs:
    """What a score reads of a run folder.

    Parameters
    ----------
    run : Run
        Run folder to read.

    Returns
    -------
    Outputs
        What a score reads of the run.
    """
    data = run.dataset()
    bounds = np.asarray(data["time_bounds"].values) if "time_bounds" in data else None
    dated = bounds is not None and bool(data.attrs.get("dated", True))
    starts, ends = bounds.astype("datetime64[s]").T if dated else (None, None)
    return Outputs(run.name, starts, ends, lambda name: run.field(name).values, run.table)


def outputs_of_store(store: MemoryStore, name: str = "the trial") -> Outputs:
    """What a score reads of a solve handed to a `MemoryStore`.

    Parameters
    ----------
    store : MemoryStore
        Store that received a solve. Set in `pipeline.trial.play_trial`.
    name : str, optional
        Name quoted in errors.

    Returns
    -------
    Outputs
        What a score reads of the solve.
    """

    def field(wanted: str) -> np.ndarray:
        """Give one field of the store by name.

        Parameters
        ----------
        wanted : str
            Name of a field. `groundwater_release` is computed from the release terms.

        Returns
        -------
        np.ndarray
            Values of the field.
        """
        if wanted == "groundwater_release":
            return release_per_cell(
                {t: store.fields[t] for t in RELEASE_TERMS if t in store.fields}
            )
        return store.fields[wanted]

    starts, ends = store.time_bounds.astype("datetime64[s]").T if store.dated else (None, None)
    return Outputs(name, starts, ends, field, store.tables.__getitem__)


# -- the simulated series -------------------------------------------------------------------------


@dataclass(frozen=True)
class Place:
    """Where a series is read. One of the four is given.

    Parameters
    ----------
    name : str
        Name of the place.
    station : str | None, optional
        Station of the table `timeseries`: the catchment, `lake:<id>` or a reach.
    cell : tuple[int, int] | None, optional
        Layer and face of one cell.
    cells : np.ndarray | None, optional
        Mask (layer, face) of the cells whose flow is summed.
    upstream : np.ndarray | None, optional
        Mask (face,) of the cells that drain to a gauge.
    area_share : float, optional
        Area of these cells over the area of the catchment.
    """

    name: str
    station: str | None = None  # of the table `timeseries`: the catchment, lake:<id>, a reach
    cell: tuple[int, int] | None = None  # layer and face
    cells: np.ndarray | None = None  # (layer, face) mask whose flow is summed
    upstream: np.ndarray | None = None  # (face,) mask of the cells that drain to a gauge
    area_share: float = 1.0  # their area over the one of the catchment


def simulated(outputs: Outputs, variable: str, place: Place) -> np.ndarray:
    """The series of a variable at a place, one value per saved step.

    Parameters
    ----------
    outputs : Outputs
        Outputs of the run, from `runs.score.outputs_of_run` or `runs.score.outputs_of_store`.
    variable : str
        Variable to read.
    place : Place
        Where the series is read. From `runs.score.place_of` or set in
        `calibration.targets.score_series`.

    Returns
    -------
    np.ndarray
        One value per saved step.
    """
    if place.station is not None:
        return outputs.series(place.station, variable)
    if variable == "discharge" and place.upstream is not None:
        release = np.asarray(outputs.field("groundwater_release"), dtype=float)
        land = outputs.series(CATCHMENT, "discharge") - _drained(outputs)
        return release[:, place.upstream].sum(axis=1) + place.area_share * land
    if place.cell is not None:
        layer, face = place.cell
        values = np.asarray(outputs.field(variable), dtype=float)
        return values[:, layer, face] if values.ndim == 3 else values[:, face]
    # MODFLOW counts a flow positive into the aquifer, and what leaves it is what is measured
    values = np.asarray(outputs.field(variable), dtype=float)
    return -np.where(place.cells, np.nan_to_num(values), 0.0).sum(axis=(1, 2))


def _drained(outputs: Outputs) -> np.ndarray:
    """The water of the aquifer in the discharge of the catchment, (time,). The rest is runoff.

    Parameters
    ----------
    outputs : Outputs
        Outputs of the run.

    Returns
    -------
    np.ndarray
        Aquifer water in the discharge of the catchment, (time,).
    """
    budgets = outputs.table("budgets")
    zone = CATCHMENT if CATCHMENT in set(budgets["zone_id"]) else "domain"
    rows = budgets[(budgets["zone_id"] == zone) & budgets["term"].isin(SURFACE_TERMS)]
    return rows.groupby("timestep")["flux_out"].sum().sort_index().to_numpy(dtype=float)


@dataclass(frozen=True)
class Ground:
    """The mesh a place is looked for on, from a Model or from a run.

    Parameters
    ----------
    grid : Grid
        Mesh of the run.
    active : np.ndarray
        Mask (layer, face) of the active cells.
    receiver : np.ndarray | None
        Cell each one drains to, -1 at an outlet, None without a descent.
    surface : np.ndarray | None
        Ground the water runs down, in m, None without a descent.
    catchment : np.ndarray | None
        Mask (face,) of the catchment, None when it is the whole domain.
    routed : bool, optional
        True when streams or lakes carry the water, not the ground alone.
    """

    grid: Grid
    active: np.ndarray  # (layer, face)
    receiver: np.ndarray | None  # the cell each one drains to, -1 at an outlet
    surface: np.ndarray | None  # m, the ground the water runs down
    catchment: np.ndarray | None  # (face,), None when the catchment is the whole domain
    routed: bool = False  # streams or lakes carry the water, not the ground alone


def ground_of_model(model: Model) -> Ground:
    """The mesh of a Model.

    Parameters
    ----------
    model : Model
        Model of the run. From `Scene.model`.

    Returns
    -------
    Ground
        Mesh a place is looked for on.
    """
    descent = model.descent
    return Ground(
        model.grid,
        np.atleast_2d(np.asarray(model.column.idomain)) > 0,
        None if descent is None else np.asarray(descent.receiver),
        None if descent is None else np.asarray(descent.surface),
        catchment_cells(descent),
        routed=bool(model.rivers or model.lakes),
    )


def ground_of_run(run: Run) -> Ground:
    """The mesh of a run folder.

    Parameters
    ----------
    run : Run
        Run folder to read.

    Returns
    -------
    Ground
        Mesh a place is looked for on.
    """
    data = run.dataset()
    descends = "descent_receiver" in data
    return Ground(
        run.grid(),
        np.asarray(run.field("cell_activity").values) > 0,
        np.asarray(data["descent_receiver"].values, dtype=np.int64) if descends else None,
        np.asarray(data["descent_surface"].values, dtype=float) if descends else None,
        catchment_of(data),
        routed="stream_reaches" in run.tables() or "lake:" in "".join(_stations(run)),
    )


def catchment_of(data: Any) -> np.ndarray | None:
    """The cells that drain to the outlet of a run, None when it has no delineated catchment.

    Parameters
    ----------
    data : Any
        Dataset of the run. From `Run.dataset`.

    Returns
    -------
    np.ndarray | None
        Boolean mask of the cells that drain to the outlet, None without a delineated catchment.
    """
    if "descent_basin" not in data or data["descent_basin"].attrs["basin_rule"] == "largest_basin":
        return None
    return np.asarray(data["descent_basin"].values, dtype=bool)


def _face_at(ground: Ground, name: str, at: tuple[float, float]) -> int:
    """The face that holds a point, refused outside the mesh.

    Parameters
    ----------
    ground : Ground
        Mesh a point is looked for on. From `runs.score.ground_of_model` or
        `runs.score.ground_of_run`.
    name : str
        Name of the station, quoted in the error.
    at : tuple[float, float]
        Point (x, y) in the CRS of the mesh.

    Returns
    -------
    int
        Index of the face that holds the point.

    Raises
    ------
    ResultsError
        When the point is outside the active mesh.
    """
    face = int(locate(ground.grid, np.array([at], dtype=float))[0])
    if face < 0 or not ground.active[:, face].any():
        raise ResultsError(
            f"{name} at ({at[0]:.0f}, {at[1]:.0f}) is outside the active mesh, move it or leave "
            "it out",
            code="E901",
        )
    return face


def cell_place(
    ground: Ground, name: str, at: tuple[float, float], layer: int | None = None
) -> Place:
    """The cell under a point, in a layer or in the first active one.

    Parameters
    ----------
    ground : Ground
        Mesh a place is looked for on. From `runs.score.ground_of_model` or
        `runs.score.ground_of_run`.
    name : str
        Name of the station.
    at : tuple[float, float]
        Point (x, y) of the station.
    layer : int | None, optional
        Layer read, 0 at the top, None for the first active one. From `SeriesTarget.layer`.

    Returns
    -------
    Place
        Place of that cell.
    """
    face = _face_at(ground, name, at)
    first = int(np.argmax(ground.active[:, face]))
    return Place(name, cell=(first if layer is None else layer, face))


def gauge_place(
    ground: Ground, name: str, at: tuple[float, float], snap: float | None = None
) -> Place:
    """The cells that drain to a gauge inside the catchment.

    The gauge is moved to the cell that drains most within `snap` metres, one cell width when it is
    not given: coordinates of a gauge fall on the bank, whose cell drains next to nothing.

    Parameters
    ----------
    ground : Ground
        Mesh a place is looked for on. From `runs.score.ground_of_model` or
        `runs.score.ground_of_run`.
    name : str
        Name of the gauge.
    at : tuple[float, float]
        Point (x, y) of the gauge.
    snap : float | None, optional
        Distance in m within which the gauge moves to the cell that drains most, None for one cell
        width.

    Returns
    -------
    Place
        Place of the cells that drain to the gauge.

    Raises
    ------
    ResultsError
        When the run does not follow the water on the ground, or the point is outside the mesh.
    """
    if ground.receiver is None or ground.routed:
        raise ResultsError(
            f"the discharge at {name} is followed on the ground, which this run does not do: name "
            "the reach of the stream instead",
            code="E901",
        )
    face, area = _face_at(ground, name, at), np.asarray(ground.grid.area, dtype=float)
    drained = accumulate_on_downhill_graph(descent_graph(ground.receiver, ground.surface), area)
    radius = float(np.sqrt(area[face])) if snap is None else snap
    apart = np.hypot(*(np.asarray(ground.grid.centres) - np.asarray(at, dtype=float)).T)
    near = np.flatnonzero((apart <= radius) & ground.active.any(axis=0))
    if near.size:
        face = int(near[np.argmax(np.nan_to_num(drained[near]))])
    upstream = np.zeros(area.size, dtype=bool)
    upstream[face] = True
    # the receiver of a cell lies lower, so one pass from the low ground up finds them all
    for cell in np.argsort(ground.surface, kind="stable"):
        if ground.receiver[cell] >= 0 and upstream[ground.receiver[cell]]:
            upstream[cell] = True
    inside = ground.catchment
    if inside is None:  # no catchment: the model is the cells with an active layer
        inside = ground.active.any(axis=0)
        upstream &= inside
    share = float(area[upstream].sum() / area[inside].sum())
    return Place(name, upstream=upstream, area_share=share)


# -- the pairs ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Pairs:
    """What was simulated and what was measured, on the steps that hold both.

    Parameters
    ----------
    simulated : np.ndarray
        Simulated values.
    observed : np.ndarray
        Observed values.
    days : np.ndarray | None, optional
        End of each step, in days since the first one kept, None without dates.
    step_days : float | None, optional
        Usual length of a step, in days, None without dates.
    """

    simulated: np.ndarray
    observed: np.ndarray
    days: np.ndarray | None = None  # end of each step, days since the first one kept
    step_days: float | None = None  # usual length of a step

    @property
    def size(self) -> int:
        """The number of pairs."""
        return self.observed.size


def steps_in(
    starts: np.ndarray,
    ends: np.ndarray,
    how: Literal["mean", "point"],
    period: Any,
    months: Sequence[int] | None = None,
) -> np.ndarray:
    """The steps of a run inside a period, whose two days are included, as a mask.

    A flow counts when its whole step is inside, a state when the end of its step is. A day
    left to None leaves that side of the period open. With `months`, numbers from 1 to 12, only
    the days of these months count, by the same rule.

    Parameters
    ----------
    starts : np.ndarray
        Start of each step, datetime64.
    ends : np.ndarray
        End of each step, datetime64.
    how : Literal['mean', 'point']
        "mean" for a flow, "point" for a state read at the end of the step.
    period : Any
        First and last day, both included, None on a side for an open one.
    months : Sequence[int] | None, optional
        Numbers 1 to 12 of the only months that count, None for all.

    Returns
    -------
    np.ndarray
        Boolean mask of the steps inside.
    """
    inside = np.ones(ends.size, dtype=bool)
    if period is not None and period[0] is not None:
        first = np.datetime64(np.datetime64(str(period[0]), "D"), "s")
        inside &= (starts if how == "mean" else ends) >= first
    if period is not None and period[1] is not None:
        last = np.datetime64(np.datetime64(str(period[1]), "D") + np.timedelta64(1, "D"), "s")
        inside &= ends <= last if how == "mean" else ends < last
    if months is not None and ends.size:
        # the calendar month of the first and of the last day of each step
        second = np.timedelta64(1, "s")
        from_month = (starts if how == "mean" else ends).astype("datetime64[M]").astype(np.int64)
        to_month = (ends - second if how == "mean" else ends).astype("datetime64[M]")
        to_month = to_month.astype(np.int64)
        span = np.arange(from_month.min(), to_month.max() + 1)
        left_out = np.concatenate([[0], np.cumsum(~np.isin(span % 12 + 1, months))])
        start = span[0]
        inside &= left_out[to_month - start + 1] == left_out[from_month - start]
    return inside


def how_of(variable: str) -> Literal["mean", "point"]:
    """Whether a step carries the mean of a variable or its value at the end.

    Parameters
    ----------
    variable : str
        Name of a variable.

    Returns
    -------
    Literal['mean', 'point']
        "point" for a variable of `STATES`, else "mean".
    """
    return "point" if variable in STATES else "mean"


@dataclass(frozen=True)
class Observed:
    """A record on the steps of a run, computed once for the runs that share their time.

    Parameters
    ----------
    values : np.ndarray
        Observations in SI, one per step, NaN where unknown or out of the period.
    days : np.ndarray
        Date of each value, in days.
    step_days : float | None
        Usual length of a step, in days, None without dates.
    """

    values: np.ndarray  # SI, one per step, NaN where nothing is known or out of the period
    days: np.ndarray
    step_days: float | None

    @property
    def size(self) -> int:
        """The number of observations."""
        return int(np.isfinite(self.values).sum())

    def against(self, values: np.ndarray) -> Pairs:
        """The pairs with a simulated series. A step the model gives no value for makes none.

        Parameters
        ----------
        values : np.ndarray
            Simulated series, one value per step.

        Returns
        -------
        Pairs
            Pairs on the steps where both are finite.
        """
        kept = np.isfinite(self.values) & np.isfinite(values)
        days = self.days[kept]
        return Pairs(
            np.asarray(values, dtype=float)[kept],
            self.values[kept],
            days - days[0] if days.size else days,
            self.step_days,
        )


def observed_on(
    starts: np.ndarray | None,
    ends: np.ndarray | None,
    variable: str,
    record: pd.Series,
    period: Any = None,
    months: Sequence[int] | None = None,
) -> Observed:
    """A record in SI on the steps of a run, inside a period and, with `months`, in these months.

    Parameters
    ----------
    starts : np.ndarray | None
        Start of each step, datetime64[s].
    ends : np.ndarray | None
        End of each step, datetime64[s], None for a run without dates.
    variable : str
        Variable the record observes.
    record : pd.Series
        Observations in SI indexed by date.
    period : Any, optional
        First and last day, both included, None for the whole record.
    months : Sequence[int] | None, optional
        Numbers 1 to 12 of the only months that count, None for all.

    Returns
    -------
    Observed
        Record on the steps of the run.

    Raises
    ------
    ResultsError
        When the run has no dates or no observation falls on its steps.
    """
    if ends is None:
        raise ResultsError(
            f"the run has no dates, so a dated record of {variable} cannot be compared: give "
            "[run] start and end, or the observed values as a list",
            code="E901",
        )
    how = how_of(variable)
    values = observed_on_periods(starts, ends, record.index, record.to_numpy(dtype=float), how)
    values = np.where(steps_in(starts, ends, how, period, months), values, np.nan)
    if not np.isfinite(values).any():
        span = f"{starts[0]} to {ends[-1]}"
        asked = "" if period is None else f" between {period[0]} and {period[1]}"
        if months is not None:
            asked += f" in the months {', '.join(map(str, months))}"
        raise ResultsError(
            f"no observation of {variable} falls on the steps of the run ({span}){asked}",
            code="E901",
        )
    seconds = ends.astype(np.int64)
    lengths = (ends - starts).astype(np.int64)
    return Observed(values, seconds / DAY_S, float(np.median(lengths)) / DAY_S)


def refuse_metric(metric: str | Callable, variable: str, step_days: float | None) -> None:
    """Refuse a metric that does not read this variable, or not at this step.

    The baseflow index filters blocks of five days of a daily discharge (Gustard et al. 1992), so on
    a head or on monthly means it would give a number without a meaning.

    Parameters
    ----------
    metric : str | Callable
        Name in `METRICS`, or a function of (sim, obs), which is never refused.
    variable : str
        Variable that is scored.
    step_days : float | None
        Usual step length of the run, in days, None without dates. From `runs.score.compared` or set
        in `calibration.targets.prepare_series`.

    Raises
    ------
    ResultsError
        When the metric does not read this variable or needs a daily series.
    """
    row = METRICS.get(metric) if isinstance(metric, str) else None
    if row is None or row.network:
        return  # a function reads what it wants, and `score_pairs` names an unknown metric
    kind = "head" if variable == "head" else "stage" if variable in STATES else "discharge"
    if kind not in row.series:
        raise ResultsError(
            f"{metric} reads a {' or a '.join(row.series)} and the variable is {variable}: use rmse "
            "or another metric",
            code="E901",
        )
    if row.consecutive and step_days != 1.0:
        step = "no dates" if step_days is None else f"steps of {step_days:g} days"
        raise ResultsError(
            f"{metric} reads a daily series and this run has {step}: write [run] step = "
            '"1 day" or use another metric',
            code="E901",
        )


def score_pairs(
    metric: str | Callable, pairs: Pairs, numbers: MetricNumbers = MetricNumbers()
) -> float:
    """The score of the pairs: a metric of `METRICS` by its name, or a function of (sim, obs).

    `numbers` reaches the metrics of `METRICS` that read one.

    Parameters
    ----------
    metric : str | Callable
        Name in `METRICS`, or a function of (sim, obs).
    pairs : Pairs
        Simulated and observed values on common steps.
    numbers : MetricNumbers, optional
        Numbers the metrics of `METRICS` read beside the two series. From `SeriesTarget.scoring` or
        set in `runs.run.Run.score`.

    Returns
    -------
    float
        Score, NaN when there is no pair.

    Raises
    ------
    ResultsError
        When the name is no metric of a series.
    """
    if callable(metric):
        return float(metric(pairs.simulated, pairs.observed))
    if metric not in METRICS or METRICS[metric].network:
        names = ", ".join(name for name, row in METRICS.items() if not row.network)
        raise ResultsError(f"no metric {metric!r} for a series, use {names}", code="E901")
    if not pairs.size:
        return float("nan")
    return compute(
        metric,
        pairs.simulated,
        pairs.observed,
        sample_days=pairs.step_days,
        times_days=pairs.days,
        numbers=numbers,
    )


# -- the records a run keeps ----------------------------------------------------------------------


def record_of(run: Run, variable: str, station: str | None) -> pd.Series:
    """The record that observes a variable in the table `records` of a run, in SI.

    Parameters
    ----------
    run : Run
        Run that keeps the records.
    variable : str
        Variable to observe.
    station : str | None
        Station identifier, None when only one station has it.

    Returns
    -------
    pd.Series
        Observations in SI indexed by date, named after the station.

    Raises
    ------
    NotFoundError
        When the run holds no record, or no single station matches.
    """
    import pandas as pd

    kind = STATES.get(variable, variable)
    frame = run.table("records") if "records" in run.tables() else None
    rows = None if frame is None else frame[frame["variable"] == kind]
    if rows is None or rows.empty:
        raise NotFoundError(
            f"{run.name} holds no record of {variable}: load one with [data.{kind}] or give "
            "observed=<a series with its dates>",
            code="E002",
        )
    if station is not None:
        rows = rows[rows["station_id"].astype(str) == str(station)]
    stations = rows["station_id"].unique()
    if len(stations) != 1:
        known = frame.loc[frame["variable"] == kind, "station_id"].unique()
        raise NotFoundError(
            f"{variable} at which station? {run.name} has {', '.join(map(str, known))}", code="E002"
        )
    unit = str(rows["unit"].iloc[0])
    values = to_si(rows["value"].to_numpy(dtype=float), unit, unit_kind(variable))
    return pd.Series(values, pd.DatetimeIndex(rows["time"]), name=str(stations[0]))


UNIT_KINDS = {"head": "length", "thickness": "length", "flow": "discharge"}
"""The kind of unit of the quantities whose name is not the one of their unit."""


def unit_kind(variable: str) -> str:
    """The kind of unit a variable is measured in, one of `units.UNITS`.

    Parameters
    ----------
    variable : str
        Name in `SERIES` or `FIELDS`.

    Returns
    -------
    str
        Kind of unit, a key of `units.UNITS`.
    """
    quantity = SERIES[variable].quantity if variable in SERIES else FIELDS[variable].quantity
    return UNIT_KINDS.get(quantity, quantity)


def place_of(
    ground: Ground,
    variable: str,
    station: str | None,
    at: tuple[float, float] | None,
    *,
    inside: bool = False,
    snap: float | None = None,
    layer: int | None = None,
) -> Place:
    """Where a station reads a variable.

    A discharge is the one of the catchment, unless the gauge is `inside` it. A head is read in the
    cell under the station, and a lake is a station named after it.

    Parameters
    ----------
    ground : Ground
        Mesh a place is looked for on. From `runs.score.ground_of_model` or
        `runs.score.ground_of_run`.
    variable : str
        Variable that is read.
    station : str | None
        Station identifier, None for the catchment discharge.
    at : tuple[float, float] | None
        Point (x, y) of the station, None when unknown.
    inside : bool, optional
        Whether the discharge gauge lies inside the catchment.
    snap : float | None, optional
        Distance in m to move an inside gauge, None for one cell width.
    layer : int | None, optional
        Layer a head is read in, None for the first active one. From `SeriesTarget.layer`.

    Returns
    -------
    Place
        Place where the series is read.

    Raises
    ------
    ResultsError
        When the station has no coordinates or lies off the active mesh, or the run cannot follow
        its discharge.
    """
    if variable == "discharge" and not inside:
        return Place(station or CATCHMENT, station=CATCHMENT)
    if variable in ("stage", "lake_volume", "lake_area"):
        return Place(str(station), station=f"lake:{station}")
    if at is None or not np.isfinite(at).all():
        raise ResultsError(f"{station} has no coordinates, give them with at", code="E901")
    if variable == "discharge":
        return gauge_place(ground, str(station), at, snap)
    return cell_place(ground, str(station), at, layer)


def compared(
    run: Run,
    variable: str,
    station: str | None = None,
    observed: pd.Series | None = None,
    period: Any = None,
    at: tuple[float, float] | None = None,
    snap: float | None = None,
    months: Sequence[int] | None = None,
) -> tuple[Observed, np.ndarray]:
    """The measure of a variable and its simulated values on the steps of a run, see `Run.score`.

    Parameters
    ----------
    run : Run
        Run to compare.
    variable : str
        Variable that is compared.
    station : str | None, optional
        Station identifier, None when only one fits.
    observed : pd.Series | None, optional
        Observations in SI indexed by date, None for the record the run keeps.
    period : Any, optional
        First and last day, both included, None for the whole record.
    at : tuple[float, float] | None, optional
        Point (x, y) of the station, None for the position of the record.
    snap : float | None, optional
        Distance in m to move an inside gauge, None for one cell width.
    months : Sequence[int] | None, optional
        Numbers 1 to 12 of the only months that count, None for all.

    Returns
    -------
    measured : Observed
        Observations on the steps of the run.
    values : np.ndarray
        Simulated series, one value per step.
    """
    outputs = outputs_of_run(run)
    inside = at is not None or snap is not None
    if observed is None:
        observed = record_of(run, variable, station)
        station = observed.name
        if at is None:
            rows = run.table("records")
            row = rows[rows["station_id"].astype(str) == station].iloc[0]
            at = (float(row["x"]), float(row["y"]))
    if variable in ("stage", "lake_volume", "lake_area"):
        station = _lake_of(run, station)
    place = place_of(ground_of_run(run), variable, station, at, inside=inside, snap=snap)
    measured = observed_on(outputs.starts, outputs.ends, variable, observed, period, months)
    return measured, simulated(outputs, variable, place)


def score_run(
    run: Run,
    variable: str = "discharge",
    metric: str | Callable = "nse",
    station: str | None = None,
    observed: pd.Series | None = None,
    period: Any = None,
    at: tuple[float, float] | None = None,
    snap: float | None = None,
    months: Sequence[int] | None = None,
    numbers: MetricNumbers = MetricNumbers(),
) -> float:
    """The score of a run on one variable, see `Run.score`.

    Parameters
    ----------
    run : Run
        Run to score.
    variable : str, optional
        Variable that is scored.
    metric : str | Callable, optional
        Name in `METRICS`, or a function of (sim, obs).
    station : str | None, optional
        Station identifier, None when only one fits.
    observed : pd.Series | None, optional
        Observations in SI indexed by date, None for the record the run keeps.
    period : Any, optional
        First and last day, both included, None for the whole record.
    at : tuple[float, float] | None, optional
        Point (x, y) of the station, None for the position of the record.
    snap : float | None, optional
        Distance in m to move an inside gauge, None for one cell width.
    months : Sequence[int] | None, optional
        Numbers 1 to 12 of the only months that count, None for all.
    numbers : MetricNumbers, optional
        Numbers the metrics read beside the two series. Set in `runs.run.Run.score`.

    Returns
    -------
    float
        Score of the run.
    """
    measured, values = compared(run, variable, station, observed, period, at, snap, months)
    refuse_metric(metric, variable, measured.step_days)
    pairs = measured.against(values)
    if pairs.size < measured.size:
        warn(
            f"{run.name} gives no {variable} on {measured.size - pairs.size} of the "
            f"{measured.size} observed steps, as in a dry cell, and the score leaves them out",
            stacklevel=3,
        )
    return score_pairs(metric, pairs, numbers)


def _stations(run: Run) -> list[str]:
    """The stations of the simulated series of a run.

    Parameters
    ----------
    run : Run
        Run whose table `timeseries` is read.

    Returns
    -------
    list[str]
        Station names, empty without the table.
    """
    if "timeseries" not in run.tables():
        return []
    return [str(name) for name in run.table("timeseries")["station_id"].unique()]


def _lake_of(run: Run, station: str | None) -> str:
    """The lake a station follows: the one of its name, else the only one of the run.

    Parameters
    ----------
    run : Run
        Run that holds the lakes.
    station : str | None
        Station asked, None for the only lake. Set in `runs.score.compared`.

    Returns
    -------
    str
        Name of the lake.

    Raises
    ------
    NotFoundError
        When no lake fits.
    """
    lakes = [name[5:] for name in _stations(run) if name.startswith("lake:")]
    lakes = [name for name in lakes if ":" not in name]
    if station in lakes:
        return station
    if len(lakes) == 1:
        return lakes[0]
    raise NotFoundError(
        f"{station} is no lake of {run.name}, which has {', '.join(lakes) or 'none'}", code="E002"
    )
