"""The kernels of `solvers/forcing.py`: what a function may return, the record and the replay.

`ask` is called directly with what the solver process sends, so the refusals are tested
without running MODFLOW 6. `lake_model` also serves the scenario and the refusal tests.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.call import Call
from hydromodpy.errors import SolverError
from hydromodpy.model import Model
from hydromodpy.model.boundaries import FixedHead
from hydromodpy.model.lake_bed import LakeBed
from hydromodpy.model.lakes import Lake, lake_connections
from hydromodpy.model.recharge import Evaporation
from hydromodpy.model.wells import Well
from hydromodpy.solvers import forcing
from hydromodpy.solvers.forcing import StepStart
from hydromodpy.solvers.modflow6 import flow as mf6
from hydromodpy.solvers.modflow6 import run_modflow
from tests.unit.test_mf6_build import built, small_model, time_axis

CELLS = [3, 4, 5]
BED = np.array([7.0, 8.0, 9.0])


def lake_model(band: bool = False, mode: str = "inline", periods=((5.0,), (5.0,), (5.0,))) -> Model:
    """A 3 x 3 grid, two layers, one lake on cells 3-4-5, a fixed head on the sides."""
    xs = np.arange(4) * 10.0
    vertices = np.array([(x, y) for y in xs for x in xs])
    cells = np.array(
        [
            [r * 4 + c, r * 4 + c + 1, r * 4 + c + 5, r * 4 + c + 4]
            for r in range(3)
            for c in range(3)
        ]
    )
    from hydromodpy.grid import Grid

    grid = Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine="regular",
        shape=(3, 3),
        crs="EPSG:2154",
    )
    top = np.full(9, 10.0)
    top[CELLS] = BED
    from hydromodpy.model.column import Column

    column = Column(
        ground=top,
        top=top,
        botm=np.stack([top - 5.0, np.full(9, 0.0)]),
        idomain=np.ones((2, 9), dtype=np.int32),
    )
    model = small_model(nrow=3, ncol=3, nlay=2, time=None)  # grid and time are replaced below
    model = dataclasses.replace(
        model,
        grid=grid,
        column=column,
        ground=top,
        time=time_axis([d for (d,) in periods], nstp=5),
        boundaries=(
            FixedHead(
                "sides",
                "west",
                np.array([0, 0, 1, 1]),
                np.array([0, 8, 0, 8]),
                np.full((len(periods), 4), 5.5),
            ),
        ),
        wells=(Well("w1", 1, 4, np.full(len(periods), -2.0e-5)),),
        evaporation=Evaporation(np.full((len(periods), 9), 2.0e-8), np.full(9, 9.5), 1.0),
    )
    model = dataclasses.replace(model, recharge=np.full((len(periods), 9), 1.0e-8))
    conn = lake_connections(
        grid,
        column,
        lake_index=0,
        lake_id="l0",
        cells=CELLS,
        bedleak=2.0e-6,
        dynamic_area=True,
        bank_seepage=False,
    )
    lake = Lake(
        id="l0",
        cells=np.array(CELLS),
        **conn._asdict(),
        table_stage=np.array([7.0, 8.0, 9.0, 10.0]),
        table_volume=np.array([0.0, 100.0, 300.0, 600.0]),
        table_sarea=np.array([100.0, 100.0, 200.0, 300.0]),
        start_stage=8.5,
        surfdep=None,
        outlets=(),
        forcings={
            "runoff": np.array([1.0e-5, 2.0e-5, 3.0e-5][: len(periods)]),
            "withdrawal": np.full(len(periods), 3.0e-4),
        },
        steady_hold=False,
        band_runoff_rate=np.full(len(periods), 2.0e-7) if band else None,
    )
    bed = LakeBed(
        bed_by_cell=dict(zip(CELLS, BED, strict=True)),
        area_by_cell=dict.fromkeys(CELLS, 100.0),
        occupied_layers=1,
        occupied_by_cell={},
        moving_shore=True,
        abacus_stage=None,
        abacus_sarea=None,
        diagnostics={},
    )
    return dataclasses.replace(model, lakes=(lake,), lake_bed={"l0": bed})


def session_of(
    model: Model, scratch: Path, function=lambda step: None, **runtime
) -> forcing.Forcing:
    """The `Forcing` of a built simulation, without running it."""
    sim = built(model, scratch, **runtime)
    return run_modflow.open_forcing(sim, function, sim.folder)


def ask_of(session: forcing.Forcing, model: Model, returned=None, period: int = 0):
    """Call `ask` as the solver process wrapper does, with a flat head and the lake stages."""
    shape = model.column.botm.shape
    head = np.linspace(5.0, 9.0, shape[0] * shape[1])
    stages = np.array([8.5] * len(model.lakes))
    return session.ask(0.0, 100.0, period, head, stages)


def test_step_start_sees_the_grid_and_the_lakes(scratch):
    model = lake_model()
    seen = {}

    def look(step):
        seen.update(
            time=step.time,
            dt=step.dt,
            period=step.period,
            head=step.head,
            stages=step.lake_stages,
            model=step.model,
        )
        return None

    session = session_of(model, scratch, look)
    answer = ask_of(session, model)
    assert seen["time"] == 0.0 and seen["dt"] == 100.0 and seen["period"] == 0
    assert seen["model"] is model
    assert seen["stages"] == {"l0": 8.5}
    assert seen["head"].shape == (2, 9)
    assert not seen["head"].flags.writeable
    # every forcing has a package here, so the answer writes them all with the Model values
    assert set(answer) == set(forcing.FORCING_NAMES)
    assert answer["recharge"].shape == (9,) and answer["evaporation"].shape == (9,)
    assert answer["wells"].tolist() == [-2.0e-5] and answer["lake_runoff"].tolist() == [1.0e-5]
    assert answer["lake_withdrawal"].tolist() == [3.0e-4]


def test_what_is_not_returned_takes_the_model_value_of_the_period(scratch):
    model = lake_model()
    session = session_of(model, scratch, lambda step: {"recharge": 2.0e-8})
    answer = ask_of(session, model, period=1)
    np.testing.assert_allclose(answer["recharge"], 2.0e-8)
    np.testing.assert_allclose(answer["evaporation"], 2.0e-8)  # the Model rate of period 1
    np.testing.assert_allclose(answer["wells"], -2.0e-5)
    np.testing.assert_allclose(answer["lake_runoff"], 2.0e-5)  # the Model runoff of period 1
    np.testing.assert_allclose(answer["lake_withdrawal"], 3.0e-4)


def test_an_inactive_column_may_hold_nan_and_a_dry_cell_reads_nan(scratch):
    model = lake_model()
    idomain = np.ones((2, 9), dtype=np.int32)
    idomain[:, 8] = 0
    model = dataclasses.replace(model, column=dataclasses.replace(model.column, idomain=idomain))
    seen = {}

    def from_the_head(step):
        seen["head"] = step.head
        return {"recharge": 1.0e-9 * step.head[1]}

    session = forcing.Forcing(model, Call.local(scratch), from_the_head, None)
    head = np.full(18, 5.0)
    head[[0, 17]] = -1.0e30  # a dry cell of the top layer, and the inactive column
    answer = session.ask(0.0, 100.0, 0, head, np.array([8.5]))
    assert np.isnan(seen["head"][0, 0]) and np.isnan(seen["head"][1, 8])
    np.testing.assert_allclose(answer["recharge"], [5.0e-9] * 8 + [0.0])


def test_the_record_is_a_zip_that_reads_back_step_by_step(scratch):
    path = scratch / forcing.APPLIED_FORCING
    recorder = forcing.Recorder(path)
    recorder.add(0.0, 100.0, 100.0, {"recharge": np.full(9, 1e-8), "wells": {"w1": -2e-5}})
    recorder.add(100.0, 100.0, 50.0, {"lake_runoff": {"l0": 3e-5}})
    recorder.close()
    with np.load(path) as archive:
        assert "step0/recharge" in archive.files and "step1/wells/w1" not in archive.files
        np.testing.assert_allclose(archive["step0/recharge"], 1e-8)
    record = forcing.read_record(path)
    assert len(record) == 2
    assert record[0][:3] == (0.0, 100.0, 100.0) and record[1][:3] == (100.0, 100.0, 50.0)
    np.testing.assert_allclose(record[0][3]["recharge"], 1e-8)
    assert record[0][3]["wells"] == {"w1": -2.0e-5}
    assert record[1][3] == {"lake_runoff": {"l0": 3.0e-5}}


def step_of(model: Model, time: float, dt: float) -> StepStart:
    return StepStart(
        time=time,
        dt=dt,
        period=0,
        head=np.zeros(model.column.botm.shape),
        lake_stages={},
        model=model,
    )


def test_replay_gives_the_recorded_values_back_and_refuses_another_time_axis(scratch):
    path = scratch / forcing.APPLIED_FORCING
    recorder = forcing.Recorder(path)
    recorder.add(0.0, 100.0, 100.0, {"recharge": np.full(9, 4e-8)})
    recorder.add(100.0, 100.0, 100.0, {"recharge": np.full(9, 5e-8)})
    recorder.close()
    model = lake_model()
    again = forcing.replay(path)
    np.testing.assert_allclose(again(step_of(model, 0.0, 100.0))["recharge"], 4e-8)
    np.testing.assert_allclose(again(step_of(model, 100.0, 100.0))["recharge"], 5e-8)
    with pytest.raises(SolverError, match="same time axis") as refusal:
        again(step_of(model, 200.0, 100.0))
    assert refusal.value.code == "E407"
    with pytest.raises(SolverError, match="same time axis") as refusal:
        again(step_of(model, 0.0, 50.0))
    assert refusal.value.code == "E407"


def test_replay_starts_again_with_each_run_and_may_stop_early(scratch):
    path = scratch / forcing.APPLIED_FORCING
    recorder = forcing.Recorder(path)
    for k in range(3):
        recorder.add(100.0 * k, 100.0, 100.0, {"wells": {"w1": -1.0e-5 * k}})
    assert not path.exists()  # a file under this name is always complete
    recorder.close()
    model = lake_model()
    again = forcing.replay(path)
    for n_steps in (2, 3, 3):
        flows = [again(step_of(model, 100.0 * k, 100.0))["wells"]["w1"] for k in range(n_steps)]
        np.testing.assert_allclose(flows, [-1.0e-5 * k for k in range(n_steps)])
