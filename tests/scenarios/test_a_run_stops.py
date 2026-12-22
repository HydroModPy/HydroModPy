"""A run asked to stop through its stop flag ends `stopped`, with no seal."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from hydromodpy.call import Call, StopRequested, stop_flag_of
from hydromodpy.config.load import load
from hydromodpy.pipeline.run import run

PROJECTS = Path(__file__).parent / "projects"


def test_the_stop_flag_stops_the_reservoir_run(scratch):
    project = scratch / "project.toml"
    shutil.copy(PROJECTS / "reservoir_basin.toml", project)
    flag = stop_flag_of(scratch / "session")
    flag.parent.mkdir(parents=True)
    flag.write_text(json.dumps({"schema": "hydromodpy.stop.v1", "at": "2026-12-21T10:00:00Z"}))
    call = Call.bounded(scratch, stop_flag=flag)
    with pytest.raises(StopRequested):
        run(load(project), call)
    folder = next((scratch / "runs").iterdir())
    outcome = json.loads((folder / "outcome.json").read_text())
    assert outcome["status"] == "stopped"
    assert outcome["error"] == "stop requested at 2026-12-21T10:00:00Z"
    assert not (folder / "manifest.json").exists()


def test_a_run_without_its_flag_seals(scratch):
    project = scratch / "project.toml"
    shutil.copy(PROJECTS / "reservoir_basin.toml", project)
    call = Call.bounded(scratch, stop_flag=stop_flag_of(scratch / "session"))
    done = run(load(project), call)
    assert done.status == "completed"
    assert (done.path / "manifest.json").exists()
