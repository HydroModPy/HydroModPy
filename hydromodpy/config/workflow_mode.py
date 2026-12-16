"""The registry of the workflow modes, and the mode a file's sections imply.

A file writes its workflow as ``[workflow] mode``. A file written before 2.0.1 may
leave it out, and its sections then said it: ``[calibration]`` calibrates,
``[overview]`` without ``[simulation]`` prepares the data and draws the catchment
card, anything else simulates. :func:`workflow_of_sections` is the one place that
rule is written. The migration reads such a file with that mode and asks for the
line. The ``overview`` mode left in 2.0.3: a prepare run with ``[overview]`` draws
the card.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal


@dataclass(frozen=True)
class WorkflowModeSpec:
    """What a workflow mode is, as the layers below its adapter read it.

    ``plays_run_table`` says the mode plays the step table of one run, so
    ``--from``, ``--until``, ``--resume`` and ``--force`` apply to it. ``solves``
    says its runs build a ``Model`` and solve it. ``doc`` is the line of the
    reference.
    """

    plays_run_table: bool
    solves: bool
    doc: str


WORKFLOW_MODES: Final[dict[str, WorkflowModeSpec]] = {
    "simulation": WorkflowModeSpec(
        plays_run_table=True,
        solves=True,
        doc="Runs one forward simulation and writes its run directory.",
    ),
    "calibration": WorkflowModeSpec(
        plays_run_table=False,
        solves=True,
        doc=(
            "Repeatedly proposes parameters, runs candidate simulations, "
            "and records the calibration history."
        ),
    ),
    "prepare": WorkflowModeSpec(
        plays_run_table=True,
        solves=False,
        doc=(
            "Delineates the catchment, loads the data and seals the run "
            "without a solve. A DEM alone needs no [simulation] block, a "
            "forcing takes its window from [simulation.time], else from "
            "[overview]. With [overview], the run draws the catchment card."
        ),
    ),
}
"""Every workflow mode, by name. Its step table is in ``STEP_TABLES`` of
``workflow/steps/sequence.py`` and its adapter in ``DISPATCH`` of
``project/dispatch/workflow.py``, under the same keys."""

WORKFLOW_MODE_NAMES: Final[tuple[str, ...]] = tuple(WORKFLOW_MODES)

WorkflowMode = Literal[*WORKFLOW_MODE_NAMES]

RUN_TABLE_MODES: Final[tuple[str, ...]] = tuple(
    name for name, spec in WORKFLOW_MODES.items() if spec.plays_run_table
)
"""The modes that play the step table of one run."""


def mode_solves(mode: str | None) -> bool:
    """Say whether a run of *mode* builds a ``Model`` and solves it.

    A configuration that names no mode, the partial one of a trial, simulates.
    """
    return WORKFLOW_MODES[mode or "simulation"].solves


def workflow_of_sections(document: Mapping[str, Any]) -> WorkflowMode:
    """Return the workflow the root sections of *document* imply."""
    if "calibration" in document:
        return "calibration"
    if "overview" in document and "simulation" not in document:
        return "prepare"
    return "simulation"


__all__ = [
    "RUN_TABLE_MODES",
    "WORKFLOW_MODES",
    "WORKFLOW_MODE_NAMES",
    "WorkflowMode",
    "WorkflowModeSpec",
    "mode_solves",
    "workflow_of_sections",
]
