"""What varies in time in a Model, and the two ways to change it as a whole.

A Model holds each forcing as an array whose first axis is the stress period: recharge, evaporation,
wells, fixed heads, lakes, streams, and the drains when their conductance moves. `over_periods`
applies one operation to all of them, so the list of what varies is written once. What it does not
know is refused: a field of the Model in neither list, a boundary that does not say what varies in it.
Two callers:
`initial.steady_forcing` takes the mean over the run, and `window_of` keeps the periods of one window.

A long run may be cut in windows, each one started from the end of the one before. The Model is built
once for the whole run, so the soil balance and the records do not know the cut, and a window gives
the numbers of the run in one piece. A cut inside a stress period would change them, so it is refused.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from typing import TYPE_CHECKING

import numpy as np
import pandas as pd

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.model.boundaries import Drain
from hydromodpy.time import TimeAxis, parse_step

if TYPE_CHECKING:
    from hydromodpy.model.model import Model

Rows = Callable[[np.ndarray], np.ndarray]
"""An operation on the first axis of an array, (nper, ...) to (any, ...)."""

STILL = frozenset(
    "grid column ground K K33 K22 angles Sy Ss K_over_Kv thickness params "
    "recharge_native initial barriers lake_bed transfers descent".split()
)
"""The fields of the Model that hold no value per stress period. `over_periods` changes the others."""


def varying(boundary: object) -> tuple[str, ...]:
    """The fields of a boundary whose first axis is the stress period, as its class declares them.

    Parameters
    ----------
    boundary : object
        Boundary of the Model. From `Model.boundaries`.

    Returns
    -------
    tuple[str, ...]
        Names of the fields, empty when nothing varies.

    Raises
    ------
    SolverError
        When the class does not say it, or leaves a table of rows out (E405).
    """
    kind = type(boundary)
    names = getattr(kind, "per_period", None)
    if names is None:
        raise SolverError(
            f"the boundary {kind.__name__} does not say what varies in time: write "
            'per_period: ClassVar = ("head",) in the class, with the fields that hold one row per '
            "period, or () when none does",
            code="E405",
        )
    tables = [
        f.name for f in dataclasses.fields(boundary) if np.ndim(getattr(boundary, f.name)) > 1
    ]
    if missed := sorted(set(tables) - set(names)):
        raise SolverError(
            f"the boundary {kind.__name__} holds a table in {', '.join(missed)} that its "
            "per_period leaves out: add it there, or give one value per cell",
            code="E405",
        )
    return tuple(names)


def over_periods(
    model: Model, time: TimeAxis, rates: Rows, heads: Rows, drain: Callable[[Drain], Drain]
) -> Model:
    """The Model on another time axis: `rates` changes each flux, `heads` each boundary.

    Parameters
    ----------
    model : Model
        Model of the whole run. From `Sim.model` or set in `pipeline.run.model_to_solve`.
    time : TimeAxis
        Time axis of the returned Model. From `model.initial._steady_axis` or set in
        `model.periods.window_of`.
    rates : Rows
        Operation on the first axis of each flux array, (nper, ...) to (any, ...).
    heads : Rows
        Operation on the first axis of what varies in each boundary but the drains.
    drain : Callable[[Drain], Drain]
        Operation that returns each `Drain` boundary on the new periods.

    Returns
    -------
    Model
        Copy of the Model on the new time axis.

    Raises
    ------
    SolverError
        When a field of the Model or a boundary is not known here (E405).
    """

    def maybe(values: np.ndarray | None) -> np.ndarray | None:
        """Apply `rates` to an array, or keep None.

        Parameters
        ----------
        values : np.ndarray | None
            Forcing with the stress period on its first axis, or None when the Model has none.

        Returns
        -------
        np.ndarray | None
            Result of `rates`, or None.
        """
        return None if values is None else rates(values)

    evaporation = model.evaporation
    if evaporation is not None:
        evaporation = dataclasses.replace(evaporation, rate=rates(evaporation.rate))
    boundaries = tuple(
        drain(b)
        if isinstance(b, Drain)
        else dataclasses.replace(b, **{name: heads(getattr(b, name)) for name in varying(b)})
        for b in model.boundaries
    )
    lakes = tuple(
        dataclasses.replace(
            lake,
            forcings={name: rates(values) for name, values in lake.forcings.items()},
            band_runoff_rate=maybe(lake.band_runoff_rate),
        )
        for lake in model.lakes
    )
    moving = ("inflow", "runoff", "rainfall", "evaporation", "diversion_flow")
    rivers = tuple(
        dataclasses.replace(net, **{name: maybe(getattr(net, name)) for name in moving})
        for net in model.rivers
    )
    changes = dict(
        time=time,
        recharge=maybe(model.recharge),
        recharge_deficit=maybe(model.recharge_deficit),
        evaporation=evaporation,
        etp=maybe(model.etp),
        runoff=maybe(model.runoff),
        catchment_runoff=maybe(model.catchment_runoff),
        boundaries=boundaries,
        wells=tuple(dataclasses.replace(well, rate=rates(well.rate)) for well in model.wells),
        lakes=lakes,
        rivers=rivers,
    )
    if unknown := {f.name for f in dataclasses.fields(model)} - STILL - changes.keys():
        raise SolverError(
            f"the field {', '.join(sorted(unknown))} of the Model is not known here: change it in "
            "over_periods when it varies in time, or add it to STILL (model/periods.py)",
            code="E405",
        )
    return dataclasses.replace(model, **changes)


def windows(time: TimeAxis, length: str) -> list[slice]:
    """The stress periods of each window of a calendar `length`, the last one maybe shorter.

    A window ends where a period does, `start + k * length`; another edge is refused (E101).

    Parameters
    ----------
    time : TimeAxis
        Stress periods of the whole run. From `pipeline.prepare.time_of`.
    length : str
        Calendar length of a window, such as `1 year`, from `[run] chunk`.

    Returns
    -------
    list[slice]
        Slice of stress period indices of each window.

    Raises
    ------
    ConfigError
        When a window edge falls inside a stress period (E101).
    """
    count, unit = parse_step(length)
    first, last = pd.Timestamp(time.start), pd.Timestamp(time.ends[-1])
    cuts, begin, k = [], 0, 1
    while begin < time.ends.size:
        edge = min(first + pd.DateOffset(**{f"{unit}s": count * k}), last)
        stop = int(np.searchsorted(time.ends, np.datetime64(edge, "s"), side="left"))
        if time.ends[stop] != np.datetime64(edge, "s"):
            raise ConfigError(
                f"[run] chunk = {length!r} cuts a period at {edge:%Y-%m-%d %H:%M}, the period ends "
                f"on {time.ends[stop]}: give a whole number of steps",
                code="E101",
            )
        cuts.append(slice(begin, stop + 1))
        begin, k = stop + 1, k + 1
    return cuts


def window_of(model: Model, periods: slice) -> Model:
    """The Model of the stress periods of one window. Its first head is still the one of the run.

    Parameters
    ----------
    model : Model
        Model of the whole run. From `Sim.model` or set in `pipeline.run.model_to_solve`.
    periods : slice
        Stress periods of the window.

    Returns
    -------
    Model
        Model restricted to these periods, on its own time axis.
    """
    time = model.time

    def kept(values: np.ndarray) -> np.ndarray:
        """Keep the rows of the periods of the window.

        Parameters
        ----------
        values : np.ndarray
            Array with the stress period on its first axis, or one row that stands for every period.

        Returns
        -------
        np.ndarray
            Rows of the window, or the single row unchanged.
        """
        rows = np.asarray(values)
        # one row stands for every period, a drain or a level that never moves
        return rows if rows.shape[0] == 1 else rows[periods]

    def drain(one: Drain) -> Drain:
        """Restrict a drain to the periods of the window.

        Parameters
        ----------
        one : Drain
            Drain of the Model of the whole run.

        Returns
        -------
        Drain
            Drain with the conductance rows in force in the window, its `periods` counted from the
            window start.
        """
        if one.periods is None:
            still = np.ndim(one.conductance) == 1
            return one if still else dataclasses.replace(one, conductance=kept(one.conductance))
        begins = np.asarray(one.periods, dtype=np.int64)
        in_force = int(np.searchsorted(begins, periods.start, side="right")) - 1
        rows = [in_force, *np.flatnonzero((begins > periods.start) & (begins < periods.stop))]
        return dataclasses.replace(
            one,
            conductance=np.asarray(one.conductance)[rows],
            periods=np.maximum(begins[rows] - periods.start, 0),
        )

    begin = time.start if periods.start == 0 else time.ends[periods.start - 1]
    axis = TimeAxis(
        start=begin,
        ends=time.ends[periods],
        steady=time.steady[periods],
        nstp=time.nstp[periods],
        tsmult=time.tsmult[periods],
        dated=time.dated,
    )
    return over_periods(model, axis, kept, kept, drain)
