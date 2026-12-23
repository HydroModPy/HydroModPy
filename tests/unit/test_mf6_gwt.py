"""The GWT transport of MODFLOW 6: the packages it writes, and the laws its results obey.

The kernels (the closure, the dispersivities, the SPCA file, the refusals) are tested on
written files; the physics (balance, free stream, decay, front, drains) is tested on small
runs solved end to end, with the flow read into the same store first, as the pipeline does.
"""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path

import numpy as np
import pytest
from pydantic import ValidationError

from hydromodpy.call import Call
from hydromodpy.errors import SolverError
from hydromodpy.model.initial import HeadRule
from hydromodpy.model.recharge import Evaporation
from hydromodpy.solvers import TRANSPORTS, Sim, check, transport
from hydromodpy.solvers.modflow6 import flow as mf6
from hydromodpy.solvers.modflow6 import solute as mf6_gwt
from hydromodpy.store import MemoryStore
from hydromodpy.time import TimeAxis
from tests.unit.test_mf6_build import SIDE, built, drain, fixed_head, small_model, time_axis
from tests.unit.test_mf6_lak_sfr import sfr_model, spilling_lake_model

START = np.datetime64("2003-01-01T00:00:00", "s")
DAY = 86400.0


def run_gwt(
    model, scratch: Path, runtime: dict | None = None, **options
) -> tuple[Sim, MemoryStore]:
    """Solve the flow, then the transport beside it, and read both into one store."""
    flow = mf6.run(built(model, scratch, **(runtime or {})))
    sim = mf6_gwt.build(
        model, mf6_gwt.Options(**options), Call.local(scratch), upstream=(flow,), label="NO3"
    )
    sim = mf6_gwt.run(sim)
    store = MemoryStore(precision="exact")
    mf6.read(flow, store)
    mf6_gwt.read(sim, store)
    return sim, store


def solute_rows(store: MemoryStore):
    """The solute rows of the mass balance table."""
    frame = store.tables["mass_balance"]
    return frame[frame["quantity"] == "NO3"].reset_index(drop=True)


# --- the contract and the kernels -------------------------------------------------------------


def test_the_contract_of_the_module_holds():
    assert check(mf6_gwt) == []
    assert mf6_gwt.KIND == "transport"
    assert mf6_gwt.WRITES == ("concentration", "mass_balance")
    assert mf6_gwt.MESHES == {"regular", "triangle", "voronoi"}


@pytest.mark.parametrize(
    ("initial_concentration", "recharge_concentration", "expected"),
    [
        (0.1, [0.05, 0.05], 1.0e-9),  # the start sets the scale
        (0.0, [0.05, 0.02], 5.0e-10),  # the recharge sets it
        (0.0, [0.0], 1.0e-8),  # no solute at all: the constant itself
        (0.0, 0.0, 1.0e-8),
    ],
)
def test_the_closure_is_a_share_of_the_concentration_scale(
    initial_concentration, recharge_concentration, expected
):
    options = mf6_gwt.Options(
        initial_concentration=initial_concentration, recharge_concentration=recharge_concentration
    )
    model = small_model(time=time_axis((1.0, 1.0)))
    recharge = transport.recharge_concentration(options, model)
    assert mf6_gwt.concentration_closure(options, recharge) == pytest.approx(expected, rel=1e-12)


@pytest.mark.parametrize(
    ("disp_long", "disp_transh", "disp_transv", "diffu", "expected"),
    [
        (0.0, 0.1, 0.01, 0.0, None),  # pure advection: no DSP package
        (0.0, 0.0, 0.0, 1e-10, {"alh": 0.0, "ath1": 0.0, "atv": 0.0, "diffc": 1e-10}),
        (2.0, 0.1, 0.01, 0.0, {"alh": 2.0, "ath1": 0.2, "atv": 0.02, "diffc": 0.0}),
    ],
)
def test_the_transverse_dispersivities_are_ratios_of_the_longitudinal_one(
    disp_long, disp_transh, disp_transv, diffu, expected
):
    options = mf6_gwt.Options(
        disp_long=disp_long, disp_transh=disp_transh, disp_transv=disp_transv, diffusion=diffu
    )
    assert mf6_gwt.dispersivities(options) == expected


def test_the_recharge_concentration_is_written_in_every_period(scratch):
    """The first period takes its value too: an SPCA block per period, from period 1 on."""
    model = small_model(time=time_axis((1.0, 1.0)))
    flow = built(model, scratch)
    options = mf6_gwt.Options(recharge_concentration=[0.0, 0.05], porosity=0.2)
    sim = mf6_gwt.build(model, options, Call.local(scratch), upstream=(flow,), label="NO3")
    text = (sim.folder / f"{sim.native['files']}.spca").read_text(encoding="utf-8")
    blocks = text.split("BEGIN period")[1:]
    values = [float(re.search(r"CONSTANT\s+(\S+)", block).group(1)) for block in blocks]
    assert values == [0.0, 0.05]


@pytest.mark.parametrize(
    ("order", "rate", "flag"),
    [
        (0, 2.0e-6, "ZERO_ORDER_DECAY"),
        (1, 1.0e-6, "FIRST_ORDER_DECAY"),
        (None, 0.0, None),
    ],
)
def test_the_decay_order_is_the_one_of_the_options(scratch, order, rate, flag):
    model = small_model(time=time_axis((1.0,)))
    flow = built(model, scratch)
    unit = "kg/m3/s" if order == 0 else "1/s"
    options = mf6_gwt.Options(porosity=0.2, react_order=order, decay_rate=f"{rate} {unit}")
    sim = mf6_gwt.build(model, options, Call.local(scratch), upstream=(flow,), label="NO3")
    text = (sim.folder / f"{sim.native['sim_name']}.mst").read_text(encoding="utf-8")
    block = text.split("BEGIN options")[1].split("END options")[0]
    if flag is None:
        assert "DECAY" not in block
    else:
        assert flag in block
        assert float(re.search(r"^\s*decay\s*\n\s*CONSTANT\s+(\S+)", text, re.M).group(1)) == rate


def test_the_transport_solves_with_bicgstab_at_its_own_closure(scratch):
    """The advection matrix is not symmetric, and the closure follows the concentrations."""
    model = small_model(time=time_axis((1.0,)))
    flow = built(model, scratch)
    options = mf6_gwt.Options(initial_concentration=0.1, recharge_concentration=0.05, porosity=0.2)
    sim = mf6_gwt.build(model, options, Call.local(scratch), upstream=(flow,), label="NO3")
    text = (sim.folder / f"{sim.native['sim_name']}.ims").read_text(encoding="utf-8")
    assert re.search(r"LINEAR_ACCELERATION\s+bicgstab", text)
    # 1e-8 of the largest of 0.1 and 0.05, not a fixed absolute closure
    assert float(re.search(r"OUTER_DVCLOSE\s+(\S+)", text).group(1)) == pytest.approx(1.0e-9)
    assert float(re.search(r"INNER_DVCLOSE\s+(\S+)", text).group(1)) == pytest.approx(1.0e-9)


def test_the_water_of_a_lake_enters_the_aquifer_clean_and_the_run_warns(scratch):
    """The lake of `spilling_lake_model` feeds the aquifer, so it dilutes the solute under it."""
    with pytest.warns(UserWarning, match="concentration of the lakes"):
        _, store = run_gwt(spilling_lake_model(), scratch, initial_concentration=1.0, porosity=0.2)
    concentration = store.fields["concentration_no3"]
    leakage = np.nansum(store.fields["budget_lake"][-1])
    assert leakage > 0.0
    assert np.nanmin(concentration[-1]) < 0.999
    assert (solute_rows(store)["percent_error"].abs() < 1e-3).all()


def test_a_flow_with_a_mover_carries_its_solute_out(scratch):
    """MODFLOW 6 refuses a transport beside a mover without MVT: the run must end well."""
    model = sfr_model(factor=0.5)
    flow = mf6.run(built(model, scratch))
    options = mf6_gwt.Options(initial_concentration=1.0, porosity=0.2)
    sim = mf6_gwt.run(
        mf6_gwt.build(model, options, Call.local(scratch), upstream=(flow,), label="NO3")
    )
    rows = mf6_gwt.mass_budget_rows(sim.folder / f"{sim.native['sim_name']}.lst")
    np.testing.assert_allclose(rows[:, 0], rows[:, 1], rtol=1e-6)


# --- the physics of small runs ----------------------------------------------------------------


def test_the_solute_balance_closes(scratch):
    model = small_model(
        nrow=1,
        ncol=6,
        time=time_axis((10.0, 10.0), nstp=2),
        recharge=1e-8,
        boundaries=(fixed_head([0], np.full((2, 1), 9.0)), drain([5], 6.0, 1e-3)),
    )
    _, store = run_gwt(
        model,
        scratch,
        initial_concentration=0.0,
        recharge_concentration=0.05,
        porosity=0.2,
        disp_long=0.5,
    )
    solute = solute_rows(store)
    assert len(solute) == 2
    assert solute["total_in"].sum() > 0.0
    np.testing.assert_allclose(solute["total_in"], solute["total_out"], rtol=1e-3)
    assert (solute["percent_error"].abs() <= 0.1).all()  # a balance closes at 0.1 %


@pytest.mark.parametrize(("nstp", "rate"), [(20, 1.0e-9), (40, 1.0e-9), (4, 2.0e-9), (4, 1.0e-8)])
def test_a_zero_order_decay_closes_when_cells_run_out_of_solute(scratch, nstp, rate):
    """Clean water enters by the held head, so its cell has nothing left to decay."""
    model = small_model(
        time=time_axis((10.0, 30.0), nstp=nstp),
        recharge=1e-7,
        initial=HeadRule("custom", 12.0),
        boundaries=(fixed_head([4], np.full((2, 1), 12.0)),),
    )
    _, store = run_gwt(
        model,
        scratch,
        recharge_concentration=0.05,
        porosity=0.25,
        react_order=0,
        decay_rate=f"{rate} kg/m3/s",
    )
    field = store.fields["concentration_no3"]
    assert np.nanmin(field) > -1.0e-4 * 0.05
    assert (solute_rows(store)["percent_error"].abs() < 1.0).all()


def test_the_evaporated_water_leaves_its_solute_in_the_aquifer(scratch):
    """A closed box that only evaporates keeps its solute, so the concentration rises."""
    model = small_model(nrow=3, time=time_axis((10.0,), nstp=10), recharge=0.0)
    surface = np.full(15, 10.0)
    model = dataclasses.replace(
        model, evaporation=Evaporation(np.full((1, 15), 2.0e-7), surface, 100.0)
    )
    _, store = run_gwt(model, scratch, initial_concentration=1.0, porosity=0.25)
    solute = solute_rows(store)
    np.testing.assert_allclose(solute["total_in"], solute["storage_in"], atol=1e-15)
    np.testing.assert_allclose(solute["total_out"], solute["storage_out"], atol=1e-15)
    assert np.nanmin(store.fields["concentration_no3"][-1]) > 1.001


@pytest.mark.parametrize("transport", ["modflow6_gwt", "mt3dms"])
def test_a_decay_rate_without_an_order_is_refused(transport):
    with pytest.raises(ValidationError, match="react_order"):
        TRANSPORTS[transport].Options(decay_rate="1e-8 1/s")


def test_a_uniform_concentration_equal_to_the_recharge_stays_uniform(scratch):
    """Free stream: recharge and start at the same concentration, only outflows, no decay."""
    model = small_model(
        nrow=1,
        ncol=6,
        time=time_axis((10.0, 10.0), nstp=2),
        recharge=1e-8,
        boundaries=(drain([5], 6.0, 1e-3),),
    )
    _, store = run_gwt(
        model,
        scratch,
        initial_concentration=0.05,
        recharge_concentration=0.05,
        porosity=0.2,
        disp_long=1.0,
        diffusion=1e-10,
    )
    concentration = store.fields["concentration_no3"]
    assert concentration.shape == (2, 1, 6)
    np.testing.assert_allclose(concentration, 0.05, rtol=1e-4)


@pytest.mark.parametrize("nlay", [1, 2])
def test_decay_alone_in_a_closed_box_follows_the_implicit_step(nlay, scratch):
    """No flow, no recharge: C(t) = C0 / (1 + lambda dt) per step, within lambda dt of exp."""
    ends = START + (np.arange(1, 5) * DAY).astype("timedelta64[s]")
    axis = TimeAxis(
        start=START,
        ends=ends,
        steady=np.zeros(4, dtype=bool),
        nstp=np.ones(4, dtype=np.int64),
        tsmult=np.ones(4),
    )
    half_life = 2.0 * DAY
    lam = np.log(2.0) / half_life
    model = small_model(nrow=1, ncol=3, nlay=nlay, time=axis, recharge=0.0)
    _, store = run_gwt(
        model,
        scratch,
        initial_concentration=0.1,
        recharge_concentration=0.0,
        porosity=0.25,
        react_order=1,
        decay_rate=f"{lam} 1/s",
    )
    concentration = store.fields["concentration_no3"]
    implicit = 0.1 / (1.0 + lam * DAY) ** np.arange(1, 5)
    exact = 0.1 * np.exp(-lam * 4 * DAY)
    for step in range(4):  # backward Euler, in every layer
        np.testing.assert_allclose(concentration[step], implicit[step], rtol=1e-6)
    assert abs(concentration[-1, 0, 0] - exact) <= 0.1 * lam * DAY  # first order in dt


def test_a_front_in_a_1d_column_moves_at_q_over_n(scratch):
    """The recharge of the west cell only carries the solute; its centroid follows q/n."""
    nper = 2
    recharge = np.zeros((nper, 10))
    recharge[:, 0] = 1e-7
    model = small_model(
        nrow=1,
        ncol=10,
        time=time_axis((30.0, 30.0)),
        recharge=recharge,
        boundaries=(fixed_head([9], np.full((nper, 1), 8.0), name="east", where="east"),),
    )
    sim, store = run_gwt(
        model, scratch, initial_concentration=0.0, recharge_concentration=0.05, porosity=0.2
    )
    concentration = store.fields["concentration_no3"]
    x = SIDE * (np.arange(10) + 0.5)
    centroid = float((concentration[-1, 0] * x).sum() / concentration[-1, 0].sum())
    # the water that crossed the first inner face, divided by the pore area of a cell
    means = sim.native["flow"].native["means"]
    slot = int(np.flatnonzero((means.connections == (0, 1)).all(axis=1))[0])
    volume = float((store.fields["connection_flow"][:, slot] * means.seconds).sum())
    displacement = volume / (SIDE**2 * 0.2)
    assert centroid == pytest.approx(x[0] + displacement, abs=0.5 * SIDE)


def test_the_mass_that_leaves_by_the_drains_is_the_one_of_the_budget(scratch):
    """With one output per step, the drain flux times the concentration is the budget's DRN."""
    model = small_model(
        nrow=1,
        ncol=6,
        time=time_axis((10.0, 10.0), nstp=4),
        recharge=1e-8,
        boundaries=(fixed_head([0], np.full((2, 1), 9.0)), drain([5], 6.0, 1e-3)),
    )
    sim, store = run_gwt(
        model,
        scratch,
        runtime={"every_step": True},
        initial_concentration=0.0,
        recharge_concentration=0.05,
        porosity=0.2,
        disp_long=0.5,
    )
    seconds = sim.native["flow"].native["means"].seconds
    concentration = store.fields["concentration_no3"]
    drained = store.fields["budget_drain"]
    from_fields = float(((-drained[:, 0, 5]) * concentration[:, 0, 5] * seconds).sum())
    solute = solute_rows(store)
    from_budget = float(((solute["total_out"] - solute["storage_out"]) * seconds).sum())
    assert from_fields == pytest.approx(from_budget, rel=1e-3)


def test_an_inactive_cell_is_nan_in_the_store(scratch):
    idomain = np.ones((1, 5), dtype=np.int32)
    idomain[0, 2] = 0
    model = small_model(
        ncol=5,
        idomain=idomain,
        time=time_axis((5.0,)),
        recharge=1e-8,
        boundaries=(fixed_head([0], np.full((1, 1), 9.0)),),
    )
    _, store = run_gwt(
        model, scratch, initial_concentration=0.0, recharge_concentration=0.05, porosity=0.2
    )
    concentration = store.fields["concentration_no3"]
    assert np.isnan(concentration[:, 0, 2]).all()
    assert np.isfinite(concentration[:, 0, [0, 1, 3, 4]]).all()


def test_keep_limits_what_is_stored(scratch):
    model = small_model(
        ncol=5,
        time=time_axis((5.0,)),
        recharge=1e-8,
        boundaries=(fixed_head([0], np.full((1, 1), 9.0)),),
    )
    flow = mf6.run(built(model, scratch))
    options = mf6_gwt.Options(initial_concentration=0.0, recharge_concentration=0.05, porosity=0.2)
    sim = mf6_gwt.build(model, options, Call.local(scratch), upstream=(flow,), label="NO3")
    sim = mf6_gwt.run(sim)
    store = MemoryStore(precision="exact")
    mf6.read(flow, store)
    mf6_gwt.read(sim, store, keep=frozenset({"mass_balance"}))
    assert "concentration_no3" not in store.fields
    assert len(solute_rows(store)) == 1
