"""Time-varying forcings resampled onto stress periods (wells, boundaries, lakes, reaches).

A forcing is one of four kinds tagged by ``kind``: ``constant``, ``csv``, ``piecewise``,
or ``seasonal``. ``period_values`` returns one SI float64 value per stress period (m3/s
for ``discharge``, m/s for ``velocity``, m for ``length``).

For ``csv`` with ``aggregate="mean"``, the step-function record is averaged over each
period ``[t_k, t_{k+1})`` via ``time.mean_on_periods``, conserving the time integral:

    sum_k r_k * dt_k = integral_{t_0}^{t_N} r(t) dt

For ``aggregate="last"``, each period takes the latest sample at or before its start.
"""

from __future__ import annotations

import warnings
from pathlib import Path
from typing import Annotated, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hydromodpy.errors import ConfigError
from hydromodpy.time import TimeAxis, covers, mean_on_periods, starts
from hydromodpy.units import read_si, to_si

_SEASONS = ("DJF", "DJF", "MAM", "MAM", "MAM", "JJA", "JJA", "JJA", "SON", "SON", "SON", "DJF")
_UNITS_DOC = "Unit of values (e.g. 'm3/day', 'mm/day', 'm'); unset inherits the mount unit."


# -- period resampling ----------------------------------------------------------------------


def period_values(
    forcing: DatedForcing,
    time: TimeAxis,
    kind: str,
    folder: Path,
    *,
    units: str | None = None,
    coverage_policy: str = "error",
    label: str = "forcing",
) -> np.ndarray:
    """Resample ``forcing`` onto ``time`` stress periods in SI units, float64 shape ``(nper,)``."""
    unit = forcing.units if forcing.units is not None else units
    try:
        if isinstance(forcing, ConstantForcing) and isinstance(forcing.value, str):
            return np.full(time.ends.size, read_si(forcing.value, kind))
        if isinstance(forcing, PiecewiseForcing) and unit is None:
            unit = next((s.forcing.units for s in forcing.segments if s.forcing.units), units)
        raw = _raw_values(forcing, time, Path(folder), coverage_policy, label)
        return np.asarray(to_si(raw, unit, kind), dtype=float)
    except ValueError as exc:
        raise ConfigError(f"{label}: {exc}", code="E101") from exc


def _slice_axis(time: TimeAxis, first: int, stop: int) -> TimeAxis:
    """The sub-axis of ``time`` holding periods ``first`` to ``stop - 1``."""
    return TimeAxis(
        start=starts(time)[first],
        ends=time.ends[first:stop],
        steady=time.steady[first:stop],
        nstp=time.nstp[first:stop],
        tsmult=time.tsmult[first:stop],
    )


def _read_csv(forcing: CsvForcing, folder: Path, label: str):
    """Read the CSV chronicle of ``forcing`` as a sorted pandas Series of floats."""
    import pandas as pd

    path = forcing.path_file if forcing.path_file.is_absolute() else folder / forcing.path_file
    if not path.is_file():
        raise ConfigError(f"{label}: csv file {path} does not exist, check path_file", code="E101")
    frame = pd.read_csv(path, sep=forcing.sep)
    for col in (forcing.date_column, forcing.value_column):
        if col not in frame.columns:
            raise ConfigError(f"{label}: CSV column '{col}' missing in {path}", code="E101")
    dates = pd.to_datetime(frame[forcing.date_column], format=forcing.date_format)
    values = pd.to_numeric(frame[forcing.value_column], errors="coerce")
    if values.isna().any():
        raise ConfigError(
            f"{label}: non-numeric values in column '{forcing.value_column}', fix the csv",
            code="E101",
        )
    series = pd.Series(values.to_numpy(dtype=float), index=dates, dtype=float)
    series = series[~series.index.isna()]
    if series.empty:
        raise ConfigError(f"{label}: CSV chronicle is empty after datetime parsing", code="E101")
    series = series.sort_index()
    return series.groupby(level=0).mean() if series.index.has_duplicates else series


def _check_coverage(time: TimeAxis, stamps, policy: str, label: str) -> None:
    """Refuse (or warn on) stress periods the record does not cover, per ``policy``."""
    if policy == "ignore" or covers(time, stamps):
        return
    bad = [i for i in range(time.ends.size) if not covers(_slice_axis(time, i, i + 1), stamps)]
    edges = np.concatenate([[starts(time)[0]], time.ends]).astype("datetime64[D]")
    shown = ", ".join(f"{i} [{edges[i]}, {edges[i + 1]})" for i in bad[:5])
    if len(bad) > 5:
        shown += f" and {len(bad) - 5} more"
    msg = f"{label} does not cover stress period(s) {shown}"
    if policy in ("error", "fail"):
        raise ConfigError(
            f"{msg}; extend the record, narrow [simulation.time] or set coverage_policy",
            code="E101",
        )
    warnings.warn(f"{msg}; taking nearest sample.", UserWarning, stacklevel=2)


def _csv_values(forcing: CsvForcing, time: TimeAxis, folder: Path, policy: str, label: str):
    """CSV chronicle resampled on ``time``: volume-preserving mean, or last sample per period."""
    series = _read_csv(forcing, folder, label)
    stamps, record = series.index, series.to_numpy(dtype=float)
    if forcing.aggregate == "mean":
        _check_coverage(time, stamps, policy, label)
        return mean_on_periods(time, stamps, record)
    if stamps.tz is not None:
        stamps = stamps.tz_convert("UTC").tz_localize(None)
    at = np.searchsorted(stamps.to_numpy("datetime64[ns]"), starts(time), side="right") - 1
    if (at < 0).any():
        first = starts(time)[int(np.argmax(at < 0))]
        raise ConfigError(
            f"{label}: no value available at period starting {first}, start the record earlier",
            code="E101",
        )
    return record[at]


def _seasonal_values(forcing: SeasonalForcing, time: TimeAxis) -> np.ndarray:
    """Per-period mean of the monthly or seasonal values spanned by each period."""
    import pandas as pd

    out = []
    for left, right in zip(starts(time), time.ends, strict=True):
        left, right = pd.Timestamp(left), pd.Timestamp(right)
        first_month = pd.Timestamp(year=left.year, month=left.month, day=1)
        spanned = pd.date_range(first_month, right, freq="MS", inclusive="left")
        months = spanned if len(spanned) > 0 else pd.DatetimeIndex([first_month])
        if forcing.by_month is not None:
            samples = [forcing.by_month[int(m.month)] for m in months]
        else:
            samples = [forcing.by_season[_SEASONS[int(m.month) - 1]] for m in months]
        out.append(sum(samples) / len(samples))
    return np.asarray(out, dtype=float)


def _piecewise_values(
    forcing: PiecewiseForcing, time: TimeAxis, folder: Path, policy: str, label: str
) -> np.ndarray:
    """Per-period values of each segment applied to the periods its window covers."""
    import pandas as pd

    begins = starts(time)
    values = np.full(time.ends.size, np.nan)
    covered = np.zeros(time.ends.size, dtype=bool)
    for seg in forcing.segments:
        lo = np.datetime64(pd.Timestamp(seg.start).to_datetime64(), "s")
        hi = (
            time.ends[-1]
            if seg.end is None
            else np.datetime64(pd.Timestamp(seg.end).to_datetime64(), "s")
        )
        kept = np.flatnonzero((begins >= lo) & (begins < hi))
        if kept.size == 0:
            continue
        sub = _slice_axis(time, int(kept[0]), int(kept[-1]) + 1)
        values[kept] = _raw_values(seg.forcing, sub, folder, policy, f"{label}.segments[{lo}]")
        covered[kept] = True
    if not covered.all():
        raise ConfigError(
            f"{label}: piecewise segments do not cover every stress period, add an earlier segment",
            code="E101",
        )
    return values


def _raw_values(forcing, time: TimeAxis, folder: Path, policy: str, label: str) -> np.ndarray:
    """Per-period values of one forcing kind, in the forcing's own unit (SI conversion outside)."""
    if isinstance(forcing, ConstantForcing):
        return np.full(time.ends.size, float(forcing.value))
    if not time.dated:
        raise ConfigError(
            f"{label}: a {forcing.kind} forcing requires [simulation.time] or a constant value",
            code="E101",
        )
    if isinstance(forcing, CsvForcing):
        return np.asarray(_csv_values(forcing, time, folder, policy, label), dtype=float)
    if isinstance(forcing, PiecewiseForcing):
        return _piecewise_values(forcing, time, folder, policy, label)
    return _seasonal_values(forcing, time)


# -- options --------------------------------------------------------------------------------


class ConstantForcing(BaseModel):
    """Constant value held across every stress period."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["constant"] = "constant"
    value: float | str = Field(description="Numeric value in `units`, or string with unit.")
    units: str | None = Field(None, description=_UNITS_DOC)

    @model_validator(mode="after")
    def _one_unit(self) -> ConstantForcing:
        if not isinstance(self.value, str):
            return self
        try:
            float(self.value)
        except ValueError:
            if self.units is not None:
                raise ValueError(
                    f"value = {self.value!r} already carries a unit; remove units = {self.units!r}."
                ) from None
            return self
        raise ValueError(
            f"value = {self.value!r} is a bare number as text; write a number or add its unit."
        )


class CsvForcing(BaseModel):
    """Dated CSV chronicle resampled onto stress periods."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["csv"] = "csv"
    path_file: Path = Field(description="CSV file path (absolute or relative to project folder).")
    sep: str = Field(",", description="Column delimiter.")
    date_column: str = Field("date", description="Timestamp column name.")
    date_format: str | None = Field(None, description="Optional datetime format string.")
    value_column: str = Field("value", description="Numeric value column name.")
    aggregate: Literal["mean", "last"] = Field(
        "mean", description="Period aggregation: mean or last."
    )
    units: str | None = Field(None, description=_UNITS_DOC)

    @model_validator(mode="before")
    @classmethod
    def _no_fill_method(cls, data: object) -> object:
        if isinstance(data, dict) and "fill_method" in data:
            raise ValueError(
                "fill_method is unsupported; use simulation.time.coverage_policy for uncovered periods."
            )
        return data


def _valid_timestamp(text: str | None) -> str | None:
    import pandas as pd

    if text is not None:
        try:
            pd.Timestamp(text)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"piecewise segment date '{text}' is not a valid timestamp") from exc
    return text


class ForcingSegment(BaseModel):
    """One dated segment of a piecewise forcing."""

    model_config = ConfigDict(extra="forbid")
    start: str = Field(description="Inclusive start timestamp.")
    end: str | None = Field(None, description="Exclusive end timestamp; unset runs to the end.")
    forcing: Annotated[ConstantForcing | CsvForcing, Field(discriminator="kind")]

    _dates = field_validator("start", "end")(_valid_timestamp)


class PiecewiseForcing(BaseModel):
    """Chronologically ordered segments, each constant or CSV."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["piecewise"] = "piecewise"
    segments: list[ForcingSegment] = Field(min_length=1, description="Ordered segments by date.")
    units: str | None = Field(None, description=_UNITS_DOC)

    @model_validator(mode="after")
    def _ordered_and_one_unit(self) -> PiecewiseForcing:
        import pandas as pd

        prev_start = prev_end = None
        for i, seg in enumerate(self.segments):
            start = pd.Timestamp(seg.start)
            end = None if seg.end is None else pd.Timestamp(seg.end)
            if end is not None and end <= start:
                raise ValueError(f"piecewise segment[{i}] end must be strictly after its start")
            if prev_start is not None and start <= prev_start:
                raise ValueError(f"piecewise segment[{i}] start must be after the previous start")
            if prev_end is not None and start < prev_end:
                raise ValueError(f"piecewise segment[{i}] start must not precede the previous end")
            prev_start, prev_end = start, end
        named = {
            to_si(1.0, s.forcing.units): s.forcing.units
            for s in self.segments
            if s.forcing.units is not None
        }
        if self.units is not None:
            named.pop(to_si(1.0, self.units), None)
        if named or any(
            isinstance(s.forcing, ConstantForcing) and isinstance(s.forcing.value, str)
            for s in self.segments
        ):
            raise ValueError(
                "write units once on the piecewise forcing, not on individual segments"
            )
        return self


class SeasonalForcing(BaseModel):
    """Cyclic forcing defined by calendar month (1-12) or meteorological season (DJF..SON)."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["seasonal"] = "seasonal"
    by_month: dict[int, float] | None = Field(None, description="Month 1-12 -> value.")
    by_season: dict[str, float] | None = Field(None, description="DJF, MAM, JJA, SON -> value.")
    units: str | None = Field(None, description=_UNITS_DOC)

    @model_validator(mode="after")
    def _one_complete_mapping(self) -> SeasonalForcing:
        if (self.by_month is None) == (self.by_season is None):
            raise ValueError("seasonal forcing requires exactly one of by_month or by_season")
        table, expected, name = (
            (self.by_month, set(range(1, 13)), "months")
            if self.by_month is not None
            else (self.by_season, {"DJF", "MAM", "JJA", "SON"}, "seasons")
        )
        if expected - set(table):
            raise ValueError(
                f"seasonal by_{name[:-1]} is missing {name} {sorted(expected - set(table))}"
            )
        if set(table) - expected:
            raise ValueError(
                f"seasonal by_{name[:-1]} has invalid {name} {sorted(set(table) - expected)}"
            )
        return self


DatedForcing = Annotated[
    ConstantForcing | CsvForcing | PiecewiseForcing | SeasonalForcing, Field(discriminator="kind")
]
