"""The budget the linear reservoir stores when every period is steady."""

from __future__ import annotations

import dataclasses

import numpy as np
import pytest

from hydromodpy.call import Call
from hydromodpy.model.recharge import Native
from hydromodpy.solvers import reservoir, solve
from hydromodpy.store import MemoryStore
from tests.refusals.test_solvers import START, on_one_cell, reservoir_options
from tests.unit.test_mf6_build import time_axis

TAU_S = 30.0 * 86400.0


def test_steady_periods_store_no_water_and_hold_the_depth_of_their_mean_recharge(scratch):
    """Ten days of 3e-8 m/s whose last one is dry, then ten days of 3e-8 m/s."""
    rates = np.full(20, 3.0e-8)
    rates[9] = 0.0
    edges = START + np.arange(21).astype("timedelta64[D]")
    model = dataclasses.replace(
        on_one_cell(),
        time=time_axis((10.0, 10.0), steady=True),
        recharge=np.array([[2.7e-8], [3.0e-8]]),
        recharge_native=Native(edges=edges, rates=rates),
    )
    store = MemoryStore()
    sim = solve(model, "linear_reservoir", reservoir_options(), Call.local(scratch))
    reservoir.read(sim, store)
    series = store.tables["timeseries"].set_index("variable")["value"]
    np.testing.assert_allclose(series["discharge"], [2.7e-2, 3.0e-2], rtol=1e-12)
    np.testing.assert_allclose(series["reservoir_storage"], [TAU_S * 2.7e-8, TAU_S * 3e-8])
    budgets = store.tables["budgets"].set_index("term")[["flux_in", "flux_out"]]
    assert not budgets.loc["budget_storage"].to_numpy().any()
    assert sim.native["metrics"]["reservoir_mass_closed_m3"] == pytest.approx(0.0, abs=1e-9)
