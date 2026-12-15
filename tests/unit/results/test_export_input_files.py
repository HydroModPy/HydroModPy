"""The files a run read are copied as they are, and refused once the cache lost or changed them."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hydromodpy.core.exceptions import ExportError
from hydromodpy.core.io.file_digest import sha256_of
from hydromodpy.results.exporters.input_files import copied_inputs, copy_input_files
from hydromodpy.results.record.manifest import InputEntry
from hydromodpy.results.record.record import InputsDocument


def _run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entries: list[dict]) -> Path:
    """Write a project whose run cites *entries*, with the workspace at *tmp_path*."""
    monkeypatch.setenv("HMP_WORKSPACE", str(tmp_path))
    run_dir = tmp_path / "projects" / "basin" / "runs" / "prepared"
    run_dir.mkdir(parents=True)
    document = InputsDocument(sim_id="0" * 8, inputs=[InputEntry(**entry) for entry in entries])
    (run_dir / "inputs.json").write_text(
        json.dumps(document.model_dump(mode="json", by_alias=True)), encoding="utf-8"
    )
    return run_dir


def _cached(tmp_path: Path, name: str, payload: bytes) -> dict:
    path = tmp_path / "data" / "recharge" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return {
        "variable": "recharge:recharge",
        "provider": "sim2",
        "path": f"data/recharge/{name}",
        "sha256": sha256_of(path),
    }


def test_each_file_is_copied_with_its_cache_name(tmp_path, monkeypatch) -> None:
    entry = _cached(tmp_path, "recharge_sim2.nc", b"grid")
    run_dir = _run(tmp_path, monkeypatch, [entry])

    (copy,) = copy_input_files(run_dir, run_dir / "exports" / "inputs")

    assert copy == run_dir / "exports" / "inputs" / "recharge_sim2.nc"
    assert copy.read_bytes() == b"grid"


def test_the_cache_sidecar_goes_with_its_file(tmp_path, monkeypatch) -> None:
    # The sidecar names the unit and the station a CSV does not carry.
    entry = _cached(tmp_path, "hydrometry_hubeau.csv", b"datetime,value")
    (tmp_path / "data" / "recharge" / "hydrometry_hubeau.csv.json").write_text('{"unit": "m3/s"}')
    run_dir = _run(tmp_path, monkeypatch, [entry])

    (copy,) = copy_input_files(run_dir, run_dir / "exports" / "inputs")

    assert json.loads(copy.with_name("hydrometry_hubeau.csv.json").read_text()) == {"unit": "m3/s"}


@pytest.mark.parametrize(
    ("change", "match"),
    [("delete", "is no longer at"), ("rewrite", "its digest differs")],
)
def test_a_file_the_cache_lost_or_changed_is_refused(tmp_path, monkeypatch, change, match) -> None:
    entry = _cached(tmp_path, "recharge_sim2.nc", b"grid")
    run_dir = _run(tmp_path, monkeypatch, [entry])
    cached = tmp_path / entry["path"]
    if change == "delete":
        cached.unlink()
    else:
        cached.write_bytes(b"another grid")

    with pytest.raises(ExportError, match=match):
        copy_input_files(run_dir, run_dir / "exports" / "inputs")


def test_a_run_without_inputs_has_nothing_to_copy(tmp_path) -> None:
    assert copied_inputs(tmp_path) == []
