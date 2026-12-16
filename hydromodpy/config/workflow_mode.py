"""The three workflows a file runs, and the one its sections imply.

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
from typing import Any, Literal

WorkflowMode = Literal["simulation", "calibration", "prepare"]

RUN_TABLE_MODES: tuple[WorkflowMode, ...] = ("simulation", "prepare")
"""The modes that play the step table of one run, so ``--from``, ``--until``,
``--resume`` and ``--force`` apply to them."""


def workflow_of_sections(document: Mapping[str, Any]) -> WorkflowMode:
    """Return the workflow the root sections of *document* imply."""
    if "calibration" in document:
        return "calibration"
    if "overview" in document and "simulation" not in document:
        return "prepare"
    return "simulation"


__all__ = ["RUN_TABLE_MODES", "WorkflowMode", "workflow_of_sections"]
