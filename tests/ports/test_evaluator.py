"""Port of the kinds of target: what a row of KINDS holds, and one that an outside package brings."""

from __future__ import annotations

import logging
import math
import os
import signal
import subprocess
import sys
import uuid
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError
from shapely.geometry import LineString

from hydromodpy.calibration.targets import KINDS, Kind, Misfit, Scene, TargetOptions
from hydromodpy.call import Call
from hydromodpy.data.source import Loaded, Record
from hydromodpy.errors import CalibrationError
from hydromodpy.pipeline.prepare import prepare
from hydromodpy.pipeline.run import run as play_run
from hydromodpy.runs.score import outputs_of_run
from tests.small_project import TEXT, small, small_file

NAMES = sorted(KINDS)
HERE = Path(__file__).resolve().parents[2]

SAMPLE_OPTIONS = {
    "series": {"kind": "series", "observed": "data.discharge", "metric": "rmse"},
    "network": {
        "kind": "network",
        "observed": "data.hydrography",
        "metric": "distance_gap",
        "drawn_by": "crossing",
        "visible_flow": "0 L/s",
    },
    "balance": {"kind": "balance", "observed": "data.discharge", "metric": "mean_gap"},
}


def _process_state() -> dict[str, object]:
    """What rule 15 forbids an evaluator to alter in its process."""
    return {
        "cwd": str(Path.cwd()),
        "environ": dict(os.environ),
        "signals": {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)},
        "root_handlers": list(logging.root.handlers),
    }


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


@pytest.fixture(scope="module")
def solved_scene():
    """One prepared and solved small project with synthetic discharge and stream observations."""
    root = Path(
        os.environ.get("HMP_TEST_SCRATCH_ROOT", Path.home() / ".cache" / "hmp-test-scratch")
    )
    folder = root / f"evaluator_{uuid.uuid4().hex[:10]}"
    folder.mkdir(parents=True)
    proj = small(folder)
    prep = prepare(proj, Call.local(folder))
    model, site = prep.model, prep.site
    done = play_run(proj)
    outputs = outputs_of_run(done)

    cx, cy = model.grid.centres[:, 0], model.grid.centres[:, 1]
    days = pd.date_range("2001-01-01", "2001-12-31", freq="D")
    rec = Record(
        stamps=days.to_numpy(dtype="datetime64[s]"),
        values=np.full(len(days), 0.01, dtype=float),
        unit="m3/s",
        source="file",
        variable="discharge",
        station_id="G1",
        x=float(np.median(cx)),
        y=float(np.median(cy)),
        crs="EPSG:2154",
    )
    lines = gpd.GeoDataFrame(
        {"id": [1]},
        geometry=[
            LineString([(float(cx.min()), float(cy.min())), (float(cx.max()), float(cy.max()))])
        ],
        crs="EPSG:2154",
    )
    loaded = {
        "discharge": Loaded(variable="discharge", records=(rec,)),
        "hydrography": Loaded(variable="hydrography", features=lines),
    }
    return Scene(model=model, site=site, loaded=loaded), model, outputs


@pytest.mark.parametrize("name", NAMES)
def test_a_kind_names_itself_and_says_what_its_metric_is(name):
    kind = KINDS[name]
    assert isinstance(kind, Kind)
    assert callable(kind.prepare) and callable(kind.score)
    assert callable(kind.has_unit) and callable(kind.signed)
    assert issubclass(kind.Options, TargetOptions)
    assert kind.Options.model_config.get("extra") == "forbid"
    assert kind.Options.model_fields["kind"].default == name
    for field_name, info in kind.Options.model_fields.items():
        if field_name != "kind":
            assert info.description and info.description.strip(), f"{name}.{field_name}"
    metric = "rmse" if name == "series" else kind.Options.model_fields["metric"].default
    assert kind.has_unit(metric) is True
    assert isinstance(kind.signed(metric), bool)


@pytest.mark.parametrize("name", NAMES)
def test_a_kind_refuses_unknown_option_bad_weight_and_missing_observation(name, solved_scene):
    scene, model, _ = solved_scene
    kind = KINDS[name]
    base = SAMPLE_OPTIONS[name]
    with pytest.raises(ValidationError):
        kind.Options.model_validate(base | {"no_such_option_xyz": 1})
    with pytest.raises(ValidationError):
        kind.Options.model_validate(base | {"weight": -1.0})
    empty_scene = Scene(model=model, site=scene.site, loaded={})
    with pytest.raises(CalibrationError) as caught:
        kind.prepare(name, kind.Options.model_validate(base), empty_scene)
    assert caught.value.code == "E601"


@pytest.mark.parametrize("name", NAMES)
def test_a_kind_prepares_and_scores_without_changing_process_state(name, solved_scene):
    scene, model, outputs = solved_scene
    kind = KINDS[name]
    opts = kind.Options.model_validate(SAMPLE_OPTIONS[name])
    before = _process_state()
    ready = kind.prepare(name, opts, scene)
    misfit = kind.score(ready, model, outputs)
    assert _process_state() == before
    assert isinstance(misfit, Misfit)
    assert math.isfinite(misfit.cost) and misfit.cost >= 0.0
    assert len(ready.table()) > 0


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
        [sys.executable, "-m", "hydromodpy", "run", str(scratch / "project.toml")]
        + ["--set", "run.mode=calibration", "--set", "calibration.parallel=2", "-o", "json"],
        env=os.environ | {"PYTHONPATH": path},
        cwd=scratch,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    report = (scratch / "sessions" / "small_calibration" / "report.md").read_text()
    assert "bisection ended by its own rule" in report
