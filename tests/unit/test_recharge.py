"""Recharge rates per period: steady rule, units, factor and sign, rows from the v2 rules.

v2: model/flow.py (first_clim number in the unit of the section, times factor) and
model/forcing/steady_periods.py (a steady period takes the first_clim rule, a transient
period keeps its own rate, a net rate keeps its sign when negative_to_evt is false).
"""

from __future__ import annotations

import numpy as np
import pytest

from hydromodpy.model.recharge import RechargeOptions, period_rates
from hydromodpy.time import axis

DAY = 86400.0
MONTHS = axis("2003-01-01", "2003-03-31", 1, "month", first_period_steady=True)


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        # one value for all periods, mm/day to m/s
        ({"values": 1.0}, [1e-3 / DAY] * 3),
        # factor applies to values
        (
            {"values": [1.0, 2.0, 3.0], "factor": 2.0, "first_clim": "first"},
            [2e-3 / DAY, 4e-3 / DAY, 6e-3 / DAY],
        ),
        # a number for first_clim is in the unit of the section, times the factor
        (
            {"values": [1.0, 2.0, 3.0], "factor": 2.0, "first_clim": 1.0},
            [2e-3 / DAY, 4e-3 / DAY, 6e-3 / DAY],
        ),
        # the mean of every period weighted by its length (31, 28, 31 days)
        ({"values": [1.0, 2.0, 3.0]}, [(31 + 56 + 93) / 90 * 1e-3 / DAY, 2e-3 / DAY, 3e-3 / DAY]),
        # without EVT, a negative rate stays a negative recharge
        (
            {"values": [-1.0, 2.0, -3.0], "negative_to_evt": False, "first_clim": "first"},
            [-1e-3 / DAY, 2e-3 / DAY, -3e-3 / DAY],
        ),
        ({"enabled": False, "values": 5.0}, [0.0] * 3),
    ],
)
def test_period_rates(options, expected):
    rates = period_rates(RechargeOptions(**options), MONTHS, n=2)
    assert rates.shape == (3, 2)
    np.testing.assert_allclose(rates[:, 0], expected, rtol=1e-12)
    np.testing.assert_array_equal(rates[:, 0], rates[:, 1])


def test_the_first_clim_number_is_converted():
    rates = period_rates(RechargeOptions(values=[1.0, 2.0, 3.0], first_clim=1.0), MONTHS, n=1)
    assert rates[0, 0] == pytest.approx(1e-3 / DAY, rel=1e-12)
