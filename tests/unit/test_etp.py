"""The ETP formulas of [data.etp] formula, against the v2 numbers and the oracle kernels.

The v2 reference values of the table below were computed once by the frozen v2
(`model/soil/etp.py`) on the dates and temperatures given. The oracle `kernels.npz`
holds the two formulas on 1095 days drawn at seed 42, called with a 1-D temperature,
which broadcasts to (T, T).
"""

from __future__ import annotations

from pathlib import Path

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

ORACLE = Path("/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle")
KERNELS = ORACLE / "cases/projects/kernels/kernels.npz"

DAYS = np.array(["2000-01-01", "2000-02-29", "2000-07-01", "2001-03-15"], "M8[D]")
LAT = np.array([48.1])
TEMP = np.array([[10.0], [25.0], [-6.0], [0.0]])  # (T, N)

# computed once by the v2 on the inputs above
V2_RE = [8.871448662795455, 19.223077062661506, 41.50866903910596, 23.248274469409605]
V2_DAY_LENGTH = [8.220812669297615, 10.81528670801182, 15.786006166080323, 11.635002007560885]
V2_OUDIN = [0.543149918130334, 2.3538461709381435, 0.0, 0.4744545810083593]
V2_HAMON = [1.0638782706160155, 3.434672483402561, 0.6867456143967249, 0.7754311477059557]


def test_the_day_of_year_reads_the_date_not_a_counter():
    assert day_of_year(DAYS).tolist() == [1, 60, 183, 74]  # 2000-02-29 is the 60th day


@pytest.mark.parametrize(
    ("fn", "expected"),
    [
        (extraterrestrial_radiation, V2_RE),
        (day_length_forsythe, V2_DAY_LENGTH),
        (oudin, V2_OUDIN),
        (hamon, V2_HAMON),
    ],
)
def test_a_formula_gives_the_v2_numbers(fn, expected):
    args = (
        (LAT, DAYS)
        if fn in (extraterrestrial_radiation, day_length_forsythe)
        else (TEMP, LAT, DAYS)
    )
    np.testing.assert_allclose(np.ravel(fn(*args)), expected, rtol=1e-15)


def test_oudin_is_zero_below_minus_five_degrees_and_hamon_never_negative():
    cold = np.array([[-10.0], [-5.0]])
    days = np.array(["2001-01-15", "2001-01-16"], "M8[D]")
    assert np.all(oudin(cold, LAT, days) == 0.0)
    assert np.all(hamon(cold, LAT, days) >= 0.0)


@pytest.mark.skipif(not KERNELS.exists(), reason="oracle kernels.npz is missing")
@pytest.mark.parametrize("name", sorted(ETP))
def test_a_formula_is_the_oracle_kernel(name):
    z = np.load(KERNELS)
    got = ETP[name](z["in|temp"], z["in|lat"], z["in|days"])
    np.testing.assert_allclose(got, z[name], rtol=1e-12, atol=1e-14)
    assert got.shape == (1095, 1095)  # the broadcast artefact of the oracle call


def test_the_formulas_cover_a_grid_cell_by_cell():
    days = np.arange(np.datetime64("2001-01-01"), np.datetime64("2001-01-11"))
    temp = np.full((10, 1, 1), 12.0)
    got = etp_on_grid(temp, np.array([0.0]), np.array([0.0]), "EPSG:2154", days, "oudin")
    assert got.shape == (10, 1, 1)
    lat = etp_on_grid(temp, np.array([0.0]), np.array([0.0]), "EPSG:2154", days, "hamon")
    assert np.all(np.isfinite(got)) and np.all(got >= 0.0) and np.all(lat >= 0.0)
