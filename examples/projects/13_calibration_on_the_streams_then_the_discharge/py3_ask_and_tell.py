"""The search of K played by hand, one trial at a time.

    python py3_ask_and_tell.py

A method proposes the values to try with `ask`, and learns their cost with `tell`. The loop
between the two is yours: stop when the answer is good enough, look at each trial, or play the
trials on another machine. Here the site, the data and the mesh are read once, and no run is kept.
"""

# %% Setup

import dataclasses
from pathlib import Path

import numpy as np

import hydromodpy as hmp
from hydromodpy.calibration import Parameter, Score, Search
from hydromodpy.pipeline.prepare import prepare_model, solver_of
from hydromodpy.runs.network import ground_of_model, prepare_network, score_release
from hydromodpy.runs.score import outputs_of_store

HERE = Path(__file__).resolve().parent

# %% The model in steady state, and the mapped streams on its cells


def project_with(K: float):
    """The project in steady state, with this K in m/s."""
    return hmp.config.load(HERE / "project.toml", set={"run.regime": "steady", "model.K": K})


project = project_with(1e-5)
prepared = hmp.prepare(project)
solver, solver_options = solver_of(project)
mapped = prepared.step.loaded["hydrography"].features
streams = prepare_network(ground_of_model(prepared.model, prepared.site), mapped, {})


def streams_gap(K: float) -> float:
    """How far the simulated streams climb above the mapped ones, in metres."""
    # the drains of the ground take their conductance from K, so the whole Model is built again
    model = prepare_model(dataclasses.replace(prepared, project=project_with(K))).model
    store = hmp.MemoryStore(precision="exact")
    hmp.read(hmp.solve(model, solver, solver_options, prepared.call), store)
    release = outputs_of_store(store).field("groundwater_release")  # m3/s, what each cell seeps
    return score_release(streams, release, None).signed


# %% Ask, solve, tell

CLOSE_ENOUGH = 20.0  # m, far under the size of a cell

search = Search({"K": Parameter(1e-6, 1e-3, scale="log")}, "bisection")
best_gap, best_K = np.inf, None
while not search.done and best_gap > CLOSE_ENOUGH:
    for trial in search.ask():
        K = trial.values["K"]
        gap = streams_gap(K)
        search.tell(trial, Score(cost=abs(gap), signed=gap))
        print(f"trial {trial.number}: K = {K:.3g} m/s, the streams are off by {gap:.0f} m")
        if abs(gap) < best_gap:
            best_gap, best_K = abs(gap), K

print(f"K = {best_K:.3g} m/s")
