"""A quantity that varies over the stress periods: wells, boundary heads, lake and reach forcing.

Public names (other concept files import them from here):

- `DatedForcing`: the Pydantic union of the four kinds, tagged by `kind`. Use it as a field
  type, or `TypeAdapter(DatedForcing)` to read a bare table.
- `ConstantForcing`, `CsvForcing`, `ForcingSegment`, `PiecewiseForcing`, `SeasonalForcing`: the
  four kinds (a segment holds a constant or a csv).
- `period_values(forcing, time, kind, folder, *, units, coverage_policy, label)`: one SI value
  per period, float64 of shape (nper,). `kind` is a `units.py` kind: `discharge` (m3/s),
  `velocity` (m/s), `length` (m). `folder` resolves a relative csv path. `units` is the unit of
  the mount (a well names one), used when the forcing names none. `coverage_policy` is
  `simulation.time.coverage_policy`: `error` (or `fail`) refuses a period no csv sample covers,
  `warn` warns, `ignore` takes the nearest sample.
- `steady_value(values, time)`: the length-weighted mean of the per-period values, the rate a
  one-period steady model takes.

Values are aggregated in the unit of the forcing, then converted once to SI, as the v2 does.
"""

from __future__ import annotations

import warnings
from pathlib import Path
from typing import Annotated, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hydromodpy.errors import ConfigError
from hydromodpy.time import TimeAxis, covers, lengths, mean_on_periods, starts
from hydromodpy.units import read_si, to_si

_UNITS = "Unit of the values, such as 'm3/day', 'mm/day' or 'm'. Unset reads the unit of the mount."
_SEASONS = ("DJF", "DJF", "MAM", "MAM", "MAM", "JJA", "JJA", "JJA", "SON", "SON", "SON", "DJF")


def _unit_error(unit: str | None) -> ValueError | None:
    """The refusal of a unit text that `units.py` does not know, else None."""
    try:
        to_si(1.0, unit)
    except ValueError as exc:
        return exc
    return None


class ConstantForcing(BaseModel):
    """One value kept over every period."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["constant"] = "constant"
    value: float | str = Field(description="A number in `units`, or a text with its unit.")
    units: str | None = Field(None, description=_UNITS)

    @model_validator(mode="after")
    def _one_unit(self) -> ConstantForcing:
        if not isinstance(self.value, str):
            return self
        try:
            float(self.value)
        except ValueError:
            if self.units is not None:
                raise ValueError(
                    f"value = {self.value!r} carries its own unit and units = {self.units!r} "
                    "names another. Write the unit once: in value, or as a bare number in "
                    "value with the unit in units."
                ) from None
            return self
        raise ValueError(
            f"value = {self.value!r} is a number written as a text. Write it as a number, "
            "or add its unit."
        )


class CsvForcing(BaseModel):
    """A dated record read from a csv file and averaged on the periods."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["csv"] = "csv"
    path_file: Path = Field(description="Csv file, absolute or relative to the project folder.")
    sep: str = Field(",", description="Csv delimiter.")
    date_column: str = Field("date", description="Column of the dates.")
    date_format: str | None = Field(None, description="Format given to pandas.to_datetime.")
    value_column: str = Field("value", description="Column of the values.")
    aggregate: Literal["mean", "last"] = Field(
        "mean", description="`mean` of the samples in a period, or `last` sample at its start."
    )
    units: str | None = Field(None, description=_UNITS)

    @model_validator(mode="before")
    @classmethod
    def _no_fill_method(cls, data: object) -> object:
        if isinstance(data, dict) and "fill_method" in data:
            raise ValueError(
                "fill_method is not read: a period with no sample takes the sample in force, "
                "and simulation.time.coverage_policy decides what happens outside the record"
            )
        return data


def _timestamp(text: str | None) -> str | None:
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
    start: str = Field(description="Inclusive start date.")
    end: str | None = Field(None, description="Exclusive end date. Unset runs to the end.")
    forcing: Annotated[ConstantForcing | CsvForcing, Field(discriminator="kind")]

    _dates = field_validator("start", "end")(_timestamp)


class PiecewiseForcing(BaseModel):
    """Date-ordered segments, each a constant or a csv."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["piecewise"] = "piecewise"
    segments: list[ForcingSegment] = Field(min_length=1, description="Segments by date.")
    units: str | None = Field(None, description=_UNITS + " Written once, here.")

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
                raise ValueError(
                    f"piecewise segment[{i}] start must be after the previous segment start"
                )
            if prev_end is not None and start < prev_end:
                raise ValueError(
                    f"piecewise segment[{i}] start must not precede the previous segment end"
                )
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
                "piecewise segments name a unit other than the forcing, or write one in a value. "
                "Write units once, on the piecewise forcing."
            )
        return self


class SeasonalForcing(BaseModel):
    """One value per calendar month or per season, repeated every year."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["seasonal"] = "seasonal"
    by_month: dict[int, float] | None = Field(None, description="Month 1 to 12 -> value.")
    by_season: dict[str, float] | None = Field(None, description="DJF, MAM, JJA, SON -> value.")
    units: str | None = Field(None, description=_UNITS)

    @model_validator(mode="after")
    def _one_complete_mapping(self) -> SeasonalForcing:
        if (self.by_month is None) == (self.by_season is None):
            raise ValueError("seasonal forcing requires exactly one of by_month or by_season")
        table, whole, name = (
            (self.by_month, set(range(1, 13)), "months")
            if self.by_month is not None
            else (self.by_season, {"DJF", "MAM", "JJA", "SON"}, "seasons")
        )
        if whole - set(table):
            raise ValueError(
                f"seasonal by_{name[:-1]} is missing {name} {sorted(whole - set(table))}"
            )
        if set(table) - whole:
            raise ValueError(
                f"seasonal by_{name[:-1]} has invalid {name} {sorted(set(table) - whole)}"
            )
        return self


DatedForcing = Annotated[
    ConstantForcing | CsvForcing | PiecewiseForcing | SeasonalForcing, Field(discriminator="kind")
]


def _slice(time: TimeAxis, first: int, stop: int) -> TimeAxis:
    """The periods `first` to `stop`: a period reads only its own edges, so values do not change."""
    return TimeAxis(
        start=starts(time)[first],
        ends=time.ends[first:stop],
        steady=time.steady[first:stop],
        nstp=time.nstp[first:stop],
        tsmult=time.tsmult[first:stop],
    )


def _read_csv(forcing: CsvForcing, folder: Path, label: str):
    """The record of a csv as a float series, sorted, a repeated stamp averaged."""
    import pandas as pd

    path = forcing.path_file if forcing.path_file.is_absolute() else folder / forcing.path_file
    if not path.is_file():
        raise ConfigError(f"{label}: csv file {path} does not exist, check path_file", code="E101")
    frame = pd.read_csv(path, sep=forcing.sep)
    for column in (forcing.date_column, forcing.value_column):
        if column not in frame.columns:
            raise ConfigError(
                f"{label}: CSV column '{column}' is missing in {path}, check date_column "
                "and value_column",
                code="E101",
            )
    dates = pd.to_datetime(frame[forcing.date_column], format=forcing.date_format)
    values = pd.to_numeric(frame[forcing.value_column], errors="coerce")
    if values.isna().any():
        raise ConfigError(
            f"{label}: non-numeric values found in column '{forcing.value_column}', fix the csv",
            code="E101",
        )
    series = pd.Series(values.to_numpy(dtype=float), index=dates, dtype=float)
    series = series[~series.index.isna()]
    if series.empty:
        raise ConfigError(f"{label}: CSV chronicle is empty after datetime parsing", code="E101")
    series = series.sort_index()
    if series.index.has_duplicates:
        series = series.groupby(level=0).mean()
    return series


def _uncovered(time: TimeAxis, stamps, policy: str, label: str) -> None:
    """Apply the coverage policy to the periods no sample of the record is in force in."""
    if policy == "ignore" or covers(time, stamps):
        return
    bad = [i for i in range(time.ends.size) if not covers(_slice(time, i, i + 1), stamps)]
    edges = np.concatenate([[starts(time)[0]], time.ends]).astype("datetime64[D]")
    shown = ", ".join(f"{i} [{edges[i]}, {edges[i + 1]})" for i in bad[:5])
    if len(bad) > 5:
        shown += f" and {len(bad) - 5} more"
    message = f"{label} does not cover stress period(s) {shown}: no sample of the record is in force there."
    if policy in ("error", "fail"):
        raise ConfigError(
            message + " Extend the record, shorten [simulation.time], or set "
            "simulation.time.coverage_policy to 'warn' or 'ignore' to take the nearest sample.",
            code="E101",
        )
    warnings.warn(message + " They take the nearest sample.", UserWarning, stacklevel=2)


def _csv_values(forcing: CsvForcing, time: TimeAxis, folder: Path, policy: str, label: str):
    series = _read_csv(forcing, folder, label)
    stamps, record = series.index, series.to_numpy(dtype=float)
    if forcing.aggregate == "mean":
        _uncovered(time, stamps, policy, label)
        return mean_on_periods(time, stamps, record)
    if stamps.tz is not None:
        stamps = stamps.tz_convert("UTC").tz_localize(None)
    at = np.searchsorted(stamps.to_numpy("datetime64[ns]"), starts(time), side="right") - 1
    if (at < 0).any():
        first = starts(time)[int(np.argmax(at < 0))]
        raise ConfigError(
            f"{label}: no value available at simulation period starting {first}, "
            "start the record earlier",
            code="E101",
        )
    return record[at]


def _seasonal_values(forcing: SeasonalForcing, time: TimeAxis) -> np.ndarray:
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
    """Each segment takes the periods that start in [start, end). A csv is checked on them only."""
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
        sub = _slice(time, int(kept[0]), int(kept[-1]) + 1)
        values[kept] = _raw_values(seg.forcing, sub, folder, policy, f"{label}.segments[{lo}]")
        covered[kept] = True
    if not covered.all():
        raise ConfigError(
            f"{label}: piecewise segments do not cover every stress period, add a segment "
            "that starts at the first period",
            code="E101",
        )
    return values


def _raw_values(forcing, time: TimeAxis, folder: Path, policy: str, label: str) -> np.ndarray:
    """The value of each period, in the unit of the forcing."""
    if isinstance(forcing, ConstantForcing):
        return np.full(time.ends.size, float(forcing.value))
    if not time.dated:
        raise ConfigError(
            f"{label}: a {forcing.kind} forcing needs [simulation.time], add it or use a constant",
            code="E101",
        )
    if isinstance(forcing, CsvForcing):
        return np.asarray(_csv_values(forcing, time, folder, policy, label), dtype=float)
    if isinstance(forcing, PiecewiseForcing):
        return _piecewise_values(forcing, time, folder, policy, label)
    return _seasonal_values(forcing, time)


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
    """One SI value per period, float64 (nper,). See the module docstring for the arguments."""
    unit = forcing.units if forcing.units is not None else units
    try:
        if isinstance(forcing, ConstantForcing) and isinstance(forcing.value, str):
            return np.full(time.ends.size, read_si(forcing.value, kind))
        if isinstance(forcing, PiecewiseForcing) and unit is None:
            unit = next((s.forcing.units for s in forcing.segments if s.forcing.units), None)
            unit = unit if unit is not None else units
        raw = _raw_values(forcing, time, Path(folder), coverage_policy, label)
        return np.asarray(to_si(raw, unit, kind), dtype=float)
    except ValueError as exc:
        raise ConfigError(f"{label}: {exc}", code="E101") from exc


def steady_value(values: np.ndarray, time: TimeAxis) -> float:
    """The mean of the per-period values weighted by the period lengths (v2 steady auxiliary model)."""
    weights = lengths(time)
    values = np.asarray(values, dtype=float)
    if weights.size < 2:
        return float(values[0])
    return float(np.dot(values, weights) / weights.sum())
