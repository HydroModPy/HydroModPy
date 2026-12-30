"""The targets: what a trial is compared with, and what it costs to miss it.

A target is a kind (`KINDS`), its options, and two functions. `prepare` runs once per phase, on the
Model of the project: it finds the cells of the stations, puts the records on the steps of the run,
draws the mapped streams on the mesh. `score` runs at each trial on what the solver gave and returns
a `Misfit`. A kind says which fields it needs, so a trial reads nothing else.

- `series`: a discharge, a head, a lake, the flow of a boundary, against a record or written values;
- `network`: the simulated streams against mapped ones (`runs/network.py`);
- `balance`: the water that leaves the soil, recharge and runoff, against a gauge over whole years.
  It reads the Model and needs no solve, so it fits the soil before the aquifer.

Several targets make one cost, their weighted mean:

    cost = sum_i w_i c_i / sum_i w_i

An efficiency and a length do not add, so when a phase has several targets each cost that has a unit
is divided by the accuracy of its measurement. Without `accuracy`, it is the standard deviation of
the record, or one cell for a mapped stream.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any, Literal

import numpy as np
from pydantic import BaseModel, Field, model_validator

from hydromodpy.budget import RELEASE_TERMS
from hydromodpy.data.source import Loaded
from hydromodpy.errors import CalibrationError
from hydromodpy.events import warn
from hydromodpy.model import Model
from hydromodpy.model.boundaries import Drain, DrainOptions, FixedHead
from hydromodpy.model.dated import Series
from hydromodpy.model.descent import catchment_cells
from hydromodpy.model.properties import CONDUCTIVITY_IDS
from hydromodpy.options import Options, dev, expert, rises, user
from hydromodpy.registry import with_plugins
from hydromodpy.runs.network import ground_of_model as network_ground
from hydromodpy.runs.network import (
    prepare_network,
    score_release,
    scored_window,
    under_recharge,
)
from hydromodpy.runs.network_options import NetworkOptions
from hydromodpy.runs.score import (
    Observed,
    Outputs,
    Pairs,
    Place,
    ground_of_model,
    observed_on,
    place_of,
    refuse_metric,
    score_pairs,
    simulated,
    unit_kind,
)
from hydromodpy.scoring import (
    METRIC_RULE_VERSION,
    METRICS,
    MetricNumbers,
    cost_of,
    log_floor,
    outside_metric,
)
from hydromodpy.terrain.dem import Site
from hydromodpy.time import starts
from hydromodpy.units import Length, read_si, to_si

from .method import Score

RELEASE = frozenset(RELEASE_TERMS)
"""The fields the release of the aquifer is summed from."""

POOLED = ("rmse", "mae")
"""Metrics whose residuals of several stations go together. The others are averaged by station."""

MEAN_RECHARGE = "mean_recharge"
"""The part of a network score that holds the recharge of the trial, m/s. The streams tell K / R, so
a K found while R moves is not one number."""

ALL_STATIONS = "all"
"""The station of a score that several stations make."""


Period = tuple[date | str, date | str]
"""Two days, both included."""


@dataclass(frozen=True)
class Scene:
    """What a target gets ready on, once per phase.

    Parameters
    ----------
    model : Model
        Model of the project, from `pipeline.prepare.prepare_model`.
    site : Site
        Site of the project.
    loaded : Mapping[str, Loaded]
        Kind of `[data]` -> what was loaded, with its records and features.
    period : tuple | None, optional
        Days compared, both included.
    check_period : tuple | None, optional
        Days scored beside.
    """

    model: Model
    site: Site
    loaded: Mapping[str, Loaded]
    period: tuple | None = None  # days compared, both included
    check_period: tuple | None = None  # days scored beside


@dataclass(frozen=True)
class Misfit:
    """What a trial misses on one target.

    Parameters
    ----------
    cost : float
        Cost of the target, NaN when nothing can be scored.
    signed : float | None, optional
        Misfit with its sign, None when the target has none.
    simulated : np.ndarray, optional
        Simulated values at the observations.
    parts : dict[str, float], optional
        What the cost is made of, by name.
    log_likelihood : float | None, optional
        Log-likelihood of the observations, None when their accuracy is unknown.
    size : int | None, optional
        Observations the model gives a value for, None without a series.
    sizes : dict[str, int], optional
        The same count for each of `parts`.
    """

    cost: float  # NaN when nothing can be scored
    signed: float | None = None
    simulated: np.ndarray = field(default_factory=lambda: np.empty(0))  # at the observations
    parts: dict[str, float] = field(default_factory=dict)
    log_likelihood: float | None = None
    size: int | None = None  # observations the model gives a value for, None without a series
    sizes: dict[str, int] = field(default_factory=dict)  # the same for each of `parts`


class TargetOptions(Options):
    """[calibration.targets.<name>] what every kind of target has."""

    metric: str = Field(
        description="How a miss is counted: a name of the metrics, or module:function, a function "
        "of the simulated and the observed values that gives a cost.",
        examples=["nse_log"],
    )
    weight: float = user(
        1.0, gt=0, unit="-", description="Share in the cost when there are several targets."
    )
    period: Period | None = user(
        None,
        description="First and last day compared, both included. The period of a phase replaces "
        "it.",
        unset="the days of [calibration]",
        examples=[["2016-01-01", "2019-12-31"]],
    )
    check_period: Period | None = user(
        None,
        description="Days scored beside, which the search does not see. The one of a phase "
        "replaces it.",
        unset="the days of [calibration]",
        examples=[["2020-01-01", "2020-12-31"]],
    )


# -- a series ---------------------------------------------------------------------------------------


OBSERVED = {"discharge": "discharge", "groundwater_level": "head", "lake_level": "stage"}
"""The kinds of [data] that observe a variable of the model."""


class SeriesTarget(TargetOptions):
    """A series of the model against a record of [data], or against values written here."""

    choices = ({"stations": (), "at": (), "cell": (), "lake": (), "boundary": ()},)

    kind: Literal["series"] = "series"
    observed: str | list[float | str] = Field(
        description='A record, "data.discharge", or values in the order of the steps of the run.',
        examples=["data.discharge"],
    )
    variable: str | None = user(
        None,
        description="What the model gives to compare, such as discharge, head or stage.",
        unset="what the record observes",
        examples=["head"],
    )
    stations: list[str] | None = user(
        None,
        description="Stations of the record to compare.",
        unset="all of them, or the gauge of [site]",
        examples=[["J7364010"]],
    )
    at: tuple[Length, Length] | None = user(
        None,
        description="Easting and northing of the place compared, in the CRS of the site.",
        unset="the coordinates of the station",
        examples=[[364200.0, 6794500.0]],
    )
    cell: tuple[int, int, int] | None = expert(
        None,
        description="Layer, row and column of the cell compared, counted from 0.",
        unset="the cell under the station",
        examples=[[0, 12, 7]],
    )
    lake: str | None = user(
        None,
        description="Lake of the model whose series is compared.",
        unset="no lake",
        examples=["reservoir"],
    )
    boundary: str | None = user(
        None,
        description="Fixed-head boundary whose outflow is compared.",
        unset="no boundary",
        examples=["sea"],
    )
    layer: int | None = expert(
        None,
        ge=0,
        description="Layer in which a head is read, counted from 0.",
        unset="the first active layer",
        examples=[1],
    )
    snap: Length | None = expert(
        None,
        gt=0,
        description="Distance a gauge inside the catchment may move to reach its stream. "
        "Written, the discharge is the one of the cells that drain there.",
        unset="one cell width, for a gauge read inside the catchment",
        examples=["150 m"],
    )
    when: Literal["all", "first", "last", "mean", "sum"] = expert(
        "all", description="Which steps of the run the written values stand for."
    )
    accuracy: float | str | None = user(
        None,
        description="Standard error of one measurement, in the unit of the variable or with its "
        "own unit.",
        unset="the standard deviation of the record",
        examples=["0.1 m"],
    )
    min_samples: int = expert(
        1,
        ge=1,
        description="Fewest observations of each station that the model must give a value for. A "
        "trial with fewer fails.",
    )
    scoring: MetricNumbers = expert(
        MetricNumbers(), description="The numbers a metric reads beside the two series."
    )

    @model_validator(mode="after")
    def _one_thing_to_compare(self) -> SeriesTarget:
        """Written values need their variable and have no stations, a record is "data.<kind>" and
        has its own dates, and the metric compares series."""
        if isinstance(self.observed, str):
            if not self.observed.startswith("data."):
                raise ValueError(f'observed = "{self.observed}" is no record, write "data.<kind>"')
            if self.when != "all":
                raise ValueError("when goes with written values, a record has its own dates")
            if self.variable is None and self.observed[5:] not in OBSERVED:
                raise ValueError(f"write the variable that {self.observed} observes")
        elif self.variable is None:
            raise ValueError("written values need the variable they measure")
        elif self.stations is not None:
            raise ValueError("written values have no stations, give at, cell, lake or boundary")
        if metric_row(self.metric) is None:
            outside_metric(self.metric)
        elif METRICS[self.metric].network:
            raise ValueError(f"{self.metric} compares stream networks, not a series")
        return self


@dataclass(frozen=True)
class ReadySeries:
    """A series target on the mesh and the steps of the project.

    Parameters
    ----------
    options : SeriesTarget
        Options of the target, from `[calibration.targets]`.
    variable : str
        Variable of the model that is compared, such as discharge, head or stage.
    places : list[Place]
        Places read on the mesh.
    observed : list[Observed]
        Observations of each place, in SI.
    checked : list[Observed] | None
        Observations of the check period per place, None without one.
    written : bool
        True when the values are written in the options and not read from a record.
    accuracy : float
        Standard error in SI, the one of the options or the spread of the record.
    known_accuracy : bool
        True when the options give the accuracy.
    needs : frozenset[str]
        Fields the score reads.
    period : tuple | None, optional
        Days compared.
    check_period : tuple | None, optional
        Days scored beside.
    solves : bool, optional
        True when a trial needs the solver.
    """

    options: SeriesTarget
    variable: str
    places: list[Place]
    observed: list[Observed]  # one per place
    checked: list[Observed] | None
    written: bool
    accuracy: float  # SI, the one of the options or the spread of the record
    known_accuracy: bool
    needs: frozenset[str]
    period: tuple | None = None  # days compared
    check_period: tuple | None = None  # days scored beside
    solves: bool = True

    @property
    def size(self) -> int:
        """The number of observations."""
        return sum(one.size for one in self.observed)

    def table(self) -> Any:
        """One row per observation: its station, its day and its value in SI.

        Returns
        -------
        Any
            DataFrame with the columns `station`, `time` and `observed` (SI).
        """
        import pandas as pd

        parts = []
        for place, one in zip(self.places, self.observed, strict=True):
            known = np.isfinite(one.values)
            days = one.days[known] if not self.written else np.full(known.sum(), np.nan)
            days = pd.to_datetime(days, unit="D").astype("datetime64[ns]")
            parts.append(
                pd.DataFrame({"station": place.name, "time": days, "observed": one.values[known]})
            )
        return pd.concat(parts, ignore_index=True)


def prepare_series(name: str, options: SeriesTarget, scene: Scene) -> ReadySeries:
    """Find the stations on the mesh, and put their records on the steps of the run.

    Parameters
    ----------
    name : str
        Name of the target.
    options : SeriesTarget
        Options of the target, from `[calibration.targets]`.
    scene : Scene
        Model, site, records and days of the phase.

    Returns
    -------
    ReadySeries
        The target, ready to score.
    """
    written = not isinstance(options.observed, str)
    variable = options.variable or OBSERVED[options.observed[5:]]
    ground = ground_of_model(scene.model)
    checked = None
    if written:
        places = [_written_place(name, options, variable, ground, scene.model)]
        values = np.array([read_si(v, unit_kind(variable)) for v in options.observed])
        observed = [Observed(values, np.arange(values.size, dtype=float), None)]
    else:
        records = _records(name, options, variable, scene)
        inside = options.snap is not None or options.at is not None or len(records) > 1
        places, series = [], []
        for record in records:
            at = options.at or (record.x, record.y)
            station = options.lake or record.station_id
            places.append(
                _written_place(name, options, variable, ground, scene.model)
                if options.cell is not None or options.boundary is not None
                else place_of(
                    ground,
                    variable,
                    station,
                    at if at[0] is not None else None,
                    inside=inside,
                    snap=options.snap,
                    layer=options.layer,
                )
            )
            series.append(_si_series(record, variable))
        steps = _steps(scene.model)
        observed = [observed_on(*steps, variable, one, scene.period) for one in series]
        if scene.check_period is not None:
            checked = [observed_on(*steps, variable, one, scene.check_period) for one in series]
        _warn_of_stations_in_one_cell(name, places)
    if variable == "discharge" and options.boundary is None and options.lake is None:
        _warn_of_another_water(name, scene)
    refuse_metric(options.metric, variable, observed[0].step_days)
    known = np.concatenate([one.values for one in observed])
    _refuse_too_few(name, options, places, observed)
    accuracy = (
        read_si(options.accuracy, unit_kind(variable))
        if options.accuracy is not None
        else _spread(known)
    )
    needs = {"head"} if variable == "head" else set()
    for place in places:
        if place.upstream is not None:
            needs |= RELEASE
        if place.cells is not None:
            needs.add("budget_constant_head")
        elif place.cell is not None:
            needs.add(variable)
    return ReadySeries(
        options,
        variable,
        places,
        observed,
        checked,
        written,
        accuracy,
        options.accuracy is not None,
        frozenset(needs),
        None if written else scene.period,
        None if written else scene.check_period,
    )


def _warn_of_stations_in_one_cell(name: str, places: list[Place]) -> None:
    """Warn when several stations read one cell, so one simulated series answers for all of them.

    Parameters
    ----------
    name : str
        Name of the target.
    places : list[Place]
        Places read on the mesh. Set in `calibration.targets.prepare_series`.
    """
    in_cell: dict[tuple[int, int], list[str]] = {}
    for place in places:
        if place.cell is not None:
            in_cell.setdefault(place.cell, []).append(place.name)
    shared = [" and ".join(names) for names in in_cell.values() if len(names) > 1]
    if shared:
        warn(
            f"target {name}: {', '.join(shared)} are in one cell, so one simulated series is "
            "compared with each of them and their difference stays in the cost. Refine the mesh "
            "there, or keep one with stations"
        )


def _warn_of_another_water(name: str, scene: Scene) -> None:
    """Warn when the simulated discharge is not the water the gauge sees.

    Parameters
    ----------
    name : str
        Name of the target.
    scene : Scene
        Model, site, records and days of the phase.
    """
    if scene.model.catchment_runoff is None:
        warn(
            f"target {name}: the model has no runoff, so its discharge is the water of the aquifer "
            "alone, compared with the whole flow of the gauge. Write [data.runoff] or "
            "[model.soil], unless the recharge holds the runoff already"
        )
    if catchment_cells(scene.model.descent) is None and not scene.site.synthetic:
        warn(
            f"target {name}: the site has no catchment, so the discharge is the one of the whole "
            "model. Write the outlet of [site] to keep what the gauge drains"
        )


def _refuse_too_few(
    name: str, options: SeriesTarget, places: list[Place], observed: list[Observed]
) -> None:
    """Refuse records that are too short on the steps of the run, before any trial.

    An efficiency of one observation compares with a spread that is zero.

    Parameters
    ----------
    name : str
        Name of the target.
    options : SeriesTarget
        Options of the target, from `[calibration.targets]`.
    places : list[Place]
        Places read on the mesh. Set in `calibration.targets.prepare_series`.
    observed : list[Observed]
        Observations of each place. Set in `calibration.targets.prepare_series`.

    Raises
    ------
    CalibrationError
        When a place has too few observations for the metric or `min_samples`.
    """
    row = metric_row(options.metric)
    size = sum(one.size for one in observed)
    if row is not None and row.dimensionless and size < 2:
        raise CalibrationError(
            f"target {name}: {options.metric} needs several observations and the run has {size} on "
            "its steps, use rmse, or a step that keeps more of them",
            code="E601",
        )
    for place, one in zip(places, observed, strict=True):
        if one.size < options.min_samples:
            raise CalibrationError(
                f"target {name}: {place.name} has {one.size} observations on the steps of the run "
                f"and min_samples asks for {options.min_samples}, lower it or leave the station out",
                code="E601",
            )


def _refuse_lost_dates(ready: ReadySeries, pairs: list[Pairs]) -> None:
    """Refuse a trial that gives no value where most of a record was measured.

    A head has no value in a dry cell, except with Newton, which keeps one. The dates left are
    often the easy ones: a well that dries in summer keeps its winters, and its score gets better
    as the model gets worse.

    Parameters
    ----------
    ready : ReadySeries
        Series target, from `calibration.targets.prepare_series`.
    pairs : list[Pairs]
        Simulated and observed pairs of each place. Set in `calibration.targets.score_series`.

    Raises
    ------
    CalibrationError
        When a place has fewer pairs than `min_samples`.
    """
    for place, one, pair in zip(ready.places, ready.observed, pairs, strict=True):
        if pair.size < ready.options.min_samples:
            raise CalibrationError(
                f"the model gives a {ready.variable} for {pair.size} of the {one.size} observations "
                f"of {place.name}, and min_samples asks for {ready.options.min_samples}: its cell "
                "is dry on the others",
                code="E600",
            )


def _spread(values: np.ndarray) -> float:
    """The standard deviation of the measurements, their mean size when there is a single one.

    Parameters
    ----------
    values : np.ndarray
        Measurements, NaN where unknown. Set in `calibration.targets.prepare_series`.

    Returns
    -------
    float
        Standard deviation, else the mean size, else 1.
    """
    known = values[np.isfinite(values)]
    return float(np.std(known)) or float(np.mean(np.abs(known))) or 1.0


def _steps(model: Model) -> tuple[np.ndarray | None, np.ndarray | None]:
    """The start and the end of each period, None for a run without dates.

    Parameters
    ----------
    model : Model
        Model of the project. From `Scene.model`.

    Returns
    -------
    starts : np.ndarray | None
        Start of each period, None for a run without dates.
    ends : np.ndarray | None
        End of each period, None for a run without dates.
    """
    if not model.time.dated:
        return None, None
    return starts(model.time).astype("datetime64[s]"), model.time.ends.astype("datetime64[s]")


def _records(name: str, options: SeriesTarget, variable: str, scene: Scene) -> list:
    """The records a target compares: the stations it names, else the ones that were loaded.

    Parameters
    ----------
    name : str
        Name of the target.
    options : SeriesTarget
        Options of the target, from `[calibration.targets]`.
    variable : str
        Variable of the model that is compared.
    scene : Scene
        Model, site, records and days of the phase.

    Returns
    -------
    list
        One record per station compared.

    Raises
    ------
    CalibrationError
        When no record is loaded or the stations do not fit the place.
    """
    kind = options.observed[5:]
    records = scene.loaded[kind].records if kind in scene.loaded else ()
    if not records:
        raise CalibrationError(
            f"target {name}: no record of {kind} was loaded, write [data.{kind}]", code="E601"
        )
    by_id: dict[str, Any] = {}
    twice = set()
    for record in records:
        if by_id.setdefault(str(record.station_id), record) is not record:
            twice.add(str(record.station_id))
    if twice:
        warn(
            f"target {name}: [data.{kind}] loads {', '.join(sorted(twice))} more than once, and only "
            "the first record is compared. Remove the station from one of the sources"
        )
    if options.stations is not None:
        lost = [station for station in options.stations if station not in by_id]
        if lost:
            raise CalibrationError(
                f"target {name}: no station {', '.join(lost)} in [data.{kind}], it has "
                f"{', '.join(by_id)}",
                code="E601",
            )
        return [by_id[station] for station in options.stations]
    if options.at is None and options.lake is None and options.cell is None:
        return list(by_id.values())
    if len(by_id) > 1:
        raise CalibrationError(
            f"target {name}: one place and {len(by_id)} stations, name the station", code="E601"
        )
    return list(by_id.values())


def _si_series(record: Any, variable: str) -> Any:
    """A record as a dated series in SI.

    Parameters
    ----------
    record : Any
        Record of a station, with its values, unit and stamps. From `calibration.targets._records`
        or set in `calibration.targets.prepare_series`.
    variable : str
        Variable of the model, which gives the unit kind.

    Returns
    -------
    Any
        Dated series in SI.
    """
    import pandas as pd

    values = to_si(np.asarray(record.values, dtype=float), record.unit, unit_kind(variable))
    return pd.Series(values, pd.DatetimeIndex(record.stamps))


def _written_place(name: str, options: SeriesTarget, variable: str, ground: Any, model: Model):
    """The place a target names itself: a point, a cell, a lake, a boundary, or the catchment.

    Parameters
    ----------
    name : str
        Name of the target.
    options : SeriesTarget
        Options of the target, from `[calibration.targets]`.
    variable : str
        Variable of the model that is compared. Set in `calibration.targets.prepare_series`.
    ground : Any
        Model on its mesh, from `runs.network.ground_of_model`.
    model : Model
        Model of the project. From `Scene.model`.

    Returns
    -------
    Place
        The place read on the mesh.

    Raises
    ------
    CalibrationError
        When the cell is not an active cell of the mesh.
    """
    if options.boundary is not None:
        return Place(options.boundary, cells=_boundary_cells(name, options.boundary, model))
    if options.cell is not None:
        layer, row, column = options.cell
        width = ground.grid.shape[1] if ground.grid.shape else ground.grid.n_cells
        face = row * width + column
        shape = ground.active.shape
        if not (0 <= layer < shape[0] and 0 <= face < shape[1] and ground.active[layer, face]):
            raise CalibrationError(
                f"target {name}: the cell {list(options.cell)} is not an active cell of the mesh",
                code="E601",
            )
        return Place(name, cell=(layer, face))
    station = options.lake if options.lake is not None else name
    inside = options.at is not None
    return place_of(
        ground, variable, station, options.at, inside=inside, snap=options.snap, layer=options.layer
    )


def _boundary_cells(name: str, boundary: str, model: Model) -> np.ndarray:
    """The cells a fixed-head boundary holds, (layer, face).

    Parameters
    ----------
    name : str
        Name of the target.
    boundary : str
        Name of the fixed-head boundary. From `SeriesTarget.boundary`.
    model : Model
        Model of the project. From `Scene.model`.

    Returns
    -------
    np.ndarray
        Boolean mask (layer, face) of the cells the boundary holds.

    Raises
    ------
    CalibrationError
        When the model has no such boundary.
    """
    rows = [row for row in model.boundaries if isinstance(row, FixedHead)]
    mask = np.zeros(np.asarray(model.column.botm).shape, dtype=bool)
    names: list[str] = []
    for row in rows:
        names += (names_of := row.name.split("+"))
        if boundary in names_of:
            own = slice(None) if row.boundary is None else row.boundary == names_of.index(boundary)
            mask[row.layers[own], row.cells[own]] = True
    if not mask.any():
        raise CalibrationError(
            f"target {name}: no fixed-head boundary {boundary}, the model has "
            f"{', '.join(names) or 'none'}",
            code="E601",
        )
    return mask


def score_series(ready: ReadySeries, model: Model, outputs: Outputs) -> Misfit:
    """Compare the simulated series with the records.

    Parameters
    ----------
    ready : ReadySeries
        Series target, from `calibration.targets.prepare_series`.
    model : Model
        Model of the trial.
    outputs : Outputs
        What the run of the trial gave, from `runs.score.outputs_of_store`.

    Returns
    -------
    Misfit
        The misfit on this target.
    """
    metric = ready.options.metric
    values = [simulated(outputs, ready.variable, place) for place in ready.places]
    if ready.written:
        values = [_steps_meant(ready, values[0], outputs)]
    pairs = [o.against(v) for o, v in zip(ready.observed, values, strict=True)]
    _refuse_lost_dates(ready, pairs)
    parts, sizes = {}, {}
    numbers = ready.options.scoring
    cost = _cost_of_pairs(metric, pairs, numbers)
    if ready.checked is not None:
        checks = [o.against(v) for o, v in zip(ready.checked, values, strict=True)]
        parts["check"] = _cost_of_pairs(metric, checks, numbers)
        sizes["check"] = sum(pair.size for pair in checks)
    if len(pairs) > 1:
        parts |= {
            place.name: _cost_of_pairs(metric, [pair], numbers)
            for place, pair in zip(ready.places, pairs, strict=True)
        }
        sizes |= {place.name: pair.size for place, pair in zip(ready.places, pairs, strict=True)}
    likelihood = None
    if ready.known_accuracy:
        likelihood = sum(_log_likelihood(metric, p, ready.accuracy, numbers) for p in pairs)
    return Misfit(
        cost,
        simulated=np.concatenate(
            [v[np.isfinite(o.values)] for o, v in zip(ready.observed, values, strict=True)]
        ),
        parts=parts,
        log_likelihood=likelihood,
        size=sum(pair.size for pair in pairs),
        sizes=sizes,
    )


def _steps_meant(ready: ReadySeries, values: np.ndarray, outputs: Outputs) -> np.ndarray:
    """The simulated values the written ones stand for.

    Parameters
    ----------
    ready : ReadySeries
        Series target with written values.
    values : np.ndarray
        Simulated values of the steps of the run. Set in `calibration.targets.score_series`.
    outputs : Outputs
        What the run of the trial gave, not used here.

    Returns
    -------
    np.ndarray
        Values matching the written ones.

    Raises
    ------
    CalibrationError
        When the count differs from the written one.
    """
    when, expected = ready.options.when, ready.observed[0].values.size
    reduced = {
        "all": values,
        "first": values[:1],
        "last": values[-1:],
        "mean": np.atleast_1d(np.nanmean(values)),
        "sum": np.atleast_1d(np.nansum(values)),
    }[when]
    if reduced.size != expected:
        raise CalibrationError(
            f"{expected} values are written and the run gives {reduced.size}: write one per step, "
            'or use when = "last"',
            code="E601",
        )
    return reduced


def metric_row(metric: str) -> Any:
    """The row of a metric in `METRICS`, None for a function named by its module.

    Parameters
    ----------
    metric : str
        Name of a metric, or `module:function`.

    Returns
    -------
    Any
        The row in `METRICS`, None for a function named by its module.

    Raises
    ------
    ValueError
        When no metric of this name can be fitted on.
    """
    if ":" in metric:
        return None
    if metric not in METRICS or not METRICS[metric].trial:
        names = ", ".join(name for name, row in METRICS.items() if row.trial)
        raise ValueError(f"no metric {metric!r} to fit on, use {names}, or module:function")
    return METRICS[metric]


def _cost_of_pairs(metric: str, pairs: list[Pairs], numbers: MetricNumbers) -> float:
    """The cost of the pairs of every station, on one pool or as the mean of the stations.

    Parameters
    ----------
    metric : str
        Name of a metric, or `module:function`. From `SeriesTarget.metric`.
    pairs : list[Pairs]
        Simulated and observed pairs of each station. Set in `calibration.targets.score_series`.
    numbers : MetricNumbers
        Numbers a metric reads beside the two series. From `SeriesTarget.scoring`.

    Returns
    -------
    float
        The cost.
    """
    row = metric_row(metric)
    if row is None:
        return float(np.mean([score_pairs(outside_metric(metric), pair) for pair in pairs]))
    if metric in POOLED:
        pairs = [
            Pairs(
                np.concatenate([pair.simulated for pair in pairs]),
                np.concatenate([pair.observed for pair in pairs]),
            )
        ]
    return float(np.mean([cost_of(metric, score_pairs(metric, pair, numbers)) for pair in pairs]))


def _log_likelihood(metric: str, pair: Pairs, accuracy: float, numbers: MetricNumbers) -> float:
    """The logarithm of the probability of the measurements, for independent normal errors.

        ln L = -1/2 sum ((sim - obs) / accuracy)^2, up to a constant.

    A metric on logarithms takes the errors on logarithms, `accuracy` being the one at the median
    of the measurements.

    Parameters
    ----------
    metric : str
        Name of the metric. From `SeriesTarget.metric`.
    pair : Pairs
        Simulated and observed values. Set in `calibration.targets.score_series`.
    accuracy : float
        Standard error of a measurement, in SI. From `ReadySeries.accuracy`.
    numbers : MetricNumbers
        Numbers a metric reads beside the two series. From `SeriesTarget.scoring`.

    Returns
    -------
    float
        Log-likelihood up to a constant.
    """
    s, o = pair.simulated, pair.observed
    if metric == "nse_log":
        floor = log_floor(o, numbers.log_floor_share)
        accuracy = accuracy / (float(np.median(o)) + floor)
        s, o = np.log(np.maximum(s, 0.0) + floor), np.log(np.maximum(o, 0.0) + floor)
    return float(-0.5 * np.sum(((s - o) / accuracy) ** 2))


# -- a stream network -------------------------------------------------------------------------------


def _refuse_check_period(options: Any) -> Any:
    """check_period is read on a series target only, remove it here."""
    if options.check_period is not None:
        raise ValueError(f"check_period is read on a series, not on a {options.kind}: remove it")
    return options


class NetworkTarget(NetworkOptions, TargetOptions):
    """The simulated streams against the mapped ones, by the distance water runs between them.

    `distance_gap` is zero where the two networks reach as far as each other, with a sign a
    bisection follows. `distance_mean` is how far apart they are.
    """

    kind: Literal["network"] = "network"
    observed: str = Field(
        "data.hydrography",
        description='Mapped streams: "data.hydrography", or "data.hydrography.permanent" for the '
        "reaches that flow all year.",
    )
    metric: Literal["distance_gap", "distance_mean"] = expert(
        "distance_gap", description="What is made small: the gap, with its sign, or the distance."
    )

    _no_check = model_validator(mode="after")(_refuse_check_period)


def fixed_exit(model: BaseModel) -> str | None:
    """The part of [model] whose conductance does not follow K, None when every exit does.

    Parameters
    ----------
    model : BaseModel
        The `[model]` table of the project.

    Returns
    -------
    str | None
        Name of the table, None when every exit follows K.
    """
    fixed = None if model.drain is None else model.drain.conductance
    if fixed is not None and not (fixed.constant and _is_zero(fixed)):
        return "[model.drain]"
    if any(o.connected_to_aquifer and o.bed_K > 0.0 for o in model.streams.values()):
        return "[model.streams]"
    return "[model.lakes]" if any(o.bed_leakance > 0.0 for o in model.lakes.values()) else None


def _is_zero(series: Series) -> bool:
    """Whether a constant conductance is zero, which reads as one that follows K.

    Parameters
    ----------
    series : Series
        Conductance written as a series with a `value`. Set in `calibration.targets.fixed_exit`.

    Returns
    -------
    bool
        True when the value is zero.
    """
    return read_si(series.value, "diffusivity") == 0.0  # zero in any unit


def conductivities(keys: Collection[str]) -> list[str]:
    """The keys that move a hydraulic conductivity.

    Parameters
    ----------
    keys : Collection[str]
        Dotted keys of the parameters of the search.

    Returns
    -------
    list[str]
        The keys of a conductivity.
    """
    of_k = tuple(f"model.{name}" for name in CONDUCTIVITY_IDS)
    return [key for key in keys if ".".join(key.split(".")[:2]) in of_k]


def check_the_floor(name: str, model: Model, options: DrainOptions) -> None:
    """Refuse to look for K on a stream network when the floor of the drains holds a conductance.

    `model` is the one at the low bound of K. A drain at its floor does not follow K.

    Parameters
    ----------
    name : str
        Name of the target. Set in `pipeline.trial._check_the_floor`.
    model : Model
        Model at the low bound of K.
    options : DrainOptions
        Options of the drains, from `[model.drain]`.

    Raises
    ------
    CalibrationError
        When the floor holds a drain conductance.
    """
    floor = options.floor
    if options.band_depth > 0.0:  # the band divides the floor as it divides the conductance
        floor *= options.bed_thickness / options.band_depth
    for drain in (one for one in model.boundaries if isinstance(one, Drain)):
        if np.any((drain.conductance > 0.0) & (drain.conductance <= floor * (1.0 + 1e-9))):
            raise CalibrationError(
                f"target {name}: at the low bound of K, [model.drain] floor = {options.floor:g} "
                "m2/s holds a conductance, which then does not follow K: lower floor or raise "
                "the low bound",
                code="E601",
            )


def check_the_exits(
    targets: Mapping[str, TargetOptions], keys: Collection[str], model: BaseModel
) -> list[str]:
    """Refuse to look for K on a stream network when an exit of the aquifer keeps its conductance.

    The streams tell the ratio of K to the recharge, as long as the conductance of the exits
    follows K. With a fixed one the search still ends on a number, which means nothing. When
    another parameter moves, the result depends on the conductance, so this is only said.

    Parameters
    ----------
    targets : Mapping[str, TargetOptions]
        Target name -> its options. Set in `pipeline.calibrate._check_every_phase` or
        `pipeline.trial.prepare_case`.
    keys : Collection[str]
        Dotted keys of the parameters of the search. Set in `pipeline.calibrate._check_every_phase`
        or `pipeline.trial.prepare_case`.
    model : BaseModel
        The `[model]` table of the project.

    Returns
    -------
    list[str]
        Sentences to warn with, empty when nothing is to be said.

    Raises
    ------
    CalibrationError
        When the search moves K and an exit keeps a fixed conductance.
    """
    names = [name for name, target in targets.items() if isinstance(target, NetworkTarget)]
    exit_ = fixed_exit(model) if names else None
    if exit_ is None:
        return []
    if conductivities(keys):
        remedy = (
            "remove the conductance, which then follows K"
            if "drain" in exit_
            else "fit K on another target, or remove the section"
        )
        raise CalibrationError(
            f"target {names[0]}: the streams give the ratio of K to the recharge, and the "
            f"conductance of {exit_} does not follow the K this search moves: {remedy}",
            code="E601",
        )
    if "model.drain.conductance" in keys:
        return []  # the search moves this conductance
    return [f"{names[0]}: the result depends on the fixed conductance of {exit_}"]


@dataclass(frozen=True)
class ReadyNetwork:
    """A network target on the mesh of the project.

    Parameters
    ----------
    options : NetworkTarget
        Options of the target, from `[calibration.targets]`.
    prepared : Any
        Mapped streams on the mesh, from `runs.network.prepare_network`.
    accuracy : float
        Accuracy of the distance, in m.
    needs : frozenset[str], optional
        Fields the score reads.
    solves : bool, optional
        True when a trial needs the solver.
    size : int, optional
        Number of observations.
    """

    options: NetworkTarget
    prepared: Any  # runs.network.PreparedNetwork
    accuracy: float  # m
    needs: frozenset[str] = RELEASE
    solves: bool = True
    size: int = 1

    @property
    def doubts(self) -> tuple[str, ...]:
        """What is wrong with the map once it is drawn on the mesh."""
        return self.prepared.verdict

    def table(self) -> Any:
        """The one number to reach: a gap of zero.

        Returns
        -------
        Any
            One row with the gap to reach, zero.
        """
        return _one_number("network", 0.0)


def _one_number(station: str, value: float) -> Any:
    """Build the table of a target that has one number to reach.

    Parameters
    ----------
    station : str
        Name written in the column `station`.
    value : float
        Value written in the column `observed`.

    Returns
    -------
    Any
        One-row DataFrame with `station`, `time` (NaT) and `observed`.
    """
    import pandas as pd

    undated = np.array(["NaT"], dtype="datetime64[ns]")
    return pd.DataFrame({"station": [station], "time": undated, "observed": [value]})


def prepare_network_target(name: str, options: NetworkTarget, scene: Scene) -> ReadyNetwork:
    """Draw the mapped streams on the mesh and keep the ground they are compared on.

    Parameters
    ----------
    name : str
        Name of the target.
    options : NetworkTarget
        Options of the target, from `[calibration.targets]`.
    scene : Scene
        Model, site, records and days of the phase.

    Returns
    -------
    ReadyNetwork
        The target, ready to score.

    Raises
    ------
    CalibrationError
        When no mapped streams are loaded.
    """
    from hydromodpy.data.hydrography import permanent_reaches

    source, _, part = options.observed.removeprefix("data.").partition(".")
    loaded = scene.loaded.get(source)
    if loaded is None or loaded.features is None or part not in ("", "permanent"):
        raise CalibrationError(
            f"target {name}: {options.observed} holds no mapped streams, write [data.hydrography]",
            code="E601",
        )
    lines = permanent_reaches(loaded.features) if part else loaded.features
    prepared = prepare_network(
        network_ground(scene.model, scene.site), lines, options, period=scene.period
    )
    # refused here, before the search: a trial that fails is only a failed trial
    begins, ends = _steps(scene.model)
    if begins is not None:
        edges = np.append(begins, ends[-1:])
        scored_window(prepared.options.state, scene.period, edges, ends.size)
    return ReadyNetwork(options, prepared, prepared.accuracy_m)


def score_network_target(ready: ReadyNetwork, model: Model, outputs: Outputs) -> Misfit:
    """Compare the streams of a trial with the mapped ones.

    A cell seeps above a share of the mean recharge, so the threshold is the one of this trial.

    Parameters
    ----------
    ready : ReadyNetwork
        Network target, from `calibration.targets.prepare_network_target`.
    model : Model
        Model of the trial.
    outputs : Outputs
        What the run of the trial gave, from `runs.score.outputs_of_store`.

    Returns
    -------
    Misfit
        The misfit on this target.
    """
    prepared = under_recharge(ready.prepared, model)
    bounds = None
    if outputs.starts is not None:
        bounds = np.column_stack([outputs.starts, outputs.ends]).astype(np.int64)
    release = np.asarray(outputs.field("groundwater_release"), dtype=float)
    found = score_release(prepared, release, bounds)
    cost = found.gap if ready.options.metric == "distance_gap" else found.mean
    return Misfit(
        cost,
        signed=found.signed if ready.options.metric == "distance_gap" else None,
        simulated=np.array([found.signed]),
        parts={k: v for k, v in found.components.items() if np.isscalar(v)}
        | {MEAN_RECHARGE: prepared.geometry.mean_recharge_m_s},
        log_likelihood=-0.5 * (found.signed / ready.accuracy) ** 2,
    )


# -- a water balance --------------------------------------------------------------------------------


class BalanceTarget(TargetOptions):
    """The water that leaves the soil against the discharge of a gauge, over whole years.

    Over several years what recharges the aquifer and what runs off end at the gauge, give or take
    the change of storage. Both are taken on the delineated catchment:

        Q = R A + Q_runoff        (m3/s)

    with R the mean recharge in m/s on the cells of the basin, A the catchment area in m2 and
    Q_runoff the land runoff in m3/s, also when streams or lakes route it. No solve is needed, so
    this fits the soil capacity before the aquifer. The value found absorbs the error of the rain
    and of the gauge.
    """

    ties = (rises("month_step", "year_step"),)

    kind: Literal["balance"] = "balance"
    observed: str = Field(
        "data.discharge", description="Record of the gauge that closes the water balance."
    )
    stations: list[str] | None = user(
        None,
        description="The gauge to close the balance on, when several were loaded.",
        unset="the only gauge loaded",
        examples=[["J7364010"]],
    )
    metric: Literal["mean_gap"] = expert(
        "mean_gap", description="Gap between the two means of the discharge, in m3/s."
    )
    accuracy: float | str | None = user(
        None,
        description="Standard error of the mean discharge, in m3/s or with its own unit.",
        unset="gauge_error of the mean discharge",
        examples=["0.05 m3/s"],
    )
    gauge_error: float = expert(
        0.05,
        gt=0,
        unit="-",
        description="Share of the mean discharge taken as its standard error when accuracy is "
        "unset: the usual error of a gauged volume.",
    )
    gauged_share: float = expert(
        0.9,
        gt=0,
        le=1,
        unit="-",
        description="Share of a calendar year the gauge has to cover for the year to count. A "
        "lower share keeps more years, with more gaps in them.",
    )
    month_step: float = dev(
        28.0,
        gt=0,
        unit="day",
        description="Usual step of a record from which one value stands for its whole calendar "
        "month. 28 days is the shortest month.",
    )
    year_step: float = dev(
        300.0,
        gt=0,
        unit="day",
        description="Usual step of a record from which one value stands for its whole calendar "
        "year.",
    )

    _no_check = model_validator(mode="after")(_refuse_check_period)


@dataclass(frozen=True)
class ReadyBalance:
    """The gauged discharge on the periods of the whole years it covers.

    Parameters
    ----------
    options : BalanceTarget
        Options of the target, from `[calibration.targets]`.
    observed : Observed
        Gauged discharge of each period in m3/s, NaN outside the years kept.
    seconds : np.ndarray
        Length of each period, in s.
    area : float
        Area of the delineated catchment, in m2.
    accuracy : float
        Standard error of the mean discharge, in m3/s.
    needs : frozenset[str]
        Fields the score reads.
    solves : bool, optional
        True when a trial needs the solver.
    size : int, optional
        Number of observations.
    """

    options: BalanceTarget
    observed: Observed
    seconds: np.ndarray  # length of each period
    area: float  # m2, the delineated catchment
    accuracy: float
    needs: frozenset[str] = frozenset()
    solves: bool = False
    size: int = 1

    def table(self) -> Any:
        """The one number to reach: the mean discharge over the years kept.

        Returns
        -------
        Any
            One row with the mean discharge over the years kept.
        """
        kept = np.isfinite(self.observed.values)
        mean = np.average(self.observed.values[kept], weights=self.seconds[kept])
        return _one_number("catchment", float(mean))


def prepare_balance(name: str, options: BalanceTarget, scene: Scene) -> ReadyBalance:
    """Keep the calendar years a gauge covers.

    A steady period is left out: it is solved under the mean of all periods, not under its own.

    Parameters
    ----------
    name : str
        Name of the target.
    options : BalanceTarget
        Options of the target, from `[calibration.targets]`.
    scene : Scene
        Model, site, records and days of the phase.

    Returns
    -------
    ReadyBalance
        The target, ready to score.

    Raises
    ------
    CalibrationError
        When there is not one gauge, no dated transient run or no covered year.
    """
    as_series = SeriesTarget(observed=options.observed, metric="rmse", stations=options.stations)
    records = _records(name, as_series, "discharge", scene)
    if len(records) != 1:
        raise CalibrationError(
            f"target {name}: a balance takes one gauge, name it with stations", code="E601"
        )
    _warn_of_another_water(name, scene)
    begins, ends = _steps(scene.model)
    if ends is None or np.all(scene.model.time.steady):
        raise CalibrationError(
            f"target {name}: a balance compares calendar years, give [run] start and end and "
            'regime = "transient" to its phase',
            code="E601",
        )
    series = _si_series(records[0], "discharge")
    observed = observed_on(begins, ends, "discharge", series, scene.period)
    values = np.where(scene.model.time.steady, np.nan, observed.values)
    seconds = (ends - begins).astype(np.int64).astype(float)
    middle = begins + (ends - begins) // 2
    years = middle.astype("datetime64[Y]")
    days = _gauged_days(series, options.month_step, options.year_step)
    period = np.minimum(np.searchsorted(ends, days, side="right"), ends.size - 1)
    inside = (days >= begins[0]) & (days < ends[-1]) & np.isfinite(values)[period]
    gauged = days[inside].astype("datetime64[Y]")
    kept = np.zeros(years.size, dtype=bool)
    for year in np.unique(years):
        first, after = (np.datetime64(y, "D") for y in (year, year + np.timedelta64(1, "Y")))
        whole = (after - first).astype(int)
        if np.count_nonzero(gauged == year) >= options.gauged_share * whole:
            kept |= years == year
    if not kept.any():
        raise CalibrationError(
            f"target {name}: the gauge covers no calendar year of the run at "
            f"{100 * options.gauged_share:g} %",
            code="E601",
        )
    values = np.where(kept, values, np.nan)
    accuracy = (
        read_si(options.accuracy, "discharge")
        if options.accuracy is not None
        else options.gauge_error * float(np.nanmean(values))
    )
    return ReadyBalance(
        options,
        Observed(values, observed.days, observed.step_days),
        seconds,
        float(scene.site.metadata["catch_area"]) * 1.0e6,
        accuracy,
    )


def _gauged_days(series: Any, month_step: float, year_step: float) -> np.ndarray:
    """The days the record of a gauge holds a value for.

    A value stands for the usual step of its record, and for its calendar month or year when the
    step is that long (`month_step` and `year_step` days).

    Parameters
    ----------
    series : Any
        Dated discharge series of the gauge. From `calibration.targets._si_series`.
    month_step : float
        Step in days from which a value stands for its calendar month. From
        `BalanceTarget.month_step`.
    year_step : float
        Step in days from which a value stands for its calendar year. From
        `BalanceTarget.year_step`.

    Returns
    -------
    np.ndarray
        Days the record holds a value for, datetime64.
    """
    import pandas as pd

    step = 1.0  # a lone reading has no step, it stands for its day
    if series.size > 1:
        step = float(np.median(np.diff(series.index.values)) / np.timedelta64(1, "D"))
    stamps = series.index[np.isfinite(series.to_numpy())]
    if step < month_step:
        first = stamps.normalize().values.astype("datetime64[D]")
        held = first[:, None] + np.arange(max(round(step), 1)).astype("timedelta64[D]")
        return np.unique(held)
    spans = stamps.to_period("M" if step < year_step else "Y")
    return np.unique(
        np.concatenate(
            [pd.date_range(span.start_time, span.end_time, freq="D").values for span in spans]
        ).astype("datetime64[D]")
    )


def score_balance(ready: ReadyBalance, model: Model, outputs: Outputs | None) -> Misfit:
    """The mean of recharge and runoff over the years kept, minus the one of the gauge.

    Parameters
    ----------
    ready : ReadyBalance
        Balance target, from `calibration.targets.prepare_balance`.
    model : Model
        Model of the trial.
    outputs : Outputs | None
        Not used, the balance needs no solve.

    Returns
    -------
    Misfit
        The misfit on this target.
    """
    inside = catchment_cells(model.descent)
    if inside is None:
        inside = (np.asarray(model.column.idomain) > 0).any(axis=0)
    area = np.asarray(model.grid.area) * inside
    water = np.asarray(model.recharge) @ (area / area.sum()) * ready.area
    if model.catchment_runoff is not None:
        water = water + model.catchment_runoff
    kept = np.isfinite(ready.observed.values)
    weights = ready.seconds[kept]
    signed = float(np.average((water - ready.observed.values)[kept], weights=weights))
    return Misfit(
        abs(signed),
        signed=signed,
        simulated=np.array([float(np.average(water[kept], weights=weights))]),
        log_likelihood=-0.5 * (signed / ready.accuracy) ** 2,
    )


# -- every target together --------------------------------------------------------------------------


@dataclass(frozen=True)
class Kind:
    """One kind of target: its options, what it gets ready, and its score.

    What `prepare` gives holds `options`, `accuracy` (SI), `needs` (the fields the score reads),
    `solves`, `size` and `table()`. It may hold `known_accuracy`, False when nobody measured it, and
    `doubts`, sentences on what is wrong with the measurements.

    Parameters
    ----------
    Options : type[TargetOptions]
        Options class of the kind.
    prepare : Callable[[str, Any, Scene], Any]
        Gets a target ready from its name, its options and the scene.
    score : Callable[[Any, Model, Any], Misfit]
        Scores what is ready from the Model and what it gave.
    has_unit : Callable[[str], bool]
        Given a metric, whether the cost is in the unit of the record.
    signed : Callable[[str], bool], optional
        Given a metric, whether the misfit is one signed number.
    says : Callable[[Any, str], str], optional
        Given the options and the words of the record, what is compared, for `hmp check`.
    """

    Options: type[TargetOptions]
    prepare: Callable[[str, Any, Scene], Any]
    score: Callable[[Any, Model, Any], Misfit]  # what is ready, the Model and what it gave
    has_unit: Callable[[str], bool]  # of its metric, whether the cost is in the unit of the record
    signed: Callable[[str], bool] = lambda metric: False  # whether the misfit is one signed number
    says: Callable[[Any, str], str] = lambda options, record: f"{options.metric} against {record}"


def _series_says(options: SeriesTarget, record: str) -> str:
    """What a series target compares, in words.

    Parameters
    ----------
    options : SeriesTarget
        Options of the target, from `[calibration.targets]`.
    record : str
        Words of the record. From `pipeline.compared.compared`.

    Returns
    -------
    str
        The metric, the variable and the record.
    """
    variable = options.variable
    if variable is None and isinstance(options.observed, str):
        variable = OBSERVED.get(options.observed[5:])
    at = f", stations {', '.join(options.stations)}" if options.stations else ""
    return f"{options.metric} of the simulated {variable or 'values'} against {record}{at}"


def _balance_says(options: BalanceTarget, record: str) -> str:
    """What a balance target compares, in words.

    Parameters
    ----------
    options : BalanceTarget
        Options of the target, from `[calibration.targets]`.
    record : str
        Words of the record. From `pipeline.compared.compared`.

    Returns
    -------
    str
        The two means, the record and the years kept.
    """
    at = f", stations {', '.join(options.stations)}" if options.stations else ""
    return (
        f"{options.metric} of the mean recharge and runoff against the mean of {record}{at}, over "
        f"the calendar years gauged at {100 * options.gauged_share:g} %"
    )


KINDS = {
    "series": Kind(
        SeriesTarget,
        prepare_series,
        score_series,
        lambda metric: metric_row(metric) is not None and not METRICS[metric].dimensionless,
        says=_series_says,
    ),
    "network": Kind(
        NetworkTarget,
        prepare_network_target,
        score_network_target,
        lambda metric: True,
        lambda metric: metric == "distance_gap",
        lambda options, record: f"{options.metric} of the simulated streams against {record}",
    ),
    "balance": Kind(
        BalanceTarget,
        prepare_balance,
        score_balance,
        lambda metric: True,
        lambda metric: True,
        _balance_says,
    ),
}
KINDS = with_plugins("calibration.evaluator", KINDS)
"""The kinds of target. A plugin adds a `Kind`, whose options carry `kind: Literal["<its name>"]`."""


def kind_of(table: Any) -> str:
    """The kind of a target table: the one it writes, else the one its other keys imply.

    Parameters
    ----------
    table : Any
        Target table of `[calibration.targets]`. Set in
        `calibration.options.CalibrationOptions._the_kind_of_each`.

    Returns
    -------
    str
        Name of the kind.
    """
    if not isinstance(table, Mapping):
        return "series"
    if "kind" in table:
        return str(table["kind"])
    if str(table.get("observed", "")).startswith("data.hydrography"):
        return "network"
    return "balance" if table.get("metric") == "mean_gap" else "series"


@dataclass(frozen=True)
class Ready:
    """The targets of a phase, ready to score its trials.

    Parameters
    ----------
    targets : dict[str, Any]
        Target name -> what its kind got ready.
    weights : dict[str, float]
        Target name -> share of the cost, their sum is one.
    scales : dict[str, float]
        Target name -> what its cost is divided by.
    """

    targets: dict[str, Any]  # name -> what its kind got ready
    weights: dict[str, float]  # shares of the cost, their sum is one
    scales: dict[str, float]  # what each cost is divided by

    @property
    def solves(self) -> bool:
        """Whether a trial needs the solver."""
        return any(target.solves for target in self.targets.values())

    @property
    def needs(self) -> frozenset[str]:
        """The fields a trial reads."""
        return frozenset().union(*(target.needs for target in self.targets.values()))

    @property
    def signed(self) -> bool:
        """Whether every target gives a signed misfit, which a bisection needs."""
        return all(is_signed(target.options) for target in self.targets.values())


def is_signed(options: TargetOptions) -> bool:
    """Whether the misfit of a target has a sign.

    Parameters
    ----------
    options : TargetOptions
        Options of a target. From `Ready.targets` or set in `calibration.targets.Ready.signed`.

    Returns
    -------
    bool
        True when the misfit is signed.
    """
    return KINDS[options.kind].signed(options.metric)


def prepare(
    targets: Mapping[str, TargetOptions],
    weights: Mapping[str, float],
    scene: Scene,
    phase: tuple[tuple | None, tuple | None] = (None, None),
) -> Ready:
    """Get the targets of a phase ready on the Model of the project.

    The days of a target are the ones of the phase, else its own, else the ones of the scene.
    `phase` holds the days compared and the days scored beside.

    Parameters
    ----------
    targets : Mapping[str, TargetOptions]
        Target name -> its options, from `[calibration.targets]`.
    weights : Mapping[str, float]
        Target name -> weight. Set in `pipeline.trial.prepare_case`.
    scene : Scene
        Model, site, records and default days of the phase. Set in `pipeline.trial.prepare_case`.
    phase : tuple[tuple | None, tuple | None], optional
        Days compared and days scored beside of the phase, None where it sets none. Set in
        `pipeline.trial.prepare_case`.

    Returns
    -------
    Ready
        The targets of the phase, ready to score.
    """
    ready = {}
    for name, target in targets.items():
        days = phase[0] or target.period or scene.period
        beside = phase[1] or target.check_period or scene.check_period
        ready[name] = KINDS[target.kind].prepare(
            name, target, replace(scene, period=days, check_period=beside)
        )
    total = sum(weights.values())
    scales = {
        name: one.accuracy
        if len(ready) > 1 and KINDS[one.options.kind].has_unit(one.options.metric)
        else 1.0
        for name, one in ready.items()
    }
    return Ready(ready, {name: weights[name] / total for name in ready}, scales)


def score(ready: Ready, model: Model, outputs: Outputs | None) -> Score:
    """The score of a trial: the weighted mean of the costs of its targets.

    Parameters
    ----------
    ready : Ready
        Targets of the phase, from `calibration.targets.prepare`.
    model : Model
        Model of the trial. From `Prepared.model`.
    outputs : Outputs | None
        What the run of the trial gave, from `runs.score.outputs_of_store`, None without a solve.

    Returns
    -------
    Score
        The score of the trial.
    """
    misfits = {
        name: KINDS[one.options.kind].score(one, model, outputs)
        for name, one in ready.targets.items()
    }
    cost = sum(
        ready.weights[name] * misfit.cost / ready.scales[name] for name, misfit in misfits.items()
    )
    signed = None
    if all(misfit.signed is not None for misfit in misfits.values()):
        signed = sum(
            ready.weights[name] * misfit.signed / ready.scales[name]
            for name, misfit in misfits.items()
        )
    likelihoods = [misfit.log_likelihood for misfit in misfits.values()]
    return Score(
        cost if math.isfinite(cost) else math.inf,
        signed,
        {name: misfit.cost for name, misfit in misfits.items()}
        | {f"{name}.{k}": v for name, misfit in misfits.items() for k, v in misfit.parts.items()},
        {name: misfit.simulated for name, misfit in misfits.items()},
        None if None in likelihoods else sum(likelihoods),
        {name: misfit.size for name, misfit in misfits.items() if misfit.size is not None}
        | {f"{name}.{k}": n for name, misfit in misfits.items() for k, n in misfit.sizes.items()},
    )


def score_rows(ready: Ready, parts: Mapping[str, float], sizes: Mapping[str, int]) -> Any:
    """The scores of a trial as rows of the table `metrics`, from the parts of its cost.

    `sizes` holds, for each part, the number of observations the model gave a value for.

    A target has one row for the days it was fitted on, one per station when it has several, and
    one for its `check_period`. The value is the metric itself, an NSE of 0.8 and not its cost.

    Parameters
    ----------
    ready : Ready
        Targets of the phase, from `calibration.targets.prepare`.
    parts : Mapping[str, float]
        Name of each part -> its cost. From `Score.parts`.
    sizes : Mapping[str, int]
        Name of each part -> number of observations the model gave a value for. From `Score.sizes`.

    Returns
    -------
    Any
        DataFrame with one row per scored part.
    """
    import pandas as pd

    def row(name: str, part: str, station: str, days: tuple | None) -> dict:
        """Build one row of the table `metrics`.

        Parameters
        ----------
        name : str
            Name of the target. Set in `calibration.targets.score_rows`.
        part : str
            Key of the part in `parts`. Set in `calibration.targets.score_rows`.
        station : str
            Station of the row.
        days : tuple | None
            First and last day scored, None when the row has no window. Set in
            `calibration.targets.score_rows`.

        Returns
        -------
        dict
            Row of the table.
        """
        target = ready.targets[name]
        metric, cost = target.options.metric, parts[part]
        checked = part == f"{name}.check"
        first, last = (None, None) if days is None else (pd.Timestamp(d).date() for d in days)
        return {
            "station_id": station,
            "variable": getattr(target, "variable", target.options.kind),
            "metric": metric,
            "value": cost_of(metric, cost) if metric in METRICS else cost,
            "window_name": f"{name} check" if checked else name,
            "window_role": "check" if checked else "calibration",
            "window_start": first,
            "window_end": last,
            "n_samples": sizes.get(part),
            "metric_rule_version": METRIC_RULE_VERSION,
        }

    rows = []
    for name, target in ready.targets.items():
        if name not in parts:
            continue
        if not isinstance(target, ReadySeries):
            rows.append(row(name, name, "catchment", None))
            continue
        stations = [place.name for place in target.places]
        whole = stations[0] if len(stations) == 1 else ALL_STATIONS
        rows.append(row(name, name, whole, target.period))
        if len(stations) > 1:
            rows += [row(name, f"{name}.{station}", station, target.period) for station in stations]
        if target.checked is not None:
            rows.append(row(name, f"{name}.check", whole, target.check_period))
    return pd.DataFrame(rows)
