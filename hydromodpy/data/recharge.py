"""Recharge, [data.recharge]: a synthetic series, a file, SIM2, Explore2 or a URL.

The sources `file`, `url`, `sim2` and `explore2` are the ones of `climate.py`. This file adds
`synthetic`, the generator of the v2 (stamps at the start of each period, a sine term,
an offset), the section class, and `load`, which hands the pipeline the record of one point.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import Annotated, ClassVar, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator

from hydromodpy.call import Call
from hydromodpy.errors import DataError

from . import climate
from .climate import ClimateSeries, Section
from .source import Loaded, Record, Request, source


class SyntheticSource(BaseModel):
    """`source = "synthetic"`: values in mm/day, one for all samples or one per sample."""

    model_config = ConfigDict(extra="forbid")

    source: Literal["synthetic"]
    values: list[float] = Field(description="Recharge values, mm/day. One, or one per sample.")
    start_date: str | None = Field(None, description="First stamp of an undated run, ISO date.")
    freq: str | None = Field(None, description="Pandas step of the samples. Unset: D.")
    periods: int | None = Field(None, gt=0, description="Samples of an undated run.")
    amplitude: float | None = Field(None, description="Amplitude of the sine term, mm/day.")
    period_days: int | None = Field(None, gt=0, description="Period of the sine term, days.")
    offset: float | None = Field(None, description="Added to the sine term, mm/day.")

    @model_validator(mode="after")
    def _wave(self) -> SyntheticSource:
        written = [n for n in ("amplitude", "period_days") if getattr(self, n) is not None]
        if len(written) == 1:
            missing = "period_days" if written[0] == "amplitude" else "amplitude"
            raise ValueError(
                f"{written[0]} draws a sinusoid only with {missing}: write both, or neither"
            )
        if self.offset is not None and not written:
            raise ValueError(
                f"offset = {self.offset} shifts the sinusoid, and this source declares none: "
                "write amplitude and period_days, or add the offset to values"
            )
        return self


RechargeSeries = Annotated[ClimateSeries | SyntheticSource, Field(discriminator="source")]


class RechargeData(Section):
    """[data.recharge] sources, or a formula (a steady recharge from the yearly weather)."""

    variable: ClassVar[str] = "recharge"
    sources: list[RechargeSeries] = Field(default_factory=list)  # type: ignore[assignment]
    formula: str | None = Field(
        None, description="Steady recharge from the weather. The name is checked by the model."
    )
    station: str | None = Field(
        None, description="Chronicle this section reads in a station source. Unset: [site] gauge."
    )

    @model_validator(mode="after")
    def _sources_xor_formula(self) -> RechargeData:
        if self.sources and self.formula is not None:
            raise ValueError(
                "[data.recharge] loads its recharge from sources or computes it with a "
                "formula: write [[data.recharge.sources]], or formula = 'turc', one of the two"
            )
        return self


def _stamps(freq: str, *, start, end=None, periods=None):
    """Sample stamps. An end-anchored alias (ME, QE, YE) is moved to its period start."""
    import pandas as pd
    from pandas.tseries.frequencies import to_offset
    from pandas.tseries.offsets import MonthEnd, QuarterEnd, YearEnd

    offset = to_offset(freq)
    if isinstance(offset, (MonthEnd, QuarterEnd, YearEnd)):
        if end is not None:
            spans = pd.period_range(start=start, end=end, freq=offset)
        else:
            spans = pd.period_range(start=start, periods=periods, freq=offset)
        return pd.DatetimeIndex(spans.start_time)
    if end is not None:
        return pd.date_range(start=start, end=end, freq=freq)
    return pd.date_range(start=start, periods=periods, freq=freq)


def _sine_means(index, freq: str, amplitude: float, period_days: float) -> np.ndarray:
    """`amplitude * sin(2 pi t / period_days)` averaged over the period each sample opens."""
    import pandas as pd

    after = _stamps(freq, start=index[-1], periods=2)[1]
    edges = index.append(pd.DatetimeIndex([after]))
    days = (edges - edges[0]).total_seconds().to_numpy(dtype=float) / 86400.0
    omega = 2.0 * np.pi / float(period_days)
    return (
        amplitude * (np.cos(omega * days[:-1]) - np.cos(omega * days[1:])) / (omega * np.diff(days))
    )


@source("recharge", "synthetic", kind="files")
def synthetic(spec: SyntheticSource, request: Request, call: Call) -> Loaded:
    """The generated series, in mm/day."""
    values = [float(v) for v in spec.values]
    freq = spec.freq or "D"
    if request.start is not None:
        index = _stamps(freq, start=request.start, end=request.end)
    else:
        index = _stamps(
            freq, start=spec.start_date or "2000-01-01", periods=spec.periods or len(values)
        )
    if len(values) == 1:
        series = np.full(len(index), values[0])
    elif len(values) == len(index):
        series = np.array(values)
    else:
        raise DataError(
            f"[data.recharge] synthetic values holds {len(values)} numbers and the series has "
            f"{len(index)} samples at freq = {freq!r}: give one number, or one per sample. "
            "Repeating or cutting the list would change the water the model receives",
            code="E201",
        )
    if spec.amplitude is not None:
        series = (
            series
            + (spec.offset if spec.offset is not None else 0.0)
            + _sine_means(index, freq, spec.amplitude, float(spec.period_days))
        )
    record = Record(
        stamps=index.to_numpy(dtype="datetime64[s]"),
        values=series,
        unit="mm/day",
        source="synthetic",
        variable="recharge",
        station_id="synthetic",
    )
    return Loaded(variable="recharge", records=(record,))


def _naive(moment) -> datetime:
    import pandas as pd

    when = pd.Timestamp(moment).to_pydatetime()
    return when.astimezone(UTC).replace(tzinfo=None) if when.tzinfo else when


def load(data: RechargeData, call: Call, start, end, unit: str = "mm/day") -> Record | None:
    """The record of the first source, or None when the section has none.

    `start` and `end` are the first and the last instant of the run, and the window of the
    section wins when it is written. `unit` is the unit of a synthetic source, the value
    list of `[flow.sinks_sources.recharge]` being written in it. The folder of the cache is
    `data/recharge` under the data root, which is the project folder in a run.
    """
    if not data.sources:
        return None
    entry = data.sources[0]
    first, last = (data.date_start or start), (data.date_end or end)
    request = Request(
        variable="recharge",
        folder=call.data_root / "data" / "recharge",
        crs="EPSG:2154",
        start=_naive(first),
        end=_naive(last),
    )
    sources = climate.SOURCES | SOURCES
    loaded = sources[f"recharge_{entry.source}"](entry, request, call)
    if len(loaded.records) != 1:
        raise DataError(
            f"[data.recharge] source {entry.source!r} gave {len(loaded.records)} series, and "
            "this version applies one series at one point. Name one station in station_ids, "
            "or use a file of one station",
            code="E201",
        )
    (record,) = loaded.records
    if entry.source == "synthetic":
        return replace(record, unit=unit)
    return record


SOURCES = {"recharge_synthetic": synthetic}
SECTIONS = {"recharge": RechargeData}
