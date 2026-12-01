"""``hmp process``: list, describe and run the processes of this build."""

from __future__ import annotations

import json

import pytest

from hydromodpy.schema.processes import described_ids, read_description_text
from tests._helpers.cli_runner import CliRunner

pytestmark = pytest.mark.fast


def test_ls_gives_one_row_per_described_process() -> None:
    result = CliRunner().invoke(["process", "ls", "--format", "json"])

    assert result.ok, result.stderr
    document = json.loads(result.stdout)
    assert document["schema"] == "hmp.process.ls.v1"
    assert tuple(row["id"] for row in document["data"]) == described_ids()


@pytest.mark.parametrize("process_id", described_ids())
def test_describe_writes_the_shipped_description_byte_for_byte(process_id: str) -> None:
    result = CliRunner().invoke(["process", "describe", process_id])

    assert result.ok, result.stderr
    assert result.stdout == read_description_text(process_id)


def test_describe_of_an_unknown_id_is_a_usage_error() -> None:
    result = CliRunner().invoke(["process", "describe", "watershed-cut"])

    assert result.exit_code == 2
    assert result.stdout == ""


def test_run_ends_with_the_exit_code_of_a_failed_outcome_and_prints_it_on_stderr(tmp_path) -> None:
    job = tmp_path / "job"
    job.mkdir()
    request = {"process": {"id": "domain-build", "version": "99.0.0"}, "inputs": {}}
    (job / "request.json").write_text(json.dumps(request), encoding="utf-8")

    result = CliRunner().invoke(["process", "run", "domain-build", str(job), "--format", "json"])

    assert result.exit_code == 11
    assert "HMPY.E1101" in result.stderr
    document = json.loads(result.stdout)
    assert document["schema"] == "hmp.process.run.v1"
    assert document["data"]["status"] == "failed"
    assert document["data"] == json.loads((job / "outcome.json").read_text(encoding="utf-8")) | {
        "duration_s": document["data"]["duration_s"]
    }


def test_run_of_a_missing_folder_is_a_usage_error(tmp_path) -> None:
    result = CliRunner().invoke(["process", "run", "domain-build", str(tmp_path / "nowhere")])

    assert result.exit_code == 2
    assert "does not exist" in result.stderr
