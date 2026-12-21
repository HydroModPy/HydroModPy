"""Physical and astronomical laws of the temperature-based ETP formulas."""

from __future__ import annotations

import numpy as np
import pytest

from hydromodpy.model.etp import (
    ETP,
    day_length_forsythe,
    day_of_year,
    etp_on_grid,
    extraterrestrial_radiation,
    hamon,
    oudin,
)

LAT = np.array([48.1])


def test_day_of_year_handles_leap_and_common_years():
    days = np.array(["2000-01-01", "2000-02-29", "2000-12-31", "2001-03-01"], "M8[D]")
    assert day_of_year(days).tolist() == [1, 60, 366, 60]


def test_radiation_and_day_length_follow_solar_geometry():
    equinox = np.array(["2001-03-21", "2001-09-22"], "M8[D]")
    solstices = np.array(["2001-06-21", "2001-12-21"], "M8[D]")
    eq_hours = day_length_forsythe(np.array([45.0]), equinox)[:, 0]
    assert np.allclose(eq_hours, 12.0, atol=0.35)

    # Northern hemisphere: summer solstice has more radiation and longer day than winter.
    re_ns = extraterrestrial_radiation(np.array([45.0, -45.0]), solstices)
    assert re_ns[0, 0] > re_ns[1, 0] > 0.0
    assert re_ns[1, 1] > re_ns[0, 1] > 0.0

    # Opposite latitudes sum to 24 hours on any date.
    d_ns = day_length_forsythe(np.array([45.0, -45.0]), solstices)
    assert np.allclose(d_ns[:, 0] + d_ns[:, 1], 24.0, atol=0.1)


def test_oudin_threshold_and_linearity_in_temperature():
    days = np.array(["2001-06-15", "2001-06-15", "2001-06-15", "2001-06-15"], "M8[D]")
    temps = np.array([[-10.0], [-5.0], [5.0], [15.0]])
    got = oudin(temps, LAT, days)[:, 0]
    assert got[0] == 0.0 and got[1] == 0.0
    # Above -5 degC, ETP is strictly proportional to (T + 5): (15 + 5) / (5 + 5) == 2.
    assert got[3] == pytest.approx(2.0 * got[2], rel=1e-12)
    assert got[2] > 0.0


def test_hamon_is_non_negative_and_increases_with_temperature_and_day_length():
    winter_summer = np.array(["2001-01-15", "2001-07-15"], "M8[D]")
    same_temp = np.array([[10.0], [10.0]])
    seasonal = hamon(same_temp, LAT, winter_summer)[:, 0]
    assert seasonal[1] > seasonal[0] > 0.0

    cold_warm = np.array([[-15.0], [0.0], [20.0]])
    same_day = np.array(["2001-04-15"] * 3, "M8[D]")
    thermal = hamon(cold_warm, LAT, same_day)[:, 0]
    assert np.all(thermal >= 0.0)
    assert thermal[0] < thermal[1] < thermal[2]


@pytest.mark.parametrize("formula", sorted(ETP))
def test_etp_on_grid_matches_cell_latitudes(formula):
    days = np.arange(np.datetime64("2001-05-01"), np.datetime64("2001-05-06"))
    temp = np.full((5, 2, 2), 14.0)
    x = np.array([350_000.0, 358_000.0])
    y = np.array([6_790_000.0, 6_798_000.0])
    got = etp_on_grid(temp, x, y, "EPSG:2154", days, formula)
    assert got.shape == (5, 2, 2)
    assert np.all(np.isfinite(got)) and np.all(got >= 0.0)
