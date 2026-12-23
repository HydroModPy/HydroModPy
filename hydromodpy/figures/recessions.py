"""Baseflow recession analysis on the Brutsaert-Nieber plane: `-dQ/dt` against `Q`.

During periods without recharge, a draining unconfined aquifer controls its own baseflow
decline so every falling limb collapses onto a power law (Brutsaert and Nieber 1977),

    -dQ / dt = a * Q^b,

where `Q` is discharge (m3 s-1) and `-dQ/dt` is the recession rate (m3 s-2 in tables,
m3 s-1 day-1 on figures). The non-linear Boussinesq (1904) solution predicts:

- early time: `b = 3`,
- late time:  `b = 3/2` with `a = 4.804 * (sides / 2) * K^(1/2) * L / (Sy * A^(3/2))`,
- linear law: `b = 1` (exponential reservoir),

where `K` is hydraulic conductivity (m s-1), `Sy` specific yield (-), both means over the
saturated volume of the catchment at the last period, `L` draining stream
length (m), `A` aquifer area (m2) and `sides` the number of draining banks (2 symmetric, 1 for
a single hillslope). The lower envelope (the 5th percentile of residuals by default) isolates pure groundwater
drainage from faster losses.
"""

from __future__ import annotations

from typing import Annotated, Literal

import numpy as np
import pandas as pd
from matplotlib.figure import Figure
from matplotlib.ticker import LogFormatterSciNotation, LogLocator
from pydantic import Field

from hydromodpy.budget import catchment_rows
from hydromodpy.errors import DisplayError, HmpError, NotFoundError
from hydromodpy.options import expert, user
from hydromodpy.runs.run import Run
from hydromodpy.runs.score import observed_on, record_of

from . import theme
from .backdrop import outline_of
from .quantities import MM_PER_DAY, shown
from .timeseries import catchment_recharge, record_on
from .zones import saturated_thickness, zone_area, zone_cells

SECONDS_PER_DAY = 86_400.0
BRUTSAERT_NIEBER_CONSTANT = 4.804  # Brutsaert and Nieber (1977) late-time non-linear drainage
NETWORK_TABLES = ("stream_network", "stream_network_observed")
A_UNIT = r"m$^{-3/2}$ day$^{-1/2}$"
REFERENCE_SLOPES = {
    3.0: ((0, (3, 1, 1, 1)), "b = 3 (early time)"),
    1.5: ("--", "b = 3/2 (late time)"),
    1.0: (":", "b = 1 (linear reservoir)"),
}
"""The recession exponents of the theory, each with its line and its name."""

Station = Annotated[
    str | None,
    "gauge for observed discharge, needed when the run has several",
    user(unset="the only one"),
]
MinPoints = Annotated[int, "fewest falling steps that define a slope", expert(ge=2)]
Outflow = Annotated[
    Literal["auto", "discharge", "constant_head"],
    "simulated outflow series: discharge, constant_head, or auto",
]
MaxRecharge = Annotated[
    float | None,
    "largest recharge rate kept as dry (mm/day); 0 keeps zero-recharge steps only, None keeps all",
    expert(unit="mm/day", unset="every falling step is kept"),
]
Skip = Annotated[int, "leading periods dropped before extracting recessions", Field(ge=0)]
StreamLength = Annotated[
    float | None,
    "draining stream length in m; read from the run when unset",
    user(gt=0.0, unit="m", unset="read from the run"),
]
Sides = Annotated[
    Literal[1, 2] | None,
    "draining banks: 2 symmetric, 1 hillslope, None automatic",
    user(unset="found from the run"),
]


# -- science ----------------------------------------------------------------------------------


def brutsaert_nieber_coefficient(
    *, k: float, sy: float, stream_length: float, area: float, sides: int = 2
) -> float:
    """Late-time Brutsaert-Nieber recession coefficient `a` in SI (`m^-3/2 s^-1/2`).

    For `-dQ/dt = a Q^(3/2)` with `Q` in m3 s-1 and `t` in s: `k` in m s-1, `sy` dimensionless,
    `stream_length` in m, `area` in m2, `sides` in {1, 2}.

    Parameters
    ----------
    k : float
        Hydraulic conductivity of the catchment, in m/s, from `figures.recessions._zone_mean`.
    sy : float
        Specific yield of the catchment, dimensionless, from `figures.recessions._zone_mean`.
    stream_length : float
        Draining stream length, in m, from `figures.recessions._stream_geometry`.
    area : float
        Aquifer area, in m2, from `figures.zones.zone_area`.
    sides : int, optional
        Number of draining banks, 2 for a symmetric stream and 1 for a single hillslope. Set in
        `figures.recessions._theoretical_line_of_run`.

    Returns
    -------
    float
        Coefficient `a`, in SI.
    """
    return BRUTSAERT_NIEBER_CONSTANT * (sides / 2.0) * (k**0.5) * stream_length / (sy * area**1.5)


def recession_cloud(
    discharge: np.ndarray,
    times_s: np.ndarray,
    recharge: np.ndarray | None = None,
    *,
    max_recharge_m_s: float | None = 0.0,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Extract `(Q, -dQ/dt, step_recharge, step_index)` on falling limbs, all in SI.

    Uses forward step differences at the midpoint discharge `Q = (Q_i + Q_{i+1}) / 2`. When
    `recharge` and `max_recharge_m_s` are given, keeps only transitions where both adjacent
    periods have recharge `<= max_recharge_m_s`.

    Parameters
    ----------
    discharge : np.ndarray
        Discharge series, in m3/s.
    times_s : np.ndarray
        Time of each value of `discharge`, in s. Set in `figures.recessions.recession_table`.
    recharge : np.ndarray | None, optional
        Recharge rate of each period, in m/s, None to apply no filter, from
        `figures.recessions._recharge_rate`.
    max_recharge_m_s : float | None, optional
        Largest recharge of both adjacent periods kept, in m/s, None to apply no filter. Set in
        `figures.recessions.recession_table`.

    Returns
    -------
    flow : np.ndarray
        Mean discharge of each kept step, in m3/s.
    rate : np.ndarray
        Recession rate `-dQ/dt` of each kept step, in m3/s2.
    step_recharge : np.ndarray
        Larger recharge of the two periods of each kept step, in m/s, NaN when `recharge` is None.
    step_index : np.ndarray
        Index of each kept step in the series.
    """
    q, t = np.asarray(discharge, dtype=float), np.asarray(times_s, dtype=float)
    if q.size < 2:
        empty = np.empty(0, dtype=float)
        return empty, empty, empty, np.empty(0, dtype=np.int64)
    dt = np.diff(t)
    rate = np.divide(-np.diff(q), dt, out=np.full(q.size - 1, np.nan), where=dt > 0.0)
    mid = 0.5 * (q[:-1] + q[1:])
    step_r = np.full(q.size - 1, np.nan)
    keep = np.isfinite(rate) & np.isfinite(mid) & (rate > 0.0) & (mid > 0.0)
    if recharge is not None:
        r = np.asarray(recharge, dtype=float)
        step_r = np.maximum(r[:-1], r[1:])
        if max_recharge_m_s is not None:
            keep &= np.isfinite(step_r) & (step_r <= float(max_recharge_m_s))
    idx = np.flatnonzero(keep)
    return mid[idx], rate[idx], step_r[idx], idx


def fit_recession(
    flow: np.ndarray, rate: np.ndarray, *, quantile: float = 0.05, min_points: int = 3
) -> tuple[float, float, float] | None:
    """Fit `-dQ/dt = a Q^b` in log-log space and its lower envelope `(a, b, a_envelope)` in SI.

    Parameters
    ----------
    flow : np.ndarray
        Discharge of the falling steps, in m3/s, from `figures.recessions.recession_cloud`.
    rate : np.ndarray
        Recession rate of the falling steps, in m3/s2, from `figures.recessions.recession_cloud`.
    quantile : float, optional
        Quantile of the residuals the lower envelope passes through.
    min_points : int, optional
        Fewest points that define a fit.

    Returns
    -------
    tuple[float, float, float] | None
        Tuple (a, b, a_envelope) in SI, None with fewer than `min_points` points.
    """
    if flow.size < min_points:
        return None
    log_q, log_r = np.log(flow), np.log(rate)
    slope, intercept = np.polyfit(log_q, log_r, 1)
    env_intercept = float(np.percentile(log_r - slope * log_q, 100.0 * quantile))
    return float(np.exp(intercept)), float(slope), float(np.exp(env_intercept))


# -- table and figure -------------------------------------------------------------------------


def recession_table(
    run: Run,
    *,
    station: Station = None,
    outflow: Outflow = "auto",
    max_recharge: MaxRecharge = 0.0,
    skip: Skip = 0,
    min_points: MinPoints = 3,
) -> pd.DataFrame:
    """Build the recession points of a run, in SI.

    Falling steps are kept on the periods with a recharge of at most `max_recharge`, or all of them
    when it is None. Observed rows are included when the run holds a gauge record.

    Parameters
    ----------
    run : Run
        Run whose outflow and recharge are read.
    station : Station, optional
        Gauge of the observed discharge, needed when the run has several.
    outflow : Outflow, optional
        Simulated outflow series, "discharge", "constant_head" or "auto".
    max_recharge : MaxRecharge, optional
        Largest recharge rate kept as dry, in mm/day. 0 keeps zero-recharge steps only, None keeps
        all.
    skip : Skip, optional
        Number of leading periods dropped before extracting recessions.
    min_points : MinPoints, optional
        Fewest falling steps that define a slope.

    Returns
    -------
    pd.DataFrame
        Columns `source`, `time`, `discharge` (m3/s), `recession_rate` (m3/s2) and `recharge` (m/s).

    Raises
    ------
    DisplayError
        When `skip` is negative, the run has too few periods or falling steps, or a station is given
        for a fixed-head outflow.
    """
    if skip < 0:
        raise DisplayError(f"skip must be non-negative, got {skip}", code="E700")
    bounds = np.asarray(run.dataset()["time_bounds"].values)
    if bounds.shape[0] < min_points + 1:
        raise DisplayError(
            f"{run.name} has {bounds.shape[0]} period(s), a recession needs {min_points + 1} at least",
            code="E700",
        )
    times_s = (bounds[:, 1] - bounds[0, 0]) / np.timedelta64(1, "s")
    mid_times = bounds[:-1, 1] + (bounds[1:, 1] - bounds[:-1, 1]) / 2
    recharge = _recharge_rate(run, bounds.shape[0])
    r_slice = None if recharge is None else recharge[skip:]
    limit = None if max_recharge is None else float(max_recharge) / MM_PER_DAY

    kind, sim_q = _simulated_outflow(run, outflow, times_s[skip:], r_slice, limit, skip, min_points)
    flow, rate, step_r, idx = recession_cloud(
        sim_q[skip:], times_s[skip:], r_slice, max_recharge_m_s=limit
    )
    if flow.size < min_points:
        hint = ""
        if r_slice is not None and max_recharge is not None and np.isfinite(r_slice).any():
            low = float(np.nanmin(r_slice)) * MM_PER_DAY
            hint = f" with recharge <= {max_recharge:g} mm/day (lowest is {low:.3g} mm/day); raise max_recharge or set None"
        raise DisplayError(
            f"{run.name} has only {flow.size} falling step(s) in {kind} (needs {min_points}){hint}",
            code="E700",
        )
    rows = [
        pd.DataFrame(
            {
                "source": "simulated",
                "time": mid_times[skip + idx],
                "discharge": flow,
                "recession_rate": rate,
                "recharge": step_r,
            }
        )
    ]
    if kind == "constant_head" and station is not None:
        raise DisplayError(
            f"the outflow of {run.name} leaves by its fixed heads, no gauge measures it: "
            "leave station out, or ask for outflow = 'discharge'",
            code="E700",
        )
    if kind == "discharge":
        obs_q = _observed_discharge(run, bounds, station)
        if obs_q is not None:
            o_flow, o_rate, o_r, o_idx = recession_cloud(
                obs_q[skip:], times_s[skip:], r_slice, max_recharge_m_s=limit
            )
            if o_flow.size:
                rows.append(
                    pd.DataFrame(
                        {
                            "source": "observed",
                            "time": mid_times[skip + o_idx],
                            "discharge": o_flow,
                            "recession_rate": o_rate,
                            "recharge": o_r,
                        }
                    )
                )
    table = pd.concat(rows, ignore_index=True)
    table.attrs["outflow"] = kind
    table.attrs["filtered"] = recharge is not None and max_recharge is not None
    return table


def recession(
    run: Run,
    *,
    station: Station = None,
    outflow: Outflow = "auto",
    max_recharge: MaxRecharge = 0.0,
    skip: Skip = 0,
    stream_length: StreamLength = None,
    sides: Sides = None,
    min_points: MinPoints = 3,
    envelope_quantile: Annotated[
        float,
        "quantile of the residuals the lower envelope of the simulated cloud passes through",
        expert(ge=0.0, le=1.0, unit="-"),
    ] = 0.05,
    slopes: Annotated[
        tuple[float, ...],
        "exponents b of the theoretical lines drawn through the median of the cloud",
        expert(unit="-"),
    ] = (3.0, 1.5, 1.0),
    width: theme.Width = "medium",
    style: theme.Look = theme.Style(),
) -> Figure:
    """Recession rate `-dQ/dt` against discharge `Q` on log-log axes (Brutsaert and Nieber 1977).

    Plots dry-period falling limbs (`recharge <= max_recharge`) for simulated (blue) and observed
    (dark grey) discharge with their power-law fits, the lower envelope of the simulated cloud,
    the theoretical slopes (`b = 3` early, `3/2` late, `1` linear) through the simulated
    median, and the Boussinesq late-time line from the run's K, Sy, area and stream length.

    Parameters
    ----------
    run : Run
        Run whose recession is drawn.
    station : Station, optional
        Gauge of the observed discharge, needed when the run has several.
    outflow : Outflow, optional
        Simulated outflow series, "discharge", "constant_head" or "auto".
    max_recharge : MaxRecharge, optional
        Largest recharge rate kept as dry, in mm/day. 0 keeps zero-recharge steps only, None keeps
        all.
    skip : Skip, optional
        Number of leading periods dropped before extracting recessions.
    stream_length : StreamLength, optional
        Draining stream length, in m, None to read it from the run.
    sides : Sides, optional
        Number of draining banks, 2 symmetric or 1 hillslope, None to find it from the run.
    min_points : MinPoints, optional
        Fewest falling steps that define a slope.
    envelope_quantile : float, optional
        Quantile of the residuals the lower envelope of the simulated cloud passes through.
    slopes : tuple[float, ...], optional
        Exponents `b` of the theoretical lines drawn through the median of the cloud.
    width : theme.Width, optional
        Width on the page, 85, 120 or 180 mm.
    style : theme.Look, optional
        Look shared by every figure, from `[figures.style]`.

    Returns
    -------
    Figure
        Recession plot on log-log axes.
    """
    table = recession_table(
        run,
        station=station,
        outflow=outflow,
        max_recharge=max_recharge,
        skip=skip,
        min_points=min_points,
    )
    kind = str(table.attrs.get("outflow", "discharge"))
    fig, axes = theme.new_figure(width, 0.78, style=style)
    ax = axes[0, 0]

    for role in ("observed", "simulated"):
        sub = table[table["source"] == role]
        if sub.empty:
            continue
        flow, rate_si = sub["discharge"].to_numpy(float), sub["recession_rate"].to_numpy(float)
        colour = getattr(style.colours, role)
        ax.scatter(
            flow, rate_si * SECONDS_PER_DAY, s=9, color=colour, alpha=0.55, linewidths=0, zorder=3
        )
        fit = fit_recession(flow, rate_si, quantile=envelope_quantile, min_points=min_points)
        if fit is None:
            continue
        a_si, slope, a_env_si = fit
        grid = np.geomspace(flow.min(), flow.max(), 40)
        ax.plot(
            grid, a_si * SECONDS_PER_DAY * grid**slope, color=colour, linewidth=style.data_line_width,
            label=f"{role}, b = {slope:.2f} ({flow.size})", zorder=4,
        )  # fmt: skip
        if role == "simulated":
            ax.plot(
                grid, a_env_si * SECONDS_PER_DAY * grid**slope, color=colour, linestyle="-.",
                linewidth=0.9, alpha=0.85, label=f"lower envelope ({envelope_quantile:.0%})", zorder=4,
            )  # fmt: skip

    sim = table[table["source"] == "simulated"]
    s_flow, s_rate = (
        sim["discharge"].to_numpy(float),
        sim["recession_rate"].to_numpy(float) * SECONDS_PER_DAY,
    )
    all_rate = table["recession_rate"].to_numpy(float) * SECONDS_PER_DAY
    y_lo, y_hi = 0.4 * float(all_rate.min()), 2.5 * float(all_rate.max())
    anchor_q, anchor_r = float(np.median(s_flow)), float(np.median(s_rate))
    grid = np.geomspace(s_flow.min(), s_flow.max(), 60)
    for slope in slopes:
        dashes, text = REFERENCE_SLOPES.get(slope, ("-.", f"b = {slope:g}"))
        y = anchor_r * (grid / anchor_q) ** slope
        inside = (y >= y_lo) & (y <= y_hi)
        if inside.sum() >= 2:
            ax.plot(
                grid[inside],
                y[inside],
                linestyle=dashes,
                color=style.colours.reference,
                linewidth=0.8,
                label=text,
                zorder=2,
            )

    a_si, used_sides, missing = _theoretical_line_of_run(run, kind, stream_length, sides)
    if a_si is not None:
        a_day = a_si * SECONDS_PER_DAY**0.5
        ax.plot(
            grid, a_si * SECONDS_PER_DAY * grid**1.5, color=style.colours.other, linestyle="--",
            linewidth=style.data_line_width, zorder=2,
            label=f"Brutsaert-Nieber ({used_sides} bank{'s' if used_sides == 2 else ''})\na = {a_day:.2e} {A_UNIT}",
        )  # fmt: skip
    else:
        theme.note(ax, f"No theoretical line: missing {', '.join(missing)}.", x=0.02, y=0.98)

    ax.set_xscale("log")
    ax.set_yscale("log")
    flow_unit = shown("discharge").unit
    xlabel = (
        f"Fixed-head outflow ({flow_unit})" if kind == "constant_head" else shown("discharge").title
    )
    theme.dress(ax, xlabel=xlabel, ylabel=r"Recession rate, $-dQ/dt$ (m$^3$ s$^{-1}$ day$^{-1}$)")
    ax.tick_params(which="minor", labelsize=style.small_text_size)
    for axis in (ax.xaxis, ax.yaxis):
        axis.set_minor_locator(LogLocator(subs=(2.0, 5.0)))
        axis.set_minor_formatter(LogFormatterSciNotation(minor_thresholds=(2.0, 2.0)))
    note = "all falling steps"
    if table.attrs["filtered"]:
        note = f"recharge $\\leq$ {max_recharge:g} mm day$^{{-1}}$"
    theme.title(ax, "Baseflow recession", note)
    ax.legend(
        loc="lower center",
        bbox_to_anchor=(0.5, 1.07),
        ncol=2,
        fontsize=style.small_text_size,
        frameon=False,
    )
    return theme.signed(fig, run)


# -- run readers ------------------------------------------------------------------------------


def _simulated_outflow(
    run: Run,
    outflow: str,
    times_s: np.ndarray,
    recharge: np.ndarray | None,
    limit: float | None,
    skip: int,
    min_points: int,
) -> tuple[str, np.ndarray]:
    """Give the simulated outflow series of a run and the kind it comes from.

    Parameters
    ----------
    run : Run
        Run whose discharge or budget is read.
    outflow : str
        "discharge", "constant_head" or "auto".
    times_s : np.ndarray
        Times of the periods after `skip`, in s. Set in `figures.recessions.recession_table`.
    recharge : np.ndarray | None
        Recharge rate of the periods after `skip`, in m/s, or None, from
        `figures.recessions._recharge_rate`.
    limit : float | None
        Largest recharge kept as dry, in m/s, or None. Set in `figures.recessions.recession_table`.
    skip : int
        Number of leading periods dropped.
    min_points : int
        Fewest falling steps the discharge needs to be chosen with "auto".

    Returns
    -------
    kind : str
        "discharge" or "constant_head".
    flow : np.ndarray
        Outflow of each period, in m3/s, `skip` periods included.

    Raises
    ------
    DisplayError
        When the run lacks the series or the budget asked for.
    """
    if outflow == "constant_head":
        return "constant_head", _budget_outflow(run, "budget_constant_head")
    try:
        q_stream: np.ndarray | None = run.series("discharge", "catchment").to_numpy(dtype=float)
    except NotFoundError:
        q_stream = None
    if outflow == "discharge":
        if q_stream is None:
            raise DisplayError(f"{run.name} has no discharge series", code="E700")
        return "discharge", q_stream
    if q_stream is not None:
        flow, _, _, _ = recession_cloud(q_stream[skip:], times_s, recharge, max_recharge_m_s=limit)
        if flow.size >= min_points:
            return "discharge", q_stream
    try:
        chd = _budget_outflow(run, "budget_constant_head")
    except DisplayError:
        chd = None
    if chd is not None and np.any(chd > 0.0):
        return "constant_head", chd
    if q_stream is not None:
        return "discharge", q_stream
    raise DisplayError(
        f"{run.name} has neither discharge series nor constant-head outflow", code="E700"
    )


def _budget_outflow(run: Run, term: str) -> np.ndarray:
    """Read the outflow of one term of the catchment budget, ordered by timestep.

    Parameters
    ----------
    run : Run
        Run whose table `budgets` is read.
    term : str
        Name of the budget term, such as `budget_constant_head`.

    Returns
    -------
    np.ndarray
        Outgoing flux of each timestep, in m3/s.

    Raises
    ------
    DisplayError
        When the run has no `budgets` table or no row of the term.
    """
    if "budgets" not in run.tables():
        raise DisplayError(f"{run.name} has no budgets table for {term}", code="E700")
    rows = catchment_rows(run.table("budgets"))
    sub = rows[rows["term"] == term].sort_values("timestep")
    if sub.empty:
        raise DisplayError(f"{run.name} has no {term} rows in budgets", code="E700")
    return sub["flux_out"].to_numpy(dtype=float)


def _recharge_rate(run: Run, n_steps: int) -> np.ndarray | None:
    """Read the recharge of the catchment on each period.

    Parameters
    ----------
    run : Run
        Run whose recharge is read.
    n_steps : int
        Number of periods of the run. From `Run.dataset`.

    Returns
    -------
    np.ndarray | None
        Recharge of each period, in m/s, None when it cannot be read or has another length.
    """
    try:
        found = catchment_recharge(run)
    except HmpError:  # no budget: every falling step is kept, as the title says
        return None
    return found if len(found) == n_steps else None


def _observed_discharge(run: Run, bounds: np.ndarray, station: str | None) -> np.ndarray | None:
    """Read the gauge record on the periods of the run.

    Several gauges and no `station` are refused.

    Parameters
    ----------
    run : Run
        Run that holds the record.
    bounds : np.ndarray
        Start and end date of each period, (time, 2). From `Run.dataset`.
    station : str | None
        Gauge asked for, None when none was asked.

    Returns
    -------
    np.ndarray | None
        Observed discharge on each period, None when the run keeps none and no station was asked.
    """
    seconds = bounds.astype("datetime64[s]")
    starts, ends = seconds[:, 0], seconds[:, 1]
    values = record_on(run, "discharge", station, starts, ends, None)
    if values is None and station is not None:  # a named gauge must give its measure, or say why
        values = observed_on(
            starts, ends, "discharge", record_of(run, "discharge", station), None
        ).values
    return values


def _theoretical_line_of_run(
    run: Run, kind: str, stream_length: float | None, sides: int | None
) -> tuple[float | None, int, list[str]]:
    """Compute the late-time Brutsaert-Nieber coefficient of a run.

    Parameters
    ----------
    run : Run
        Run whose properties and area are read.
    kind : str
        Kind of the outflow, "discharge" or "constant_head", from
        `figures.recessions._simulated_outflow`.
    stream_length : float | None
        Draining stream length in m, None to read it from the run.
    sides : int | None
        Number of draining banks, None to find it from the run.

    Returns
    -------
    a : float | None
        Coefficient `a` in SI, None when a quantity is missing.
    used_sides : int
        Number of banks used.
    missing : list[str]
        Names of the missing quantities.
    """
    k = _zone_mean(run, "hydraulic_conductivity")
    sy = _zone_mean(run, "specific_yield")
    area = zone_area(run)
    length, auto_sides = _stream_geometry(run, kind, stream_length)
    used_sides = auto_sides if sides is None else sides
    missing = [
        label
        for label, ok in (
            ("hydraulic conductivity", k is not None),
            ("specific yield", sy is not None),
            ("aquifer area", area > 0.0),
            ("stream length", length is not None),
        )
        if not ok
    ]
    if missing:
        return None, used_sides, missing
    return (
        brutsaert_nieber_coefficient(k=k, sy=sy, stream_length=length, area=area, sides=used_sides),
        used_sides,
        [],
    )


def _zone_mean(run: Run, name: str) -> float | None:
    """The mean of a property over the water of the catchment, None when it is not positive.

    Each cell and layer weighs its area times its saturated thickness, so a thin top layer does not
    count as much as a thick deep one.

    Parameters
    ----------
    run : Run
        Run whose field is read.
    name : str
        Name of the property field.

    Returns
    -------
    float | None
        Mean weighted by cell area times saturated thickness, None when the field is missing or the
        mean is not positive.
    """
    try:
        values = np.asarray(run.field(name).values, dtype=float)
        water = saturated_thickness(run) * run.field("cell_area").values * zone_cells(run)
    except NotFoundError:
        return None
    water = np.where(np.isfinite(values), water, 0.0)
    if not water.sum() > 0.0:
        return None
    mean = float(np.average(np.where(water > 0.0, values, 0.0), weights=water))
    return mean if mean > 0.0 else None


def _stream_geometry(run: Run, kind: str, stream_length: float | None) -> tuple[float | None, int]:
    """Find the draining stream length and the number of banks of a run.

    Parameters
    ----------
    run : Run
        Run whose grid and stream network are read.
    kind : str
        Kind of the outflow, "discharge" or "constant_head", from
        `figures.recessions._simulated_outflow`.
    stream_length : float | None
        Draining stream length in m, None to read it from the run.

    Returns
    -------
    length : float | None
        Draining stream length, in m, None when the run gives none.
    sides : int
        Number of draining banks, 1 or 2.

    Raises
    ------
    DisplayError
        When `stream_length` is not positive.
    """
    if stream_length is not None and stream_length <= 0.0:
        raise DisplayError(f"stream_length = {stream_length:g} m, give a length", code="E700")
    # A 1-D hillslope strip that drains into a fixed head on one end has one bank, as wide as it is.
    if kind == "constant_head":
        grid = run.grid()
        if grid.shape is not None and 1 in grid.shape:
            width = float(np.ptp(grid.vertices[:, :2], axis=0).min())
            return width if stream_length is None else float(stream_length), 1
    if stream_length is not None:
        return float(stream_length), 2
    for name in NETWORK_TABLES:
        if name in run.tables():
            frame = run.table(name)
            if len(frame):  # each stretch once, and only over the area of the law
                zone = outline_of(run.grid(), zone_cells(run))
                return float(frame.geometry.union_all().intersection(zone).length), 2
    return None, 2


FIGURES = {"recession": recession}
"""The figures of this family."""
