"""Recharge estimators of [recharge_estimates]: v2 oracle kernels, closed forms, refusals."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError

from hydromodpy.errors import DataError
from hydromodpy.model.estimates import (
    ESTIMATORS,
    WEATHER_ESTIMATORS,
    RechargeEstimatesOptions,
    annual_totals,
    chapman_maxwell,
    closing_factor,
    computed_recharge,
    daily_pieces,
    eckhardt,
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

KERNELS = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21"
    "/oracle/cases/projects/kernels/kernels.npz"
)


@pytest.fixture(scope="module")
def kernels():
    if not KERNELS.exists():
        pytest.skip("oracle kernels.npz is missing")
    return np.load(KERNELS)


def storm_discharge(n_days: int = 730) -> np.ndarray:
    """A slow recession every 60 days, with a sharp storm peak on top of it (v2 test input)."""
    t = np.arange(n_days)
    return 2.0 + 1.5 * np.cos(2 * np.pi * t / 365) + 12.0 * (0.6 ** (t % 60))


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


# -- oracle: the v2 kernels at seed 42, KERNEL class (rtol 1e-12, atol 1e-14) -------------------


def test_the_kernels_equal_the_v2(kernels):
    p, temp, q, head = (kernels[f"in|{k}"] for k in ("p", "temp", "q", "head"))
    yearly = p.reshape(3, 365)
    calls = {
        "turc": turc(p, temp),
        "guttman_zuckerman": guttman_zuckerman(p),
        "kessler": kessler(yearly.sum(1), yearly[:, :120].sum(1), yearly[:, 243:].sum(1)),
        "chapman_maxwell": chapman_maxwell(q, 0.925),
        "eckhardt": eckhardt(q, 0.925, 0.8),
        "wtf": wtf(head, 0.05),
    }
    for key, got in calls.items():
        np.testing.assert_allclose(
            got, kernels[key], rtol=1e-12, atol=1e-14, equal_nan=True, err_msg=key
        )


def test_the_estimators_dict_holds_the_callable_the_oracle_calls(kernels):
    np.testing.assert_allclose(
        ESTIMATORS["wallingford"][3](kernels["in|q"]),
        kernels["wallingford|baseflow"],
        rtol=1e-12,
        atol=1e-14,
        equal_nan=True,
    )


def test_wallingford_baseflow_and_its_yearly_index_equal_the_v2(kernels):
    gauge = daily_series(kernels["in|q"], start="2000-01-01")
    _, baseflow, index = wallingford_baseflow(gauge)
    np.testing.assert_allclose(
        baseflow.to_numpy(), kernels["wallingford|baseflow"], rtol=1e-12, atol=1e-14, equal_nan=True
    )
    np.testing.assert_allclose(
        index.to_numpy(), kernels["wallingford|quickflow"], rtol=1e-12, atol=1e-14, equal_nan=True
    )


def test_the_infiltration_ratio_is_the_lowest_yearly_index_rounded(kernels):
    gauge = daily_series(kernels["in|q"], start="2000-01-01")
    ratio, index = gauge_infiltration_ratio(gauge)
    assert index.tolist() == pytest.approx(kernels["wallingford|quickflow"].tolist())
    assert ratio == round(float(np.nanmin(kernels["wallingford|quickflow"])), 2) == 0.94


# -- weather -------------------------------------------------------------------------------------


def test_turc_is_its_closed_form_and_has_no_value_where_its_capacity_is_not_positive():
    capacity = 300.0 + 25.0 * 11.0 + 0.05 * 11.0**3
    expected = 900.0 * (1.0 - 1.0 / np.sqrt(0.9 + (900.0 / capacity) ** 2))
    assert turc(np.array([900.0]), np.array([11.0]))[0] == pytest.approx(expected)
    assert np.isnan(turc(np.array([500.0]), np.array([-12.0]))[0])


@pytest.mark.parametrize(
    ("rain", "recharge"),
    [
        pytest.param(100.0, 0.0, id="below 180 mm gives no recharge"),
        pytest.param(599.0, 0.45 * (599.0 - 180.0), id="first line"),
        pytest.param(600.0, 0.88 * (600.0 - 410.0), id="600 starts the second"),
        pytest.param(1000.0, 0.97 * (1000.0 - 463.0), id="1000 belongs to the third"),
        pytest.param(1300.0, 0.97 * (1300.0 - 463.0), id="third line"),
    ],
)
def test_guttman_zuckerman_lines_and_thresholds(rain, recharge):
    assert guttman_zuckerman(np.array([rain]))[0] == pytest.approx(recharge)


@pytest.mark.parametrize(
    ("cpr", "step"),
    [(0.04, 0.0), (-0.30, -3.0), (0.59, 7.0), (0.69, 13.0), (0.705, 15.0), (0.90, 15.0)],
)
def test_kessler_steps_leave_no_gap(cpr, step):
    assert kessler_correction(cpr) == step


def test_kessler_skips_the_first_year_and_follows_its_polynomial():
    rain = np.array([800.0, 900.0, 700.0])
    spring = np.array([300.0, 330.0, 250.0])
    autumn = np.array([280.0, 280.0, 280.0])  # every autumn is the mean: no correction
    values = kessler(rain, spring, autumn)
    mu = 100.0 * 330.0 / 900.0
    rate = 0.0003 * mu**3 - 0.0339 * mu**2 + 2.2778 * mu - 1.5758
    assert np.isnan(values[0])
    assert values[1] == pytest.approx(rate * 900.0 / 100.0)


def test_a_weather_estimate_gives_one_value_a_year_and_names_what_is_missing():
    rain, temp = weather()
    assert weather_estimate("guttman_zuckerman", rain, None).index.tolist() == [
        2015,
        2016,
        2017,
        2018,
    ]
    assert weather_estimate("kessler", rain, None).index.tolist() == [2016, 2017, 2018]
    assert weather_estimate("turc", rain, temp).index.size == 4
    with pytest.raises(DataError, match="no temperature"):
        weather_estimate("turc", rain, None)
    with pytest.raises(DataError, match="no precipitation"):
        weather_estimate("turc", None, temp)
    with pytest.raises(ValueError, match="not a weather estimator"):
        weather_estimate("eckhardt", rain, temp)
    assert WEATHER_ESTIMATORS == ("turc", "guttman_zuckerman", "kessler")


def test_kessler_needs_two_consecutive_complete_years():
    rain, _ = weather()
    gap = rain.copy()
    gap["2017-01-01":"2017-12-31"] = np.nan  # 2017 falls under 90 % of its days
    with pytest.raises(DataError, match="two consecutive complete years"):
        weather_estimate("kessler", gap, None)


def test_the_steady_formula_is_the_yearly_mean_over_365_25_days_on_every_day_of_the_window():
    rain, temp = weather()
    window = (pd.Timestamp("2016-01-01"), pd.Timestamp("2017-12-31"))
    steady = computed_recharge("turc", rain, temp, window)
    assert steady.yearly.index.tolist() == [2016, 2017]
    assert steady.record.unit == "mm/day"
    assert steady.record.source == "turc"
    assert steady.record.stamps[0] == np.datetime64("2016-01-01", "s")
    assert steady.record.stamps.size == 731
    assert np.all(steady.record.values == steady.yearly.mean() / 365.25)


def test_a_formula_over_less_than_a_year_is_refused():
    rain, temp = weather()
    with pytest.raises(DataError, match="no yearly value"):
        computed_recharge(
            "turc", rain, temp, (pd.Timestamp("2016-01-01"), pd.Timestamp("2016-06-30"))
        )


# -- gauge ---------------------------------------------------------------------------------------


def test_chapman_maxwell_tends_to_half_the_discharge():
    assert chapman_maxwell(np.full(400, 10.0), 0.95)[-1] == pytest.approx(5.0, rel=1e-6)


@pytest.mark.parametrize("bfi_max", [0.25, 0.5, 0.8])
def test_eckhardt_tends_to_bfi_max_of_the_discharge(bfi_max):
    assert eckhardt(np.full(600, 10.0), 0.97, bfi_max)[-1] == pytest.approx(
        10.0 * bfi_max, rel=1e-6
    )


def test_the_filters_start_from_the_minimum_of_the_first_five_days():
    q = np.array([9.0, 4.0, 8.0, 7.0, 6.0, 20.0])
    assert chapman_maxwell(q, 0.9)[0] == 4.0
    assert eckhardt(q, 0.9, 0.5)[0] == 4.0


def test_the_recession_constant_is_read_on_falling_days():
    t = np.arange(40)
    q = np.concatenate([10.0 * 0.95**t, 30.0 * 0.95**t])
    assert recession_constant(q) == pytest.approx(0.95, rel=1e-9)


def test_short_gaps_are_filled_and_long_ones_cut_the_series():
    series = daily_series(np.arange(60.0), start="2020-01-01")
    series.iloc[10:13] = np.nan  # 3 days: filled
    series.iloc[30:36] = np.nan  # 6 days: cut
    pieces = daily_pieces(series, 3)
    assert len(pieces) == 2
    assert pieces[0].iloc[11] == pytest.approx(11.0)
    assert pieces[1].index[0] == series.index[36]


def test_a_year_counts_only_when_covered_on_90_percent_of_its_days():
    index = pd.date_range("2019-01-01", "2020-12-31", freq="D")
    daily = pd.Series(1.0, index=index)
    daily = daily[~((daily.index.year == 2020) & (daily.index.month <= 3))]
    totals = annual_totals(daily)
    assert totals.index.tolist() == [2019]
    assert totals[2019] == pytest.approx(365.0)
    assert annual_totals(pd.Series(1.0, index=index)).tolist() == pytest.approx([365.0, 366.0])


def test_a_gauge_with_no_long_enough_stretch_is_refused():
    with pytest.raises(DataError, match="no stretch of 10 days"):
        wallingford_baseflow(daily_series(np.arange(9.0)))


def test_the_closing_factor_is_the_gauged_mean_over_the_run_mean():
    # the v2 test's own numbers (test_recharge_estimates.py:191, assertion at 210-212)
    gauge = daily_series(storm_discharge(1461) * 0.3)
    water = daily_series(np.full(1461, 0.8 + 0.1))
    assert closing_factor(gauge, water) == pytest.approx(
        (storm_discharge(1461) * 0.3).mean() / 0.9, rel=1e-6
    )
    assert closing_factor(gauge, water) == pytest.approx(0.8381244220605626, rel=1e-12)


def test_the_closing_factor_needs_a_year_in_common():
    gauge = daily_series(np.ones(400))
    with pytest.raises(DataError, match="less than a year"):
        closing_factor(gauge, daily_series(np.ones(364)))
    with pytest.raises(DataError, match="less than a year"):
        closing_factor(gauge, daily_series(np.ones(400), start="2017-01-01"))


# -- piezometer ----------------------------------------------------------------------------------


def test_wtf_without_correction_sums_the_rises():
    head = np.array([10.0, 10.2, 10.1, 10.4, 10.3])
    assert wtf(head, 0.05, correction="none").sum() == pytest.approx(1000 * 0.05 * 0.5)


def test_wtf_adds_back_the_decline_the_rain_interrupted():
    falling = 10.0 + 2.0 * np.exp(-0.05 * np.arange(20))
    rise = np.linspace(falling[-1], falling[-1] + 0.5, 4)[1:]
    second = rise[-1] - 0.01 * np.arange(1, 12)
    head = np.concatenate([[falling[0] - 0.1], falling, rise, second])
    assert wtf(head, 0.05).sum() > wtf(head, 0.05, correction="none").sum()


def test_wtf_does_not_depend_on_the_datum_nor_extend_declines_that_grow():
    t = np.arange(60)
    head = 2.0 * np.exp(-0.05 * (t % 30)) + 0.3 * (t // 30)
    assert wtf(head, 0.05).sum() == pytest.approx(wtf(head + 450.0, 0.05).sum())
    growing = np.concatenate(
        [[9.0], 10.0 - 0.01 * np.arange(1, 10) ** 2, [10.5], 10.5 - 0.02 * np.arange(1, 8)]
    )
    np.testing.assert_allclose(
        wtf(growing, 0.05).sum(), wtf(growing, 0.05, correction="none").sum()
    )


# -- options -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("table", "start"),
    [
        pytest.param({}, "enabled", id="enabled is required"),
        pytest.param(
            {"enabled": True, "methods": ["espere"]}, "methods = ['espere']", id="unknown method"
        ),
        pytest.param({"enabled": True, "methods": []}, "methods = []", id="empty list"),
        pytest.param(
            {"enabled": True, "methods": ["wtf"]},
            "needs the specific yield",
            id="wtf needs its yield",
        ),
        pytest.param(
            {"enabled": True, "soil_methods": ["bucket"]},
            "soil_methods = ['bucket']",
            id="unknown law",
        ),
        pytest.param(
            {"enabled": True, "soil": {"ru": 100}},
            "is read by soil_methods only",
            id="soil without laws",
        ),
        pytest.param(
            {"enabled": True, "soil_methods": "all", "soil": {"ru": 100, "method": "dingman"}},
            "is replaced by each law",
            id="soil method is replaced",
        ),
        pytest.param({"enabled": True, "eckhardt": {"k": 1.0}}, "k", id="k below one"),
        pytest.param(
            {"enabled": True, "wtf": {"specific_yield": 0.9}},
            "specific_yield",
            id="yield above 0.5",
        ),
        pytest.param({"enabled": True, "extra": 1}, "extra", id="unknown key"),
    ],
)
def test_the_options_refuse_what_the_v2_refused(table, start):
    with pytest.raises((ValidationError, ValueError)) as caught:
        RechargeEstimatesOptions.model_validate(table)
    assert start in str(caught.value)


def test_the_estimators_dict_is_the_v2_table_in_order():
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
    assert ESTIMATORS["turc"][:3] == (
        ("precipitation", "temperature"),
        "effective_rainfall",
        "Turc (1954)",
    )
    options = RechargeEstimatesOptions(enabled=True, methods=["eckhardt", "turc", "turc"])
    assert options.methods == ["eckhardt", "turc"]  # deduplicated, list order kept
