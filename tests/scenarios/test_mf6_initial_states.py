"""A steady start and a cyclic start of MODFLOW 6 on the island project."""

from __future__ import annotations

import dataclasses
import warnings

import numpy as np
import pytest

from hydromodpy.model.initial import CyclicSpinupStrategy, CyclicStart, SteadyStart
from hydromodpy.solvers import solve
from tests.scenarios.test_mf6_packages import built

CLOSURE_M = 1e-2
"""The start is solved to 1 mm per iteration, so the head it gives is good to 1 cm."""


@pytest.fixture
def island(scratch):
    """The model of the island (three months), its options and its call."""
    model, _, options, call = built(scratch, "island_transient.toml")
    return model, options, call


def test_a_steady_start_does_not_move_under_a_constant_forcing(island):
    model, options, call = island
    constant = np.broadcast_to(model.recharge.mean(axis=0), model.recharge.shape)
    model = dataclasses.replace(model, recharge=constant, initial=SteadyStart())
    heads = solve(model, "modflow6", options, call).native["heads"]
    active = np.asarray(model.column.idomain) > 0
    assert np.abs(heads[-1] - heads[0])[active].max() <= CLOSURE_M


def test_a_cyclic_start_that_settles_comes_back_to_its_start(island):
    model, options, call = island
    # a fast aquifer forgets its start in a few cycles
    strategy = CyclicSpinupStrategy(max_cycles=30, tol_head_m=0.01)
    model = dataclasses.replace(
        model, K=model.K * 20.0, Sy=model.Sy * 0.2, initial=CyclicStart(strategy)
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error", UserWarning)
        sim = solve(model, "modflow6", options, call)
    spinup = sim.native["cyclic_spinup"]
    assert spinup["settled"] and 1 < spinup["cycles"] < 30
    assert spinup["max_head_diff_m"] <= 0.01
    active = np.asarray(model.column.idomain) > 0
    start = sim.native["ic"].strt.get_data()
    assert np.abs(sim.native["heads"][-1] - start)[active].max() <= 0.01 + CLOSURE_M


def test_a_cyclic_start_that_does_not_settle_warns(island):
    model, options, call = island
    strategy = CyclicSpinupStrategy(max_cycles=2, tol_head_m=1e-6)
    model = dataclasses.replace(model, initial=CyclicStart(strategy))
    with pytest.warns(UserWarning, match="did not settle: the head still moves by"):
        sim = solve(model, "modflow6", options, call)
    assert not sim.native["cyclic_spinup"]["settled"]
    assert "heads" in sim.native
