"""Recharge, [data.recharge]: a synthetic series, a file, SIM2, Explore2 or a URL.

The sources `file`, `url`, `sim2` and `explore2` are the ones of `climate.py`. This file
adds `synthetic`, the generator (stamps at the start of each period, a sine term, an
offset), and the section class.
"""

from __future__ import annotations

from typing import Annotated, ClassVar, Literal

import numpy as np
from pydantic import Field, model_validator

from hydromodpy.call import Call
from hydromodpy.errors import DataError
from hydromodpy.options import Options, needs, user

from .climate import ClimateSeries, Section
from .source import Loaded, Record, Request, source


class SyntheticSource(Options):
    """`source = "synthetic"`: values in mm/day, one for all samples or one per sample."""

    ties = (
        needs("amplitude", "period_days", why="a sine term has both"),
        needs("period_days", "amplitude", why="a sine term has both"),
        needs("offset", "amplitude", why="the offset shifts the sine term"),
    )

    source: Literal["synthetic"]
    values: list[float] = Field(
        examples=[[0.8]],
        description="Recharge values in mm/day, one for all the samples or one per sample.",
    )
    freq: str | None = user(
        None,
        unset="D, one sample a day",
        examples=["ME"],
        description="Time step of the samples, written as pandas writes it: D, W, ME.",
    )
    amplitude: float | None = user(
        None,
        unit="mm/day",
        unset="no sine term",
        examples=[0.5],
        description="Amplitude of a sine term added to the values.",
    )
    period_days: int | None = user(
        None,
        gt=0,
        unit="days",
        unset="no sine term",
        examples=[365],
        description="Period of the sine term.",
    )
    offset: float | None = user(
        None,
        unit="mm/day",
        unset="0",
        examples=[0.2],
        description="Constant added together with the sine term.",
    )


RechargeSeries = Annotated[ClimateSeries | SyntheticSource, Field(discriminator="source")]


class ScenarioOptions(Options):
    """[data.recharge.scenario] mean-year scenario with an optional block of dry years."""

    dry_years: list[int] = Field(
        default_factory=list,
        examples=[[2003, 2011]],
        description="Years of the record whose mean makes the dry year of the scenario.",
    )
    repeat: int = user(
        0, ge=0, le=50, unit="years", description="Dry years put one after the other."
    )
    start: int | None = user(
        None,
        unset="no dry block",
        examples=[2035],
        description="First calendar year of the block of dry years.",
    )

    @model_validator(mode="after")
    def _together(self) -> ScenarioOptions:
        """A dry block needs dry_years, a repeat above 0 and start, or none of the three."""
        has_dry = bool(self.dry_years)
        if has_dry != (self.repeat > 0) or has_dry != (self.start is not None):
            raise ValueError("dry_years, repeat and start must be set together or all omitted.")
        return self


class RechargeData(Section):
    """[data.recharge] sources or a weather formula, with optional factor and scenario."""

    variable: ClassVar[str] = "recharge"
    sources: list[RechargeSeries] = Field(
        default_factory=list,
        examples=[[{"source": "sim2"}]],
        description="Data sources of the recharge. All are read, and their mean is used.",
    )  # type: ignore[assignment]
    formula: str | None = user(
        None,
        unset="the sources are loaded",
        examples=["turc"],
        description="Formula that gives one steady recharge from the yearly weather.",
    )
    station: str | None = user(
        None,
        unset="[site] gauge",
        examples=["J001401001"],
        description="Station whose chronicle this section reads in a station source.",
    )
    factor: float = user(
        1.0,
        gt=0.0,
        description="Multiplier on the loaded recharge, for a sensitivity or a correction.",
        fit="log",
    )
    scenario: ScenarioOptions | None = user(
        None,
        unset="the loaded series is kept",
        examples=[{"dry_years": [2003], "repeat": 3, "start": 2035}],
        description="Replaces the loaded recharge by its mean year, with optional dry years.",
    )

    @model_validator(mode="after")
    def _sources_xor_formula(self) -> RechargeData:
        """[data.recharge] has sources or a formula, and a formula has no scenario."""
        if self.sources and self.formula is not None:
            raise ValueError(
                "[data.recharge] loads its recharge from sources or computes it with a formula: write [[data.recharge.sources]], or formula = 'turc', one of the two"
            )
        if self.formula is not None and self.scenario is not None:
            raise ValueError(
                "[data.recharge] formula yields one steady rate and conflicts with [data.recharge.scenario]; remove one"
            )
        return self


def _stamps(freq: str, *, start, end=None, periods=None):
    """Sample stamps. An end-anchored alias (ME, QE, YE) is moved to its period start.

    Parameters
    ----------
    freq : str
        Time step of the samples, a pandas frequency alias. Set in `data.recharge.synthetic`.
    start : datetime or pd.Timestamp
        First instant of the series.
    end : datetime, optional
        Last instant of the series. When None, `periods` sets the length.
    periods : int, optional
        Number of samples, used when `end` is None.

    Returns
    -------
    pd.DatetimeIndex
        Start instant of each sample.
    """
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
    """`amplitude * sin(2 pi t / period_days)` averaged over the period each sample opens.

    Parameters
    ----------
    index : pd.DatetimeIndex
        Start instant of each sample, from `data.recharge._stamps`.
    freq : str
        Time step of the samples, used to close the last one. Set in `data.recharge.synthetic`.
    amplitude : float
        Amplitude of the sine term, from `[data.recharge]`, in mm/day.
    period_days : float
        Period of the sine term in days, from `[data.recharge]`.

    Returns
    -------
    np.ndarray
        Mean of the sine term over each sample period, one value per sample, in mm/day.
    """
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
    """The generated series, in mm/day.

    Parameters
    ----------
    spec : SyntheticSource
        Source entry of `[data.recharge]`, with values, time step and sine term.
    request : Request
        Variable, cache folder, box, CRS, mask and period asked, from `pipeline.data._request_of`.
    call : Call
        Bounds, lock, data root and stop flag of the run.

    Returns
    -------
    Loaded
        One record of recharge in mm/day, from the start to the end of the request.

    Raises
    ------
    DataError
        When the number of values is neither one nor the number of samples.
    """
    values = [float(v) for v in spec.values]
    freq = spec.freq or "D"
    index = _stamps(freq, start=request.start, end=request.end)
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
