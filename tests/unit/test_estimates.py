"""Independent recharge estimators: closed forms, physical invariants, and refusals."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
import xarray as xr
from pydantic import ValidationError

from hydromodpy.data.source import Loaded, Record
from hydromodpy.errors import DataError
from hydromodpy.model.climate import basin_series, closure_days, on_each_day
from hydromodpy.model.estimates import (
    ESTIMATORS,
    WEATHER_ESTIMATORS,
    GapRules,
    RechargeEstimatesOptions,
    annual_totals,
    chapman_maxwell,
    closing_factor,
    computed_recharge,
    daily_pieces,
    eckhardt,
    estimate_recharge,
    gauge_infiltration_ratio,
    guttman_zuckerman,
    kessler,
    kessler_correction,
    recession_constant,
    turc,
    wallingford_baseflow,
    weather_estimate,
    wtf,
)


def daily_series(values: np.ndarray, start: str = "2015-01-01") -> pd.Series:
    return pd.Series(
        np.asarray(values, dtype=np.float64),
        index=pd.date_range(start, periods=len(values), freq="D"),
    )


def weather(n_years: int = 4) -> tuple[pd.Series, pd.Series]:
    index = pd.date_range("2015-01-01", periods=365 * n_years + 1, freq="D")
    t = np.arange(index.size)
    rng = np.random.default_rng(4)
    rain = rng.gamma(0.6, 6.0, index.size) * (rng.random(index.size) < 0.5)
    temperature = 11.0 + 7.0 * np.sin(2 * np.pi * (t - 110) / 365.25)
    return pd.Series(rain, index=index), pd.Series(temperature, index=index)


# -- meteorological estimators -----------------------------------------------------------


def test_turc_closed_form_and_cold_cutoff():
    capacity = 300.0 + 25.0 * 11.0 + 0.05 * 11.0**3
    expected = 900.0 * (1.0 - 1.0 / np.sqrt(0.9 + (900.0 / capacity) ** 2))
    assert turc(np.array([900.0]), np.array([11.0]))[0] == pytest.approx(expected)
    assert np.isnan(turc(np.array([500.0]), np.array([-12.0]))[0])
    # Effective rainfall increases with precipitation and stays below total precipitation.
    p = np.array([400.0, 800.0, 1200.0])
    eff = turc(p, np.full_like(p, 11.0))
    assert np.all(np.diff(eff) > 0.0) and np.all(eff < p)


@pytest.mark.parametrize(
    ("rain", "recharge"),
    [
        pytest.param(100.0, 0.0, id="below_threshold"),
        pytest.param(599.0, 0.45 * (599.0 - 180.0), id="segment_1"),
        pytest.param(600.0, 0.88 * (600.0 - 410.0), id="segment_2"),
        pytest.param(1000.0, 0.97 * (1000.0 - 463.0), id="segment_3_boundary"),
        pytest.param(1300.0, 0.97 * (1300.0 - 463.0), id="segment_3"),
    ],
)
def test_guttman_zuckerman_segments(rain, recharge):
    assert guttman_zuckerman(np.array([rain]))[0] == pytest.approx(recharge)


@pytest.mark.parametrize(
    ("cpr", "step"),
    [(0.04, 0.0), (-0.30, -3.0), (0.59, 7.0), (0.69, 13.0), (0.705, 15.0), (-0.90, -15.0)],
)
def test_kessler_correction_antisymmetric(cpr, step):
    assert kessler_correction(cpr) == step
    assert kessler_correction(-cpr) == -step


def test_kessler_skips_first_year_and_follows_polynomial():
    rain = np.array([800.0, 900.0, 700.0])
    spring = np.array([300.0, 330.0, 250.0])
    autumn = np.array([280.0, 280.0, 280.0])  # zero anomaly -> zero correction
    values = kessler(rain, spring, autumn)
    mu = 100.0 * 330.0 / 900.0
    rate = 0.0003 * mu**3 - 0.0339 * mu**2 + 2.2778 * mu - 1.5758
    assert np.isnan(values[0])
    assert values[1] == pytest.approx(rate * 900.0 / 100.0)


def test_weather_estimate_outputs_and_refusals():
    rain, temp = weather()
    assert weather_estimate("guttman_zuckerman", rain, None).index.tolist() == [
        2015,
        2016,
        2017,
        2018,
    ]
    assert weather_estimate("kessler", rain, None).index.tolist() == [2016, 2017, 2018]
    assert weather_estimate("turc", rain, temp).index.size == 4
    assert WEATHER_ESTIMATORS == ("turc", "guttman_zuckerman", "kessler")
    with pytest.raises(DataError) as exc:
        weather_estimate("turc", rain, None)
    assert exc.value.code == "E206"
    with pytest.raises(DataError) as exc:
        weather_estimate("turc", None, temp)
    assert exc.value.code == "E206"
    with pytest.raises(ValueError):
        weather_estimate("eckhardt", rain, temp)


def test_kessler_needs_two_consecutive_complete_years():
    rain, _ = weather()
    gap = rain.copy()
    gap["2017-01-01":"2017-12-31"] = np.nan
    with pytest.raises(DataError) as exc:
        weather_estimate("kessler", gap, None)
    assert exc.value.code == "E206"


def test_computed_recharge_mean_rate_and_short_window_refusal():
    rain, temp = weather()
    window = (pd.Timestamp("2016-01-01"), pd.Timestamp("2017-12-31"))
    steady = computed_recharge("turc", rain, temp, window)
    assert steady.yearly.index.tolist() == [2016, 2017]
    assert steady.record.unit == "mm/day" and steady.record.source == "turc"
    assert steady.record.stamps.size == 731
    assert np.all(steady.record.values == steady.yearly.mean() / 365.25)
    with pytest.raises(DataError) as exc:
        computed_recharge(
            "turc", rain, temp, (pd.Timestamp("2016-01-01"), pd.Timestamp("2016-06-30"))
        )
    assert exc.value.code == "E201"


# -- hydrograph baseflow filters and closing factor --------------------------------------


def test_chapman_maxwell_asymptote_and_bound():
    q = np.full(400, 10.0)
    bf = chapman_maxwell(q, 0.95, 5)
    assert np.all((bf >= 0.0) & (bf <= q))
    assert bf[-1] == pytest.approx(5.0, rel=1e-6)


@pytest.mark.parametrize("bfi_max", [0.25, 0.5, 0.8])
def test_eckhardt_asymptote_and_bound(bfi_max):
    q = np.full(600, 10.0)
    bf = eckhardt(q, 0.97, bfi_max, 5)
    assert np.all((bf >= 0.0) & (bf <= q))
    assert bf[-1] == pytest.approx(10.0 * bfi_max, rel=1e-6)


def test_filters_start_from_five_day_minimum():
    q = np.array([9.0, 4.0, 8.0, 7.0, 6.0, 20.0])
    assert chapman_maxwell(q, 0.9, 5)[0] == 4.0
    assert eckhardt(q, 0.9, 0.5, 5)[0] == 4.0


def test_recession_constant_recovers_exact_exponential_decay():
    t = np.arange(40)
    q = np.concatenate([10.0 * 0.95**t, 30.0 * 0.95**t])
    assert recession_constant(q, min_days=5, skip_days=2) == pytest.approx(0.95, rel=1e-9)


def test_wallingford_baseflow_bounds_and_infiltration_ratio():
    t = np.arange(365 * 2 + 1)
    q = 2.0 + 1.5 * np.cos(2 * np.pi * t / 365) + 12.0 * (0.6 ** (t % 60))
    gauge = daily_series(q, start="2015-01-01")
    _, bf, yearly_bfi = wallingford_baseflow(gauge)
    valid = bf.notna()
    assert np.all((bf[valid] >= 0.0) & (bf[valid] <= gauge[valid] + 1e-12))
    ratio, idx = gauge_infiltration_ratio(gauge)
    assert ratio == round(float(idx.min()), 2)
    assert 0.0 < ratio <= 1.0


def test_short_gaps_interpolated_and_long_gaps_split():
    series = daily_series(np.arange(60.0), start="2020-01-01")
    series.iloc[10:13] = np.nan  # 3 days: filled
    series.iloc[30:36] = np.nan  # 6 days: split
    pieces = daily_pieces(series, 3, 10)
    assert len(pieces) == 2
    assert pieces[0].iloc[11] == pytest.approx(11.0)
    assert pieces[1].index[0] == series.index[36]


def test_annual_totals_requires_90_percent_coverage():
    index = pd.date_range("2019-01-01", "2020-12-31", freq="D")
    daily = pd.Series(1.0, index=index)
    incomplete = daily[~((daily.index.year == 2020) & (daily.index.month <= 3))]
    totals = annual_totals(incomplete)
    assert totals.index.tolist() == [2019] and totals[2019] == pytest.approx(365.0)
    assert annual_totals(daily).tolist() == pytest.approx([365.0, 366.0])
    lenient = annual_totals(incomplete, GapRules(covered_share=0.7))
    assert lenient.index.tolist() == [2019, 2020]


def test_wallingford_refuses_too_short_gauge():
    with pytest.raises(DataError) as exc:
        wallingford_baseflow(daily_series(np.arange(9.0)))
    assert exc.value.code == "E206"


def test_closing_factor_exact_ratio_and_overlap_refusal():
    gauge = daily_series(np.full(400, 1.8))
    water = daily_series(np.full(400, 0.9))
    assert closing_factor(gauge, water, 365) == pytest.approx(2.0)
    with pytest.raises(DataError) as exc:
        closing_factor(gauge, daily_series(np.ones(364)), 365)
    assert exc.value.code == "E206"
    with pytest.raises(DataError) as exc:
        closing_factor(gauge, daily_series(np.ones(400), start="2017-01-01"), 365)
    assert exc.value.code == "E206"


# -- water-table fluctuation -------------------------------------------------------------


def test_wtf_rise_and_recession_extrapolation():
    head = np.array([10.0, 10.2, 10.1, 10.4, 10.3])
    assert wtf(head, 0.05, correction="none").sum() == pytest.approx(1000 * 0.05 * 0.5)
    falling = 10.0 + 2.0 * np.exp(-0.05 * np.arange(20))
    rise = np.linspace(falling[-1], falling[-1] + 0.5, 4)[1:]
    second = rise[-1] - 0.01 * np.arange(1, 12)
    series = np.concatenate([[falling[0] - 0.1], falling, rise, second])
    assert wtf(series, 0.05).sum() > wtf(series, 0.05, correction="none").sum()


def test_wtf_datum_invariant_and_ignores_accelerating_declines():
    t = np.arange(60)
    head = 2.0 * np.exp(-0.05 * (t % 30)) + 0.3 * (t // 30)
    assert wtf(head, 0.05).sum() == pytest.approx(wtf(head + 450.0, 0.05).sum())
    growing = np.concatenate(
        [[9.0], 10.0 - 0.01 * np.arange(1, 10) ** 2, [10.5], 10.5 - 0.02 * np.arange(1, 8)]
    )
    np.testing.assert_allclose(
        wtf(growing, 0.05).sum(), wtf(growing, 0.05, correction="none").sum()
    )


# -- options and registry ----------------------------------------------------------------


@pytest.mark.parametrize(
    "table",
    [
        {"enabled": True},
        {"methods": ["espere"]},
        {"methods": []},
        {"methods": ["wtf"]},
        {"soil_methods": ["bucket"]},
        {"soil": {"capacity": "100 mm"}},
        {"soil_methods": "all", "soil": {"capacity": "100 mm", "method": "dingman"}},
        {"eckhardt": {"k": 1.0}},
        {"wtf": {"specific_yield": 0.9}},
        {"extra": 1},
    ],
)
def test_invalid_estimate_options_are_refused(table):
    with pytest.raises((ValidationError, ValueError)):
        RechargeEstimatesOptions.model_validate(table)


def test_estimators_registry_and_deduplication():
    assert list(ESTIMATORS) == [
        "turc",
        "guttman_zuckerman",
        "kessler",
        "wallingford",
        "chapman_maxwell",
        "eckhardt",
        "wtf",
        "closing_factor",
    ]
    options = RechargeEstimatesOptions(methods=["eckhardt", "turc", "turc"])
    assert options.methods == ["eckhardt", "turc"]


@pytest.mark.parametrize(
    ("first", "freq"),
    [("2019-01-01", "MS"), ("2019-01-31", "ME"), ("2019-01-01", "YS")],
    ids=["month starts", "month ends", "years"],
)
def test_a_monthly_or_yearly_record_covers_every_day_it_stands_for(first, freq):
    stamps = pd.date_range(first, "2020-12-31", freq=freq)
    record = Record(
        stamps=stamps.values.astype("datetime64[s]"),
        values=np.full(stamps.size, 2.0),
        unit="mm/day",
        source="file",
    )
    daily = on_each_day(basin_series(Loaded("recharge", records=(record,)), None))
    assert annual_totals(daily).tolist() == pytest.approx([730.0, 732.0])
    days = (daily.index.values, daily.values)
    gauge, water = closure_days("2019-01-01", "2020-12-31", days, days)
    assert water.size == 731


def test_a_comparison_skips_the_method_whose_grid_holds_no_data():
    axes = {"time": pd.date_range("2019-01-01", periods=3).values, "y": [0.0, 1.0], "x": [0.0, 1.0]}
    empty = xr.Dataset({"precipitation": (("time", "y", "x"), np.full((3, 2, 2), np.nan))}, axes)
    options = RechargeEstimatesOptions(methods=["guttman_zuckerman"])
    rows, skipped = estimate_recharge(
        options,
        {"precipitation": Loaded("precipitation", fields=(empty,))},
        area_km2=1.0,
        outline=None,
        window=None,
        run_water=None,
    )
    assert rows == [] and "no valid pixel" in skipped["guttman_zuckerman"]


@pytest.mark.parametrize(
    ("stamps", "covered", "empty"),
    [
        (pd.date_range("2019-01-01", periods=10, freq="7D"), 70, 0),
        (pd.date_range("2019-01-01", periods=12, freq="30D"), 360, 0),
        (pd.DatetimeIndex(["2019-01-01", "2019-02-01", "2019-04-01", "2019-05-01"]), 120, 31),
    ],
    ids=["weeks", "30 days", "a missing month"],
)
def test_each_sample_stands_for_its_days_and_a_hole_stays_empty(stamps, covered, empty):
    daily = on_each_day(pd.Series(1.0, index=stamps))
    assert daily.count() == covered and daily.isna().sum() == empty
