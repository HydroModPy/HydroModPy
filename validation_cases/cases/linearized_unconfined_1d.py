"""Transient linearized unconfined flow in a 100 x 10 m strip, under recharge or a sea.

The Boussinesq equation linearized around a reference saturated thickness b_ref reads

    Sy dh/dt = T d2h/dx2 + R(t),     T = K b_ref,   D = T / Sy,

with the head h held at h_0 on the west and east sides, posed where the model holds it (x_w and
x_e, L = x_e - x_w, x' = x - x_w). A unit recharge step R H(t) with zero head at both ends gives

    eta(x, t) = x'(L - x') / (2 T) - (4 L^2 / (T pi^3)) sum_{n >= 0} sin((2n+1) pi x' / L)
                / (2n+1)^3 exp(-D ((2n+1) pi / L)^2 t),

a unit west head step with the east head at zero gives

    eta(x, t) = (1 - x'/L) - (2/pi) sum_{n >= 1} sin(n pi x' / L) / n exp(-D (n pi / L)^2 t),

and a piecewise-constant forcing is the Duhamel sum of those steps. The sea case holds the hourly
means of a daily tide, so its heads are compared with the same sum, over eight tides. Over the last
four, the amplitude falls and the phase lags along the strip as in the wave of Ferris (1951) in a
semi-infinite aquifer, h = h_0 + A exp(-x/lam) cos(2 pi t / t0 - x/lam), lam = sqrt(t0 T / (pi Sy)):
the two lengths fitted on the heads are compared with lam.

The series are truncated at N_TERMS = 400: at the first output time (t = 43200 s, D = 0.01 m2/s)
the mode 400 has lost a factor exp(-7e4), so the tail adds nothing. All values are SI
(m, s, m/s). Reference: Marino & Luthin (1971), Groundwater Hydrology, ch. 5; Ferris (1951).
"""

from __future__ import annotations

import dataclasses

import numpy as np

from hydromodpy.model import Model
from hydromodpy.model.initial import HeadRule
from validation_cases.grid import Case, Comparison, Played
from validation_cases.measures import along_a_strip, largest, rms
from validation_cases.meshes import boundary_sides, box_grid
from validation_cases.models import fixed_head, one_layer_model, stepped_time

LENGTH_M, WIDTH_M, CELL_M = 100.0, 10.0, 2.0
K_M_S = 1.0e-4
BOTTOM_M = 0.0
TOP_M, BASE_HEAD_M, B_REF_M, SY = 20.0, 10.0, 10.0, 0.10
TOP_DEEP_M, BASE_HEAD_DEEP_M, B_REF_DEEP_M = 200.0, 100.0, 100.0
SECONDS_PER_DAY = 86400.0
RECHARGE_M_S = 10.0e-3 / SECONDS_PER_DAY  # 10 mm/day
STEP_PERIOD_S, STEP_NPER = 43200.0, 60
PERIODIC_PERIOD_S, PERIODIC_NPER = 86400.0, 40
MEAN_RECHARGE_MM_DAY, AMPLITUDE_MM_DAY, RECHARGE_PERIOD_DAYS = 5.0, 5.0, 10.0
BOUNDARY_PERIOD_S = 43200.0
BOUNDARY_STEP_NPER, PIECEWISE_NPER = 40, 24
WEST_STEP_HEAD_M = 10.10
WEST_PIECEWISE_LEVELS_M = (10.05, 10.15, 9.95, 10.25, 10.05, 10.00)  # each held 4 periods
TIDE_PERIOD_S, TIDE_NPER, TIDE_WAVE_S = 3600.0, 192, 86400.0
TIDE_AMPLITUDE_M, SY_TIDE = 0.25, 0.2
COMPARE_START_S = 4.0 * SECONDS_PER_DAY  # four tides of start-up, four compared
HARMONIC_MIN_RATIO = 0.05  # columns where the reference keeps this share of the sea amplitude
N_TERMS = 400
DAMPING_LENGTH_M = float(np.sqrt(TIDE_WAVE_S * (K_M_S * B_REF_M) / (np.pi * SY_TIDE)))


def _periodic_recharge_levels_m_s() -> np.ndarray:
    """The mean of the sinusoidal recharge over each period, the rate the model is given."""
    start_days = np.arange(PERIODIC_NPER) * PERIODIC_PERIOD_S / SECONDS_PER_DAY
    step_days = PERIODIC_PERIOD_S / SECONDS_PER_DAY
    omega = 2.0 * np.pi / RECHARGE_PERIOD_DAYS
    wave_start = omega * start_days
    wave_end = wave_start + omega * step_days
    mm_day = MEAN_RECHARGE_MM_DAY + AMPLITUDE_MM_DAY * (np.cos(wave_start) - np.cos(wave_end)) / (
        omega * step_days
    )
    return mm_day / 1000.0 / SECONDS_PER_DAY


def _tide_west_heads_m() -> np.ndarray:
    """The mean of the sea over each hourly period, the level the model holds."""
    ends = TIDE_PERIOD_S * np.arange(TIDE_NPER + 1)
    omega = 2.0 * np.pi / TIDE_WAVE_S
    mean_cos = np.diff(np.sin(omega * ends)) / (omega * TIDE_PERIOD_S)
    return BASE_HEAD_M + TIDE_AMPLITUDE_M * mean_cos


PERIODIC_RECHARGE_M_S = _periodic_recharge_levels_m_s()
TIDE_WEST_HEADS_M = _tide_west_heads_m()
WEST_PIECEWISE_HEADS_M = np.repeat(np.asarray(WEST_PIECEWISE_LEVELS_M), PIECEWISE_NPER // 6)


def _unit_recharge_step(x_loc, times, length, transmissivity, diffusivity):
    """The head [m per m/s] of a unit recharge step, zero at both ends of the strip."""
    odd = 2.0 * np.arange(N_TERMS) + 1.0
    lam = odd * np.pi / length
    decay = np.exp(-diffusivity * np.outer(times, lam**2))
    series = decay @ (np.sin(np.outer(x_loc, lam)) / odd**3).T
    steady = x_loc * (length - x_loc) / (2.0 * transmissivity)
    return steady[None, :] - (4.0 * length**2 / (transmissivity * np.pi**3)) * series


def _unit_boundary_step(x_loc, times, length, diffusivity):
    """The head [m per m] of a unit west head step, the east head at zero."""
    harmonics = np.arange(1, N_TERMS + 1, dtype=float)
    lam = harmonics * np.pi / length
    decay = np.exp(-diffusivity * np.outer(times, lam**2))
    series = decay @ (np.sin(np.outer(x_loc, lam)) / harmonics).T
    return (1.0 - x_loc / length)[None, :] - (2.0 / np.pi) * series


def _recharge_exact(base_head_m, b_ref_m, sy, levels_m_s, period_s):
    """Close over a piecewise-constant recharge series: exact(x, t, west, east) in m."""
    transmissivity = K_M_S * b_ref_m
    diffusivity = transmissivity / sy

    def exact(x, t, west, east):
        x_loc = np.asarray(x, dtype=float) - west
        times = np.asarray(t, dtype=float)
        starts = np.maximum(times - period_s, 0.0)
        out = np.full((times.size, x_loc.size), base_head_m)
        previous = 0.0
        for start, level in zip(starts, levels_m_s):
            jump = level - previous
            previous = level
            if jump == 0.0:
                continue
            tau = times - start
            active = tau >= 0.0 if start == 0.0 else tau > 0.0
            out[active] += jump * _unit_recharge_step(
                x_loc, tau[active], east - west, transmissivity, diffusivity
            )
        return out

    return exact


def _boundary_exact(base_head_m, b_ref_m, sy, jumps_m, period_s):
    """Close over a piecewise-constant west head series: exact(x, t, west, east) in m."""
    diffusivity = K_M_S * b_ref_m / sy

    def exact(x, t, west, east):
        x_loc = np.asarray(x, dtype=float) - west
        times = np.asarray(t, dtype=float)
        starts = np.maximum(times - period_s, 0.0)
        out = np.full((times.size, x_loc.size), base_head_m)
        previous = 0.0
        for start, jump in zip(starts, jumps_m):
            delta = jump - previous
            previous = jump
            if delta == 0.0:
                continue
            tau = times - start
            active = tau >= 0.0 if start == 0.0 else tau > 0.0
            out[active] += delta * _unit_boundary_step(x_loc, tau[active], east - west, diffusivity)
        return out

    return exact


def _substeps(h):
    """The steps of a period at cell size h: backward Euler is first order, so dt follows h."""
    return max(1, round(CELL_M / h))


def _strip_model(h, mesh, top_m, base_head_m, sy, time, recharge, west_head):
    """The strip of cells h [m] on `mesh`, both sides held."""
    grid = box_grid(mesh, LENGTH_M, WIDTH_M, h)
    sides = boundary_sides(grid)
    nper = len(time.ends)

    def per_period(values):
        return np.asarray(values, dtype=float)[..., None]  # (nper,) -> (nper, 1)

    return one_layer_model(
        grid,
        ground=top_m,
        bottom=BOTTOM_M,
        K=K_M_S,
        Sy=sy,
        recharge=per_period(recharge),
        time=time,
        initial=HeadRule("custom", base_head_m),
        boundaries=(
            fixed_head("west", sides["west"], per_period(west_head), nper),
            fixed_head("east", sides["east"], base_head_m, nper),
        ),
    )


def _recharge_case(
    case_id,
    title,
    top_m,
    base_head_m,
    b_ref_m,
    sy,
    period_s,
    nper,
    levels,
    limits,
    options=None,
    order=0.8,
    why="",
    slow=False,
    budget_limit=1.0e-2,
):
    """One Case of a piecewise-constant recharge series on the strip."""
    exact = _recharge_exact(base_head_m, b_ref_m, sy, levels, period_s)

    def build(h: float, mesh: str) -> Model:
        time = stepped_time(period_s, nper, nstp=_substeps(h))
        return _strip_model(h, mesh, top_m, base_head_m, sy, time, levels, base_head_m)

    def compare(played: Played) -> Comparison:
        return along_a_strip(played, exact, LENGTH_M, WIDTH_M)

    return Case(
        id=case_id,
        title=title,
        source="Marino & Luthin (1971)",
        needs=frozenset({"west", "east", "recharge", "head_rule"}),
        h=CELL_M,
        primary="space_time_rmse",
        build=build,
        compare=compare,
        limits=limits,
        order=order,
        why=why,
        options=options or {},
        slow=slow,
        budget_limit=budget_limit,
    )


def _boundary_case(
    case_id,
    title,
    b_ref_m,
    sy,
    period_s,
    nper,
    west_heads,
    limits,
    order=0.8,
    why="",
    slow=False,
    budget_limit=1.0e-2,
):
    """One Case of a piecewise-constant west head series on the strip."""
    exact = _boundary_exact(
        BASE_HEAD_M, b_ref_m, sy, np.asarray(west_heads) - BASE_HEAD_M, period_s
    )

    def build(h: float, mesh: str) -> Model:
        time = stepped_time(period_s, nper, nstp=_substeps(h))
        return _strip_model(h, mesh, TOP_M, BASE_HEAD_M, sy, time, 0.0, west_heads)

    def compare(played: Played) -> Comparison:
        return along_a_strip(played, exact, LENGTH_M, WIDTH_M)

    return Case(
        id=case_id,
        title=title,
        source="Marino & Luthin (1971)",
        needs=frozenset({"west", "east", "head_rule"}),
        h=CELL_M,
        primary="space_time_rmse",
        build=build,
        compare=compare,
        limits=limits,
        order=order,
        why=why,
        slow=slow,
        budget_limit=budget_limit,
    )


def build_tide(h: float, mesh: str) -> Model:
    """The strip under the sea tide, the west head at the mean level of the sea over each hour."""
    time = stepped_time(TIDE_PERIOD_S, TIDE_NPER, nstp=_substeps(h))
    return _strip_model(h, mesh, TOP_M, BASE_HEAD_M, SY_TIDE, time, 0.0, TIDE_WEST_HEADS_M)


def _tide_lengths(x, times, heads, west):
    """The decay and lag lengths [m] of the daily harmonic of `heads`, fitted over the abscissae."""
    omega = 2.0 * np.pi / TIDE_WAVE_S
    design = np.column_stack([np.ones_like(times), np.cos(omega * times), np.sin(omega * times)])
    _, cosine, sine = np.linalg.lstsq(design, heads, rcond=None)[0]
    decay = -np.log(np.hypot(cosine, sine) / TIDE_AMPLITUDE_M)
    lag = np.unwrap(np.arctan2(sine, cosine))
    return tuple(float(1.0 / np.polyfit(x - west, growth, 1)[0]) for growth in (decay, lag))


def compare_tide(played: Played) -> Comparison:
    """The errors against the response to the hourly levels, and the two lengths against Ferris."""
    exact = _boundary_exact(
        BASE_HEAD_M, B_REF_M, SY_TIDE, TIDE_WEST_HEADS_M - BASE_HEAD_M, TIDE_PERIOD_S
    )
    found = along_a_strip(played, exact, LENGTH_M, WIDTH_M)
    n_col = max(1, round(LENGTH_M / played.h))
    x = np.asarray(played.model.grid.centres, dtype=float)[:, 0]
    west = float(x[boundary_sides(played.model.grid)["west"]].mean())
    column = np.clip((x / (LENGTH_M / n_col)).astype(int), 0, n_col - 1)
    count = np.bincount(column, minlength=n_col)
    middle = np.bincount(column, x, minlength=n_col) / count
    # past the held side, and where the wave keeps HARMONIC_MIN_RATIO of the sea amplitude
    seen = (middle - west >= 0.99 * LENGTH_M / n_col) & (
        np.exp(-(middle - west) / DAMPING_LENGTH_M) >= HARMONIC_MIN_RATIO
    )
    late = played.times > COMPARE_START_S + 1.0e-6
    heads = np.stack([np.bincount(column, v, minlength=n_col) / count for v in played.heads[late]])
    decay, lag = _tide_lengths(middle[seen], played.times[late], heads[:, seen], west)
    lengths = {
        "decay_length_relative_error": abs(decay / DAMPING_LENGTH_M - 1.0),
        "lag_length_relative_error": abs(lag / DAMPING_LENGTH_M - 1.0),
    }
    return dataclasses.replace(found, errors=found.errors | lengths)


def _band(st_rmse, st_max, fin_rmse, fin_max, row=1e-6, decay=None, lag=None):
    """The limits of one label: the profile errors, the row spread, the two lengths of the tide."""
    errors = {
        "space_time_rmse": st_rmse,
        "space_time_max_error": st_max,
        "final_profile_rmse": fin_rmse,
        "final_profile_max_error": fin_max,
        "row_spread": row,
    }
    if decay is not None:
        errors["decay_length_relative_error"] = decay
        errors["lag_length_relative_error"] = lag
    return errors


# Each limit is the smaller of the tolerance of HydroModPy 2 for the label and twice the error
# measured at h = 2 m, rounded up to two digits. The rows of a MODFLOW run spread by the closure
# of its solver, 1e-6 m at most, and those of Boussinesq by the round-off.
LIMITS_RECHARGE_STEP = {
    "modflow6": _band(0.0043, 0.015, 0.0013, 0.0021),
    "modflow_nwt": _band(0.0043, 0.015, 0.0013, 0.0021),
    "modflow6_irregular_tri": _band(0.0043, 0.02, 0.0013, 0.002),
    "modflow6_voronoi": _band(0.00447, 0.02, 0.0015, 0.0022),
    "boussinesq_local": _band(0.0043, 0.015, 0.0013, 0.002, row=1e-8),
    "boussinesq": _band(0.0017, 0.0059, 0.0013, 0.002, row=1e-8),
}
LIMITS_RECHARGE_STEP_DEEP = {
    "modflow6": _band(0.00046, 0.005, 2.5e-6, 3.8e-6),
    "modflow_nwt": _band(0.00046, 0.005, 4.4e-6, 8.2e-6),
    "modflow6_irregular_tri": _band(0.00047, 0.0051, 2.8e-6, 4.2e-6),
    "modflow6_voronoi": _band(0.00049, 0.0053, 3.7e-6, 5.5e-6),
    "boussinesq_local": _band(0.00046, 0.005, 1.3e-6, 2.1e-6, row=1e-8),
    "boussinesq": _band(0.00011, 0.0012, 1.3e-6, 2e-6, row=1e-8),
}
LIMITS_RECHARGE_PERIODIC = {
    "modflow6": _band(0.01, 0.028, 0.0017, 0.0021),
    "modflow_nwt": _band(0.01, 0.028, 0.0017, 0.0021),
    "modflow6_irregular_tri": _band(0.012, 0.027, 0.0015, 0.0018),
    "modflow6_voronoi": _band(0.012, 0.028, 0.0012, 0.0014),
    "boussinesq_local": _band(0.01, 0.028, 0.0015, 0.0018, row=1e-8),
    "boussinesq": _band(0.0035, 0.0084, 0.00051, 0.00075, row=1e-8),
}
LIMITS_BOUNDARY_STEP = {
    "modflow6": _band(0.0028, 0.025, 0.00018, 0.00024),
    "modflow_nwt": _band(0.0028, 0.025, 0.00018, 0.00025),
    "modflow6_irregular_tri": _band(0.0028, 0.025, 0.00018, 0.00024),
    "modflow6_voronoi": _band(0.0028, 0.0248, 0.00018, 0.00024),
    "boussinesq_local": _band(0.0028, 0.025, 0.00018, 0.00025, row=1e-8),
    "boussinesq": _band(0.00069, 0.0065, 0.00015, 0.00021, row=1e-8),
}
LIMITS_BOUNDARY_PIECEWISE = {
    "modflow6": _band(0.013, 0.067, 0.0055, 0.0078),
    "modflow_nwt": _band(0.013, 0.067, 0.0055, 0.0078),
    "modflow6_irregular_tri": _band(0.013, 0.067, 0.0055, 0.0078),
    "modflow6_voronoi": _band(0.012, 0.067, 0.0055, 0.0078),
    "boussinesq_local": _band(0.013, 0.067, 0.0055, 0.0078, row=1e-8),
    "boussinesq": _band(0.0032, 0.017, 0.0015, 0.0021, row=1e-8),
}
LIMITS_BOUNDARY_PERIODIC = {
    "modflow6": _band(0.0067, 0.054, 0.0064, 0.02, decay=0.12, lag=0.155),
    "modflow_nwt": _band(0.0067, 0.054, 0.0064, 0.02, decay=0.12, lag=0.155),
    "modflow6_irregular_tri": _band(0.0067, 0.057, 0.0064, 0.02, decay=0.12, lag=0.143),
    "modflow6_voronoi": _band(0.0067, 0.054, 0.0064, 0.02, decay=0.119, lag=0.143),
    "boussinesq_local": _band(0.0067, 0.057, 0.0064, 0.02, row=1e-8, decay=0.12, lag=0.15),
    "boussinesq": _band(0.0022, 0.015, 0.0019, 0.0036, row=1e-8, decay=0.038, lag=0.049),
}

# The water balance bar per case: MODFLOW 6 reads its own percent discrepancy up to 0.018 % on
# the periodic recharge and up to 0.045 % where the west head steps (MODFLOW-NWT and the PETSc
# engine close below 1e-4 % on the same runs), so those cases raise the grid default of 0.01 %.
BUDGET_LIMIT_PERIODIC = 0.02
BUDGET_LIMIT_BOUNDARY_STEP = 0.05
BUDGET_LIMIT_PIECEWISE = 0.02

# MODFLOW-NWT stagnates at h / 2 on the deep and the periodic recharge with the MODERATE
# linear preset of the grid closure; COMPLEX (BiCGSTAB + ILUT) converges there.
NWT_COMPLEX = {"modflow_nwt": {"complexity": "complex"}}

# The reference of the shallow recharge step holds T at K b_ref while the solver uses the true
# saturated thickness: under the 0.145 m mound the error floors at about 8e-4 m, so e(h) stops halving with h and the measured order is 0.72.
WHY_STEP_FLOOR = (
    "The exact solution holds T at K b_ref; the 0.145 m mound makes the true thickness differ, "
    "which floors the error at about 8e-4 m (measured order 0.72 from h = 2 m to h = 1 m)."
)

# The reference holds T at K b_ref while the aquifer breathes by +/-0.25 m on 10 m.
WHY_TIDE_FLOOR = (
    "The reference holds T at K b_ref while the tide swings the thickness by +/-0.25 m on 10 m, "
    "which floors the error near 1e-3 m. The one-step-per-hour solvers read an order of 0.86; the "
    "PETSc engine cuts its own steps, starts at the floor and reads 0.47."
)

CASES = {
    "linearized_unconfined_recharge_step_1d": _recharge_case(
        "linearized_unconfined_recharge_step_1d",
        "Recharge step, 10 mm/day on a 10 m aquifer",
        TOP_M,
        BASE_HEAD_M,
        B_REF_M,
        SY,
        STEP_PERIOD_S,
        STEP_NPER,
        np.full(STEP_NPER, RECHARGE_M_S),
        LIMITS_RECHARGE_STEP,
        order=None,
        why=WHY_STEP_FLOOR,
    ),
    "linearized_unconfined_recharge_step_deep_1d": _recharge_case(
        "linearized_unconfined_recharge_step_deep_1d",
        "Recharge step, 10 mm/day on a 100 m aquifer",
        TOP_DEEP_M,
        BASE_HEAD_DEEP_M,
        B_REF_DEEP_M,
        SY,
        STEP_PERIOD_S,
        STEP_NPER,
        np.full(STEP_NPER, RECHARGE_M_S),
        LIMITS_RECHARGE_STEP_DEEP,
        options=NWT_COMPLEX,
    ),
    "linearized_unconfined_recharge_periodic_1d": _recharge_case(
        "linearized_unconfined_recharge_periodic_1d",
        "Sinusoidal recharge, 5 + 5 mm/day every 10 days",
        TOP_M,
        BASE_HEAD_M,
        B_REF_M,
        SY,
        PERIODIC_PERIOD_S,
        PERIODIC_NPER,
        PERIODIC_RECHARGE_M_S,
        LIMITS_RECHARGE_PERIODIC,
        options=NWT_COMPLEX,
        slow=True,
        budget_limit=BUDGET_LIMIT_PERIODIC,
    ),
    "linearized_unconfined_boundary_step_1d": _boundary_case(
        "linearized_unconfined_boundary_step_1d",
        "West head step to 10.10 m",
        B_REF_M,
        SY,
        BOUNDARY_PERIOD_S,
        BOUNDARY_STEP_NPER,
        np.full(BOUNDARY_STEP_NPER, WEST_STEP_HEAD_M),
        LIMITS_BOUNDARY_STEP,
        budget_limit=BUDGET_LIMIT_BOUNDARY_STEP,
    ),
    "linearized_unconfined_boundary_piecewise_1d": _boundary_case(
        "linearized_unconfined_boundary_piecewise_1d",
        "Piecewise west head, six levels of 2 days",
        B_REF_M,
        SY,
        BOUNDARY_PERIOD_S,
        PIECEWISE_NPER,
        WEST_PIECEWISE_HEADS_M,
        LIMITS_BOUNDARY_PIECEWISE,
        budget_limit=BUDGET_LIMIT_PIECEWISE,
    ),
    "linearized_unconfined_boundary_periodic_1d": Case(
        id="linearized_unconfined_boundary_periodic_1d",
        title="Daily sea tide of 0.25 m at the west side",
        source="Ferris (1951)",
        needs=frozenset({"west", "east", "head_rule"}),
        h=CELL_M,
        primary="space_time_rmse",
        build=build_tide,
        compare=compare_tide,
        limits=LIMITS_BOUNDARY_PERIODIC,
        order=0.4,
        why=WHY_TIDE_FLOOR,
        slow=True,
    ),
}
