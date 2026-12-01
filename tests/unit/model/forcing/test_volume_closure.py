"""Volume closure: recharge and runoff times the F that matches the gauged volume."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import xarray as xr
from pydantic import ValidationError

from hydromodpy.core.exceptions import ConfigError, DataContractViolation
from hydromodpy.data.contracts.load_result import LoadResult
from hydromodpy.data.contracts.spatial_field import FieldRecord
from hydromodpy.data.contracts.timeseries import PointRecord
from hydromodpy.model.forcing.recharge_estimates_run import basin_series
from hydromodpy.model.forcing.volume_closure import (
    VolumeClosure,
    VolumeClosureConfig,
    close_the_volume,
    computed_closure,
)

AREA_KM2 = 100.0
MM_PER_DAY_PER_M3_S = 86400.0 / (AREA_KM2 * 1e6) * 1000.0
YEAR = (date(2015, 1, 1), date(2015, 12, 31))


def station(values, days, *, variable, station_id="J301433001", unit="mm/day") -> PointRecord:
    return PointRecord(
        station_id=station_id,
        variable=variable,
        source="sim2",
        unit=unit,
        frequency="D",
        data=pd.DataFrame({"datetime": days, "value": values}),
        date_start=days[0],
        date_end=days[-1],
    )


def series(value: float, days: pd.DatetimeIndex, variable: str) -> LoadResult:
    return LoadResult(points=[station(np.full(len(days), value), days, variable=variable)])


def gauge_of(discharge: float, days: pd.DatetimeIndex, *, stations: int = 1) -> LoadResult:
    return LoadResult(
        points=[
            station(
                np.full(len(days), discharge),
                days,
                variable="hydrometry",
                station_id=f"J30143300{index}",
                unit="m3/s",
            )
            for index in range(stations)
        ]
    )


def window_days(years: int = 1) -> pd.DatetimeIndex:
    return pd.date_range("2015-01-01", periods=365 * years, freq="D")


# One row per case: recharge, runoff (None is not loaded), discharge in m3/s, expected F.
FACTORS = [
    pytest.param(1.0, 0.5, 2.0, 2.0 * MM_PER_DAY_PER_M3_S / 1.5, id="recharge and runoff"),
    pytest.param(1.0, None, 1.0, 1.0 * MM_PER_DAY_PER_M3_S / 1.0, id="no runoff counts as zero"),
    pytest.param(2.0, 0.0, 1.0, 0.5 * MM_PER_DAY_PER_M3_S, id="a gauge below the forcing"),
    pytest.param(0.5, 0.5, 10.0, 10.0 * MM_PER_DAY_PER_M3_S, id="a gauge above the forcing"),
]


@pytest.mark.parametrize(("recharge", "runoff", "discharge", "expected"), FACTORS)
def test_the_factor_is_the_gauge_over_recharge_plus_runoff(
    recharge: float, runoff: float | None, discharge: float, expected: float
) -> None:
    days = window_days()

    closure = computed_closure(
        series(recharge, days, "recharge"),
        None if runoff is None else series(runoff, days, "runoff"),
        gauge_of(discharge, days),
        area_km2=AREA_KM2,
        window=YEAR,
    )

    assert closure.factor == pytest.approx(expected)
    assert closure.source == "computed"
    assert closure.station == "J301433000"
    assert closure.n_days == 365
    assert closure.gauge_mm_per_year == pytest.approx(discharge * MM_PER_DAY_PER_M3_S * 365.25)
    assert closure.forcing_mm_per_year == pytest.approx((recharge + (runoff or 0.0)) * 365.25)


def test_only_the_days_where_all_are_finite_count() -> None:
    days = window_days(2)
    values = np.full(len(days), 1.0)
    values[:100] = np.nan
    recharge = LoadResult(points=[station(values, days, variable="recharge")])

    closure = computed_closure(
        recharge,
        None,
        gauge_of(1.0, days),
        area_km2=AREA_KM2,
        window=(date(2015, 1, 1), date(2016, 12, 30)),
    )

    assert closure.n_days == 630


def test_fewer_than_a_year_of_days_is_refused() -> None:
    days = window_days()

    with pytest.raises(DataContractViolation, match="only 364 days.*needs\\s+365"):
        computed_closure(
            series(1.0, days, "recharge"),
            None,
            gauge_of(1.0, days),
            area_km2=AREA_KM2,
            window=(date(2015, 1, 1), date(2015, 12, 30)),
        )


@pytest.mark.parametrize(
    ("stations", "fragment"),
    [(2, "2 gauges loaded"), (0, "no [data.hydrometry] loaded")],
    ids=["two stations", "no station"],
)
def test_a_gauge_that_is_not_one_station_is_refused_with_the_reason(
    stations: int, fragment: str
) -> None:
    days = window_days()
    hydrometry = gauge_of(1.0, days, stations=stations) if stations else None

    with pytest.raises(ConfigError, match="cannot compute F") as caught:
        computed_closure(
            series(1.0, days, "recharge"),
            None,
            hydrometry,
            area_km2=AREA_KM2,
            window=YEAR,
        )

    assert fragment in str(caught.value)
    assert "factor = <number>" in str(caught.value)


def test_a_zero_forcing_is_refused() -> None:
    days = window_days()

    with pytest.raises(DataContractViolation, match="both means must be positive"):
        computed_closure(
            series(0.0, days, "recharge"),
            None,
            gauge_of(1.0, days),
            area_km2=AREA_KM2,
            window=YEAR,
        )


def grid(value: float, days: pd.DatetimeIndex, *, nan_at: tuple[int, int] | None = None):
    data = np.full((len(days), 2, 3), value)
    if nan_at is not None:
        data[:, nan_at[0], nan_at[1]] = np.nan
    dataset = xr.Dataset(
        {"recharge": (("time", "y", "x"), data)},
        coords={"time": days, "y": [1.0, 0.0], "x": [0.0, 1.0, 2.0]},
    )
    return LoadResult(
        fields=[
            FieldRecord(
                variable="recharge",
                source="sim2",
                unit="mm/day",
                data=dataset,
                bbox=(0.0, 0.0, 2.0, 1.0),
                crs="EPSG:2154",
                date_start=days[0],
                date_end=days[-1],
                frequency="D",
                metadata={"array_name": "recharge"},
            )
        ]
    )


def test_a_station_series_and_a_grid_are_scaled_and_marked() -> None:
    days = window_days()
    config = VolumeClosureConfig(factor="gauge")
    closure, recharge, runoff = close_the_volume(
        config,
        recharge=grid(1.0, days, nan_at=(0, 0)),
        runoff=series(0.5, days, "runoff"),
        hydrometry=gauge_of(2.0, days),
        area_km2=AREA_KM2,
        default_window=YEAR,
    )

    factor = closure.factor
    assert basin_series(recharge).to_numpy() == pytest.approx(np.full(365, factor))
    assert basin_series(runoff).to_numpy() == pytest.approx(np.full(365, 0.5 * factor))
    assert recharge.fields[0].source == f"sim2 volume closure x{factor:.3f}"
    assert runoff.points[0].source == f"sim2 volume closure x{factor:.3f}"
    scaled = recharge.fields[0].data["recharge"].to_numpy()
    assert np.isnan(scaled[:, 0, 0]).all()
    assert scaled[:, 1, 2] == pytest.approx(factor)


def test_the_loaded_records_are_not_changed() -> None:
    days = window_days()
    recharge, runoff = grid(1.0, days), series(0.5, days, "runoff")

    close_the_volume(
        VolumeClosureConfig(factor=3.0),
        recharge=recharge,
        runoff=runoff,
        hydrometry=None,
        area_km2=None,
        default_window=None,
    )

    assert basin_series(recharge).to_numpy() == pytest.approx(np.ones(365))
    assert runoff.points[0].data["value"].to_numpy() == pytest.approx(np.full(365, 0.5))
    assert recharge.fields[0].source == "sim2"


def test_a_grid_read_from_a_file_keeps_its_path_as_the_source_path(tmp_path: Path) -> None:
    days = window_days()
    path = tmp_path / "recharge.nc"
    grid(1.0, days).fields[0].data.to_netcdf(path)
    loaded = grid(1.0, days)
    record = loaded.fields[0]
    from dataclasses import replace

    from_file = LoadResult(fields=[replace(record, data=path, metadata={})])

    _, recharge, _ = close_the_volume(
        VolumeClosureConfig(factor=2.0),
        recharge=from_file,
        runoff=None,
        hydrometry=None,
        area_km2=None,
        default_window=None,
    )

    assert recharge.fields[0].metadata["source_path"] == str(path)
    assert basin_series(recharge).to_numpy() == pytest.approx(np.full(365, 2.0))


def test_a_written_factor_needs_no_gauge_and_no_window() -> None:
    days = window_days()

    closure, recharge, runoff = close_the_volume(
        VolumeClosureConfig(factor=1.12),
        recharge=series(1.0, days, "recharge"),
        runoff=None,
        hydrometry=None,
        area_km2=None,
        default_window=None,
    )

    assert closure == VolumeClosure(factor=1.12, source="written")
    assert recharge.points[0].data["value"].to_numpy() == pytest.approx(np.full(365, 1.12))
    assert runoff is None


def test_a_computed_closure_reads_the_window_of_the_section() -> None:
    days = window_days(2)
    config = VolumeClosureConfig(
        factor="gauge", window={"start": "2016-01-01", "end": "2016-12-29"}
    )
    recharge = LoadResult(
        points=[station(np.where(days.year == 2016, 2.0, 1.0), days, variable="recharge")]
    )

    with pytest.raises(DataContractViolation, match="only 364 days"):
        close_the_volume(
            config,
            recharge=recharge,
            runoff=None,
            hydrometry=gauge_of(1.0, days),
            area_km2=AREA_KM2,
            default_window=(date(2015, 1, 1), date(2016, 12, 31)),
        )

    config = VolumeClosureConfig(
        factor="gauge", window={"start": "2016-01-01", "end": "2016-12-31"}
    )
    closure, *_ = close_the_volume(
        config,
        recharge=recharge,
        runoff=None,
        hydrometry=gauge_of(1.0, days),
        area_km2=AREA_KM2,
        default_window=(date(2015, 1, 1), date(2016, 12, 31)),
    )
    assert closure.factor == pytest.approx(MM_PER_DAY_PER_M3_S / 2.0)


def test_no_recharge_is_refused() -> None:
    with pytest.raises(ConfigError, match='add "recharge" to data.types'):
        close_the_volume(
            VolumeClosureConfig(factor=1.1),
            recharge=None,
            runoff=None,
            hydrometry=None,
            area_km2=None,
            default_window=None,
        )


@pytest.mark.parametrize(
    ("section", "fragment"),
    [
        ({"factor": 1.1, "window": {"start": "2010-01-01", "end": "2011-01-01"}}, "read only when"),
        ({}, "turns on only with factor written"),
        ({"window": {"start": "2010-01-01", "end": "2011-01-01"}}, "turns on only with factor"),
        ({"factor": "gage"}, "factor"),
        ({"factor": 0.0}, "greater than 0"),
        ({"factor": -1.0}, "greater than 0"),
        (
            {"factor": "gauge", "window": {"start": "2011-01-01", "end": "2010-01-01"}},
            "swap the two dates",
        ),
        ({"factor": "gauge", "fator": 1.1}, "Extra inputs"),
    ],
    ids=[
        "factor and window",
        "bare section",
        "window without factor",
        "misspelled gauge",
        "zero factor",
        "negative factor",
        "window reversed",
        "unknown key",
    ],
)
def test_the_section_refuses_what_it_cannot_read(section: dict, fragment: str) -> None:
    with pytest.raises(ValidationError, match=fragment):
        VolumeClosureConfig(**section)


def test_the_warning_names_how_the_factor_was_set() -> None:
    computed = VolumeClosure(
        factor=1.1271,
        source="computed",
        station="J301433001",
        window_start=date(2010, 1, 1),
        window_end=date(2020, 12, 31),
        n_days=4018,
        gauge_mm_per_year=563.2,
        forcing_mm_per_year=499.7,
    )

    assert computed.warning() == (
        "Volume closure ON: recharge and runoff multiplied by F = 1.127, computed against "
        "J301433001 over 2010-01-01 to 2020-12-31 (4018 days, gauge 563 mm/year, forcing "
        "500 mm/year). PBIAS and KGE beta scored on this window are no longer independent."
    )
    assert VolumeClosure(factor=1.12, source="written").warning() == (
        "Volume closure ON: recharge and runoff multiplied by F = 1.12, written by hand in "
        "[data.volume_closure] factor."
    )
