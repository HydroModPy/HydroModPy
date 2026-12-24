"""A quantity along the periods of a run: a pumping rate, a tide, the rain on a lake.

A `Series` is written in one of six ways, and `period_values` gives one SI value per period
(m3/s for `discharge`, m/s for `velocity`, m for `length`):

    "0.8 mm/day"                                      one value for the whole run
    [1, 2, 3]                                         one value per period
    { path = "q.csv", unit = "m3/day" }               a dated record
    { by_month = [12 values], unit = "mm/day" }       a year that repeats
    { by_season = { winter = 1, spring = 2, summer = 0, autumn = 1 }, unit = "mm/day" }
    { pieces = [{ start = 2000-01-01, end = 2001-01-01, value = 1 }, ...], unit = "m3/day" }

A record read with `on_period = "mean"` is a step function averaged over each period
`[t_k, t_{k+1})`, so the time integral is kept:

    sum_k r_k * dt_k = integral_{t_0}^{t_N} r(t) dt

With `on_period = "last"` a period takes the latest sample at or before its start.
"""

from __future__ import annotations

from datetime import datetime
from itertools import pairwise
from pathlib import Path
from typing import Annotated, Any, Literal

import numpy as np
from pydantic import AfterValidator, model_validator

from hydromodpy.data.tables import read_dates
from hydromodpy.errors import ConfigError, DataError
from hydromodpy.events import warn
from hydromodpy.options import Options, rises, user
from hydromodpy.time import TimeAxis, covers, mean_on_periods, starts
from hydromodpy.units import parse, read_si, to_si

# -- period resampling ----------------------------------------------------------------------


def period_values(
    series: Series,
    time: TimeAxis,
    kind: str,
    folder: Path,
    *,
    coverage_policy: str = "refuse",
    label: str = "series",
) -> np.ndarray:
    """One SI value of ``series`` per period, float64 ``(nper,)``.

    ``kind`` is the quantity (`discharge`, `velocity`, `length`), ``label`` the key a refusal names.

    Parameters
    ----------
    series : Series
        Quantity as written in the project.
    time : TimeAxis
        Stress periods of the run.
    kind : str
        Physical kind of the quantity, `discharge`, `velocity`, `length`, `diffusivity`.
    folder : Path
        Folder that a record path is relative to.
    coverage_policy : str, optional
        What to do when a record does not cover a period, `refuse`, `ignore`, or else warn.
    label : str, optional
        Key named in a refusal.

    Returns
    -------
    np.ndarray
        One SI value per period, (nper,).

    Raises
    ------
    ConfigError
        When the series cannot be read on the periods (E101).
    """
    try:
        raw = _raw_values(series, time, Path(folder), coverage_policy, label, kind)
        return np.asarray(to_si(raw, series.unit, kind), dtype=float)
    except ValueError as exc:
        raise ConfigError(f"{label}: {exc}", code="E101") from exc


def _slice_axis(time: TimeAxis, first: int, stop: int) -> TimeAxis:
    """The sub-axis of ``time`` holding periods ``first`` to ``stop - 1``.

    Parameters
    ----------
    time : TimeAxis
        Stress periods of the run.
    first : int
        Index of the first period kept. Set in `model.dated._check_coverage` or
        `model.dated._piece_values`.
    stop : int
        Index after the last period kept. Set in `model.dated._check_coverage` or
        `model.dated._piece_values`.

    Returns
    -------
    TimeAxis
        Axis of the kept periods.
    """
    return TimeAxis(
        start=starts(time)[first],
        ends=time.ends[first:stop],
        steady=time.steady[first:stop],
        nstp=time.nstp[first:stop],
        tsmult=time.tsmult[first:stop],
    )


def _read_csv(series: _Values, folder: Path, label: str):
    """The CSV record of ``series`` as a sorted pandas Series of floats.

    Parameters
    ----------
    series : _Values
        Series with a `path`, from the project.
    folder : Path
        Folder that the record path is relative to.
    label : str
        Key named in a refusal.

    Returns
    -------
    pd.Series
        Values indexed by date in the unit of the series, duplicates averaged.

    Raises
    ------
    ConfigError
        When the file, a column, a number or the dates are missing (E101).
    """
    import pandas as pd

    path = folder / series.path
    if not path.is_file():
        raise ConfigError(f"{label}: no file {path}, check path", code="E101")
    frame = pd.read_csv(path, sep=series.separator)
    frame.index += 2  # the line of each row
    for column in (series.date_column, series.value_column):
        if column not in frame.columns:
            raise ConfigError(
                f"{label}: {path} has no column {column!r}, it has {list(frame.columns)}",
                code="E101",
            )
    stamps = frame[series.date_column]
    try:
        # a row without a date is left out below
        dates = read_dates(stamps.dropna(), path, series.date_format).reindex(stamps.index)
    except DataError as error:
        raise ConfigError(f"{label}: {error.message}", code="E101") from error
    values = pd.to_numeric(frame[series.value_column], errors="coerce")
    if values.isna().any():
        row = values.index[values.isna()][0]
        raise ConfigError(
            f"{label}: line {row} of {path} has no number in {series.value_column!r}, fix it",
            code="E101",
        )
    record = pd.Series(values.to_numpy(dtype=float), index=dates, dtype=float)
    record = record[~record.index.isna()]
    if record.empty:
        raise ConfigError(f"{label}: {path} holds no dated value, check date_format", code="E101")
    record = record.sort_index()
    return record.groupby(level=0).mean() if record.index.has_duplicates else record


def _check_coverage(time: TimeAxis, stamps, policy: str, label: str) -> None:
    """Refuse (or warn on) stress periods the record does not cover, per ``policy``.

    Parameters
    ----------
    time : TimeAxis
        Stress periods of the run.
    stamps : pd.DatetimeIndex
        Dates of the record, from `model.dated._read_csv`.
    policy : str
        What to do on an uncovered period, `refuse`, `ignore`, or else warn.
    label : str
        Key named in a refusal.

    Raises
    ------
    ConfigError
        When a period is not covered and the policy is `refuse` (E101).
    """
    if policy == "ignore" or covers(time, stamps):
        return
    bad = [i for i in range(time.ends.size) if not covers(_slice_axis(time, i, i + 1), stamps)]
    edges = np.concatenate([[starts(time)[0]], time.ends]).astype("datetime64[D]")
    shown = ", ".join(f"{i} [{edges[i]}, {edges[i + 1]})" for i in bad[:5])
    if len(bad) > 5:
        shown += f" and {len(bad) - 5} more"
    msg = f"{label} does not cover stress period(s) {shown}"
    if policy == "refuse":
        raise ConfigError(
            f"{msg}; extend the record, narrow the window of [run] or set outside_record",
            code="E101",
        )
    warn(f"{msg}; taking nearest sample.")


def _record_values(series: _Values, time: TimeAxis, folder: Path, policy: str, label: str):
    """A record on the periods: its mean, which keeps the volume, or its last sample.

    Parameters
    ----------
    series : _Values
        Series with a `path`, from the project.
    time : TimeAxis
        Stress periods of the run.
    folder : Path
        Folder that the record path is relative to.
    policy : str
        What to do on an uncovered period with `on_period = "mean"`.
    label : str
        Key named in a refusal.

    Returns
    -------
    np.ndarray
        One value per period in the unit of the series.

    Raises
    ------
    ConfigError
        When the record is unreadable, does not cover a period, or starts too late (E101).
    """
    record = _read_csv(series, folder, label)
    stamps, values = record.index, record.to_numpy(dtype=float)
    if series.on_period == "mean":
        _check_coverage(time, stamps, policy, label)
        return mean_on_periods(time, stamps, values)
    if stamps.tz is not None:
        stamps = stamps.tz_convert("UTC").tz_localize(None)
    at = np.searchsorted(stamps.to_numpy("datetime64[ns]"), starts(time), side="right") - 1
    if (at < 0).any():
        first = starts(time)[int(np.argmax(at < 0))]
        raise ConfigError(
            f"{label}: no value at or before {first}, start the record earlier", code="E101"
        )
    return values[at]


def _yearly_values(series: _Values, time: TimeAxis) -> np.ndarray:
    """The mean, for each period, of the months it touches.

    Parameters
    ----------
    series : _Values
        Series with `by_month` or `by_season`.
    time : TimeAxis
        Dated stress periods of the run.

    Returns
    -------
    np.ndarray
        One value per period in the unit of the series, (nper,).
    """
    import pandas as pd

    if series.by_month is not None:
        months = list(series.by_month)
    else:
        months = [series.by_season[SEASONS[(m % 12) // 3]] for m in range(1, 13)]
    out = []
    for left, right in zip(starts(time), time.ends, strict=True):
        left, right = pd.Timestamp(left), pd.Timestamp(right)
        first = pd.Timestamp(year=left.year, month=left.month, day=1)
        touched = pd.date_range(first, right, freq="MS", inclusive="left")
        samples = [months[m.month - 1] for m in (touched if len(touched) else [first])]
        out.append(sum(samples) / len(samples))
    return np.asarray(out, dtype=float)


def _piece_values(series: Series, time: TimeAxis, folder: Path, policy: str, label: str, kind: str):
    """Each piece on the periods that start in it.

    Parameters
    ----------
    series : Series
        Series with `pieces`.
    time : TimeAxis
        Stress periods of the run.
    folder : Path
        Folder that a record path is relative to.
    policy : str
        What to do when a record does not cover a period.
    label : str
        Key named in a refusal.
    kind : str
        Physical kind of the quantity.

    Returns
    -------
    np.ndarray
        One value per period in the unit of the series.

    Raises
    ------
    ConfigError
        When no piece holds a period (E101).
    """
    begins = starts(time)
    values = np.full(time.ends.size, np.nan)
    for i, piece in enumerate(series.pieces):
        first = np.datetime64(piece.start, "s")
        last = time.ends[-1] if piece.end is None else np.datetime64(piece.end, "s")
        kept = np.flatnonzero((begins >= first) & (begins < last))
        if kept.size:
            part = _slice_axis(time, int(kept[0]), int(kept[-1]) + 1)
            values[kept] = _raw_values(piece, part, folder, policy, f"{label}.pieces[{i}]", kind)
    if np.isnan(values).any():
        first = begins[int(np.argmax(np.isnan(values)))]
        raise ConfigError(f"{label}: no piece holds {first}, add one", code="E101")
    return values


def _raw_values(
    series: _Values, time: TimeAxis, folder: Path, policy: str, label: str, kind: str
) -> np.ndarray:
    """One value per period in the unit of the series, SI when the text carries its own.

    Parameters
    ----------
    series : _Values
        Series or one of its pieces.
    time : TimeAxis
        Stress periods of the run.
    folder : Path
        Folder that a record path is relative to.
    policy : str
        What to do when a record does not cover a period.
    label : str
        Key named in a refusal.
    kind : str
        Physical kind of the quantity.

    Returns
    -------
    np.ndarray
        One value per period in the unit of the series, SI when the text carries its own.

    Raises
    ------
    ConfigError
        When the number of values differs from the periods, or a dated series has no dates (E101).
    """
    n = time.ends.size
    if series.value is not None:
        value = series.value
        return np.full(n, read_si(value, kind) if isinstance(value, str) else float(value))
    if series.values is not None:
        if len(series.values) != n:
            raise ConfigError(
                f"{label}: {len(series.values)} values for {n} periods, give one per period",
                code="E101",
            )
        return np.asarray(series.values, dtype=float)
    if not time.dated:
        raise ConfigError(f"{label}: a dated series needs start and end in [run]", code="E101")
    if series.path is not None:
        return np.asarray(_record_values(series, time, folder, policy, label), dtype=float)
    if series.by_month is not None or series.by_season is not None:
        return _yearly_values(series, time)
    return _piece_values(series, time, folder, policy, label, kind)


# -- options --------------------------------------------------------------------------------

SEASONS = ("winter", "spring", "summer", "autumn")
"""December to February is the winter, and so on: the meteorological seasons."""

RECORD_KEYS = ("date_column", "value_column", "date_format", "separator", "on_period")


class _Values(Options):
    """The ways of a series, for a whole run or for one piece of it."""

    value: float | str | None = user(
        None,
        unset="the series is written another way",
        examples=[2.0],
        description="One value for the whole time, a number or a text with its unit.",
    )
    values: list[float] | None = user(
        None,
        min_length=1,
        unset="the series is written another way",
        examples=[[1.0, 2.0, 3.0]],
        description="One value for each stress period, in their order.",
    )
    path: Path | None = user(
        None,
        unset="the series is written another way",
        examples=["record.csv"],
        description="CSV file with a column of dates and a column of values.",
    )
    date_column: str = user("date", description="Name of the column of the dates in the file.")
    value_column: str = user("value", description="Name of the column of the values in the file.")
    date_format: str | None = user(
        None,
        unset="the format is found from the dates",
        examples=["%d/%m/%Y"],
        description="How the dates of the file are written, in the codes of Python.",
    )
    separator: str = user(
        ",", examples=[";"], description="Character between the columns of the file."
    )
    on_period: Literal["mean", "last"] = user(
        "mean",
        description="Value a period takes from the file: the mean over the period (mean), which "
        "keeps the volume, or the last one at or before its start (last).",
    )
    by_month: list[float] | None = user(
        None,
        min_length=12,
        max_length=12,
        unset="the series is written another way",
        examples=[[60, 45, 40, 20, 5, 0, 0, 0, 5, 20, 40, 55]],
        description="Twelve values from January to December, which come back each year.",
    )
    by_season: dict[Literal["winter", "spring", "summer", "autumn"], float] | None = user(
        None,
        min_length=4,
        unset="the series is written another way",
        examples=[{"winter": 1.5, "spring": 0.8, "summer": 0.0, "autumn": 0.5}],
        description="One value per season, which comes back each year. Winter is December to "
        "February.",
    )

    short_form = {"type": ["number", "string", "array"]}

    @classmethod
    def expand(cls, value: Any) -> Any:
        """A bare number or text is the value, a bare list is one value per period.

        Parameters
        ----------
        value : Any
            Value written for the series.

        Returns
        -------
        Any
            Table form, a list as `values` and a bare value as `value`.
        """
        if isinstance(value, dict | Options):
            return value
        return {"values": value} if isinstance(value, list | tuple) else {"value": value}


class Piece(_Values):
    """One entry of `pieces`: the series from a date to another."""

    choices = ({"value": (), "path": RECORD_KEYS, "by_month": (), "by_season": ()},)
    ties = (rises("start", "end", why="a piece ends after it starts"),)

    start: datetime = user(
        examples=["2015-01-01"], description="First day of the piece, or its first instant."
    )
    end: datetime | None = user(
        None,
        unset="the piece holds to the end of the run",
        examples=["2016-01-01"],
        description="Day the piece ends. That day is no longer in it.",
    )

    @model_validator(mode="after")
    def _is_written(self) -> Piece:
        """A piece is written as a value, a path, by_month or by_season, never as values."""
        if self.values is not None:
            raise ValueError("a piece takes a value or a record, not a value per period")
        if not any(getattr(self, way) is not None for way in self.choices[0]):
            raise ValueError("give the piece a value, a path, by_month or by_season")
        return self


class Series(_Values):
    """A quantity along the periods of a run."""

    choices = (
        {
            "value": (),
            "values": (),
            "path": RECORD_KEYS,
            "by_month": (),
            "by_season": (),
            "pieces": (),
        },
    )

    pieces: list[Piece] | None = user(
        None,
        min_length=1,
        unset="one series holds for the whole run",
        examples=[[{"start": "2015-01-01", "end": "2016-01-01", "value": 1.0}]],
        description="Several series one after the other, each with its dates.",
    )
    unit: str | None = user(
        None,
        unset="the numbers are in SI: m3/s, m/s or m",
        examples=["mm/day"],
        description="Unit of the numbers of the series, those of the file included.",
    )

    @property
    def constant(self) -> bool:
        """Whether one value holds for the whole run. A solver writes it once."""
        return self.value is not None

    @model_validator(mode="after")
    def _is_written_once(self) -> Series:
        """The series is written in one way, its unit once, and its pieces follow one another."""
        if not any(getattr(self, way) is not None for way in self.choices[0]):
            raise ValueError("give a value, values, a path, by_month, by_season or pieces")
        texts = [self.value, *(piece.value for piece in self.pieces or ())]
        if self.unit is not None and any(isinstance(text, str) for text in texts):
            raise ValueError("a value with its unit in the text takes no unit beside it")
        for before, after in pairwise(self.pieces or ()):
            if after.start <= before.start or (before.end or after.start) > after.start:
                raise ValueError("write the pieces in the order of their dates, without overlap")
        return self


def _unit_is_written(series: Series) -> Series:
    """Refuse bare numbers for a rate: nobody thinks of rain in m/s.

    Parameters
    ----------
    series : Series
        Series validated by Pydantic.

    Returns
    -------
    Series
        Same series.

    Raises
    ------
    ValueError
        When a nonzero bare number or a record has no unit.
    """
    parts = (series, *(series.pieces or ()))
    given = [part.value for part in parts] + [series.values]
    given += [part.by_month for part in parts if part.by_month]
    given += [list(part.by_season.values()) for part in parts if part.by_season]
    # "0.8" in quotes has no unit either, only its zero is clear
    read = [(v, "") if not isinstance(v, str) else parse(v) for v in given if v is not None]
    bare = any(np.any(number) and not unit for number, unit in read)
    if series.unit is None and (bare or any(part.path is not None for part in parts)):
        raise ValueError('write the unit of the numbers, for example unit = "mm/day"')
    return series


RateSeries = Annotated[Series, AfterValidator(_unit_is_written)]
"""A series of rain, recharge or evaporation: its unit is written."""
