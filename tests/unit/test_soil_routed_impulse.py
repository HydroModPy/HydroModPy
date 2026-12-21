"""A 50 mm pulse through the soil reservoir, driven end to end by `compute_soil`.

Port of the v2 validation case `projects/val_routed_impulse`
(`tests/validation/analytical/transient/test_a_routed_impulse_matches_the_exponential_reservoir.py`,
oracle row O33). Compared with the closed form of a 50 mm pulse on a full soil routed
through a linear reservoir of time constant k: `Q(0) = 50 (1 - k a)`,
`Q(t >= 1) = 50 k a^2 exp(-(t - 1) / k)`, `a = 1 - exp(-1 / k)`.

`spinup = "none"` starts the soil full, which is exactly the soil a pulse is compared
on. The tolerances are those of the v2 case: 1e-12 mm on the largest daily error and on
the volume, one day on t95.
"""

from __future__ import annotations

import numpy as np
import pytest

from hydromodpy.model.soil import SoilOptions, compute_soil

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
    options = SoilOptions(ru=120.0, transit_time=transit_time_days, spinup="none")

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
