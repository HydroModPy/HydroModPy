"""The same two phases as project.toml, written as an ordinary Python loop.

    python py2_one_search_per_phase.py

`calibration.search` knows nothing of a groundwater model. It calls a function that gets the
values and gives a cost, so the cost, the order of the phases and what goes from one to the next
are yours. Here each trial is a run of the project, kept under `runs/`.
"""

# %% Setup

from pathlib import Path

import hydromodpy as hmp
from hydromodpy.calibration import Parameter, Score, search
from hydromodpy.runs.network import network_criterion

HERE = Path(__file__).resolve().parent
PROJECT = HERE / "project.toml"


# %% How far the simulated streams are from the mapped ones, in metres, for one K


def streams(values: dict[str, float]) -> Score:
    K = values["K"]
    keys = {"run.mode": "simulation", "run.name": f"streams_K_{K:.4g}", "run.regime": "steady", "model.K": K}
    run = hmp.run(hmp.config.load(PROJECT, set=keys))
    signed = network_criterion(run)["J_signed"]  # above zero, the streams climb too far: raise K
    return Score(cost=abs(signed), signed=signed)


# %% How far the simulated discharge is from the measured one, for one Sy and the K found


def discharge(values: dict[str, float]) -> float:
    Sy = values["Sy"]
    keys = {"run.mode": "simulation", "run.name": f"discharge_Sy_{Sy:.4g}", "model.K": found["K"], "model.Sy": Sy}
    run = hmp.run(hmp.config.load(PROJECT, set=keys))
    return 1 - run.score("discharge", "nse_log", period=("2000-02-01", "2001-12-31"))


# %% The phases, one after the other

PHASES = [
    (streams, {"K": Parameter(1e-6, 1e-3, scale="log")}, "bisection", {}),
    (discharge, {"Sy": Parameter(0.01, 0.15)}, "grid", {"max_trials": 7}),
]

found: dict[str, float] = {}
for cost, parameters, method, options in PHASES:
    result = search(cost, parameters, method, **options)
    if not result.settled:
        raise SystemExit(f"{method} did not end by its own rule: {result.answer.says}")
    found |= result.values
    print(f"{cost.__name__}: {result.values}, cost {result.best.cost:.4g}")
