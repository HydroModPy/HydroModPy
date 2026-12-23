"""The ru that closes the budget against a gauge, and the recharge it gives at other ru."""

from __future__ import annotations

import numpy as np

from hydromodpy.model.soil import compute_soil
from hydromodpy.model.soil_budget import basin_water, ru_closing_budget, ru_ladder
from hydromodpy.model.soil_options import SoilOptions


def three_years():
    days = np.arange(np.datetime64("2001-01-01"), np.datetime64("2004-01-01"))
    season = np.cos(2 * np.pi * np.arange(days.size) / 365.25)
    rng = np.random.default_rng(1)
    rain = rng.exponential(2.5, days.size) * (1 + 0.5 * season)
    etp = 2.0 - 1.5 * season
    return compute_soil(
        rain[:, None, None],
        etp[:, None, None],
        SoilOptions(method="fao56", capacity="125 mm", kc=1.0),
        days,
        np.array([0.0]),
        np.array([0.0]),
        "EPSG:2154",
        bbox=(-500.0, -500.0, 500.0, 500.0),
    )


def test_the_closing_ru_is_the_ru_that_made_the_gauge():
    soil = three_years()
    recharge, runoff = basin_water(soil, soil.options)
    closure = ru_closing_budget(soil, (recharge + runoff)[:, 0])
    assert abs(closure.ru_mm - 125.0) <= 0.5
    assert closure.years == 3
    # the gauge is exact in each year, so every draw of years gives the same capacity
    assert closure.band_mm[0] - 0.5 <= 125.0 <= closure.band_mm[1] + 0.5
    # a larger gauge needs a soil that keeps less water
    assert closure.gauge_plus_bias_mm < closure.ru_mm < closure.gauge_minus_bias_mm
    assert closure.rain_minus_bias_mm < closure.ru_mm < closure.rain_plus_bias_mm


def test_the_recharge_falls_when_the_capacity_grows():
    rates = [row["recharge_mm_per_year"] for row in ru_ladder(three_years())]
    assert all(small > large for small, large in zip(rates, rates[1:], strict=False))


def test_a_trial_gives_the_water_of_a_whole_soil_run():
    soil = three_years()
    weights = soil.columns.basin_weight
    recharge, runoff = basin_water(soil, soil.options, [60.0, 125.0], [0.9, 1.0])
    np.testing.assert_allclose(recharge[:, 1], soil.fluxes.recharge @ weights, atol=1e-9)
    np.testing.assert_allclose(runoff[:, 1], soil.fluxes.runoff @ weights, atol=1e-9)
    assert not np.allclose(recharge[:, 0], recharge[:, 1])
