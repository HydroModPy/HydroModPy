"""Volume closure: recharge and runoff times one factor, so their mean matches the gauge.

A climate reanalysis often gets the water volume wrong. Abherve (2022, eq. 12) closes
it by multiplying the recharge and the runoff by one factor F, the mean gauged
discharge depth over the mean of recharge plus runoff, taken over several years.
``[data.volume_closure]`` asks for it, and its ``factor`` says where F comes from:
``"gauge"`` computes it against the gauge at the outlet over a window, a number is
F written by hand. A section without ``factor`` is refused, so nothing turns the
correction on by being merely present. The data step applies it once,
right after the load, so every trial of a calibration reads the same forcing.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Annotated, Literal, get_args

import numpy as np
import pandas as pd
from pydantic import Field, model_validator

from hydromodpy.core.config_kit.base import HydroModelBase
from hydromodpy.core.config_kit.field_metadata import field_metadata
from hydromodpy.core.config_kit.profile import Profile
from hydromodpy.core.exceptions import ConfigError, DataContractViolation
from hydromodpy.core.units.quantities import DAYS_PER_YEAR
from hydromodpy.model.contracts import LoadResultProto
from hydromodpy.model.forcing.forcing_bridge import scaled_load_result
from hydromodpy.model.forcing.recharge_estimates_run import basin_series, gauge_mm_per_day

ClosureSource = Literal["computed", "written"]
"""How F was set: computed against the gauge, or written by hand."""

GaugeFactor = Literal["gauge"]
"""The value of ``factor`` that asks for F computed against the gauge."""

FROM_GAUGE: str = get_args(GaugeFactor)[0]

MIN_DAYS = 365
"""Fewest days a computed F may rest on."""


class ClosureWindow(HydroModelBase):
    """A closed range of days, ``start`` and ``end`` included."""

    start: Annotated[date, Profile.USER] = Field(
        description="First day F is computed on, as an ISO 8601 date.",
        examples=["2010-01-01"],
    )
    end: Annotated[date, Profile.USER] = Field(
        description="Last day F is computed on, included, as an ISO 8601 date.",
        examples=["2020-12-31"],
    )

    @model_validator(mode="after")
    def _ordered(self) -> ClosureWindow:
        if self.end < self.start:
            raise ValueError(
                f"[data.volume_closure] window ends on {self.end}, before it starts on "
                f"{self.start}: swap the two dates."
            )
        return self


class VolumeClosureConfig(HydroModelBase):
    """Multiply the loaded recharge and runoff by one factor F that closes the volume."""

    factor: Annotated[
        Annotated[float, Field(gt=0.0, allow_inf_nan=False)] | GaugeFactor, Profile.USER
    ] = Field(
        description=(
            'Where F comes from, required. "gauge" computes it as the mean gauged discharge '
            "depth over the mean of recharge plus runoff on the window. A number is F written "
            "by hand: no gauge is read and no window is allowed."
        ),
        json_schema_extra=field_metadata(unit="-"),
        examples=["gauge", 1.12],
    )
    window: Annotated[ClosureWindow | None, Profile.USER] = Field(
        default=None,
        description=(
            'Days F is computed on when factor = "gauge", as {start, end}, both included. '
            "Unset, it is the simulation window. At least one year of days with a gauge, a recharge and "
            "a runoff is needed. The scores computed on this window are no longer "
            "independent of the gauge."
        ),
        examples=[{"start": "2010-01-01", "end": "2020-12-31"}],
    )

    @model_validator(mode="before")
    @classmethod
    def _factor_is_written(cls, data: object) -> object:
        if isinstance(data, dict) and "factor" not in data:
            raise ValueError(
                '[data.volume_closure] turns on only with factor written: factor = "gauge" '
                "computes F against the gauge, factor = <number> applies F written by hand. "
                "Remove the section to keep the forcing as it is."
            )
        return data

    @model_validator(mode="after")
    def _one_form(self) -> VolumeClosureConfig:
        if self.factor != FROM_GAUGE and self.window is not None:
            raise ValueError(
                '[data.volume_closure] window is read only when factor = "gauge": a written '
                'factor reads no window. Remove window, or write factor = "gauge".'
            )
        return self

    @property
    def from_gauge(self) -> bool:
        """Whether F is computed against the gauge rather than written by hand."""
        return self.factor == FROM_GAUGE


@dataclass(frozen=True)
class VolumeClosure:
    """What the closure did: F, how it was set, and what it rests on.

    The last five fields are None for a factor written by hand.
    """

    factor: float
    source: ClosureSource
    station: str | None = None
    window_start: date | None = None
    window_end: date | None = None
    n_days: int | None = None
    gauge_mm_per_year: float | None = None
    forcing_mm_per_year: float | None = None

    def label(self) -> str:
        """The mark put on the source of a scaled record."""
        return f"volume closure x{self._factor_text()}"

    def warning(self) -> str:
        """The line the run prints when the correction is on."""
        head = f"Volume closure ON: recharge and runoff multiplied by F = {self._factor_text()}, "
        if self.source == "written":
            return head + "written by hand in [data.volume_closure] factor."
        return (
            f"{head}computed against {self.station} over {self.window_start} to "
            f"{self.window_end} ({self.n_days} days, gauge {self.gauge_mm_per_year:.0f} "
            f"mm/year, forcing {self.forcing_mm_per_year:.0f} mm/year). "
            "PBIAS and KGE beta scored on this window are no longer independent."
        )

    def _factor_text(self) -> str:
        return f"{self.factor:g}" if self.source == "written" else f"{self.factor:.3f}"


def computed_closure(
    recharge: LoadResultProto | None,
    runoff: LoadResultProto | None,
    hydrometry: LoadResultProto | None,
    *,
    area_km2: float | None,
    window: tuple[date, date],
) -> VolumeClosure:
    """F = mean(gauge) / mean(recharge + runoff) on the days of ``window`` where all are finite.

    The gauge is the single loaded station, in mm/day over the catchment. A runoff
    that is not loaded counts as zero.
    """
    gauge = gauge_mm_per_day(hydrometry, area_km2)
    if isinstance(gauge, str):
        raise ConfigError(
            f"[data.volume_closure] cannot compute F: {gauge}. It closes the volume against "
            "the one gauge at the outlet: load one station under [data.hydrometry], or write "
            "factor = <number> to skip the gauge."
        )
    station = str(hydrometry.points[0].station_id)
    loaded = basin_series(recharge)
    if loaded is None:
        raise DataContractViolation(
            "[data.volume_closure] cannot compute F: the loaded recharge holds no value. "
            "Check [data.recharge] and its period."
        )
    surface = basin_series(runoff)
    days = pd.date_range(pd.Timestamp(window[0]), pd.Timestamp(window[1]), freq="D")
    table = pd.DataFrame(
        {
            "gauge": gauge.reindex(days),
            "recharge": loaded.reindex(days),
            "runoff": 0.0 if surface is None else surface.reindex(days),
        }
    )
    table = table[np.isfinite(table.to_numpy(dtype=np.float64)).all(axis=1)]
    if len(table) < MIN_DAYS:
        raise DataContractViolation(
            f"[data.volume_closure] cannot compute F: only {len(table)} days of "
            f"{window[0]} to {window[1]} hold a gauge, a recharge and a runoff, and F needs "
            f"{MIN_DAYS}. Widen window, load the series over more years, or write "
            "factor = <number>."
        )
    gauge_mean = float(table["gauge"].mean())
    forcing_mean = float((table["recharge"] + table["runoff"]).mean())
    factor = gauge_mean / forcing_mean if forcing_mean > 0.0 else float("nan")
    if not (np.isfinite(factor) and factor > 0.0):
        raise DataContractViolation(
            f"[data.volume_closure] computed F = {factor} from a gauge of {gauge_mean:.3g} "
            f"mm/day and a forcing of {forcing_mean:.3g} mm/day on {window[0]} to "
            f"{window[1]}: both means must be positive. Check the units of the loaded "
            "series, or write factor = <number>."
        )
    return VolumeClosure(
        factor=factor,
        source="computed",
        station=station,
        window_start=window[0],
        window_end=window[1],
        n_days=len(table),
        gauge_mm_per_year=gauge_mean * DAYS_PER_YEAR,
        forcing_mm_per_year=forcing_mean * DAYS_PER_YEAR,
    )


def scaled_forcing(result: LoadResultProto, closure: VolumeClosure) -> LoadResultProto:
    """The loaded series times F, stations and grids alike, with the source marked.

    The records are new objects, because the trials of a calibration share the loaded
    data. A grid read from a file keeps the path in its metadata, so the run still
    lists the file as an input.
    """
    marked = replace(
        result,
        points=[
            replace(record, source=f"{record.source} {closure.label()}") for record in result.points
        ],
        fields=[
            replace(
                record,
                source=f"{record.source} {closure.label()}",
                metadata=_with_source_path(record),
            )
            for record in result.fields
        ],
    )
    return scaled_load_result(marked, closure.factor)


def _with_source_path(record) -> dict[str, object]:
    """The metadata of a field record, with the file it points at named when it has one."""
    metadata = dict(record.metadata)
    if isinstance(record.data, (str, Path)):
        metadata.setdefault("source_path", str(record.data))
    return metadata


def close_the_volume(
    config: VolumeClosureConfig,
    *,
    recharge: LoadResultProto | None,
    runoff: LoadResultProto | None,
    hydrometry: LoadResultProto | None,
    area_km2: float | None,
    default_window: tuple[date, date] | None,
) -> tuple[VolumeClosure, LoadResultProto, LoadResultProto | None]:
    """The closure record, then the recharge and the runoff times F (runoff None stays None).

    ``default_window`` is read only when F is computed and the section writes no window.
    """
    if recharge is None:
        raise ConfigError(
            "[data.volume_closure] multiplies the loaded recharge, and none is loaded: add "
            '"recharge" to data.types with its [data.recharge] section.'
        )
    if not config.from_gauge:
        closure = VolumeClosure(factor=float(config.factor), source="written")
    else:
        window = (
            (config.window.start, config.window.end)
            if config.window is not None
            else default_window
        )
        closure = computed_closure(recharge, runoff, hydrometry, area_km2=area_km2, window=window)
    return (
        closure,
        scaled_forcing(recharge, closure),
        None if runoff is None else scaled_forcing(runoff, closure),
    )


__all__ = [
    "ClosureSource",
    "ClosureWindow",
    "MIN_DAYS",
    "VolumeClosure",
    "VolumeClosureConfig",
    "close_the_volume",
    "computed_closure",
    "scaled_forcing",
]
