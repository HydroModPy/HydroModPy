"""Initial states, spin-up convergence, steady_forcing volume conservation, and Hypothesis tests."""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from hydromodpy.errors import ConfigError
from hydromodpy.grid import Grid
from hydromodpy.model.boundaries import Drain, FixedHead
from hydromodpy.model.column import Column
from hydromodpy.model.initial import (
    INITIALS,
    RULES,
    TRAITS,
    CyclicSpinupStrategy,
    CyclicStart,
    HeadRule,
    InitialOptions,
    PriorState,
    RestartOptions,
    SolvedState,
    SpinupOptions,
    SteadyStart,
    SteadyStateStrategy,
    cycles_settled,
    initial_of,
    restart_heads,
    start_heads,
    steady_forcing,
)
from hydromodpy.model.lakes import Lake
from hydromodpy.model.model import Model, frozen
from hydromodpy.model.recharge import Evaporation, Native
from hydromodpy.model.streams import ReachNetwork
from hydromodpy.model.wells import Well
from hydromodpy.time import TimeAxis, axis, lengths

MM = 1e-3 / 86400.0
TOP = np.array([10.0, 12.0, 14.0])
BOTM = np.tile(np.array([0.0, 1.0, 2.0]), (2, 1))
SHAPE = (2, 3)
MONTHS = axis("2003-01-01", "2003-03-31", 1, "month")  # 31, 28, 31 days


def _synthetic_model(
    time: TimeAxis,
    *,
    recharge: np.ndarray,
    recharge_deficit: np.ndarray,
    evt_rate: np.ndarray,
    etp: np.ndarray,
    well_rate: np.ndarray,
    sea_head: np.ndarray,
    drain_cond: np.ndarray,
    drain_periods: np.ndarray | None,
    lake_inflow: np.ndarray,
    river_inflow: np.ndarray,
    initial=None,
) -> Model:
    """Build a minimal 3-cell frozen Model with every time-varying forcing populated."""
    verts = np.array(
        [(0, 10), (10, 10), (20, 10), (30, 10), (0, 0), (10, 0), (20, 0), (30, 0)], dtype=float
    )
    cells = np.array([[0, 1, 5, 4], [1, 2, 6, 5], [2, 3, 7, 6]], dtype=np.int64)
    grid = Grid(verts, cells, verts[cells].mean(axis=1), engine="regular", shape=(1, 3))
    col = Column(TOP, TOP, BOTM, np.ones(SHAPE, dtype=np.int32))
    ocean = FixedHead("ocean", "top", np.array([0]), np.array([0]), sea_head)
    drain = Drain(
        np.array([0, 0]),
        np.array([1, 2]),
        np.array([12.0, 14.0]),
        drain_cond,
        periods=drain_periods,
    )
    well = Well("p1", 0, 1, well_rate)
    lake = Lake(
        id="L1",
        cells=np.array([0]),
        conn_layer=np.array([0]),
        conn_cell=np.array([0]),
        conn_kind=np.array(["VERTICAL"]),
        conn_bedleak=np.array([1e-6]),
        conn_belev=np.array([5.0]),
        conn_telev=np.array([10.0]),
        conn_len=np.array([0.0]),
        conn_width=np.array([0.0]),
        table_stage=np.array([5.0, 10.0]),
        table_volume=np.array([0.0, 500.0]),
        table_sarea=np.array([100.0, 100.0]),
        start_stage=8.0,
        surfdep=0.1,
        outlets=(),
        forcings={"inflow": lake_inflow},
        steady_hold=False,
    )
    river = ReachNetwork(
        name="R1",
        cell=np.array([2]),
        layer=np.array([0]),
        rlen=np.array([10.0]),
        rwid=np.array([2.0]),
        rgrd=np.array([1e-3]),
        rtp=np.array([13.0]),
        rbth=np.array([0.5]),
        rhk=np.array([1e-5]),
        man=np.array([0.035]),
        ustrf=np.array([1.0]),
        strahler=np.array([1]),
        area_km2=np.array([1.0]),
        headwater=np.array([True]),
        terminal=np.array([True]),
        terminal_lake=np.array([-1]),
        up_ptr=np.array([0, 0]),
        up_val=np.array([], dtype=np.int64),
        down_ptr=np.array([0, 0]),
        down_val=np.array([], dtype=np.int64),
        inflow=river_inflow,
        runoff=river_inflow * 0.5,
        diversion_flow=river_inflow * 0.1,
    )
    native = Native(np.array([time.start, time.ends[-1]]), np.array([1e-8]))
    return frozen(
        Model(
            grid=grid,
            column=col,
            ground=TOP,
            K=np.full(SHAPE, 1e-4),
            K33=None,
            Sy=np.full(SHAPE, 0.1),
            Ss=np.full(SHAPE, 1e-5),
            time=time,
            recharge=recharge,
            recharge_deficit=recharge_deficit,
            evaporation=Evaporation(evt_rate, TOP, 1.0),
            recharge_native=native,
            etp=etp,
            initial=initial if initial is not None else SteadyStart(),
            boundaries=(ocean, drain),
            wells=(well,),
            lakes=(lake,),
            rivers=(river,),
        )
    )


# -- start heads, restarts, settling -----------------------------------------------------


ARRAY_CASES = (
    ("top", HeadRule("top"), np.tile(TOP, (2, 1))),
    ("top_offset", HeadRule("top_offset", 0.5), np.tile(TOP - 0.5, (2, 1))),
    ("bottom", HeadRule("bottom"), np.tile(BOTM[-1], (2, 1))),
    ("custom", HeadRule("custom", 7.25), np.full(SHAPE, 7.25)),
    ("steady_start", SteadyStart(), np.tile(TOP, (2, 1))),
    (
        "prescribed_steady",
        SteadyStart(SteadyStateStrategy(1e-8)),
        np.tile(TOP, (2, 1)),
    ),
    ("cyclic_start", CyclicStart(), np.tile(TOP, (2, 1))),
)


@pytest.mark.parametrize(
    ("rule", "expected"), [(c[1], c[2]) for c in ARRAY_CASES], ids=[c[0] for c in ARRAY_CASES]
)
def test_start_heads_on_column(rule, expected):
    head = start_heads(rule, TOP, BOTM)
    assert head.dtype == float and head.shape == SHAPE
    np.testing.assert_array_equal(head, expected)


def test_restart_heads_fill_nan_with_top_without_mutating_input():
    head = np.array([[1.0, np.nan, 3.0], [np.nan, 5.0, np.nan]])
    start = restart_heads(head, top=TOP, shape=SHAPE)
    np.testing.assert_array_equal(start, np.array([[1.0, 12.0, 3.0], [10.0, 5.0, 14.0]]))
    assert np.isnan(head[0, 1]) and np.isnan(head[1, 0])


@pytest.mark.parametrize(
    ("previous", "current", "tol", "expected"),
    [
        (None, np.zeros(3), 0.01, False),
        (np.zeros(3), np.full(3, 0.005), 0.01, True),
        (np.zeros(3), np.full(3, 0.01), 0.01, True),
        (np.zeros(3), np.array([0.0, 0.0, 0.5]), 0.01, False),
        (np.zeros(3), np.array([0.0, np.nan, 0.0]), 0.01, False),
        (np.array([1.0, np.nan, 3.0]), np.array([1.0, 2.0, 3.0]), 10.0, False),
        (np.array([0.0, np.nan]), np.array([0.0, np.nan]), 0.01, True),
        (np.array([np.nan]), np.array([np.nan]), 0.01, False),
    ],
)
def test_cycles_settled_heads(previous, current, tol, expected):
    assert cycles_settled(previous, current, tol_head_m=tol) is expected


@pytest.mark.parametrize(
    ("previous", "current", "expected"),
    [
        (None, None, True),
        ({"lake": 10.0}, {"lake": 10.005}, True),
        ({"lake": 10.0}, {"lake": 10.01}, True),
        ({"lake": 10.0, "pond": 3.0}, {"lake": 10.0, "pond": 3.2}, False),
    ],
)
def test_cycles_settled_lake_stages(previous, current, expected):
    assert (
        cycles_settled(
            np.zeros(3),
            np.zeros(3),
            tol_head_m=0.01,
            previous_stages=previous,
            current_stages=current,
        )
        is expected
    )


# -- options resolution, steady_forcing -----------------------------------


STATE_CASES = (
    ({}, HeadRule("top")),
    ({"h": {"kind": "top"}}, HeadRule("top")),
    ({"h": {"kind": "bottom"}}, HeadRule("bottom")),
    ({"h": {"kind": "custom", "value": "10.0 m"}}, HeadRule("custom", 10.0)),
    ({"h": {"kind": "custom", "value": 1.25, "units": "m"}}, HeadRule("custom", 1.25)),
    ({"h": {"kind": "top_offset", "value": 0.5}}, HeadRule("top_offset", 0.5)),
    (
        {"h": {"kind": "steady_state"}},
        SteadyStart(SteadyStateStrategy()),
    ),
    (
        {"h": {"kind": "steady_state", "source": "prescribed", "rate": "500 mm/yr"}},
        SteadyStart(SteadyStateStrategy(0.5 / (365.25 * 86400.0))),
    ),
    (
        {
            "h": {
                "kind": "spinup_cyclic",
                "max_cycles": 3,
                "tol_head": "5 cm",
                "first_cycle_from": "steady_state",
            }
        },
        CyclicStart(CyclicSpinupStrategy(3, 0.05, "steady_state")),
    ),
)


@pytest.mark.parametrize(("ic", "expected"), STATE_CASES)
def test_initial_of_builds_state(ic, expected):
    state = initial_of({k: InitialOptions.model_validate(v) for k, v in ic.items()})
    assert type(state) is type(expected)
    if isinstance(expected, SteadyStart) and expected.strategy.rate_m_s is not None:
        assert state.strategy.rate_m_s == pytest.approx(expected.strategy.rate_m_s, rel=1e-6)
    else:
        assert state == expected


def test_initial_of_restart_precedence_and_refusal():
    prior = PriorState(np.full((1, 3), 4.0), {}, "runs/prior/fields.zarr", "sim-1")
    assert initial_of({"h": InitialOptions()}, prior) is prior
    with pytest.raises(ConfigError) as exc:
        initial_of({"h": InitialOptions(kind="steady_state")}, prior)
    assert exc.value.code == "E101"


def test_steady_forcing_averages_every_forcing_and_handles_sparse_drains():
    """steady_forcing replaces every time-varying forcing by its period-length weighted mean."""
    w = lengths(MONTHS)
    total_t = float(w.sum())
    # Sparse drain conductance: row 0 applies on period 0 (31 d), row 1 on periods 1..2 (59 d).
    drain_cond = np.array([[1.0, 2.0], [4.0, 8.0]])
    model = _synthetic_model(
        MONTHS,
        recharge=np.array([[1.0, 2.0, 3.0], [4.0, 5.0, 6.0], [2.0, 1.0, 0.0]]) * MM,
        recharge_deficit=np.array([[0.1, 0.0, 0.0], [0.2, 0.1, 0.0], [0.0, 0.3, 0.1]]) * MM,
        evt_rate=np.array([[0.5, 0.5, 0.5], [1.0, 0.0, 0.5], [0.2, 0.4, 0.6]]) * MM,
        etp=np.array([[1.0, 1.0, 1.0], [3.0, 3.0, 3.0], [2.0, 2.0, 2.0]]) * MM,
        well_rate=np.array([-0.01, -0.05, -0.02]),
        sea_head=np.array([[0.0], [1.0], [2.0]]),
        drain_cond=drain_cond,
        drain_periods=np.array([0, 1]),
        lake_inflow=np.array([0.5, 1.5, 1.0]),
        river_inflow=np.array([[0.2], [0.8], [0.5]]),
    )
    steady = steady_forcing(model)

    assert lengths(steady.time).tolist() == [total_t] and steady.time.steady.tolist() == [True]
    assert steady.initial == HeadRule("top") and steady.recharge_native is None
    assert not steady.recharge.flags.writeable

    # Hand values of the period-length weighted mean over (31, 28, 31) days = 90 days.
    np.testing.assert_allclose(
        steady.recharge[0], np.array([205.0, 233.0, 261.0]) / 90.0 * MM, rtol=1e-14
    )
    np.testing.assert_allclose(
        steady.recharge_deficit[0], np.array([8.7, 12.1, 3.1]) / 90.0 * MM, rtol=1e-14
    )
    np.testing.assert_allclose(
        steady.evaporation.rate[0], np.array([49.7, 27.9, 48.1]) / 90.0 * MM, rtol=1e-14
    )
    np.testing.assert_allclose(steady.etp[0], np.full(3, 177.0 / 90) * MM, rtol=1e-14)
    np.testing.assert_allclose(steady.wells[0].rate[0], -2.33 / 90, rtol=1e-14)
    np.testing.assert_array_equal(steady.boundaries[0].head[0], [1.0])
    assert steady.boundaries[1].periods is None and steady.boundaries[1].conductance.ndim == 1
    np.testing.assert_allclose(
        steady.boundaries[1].conductance, [267.0 / 90, 534.0 / 90], rtol=1e-14
    )
    np.testing.assert_allclose(steady.lakes[0].forcings["inflow"][0], 88.5 / 90, rtol=1e-14)
    np.testing.assert_allclose(steady.rivers[0].inflow[0], [0.49], rtol=1e-14)
    np.testing.assert_allclose(steady.rivers[0].diversion_flow, [[0.049]], rtol=1e-13)

    # Volume conservation across every flux: sum over periods of dt_p * flux_p is kept.
    np.testing.assert_allclose(
        steady.recharge[0] * total_t, (model.recharge * w[:, None]).sum(axis=0)
    )
    np.testing.assert_allclose(
        steady.recharge_deficit[0] * total_t, (model.recharge_deficit * w[:, None]).sum(axis=0)
    )
    np.testing.assert_allclose(
        steady.evaporation.rate[0] * total_t, (model.evaporation.rate * w[:, None]).sum(axis=0)
    )
    np.testing.assert_allclose(steady.etp[0] * total_t, (model.etp * w[:, None]).sum(axis=0))
    np.testing.assert_allclose(
        steady.wells[0].rate[0] * total_t, float(np.sum(model.wells[0].rate * w))
    )
    np.testing.assert_allclose(
        steady.boundaries[0].head[0] * total_t, (model.boundaries[0].head * w[:, None]).sum(axis=0)
    )
    np.testing.assert_allclose(
        steady.boundaries[1].conductance * total_t,
        (drain_cond * np.array([w[0], w[1] + w[2]])[:, None]).sum(axis=0),
    )
    np.testing.assert_allclose(
        steady.lakes[0].forcings["inflow"][0] * total_t,
        float(np.sum(model.lakes[0].forcings["inflow"] * w)),
    )
    np.testing.assert_allclose(
        steady.rivers[0].inflow[0] * total_t, (model.rivers[0].inflow * w[:, None]).sum(axis=0)
    )
    np.testing.assert_allclose(
        steady.rivers[0].runoff[0] * total_t, (model.rivers[0].runoff * w[:, None]).sum(axis=0)
    )

    # Prescribed steady start overrides recharge and clears deficit.
    prescribed = steady_forcing(
        _synthetic_model(
            MONTHS,
            recharge=model.recharge,
            recharge_deficit=model.recharge_deficit,
            evt_rate=model.evaporation.rate,
            etp=model.etp,
            well_rate=model.wells[0].rate,
            sea_head=model.boundaries[0].head,
            drain_cond=np.array([1.0, 2.0]),
            drain_periods=None,
            lake_inflow=model.lakes[0].forcings["inflow"],
            river_inflow=model.rivers[0].inflow,
            initial=SteadyStart(SteadyStateStrategy(2.5e-8)),
        )
    )
    np.testing.assert_array_equal(prescribed.recharge, np.full((1, 3), 2.5e-8))
    assert prescribed.recharge_deficit is None


def test_the_first_period_policy_keeps_the_first_heads_and_drains():
    options = InitialOptions(kind="steady_state", boundary_condition_policy="first_period")
    model = _synthetic_model(
        MONTHS,
        recharge=np.ones((3, 3)) * MM,
        recharge_deficit=np.zeros((3, 3)),
        evt_rate=np.zeros((3, 3)),
        etp=np.zeros((3, 3)),
        well_rate=np.zeros(3),
        sea_head=np.array([[0.5], [1.0], [2.0]]),
        drain_cond=np.array([[1.0, 2.0], [4.0, 8.0]]),
        drain_periods=np.array([0, 1]),
        lake_inflow=np.zeros(3),
        river_inflow=np.zeros((3, 1)),
        initial=initial_of({"h": options}),
    )
    sea, drain = steady_forcing(model).boundaries
    assert sea.head.tolist() == [[0.5]] and drain.conductance.tolist() == [1.0, 2.0]


@given(
    durations=st.lists(st.integers(min_value=1, max_value=60), min_size=2, max_size=6),
    rch_vals=st.lists(st.floats(min_value=0.0, max_value=1e-6), min_size=6, max_size=6),
    def_vals=st.lists(st.floats(min_value=0.0, max_value=1e-6), min_size=6, max_size=6),
    evt_vals=st.lists(st.floats(min_value=0.0, max_value=1e-6), min_size=6, max_size=6),
    well_vals=st.lists(st.floats(min_value=-1.0, max_value=1.0), min_size=6, max_size=6),
    lake_vals=st.lists(st.floats(min_value=0.0, max_value=5.0), min_size=6, max_size=6),
    riv_vals=st.lists(st.floats(min_value=0.0, max_value=5.0), min_size=6, max_size=6),
    sea_vals=st.lists(st.floats(min_value=-2.0, max_value=5.0), min_size=6, max_size=6),
    cond_vals=st.lists(st.floats(min_value=1e-4, max_value=10.0), min_size=6, max_size=6),
)
@settings(max_examples=40)
def test_property_steady_forcing_conserves_volume_of_every_forcing(
    durations, rch_vals, def_vals, evt_vals, well_vals, lake_vals, riv_vals, sea_vals, cond_vals
):
    """steady_forcing conserves total volume (sum dt_p * flux_p) for every forcing over the run."""
    nper = len(durations)
    t0 = np.datetime64("2020-01-01T00:00:00", "s")
    ends = t0 + np.cumsum(durations).astype("timedelta64[D]").astype("timedelta64[s]")
    time = TimeAxis(
        start=t0,
        ends=ends,
        steady=np.zeros(nper, dtype=bool),
        nstp=np.ones(nper, dtype=np.int64),
        tsmult=np.ones(nper),
    )
    w = lengths(time)
    total_t = float(w.sum())

    rch = np.tile(np.asarray(rch_vals[:nper])[:, None], (1, 3))
    deficit = np.tile(np.asarray(def_vals[:nper])[:, None], (1, 3))
    evt = np.tile(np.asarray(evt_vals[:nper])[:, None], (1, 3))
    well = np.asarray(well_vals[:nper])
    lake = np.asarray(lake_vals[:nper])
    riv = np.asarray(riv_vals[:nper])[:, None]
    sea = np.asarray(sea_vals[:nper])[:, None]
    cond = np.tile(np.asarray(cond_vals[:nper])[:, None], (1, 2))

    model = _synthetic_model(
        time,
        recharge=rch,
        recharge_deficit=deficit,
        evt_rate=evt,
        etp=evt,
        well_rate=well,
        sea_head=sea,
        drain_cond=cond,
        drain_periods=None,
        lake_inflow=lake,
        river_inflow=riv,
    )
    steady = steady_forcing(model)
    np.testing.assert_allclose(
        steady.recharge[0] * total_t, (rch * w[:, None]).sum(axis=0), rtol=1e-11, atol=1e-18
    )
    np.testing.assert_allclose(
        steady.recharge_deficit[0] * total_t,
        (deficit * w[:, None]).sum(axis=0),
        rtol=1e-11,
        atol=1e-18,
    )
    np.testing.assert_allclose(
        steady.evaporation.rate[0] * total_t, (evt * w[:, None]).sum(axis=0), rtol=1e-11, atol=1e-18
    )
    np.testing.assert_allclose(
        steady.wells[0].rate[0] * total_t, float(np.sum(well * w)), rtol=1e-11, atol=1e-18
    )
    np.testing.assert_allclose(
        steady.lakes[0].forcings["inflow"][0] * total_t,
        float(np.sum(lake * w)),
        rtol=1e-11,
        atol=1e-18,
    )
    np.testing.assert_allclose(
        steady.rivers[0].inflow[0] * total_t, (riv * w[:, None]).sum(axis=0), rtol=1e-11, atol=1e-18
    )
    np.testing.assert_allclose(
        steady.boundaries[0].head[0] * total_t,
        (sea * w[:, None]).sum(axis=0),
        rtol=1e-11,
        atol=1e-18,
    )
    np.testing.assert_allclose(
        steady.boundaries[1].conductance * total_t,
        (cond * w[:, None]).sum(axis=0),
        rtol=1e-11,
        atol=1e-18,
    )


def test_states_options_traits_rules_and_registry():
    prior = PriorState(np.full((1, 3), 4.0), {"lake": 10.0}, "store", "sim")
    solved = SolvedState(np.full((2, 3), 4.0), "backend", {"lake": 10.0})
    assert not prior.head.flags.writeable and not solved.head.flags.writeable
    assert RestartOptions.model_validate("prior").sim_id == "prior"
    assert RestartOptions.model_validate("runs/prior/fields.zarr").path == "runs/prior/fields.zarr"
    s = SpinupOptions.model_validate({"max_cycles": 4, "tol_head": 0.05, "tol_stage": 0.05})
    assert (s.max_cycles, s.tol_head, s.tol_stage) == (4, 0.05, 0.05)

    assert TRAITS["head_rule"][1]({}) is True
    assert TRAITS["steady_start"][1]({"h": InitialOptions(kind="steady_state")}) is True
    assert TRAITS["cyclic_start"][1]({"h": InitialOptions(kind="spinup_cyclic")}) is True
    assert TRAITS["prior_state"][1](RestartOptions(sim_id="s")) is True

    rule = RULES["refuse_the_contaminations"][1]
    assert rule(SimpleNamespace(ic={}, restart_from=None)) is None
    assert (
        rule(SimpleNamespace(ic={"h": InitialOptions()}, restart_from=RestartOptions(sim_id="s")))
        is None
    )
    assert (
        rule(
            SimpleNamespace(
                ic={"h": InitialOptions(kind="steady_state")},
                restart_from=RestartOptions(sim_id="s"),
            )
        )
        is not None
    )
    assert INITIALS["steady_state"] is SteadyStart and INITIALS["spinup_cyclic"] is CyclicStart
