"""A new kind of boundary enters MODFLOW 6 with one class, one writer and one line."""

from __future__ import annotations

from dataclasses import dataclass, fields
from typing import ClassVar

import numpy as np
import pytest

from hydromodpy.call import Call
from hydromodpy.errors import SolverError
from hydromodpy.fields import FIELDS
from hydromodpy.model import TRAITS, Model
from hydromodpy.model.initial import steady_forcing
from hydromodpy.model.periods import window_of
from hydromodpy.solvers import SOLVERS, solve
from hydromodpy.solvers.modflow6 import flow as mf6
from hydromodpy.solvers.modflow6 import packages
from hydromodpy.solvers.modflow6.results import mean_of
from hydromodpy.store import MemoryStore
from tests.unit.test_mf6_build import fixed_head, small_model, time_axis


@dataclass(frozen=True)
class River:
    """A river over a bed: it gives no more water once the head is under the bottom of the bed."""

    per_period: ClassVar = ("stage",)

    cells: np.ndarray
    stage: np.ndarray  # m, (nper, n)
    bottom: float  # m
    conductance: float  # m2/s


def write_rivers(gwf, model, rows) -> None:
    """RIV: inflow = conductance * (stage - max(head of the cell, bottom)), m3/s."""
    import flopy

    data = {
        kper: [
            [0, int(c), float(stage), row.conductance, row.bottom]
            for row in rows
            for c, stage in zip(row.cells, row.stage[kper], strict=True)
        ]
        for kper in range(model.time.ends.size)
    }
    flopy.mf6.ModflowGwfriv(gwf, stress_period_data=data)


def test_a_boundary_added_to_the_dict_runs_and_follows_its_law(scratch, monkeypatch):
    monkeypatch.setitem(packages.BOUNDARY_PACKAGES, River, write_rivers)
    far = River(np.array([4]), stage=np.array([[6.0]]), bottom=5.0, conductance=2e-4)
    model = small_model(
        time=time_axis(steady=True), recharge=0.0, boundaries=(fixed_head([0], [9.0]), far)
    )
    sim = solve(model, "modflow6", mf6.Options(), Call.local(scratch))
    head = sim.native["heads"][-1, 0]
    flow = mean_of(sim, "budget_river")[-1, 0]
    assert 6.0 < head[4] < 9.0
    np.testing.assert_allclose(flow[4], 2e-4 * (6.0 - head[4]), rtol=1e-6)
    assert not flow[:4].any()
    # what leaves by the new boundary came in by the fixed head
    np.testing.assert_allclose(-flow[4], mean_of(sim, "budget_constant_head")[-1].sum(), rtol=1e-4)
    store = MemoryStore()
    mf6.read(sim, store)
    assert "budget_river" in store.fields
    assert "budget_river" in set(store.tables["budgets"]["term"])


def test_a_boundary_added_by_a_class_follows_the_periods_it_declares():
    """The mean start and the windows of a run read the class, so nothing is written for them."""
    river = River(np.array([4]), np.array([[6.0], [7.0], [8.0]]), bottom=5.0, conductance=2e-4)
    model = small_model(time=time_axis((1.0, 2.0, 3.0)), recharge=None, boundaries=(river,))
    (cut,) = window_of(model, slice(1, 3)).boundaries
    np.testing.assert_array_equal(cut.stage, [[7.0], [8.0]])
    (mean,) = steady_forcing(model).boundaries
    np.testing.assert_allclose(mean.stage, [[(6.0 + 2 * 7.0 + 3 * 8.0) / 6]])


@dataclass(frozen=True)
class Silent:
    """A boundary that does not say what varies in time."""

    cells: np.ndarray


@dataclass(frozen=True)
class Partial(River):
    """A boundary that leaves its table of stages out."""

    per_period: ClassVar = ()


@pytest.mark.parametrize(
    ("boundary", "said"),
    [
        (Silent(np.array([4])), "Silent does not say what varies in time"),
        (Partial(np.array([4]), np.array([[6.0]]), 5.0, 2e-4), "Partial holds a table in stage"),
    ],
)
def test_a_boundary_that_hides_what_varies_is_refused_before_the_solve(
    boundary, said, scratch, monkeypatch
):
    monkeypatch.setitem(packages.BOUNDARY_PACKAGES, type(boundary), write_rivers)
    model = small_model(boundaries=(boundary,))
    with pytest.raises(SolverError, match=said) as caught:
        solve(model, "modflow6", mf6.Options(), Call.local(scratch))
    assert caught.value.code == "E405"


@pytest.mark.parametrize("name", ["modflow6", "modflow_nwt", "boussinesq"])
def test_a_boundary_class_of_the_library_answers_for_itself(name):
    """Its trait is one of [model], and its budget term is stored by each solver that reads it."""
    solver = SOLVERS[name]
    for kind in solver.BOUNDARY_TYPES:
        assert set(kind.traits) <= TRAITS.keys() & solver.SUPPORTS
        assert kind.budget in solver.WRITES and kind.budget in FIELDS


def test_a_new_field_of_the_model_is_refused_until_the_periods_know_it():
    """Another field that varies would keep the rows of the whole run in a window."""

    @dataclass(frozen=True)
    class Wider(Model):
        snow: np.ndarray | None = None

    small = small_model(time=time_axis((1.0, 2.0)))
    wider = Wider(**{f.name: getattr(small, f.name) for f in fields(small)})
    with pytest.raises(SolverError, match="the field snow of the Model is not known here"):
        window_of(wider, slice(0, 1))
