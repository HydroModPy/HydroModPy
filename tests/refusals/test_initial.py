"""Initial-state refusals: one input per row, its error class, its code and the start of its sentence.

The options rows are the Pydantic validators of [flow.ic.<name>], [flow.restart_from] and
[spinup] (the loader turns them into ConfigError E101, so the row gives the ValueError text and
no code). The direct rows call the state constructors and the build functions, which raise
ValueError or ConfigError themselves. Messages are the v2 wording.
"""

from __future__ import annotations

import numpy as np
import pytest
from pydantic import ValidationError

from hydromodpy.errors import ConfigError
from hydromodpy.model.initial import (
    HeadRule,
    InitialOptions,
    PriorState,
    RestartOptions,
    SpinupOptions,
    cycles_settled,
    initial_of,
    restart_heads,
    start_heads,
)

OPTIONS = [
    pytest.param(
        lambda: InitialOptions(kind="custom"),
        ValidationError,
        None,
        "flow.ic.value is required when kind='custom'",
        id="custom_without_value",
    ),
    pytest.param(
        lambda: InitialOptions(kind="top_offset"),
        ValidationError,
        None,
        "flow.ic.value is required when kind='top_offset'",
        id="top_offset_without_value",
    ),
    pytest.param(
        lambda: InitialOptions(kind="top", value=1.0),
        ValidationError,
        None,
        "flow.ic.value is only supported when kind='custom' or kind='top_offset'",
        id="top_with_value",
    ),
    pytest.param(
        lambda: InitialOptions(kind="bottom", value="1 m"),
        ValidationError,
        None,
        "flow.ic.value is only supported when kind='custom' or kind='top_offset'",
        id="bottom_with_value",
    ),
    pytest.param(
        lambda: InitialOptions(kind="steady_state", value="1 m"),
        ValidationError,
        None,
        "flow.ic.value is not supported when kind='steady_state'",
        id="steady_with_value",
    ),
    pytest.param(
        lambda: InitialOptions(kind="spinup_cyclic", value=1.0),
        ValidationError,
        None,
        "flow.ic.value is only supported when kind='custom' or kind='top_offset'",
        id="cyclic_with_value",
    ),
    pytest.param(
        lambda: InitialOptions(kind="top", rate=1e-8),
        ValidationError,
        None,
        "flow.ic.rate is only supported when kind='steady_state'",
        id="top_with_rate",
    ),
    pytest.param(
        lambda: InitialOptions(kind="spinup_cyclic", source="recharge"),
        ValidationError,
        None,
        "flow.ic.source is only supported when kind='steady_state'",
        id="cyclic_with_source",
    ),
    pytest.param(
        lambda: InitialOptions(kind="steady_state", source="prescribed"),
        ValidationError,
        None,
        "flow.ic.rate is required when flow.ic.source='prescribed'",
        id="prescribed_without_rate",
    ),
    pytest.param(
        lambda: InitialOptions(kind="steady_state", source="recharge", rate=1e-8),
        ValidationError,
        None,
        "flow.ic.rate is only read when flow.ic.source='prescribed'; got source='recharge'",
        id="rate_without_prescribed",
    ),
    pytest.param(
        lambda: InitialOptions(
            kind="steady_state",
            source="prescribed",
            rate="500 mm/yr",
            recharge_statistic="time_mean",
        ),
        ValidationError,
        None,
        "flow.ic.recharge_statistic describes the chronicle, which flow.ic.source='prescribed' does not read",
        id="statistic_with_prescribed",
    ),
    pytest.param(
        lambda: InitialOptions(kind="spinup_cyclic", max_cycles=0),
        ValidationError,
        None,
        "Input should be greater than or equal to 1",
        id="no_cycle",
    ),
    pytest.param(
        lambda: InitialOptions(kind="spinup_cyclic", tol_head=0.0),
        ValidationError,
        None,
        "Input should be greater than 0",
        id="no_tolerance",
    ),
    pytest.param(
        lambda: RestartOptions(),
        ValidationError,
        None,
        "a restart reference names a sim_id, a path, or both",
        id="restart_names_nothing",
    ),
    pytest.param(
        lambda: RestartOptions.model_validate(""),
        ValidationError,
        None,
        "flow.restart_from is empty: name a run or a field store.",
        id="restart_empty",
    ),
    pytest.param(
        lambda: SpinupOptions(tol_stage=0.0),
        ValidationError,
        None,
        "Input should be greater than 0",
        id="spinup_no_stage_tolerance",
    ),
]


@pytest.mark.parametrize(("build", "error", "code", "start"), OPTIONS)
def test_an_options_refusal(build, error, code, start):
    with pytest.raises(error) as raised:
        build()
    assert start in str(raised.value)


DIRECT = [
    pytest.param(
        lambda: HeadRule("weird"),
        ValueError,
        None,
        "A head rule kind is one of top, top_offset, bottom, custom; got 'weird'.",
        id="unknown_head_rule_kind",
    ),
    pytest.param(
        lambda: HeadRule("custom"),
        ValueError,
        None,
        "flow.ic.value is required when flow.ic.kind='custom'",
        id="rule_without_value",
    ),
    pytest.param(
        lambda: HeadRule("top", 1.0),
        ValueError,
        None,
        "flow.ic.value is only supported when kind='custom' or kind='top_offset'",
        id="rule_with_value",
    ),
    pytest.param(
        lambda: PriorState(np.zeros(3), {}, "store.zarr"),
        ValueError,
        None,
        "A prior state head is shaped (nlay, ncpl); got 1 dimension(s).",
        id="prior_head_not_2d",
    ),
    pytest.param(
        lambda: restart_heads(np.zeros((2, 3)), top=np.zeros(3), shape=(1, 3)),
        ValueError,
        None,
        "restart_from: prior head shape (2, 3) does not match this run (1, 3).",
        id="restart_on_another_mesh",
    ),
    pytest.param(
        lambda: cycles_settled(np.zeros(3), np.zeros(4), tol_head_m=0.01),
        ValueError,
        None,
        "two cycles returned 3 and 4 head value(s); they have to be the same mesh.",
        id="cycles_on_two_meshes",
    ),
    pytest.param(
        lambda: cycles_settled(
            np.zeros(3),
            np.zeros(3),
            tol_head_m=0.01,
            previous_stages={"lake": 1.0},
            current_stages={"pond": 1.0},
        ),
        ValueError,
        None,
        "two cycles returned the stages of lakes ['lake'] and ['pond']; they have to be the same lakes.",
        id="cycles_on_two_lake_sets",
    ),
    pytest.param(
        lambda: start_heads(HeadRule("top"), np.ones(2), np.zeros((2, 3))),
        ValueError,
        None,
        "flow.ic resolved shape (2,) cannot broadcast to (2, 3).",
        id="surface_does_not_broadcast",
    ),
    pytest.param(
        lambda: initial_of(
            {"a": InitialOptions(), "b": InitialOptions(kind="bottom")},
        ),
        ConfigError,
        "E101",
        "[flow.ic] holds 2 initial conditions, one is read",
        id="two_initial_conditions",
    ),
    pytest.param(
        lambda: initial_of(
            {"h": InitialOptions(kind="steady_state")},
            PriorState(np.zeros((1, 3)), {}, "store.zarr"),
        ),
        ConfigError,
        "E101",
        "flow.restart_from is set and flow.ic.kind = 'steady_state' computes its own initial heads",
        id="restart_beside_a_steady_start",
    ),
    pytest.param(
        lambda: initial_of(
            {"h": InitialOptions(kind="spinup_cyclic")},
            PriorState(np.zeros((1, 3)), {}, "store.zarr"),
        ),
        ConfigError,
        "E101",
        "flow.restart_from is set and flow.ic.kind = 'spinup_cyclic' computes its own initial heads",
        id="restart_beside_a_cyclic_start",
    ),
]


@pytest.mark.parametrize(("build", "error", "code", "start"), DIRECT)
def test_a_direct_refusal(build, error, code, start):
    with pytest.raises(error) as raised:
        build()
    if code is None:
        assert str(raised.value).startswith(start)
    else:
        assert raised.value.code == code
        assert str(raised.value).startswith(f"HMPY.{code}: " + start)
