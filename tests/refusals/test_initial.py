"""Initial-state refusals: one row per refusal with error class and code."""

from __future__ import annotations

import numpy as np
import pytest
from pydantic import ValidationError

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.grid import Grid
from hydromodpy.model.column import Column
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
    steady_forcing,
)
from hydromodpy.model.model import Model


def _timeless_model() -> Model:
    """A minimal frozen Model with no time axis."""
    verts = np.array([[0.0, 0.0], [10.0, 0.0], [10.0, 10.0], [0.0, 10.0]])
    cells = np.array([[0, 1, 2, 3]])
    grid = Grid(verts, cells, verts[cells].mean(axis=1), engine="voronoi")
    ground = np.full(1, 10.0)
    column = Column(ground, ground, np.zeros((1, 1)), np.ones((1, 1), dtype=int))
    return Model(
        grid=grid,
        column=column,
        ground=ground,
        K=np.ones((1, 1)),
        K33=None,
        Sy=np.full((1, 1), 0.1),
        Ss=np.full((1, 1), 1e-5),
    )


OPTIONS = [
    pytest.param(lambda: InitialOptions(kind="custom"), id="custom_without_value"),
    pytest.param(lambda: InitialOptions(kind="top_offset"), id="top_offset_without_value"),
    pytest.param(lambda: InitialOptions(kind="top", value=1.0), id="top_with_value"),
    pytest.param(lambda: InitialOptions(kind="bottom", value="1 m"), id="bottom_with_value"),
    pytest.param(lambda: InitialOptions(kind="steady_state", value="1 m"), id="steady_with_value"),
    pytest.param(lambda: InitialOptions(kind="spinup_cyclic", value=1.0), id="cyclic_with_value"),
    pytest.param(lambda: InitialOptions(kind="top", rate=1e-8), id="top_with_rate"),
    pytest.param(
        lambda: InitialOptions(kind="spinup_cyclic", source="recharge"), id="cyclic_with_source"
    ),
    pytest.param(
        lambda: InitialOptions(kind="steady_state", source="prescribed"), id="prescribed_no_rate"
    ),
    pytest.param(
        lambda: InitialOptions(kind="steady_state", source="recharge", rate=1e-8),
        id="rate_without_prescribed",
    ),
    pytest.param(
        lambda: InitialOptions(
            kind="steady_state",
            source="prescribed",
            rate="500 mm/yr",
            recharge_statistic="time_mean",
        ),
        id="statistic_with_prescribed",
    ),
    pytest.param(lambda: InitialOptions(kind="spinup_cyclic", max_cycles=0), id="zero_cycles"),
    pytest.param(lambda: InitialOptions(kind="spinup_cyclic", tol_head=0.0), id="zero_tol_head"),
    pytest.param(lambda: RestartOptions(), id="restart_empty_fields"),
    pytest.param(lambda: RestartOptions.model_validate(""), id="restart_empty_string"),
    pytest.param(lambda: SpinupOptions(tol_stage=0.0), id="spinup_zero_tol_stage"),
]


@pytest.mark.parametrize("build", OPTIONS)
def test_options_refusal(build):
    with pytest.raises(ValidationError):
        build()


DIRECT = [
    pytest.param(lambda: HeadRule("weird"), ValueError, None, id="unknown_head_rule_kind"),
    pytest.param(lambda: HeadRule("custom"), ValueError, None, id="rule_without_value"),
    pytest.param(lambda: HeadRule("top", 1.0), ValueError, None, id="rule_with_value"),
    pytest.param(
        lambda: PriorState(np.zeros(3), {}, "store.zarr"), ValueError, None, id="prior_1d"
    ),
    pytest.param(
        lambda: restart_heads(np.zeros((2, 3)), top=np.zeros(3), shape=(1, 3)),
        ConfigError,
        "E101",
        id="restart_shape_mismatch",
    ),
    pytest.param(
        lambda: cycles_settled(np.zeros(3), np.zeros(4), tol_head_m=0.01),
        ValueError,
        None,
        id="cycles_mesh_mismatch",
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
        id="cycles_lake_mismatch",
    ),
    pytest.param(
        lambda: start_heads(HeadRule("top"), np.ones(2), np.zeros((2, 3))),
        ValueError,
        None,
        id="surface_broadcast_error",
    ),
    pytest.param(
        lambda: initial_of({"a": InitialOptions(), "b": InitialOptions(kind="bottom")}),
        ConfigError,
        "E101",
        id="multiple_ic_entries",
    ),
    pytest.param(
        lambda: initial_of(
            {"h": InitialOptions(kind="steady_state")},
            PriorState(np.zeros((1, 3)), {}, "store.zarr"),
        ),
        ConfigError,
        "E101",
        id="restart_with_steady_start",
    ),
    pytest.param(
        lambda: initial_of(
            {"h": InitialOptions(kind="spinup_cyclic")},
            PriorState(np.zeros((1, 3)), {}, "store.zarr"),
        ),
        ConfigError,
        "E101",
        id="restart_with_cyclic_start",
    ),
    pytest.param(
        lambda: steady_forcing(_timeless_model()),
        SolverError,
        "E405",
        id="steady_forcing_without_time_axis",
    ),
]


@pytest.mark.parametrize(("build", "error", "code"), DIRECT)
def test_direct_refusal(build, error, code):
    with pytest.raises(error) as raised:
        build()
    if code is not None:
        assert raised.value.code == code
