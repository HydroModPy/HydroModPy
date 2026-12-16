"""The registry of the workflow modes, its step tables and its adapters."""

from __future__ import annotations

from typing import get_args

import pytest

from hydromodpy.config.workflow_mode import WORKFLOW_MODES, WorkflowMode, mode_solves
from hydromodpy.project.dispatch.workflow import DISPATCH
from hydromodpy.workflow.steps.sequence import STEP_TABLES, steps_of


def test_every_mode_has_its_table_and_its_adapter() -> None:
    assert list(STEP_TABLES) == list(WORKFLOW_MODES)
    assert list(DISPATCH) == list(WORKFLOW_MODES)
    assert get_args(WorkflowMode) == tuple(WORKFLOW_MODES)


@pytest.mark.parametrize("mode", list(WORKFLOW_MODES))
def test_the_table_of_a_mode_builds_a_model_when_the_mode_solves(mode: str) -> None:
    by_name = {step.name: step for step in steps_of(mode)}

    assert by_name["prepare_solver"].builds_model is mode_solves(mode)
    assert by_name["load_data"].binds_forcings is mode_solves(mode)


def test_a_configuration_that_names_no_mode_simulates() -> None:
    assert mode_solves(None) is True
    assert [step.name for step in steps_of(None)] == [step.name for step in steps_of("simulation")]
