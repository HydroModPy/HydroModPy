"""The initial states: options to states, start heads, restart fill, cycle settling, steady period.

v2: model/initial/state.py, model/initial/heads.py, model/initial_config.py, model/model.py
(steady_variant, cycle_variant) and core/time/steady_initialization.py. The head and settle
rows are the cases of REF/tests/unit/model/initial/test_heads.py, the rate conversions were
computed once with the v2 Python ('500 mm/yr' -> 1.5844043907014474e-08 m/s). The oracle rows
read the v2 snapshots of projects/initial_steady_mf6 and projects/initial_restart.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from hydromodpy.errors import ConfigError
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
    cycle_axis,
    cycles_settled,
    initial_of,
    restart_heads,
    start_heads,
    steady_period,
)
from hydromodpy.time import axis, lengths

ORACLE = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle/cases/projects"
)
MM = 1e-3 / 86400.0
TOP = np.array([10.0, 12.0, 14.0])
BOTM = np.tile(np.array([0.0, 1.0, 2.0]), (2, 1))
SHAPE = (2, 3)
MONTHS = axis("2003-01-01", "2003-03-31", 1, "month")  # 31, 28, 31 days

ARRAY_CASES = (
    ("top", HeadRule("top"), np.tile(TOP, (2, 1))),
    ("top_offset", HeadRule("top_offset", 0.5), np.tile(TOP - 0.5, (2, 1))),
    ("bottom", HeadRule("bottom"), np.tile(BOTM[-1], (2, 1))),
    ("custom", HeadRule("custom", 7.25), np.full(SHAPE, 7.25)),
    ("steady start", SteadyStart(), np.tile(TOP, (2, 1))),
    (
        "prescribed steady start",
        SteadyStart(SteadyStateStrategy("prescribed", None, "first_period", 1e-8)),
        np.tile(TOP, (2, 1)),
    ),
    ("cyclic start", CyclicStart(), np.tile(TOP, (2, 1))),
    (
        "cyclic start from steady",
        CyclicStart(CyclicSpinupStrategy(3, 0.01, "steady_state")),
        np.tile(TOP, (2, 1)),
    ),
)


@pytest.mark.parametrize(("case", "rule", "expected"), ARRAY_CASES, ids=[c[0] for c in ARRAY_CASES])
def test_a_start_rule_gives_its_array_on_the_column(case, rule, expected):
    del case
    head = start_heads(rule, TOP, BOTM)
    assert head.dtype == float
    assert head.shape == SHAPE
    np.testing.assert_array_equal(head, expected)


def test_a_surface_that_does_not_broadcast_is_refused():
    with pytest.raises(
        ValueError, match=r"flow\.ic resolved shape \(2,\) cannot broadcast to \(2, 3\)"
    ):
        start_heads(HeadRule("top"), np.ones(2), np.zeros(SHAPE))


@pytest.mark.parametrize(("shape",), [((1, 3),), ((2, 4),)])
def test_a_restart_on_another_mesh_is_refused(shape):
    with pytest.raises(ValueError, match=r"restart_from: prior head shape \(2, 3\) does not match"):
        restart_heads(np.zeros(SHAPE), top=np.zeros(3), shape=shape)


def test_restart_heads_fill_the_nan_cells_with_the_top():
    head = np.array([[1.0, np.nan, 3.0], [np.nan, 5.0, np.nan]])
    start = restart_heads(head, top=TOP, shape=SHAPE)
    np.testing.assert_array_equal(start, np.array([[1.0, 12.0, 3.0], [10.0, 5.0, 14.0]]))
    # the input array is untouched
    np.testing.assert_array_equal(head, np.array([[1.0, np.nan, 3.0], [np.nan, 5.0, np.nan]]))


SETTLE_CASES = (
    ("first cycle", None, np.zeros(3), 0.01, False),
    ("still", np.zeros(3), np.full(3, 0.005), 0.01, True),
    ("at the tolerance", np.zeros(3), np.full(3, 0.01), 0.01, True),
    ("one cell drifts", np.zeros(3), np.array([0.0, 0.0, 0.5]), 0.01, False),
    ("a cell dries", np.zeros(3), np.array([0.0, np.nan, 0.0]), 0.01, False),
    ("a cell wets", np.array([1.0, np.nan, 3.0]), np.array([1.0, 2.0, 3.0]), 10.0, False),
    ("both inactive", np.array([0.0, np.nan]), np.array([0.0, np.nan]), 0.01, True),
    ("nothing active", np.array([np.nan]), np.array([np.nan]), 0.01, False),
)


@pytest.mark.parametrize(
    ("case", "previous", "current", "tol", "expected"),
    SETTLE_CASES,
    ids=[c[0] for c in SETTLE_CASES],
)
def test_two_cycles_settle_on_their_largest_change(case, previous, current, tol, expected):
    del case
    assert cycles_settled(previous, current, tol_head_m=tol) is expected


def test_two_cycles_on_different_meshes_are_refused():
    with pytest.raises(ValueError, match="same mesh"):
        cycles_settled(np.zeros(3), np.zeros(4), tol_head_m=0.01)


STAGE_CASES = (
    ("no lake", None, None, True),
    ("still", {"lake": 10.0}, {"lake": 10.005}, True),
    ("at the tolerance", {"lake": 10.0}, {"lake": 10.01}, True),
    ("a lake drifts", {"lake": 10.0, "pond": 3.0}, {"lake": 10.0, "pond": 3.2}, False),
)


@pytest.mark.parametrize(
    ("case", "previous", "current", "expected"), STAGE_CASES, ids=[c[0] for c in STAGE_CASES]
)
def test_two_cycles_settle_on_their_lake_stages(case, previous, current, expected):
    del case
    settled = cycles_settled(
        np.zeros(3), np.zeros(3), tol_head_m=0.01, previous_stages=previous, current_stages=current
    )
    assert settled is expected


def test_two_cycles_with_different_lakes_are_refused():
    with pytest.raises(ValueError, match="same lakes"):
        cycles_settled(
            np.zeros(3),
            np.zeros(3),
            tol_head_m=0.01,
            previous_stages={"lake": 1.0},
            current_stages={"pond": 1.0},
        )


STATE_CASES = (
    ({}, HeadRule("top")),
    ({"h": {"kind": "top"}}, HeadRule("top")),
    ({"h": {"kind": "bottom"}}, HeadRule("bottom")),
    ({"h": {"kind": "custom", "value": "10.0 m"}}, HeadRule("custom", 10.0)),
    ({"h": {"kind": "custom", "value": 1.25, "units": "m"}}, HeadRule("custom", 1.25)),
    ({"h": {"kind": "top_offset", "value": 0.5}}, HeadRule("top_offset", 0.5)),
    (
        {"h": {"kind": "steady_state"}},
        SteadyStart(SteadyStateStrategy("mean_recharge", "time_mean", "first_period")),
    ),
    (
        {"h": {"kind": "steady_state", "source": "recharge"}},
        SteadyStart(SteadyStateStrategy("recharge", "time_mean", "first_period")),
    ),
    (
        {"h": {"kind": "steady_state", "source": "prescribed", "rate": "500 mm/yr"}},
        SteadyStart(
            SteadyStateStrategy("prescribed", None, "first_period", 1.5844043907014474e-08)
        ),
    ),
    (
        {"h": {"kind": "spinup_cyclic"}},
        CyclicStart(CyclicSpinupStrategy(4, 0.01, "top")),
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


@pytest.mark.parametrize(("ic", "expected"), STATE_CASES, ids=[str(c[0]) for c in STATE_CASES])
def test_initial_of_reads_the_section(ic, expected):
    state = initial_of({k: InitialOptions.model_validate(v) for k, v in ic.items()})
    assert state == expected
    assert type(state) is type(expected)


def test_initial_of_returns_the_restart_beside_a_head_rule():
    prior = PriorState(np.full((1, 3), 4.0), {}, "runs/prior/fields.zarr", "sim-1")
    state = initial_of({"h": InitialOptions()}, prior)
    assert state is prior


def test_initial_of_refuses_the_restart_beside_a_computed_start():
    prior = PriorState(np.full((1, 3), 4.0), {}, "store")
    with pytest.raises(
        ConfigError, match="flow.restart_from is set and flow.ic.kind = 'steady_state'"
    ) as caught:
        initial_of({"h": InitialOptions(kind="steady_state")}, prior)
    assert caught.value.code == "E101"
    with pytest.raises(ConfigError, match="flow.ic.kind = 'spinup_cyclic'"):
        initial_of({"h": InitialOptions(kind="spinup_cyclic")}, prior)


def test_steady_period_is_one_period_of_the_whole_duration():
    rates = np.tile(np.array([[1.0], [4.0], [2.0]]) * MM, (1, 5))
    time, row = steady_period(MONTHS, rates, SteadyStart())
    assert lengths(time).tolist() == [31 * 86400.0 + 28 * 86400.0 + 31 * 86400.0]
    assert time.steady.tolist() == [True]
    assert row.shape == (1, 5)
    # the duration-weighted mean of the three period rates, 205/90 mm/day
    np.testing.assert_allclose(row[0], np.average(rates, axis=0, weights=lengths(MONTHS)), rtol=0)
    assert row[0, 0] == pytest.approx(205.0 / 90.0 * MM, rel=1e-15)


def test_steady_period_with_a_prescribed_rate():
    rates = np.tile(np.array([[1.0], [4.0], [2.0]]) * MM, (1, 5))
    start = SteadyStart(SteadyStateStrategy("prescribed", None, "first_period", 1.6e-8))
    time, row = steady_period(MONTHS, rates, start)
    np.testing.assert_array_equal(row, np.full((1, 5), 1.6e-8))
    assert lengths(time)[0] == pytest.approx(7_776_000.0)


def test_cycle_axis_repeats_the_run_periods():
    assert cycle_axis(MONTHS) is MONTHS


def test_the_states_hold_read_only_heads():
    prior = PriorState(np.full((1, 3), 4.0), {"lake": 10.0}, "store", "sim")
    solved = SolvedState(np.full((2, 3), 4.0), "backend", {"lake": 10.0})
    assert not prior.head.flags.writeable
    assert not solved.head.flags.writeable
    assert prior.lake_stages == {"lake": 10.0}
    with pytest.raises(ValueError, match=r"shaped \(nlay, ncpl\); got 1 dimension"):
        PriorState(np.zeros(3), {}, "store")


def test_restart_and_spinup_options():
    r = RestartOptions.model_validate({"sim_id": "s", "path": "runs/p/fields.zarr"})
    assert (r.sim_id, r.path) == ("s", "runs/p/fields.zarr")
    assert RestartOptions.model_validate("prior").sim_id == "prior"
    assert RestartOptions.model_validate("runs/prior/fields.zarr").path == "runs/prior/fields.zarr"
    s = SpinupOptions.model_validate({"max_cycles": 4, "tol_head": 0.05, "tol_stage": 0.05})
    assert (s.max_cycles, s.tol_head, s.tol_stage) == (4, 0.05, 0.05)


def test_the_traits():
    assert TRAITS["head_rule"][1]({}) is True
    assert TRAITS["head_rule"][1]({"h": InitialOptions(kind="custom", value=1.0)}) is True
    assert TRAITS["head_rule"][1]({"h": InitialOptions(kind="steady_state")}) is False
    assert TRAITS["steady_start"][1]({"h": InitialOptions(kind="steady_state")}) is True
    assert TRAITS["steady_start"][1]({"h": InitialOptions()}) is False
    assert TRAITS["cyclic_start"][1]({"h": InitialOptions(kind="spinup_cyclic")}) is True
    assert TRAITS["prior_state"][1](RestartOptions(sim_id="s")) is True
    assert TRAITS["prior_state"][1](None) is False
    assert TRAITS["head_rule"][0] == "flow.ic"
    assert TRAITS["prior_state"][0] == "flow.restart_from"


def test_the_contamination_rule():
    rule = RULES["refuse_the_contaminations"][1]
    flow = SimpleNamespace(ic={}, restart_from=None)
    assert rule(flow) is None
    flow = SimpleNamespace(ic={"h": InitialOptions()}, restart_from=RestartOptions(sim_id="s"))
    assert rule(flow) is None
    flow = SimpleNamespace(
        ic={"h": InitialOptions(kind="steady_state")}, restart_from=RestartOptions(sim_id="s")
    )
    msg = rule(flow)
    assert msg.startswith("flow.restart_from is set and flow.ic.kind = 'steady_state'")
    assert "drop flow.restart_from" in msg
    assert RULES["refuse_the_contaminations"][0] == ("flow",)


def test_initials_maps_the_kinds():
    assert set(INITIALS) == {
        "top",
        "top_offset",
        "bottom",
        "custom",
        "steady_state",
        "spinup_cyclic",
    }
    assert INITIALS["steady_state"] is SteadyStart
    assert INITIALS["spinup_cyclic"] is CyclicStart
    assert INITIALS["top"] is HeadRule


# -- oracle rows -----------------------------------------------------------------------------


def _npz(path: Path) -> dict:
    if not path.exists():
        pytest.skip(f"oracle snapshot missing: {path}")
    with np.load(path) as z:
        return {k.replace("|", "/"): z[k] for k in z.files}


def _overlay_fixed_heads(strt, chd_cellid, chd_head) -> np.ndarray:
    out = np.array(strt, dtype=float, copy=True)
    for (k, c), h in zip(chd_cellid, chd_head, strict=True):
        out[int(k), int(c)] = h
    return out


def test_oracle_the_top_rule_on_a_cold_start():
    snap = _npz(ORACLE / "initial_restart/cold/inputs.npz")
    ground, botm = snap["hmp/ground/ground"], snap["mf6/gwf6/disv/botm"]
    strt = snap["mf6/gwf6/ic/strt"]
    chd = snap["mf6/gwf6/chd_0/stress_period_data/0/cellid"]
    head = snap["mf6/gwf6/chd_0/stress_period_data/0/head"]
    got = _overlay_fixed_heads(start_heads(HeadRule("top"), ground, botm), chd, head)
    # the v2 writes strt from its own ground array; 44 of 961 cells differ by one ulp
    gap = np.max(np.abs(got - strt))
    assert gap < 1e-15, gap
    assert np.count_nonzero(got != strt) <= 44


def test_oracle_the_restart_takes_the_prior_final_head():
    resumed = _npz(ORACLE / "initial_restart/resumed/inputs.npz")
    prior = _npz(ORACLE / "initial_restart/prior/fields.npz")
    ground, botm = resumed["hmp/ground/ground"], resumed["mf6/gwf6/disv/botm"]
    strt = resumed["mf6/gwf6/ic/strt"]
    chd = resumed["mf6/gwf6/chd_0/stress_period_data/0/cellid"]
    head = resumed["mf6/gwf6/chd_0/stress_period_data/0/head"]
    start = restart_heads(prior["final_state/head"], top=ground, shape=botm.shape)
    got = _overlay_fixed_heads(start, chd, head)
    np.testing.assert_array_equal(got, strt)


def test_oracle_the_steady_start_begins_at_the_top():
    snap = _npz(ORACLE / "initial_steady_mf6/steady_ic_modflow6/inputs.npz")
    ground, botm = (
        snap["hmp/ground/ground"],
        snap["mf6/steady_ic_modflow6:_ssic:ssic/gwf6/disv/botm"],
    )
    strt = snap["mf6/steady_ic_modflow6:_ssic:ssic/gwf6/ic/strt"]
    chd = snap["mf6/steady_ic_modflow6:_ssic:ssic/gwf6/chd_0/stress_period_data/0/cellid"]
    head = snap["mf6/steady_ic_modflow6:_ssic:ssic/gwf6/chd_0/stress_period_data/0/head"]
    got = _overlay_fixed_heads(start_heads(SteadyStart(), ground, botm), chd, head)
    gap = np.max(np.abs(got - strt))
    assert gap < 1e-15, gap


def test_oracle_the_steady_period_recharge_is_the_duration_weighted_mean():
    snap = _npz(ORACLE / "initial_steady_mf6/steady_ic_modflow6/inputs.npz")
    rates = np.stack([snap[f"mf6/steady_ic_modflow6/gwf6/rcha/recharge/{k}"] for k in range(3)])
    perlen = snap["mf6/steady_ic_modflow6/sim/tdis/perioddata/perlen"].astype(float)
    assert lengths(MONTHS).tolist() == perlen.tolist()
    ssic = snap["mf6/steady_ic_modflow6:_ssic:ssic/gwf6/rcha/recharge/0"]
    ssic_perlen = snap["mf6/steady_ic_modflow6:_ssic:ssic/sim/tdis/perioddata/perlen"]
    time, row = steady_period(MONTHS, rates, SteadyStart())
    assert lengths(time).tolist() == ssic_perlen.tolist() == [7_776_000.0]
    # the map's own check: the v2 mean differs from np.average by 3.3e-24 on this case
    gap = np.max(np.abs(row[0] - ssic))
    assert gap <= 1e-23, gap
    np.testing.assert_allclose(row[0], ssic, rtol=0, atol=1e-23)


def test_oracle_the_main_run_starts_from_the_steady_head():
    # the relation only: hmp/_steady_state_initial_conditions/head_m is written by lot 4
    snap = _npz(ORACLE / "initial_steady_mf6/steady_ic_modflow6/inputs.npz")
    strt = snap["mf6/steady_ic_modflow6/gwf6/ic/strt"]
    head_m = snap["hmp/_steady_state_initial_conditions/head_m"]
    gap = np.max(np.abs(strt - head_m))
    assert gap < 1e-14, gap
    assert not np.array_equal(strt, head_m)  # the solver overlays the fixed heads on top
