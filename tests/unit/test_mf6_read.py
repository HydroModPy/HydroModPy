"""The results of MODFLOW 6 obey the laws of the flow: balance, boundaries, means, faces."""

from __future__ import annotations

import dataclasses

import numpy as np
import pytest

from hydromodpy.errors import SolverError
from hydromodpy.model.wells import Well
from hydromodpy.solvers import Request
from hydromodpy.solvers.modflow6 import flow as mf6
from hydromodpy.solvers.modflow6 import results as mf6_read
from hydromodpy.solvers.modflow6.results import mean_of
from hydromodpy.store import MemoryStore
from tests.unit.test_mf6_build import SIDE, built, drain, fixed_head, small_model, time_axis


def slope(time=None, **changes):
    """Two layers between a head of 9 m and one of 6 m, a drain and a well between them."""
    model = small_model(nrow=3, ncol=6, nlay=2, time=time or time_axis(), recharge=5e-8, **changes)
    nper = model.time.ends.size
    west, east = [0, 6, 12], [5, 11, 17]
    return dataclasses.replace(
        model,
        boundaries=(
            fixed_head(west, np.full((nper, 3), 9.0)),
            fixed_head(east, np.full((nper, 3), 6.0), name="east_side", where="east"),
            drain([2, 8, 9], 7.5),
        ),
        wells=(Well("w", 1, 9, np.full(nper, -1e-4)),),
    )


def test_a_steady_budget_closes_and_the_listing_agrees(scratch):
    sim = mf6.run(built(slope(time_axis(steady=True)), scratch))
    store = MemoryStore(precision="exact")
    mf6.read(sim, store)
    budget = store.tables["budgets"]
    entering, leaving = budget["flux_in"].sum(), budget["flux_out"].sum()
    assert entering > 0.0
    assert entering == pytest.approx(leaving, rel=1e-6)
    checks = store.tables["checks"].set_index("name")["value"]
    assert abs(checks["water_budget_worst_percent_discrepancy"]) <= 0.01  # printed with 2 digits
    printed = store.tables["mass_balance"].iloc[0]
    # the listing counts the wells, the drains and the heads as the cells of the budget do
    assert printed["total_in"] == pytest.approx(entering, rel=1e-4)


def test_a_fixed_head_holds_and_a_drain_only_takes_water_out(scratch):
    sim = mf6.run(built(slope(time_axis((1.0, 5.0), nstp=2)), scratch))
    heads = sim.native["heads"]
    np.testing.assert_allclose(heads[:, 0, [0, 6, 12]], 9.0, atol=1e-9)
    np.testing.assert_allclose(heads[:, 0, [5, 11, 17]], 6.0, atol=1e-9)
    flow = mean_of(sim, "budget_drain")
    assert flow.max() <= 0.0 and flow.min() < 0.0
    assert not flow[:, 1].any()  # the drains are in the first layer


def test_a_drain_follows_its_conductance_and_stops_under_its_elevation(scratch):
    model = small_model(
        ncol=3,
        time=time_axis(steady=True),
        boundaries=(fixed_head([0], [8.0]), drain([1], 7.0, 1e-3), drain([2], 9.0, 1e-3)),
    )
    sim = mf6.run(built(model, scratch))
    head, flow = sim.native["heads"][0, 0], mean_of(sim, "budget_drain")[0, 0]
    assert flow[1] == pytest.approx(-1e-3 * (head[1] - 7.0), rel=1e-6)
    assert head[2] < 9.0 and flow[2] == 0.0


def test_the_faces_of_a_cell_bring_what_its_terms_take(scratch):
    idomain = np.ones((2, 18), dtype=np.int32)
    idomain[0, 10] = 0
    sim = mf6.run(built(slope(time_axis((2.0, 3.0), nstp=3), idomain=idomain), scratch))
    means = sim.native["means"]
    faces, terms = (
        mean_of(sim, "connection_flow"),
        sum(
            mean_of(sim, name)
            for name in (
                "budget_constant_head",
                "budget_drain",
                "budget_recharge",
                "budget_well",
                "budget_storage_elastic",
                "budget_storage_yield",
            )
        ),
    )
    a, b = means.connections.T
    assert (a < b).all()
    for faces_of_period, terms_of_period in zip(faces, terms, strict=True):
        entering = np.bincount(b, faces_of_period, minlength=36)
        entering -= np.bincount(a, faces_of_period, minlength=36)  # positive from a to b
        np.testing.assert_allclose(
            entering + terms_of_period.ravel(), 0.0, atol=1e-6 * np.abs(faces).max()
        )


def test_the_storage_of_a_period_is_the_fall_of_the_water_table(scratch):
    model = small_model(time=time_axis((4.0,), nstp=4), boundaries=(drain([4], 5.0),), recharge=0.0)
    sim = mf6.run(built(model, scratch))
    fall = 8.0 - sim.native["heads"][0, 0]
    released = mean_of(sim, "budget_storage_yield")[0, 0] * 4 * 86400.0
    # Newton smooths the storage of a cell only when it is nearly dry or full
    np.testing.assert_allclose(released, 0.1 * SIDE**2 * fall, rtol=1e-4)


def test_the_steps_of_a_period_have_its_mean(scratch):
    model = slope(time_axis((1.0, 3.0), nstp=3))
    periods = mf6.run(built(model, scratch))
    steps = mf6.run(built(model, scratch, every_step=True))
    means = steps.native["means"]
    assert means.kper.tolist() == [0, 0, 0, 1, 1, 1]
    assert steps.native["heads"].shape[0] == 6
    for name in ("budget_drain", "connection_flow", "budget_storage_yield", "specific_discharge_x"):
        flow = mean_of(steps, name)
        for kper, whole in enumerate(mean_of(periods, name)):
            inside = means.kper == kper
            mean = np.average(flow[inside], axis=0, weights=means.seconds[inside])
            np.testing.assert_allclose(mean, whole, atol=1e-12 * np.abs(flow).max())


def test_only_the_kept_fields_are_read_and_stored(scratch):
    keep = frozenset({"budget_drain"})
    sim = mf6.run(built(slope(), scratch), keep=keep)
    assert set(sim.native["means"].shapes) == {"budget_drain"}
    store = MemoryStore()
    mf6.read(sim, store, keep=keep)
    assert set(store.fields) == {"budget_drain"}
    with pytest.raises(SolverError, match="this run has no budget_recharge") as refusal:
        mean_of(sim, "budget_recharge")
    assert refusal.value.code == "E406"
    everything = MemoryStore()
    whole = mf6.run(built(slope(), scratch))
    mf6.read(whole, everything, keep=frozenset({"connection_flow"}))
    assert (
        everything.fields["connection_cells"].shape[0]
        == everything.fields["connection_flow"].shape[1]
    )


def test_a_field_written_by_blocks_is_the_whole_field(scratch, monkeypatch):
    sim = mf6.run(built(slope(time_axis((1.0,) * 5)), scratch))
    whole, blocks = MemoryStore(precision="exact"), MemoryStore(precision="exact")
    mf6.read(sim, whole)
    two_periods = 2 * 8 * 2 * 18  # bytes of a flow on 2 layers of 18 cells
    monkeypatch.setattr(mf6_read, "BLOCK_BYTES", two_periods)
    mf6.read(sim, blocks)
    assert whole.fields["budget_drain"].any()
    for name, values in whole.fields.items():
        np.testing.assert_array_equal(blocks.fields[name], values, err_msg=name)


def test_a_dry_well_pumps_less_than_it_asks_for(scratch):
    asked = -5e-3  # m3/s, far more than the strip can give
    model = small_model(
        time=time_axis((5.0, 5.0), nstp=5), wells=(Well("w", 0, 2, np.full(2, asked)),)
    )
    sim = mf6.run(built(model, scratch))
    percent = mf6_read.wells_pumped_percent(sim)
    assert 0.0 < percent < 100.0
    assert percent == pytest.approx(100.0 * mean_of(sim, "budget_well")[:, 0, 2].mean() / asked)
    model = dataclasses.replace(model, wells=(Well("w", 0, 2, np.full(2, -1e-6)),))
    gentle = mf6.run(built(model, scratch))
    assert mf6_read.wells_pumped_percent(gentle) == pytest.approx(100.0)


def test_the_observations_are_the_results_of_the_run(scratch):
    sim = mf6.run(built(slope(time_axis((1.0, 1.0))), scratch))
    asked = [
        Request("h", "head", "cell", cell=(0, 1, 2)),
        Request("q", "discharge", "domain"),
        Request("r", "budget_recharge", "cell", cell=(0, 1, 2), times="last"),
        Request("w", "budget_well", "domain"),
    ]
    got = mf6.observe(sim, asked)
    np.testing.assert_allclose(got["h"], sim.native["heads"][:, 0, 8])
    np.testing.assert_allclose(got["q"], -mean_of(sim, "budget_drain").sum(axis=(1, 2)))
    np.testing.assert_allclose(got["r"], [5e-8 * SIDE**2])
    np.testing.assert_allclose(got["w"], -1e-4)
    with pytest.raises(SolverError) as refusal:
        mf6.observe(sim, [Request("x", "stage", "lake", key="none")])
    assert refusal.value.code == "E406"
    with pytest.raises(SolverError) as refusal:
        mf6.observe(sim, [Request("x", "head", "cell", cell=(0, 9, 9))])
    assert refusal.value.code == "E407"


def test_a_point_is_in_its_cell_or_in_the_near_one_when_it_is_just_out(scratch):
    idomain = np.ones((2, 5), dtype=np.int32)
    idomain[0, 1] = 0
    sim = built(small_model(nlay=2, idomain=idomain), scratch)
    assert mf6.locate(sim, 5.0, 5.0) == (0, 0, 0)
    assert mf6.locate(sim, 15.0, 5.0) == (1, 0, 1)
    assert mf6.locate(sim, 55.0, 5.0) == (0, 0, 4)
    assert mf6.locate(sim, 500.0, 5.0) is None
    assert mf6.top_active_layer(sim, 0, 1) == 1
    assert mf6.top_active_layer(sim, 5, 0) is None


def test_a_face_is_listed_once_from_the_smaller_cell():
    pointer, neighbours = np.array([0, 2, 5, 7]), np.array([0, 1, 1, 0, 2, 2, 1])
    cells, slots = mf6_read.connection_pairs(pointer, neighbours)
    assert cells.tolist() == [[0, 1], [1, 2]]
    assert slots.tolist() == [3, 6]


def test_the_steps_are_averaged_up_to_each_saved_time():
    ends, values = np.array([1.0, 3.0, 4.0, 6.0]), np.array([[1.0], [4.0], [2.0], [5.0]])
    at_end, mean = mf6_read.on_saved_times(ends, values, np.array([3.0, 6.0]))
    assert at_end.ravel().tolist() == [4.0, 5.0]
    np.testing.assert_allclose(mean.ravel(), [(1.0 + 2 * 4.0) / 3, (2.0 + 2 * 5.0) / 3])
    with pytest.raises(SolverError) as refusal:
        mf6_read.on_saved_times(ends, values, np.array([3.0, 9.0]))
    assert refusal.value.code == "E406"


def test_a_well_that_gets_dry_is_named_and_a_gentle_one_is_not(scratch, recwarn):
    dry, gentle = Well("dry", 0, 2, np.full(2, -5e-3)), Well("gentle", 0, 2, np.full(2, -1e-6))
    model = small_model(time=time_axis((5.0, 5.0), nstp=5), wells=(gentle,))
    mf6_read.warn_of_dry_wells(mf6.run(built(model, scratch / "gentle")))
    assert not [w for w in recwarn if "model.wells" in str(w.message)]
    model = dataclasses.replace(model, wells=(dry,))
    with pytest.warns(UserWarning, match="dry got less than 90 %"):
        mf6_read.warn_of_dry_wells(mf6.run(built(model, scratch / "dry")))
