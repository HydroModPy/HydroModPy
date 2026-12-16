"""Ordering of workflow steps into cohorts of steps that can run side by side.

A step lists the names it depends on. Each cohort holds the steps whose
dependencies all sit in earlier cohorts (Kahn sort).
"""

from __future__ import annotations

from typing import ClassVar

import pytest

from hydromodpy.core.exceptions import WorkflowDAGCycleError
from hydromodpy.workflow.dag import WorkflowDAG
from hydromodpy.workflow.steps.sequence import prepare_steps, standard_steps


class FakeStep:
    def __init__(self, name: str, deps: tuple[str, ...] = ()) -> None:
        self.name = name
        self._deps = deps
        self.config_sections: ClassVar[tuple[str, ...]] = ()

    def depends_on(self) -> tuple[str, ...]:
        return self._deps

    def run(self, state):  # pragma: no cover - the DAG never runs a step
        return state


def test_two_independent_steps_form_one_cohort() -> None:
    dag = WorkflowDAG((FakeStep("a"), FakeStep("b"), FakeStep("c", ("a", "b"))))
    names = [tuple(sorted(s.name for s in cohort)) for cohort in dag.topological_order()]
    assert names == [("a", "b"), ("c",)]


def test_the_renders_follow_the_seal() -> None:
    # The tail of the pipeline is derive, export, seal, display: figures render the seal.
    cohorts = WorkflowDAG(standard_steps()).topological_order()
    order = [cohort[0].name for cohort in cohorts]
    assert order[-4:] == ["derive", "export", "seal", "display"]


@pytest.mark.parametrize("table", [standard_steps, prepare_steps], ids=lambda f: f.__name__)
def test_each_table_builds_its_graph_in_its_own_order(table) -> None:
    # A step that names a predecessor the table lacks would break the graph, and the
    # pipeline would fall back to one step at a time without a word.
    steps = table()
    cohorts = WorkflowDAG(steps).topological_order()
    assert [len(cohort) for cohort in cohorts] == [1] * len(steps)
    assert [cohort[0].name for cohort in cohorts] == [step.name for step in steps]


REFUSED = [
    pytest.param((FakeStep("a", ("b",)), FakeStep("b", ("a",))), id="cycle of two steps"),
    pytest.param((FakeStep("a", ("a",)),), id="step depending on itself"),
    pytest.param((FakeStep("a", ("ghost",)),), id="unknown predecessor"),
    pytest.param((FakeStep("a"), FakeStep("a")), id="two steps with one name"),
]


@pytest.mark.parametrize("steps", REFUSED)
def test_refusals(steps) -> None:
    with pytest.raises(WorkflowDAGCycleError):
        WorkflowDAG(steps).topological_order()


def test_the_prepare_table_tells_its_steps_what_they_do() -> None:
    by_name = {step.name: step for step in prepare_steps()}
    standard = {step.name: step for step in standard_steps()}

    assert by_name["load_data"]._binds_forcings is False
    assert by_name["prepare_solver"]._builds_model is False
    assert by_name["seal"]._card_page is True
    assert standard["load_data"]._binds_forcings is True
    assert standard["prepare_solver"]._builds_model is True
    assert standard["seal"]._card_page is False
