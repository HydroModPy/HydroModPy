"""The time series files (TS6) of MODFLOW 6, for a forcing that changes in time.

A forcing of a lake or a reach reaches MODFLOW 6 in one of two forms: a row in each period where
its value changes, or a named series in a file of its own, which the period rows only name. The
file is shorter when there are many periods. `use_ts6` chooses, from [solver] `lak_forcing_mode`
and `ts6_min_periods`. A value holds from its time to the next one (`stepwise`), and times are in
s from the start of the run.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

from hydromodpy.errors import SolverError
from hydromodpy.time import TimeAxis, lengths

MAX_TS6_NAME_LEN = 16
"""TS6 series names stay within the MF6 16-character identifier convention."""


@dataclass(frozen=True)
class Ts6Series:
    """One named external TS6 series: `times` are simulation-relative, strictly increasing."""

    name: str
    times: tuple[float, ...]
    values: tuple[float, ...]
    interpolation: str = "stepwise"
    sfac: float | None = None


def _refuse_ts6(message: str) -> None:
    raise SolverError(f"TS6 {message}", code="E405")


def build_ts6_table(series: Sequence[Ts6Series]) -> tuple[list, list, list]:
    """Pack series that share one time axis into FloPy TS6 records.

    Returns the `timeseries` rows (one per time, the time then one column per series),
    the name record and the interpolation-method record.
    """
    if not series:
        _refuse_ts6("needs at least one series.")
    reference = series[0].times
    if not reference:
        _refuse_ts6("series must declare at least one time.")
    for earlier, later in zip(reference, reference[1:], strict=False):
        if later <= earlier:
            _refuse_ts6(f"times must be strictly increasing; got {earlier} then {later}.")
    names = [s.name for s in series]
    if len(set(names)) != len(names):
        _refuse_ts6(f"series names must be unique; got {names}.")
    for s in series:
        if not s.name:
            _refuse_ts6("series name must be non-empty.")
        if len(s.name) > MAX_TS6_NAME_LEN:
            _refuse_ts6(f"series name '{s.name}' exceeds the {MAX_TS6_NAME_LEN}-char convention.")
        if s.times != reference:
            _refuse_ts6(
                f"all series in one file must share one time axis; "
                f"'{s.name}' differs from '{series[0].name}'."
            )
        if len(s.values) != len(reference):
            _refuse_ts6(f"series '{s.name}' has {len(s.values)} values for {len(reference)} times.")
    timeseries = [
        [float(reference[i]), *(float(s.values[i]) for s in series)] for i in range(len(reference))
    ]
    return timeseries, [s.name for s in series], [str(s.interpolation) for s in series]


def attach_time_series(package, series: Sequence[Ts6Series], *, filename: str) -> None:
    """Attach one TS6 file of named series to a built package through its `.ts` child."""
    timeseries, namerecord, methodrecord = build_ts6_table(series)
    ts = getattr(package, "ts", None)
    if ts is None:
        raise SolverError(
            f"{type(package).__name__} has no '.ts' child package; it does not support TS6 "
            "time series.",
            code="E405",
        )
    sfacrecord = (
        None
        if all(s.sfac is None for s in series)
        else [[float(s.sfac) if s.sfac is not None else 1.0] for s in series]
    )
    ts.initialize(
        time_series_namerecord=namerecord,
        interpolation_methodrecord=methodrecord,
        sfacrecord=sfacrecord,
        timeseries=timeseries,
        filename=filename,
    )


def use_ts6(nper: int, mode: str, ts6_min_periods: int) -> bool:
    """Whether a non-constant forcing goes to an external TS6 file."""
    if nper <= 1 or mode == "inline":
        return False
    if mode == "ts6":
        return True
    return nper > ts6_min_periods


def times_and_values(time: TimeAxis, values: np.ndarray) -> tuple[tuple, tuple]:
    """The TS6 axis covering the whole simulation, one breakpoint per period start."""
    perlen = lengths(time)
    cumulative = np.cumsum(perlen)
    starts = np.concatenate(([0.0], cumulative[:-1]))
    times = tuple(float(t) for t in starts) + (float(cumulative[-1]),)
    vals = tuple(float(v) for v in values) + (float(values[-1]),)
    return times, vals


def changed_rows(
    rows: dict[int, list], number: int, keyword: str, values: np.ndarray, nper: int
) -> None:
    """One row in each period where the value differs from the previous period."""
    previous = None
    for kper in range(min(values.size, nper)):
        value = float(values[kper])
        if previous is None or value != previous:
            rows.setdefault(kper, []).append([int(number), keyword, value])
            previous = value
