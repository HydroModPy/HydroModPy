"""One input per row: what a forcing during a run refuses, and with which code."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.call import Call
from hydromodpy.errors import SolverError
from hydromodpy.model import Model
from hydromodpy.solvers import forcing
from hydromodpy.solvers.modflow6 import flow as mf6
from hydromodpy.solvers.modflow6 import run_modflow
from tests.unit.test_forcing import lake_model, session_of
from tests.unit.test_mf6_build import built, small_model, time_axis


def ask_returning(model: Model, scratch: Path, returned, **runtime):
    """Run `begin` and one `ask` on a built simulation, with a function that returns `returned`."""
    session = session_of(model, scratch, lambda step: returned, **runtime)
    shape = model.column.botm.shape
    head = np.zeros(shape[0] * shape[1])
    stages = np.zeros(len(model.lakes))
    return session.ask(0.0, 100.0, 0, head, stages)


BAD_VALUES = [
    # what the function returned, a word of the message
    ({"nope": 1.0}, "not a forcing"),
    ({"recharge": np.zeros(3)}, "shape"),
    ({"recharge": np.full(9, np.inf)}, "not finite"),
    ({"evaporation": "dry"}, "not finite"),
    ({"wells": {"ghost": -1.0}}, "has not"),
    ({"wells": [-1.0]}, "dict"),
    ({"lake_runoff": {"ghost": 1.0}}, "has not"),
    ({"lake_withdrawal": 1.0}, "dict"),
    ("recharge", "returned a str"),
    ({"recharge": -1.0e-8}, "negative rate"),
    ({"evaporation": -1.0e-8}, "negative rate"),
    ({"lake_runoff": {"l0": -1.0e-3}}, "is negative"),
    ({"lake_withdrawal": {"l0": -1.0e-3}}, "is negative"),
]


@pytest.mark.parametrize(("returned", "match"), BAD_VALUES)
def test_a_bad_value_is_refused_E405(returned, match, scratch):
    with pytest.raises(SolverError, match=match) as refusal:
        ask_returning(lake_model(), scratch, returned)
    assert refusal.value.code == "E405"


@pytest.mark.parametrize(
    ("change", "returned", "match"),
    [
        ({"recharge": None}, {"recharge": 1.0}, "no recharge"),
        ({"evaporation": None}, {"evaporation": 1.0}, "no evaporation"),
        ({"wells": ()}, {"wells": {"w1": -1.0}}, "no well"),
        ({"lakes": ()}, {"lake_runoff": {"l0": 1.0}}, "no lake"),
        ({"lakes": ()}, {"lake_withdrawal": {"l0": 1.0}}, "no lake"),
    ],
)
def test_a_forcing_the_model_has_no_package_for_is_refused_E407(change, returned, match, scratch):
    model = dataclasses.replace(lake_model(), **change)
    with pytest.raises(SolverError, match=match) as refusal:
        ask_returning(model, scratch, returned)
    assert refusal.value.code == "E407"


def test_the_runoff_of_a_lake_with_an_exposed_band_is_refused_E407(scratch):
    with pytest.raises(SolverError, match="exposed band") as refusal:
        ask_returning(lake_model(band=True), scratch, {"lake_runoff": {"l0": 1.0}})
    assert refusal.value.code == "E407"


def test_the_subprocess_runner_is_refused_E407(scratch):
    sim = built(small_model(), scratch, runner="subprocess")
    with pytest.raises(SolverError, match='runner = "subprocess"') as refusal:
        run_modflow.open_forcing(sim, lambda step: None, sim.folder)
    assert refusal.value.code == "E407"


def test_a_lake_forcing_as_a_ts6_series_is_refused_E407(scratch):
    options = mf6.Options(lak_forcing_mode="ts6")
    sim = mf6.build(lake_model(), options, Call.local(scratch))
    with pytest.raises(SolverError, match="TS6 time series") as refusal:
        run_modflow.open_forcing(sim, lambda step: None, sim.folder)
    assert refusal.value.code == "E407"


def test_a_forcing_that_is_not_callable_is_refused_E405(scratch):
    sim = built(small_model(), scratch)
    with pytest.raises(SolverError, match="not a function") as refusal:
        run_modflow.open_forcing(sim, "recharge", sim.folder)
    assert refusal.value.code == "E405"


def test_a_replay_of_a_missing_record_is_refused_before_the_run_E406(scratch):
    with pytest.raises(SolverError, match="no record") as refusal:
        forcing.replay(scratch / forcing.APPLIED_FORCING)
    assert refusal.value.code == "E406"


def test_a_replay_on_another_time_axis_is_refused_E407(scratch):
    path = scratch / forcing.APPLIED_FORCING
    recorder = forcing.Recorder(path)
    recorder.add(0.0, 100.0, 100.0, {"recharge": 1e-8})
    recorder.close()
    model = small_model()
    again = forcing.replay(path)
    with pytest.raises(SolverError, match="same time axis") as refusal:
        again(forcing.StepStart(0.0, 50.0, 0, np.zeros((1, 5)), {}, model))
    assert refusal.value.code == "E407"


def test_a_replay_past_the_end_of_the_record_is_refused_E407(scratch):
    path = scratch / forcing.APPLIED_FORCING
    recorder = forcing.Recorder(path)
    recorder.add(0.0, 100.0, 100.0, {})
    recorder.close()
    model = small_model()
    again = forcing.replay(path)
    step = forcing.StepStart(0.0, 100.0, 0, np.zeros((1, 5)), {}, model)
    again(step)
    with pytest.raises(SolverError, match="more steps") as refusal:
        again(forcing.StepStart(100.0, 100.0, 0, np.zeros((1, 5)), {}, model))
    assert refusal.value.code == "E407"


def test_a_solver_without_forcings_refuses_the_function_E407(scratch):
    from hydromodpy.call import Call
    from hydromodpy.solvers import play
    from hydromodpy.solvers.modflow_nwt import flow as nwt

    sim = nwt.build(small_model(time=time_axis((1.0,))), nwt.Options(), Call.local(scratch))
    with pytest.raises(SolverError, match="cannot change a forcing") as refusal:
        play(sim, forcing=lambda step: None)
    assert refusal.value.code == "E407"
