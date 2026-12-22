"""The catchment as one linear reservoir (Maillet, 1905) on a one-cell mesh.

The whole catchment of area A is one cell that stores a water depth s [m], fed by the
recharge R [m/s] and drained with a time constant tau [s]:

    ds/dt = R - s / tau,    Q = A s / tau.

Over one period of length dt with a constant R the solution is exact,

    s(t + dt) = tau R + (s(t) - tau R) exp(-dt / tau),

and the depth the period releases is R dt - (s(t + dt) - s(t)), so mass closes to round-off.
The reservoir starts in equilibrium with the mean recharge of the run, s0 = tau R_mean, as
the solver defines it. The observable is the discharge Q [m3/s] and the storage s [m] of
each period, read from the `timeseries` table.

Two forcings on 25 daily periods, tau = 30 days, A = 1e6 m2:
`linear_reservoir_recession` storms 5 days at 5 mm/day then keeps 20 dry days; the mirror
`linear_reservoir_recharge_step` keeps 20 dry days then storms 5 days at 5 mm/day. Both are
the closed form above evaluated period by period; the solver integrates the same closed form,
so the errors sit at the round-off of the two evaluations and no order of convergence is
measured (order = None).

Reference: Maillet, E. (1905), Essais d'hydraulique souterraine et fluviale, Hermann.
The closed form is the one of the solver, so the case checks the forcing and the units; the RK4 check of the solver itself is `tests/validation/test_linear_reservoir_rk4.py`.
"""

from __future__ import annotations

import numpy as np

from hydromodpy.grid import Grid
from hydromodpy.model import Model
from hydromodpy.model.initial import HeadRule
from validation_cases.grid import Case, Comparison, Played
from validation_cases.measures import largest
from validation_cases.models import one_layer_model, stepped_time

DAY_S = 86400.0
AREA_M2 = 1.0e6  # catchment area, m2
SIDE_M = float(np.sqrt(AREA_M2))  # side of the one square cell at h, m
TAU_DAYS = 30.0  # recession time constant, day
NPER = 25  # daily periods
RAIN_DAYS, DRY_DAYS = 5, 20  # the storm and the dry days around it
RAIN_RATE_M_S = 5.0e-3 / DAY_S  # storm recharge, 5 mm/day in m/s

RECESSION_RAIN_M_S = np.concatenate([np.full(RAIN_DAYS, RAIN_RATE_M_S), np.zeros(DRY_DAYS)])
RECHARGE_STEP_RAIN_M_S = np.concatenate([np.zeros(DRY_DAYS), np.full(RAIN_DAYS, RAIN_RATE_M_S)])


def exact(
    rate_m_s: np.ndarray, durations_s: np.ndarray, tau_s: float, s0_m: float
) -> tuple[np.ndarray, np.ndarray]:
    """Stored [m] and released depth [m] at the end of each period, closed form of the ODE."""
    rate = np.asarray(rate_m_s, dtype=float)
    durations = np.asarray(durations_s, dtype=float)
    stored = np.empty(rate.size)
    released = np.empty(rate.size)
    depth = float(s0_m)
    for k in range(rate.size):
        after = tau_s * rate[k] + (depth - tau_s * rate[k]) * np.exp(-durations[k] / tau_s)
        stored[k] = after
        released[k] = rate[k] * durations[k] - (after - depth)
        depth = after
    return stored, released


def one_cell_grid(side_m: float) -> Grid:
    """One square cell of side `side_m` [m], the catchment engine of the lumped solver."""
    half = 0.5 * side_m
    vertices = np.array([[-half, -half], [half, -half], [half, half], [-half, half]])
    return Grid(
        vertices=vertices,
        cells=np.array([[0, 1, 2, 3]], dtype=np.int64),
        centres=np.array([[0.0, 0.0]]),
        engine="catchment",
        crs="EPSG:2154",
        center_kind="interior_point",
    )


def build_reservoir(h: float, mesh: str, rain_m_s: np.ndarray) -> Model:
    """One cell of side h [m] charged with the daily rates `rain_m_s` [m/s], 25 periods."""
    del mesh  # the reservoir solves one cell whatever the mesh label
    return one_layer_model(
        one_cell_grid(h),
        ground=1.0,
        bottom=0.0,
        K=1.0e-4,
        time=stepped_time(DAY_S, NPER),
        initial=HeadRule("custom", 0.0),
        recharge=np.asarray(rain_m_s, dtype=float)[:, None],
    )


def build_recession(h: float, mesh: str) -> Model:
    """The storm: 5 days at 5 mm/day, then 20 dry days."""
    return build_reservoir(h, mesh, RECESSION_RAIN_M_S)


def build_recharge_step(h: float, mesh: str) -> Model:
    """The mirror: 20 dry days, then a step to 5 mm/day for 5 days."""
    return build_reservoir(h, mesh, RECHARGE_STEP_RAIN_M_S)


def compare(played: Played, rate: np.ndarray) -> Comparison:
    """The gaps of the stored and released depths against the closed form under `rate` [m/s]."""
    series = played.tables["timeseries"]
    discharge = (
        series.loc[series["variable"] == "discharge"].sort_values("timestep")["value"].to_numpy()
    )
    storage = (
        series.loc[series["variable"] == "reservoir_storage"]
        .sort_values("timestep")["value"]
        .to_numpy()
    )
    # the reference reads the constants of the case, never the forcing of the run
    times = DAY_S * np.arange(1, NPER + 1)
    durations = np.full(NPER, DAY_S)
    tau_s = TAU_DAYS * DAY_S
    s0_m = tau_s * float(np.average(rate, weights=durations))  # the start state of the solver
    stored_exact, released_exact = exact(rate, durations, tau_s, s0_m)
    released = discharge * durations / AREA_M2  # m3/s to the released depth, m
    q_exact = released_exact * AREA_M2 / durations
    errors = {
        "stored_relative_gap": largest(np.abs(storage - stored_exact)) / largest(stored_exact),
        "released_relative_gap": largest(np.abs(released - released_exact))
        / largest(released_exact),
    }
    return Comparison(errors, times / DAY_S, q_exact, discharge, ("t (day)", "Q (m3/s)"))


def compare_recession(played: Played) -> Comparison:
    """The gaps under the storm then the dry days."""
    return compare(played, RECESSION_RAIN_M_S)


def compare_recharge_step(played: Played) -> Comparison:
    """The gaps under the dry days then the storm."""
    return compare(played, RECHARGE_STEP_RAIN_M_S)


# HydroModPy 2 asked for 1e-4 of the peak. The measure is the round-off of the two closed forms (0 on the storage, 1.4e-16 and 1.9e-16 on the released depth), so the
# limit is what a sum of a few hundred round-offs may reach on any machine.
LIMITS = {
    "linear_reservoir": {"stored_relative_gap": 1.0e-12, "released_relative_gap": 1.0e-12},
}

CASES = {
    "linear_reservoir_recession": Case(
        id="linear_reservoir_recession",
        title="One-cell reservoir, storm then 20 dry days",
        source="Maillet (1905)",
        needs=frozenset({"recharge", "head_rule"}),
        h=SIDE_M,
        primary="released_relative_gap",
        build=build_recession,
        compare=compare_recession,
        limits=LIMITS,
        order=None,
        why="the solver integrates the ODE in closed form on each period, so the error is the "
        "round-off of the two evaluations, not the mesh: no order is measured",
        options={"linear_reservoir": {"time_constant": "30 days"}},
    ),
    "linear_reservoir_recharge_step": Case(
        id="linear_reservoir_recharge_step",
        title="One-cell reservoir, 20 dry days then a 5 mm/day step",
        source="Maillet (1905)",
        needs=frozenset({"recharge", "head_rule"}),
        h=SIDE_M,
        primary="released_relative_gap",
        build=build_recharge_step,
        compare=compare_recharge_step,
        limits=LIMITS,
        order=None,
        why="the solver integrates the ODE in closed form on each period, so the error is the "
        "round-off of the two evaluations, not the mesh: no order is measured",
        options={"linear_reservoir": {"time_constant": "30 days"}},
    ),
}
