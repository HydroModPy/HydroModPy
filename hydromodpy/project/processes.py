"""The processes this build runs by id, each one in the job directory a caller staged.

A process is a capability: a declaration in ``schema`` terms and a worker that
runs it in one job directory. The table below is the one list of them. The
process descriptions in ``hydromodpy/schema/processes/`` are generated from it,
and ``hmp process run <id> <job>`` reads it, so a new process is one line here.

The exit code of a failure is the caller's decision, so ``run_process`` takes
the mapper as an argument: ``project`` cannot import ``cli``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from hydromodpy.catchment.preprocess import catchment_worker
from hydromodpy.catchment.preprocess.catchment_capability import CATCHMENT_DELINEATE
from hydromodpy.core.exceptions import JobUsageError
from hydromodpy.data.request import job as data_request_job
from hydromodpy.data.request.job import DATA_REQUEST
from hydromodpy.model.domain import worker as domain_worker
from hydromodpy.model.domain.capability import DOMAIN_BUILD
from hydromodpy.schema.capability import CapabilityDecl
from hydromodpy.schema.job.directory import JobDirectory
from hydromodpy.schema.job.outcome import JobOutcome
from hydromodpy.schema.job.worker import ExitCodeMapper


@dataclass(frozen=True, slots=True)
class Process:
    """One process: what it declares and the worker that runs it in a job directory."""

    decl: CapabilityDecl
    run: Callable[..., JobOutcome]


PROCESSES: dict[str, Process] = {
    process.decl.id: process
    for process in (
        Process(CATCHMENT_DELINEATE, catchment_worker.run),
        Process(DATA_REQUEST, data_request_job.run),
        Process(DOMAIN_BUILD, domain_worker.run),
    )
}
"""Every process this build runs, by id, in the order of the ids."""


def run_process(
    process_id: str, job_dir: str | Path, *, exit_code_for: ExitCodeMapper
) -> JobOutcome:
    """Run the process *process_id* in *job_dir* and return its outcome.

    The folder holds ``request.json``, and the request names the same process.
    An id this build does not run, or a folder without a request, is the
    caller's mistake and raises :class:`JobUsageError` before anything is
    written. Every other failure is written as a failed outcome by the worker.
    """
    process = PROCESSES.get(process_id)
    if process is None:
        raise JobUsageError(
            f"no process {process_id!r} in this build; it runs {', '.join(PROCESSES)}"
        )
    return process.run(JobDirectory.open(job_dir), exit_code_for=exit_code_for)


__all__ = ["PROCESSES", "Process", "run_process"]
