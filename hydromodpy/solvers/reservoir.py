"""The catchment as one linear reservoir (Maillet, 1905), integrated exactly.

The catchment of area A (m2) stores a water depth s (m) over that area, fed by the recharge
R (m/s) and drained with a time constant tau (s):

    ds/dt = R - s / tau,    Q = A s / tau

Over an interval of length dt with a constant R the solution is exact,

    s(t + dt) = tau R + (s(t) - tau R) exp(-dt / tau)

and the released depth is R dt - (s(t + dt) - s(t)), so mass closes to round-off. The
reservoir starts in equilibrium with the mean recharge, s0 = tau R_mean. When every period
is steady, each sits at its own equilibrium s = tau R and Q = A R.

A native recharge record is integrated on its own steps, cut at the period boundaries, as long
as the recharge of the Model is the one built from it. A changed recharge is integrated instead. When
every period is steady, only its mean over each period counts, and no water is stored.
`sim.native` holds `tau`, `area`, `s0`, the pieces `rate` (m/s), `dur` (s) and `per` (period
index), the period `lengths` and `steady`, then after `run` `stored`, `released` (m), the
period `frame` and the `metrics`.

Reference: Maillet, E. (1905), Essais d'hydraulique souterraine et fluviale, Hermann.
"""

from __future__ import annotations

import time
from typing import Literal

import numpy as np

from hydromodpy.call import Call, check_stop
from hydromodpy.errors import ConfigError, DataError, SolverError
from hydromodpy.model import Model
from hydromodpy.model.recharge import native_pieces
from hydromodpy.options import Options as OptionsBase
from hydromodpy.options import expert, user
from hydromodpy.solvers import Sim, StepView, time_limit
from hydromodpy.solvers.transport import Duration
from hydromodpy.time import ends_epoch_s
from hydromodpy.time import lengths as period_lengths

KIND = "flow"
REQUIRES = ()
SUPPORTS = frozenset({"recharge", "steady_start", "head_rule"})
BOUNDARY_TYPES = ()
MESHES = frozenset({"catchment"})
COLUMN = None
MUTABLE = frozenset()
WRITES = ("discharge", "reservoir_storage", "budgets", "checks")
BINARIES = ()

STATION = "catchment"
"""Station of the simulated series."""

# --- the options ------------------------------------------------------------------------------


class Options(OptionsBase):
    """[solver] with name = "linear_reservoir": the time constant of the recession."""

    name: Literal["linear_reservoir"] = "linear_reservoir"
    time_constant: Duration = user(
        examples=["30 days"],
        description="Time after which the discharge without recharge is divided by 2.7. A longer one "
        "holds the low flows up and flattens the floods.",
        fit="log",
    )
    time_limit: Duration | None = expert(
        None,
        gt=0,
        unset="the seconds of the call",
        examples=["2 h"],
        description="Longest time one solve may take; never above the seconds of the call.",
    )


def advance(depth: float, rate: float, dt: float, tau: float) -> float:
    """Depth (m) after `dt` seconds at a constant recharge `rate` (m/s).

    Parameters
    ----------
    depth : float
        Stored water depth at the start, in m. Set in `solvers.reservoir.integrate`.
    rate : float
        Constant recharge over the interval, in m/s. Set in `solvers.reservoir.integrate`.
    dt : float
        Length of the interval, in s. Set in `solvers.reservoir.integrate`.
    tau : float
        Time constant of the reservoir, in s. From `Sim.native`.

    Returns
    -------
    float
        Stored depth at the end, in m.
    """
    return float(tau * rate + (depth - tau * rate) * np.exp(-dt / tau))


def tau_seconds(options: Options) -> float:
    """Time constant (s), from the text of [solver] time_constant, e.g. "30 days".

    Parameters
    ----------
    options : Options
        Options of the reservoir, from `[solver]`.

    Returns
    -------
    float
        Time constant in s.

    Raises
    ------
    ConfigError
        When the time constant is not positive.
    """
    tau = float(options.time_constant)
    if tau <= 0.0:
        raise ConfigError(
            f'[solver] time_constant must be positive, got {tau:g} s, write one such as "30 days"',
            code="E101",
        )
    return tau


def cut_on_periods(
    edges: np.ndarray, values: np.ndarray, lengths: np.ndarray, start
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Refuse a record the reservoir cannot read, then cut it at the period boundaries.

    `edges` are the step bounds as dates, one more than the `values` in m/s. Returns the
    (rate, duration, period) of each piece, the uncut steps when `lengths` is empty.

    Parameters
    ----------
    edges : np.ndarray
        Bounds of the native recharge steps as dates, one more than `values`. Set in
        `solvers.reservoir.build`.
    values : np.ndarray
        Recharge of each native step, in m/s. Set in `solvers.reservoir.build`.
    lengths : np.ndarray
        Length of each period in s, empty to keep the native steps. From `time.lengths`.
    start : np.datetime64
        Start of the run. From `TimeAxis.start`.

    Returns
    -------
    rate : np.ndarray
        Recharge of each piece, in m/s.
    duration : np.ndarray
        Length of each piece, in s.
    period : np.ndarray
        Period index of each piece.

    Raises
    ------
    SolverError
        When there is not one more edge than values or a recharge is negative.
    """
    edges = np.asarray(edges, dtype="datetime64[s]")
    if edges.size != values.size + 1:
        raise SolverError(
            f"the native recharge has {edges.size} step edges for {values.size} values; "
            "give one more edge than values",
            code="E405",
        )
    if np.min(values, initial=0.0) < 0.0:
        step = int(np.argmin(values))
        raise SolverError(
            f"the recharge is negative at native step {step} ({float(values[step])!r} m/s); "
            "clip the series or choose another solver",
            code="E405",
        )
    return native_pieces(edges, values, lengths, start)


def integrate(
    rate: np.ndarray,
    durations: np.ndarray,
    tau: float,
    s0: float,
    *,
    call: Call | None = None,
    on_step=None,
    limit: float | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Stored and released depth (m) at the end of each interval of constant recharge.

    `limit` bounds the wall clock of the loop, in s; the stop flag of the call is checked too.

    Parameters
    ----------
    rate : np.ndarray
        Recharge of each interval, in m/s. From `Sim.native`.
    durations : np.ndarray
        Length of each interval, in s. From `Sim.native`.
    tau : float
        Time constant in s, from `solvers.reservoir.tau_seconds`.
    s0 : float
        Stored depth at the start, in m. From `Sim.native`.
    call : Call | None, optional
        Bounds and stop flag of this run, None to check no stop. From `Sim.call`.
    on_step : Callable | None, optional
        Function given a `StepView` after each interval, None for none.
    limit : float | None, optional
        Wall clock time the loop may take, in s, None for no limit. From `solvers.time_limit`.

    Returns
    -------
    stored : np.ndarray
        Stored depth at the end of each interval, in m.
    released : np.ndarray
        Released depth over each interval, in m.

    Raises
    ------
    SolverError
        When the loop runs past `limit`.
    """
    stored = np.empty(rate.size)
    released = np.empty(rate.size)
    started = time.monotonic()
    depth, elapsed = float(s0), 0.0
    for i, (recharge, dt) in enumerate(zip(rate, durations, strict=True)):
        if call is not None:
            check_stop(call)
        if limit is not None and time.monotonic() - started > limit:
            raise SolverError(
                f"linear_reservoir ran past its {limit:g} s limit; raise [solver] time_limit "
                "or the seconds of the call",
                code="E402",
            )
        after = advance(depth, float(recharge), float(dt), tau)
        stored[i] = after
        released[i] = recharge * dt - (after - depth)
        depth, elapsed = after, elapsed + float(dt)
        if on_step is not None:
            on_step(
                StepView(
                    time=elapsed,
                    dt=float(dt),
                    iteration=0,
                    head=stored[i : i + 1],
                    residual=None,
                    native=None,
                )
            )
    return stored, released


def build(model: Model, options: Options, call: Call, upstream=()) -> Sim:
    """Lay out the recharge pieces of a one-cell catchment model.

    Parameters
    ----------
    model : Model
        Model of a one-cell catchment with a recharge.
    options : Options
        Options of the reservoir, from `[solver]`.
    call : Call
        Bounds and stop flag of this run.
    upstream : tuple, optional
        Not used.

    Returns
    -------
    Sim
        Sim holding the recharge pieces, the area, the time constant and the initial storage.

    Raises
    ------
    DataError
        When the native recharge record does not cover the start of the run.
    SolverError
        When the mesh has more than one cell, the Model has no recharge or a recharge is negative.
    """
    del upstream
    if model.grid.n_cells != 1:
        raise SolverError(
            f"a linear reservoir solves one cell, got {model.grid.n_cells}; use the catchment mesh",
            code="E405",
        )
    if model.recharge is None:
        raise SolverError(
            "the linear reservoir needs a recharge, set [model] recharge", code="E405"
        )
    lengths = period_lengths(model.time)
    record = model.recharge_native
    if record is not None and record.periods is not None:
        if not np.array_equal(record.periods, model.recharge):
            record = None
    if record is not None:
        start = np.datetime64(model.time.start, "s")
        if record.rates.size == 0 or record.edges[0] > start:
            raise DataError(
                f"the recharge record does not cover the run start {start}; "
                "extend the record or move [run] start",
                code="E206",
            )
        rate, dur, per = cut_on_periods(record.edges, record.rates, lengths, model.time.start)
        steps = np.diff(record.edges.astype("datetime64[s]").astype(np.int64))
        mean_rate = np.average(record.rates, weights=steps)
    else:
        rate, dur, per = model.recharge[:, 0].copy(), lengths, np.arange(lengths.size)
        mean_rate = np.average(rate, weights=dur)
    if np.all(model.time.steady):
        rate = np.bincount(per, weights=rate * dur, minlength=lengths.size) / lengths
        dur, per = lengths, np.arange(lengths.size)
    tau = tau_seconds(options)
    native = {
        "tau": tau,
        "area": float(model.grid.area.sum()),
        "s0": float(mean_rate) * tau,
        "rate": rate,
        "dur": dur,
        "per": per,
        "lengths": lengths,
        "steady": np.asarray(model.time.steady, dtype=bool),
    }
    return Sim(model=model, options=options, call=call, solver=__name__, native=native)


def run(sim: Sim, on_step=None) -> Sim:
    """Integrate the reservoir, sum it per period and measure the mass closure.

    Parameters
    ----------
    sim : Sim
        Built reservoir, from `solvers.reservoir.build`.
    on_step : Callable | None, optional
        Function given a `StepView` after each interval, not called in a fully steady run.

    Returns
    -------
    Sim
        The same Sim, with its series and mass closure in `native`.
    """
    import pandas as pd

    nat = sim.native
    tau, rate, dur, per = nat["tau"], nat["rate"], nat["dur"], nat["per"]
    if np.all(nat["steady"]):
        stored, released = tau * rate, rate * dur
    else:
        limit = time_limit(sim.options, sim.call)
        stored, released = integrate(
            rate, dur, tau, nat["s0"], call=sim.call, on_step=on_step, limit=limit
        )
    nper = nat["lengths"].size
    received = np.bincount(per, weights=rate * dur, minlength=nper)
    lost = np.bincount(per, weights=released, minlength=nper)
    last_piece = np.searchsorted(per, np.arange(nper), side="right") - 1
    nat["stored"], nat["released"] = stored, released
    nat["frame"] = pd.DataFrame(
        {
            "recharge_m_s": received / nat["lengths"],
            "discharge_m3_s": lost * nat["area"] / nat["lengths"],
            "reservoir_storage_m": stored[last_piece],
        }
    )
    inflow = float(np.sum(rate * dur))
    start = 0.0 if np.all(nat["steady"]) else nat["s0"]
    end = 0.0 if np.all(nat["steady"]) else float(stored[-1])
    gap = (start + inflow - (float(released.sum()) + end)) * nat["area"]
    scale = max(inflow, nat["s0"]) * nat["area"]
    nat["metrics"] = {
        "water_budget_percent_discrepancy": 100.0 * gap / scale if scale else 0.0,
        "reservoir_mass_closed_m3": gap,
    }
    return sim


def read(sim: Sim, store, keep=None) -> None:
    """Write the discharge and storage series, the period budgets and the closure checks.

    Parameters
    ----------
    sim : Sim
        Solved reservoir, from `solvers.reservoir.run`.
    store : Store
        Store of the run that receives the results.
    keep : frozenset[str] | None, optional
        Not used.
    """
    del keep
    import pandas as pd

    nat, frame, area = sim.native, sim.native["frame"], sim.native["area"]
    stamps_epoch = ends_epoch_s(sim.model.time)
    start_s = int(sim.model.time.start.astype("datetime64[s]").astype(np.int64))
    starts_s = (
        np.concatenate([[start_s], stamps_epoch[:-1]])
        if stamps_epoch.size
        else np.zeros(0, dtype=np.int64)
    )
    bounds_s = (
        np.column_stack([starts_s, stamps_epoch])
        if stamps_epoch.size
        else np.zeros((0, 2), dtype=np.int64)
    )
    steady = np.asarray(sim.model.time.steady, dtype=np.int8)[: stamps_epoch.size]
    store.write_time(stamps_epoch, bounds_s, steady, dated=sim.model.time.dated)
    stamps = pd.to_datetime(stamps_epoch, unit="s", utc=True)
    steps = np.arange(len(frame), dtype=np.int64)
    series = pd.concat(
        [
            pd.DataFrame(
                {
                    "variable": var,
                    "timestep": steps,
                    "time": stamps,
                    "value": frame[col],
                    "unit": unit,
                }
            )
            for var, col, unit in (
                ("discharge", "discharge_m3_s", "m3 s-1"),
                ("reservoir_storage", "reservoir_storage_m", "m"),
            )
        ],
        ignore_index=True,
    )
    store.write_table(
        "timeseries", series.assign(station_id=STATION, source="simulated", component=None)
    )

    storage = frame["reservoir_storage_m"].to_numpy()
    prev = np.concatenate(([nat["s0"]], storage[:-1]))
    storage_rate = (storage - prev) * area / nat["lengths"]
    if np.all(nat["steady"]):
        storage_rate = np.zeros_like(storage)  # each period is an equilibrium of its own
    rows = []
    for t in range(len(frame)):
        rows.append((t, "budget_recharge", float(frame["recharge_m_s"].iloc[t]) * area, 0.0))
        rows.append((t, "budget_drain", 0.0, float(frame["discharge_m3_s"].iloc[t])))
        rows.append(
            (
                t,
                "budget_storage",
                max(-float(storage_rate[t]), 0.0),
                max(float(storage_rate[t]), 0.0),
            )
        )
    budgets = pd.DataFrame(rows, columns=["timestep", "term", "flux_in", "flux_out"])
    store.write_table("budgets", budgets.assign(zone_id="domain", unit="m3 s-1"))

    units = {"water_budget_percent_discrepancy": "%", "reservoir_mass_closed_m3": "m3"}
    checks = pd.DataFrame(
        [("linear_reservoir", k, float(v), units.get(k, "1")) for k, v in nat["metrics"].items()],
        columns=["solver", "name", "value", "unit"],
    )
    store.write_table("checks", checks)


def observe(sim: Sim, requests) -> dict[str, np.ndarray]:
    """Discharge (m3/s) or storage depth (m) of the catchment, per period.

    Parameters
    ----------
    sim : Sim
        Solved reservoir, from `solvers.reservoir.run`.
    requests : Iterable[Request]
        Quantities asked, on the domain or on cell (0, 0, 0).

    Returns
    -------
    dict[str, np.ndarray]
        Series of each request by its id, discharge in m3/s and storage depth in m.

    Raises
    ------
    LookupError
        When a support or a name is not served.
    """
    columns = {
        "discharge": "discharge_m3_s",
        "reservoir_storage": "reservoir_storage_m",
    }
    out: dict[str, np.ndarray] = {}
    for q in requests:
        if q.support not in ("domain", "cell") or (
            q.support == "cell" and tuple(q.cell) != (0, 0, 0)
        ):
            raise LookupError(
                f"linear_reservoir serves domain or cell (0, 0, 0), got {q.support} {q.cell}"
            )
        if q.name not in columns:
            raise LookupError(
                f"linear_reservoir serves discharge and reservoir_storage, not {q.name!r}"
            )
        series = sim.native["frame"][columns[q.name]].to_numpy(dtype=float)
        if q.times == "last":
            series = series[-1:]
        elif q.times != "all":
            series = series[np.asarray(list(q.times), dtype=int)]
        out[q.id] = series
    return out
