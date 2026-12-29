"""A forcing changed during a MODFLOW 6 run, checked against the laws it must follow.

The main law is the explicit recurrence: on a flat closed aquifer with storage Sy and a
recharge R(h) that depends only on the depth of the water table, the run follows
h_{k+1} = h_k + R(h_k) dt / Sy exactly, because the forcing sees the head of the previous
step (the coupling is one step late) and MODFLOW 6 holds the value inside the step.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import numpy as np
import pandas
import pytest

from hydromodpy.errors import SolverError
from hydromodpy.model.boundaries import FixedHead
from hydromodpy.model.initial import HeadRule
from hydromodpy.solvers import TRANSPORTS, forcing, solve
from hydromodpy.solvers.modflow6 import coupled_transport, run_modflow
from hydromodpy.solvers.modflow6 import flow as mf6
from hydromodpy.solvers.modflow6 import results as mf6_read
from tests.unit.test_forcing import lake_model
from tests.unit.test_mf6_build import SIDE, built, drain, small_model, time_axis
from tests.unit.test_mf6_run import FEW_ITERATIONS

DAY = 86400.0


def test_the_water_budget_closes_step_by_step_and_its_recharge_term_is_the_applied_one(scratch):
    west = FixedHead(
        "west", "west", np.zeros(1, dtype=int), np.array([0]), np.array([[8.0], [8.0]])
    )
    model = small_model(time=time_axis((1.0, 2.0), nstp=2), boundaries=(west,))
    applied = []

    def stronger(step):
        applied.append(1.0e-8 * (len(applied) + 1))
        return {"recharge": applied[-1]}

    sim = mf6.run(built(model, scratch, every_step=True), forcing=stronger)
    means = sim.native["means"]
    assert means.seconds.size == 4  # two steps in each of the two periods
    for t in range(4):
        rows = [row for row in means.balance if row[0] == t and row[1] == "domain"]
        net = sum(row[3] - row[4] for row in rows)
        scale = max(row[3] + row[4] for row in rows)
        assert abs(net) <= 1.0e-3 * scale, (
            f"step {t}: the budget does not close ({net:g} of {scale:g})"
        )
    # the recharge term of each solved step is the applied one, m3/s = m/s * the cell area
    # (cell 0 is the fixed head: MODFLOW 6 counts no recharge term on a constant-head cell)
    recharge = mf6_read.mean_of(sim, "budget_recharge")
    for k in range(4):
        np.testing.assert_allclose(recharge[k, 0, 1:], applied[k] * SIDE**2, rtol=1e-9)


def test_recharge_that_follows_the_depth_follows_the_explicit_recurrence(scratch):
    """R = R0 * depth / depth0 on a flat closed aquifer: h_{k+1} = h_k + R(h_k) dt / Sy."""
    r0, depth0 = 1.0e-7, 4.0  # m/s at depth0 m
    model = small_model(
        nrow=1, ncol=5, nlay=1, time=time_axis((10.0,), nstp=10), recharge=np.zeros((1, 5))
    )
    model = dataclasses.replace(
        model,
        initial=HeadRule("custom", 6.0),
        Ss=np.zeros((1, 5)),  # pure Sy storage
    )

    def by_depth(step):
        depth = step.model.ground - step.head[0]
        return {"recharge": r0 * depth / depth0}

    views = []
    sim = mf6.run(built(model, scratch), on_step=views.append, forcing=by_depth)
    dt = 10.0 * DAY / 10
    head = np.full(5, 6.0)
    recurrence = [head.copy()]
    for _ in range(10):
        head = head + r0 * (model.ground - head) / depth0 * dt / float(model.Sy[0, 0])
        recurrence.append(head.copy())
    run = np.array([view.head[0] for view in views])
    error = np.abs(run - np.array(recurrence)[1:]).max()
    # a constant recharge leaves its exact linear solution by the same 1e-6 of the rise, at any
    # closure of the solver, so the coupling adds nothing to it
    assert error <= 1.0e-6, f"the run leaves the recurrence by {error:g} m"
    # a scheme that were not one step late (R at the end of the step) would be far off
    implicit = [np.full(5, 6.0)]
    for _ in range(10):
        previous = implicit[-1]
        implicit.append(
            (previous + r0 * model.ground / depth0 * dt / float(model.Sy[0, 0]))
            / (1.0 + r0 / depth0 * dt / float(model.Sy[0, 0]))
        )
    assert np.abs(run - np.array(implicit)[1:]).max() > 1.0e-4
    assert len(forcing.read_record(sim.applied_forcing)) == 10


def test_a_well_by_name_and_a_lake_runoff_by_id(scratch):
    model = lake_model()
    applied = []

    def change(step):
        k = len(applied)
        applied.append((-2.0e-5 * (1.0 + 0.2 * k), 1.0e-4 + 1.0e-5 * k))
        return {"wells": {"w1": applied[-1][0]}, "lake_runoff": {"l0": applied[-1][1]}}

    sim = mf6.run(built(model, scratch, every_step=True), forcing=change)
    steps = sim.native["means"].seconds.size
    assert steps == len(applied) == 15  # 3 periods of 5 steps
    well = mf6_read.mean_of(sim, "budget_well")
    for k in range(steps):
        np.testing.assert_allclose(well[k, 1, 4], applied[k][0], rtol=1e-9)
    # the lake budget of each step closes with the runoff that was applied
    table = pandas.read_csv(next(sim.folder.glob("*.lak.budget.csv")))
    np.testing.assert_allclose(table["RUNOFF_IN"].to_numpy(), [a[1] for a in applied], rtol=1e-9)
    assert table["PERCENT_DIFFERENCE"].abs().max() <= 1.0e-6
    # what the function set is recorded step by step, under the names of the Model
    with np.load(sim.applied_forcing) as record:
        for k in (0, 7, 14):
            assert record[f"step{k}/wells/w1"] == pytest.approx(applied[k][0])
            assert record[f"step{k}/lake_runoff/l0"] == pytest.approx(applied[k][1])


def test_two_layers_with_an_inactive_cell_in_the_top_one(scratch):
    idomain = np.ones((2, 5), dtype=np.int32)
    idomain[0, 2] = -1  # pass-through: the recharge of the column lands in the layer below
    model = small_model(
        nrow=1,
        ncol=5,
        nlay=2,
        idomain=idomain,
        time=time_axis((1.0,), nstp=3),
        boundaries=(
            FixedHead("west", "west", np.zeros(1, dtype=int), np.array([0]), np.array([[8.0]])),
        ),
    )
    seen = []

    def per_cell(step):
        seen.append(step.head)
        return {"recharge": np.linspace(1e-8, 5e-8, 5)}

    sim = mf6.run(built(model, scratch, every_step=True), forcing=per_cell)
    assert np.isnan(seen[0][0, 2]) and np.isfinite(seen[0][1, 2])  # NaN where inactive
    assert not seen[0].flags.writeable
    recharge = mf6_read.mean_of(sim, "budget_recharge")
    values = np.linspace(1e-8, 5e-8, 5) * SIDE**2
    for k in range(3):
        np.testing.assert_allclose(recharge[k, 1, 2], values[2], rtol=1e-9)  # layer below
        assert recharge[k, 0, 2] == 0.0  # the inactive cell takes no recharge
        np.testing.assert_allclose(recharge[k, 0, 1], values[1], rtol=1e-9)
    with np.load(sim.applied_forcing) as record:
        np.testing.assert_allclose(record["step0/recharge"], np.linspace(1e-8, 5e-8, 5))


def test_an_adaptive_step_that_is_cut_keeps_the_applied_values(scratch):
    recharge = np.repeat(np.array([1e-8, 1e-6, 1e-8])[:, None], 5, axis=1)
    model = small_model(time=time_axis((1.0,) * 3), boundaries=(drain(range(5), 9.0, 1e-2),))
    model = dataclasses.replace(model, recharge=recharge)
    marker = 4.44e-7
    planned = []

    def constant(step):
        planned.append(step.dt)
        return {"recharge": marker}

    sim = mf6.run(
        built(model, scratch, ats=True, every_step=True, **FEW_ITERATIONS),
        forcing=constant,
    )
    means = sim.native["means"]
    solved = np.diff(np.concatenate(([0.0], means.step_ends)))
    assert len(solved) > 3  # the adaptive step cut some steps
    assert np.any(np.array(planned[: len(solved)]) > solved)  # a planned step was cut
    recharge = mf6_read.mean_of(sim, "budget_recharge")
    for k in range(len(solved)):  # the value survives the retries of the adaptive step
        np.testing.assert_allclose(recharge[k, 0, 1:], marker * SIDE**2, rtol=1e-9)
    record = forcing.read_record(sim.applied_forcing)
    np.testing.assert_allclose([row[2] for row in record], solved)  # the real dt is recorded
    again = mf6.run(
        built(model, scratch, ats=True, every_step=True, **FEW_ITERATIONS),
        forcing=forcing.replay(sim.applied_forcing),
    )
    np.testing.assert_array_equal(again.native["heads"], sim.native["heads"])


def test_replay_gives_the_same_heads_to_the_bit(scratch):
    west = FixedHead(
        "west", "west", np.zeros(1, dtype=int), np.array([0]), np.array([[8.0], [8.0]])
    )
    model = small_model(
        time=time_axis((1.0, 2.0), nstp=2), boundaries=(west,), recharge=np.full((2, 5), 1e-8)
    )

    def by_depth(step):
        depth = step.model.ground - step.head[0]
        return {"recharge": 1e-8 * depth / 4.0}

    views = []
    sim = mf6.run(built(model, scratch), on_step=views.append, forcing=by_depth)
    replay_views = []
    again = mf6.run(
        built(model, scratch),
        on_step=replay_views.append,
        forcing=forcing.replay(sim.applied_forcing),
    )
    np.testing.assert_array_equal(again.native["heads"], sim.native["heads"])
    np.testing.assert_array_equal([v.head for v in replay_views], [v.head for v in views])
    # a replay on another time axis is refused
    other = small_model(
        time=time_axis((1.0, 2.0), nstp=3), boundaries=(west,), recharge=np.full((2, 5), 1e-8)
    )
    with pytest.raises(SolverError, match="same time axis") as refusal:
        mf6.run(built(other, scratch), forcing=forcing.replay(sim.applied_forcing))
    assert refusal.value.code == "E407"


def test_a_gwt_copied_on_the_flow_and_replayed_sees_the_heads_of_the_first_run(scratch):
    """The transport is solved with the flow again: the replay gives it the same water."""
    west = FixedHead(
        "west", "west", np.zeros(1, dtype=int), np.array([0]), np.array([[8.0], [8.0], [8.0]])
    )
    model = small_model(
        time=time_axis((1.0,) * 3, nstp=2), boundaries=(west,), recharge=np.full((3, 5), 1e-8)
    )

    def by_depth(step):
        depth = step.model.ground - step.head[0]
        return {"recharge": 1e-8 * depth / 4.0}

    first = []
    flow = mf6.run(built(model, scratch), on_step=first.append, forcing=by_depth)
    assert flow.applied_forcing is not None

    with coupled_transport.followed(flow, flow.call, "gwt") as (simulation, disv):
        import flopy

        gwf_name = simulation.model_names[0]
        gwt = flopy.mf6.ModflowGwt(simulation, modelname="solute", save_flows=True)
        ims = flopy.mf6.ModflowIms(
            simulation,
            filename="solute.ims",
            pname="IMS_GWT",
            linear_acceleration="BICGSTAB",
            outer_dvclose=1e-8,
            inner_dvclose=1e-8,
        )
        simulation.register_ims_package(ims, ["solute"])
        flopy.mf6.ModflowGwtdisv(gwt, **disv)
        flopy.mf6.ModflowGwtic(gwt, strt=0.0)
        flopy.mf6.ModflowGwtadv(gwt, scheme="upstream")
        flopy.mf6.ModflowGwtmst(gwt, porosity=0.1)
        ssm = flopy.mf6.ModflowGwtssm(gwt, fileinput=[("RCHA", "solute.spca")])
        flopy.mf6.ModflowUtlspca(
            ssm, concentration={0: 0.0, 1: 0.05, 2: 0.05}, filename="solute.spca"
        )
        flopy.mf6.ModflowGwtoc(
            gwt, concentration_filerecord="solute.ucn", saverecord=[("CONCENTRATION", "ALL")]
        )
        exchange = flopy.mf6.ModflowGwfgwt(
            simulation,
            exgtype="GWF6-GWT6",
            exgmnamea=gwf_name,
            exgmnameb="solute",
            filename="solute.gwfgwt",
        )
        folder = Path(simulation.simulation_data.mfpath.get_sim_path())
        coupled_transport.write_beside(simulation, gwt, ims, exchange)

    session = run_modflow.open_forcing(flow, forcing.replay(flow.applied_forcing), folder)
    second = []
    try:
        for step in run_modflow.steps(
            flow, folder, keep=frozenset(), with_head=True, session=session
        ):
            second.append(step.head)
    finally:
        session.close()
    np.testing.assert_array_equal(np.array(second), np.array([v.head for v in first]))


@pytest.mark.parametrize("applied", [None, 4.44e-7], ids=["model_recharge", "forced"])
@pytest.mark.parametrize("transport", ["modflow6_gwt", "modflow6_prt"])
def test_a_transport_replays_the_steps_the_adaptive_step_cut(applied, transport, scratch):
    """The flow is solved again with the transport: the same cuts, the same heads to the bit."""
    import flopy

    recharge = np.repeat(np.array([1e-8, 1e-6, 1e-8])[:, None], 5, axis=1)
    model = small_model(time=time_axis((1.0,) * 3), boundaries=(drain(range(5), 9.0, 1e-2),))
    model = dataclasses.replace(model, recharge=recharge)
    flow = mf6.run(
        built(model, scratch, ats=True, every_step=True, **FEW_ITERATIONS),
        forcing=None if applied is None else lambda step: {"recharge": applied},
    )
    assert flow.native["means"].step_ends.size > 3  # some steps were cut
    options = TRANSPORTS[transport].Options(porosity=0.2)
    followed = solve(model, transport, options, flow.call, upstream=(flow,))
    first, second = (
        flopy.utils.HeadFile(next(sim.folder.glob("*.hds"))) for sim in (flow, followed)
    )
    np.testing.assert_array_equal(second.get_times(), first.get_times())
    np.testing.assert_array_equal(second.get_alldata(), first.get_alldata())
