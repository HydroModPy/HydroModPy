"""Recession of a horizontal unconfined strip drained on one side, after Brutsaert and Nieber (1977).

A strip of length L and width W lies on a horizontal substratum, with a no-flow divide at
x = 0 and a fixed-head outlet on the east side. The water table h(x, t) obeys the Boussinesq
(1904) equation ``Sy dh/dt = K d/dx (h dh/dx)``. One steady period under a recharge R builds
the initial water table, then R stops and the outlet discharge Q(t) recedes.

- Thin case, the outlet head on the substratum (h = 0). Once the water table has the
  separable shape of Boussinesq (1904), the discharge obeys ``-dQ/dt = a Q^(3/2)``, that is
  ``Q(t) = (y0 + a t / 2)^(-2)`` with ``y0 = Q*^(-1/2)`` the virtual origin, and
  ``a = C sqrt(K) W / (Sy (B W)^(3/2))`` with ``C = 3 I^(3/2) = 2.4025`` and
  ``I = integral_0^1 p (1 - p^3)^(-1/2) dp = B(2/3, 1/2) / 3``. Twice C is the 4.804 of
  Brutsaert and Nieber (1977), written for a channel drained from both banks; this strip
  drains on one side only.
- Deep case, the outlet head D above the substratum. Linearizing the equation around D gives
  the modal series
  ``Q(t) = Q0 B / (B - d) sum_{n>=1} 8 cos(k pi d / (2 B)) / (k pi)^2 exp(-k^2 a t)`` with
  ``k = 2n - 1``, ``a = pi^2 K D / (4 Sy B^2)``, and d the length next to the outlet that the
  model does not recharge. The first mode alone is the late exponential law ``-dQ/dt = a Q``.

B is the drainage length, from the divide to the cells that hold the outlet head (their mean
abscissa), W the outlet width, Q0 the steady discharge at the end of the warm-up. A run
stores the mean discharge of each stress period, so the references below are period means:
for the nonlinear law the mean of Q over [t0, t1) is ``1 / (y(t0) y(t1))``; for each mode of
the series it is ``exp(-k^2 a t0) (1 - exp(-k^2 a dt)) / (k^2 a dt)``. The series is cut at
2000 modes: the period mean damps mode k by ``1 / (k^2 a dt)``, so the neglected tail sits
below 1e-7 of Q0 at the first compared period (checked in tests/unit/test_brutsaert_solution.py).

Both cases play at the cell size h of the structured grid and at h / 2. The time step of a
period is divided with h (nstp grows as h shrinks), so the space and time errors fall together.

Values: K = 1e-4 m/s, Sy = 0.1, warm-up recharge 2 mm/day. Thin strip
50 m x 30 m, top 5 m, outlet head 0 m: one steady day, then 128 recession days in 1-day
periods of 4 steps at h = 1.25 m. Deep strip 400 m x 30 m, top 100 m, outlet head 50 m: one
steady 10-day period, then 90 days in 9 periods of 10 days of 100 steps at h = 10 m.

Reference: Brutsaert and Nieber (1977), Water Resources Research; Boussinesq (1904),
J. Math. Pures Appl. 10, 5-78.
"""

from __future__ import annotations

import numpy as np
from scipy.special import beta as beta_function

from hydromodpy.model import Model
from hydromodpy.model.initial import HeadRule
from hydromodpy.time import TimeAxis
from validation_cases.grid import Case, Comparison, Played
from validation_cases.measures import largest, rms
from validation_cases.meshes import boundary_sides, box_grid
from validation_cases.models import START, fixed_head, one_layer_model

DAY_S = 86400.0
K_M_S = 1.0e-4  # hydraulic conductivity, m/s
SY = 0.10  # specific yield, -
WIDTH_M = 30.0  # strip width, the outlet width W, m
RECHARGE_M_S = 2.0e-3 / DAY_S  # warm-up recharge, 2 mm/day in m/s

THIN_LENGTH_M, THIN_CELL_M = 50.0, 1.25  # 40 x 24 cells at h
THIN_TOP_M, THIN_BASE_M = 5.0, 0.0
THIN_OUTLET_HEAD_M, THIN_INITIAL_HEAD_M = 0.0, 0.5
THIN_PERIOD_S, THIN_NPER, THIN_NSTP = DAY_S, 129, 4  # warm-up day + 128 recession days
THIN_COMPARE_DAY = 16.0  # the separable shape is reached by day 16

DEEP_LENGTH_M, DEEP_CELL_M = 400.0, 10.0  # 40 x 3 cells at h
DEEP_TOP_M, DEEP_BASE_M = 100.0, 0.0
DEEP_OUTLET_HEAD_M, DEEP_INITIAL_HEAD_M = 50.0, 50.0
DEEP_PERIOD_S, DEEP_NPER, DEEP_NSTP = 10.0 * DAY_S, 10, 100  # warm-up + 9 x 10 days
DEEP_LATE_DAY = 30.0  # the second mode is below 1e-8 of the first from day 30

N_MODES = 2000  # modes kept in the linear series, see the docstring


# -- the exact solutions, written from the equations of the docstring -------------------------


def separable_constant() -> float:
    """C = 3 I^(3/2) = 2.4025, with I = B(2/3, 1/2) / 3 the shape integral."""
    shape_integral = float(beta_function(2.0 / 3.0, 0.5)) / 3.0
    return 3.0 * shape_integral**1.5


def nonlinear_coefficient(k_m_s: float, sy: float, drainage_m: float, width_m: float) -> float:
    """a of ``-dQ/dt = a Q^(3/2)`` [m^(-3/2) s^(-1/2)] for a strip drained on one side."""
    area_m2 = drainage_m * width_m
    return separable_constant() * np.sqrt(k_m_s) * width_m / (sy * area_m2**1.5)


def nonlinear_period_mean(
    start_s: np.ndarray, end_s: np.ndarray, coefficient: float, virtual_origin: float
) -> np.ndarray:
    """Mean of ``Q(t) = (y0 + a t / 2)^(-2)`` over each period [start, end), as 1 / (y0 y1)."""
    half = 0.5 * coefficient
    y_start = virtual_origin + half * np.asarray(start_s, dtype=float)
    y_end = virtual_origin + half * np.asarray(end_s, dtype=float)
    return 1.0 / (y_start * y_end)


def nonlinear_virtual_origin(
    start_s: np.ndarray, length_s: np.ndarray, mean_q_m3_s: np.ndarray, coefficient: float
) -> float:
    """y0 of the late law from period means: a mean Qm over [t0, t0 + dt) gives y (y + a dt/2) = 1/Qm."""
    half = 0.5 * coefficient
    step = half * np.asarray(length_s, dtype=float)
    mean_q = np.asarray(mean_q_m3_s, dtype=float)
    y_start = 0.5 * (-step + np.sqrt(step**2 + 4.0 / mean_q))
    return float(np.mean(y_start - half * np.asarray(start_s, dtype=float)))


def linear_rate(k_m_s: float, sy: float, thickness_m: float, drainage_m: float) -> float:
    """a = pi^2 K D / (4 Sy B^2) [1/s], the decay rate of the first mode."""
    return float(np.pi**2 * k_m_s * thickness_m / (4.0 * sy * drainage_m**2))


def linear_period_mean(
    start_s: np.ndarray,
    end_s: np.ndarray,
    q0_m3_s: float,
    rate_per_s: float,
    drainage_m: float,
    recharged_m: float,
    n_modes: int = N_MODES,
) -> np.ndarray:
    """Mean over each period [start, end) of the modal series Q(t) of the docstring."""
    start = np.asarray(start_s, dtype=float)
    length_s = np.asarray(end_s, dtype=float) - start
    offset_m = drainage_m - recharged_m
    k = 2.0 * np.arange(1, n_modes + 1, dtype=float) - 1.0
    weights = 8.0 * np.cos(k * np.pi * offset_m / (2.0 * drainage_m)) / (k * np.pi) ** 2
    decay = k**2 * rate_per_s
    span = np.outer(length_s, decay)
    mean_decay = np.exp(-np.outer(start, decay)) * (-np.expm1(-span) / span)
    scale = q0_m3_s * drainage_m / (drainage_m - offset_m)
    return scale * (mean_decay @ weights)


def fit_exponent(times_s: np.ndarray, discharge_m3_s: np.ndarray) -> float:
    """The exponent b of ``-dQ/dt = a Q^b``, from secant slopes against geometric-mean Q."""
    t = np.asarray(times_s, dtype=float)
    q = np.asarray(discharge_m3_s, dtype=float)
    decline = -np.diff(q) / np.diff(t)
    mean_q = np.sqrt(q[1:] * q[:-1])
    valid = (decline > 0.0) & (mean_q > 0.0)
    return float(np.polyfit(np.log(mean_q[valid]), np.log(decline[valid]), 1)[0])


# -- the model and the comparison shared by the two cases ------------------------------------


def warmup_then_recession_time(period_s: float, nper: int, nstp: int) -> TimeAxis:
    """One steady warm-up period then `nper` - 1 transient periods, each cut in `nstp` steps."""
    ends = START + (np.arange(1, nper + 1) * round(period_s)).astype("timedelta64[s]")
    steady = np.zeros(nper, dtype=bool)
    steady[0] = True
    steps = np.full(nper, nstp, dtype=np.int64)
    steps[0] = 1
    return TimeAxis(start=START, ends=ends, steady=steady, nstp=steps, tsmult=np.ones(nper))


def build_strip(
    h: float,
    mesh: str,
    length_m: float,
    cell_m: float,
    top_m: float,
    base_m: float,
    outlet_head_m: float,
    initial_head_m: float,
    period_s: float,
    nper: int,
    nstp: int,
) -> Model:
    """The strip of `length_m` x WIDTH_M cut in cells of h [m], outlet head on its east side."""
    grid = box_grid(mesh, length_m, WIDTH_M, h)
    sides = boundary_sides(grid)
    recharge = np.zeros((nper, grid.n_cells))
    recharge[0, :] = RECHARGE_M_S
    return one_layer_model(
        grid,
        ground=top_m,
        bottom=base_m,
        K=K_M_S,
        Sy=SY,
        time=warmup_then_recession_time(period_s, nper, max(1, round(nstp * cell_m / h))),
        initial=HeadRule("custom", initial_head_m),
        recharge=recharge,
        boundaries=(fixed_head("east", sides["east"], outlet_head_m, nper),),
    )


def build_thin(h: float, mesh: str) -> Model:
    """The thin strip: 50 m x 30 m, outlet head 0 m, 128 recession days of 4 steps at h = 1.25 m."""
    return build_strip(
        h,
        mesh,
        THIN_LENGTH_M,
        THIN_CELL_M,
        THIN_TOP_M,
        THIN_BASE_M,
        THIN_OUTLET_HEAD_M,
        THIN_INITIAL_HEAD_M,
        THIN_PERIOD_S,
        THIN_NPER,
        THIN_NSTP,
    )


def build_deep(h: float, mesh: str) -> Model:
    """The deep strip: 400 m x 30 m, outlet head 50 m, 90 recession days of 100 steps at h = 10 m."""
    return build_strip(
        h,
        mesh,
        DEEP_LENGTH_M,
        DEEP_CELL_M,
        DEEP_TOP_M,
        DEEP_BASE_M,
        DEEP_OUTLET_HEAD_M,
        DEEP_INITIAL_HEAD_M,
        DEEP_PERIOD_S,
        DEEP_NPER,
        DEEP_NSTP,
    )


def outlet_series(played: Played) -> tuple[np.ndarray, np.ndarray, float]:
    """Outlet discharge Q [m3/s, positive out] per period, its end times [s], drainage length B [m]."""
    east = boundary_sides(played.model.grid)["east"]
    chd = np.asarray(played.fields["budget_constant_head"], dtype=float)[:, 0, :]
    centres = np.asarray(played.model.grid.centres, dtype=float)
    discharge = -chd[:, east].sum(axis=1)
    return discharge, np.asarray(played.times, dtype=float), float(centres[east, 0].mean())


def row_spread(played: Played, recession_mask: np.ndarray) -> float:
    """Largest std of the row-mean head across the rows of the strip, over the masked periods [m]."""
    centres = np.asarray(played.model.grid.centres, dtype=float)
    n_row = max(1, round(WIDTH_M / played.h))
    row = np.clip((centres[:, 1] / (WIDTH_M / n_row)).astype(int), 0, n_row - 1)
    count = np.bincount(row, minlength=n_row)
    heads = played.heads[1:][recession_mask]
    means = np.stack([np.bincount(row, head, minlength=n_row) / count for head in heads])
    return float(np.max(np.std(means, axis=1)))


def start_error(played: Played, discharge_m3_s: float) -> float:
    """The gap of the steady outlet discharge to the recharge of the free cells, relative."""
    area = np.asarray(played.model.grid.area, dtype=float)
    held = boundary_sides(played.model.grid)["east"]
    return abs(discharge_m3_s / (RECHARGE_M_S * (area.sum() - area[held].sum())) - 1.0)


def recession_clock(times: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Run-day ends of the recession periods, their lengths, and their ends on the recession clock.

    The recharge stops at the end of the steady warm-up period, so the exact laws of the
    docstring run on the time since that end, while the comparison windows stay in run days.
    """
    t_run = times[1:]
    dt = np.diff(np.concatenate(([0.0], times)))[1:]
    warmup_s = times[0]
    return t_run, dt, t_run - warmup_s


def compare_thin(played: Played) -> Comparison:
    """The errors of the outlet discharge against the nonlinear law -dQ/dt = a Q^(3/2)."""
    q, times, drainage_m = outlet_series(played)
    t_run, dt, t_rec = recession_clock(times)
    start_rec = t_rec - dt
    coefficient = nonlinear_coefficient(K_M_S, SY, drainage_m, WIDTH_M)
    window = t_run / DAY_S >= THIN_COMPARE_DAY - 1.0e-9
    q_rec = q[1:]
    virtual_origin = nonlinear_virtual_origin(
        start_rec[window], dt[window], q_rec[window], coefficient
    )
    q_ref = nonlinear_period_mean(start_rec, t_rec, coefficient, virtual_origin)
    slope = float(np.polyfit(t_rec[window], q_rec[window] ** -0.5, 1)[0])
    errors = {
        "recession_coefficient_relative_error": 2.0 * slope / coefficient - 1.0,
        "exponent_abs_error": abs(fit_exponent(t_rec[window], q_rec[window]) - 1.5),
        "late_relative_rmse": rms(q_rec[window] / q_ref[window] - 1.0),
        "relative_rmse": rms(q_rec[window] - q_ref[window]) / q[0],
        "relative_max_error": largest(np.abs(q_rec[window] - q_ref[window])) / q[0],
        "relative_final_error": abs(q_rec[-1] - q_ref[-1]) / q[0],
        "start_discharge_relative_error": start_error(played, q[0]),
        "row_spread": row_spread(played, window),
        "max_positive_increment_m3_s": max(0.0, float(np.max(np.diff(q_rec)))),
    }
    return Comparison(
        errors, t_run[window] / DAY_S, q_ref[window], q_rec[window], ("t (day)", "Q (m3/s)")
    )


def compare_deep(played: Played) -> Comparison:
    """The errors of the outlet discharge against the linearized series of the docstring."""
    q, times, drainage_m = outlet_series(played)
    t_run, dt, t_rec = recession_clock(times)
    start_rec = t_rec - dt
    thickness_m = DEEP_OUTLET_HEAD_M - DEEP_BASE_M
    rate = linear_rate(K_M_S, SY, thickness_m, drainage_m)
    recharged_m = min(q[0] / (RECHARGE_M_S * WIDTH_M), drainage_m)
    q_rec = q[1:]
    q_ref = linear_period_mean(start_rec, t_rec, q[0], rate, drainage_m, recharged_m)
    window = t_run / DAY_S >= DEEP_LATE_DAY - 1.0e-9
    slope = float(np.polyfit(t_rec[window], np.log(q_rec[window]), 1)[0])
    errors = {
        "recession_coefficient_relative_error": -slope / rate - 1.0,
        "exponent_abs_error": abs(fit_exponent(t_rec[window], q_rec[window]) - 1.0),
        "late_relative_rmse": rms(q_rec[window] / q_ref[window] - 1.0),
        "relative_rmse": rms(q_rec - q_ref) / q[0],
        "relative_max_error": largest(np.abs(q_rec - q_ref)) / q[0],
        "relative_final_error": abs(q_rec[-1] - q_ref[-1]) / q[0],
        "start_discharge_relative_error": start_error(played, q[0]),
        "row_spread": row_spread(played, np.ones(t_run.size, dtype=bool)),
        "max_positive_increment_m3_s": max(0.0, float(np.max(np.diff(q_rec)))),
    }
    return Comparison(errors, t_run / DAY_S, q_ref, q_rec, ("t (day)", "Q (m3/s)"))


# Limits per label: the smaller of the tolerance of HydroModPy 2 for the label and twice the error measured  at h, rounded up to two digits. The monotonicity
# bound stays at a floor of 1e-12 m3/s: twice a measured zero is zero. The row spread
# stays at the bound of HydroModPy 2 where the measure sits at the round-off (boussinesq labels).
# The discharge at the start is an input: its bound of 2e-4 only says that the start was solved.
# Thin case, measured at h = 1.25 m : modflow6 coefficient +3.99e-2, exponent
# 1.65e-3, late RMSE 3.33e-2, row spread 1.6e-6; tri +2.15e-2, 9.2e-4, 1.80e-2, 1.3e-6; voronoi
# +3.97e-2, 1.47e-3, 3.29e-2, 1.1e-6; nwt +3.98e-2, 1.05e-3, 3.33e-2, 5.7e-10; boussinesq_local
# -2.34e-3, 1.01e-3, 2.19e-3, 1.5e-16.
LIMITS_THIN = {
    "modflow6": {
        "recession_coefficient_relative_error": 0.05,
        "exponent_abs_error": 0.0033,
        "late_relative_rmse": 0.04,
        "relative_rmse": 0.018,
        "relative_max_error": 0.071,
        "relative_final_error": 0.0021,
        "start_discharge_relative_error": 2e-4,
        "row_spread": 3.2e-6,
        "max_positive_increment_m3_s": 1e-12,
    },
    "modflow6_irregular_tri": {
        "recession_coefficient_relative_error": 0.043,
        "exponent_abs_error": 0.0019,
        "late_relative_rmse": 0.036,
        "relative_rmse": 0.01,
        "relative_max_error": 0.04,
        "relative_final_error": 0.0012,
        "start_discharge_relative_error": 2e-4,
        "row_spread": 2.6e-6,
        "max_positive_increment_m3_s": 1e-12,
    },
    "modflow6_voronoi": {
        "recession_coefficient_relative_error": 0.0406,
        "exponent_abs_error": 0.00157,
        "late_relative_rmse": 0.033,
        "relative_rmse": 0.018,
        "relative_max_error": 0.071,
        "relative_final_error": 0.0021,
        "start_discharge_relative_error": 2e-4,
        "row_spread": 2.1e-6,
        "max_positive_increment_m3_s": 1e-12,
    },
    "modflow_nwt": {
        "recession_coefficient_relative_error": 0.05,
        "exponent_abs_error": 0.0021,
        "late_relative_rmse": 0.04,
        "relative_rmse": 0.018,
        "relative_max_error": 0.071,
        "relative_final_error": 0.002,
        "start_discharge_relative_error": 2e-4,
        "row_spread": 1e-6,
        "max_positive_increment_m3_s": 1e-12,
    },
    "boussinesq_local": {
        "recession_coefficient_relative_error": 0.0047,
        "exponent_abs_error": 0.0021,
        "late_relative_rmse": 0.0043,
        "relative_rmse": 0.0014,
        "relative_max_error": 0.0057,
        "relative_final_error": 1.1e-4,
        "start_discharge_relative_error": 2e-4,
        "row_spread": 1e-6,
        "max_positive_increment_m3_s": 1e-12,
    },
    "boussinesq": {
        "recession_coefficient_relative_error": 0.0047,
        "exponent_abs_error": 0.0023,
        "late_relative_rmse": 0.0043,
        "relative_rmse": 0.0014,
        "relative_max_error": 0.0057,
        "relative_final_error": 1.1e-4,
        "start_discharge_relative_error": 2e-4,
        "row_spread": 1e-6,
        "max_positive_increment_m3_s": 1e-12,
    },
}

# Deep case, measured at h = 10 m : modflow6 coefficient -3.0e-3, exponent 4.2e-4,
# late RMSE 5.4e-3, relative RMSE 8.4e-4, max 2.23e-3, row spread 1.6e-8; tri -2.9e-3, 4.0e-4,
# 5.0e-3, 8.5e-4, 2.23e-3, 1.6e-8; voronoi -2.8e-3, 4.4e-4, 4.7e-3, 8.6e-4, 2.24e-3, 1.9e-8; nwt
# -3.1e-3, 4.7e-4, 5.5e-3, 8.5e-4, 2.23e-3, 0; boussinesq_local -2.9e-3, 4.6e-4, 5.2e-3, 8.4e-4,
# 2.21e-3, 1.1e-14. The largest error is the one of the first period, set by the time step,
# so the five labels share its limit.
LIMITS_DEEP = {
    "modflow6": {
        "recession_coefficient_relative_error": 5e-3,
        "exponent_abs_error": 8.4e-4,
        "late_relative_rmse": 0.011,
        "relative_rmse": 0.0017,
        "relative_max_error": 0.0045,
        "relative_final_error": 5.2e-5,
        "start_discharge_relative_error": 2e-4,
        "row_spread": 1e-6,
        "max_positive_increment_m3_s": 1e-12,
    },
    "modflow6_irregular_tri": {
        "recession_coefficient_relative_error": 5e-3,
        "exponent_abs_error": 8.1e-4,
        "late_relative_rmse": 0.01,
        "relative_rmse": 0.0017,
        "relative_max_error": 0.0045,
        "relative_final_error": 5e-5,
        "start_discharge_relative_error": 2e-4,
        "row_spread": 1e-6,
        "max_positive_increment_m3_s": 1e-12,
    },
    "modflow6_voronoi": {
        "recession_coefficient_relative_error": 0.0056,
        "exponent_abs_error": 6.99e-4,
        "late_relative_rmse": 0.0095,
        "relative_rmse": 8.76e-4,
        "relative_max_error": 0.0045,
        "relative_final_error": 5.2e-5,
        # above the 1e-9 of HydroModPy 2, which averaged its cells by abscissa before the measure
        "start_discharge_relative_error": 2e-4,
        "row_spread": 1e-6,
        "max_positive_increment_m3_s": 1e-12,
    },
    "modflow_nwt": {
        "recession_coefficient_relative_error": 5e-3,
        "exponent_abs_error": 9.3e-4,
        "late_relative_rmse": 0.011,
        "relative_rmse": 0.0017,
        "relative_max_error": 0.0045,
        "relative_final_error": 5.4e-5,
        "start_discharge_relative_error": 2e-4,
        "row_spread": 1e-6,
        "max_positive_increment_m3_s": 1e-12,
    },
    "boussinesq_local": {
        "recession_coefficient_relative_error": 5e-3,
        "exponent_abs_error": 9.3e-4,
        "late_relative_rmse": 0.011,
        "relative_rmse": 0.0017,
        "relative_max_error": 0.0045,
        "relative_final_error": 5.2e-5,
        "start_discharge_relative_error": 2e-4,
        "row_spread": 1e-6,
        "max_positive_increment_m3_s": 1e-12,
    },
    "boussinesq": {
        "recession_coefficient_relative_error": 5e-3,
        "exponent_abs_error": 2e-3,
        "late_relative_rmse": 0.015,
        "relative_rmse": 2e-3,
        "relative_max_error": 5e-3,
        "relative_final_error": 1e-3,
        "start_discharge_relative_error": 2e-4,
        "row_spread": 1e-6,
        "max_positive_increment_m3_s": 1e-12,
    },
}

CASES = {
    "brutsaert_recession_boussinesq_thin_1d": Case(
        id="brutsaert_recession_boussinesq_thin_1d",
        title="Thin strip recession, -dQ/dt = a Q^(3/2)",
        source="Brutsaert and Nieber (1977)",
        needs=frozenset({"east", "recharge", "head_rule", "steady_start"}),
        h=THIN_CELL_M,
        primary="late_relative_rmse",
        build=build_thin,
        compare=compare_thin,
        limits=LIMITS_THIN,
        order=0.7,
        why="the late-window RMSE is c h + f: the first-order upstream weighting next to the "
        "dry outlet plus a floor f from the virtual origin anchored on the run (2 e(h/2) - e(h) "
        "= 0.006), so the measured order is 0.76 on modflow6 and modflow6_voronoi, 0.81 on "
        "modflow6_irregular_tri and modflow_nwt, 1.01 on boussinesq_local; 0.7 is the least "
        "order accepted",
        # the grid closes MODFLOW at 1e-8 m3/s; this case's budget is 3.5e-5 m3/s, so the
        # closure alone is 0.03 % of it
        budget_limit=0.05,
        slow=True,
    ),
    "brutsaert_recession_linearized_deep_1d": Case(
        id="brutsaert_recession_linearized_deep_1d",
        title="Deep strip recession, linearized series",
        source="Brutsaert and Nieber (1977)",
        needs=frozenset({"east", "recharge", "head_rule", "steady_start"}),
        h=DEEP_CELL_M,
        primary="recession_coefficient_relative_error",
        build=build_deep,
        compare=compare_deep,
        limits=LIMITS_DEEP,
        # chi-MD with the COMPLEX options, the profile that converges on this case: GMRES
        # left the residual and NWT took the near-zero update as converged.
        options={"modflow_nwt": {"complexity": "complex"}},
        # the grid closes MODFLOW at 1e-8 m3/s; this case's budget is 2.8e-4 m3/s at the
        # warm-up, so the closure alone is 0.03 % of it
        budget_limit=0.05,
    ),
}
