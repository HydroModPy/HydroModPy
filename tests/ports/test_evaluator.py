"""Port of the kinds of target: what a row of KINDS holds, and one that an outside package brings."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from hydromodpy.calibration.targets import KINDS, TargetOptions
from tests.small_project import TEXT, small_file

NAMES = sorted(KINDS)
HERE = Path(__file__).resolve().parents[2]

SEARCH = """
[calibration]
max_trials = 12
uncertainty = false

[calibration.parameters.K]
bounds = ["1e-6 m/s", "1e-4 m/s"]
scale = "log"

[calibration.targets.wet]
kind = "wet"
observed = 0.4
"""


@pytest.mark.parametrize("name", NAMES)
def test_a_kind_names_itself_and_says_what_its_metric_is(name):
    kind = KINDS[name]
    assert issubclass(kind.Options, TargetOptions)
    assert kind.Options.model_fields["kind"].default == name
    metric = "rmse" if name == "series" else kind.Options.model_fields["metric"].default
    assert kind.has_unit(metric) is True
    assert isinstance(kind.signed(metric), bool)


def test_an_outside_kind_is_read_from_the_toml_and_drives_a_bisection(scratch):
    """The entry points of an environment are read once per process, so this one starts another."""
    declared = scratch / "site" / "outside-1.0.dist-info"
    declared.mkdir(parents=True)
    (declared / "METADATA").write_text("Metadata-Version: 2.1\nName: outside\nVersion: 1.0\n")
    (declared / "entry_points.txt").write_text(
        "[hydromodpy.calibration.evaluator]\nwet = tests.ports.outside_calibration:WET\n"
    )
    steady = TEXT.replace('first_period = "steady"', 'regime = "steady"')
    rates = steady.index("[model.recharge]")
    small_file(scratch, steady[:rates] + 'recharge = "0.8 mm/day"\n' + SEARCH)
    path = os.pathsep.join([str(declared.parent), str(HERE)])
    done = subprocess.run(
        [sys.executable, "-m", "hydromodpy", "calibrate", str(scratch / "project.toml")]
        + ["--parallel", "2", "-o", "json"],
        env=os.environ | {"PYTHONPATH": path},
        cwd=scratch,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    report = (scratch / "sessions" / "small_calibration" / "report.md").read_text()
    assert "bisection ended by its own rule" in report
