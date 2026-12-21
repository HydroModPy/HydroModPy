"""Recharge, [data.recharge]: a synthetic series, a file, SIM2, Explore2 or a URL.

The sources `file`, `url`, `sim2` and `explore2` are the ones of `climate.py`. This file
adds `synthetic`, the generator (stamps at the start of each period, a sine term, an
offset), and the section class.
"""

from __future__ import annotations

from typing import Annotated, ClassVar, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator

from hydromodpy.call import Call
from hydromodpy.errors import DataError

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
        if (self.amplitude is None) != (self.period_days is None):
            missing = "period_days" if self.amplitude is not None else "amplitude"
            raise ValueError(
                f"a sinusoid needs amplitude and period_days together, {missing} is missing: write both, or neither"
            )
        if self.offset is not None and self.amplitude is None:
            raise ValueError(
                f"offset = {self.offset} shifts the sinusoid, and this source declares none: write amplitude and period_days, or add the offset to values"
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
                "[data.recharge] loads its recharge from sources or computes it with a formula: write [[data.recharge.sources]], or formula = 'turc', one of the two"
            )
        return self


def _stamps(freq: str, *, start, end=None, periods=None):
    """Sample stamps. An end-anchored alias (ME, QE, YE) is moved to its period start."""
    import pandas as pd
    from pandas.tseries.frequencies import to_offset
    from pandas.tseries.offsets import MonthEnd, QuarterEnd, YearEnd

    offset = to_offset(freq)
    if isinstance(offset, (MonthEnd, QuarterEnd, YearEnd)):
        spans = (
            pd.period_range(start=start, end=end, freq=offset)
            if end is not None
            else pd.period_range(start=start, periods=periods, freq=offset)
        )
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
            f"[data.recharge] synthetic values holds {len(values)} numbers and the series has {len(index)} samples at freq = {freq!r}: give one number, or one per sample. Repeating or cutting the list would change the water the model receives",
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


SOURCES = {"recharge_synthetic": synthetic}
SECTIONS = {"recharge": RechargeData}
