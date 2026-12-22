"""Analytical check of a 50 mm pulse routed through the soil linear reservoir.

A 50 mm pulse on a full soil with zero ETP enters a linear reservoir of time constant ``k``
days integrated exactly over 1-day steps. Its exact daily outflow is:

    Q(0) = P * (1 - k * a),    Q(t >= 1) = P * k * a^2 * exp(-(t - 1) / k)

where ``a = 1 - exp(-1 / k)``. Cumulative outflow reaches 95 % near ``t95 = -k * ln(0.05)``.
"""

from __future__ import annotations

import numpy as np
import pytest

from hydromodpy.model.soil import compute_soil
from hydromodpy.model.soil_options import SoilOptions

CRS = "EPSG:2154"
TRANSIT_TIMES_DAYS = (2.0, 5.0, 20.0)
PULSE_MM = 50.0
MAX_ERROR_MM = 1e-12
VOLUME_ERROR_MM = 1e-12
T95_TOLERANCE_DAYS = 1.0


def closed_form(transit_time_days: float, n_days: int) -> np.ndarray:
    k = transit_time_days
    a = 1.0 - np.exp(-1.0 / k)
    t = np.arange(n_days)
    return np.where(t == 0, PULSE_MM * (1.0 - k * a), PULSE_MM * k * a * a * np.exp(-(t - 1) / k))


def t95(recharge: np.ndarray) -> int:
    """First day whose cumulative recharge reaches 95 % of the pulse."""
    return int(np.argmax(np.cumsum(recharge) >= 0.95 * PULSE_MM))


@pytest.mark.parametrize("transit_time_days", TRANSIT_TIMES_DAYS)
def test_a_routed_impulse_matches_the_exponential_reservoir(transit_time_days: float):
    n_days = int(60 * transit_time_days) + 10
    days = np.arange(
        np.datetime64("2015-01-01"), np.datetime64("2015-01-01") + np.timedelta64(n_days, "D")
    )
    precipitation = np.zeros((n_days, 1, 1))
    precipitation[0, 0, 0] = PULSE_MM
    etp = np.zeros((n_days, 1, 1))
    options = SoilOptions(
        capacity="120 mm", transit_time=f"{transit_time_days} days", spinup="none"
    )

    product = compute_soil(
        precipitation,
        etp,
        options,
        days,
        np.array([0.0]),
        np.array([0.0]),
        CRS,
        bbox=(0.0, 0.0, 1000.0, 1000.0),
    )
    recharge = product.recharge.reshape(-1)

    expected = closed_form(transit_time_days, n_days)
    assert np.max(np.abs(recharge - expected)) < MAX_ERROR_MM
    assert abs(recharge.sum() - PULSE_MM) < VOLUME_ERROR_MM
    expected_t95 = -transit_time_days * np.log(0.05)
    assert abs(t95(recharge) - expected_t95) <= T95_TOLERANCE_DAYS
