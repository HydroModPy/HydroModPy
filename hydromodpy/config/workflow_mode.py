"""The four workflows a file runs, and the one its sections imply.

A file writes its workflow as ``[workflow] mode``. A file written before 2.0.1 may
leave it out, and its sections then said it: ``[calibration]`` calibrates,
``[overview]`` without ``[simulation]`` draws the data overview, anything else
simulates. :func:`workflow_of_sections` is the one place that rule is written. The
migration reads such a file with that mode and asks for the line. ``prepare`` came
in 2.0.3, so a file always writes it.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

WorkflowMode = Literal["simulation", "calibration", "overview", "prepare"]

RUN_TABLE_MODES: tuple[WorkflowMode, ...] = ("simulation", "prepare")
"""The modes that play the step table of one run, so ``--from``, ``--until``,
``--resume`` and ``--force`` apply to them."""


def workflow_of_sections(document: Mapping[str, Any]) -> WorkflowMode:
    """Return the workflow the root sections of *document* imply."""
    if "calibration" in document:
        return "calibration"
    if "overview" in document and "simulation" not in document:
        return "overview"
    return "simulation"


__all__ = ["RUN_TABLE_MODES", "WorkflowMode", "workflow_of_sections"]
