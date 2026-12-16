"""The canonical order of the thirteen steps of a run, and the eight of a run that prepares.

``standard_steps`` names the thirteen steps of a full simulation in the order
the phase contract fixes, under the names of :data:`hydromodpy.core.pipeline_steps.STEP_NAMES`.
``prepare_steps`` keeps the head of that table, the geographic and the data, draws
the catchment card when ``[overview]`` asks for it, and seals the run, with no mesh
and no solver. ``STEP_TABLES`` gives
the table of each workflow mode and ``steps_of`` picks it.

The run phase itself belongs to the steps: :class:`PrepareSolverStep` opens
what a run writes to and :class:`SealStep` seals it. What renders the run, the
exports and the figures, follows the seal and carries its label. Nothing here
drives a solver.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Final


def standard_steps() -> tuple:
    """Return the canonical ordered tuple of simulation pipeline steps.

    Order matches the shared phase contract in
    :data:`hydromodpy.core.pipeline_steps.STEP_NAMES`: build the geographic/domain runtime,
    load data into that runtime, build/import the mesh, bind processes, then
    prepare and run the solver. The tail is extract, derive, export, seal,
    display: the export step cleans the solver files and the scratch, the seal
    certifies the run, then the data exports and the views
    (``step_after_seal``) and the figures render the sealed run with its label
    of the day. A render that fails after the seal leaves the run sealed.
    """
    from hydromodpy.workflow.steps.data import LoadDataStep
    from hydromodpy.workflow.steps.derive import DeriveStep
    from hydromodpy.workflow.steps.display import DisplayStep
    from hydromodpy.workflow.steps.export import ExportStep, SealStep
    from hydromodpy.workflow.steps.extract import ExtractStep
    from hydromodpy.workflow.steps.mesh import BuildMeshStep
    from hydromodpy.workflow.steps.prepare_solver.step import PrepareSolverStep
    from hydromodpy.workflow.steps.resolve import ResolveStep
    from hydromodpy.workflow.steps.run_solver import RunSolverStep
    from hydromodpy.workflow.steps.setup import BuildGeographicStep, SetupProcessStep
    from hydromodpy.workflow.steps.validate import ValidateStep

    return (
        ValidateStep(),
        ResolveStep(),
        BuildGeographicStep(),
        LoadDataStep(),
        BuildMeshStep(),
        SetupProcessStep(),
        PrepareSolverStep(),
        RunSolverStep(),
        ExtractStep(),
        DeriveStep(),
        ExportStep(),
        SealStep(),
        DisplayStep(),
    )


def prepare_steps() -> tuple:
    """Return the steps of ``[workflow] mode = "prepare"``: delineate, load, then seal.

    The same step objects as a simulation, in the same order, without the mesh,
    the process, the solve, the extraction, the derived fields and the figures,
    plus ``overview``, the one step a simulation does not play. Its name is not
    in :data:`~hydromodpy.core.pipeline_steps.STEP_NAMES`, so ``--from`` and
    ``--until`` do not name it.
    ``prepare_solver`` opens the run on a plan that runs no process, so it writes
    the geographic layers and the inputs and builds no ``Model``. ``overview``
    writes the data inventory and draws the panels of ``[overview]``, and does
    nothing without it. ``export`` cleans the scratch and ``seal`` seals the run,
    then writes the ``[[export]]`` blocks and the page of the card.
    ``prepare_solver`` and ``export`` are told the step they follow here, so the
    table builds its own dependency graph. ``load_data``, ``prepare_solver`` and
    ``seal`` are told what they do here: the first binds no forcing to the flow,
    the second builds no ``Model``, the third writes the page of the card. No
    step reads the mode.
    """
    from hydromodpy.workflow.steps.data import LoadDataStep
    from hydromodpy.workflow.steps.export import ExportStep, SealStep
    from hydromodpy.workflow.steps.overview import OverviewStep
    from hydromodpy.workflow.steps.prepare_solver.step import PrepareSolverStep
    from hydromodpy.workflow.steps.resolve import ResolveStep
    from hydromodpy.workflow.steps.setup import BuildGeographicStep
    from hydromodpy.workflow.steps.validate import ValidateStep

    return (
        ValidateStep(),
        ResolveStep(),
        BuildGeographicStep(),
        LoadDataStep(binds_forcings=False),
        PrepareSolverStep(after="load_data", builds_model=False),
        OverviewStep(),
        ExportStep(after="overview"),
        SealStep(card_page=True),
    )


STEP_TABLES: Final[dict[str, Callable[[], tuple]]] = {
    "simulation": standard_steps,
    "calibration": standard_steps,
    "prepare": prepare_steps,
}
"""The step table of each mode of ``WORKFLOW_MODES``, under its key. A calibration
plays slices of the simulation table: the head once, the trials, the promotion."""


def steps_of(mode: str | None) -> tuple:
    """Return the step table of a workflow mode, the simulation one when the mode is unwritten."""
    return STEP_TABLES[mode or "simulation"]()


__all__ = ("STEP_TABLES", "prepare_steps", "standard_steps", "steps_of")
