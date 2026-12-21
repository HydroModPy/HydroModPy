"""A run stops on its stop flag, leaves outcome.json as aborted and no seal."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from hydromodpy.call import Call, StopRequested, stop_flag_of
from hydromodpy.config.load import load
from hydromodpy.pipeline.run import run

PROJECTS = Path(__file__).parent / "projects"


def test_the_stop_flag_aborts_the_reservoir_run(scratch):
    project = scratch / "project.toml"
    shutil.copy(PROJECTS / "reservoir_basin.toml", project)
    flag = stop_flag_of(scratch)
    flag.parent.mkdir(parents=True)
    flag.write_text(json.dumps({"at": "2026-12-21T10:00:00Z"}))
    call = Call.bounded(scratch, stop_flag=flag)
    with pytest.raises(StopRequested):
        run(load(project), scratch, call=call)
    folder = next((scratch / "runs").iterdir())
    outcome = json.loads((folder / "outcome.json").read_text())
    assert outcome["status"] == "aborted"
    assert outcome["error"] == "stop requested at 2026-12-21T10:00:00Z"
    assert not (folder / "manifest.json").exists()


def test_a_run_without_its_flag_seals(scratch):
    project = scratch / "project.toml"
    shutil.copy(PROJECTS / "reservoir_basin.toml", project)
    call = Call.bounded(scratch, stop_flag=stop_flag_of(scratch))
    result = run(load(project), scratch, call=call)
    assert json.loads((result.folder / "outcome.json").read_text())["status"] == "completed"
    assert (result.folder / "manifest.json").exists()
