"""The table of the processes this build runs, and the one way to run one by id."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hydromodpy.cli.exit_codes import EXIT_USAGE, exit_code_for
from hydromodpy.core.exceptions import CapabilityVersionMismatchError, JobUsageError
from hydromodpy.project.processes import PROCESSES, run_process
from hydromodpy.schema.processes import described_ids

pytestmark = pytest.mark.fast


def _job(tmp_path: Path, process_id: str, version: str) -> Path:
    job = tmp_path / process_id
    job.mkdir()
    request = {"process": {"id": process_id, "version": version}, "inputs": {}}
    (job / "request.json").write_text(json.dumps(request), encoding="utf-8")
    return job


def test_the_table_runs_every_process_the_build_describes_and_keys_each_by_its_id() -> None:
    assert tuple(PROCESSES) == described_ids()
    assert all(process.decl.id == process_id for process_id, process in PROCESSES.items())


@pytest.mark.parametrize("process_id", sorted(PROCESSES))
def test_a_request_of_another_major_is_refused_before_any_output(tmp_path, process_id) -> None:
    """The refusal of the envelope comes first, so this costs no work and no network."""
    job = _job(tmp_path, process_id, "99.0.0")

    outcome = run_process(process_id, job, exit_code_for=exit_code_for)

    assert outcome.status == "failed" and outcome.errors[0]["code"] == "HMPY.E1101"
    assert outcome.exit_code == exit_code_for(CapabilityVersionMismatchError("major"))
    assert not (job / "outputs").exists() and not (job / "manifest.json").exists()


def test_an_id_this_build_does_not_run_is_a_usage_error_that_names_the_ids(tmp_path) -> None:
    job = _job(tmp_path, "domain-build", "1.0.0")

    with pytest.raises(JobUsageError, match="catchment-delineate, data-request, domain-build"):
        run_process("watershed-cut", job, exit_code_for=exit_code_for)


def test_a_folder_without_a_request_is_a_usage_error(tmp_path) -> None:
    with pytest.raises(JobUsageError, match="does not exist"):
        run_process("domain-build", tmp_path / "nowhere", exit_code_for=exit_code_for)
    assert exit_code_for(JobUsageError("x")) == EXIT_USAGE


def test_a_request_for_another_process_fails_typed_and_unsealed(tmp_path) -> None:
    job = _job(tmp_path, "catchment-delineate", "1.0.0")

    outcome = run_process("domain-build", job, exit_code_for=exit_code_for)

    assert outcome.status == "failed"
    assert "is not 'domain-build'" in outcome.errors[0]["detail"]
    assert not (job / "manifest.json").exists()
