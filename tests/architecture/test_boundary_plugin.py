"""A new kind of boundary enters MODFLOW 6 with one class, one writer and one line."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from hydromodpy.call import Call
from hydromodpy.solvers import solve
from hydromodpy.solvers.modflow6 import flow as mf6
from hydromodpy.solvers.modflow6 import packages
from hydromodpy.solvers.modflow6.results import mean_of
from hydromodpy.store import MemoryStore
from tests.unit.test_mf6_build import fixed_head, small_model, time_axis


@dataclass(frozen=True)
class GeneralHead:
    """An exchange with a far water body, positive into the aquifer when it is higher."""

    cells: np.ndarray
    head: float  # m
    conductance: float  # m2/s


def write_general_heads(gwf, model, rows) -> None:
    """GHB: inflow = conductance * (head of the water body - head of the cell), m3/s."""
    import flopy

    data = [[0, int(c), row.head, row.conductance] for row in rows for c in row.cells]
    flopy.mf6.ModflowGwfghb(gwf, stress_period_data=data)


def test_a_boundary_added_to_the_dict_runs_and_follows_its_law(scratch, monkeypatch):
    monkeypatch.setitem(packages.BOUNDARY_PACKAGES, GeneralHead, write_general_heads)
    far = GeneralHead(np.array([4]), head=6.0, conductance=2e-4)
    model = small_model(
        time=time_axis(steady=True), recharge=0.0, boundaries=(fixed_head([0], [9.0]), far)
    )
    sim = solve(model, "modflow6", mf6.Options(), Call.local(scratch))
    head = sim.native["heads"][-1, 0]
    flow = mean_of(sim, "budget_general_head")[-1, 0]
    assert 6.0 < head[4] < 9.0
    np.testing.assert_allclose(flow[4], 2e-4 * (6.0 - head[4]), rtol=1e-6)
    assert not flow[:4].any()
    # what leaves by the new boundary came in by the fixed head
    np.testing.assert_allclose(-flow[4], mean_of(sim, "budget_constant_head")[-1].sum(), rtol=1e-4)
    store = MemoryStore()
    mf6.read(sim, store)
    assert "budget_general_head" in store.fields
    assert "budget_general_head" in set(store.tables["budgets"]["term"])
