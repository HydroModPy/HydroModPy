"""Linear reservoir: the whole catchment as one cell, exact exponential between forcing steps.

The state is the depth of water on the cell (m). A piece of constant rate r advances by
s' = tau r + (s - tau r) exp(-dt / tau), so the mass closes by construction. A run whose
every period is steady closes on s = tau R and releases A R.

The native steps of the recharge are integrated as they are. A step that crosses a period
bound is cut in two pieces with the same rate, each owned by the period its end falls in.
`sim.native` is a dict: `tau` (s), `area` (m2), `s0` (m), `rate`, `dur` and `per` of each
piece, `lengths` and `steady` of each period, then after the run `stored` and `released`
of each piece and `frame`, one row per period.
"""

from __future__ import annotations

import time as clock_time

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from hydromodpy.call import Call, check_stop
from hydromodpy.errors import DataError, SolverError
from hydromodpy.model import Model
from hydromodpy.solvers import Sim, StepView
from hydromodpy.time import lengths as period_lengths
from hydromodpy.units import read_si

KIND = "flow"
REQUIRES = ()
SUPPORTS = frozenset({"recharge", "steady_start", "head_rule"})
MESHES = frozenset({"catchment"})
COLUMN = None
MUTABLE = frozenset()
WRITES = ("discharge", "reservoir_storage", "budgets")
STATION = "catchment"


class Options(BaseModel):
    """[solver.linear_reservoir]"""

    model_config = ConfigDict(extra="forbid")
    time_constant: float | str = Field(
        description="Time constant in days, or a text with its unit. No default: it belongs to the site.",
        json_schema_extra={"unit": "day", "calibrable": "log"},
    )


def tau_seconds(options: Options) -> float:
    """The time constant in seconds."""
    if isinstance(options.time_constant, str):
        tau = read_si(options.time_constant, "time")
    else:
        tau = float(options.time_constant) * 86400.0
    if tau <= 0:
        raise ValueError(
            f"[solver.linear_reservoir] time_constant must be > 0, got {options.time_constant}"
        )
    return tau


def advance(s, r, dt, tau):
    """Exact depth after one piece of constant rate."""
    return tau * r + (s - tau * r) * np.exp(-dt / tau)


def cut_on_periods(edges: np.ndarray, values: np.ndarray, lengths: np.ndarray, start) -> tuple:
    """Cut native steps on the period bounds: rate, duration and period of each piece."""
    edges = np.asarray(edges, dtype="datetime64[s]")
    if edges.size != values.size + 1:
        raise SolverError(
            f"the native recharge has {edges.size} step edges for {values.size} values, "
            "give one more edge than values",
            code="E405",
        )
    if np.min(values, initial=0.0) < 0:
        raise SolverError(
            f"the recharge goes negative at native step {int(np.argmin(values))}, "
            f"{float(np.min(values))!r} m/s: clip the series or name another solver",
            code="E405",
        )
    if not len(lengths):
        return (
            np.asarray(values, float),
            np.diff(edges.astype(np.int64)).astype(float),
            np.arange(values.size),
        )
    t = (edges - np.datetime64(start, "s")).astype(np.int64).astype(float)
    bounds = np.cumsum(lengths)
    cuts = np.unique(np.concatenate(([0.0], bounds)))
    rate, dur, per = [], [], []
    for a, b, r in zip(t[:-1], t[1:], values, strict=True):
        x = np.concatenate(([a], cuts[(cuts > a) & (cuts < b)], [b]))
        rate += [float(r)] * (len(x) - 1)
        dur += list(np.diff(x))
        per += list(np.minimum(np.searchsorted(bounds, x[1:], side="left"), len(bounds) - 1))
    return np.array(rate), np.array(dur), np.array(per, dtype=np.int64)


def build(model: Model, options: Options, call: Call, upstream=()) -> Sim:
    """Everything the run integrates, in memory."""
    if model.grid.n_cells != 1:
        raise SolverError(
            f"a linear reservoir solves one cell, the mesh has {model.grid.n_cells}: use the catchment mesh",
            code="E405",
        )
    lengths = period_lengths(model.time)
    if model.recharge_native is not None:
        n = model.recharge_native
        start = np.datetime64(model.time.start, "s")
        if n.rates.size == 0 or n.edges[0] > start:
            # MODFLOW fills a period with no sample, a reservoir would integrate nothing there
            raise DataError(
                f"the recharge record does not cover the run start {start}, "
                "extend the record or move [simulation.time] start_datetime",
                code="E206",
            )
        rate, dur, per = cut_on_periods(n.edges, n.rates, lengths, model.time.start)
        r, d, _ = cut_on_periods(n.edges, n.rates, np.array([]), model.time.start)
        mean_rate = float(np.sum(r * d) / np.sum(d))
    else:
        rate, dur, per = model.recharge[:, 0].copy(), lengths, np.arange(lengths.size)
        mean_rate = float(np.average(rate, weights=dur))
    tau = tau_seconds(options)
    native = {
        "tau": tau,
        "area": float(model.grid.area.sum()),
        "s0": mean_rate * tau,
        "rate": rate,
        "dur": dur,
        "per": per,
        "lengths": lengths,
        "steady": np.asarray(model.time.steady, bool),
    }
    return Sim(model=model, options=options, call=call, solver=__name__, native=native)


def integrate(
    native: dict, call: Call | None = None, on_step=None
) -> tuple[np.ndarray, np.ndarray]:
    """Depth at the end of each piece and depth each piece releases."""
    rate, dur, tau = native["rate"], native["dur"], native["tau"]
    if native["steady"].size and native["steady"].all():
        return tau * rate, rate * dur
    s, out, released = native["s0"], np.empty(rate.size), np.empty(rate.size)
    elapsed = 0.0
    limit = None if call is None or call.bounds.seconds is None else float(call.bounds.seconds)
    started = clock_time.monotonic()
    for i in range(rate.size):
        if call is not None:
            check_stop(call)
        if limit is not None and clock_time.monotonic() - started > limit:
            raise SolverError(
                f"the linear reservoir ran over {limit} s, raise the seconds of the call",
                code="E402",
            )
        new = advance(s, rate[i], dur[i], tau)
        out[i], released[i], s = new, rate[i] * dur[i] - (new - s), new
        elapsed += dur[i]
        if on_step is not None:
            on_step(
                StepView(
                    time=elapsed,
                    dt=dur[i],
                    iteration=0,
                    head=out[i : i + 1],
                    residual=None,
                    native=native,
                )
            )
    return out, released


def run(sim: Sim, on_step=None) -> Sim:
    """Integrate, then reduce the pieces to one row per period and check the mass."""
    import pandas as pd

    n = sim.native
    stored, released = integrate(n, sim.call, on_step)
    nper, per = n["lengths"].size, n["per"]
    received = np.bincount(per, n["rate"] * n["dur"], nper)
    lost = np.bincount(per, released, nper)
    last = np.full(nper, -1)
    np.maximum.at(last, per, np.arange(per.size))
    n["stored"], n["released"] = stored, released
    n["frame"] = pd.DataFrame(
        {
            "recharge_m_s": received / n["lengths"],
            "discharge_m3_s": lost * n["area"] / n["lengths"],
            "reservoir_storage_m": stored[last],
        }
    )
    gap = (n["s0"] + np.sum(n["rate"] * n["dur"]) - (released.sum() + stored[-1])) * n["area"]
    scale = max(abs(np.sum(n["rate"] * n["dur"]) * n["area"]), abs(n["s0"] * n["area"]))
    n["metrics"] = {
        "water_budget_percent_discrepancy": 100.0 * gap / scale if scale else 0.0,
        "reservoir_mass_closed_m3": gap,
    }
    return sim


def read(sim: Sim, store, keep=None) -> None:
    """Two series at the catchment station and three budget terms per period, MODFLOW sign."""
    import pandas as pd

    from hydromodpy.time import ends_epoch_s

    n, f, a = sim.native, sim.native["frame"], sim.native["area"]
    time = sim.model.time
    store.write_time(ends_epoch_s(time))
    stamps = pd.to_datetime(ends_epoch_s(time), unit="s", utc=True)
    steps = np.arange(len(f), dtype=np.int64)
    series = [
        pd.DataFrame(
            {
                "variable": "discharge",
                "timestep": steps,
                "time": stamps,
                "value": f["discharge_m3_s"],
                "unit": "m3 s-1",
            }
        ),
        pd.DataFrame(
            {
                "variable": "reservoir_storage",
                "timestep": steps,
                "time": stamps,
                "value": f["reservoir_storage_m"],
                "unit": "m",
            }
        ),
    ]
    store.write_table(
        "timeseries",
        pd.concat(series, ignore_index=True).assign(
            station_id=STATION, source="simulated", component=None
        ),
    )
    previous = np.concatenate(([n["s0"]], f["reservoir_storage_m"].to_numpy()[:-1]))
    storage_rate = (f["reservoir_storage_m"].to_numpy() - previous) * a / n["lengths"]
    rows = []
    for t in range(len(f)):
        rows.append((t, "recharge", f["recharge_m_s"].iloc[t] * a, 0.0))
        rows.append((t, "drain", 0.0, f["discharge_m3_s"].iloc[t]))
        rows.append((t, "storage", max(-storage_rate[t], 0.0), max(storage_rate[t], 0.0)))
    budgets = pd.DataFrame(rows, columns=["timestep", "component", "flux_in", "flux_out"])
    store.write_table("budgets", budgets.assign(zone_id="domain", unit="m3 s-1"))
    names = list(n["metrics"])
    metrics = pd.DataFrame({"metric": names, "value": [float(n["metrics"][k]) for k in names]})
    # station_id is the process of the run, which the record of the run knows, not the solver
    metrics = metrics.assign(station_id=None, variable="runtime")
    store.write_table("metrics", metrics)


def observe(sim: Sim, requests, times=None) -> dict:
    """Discharge and storage on the domain or on its one cell (0, 0, 0)."""
    col = {"discharge": "discharge_m3_s", "reservoir_storage": "reservoir_storage_m"}
    out = {}
    for q in requests:
        if q.support not in ("domain", "cell") or (
            q.support == "cell" and tuple(q.cell) != (0, 0, 0)
        ):
            raise LookupError(
                f"the reservoir serves the domain or cell (0, 0, 0), not {q.support} {q.cell}"
            )
        if q.name not in col:
            raise LookupError(
                f"the reservoir does not produce {q.name}: no head, lake, reach or release flux"
            )
        out[q.id] = sim.native["frame"][col[q.name]]
    return out
