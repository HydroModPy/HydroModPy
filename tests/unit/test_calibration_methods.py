"""The methods of `METHODS`: bounds, seeds, parallel, failing costs, and the two proofs.

Every method runs by name on a bowl of its dimension with a small budget. The two proofs are
the chain on a Gaussian of known mean and width, and the simplex against the points of
`scipy.optimize.minimize(method="Nelder-Mead")` taken one by one.
"""

from __future__ import annotations

import math
import re

import numpy as np
import pytest

from hydromodpy.calibration.method import Score
from hydromodpy.calibration.methods import METHODS
from hydromodpy.calibration.parameters import Parameter, Space
from hydromodpy.calibration.search import Result, search

TWO_D = {"K": Parameter(1e-7, 1e-3, scale="log"), "Sy": Parameter(0.01, 0.3)}
ONE_D = {"K": Parameter(1e-7, 1e-3, scale="log")}
BUDGET_2D = 24
BUDGET_1D = 12
OPTIONS = {  # per-method options, so a small budget still gives the method something to do
    "lhs_zoom": {"levels": [8, 4]},
    "gp_mapping": {"n_init": 6},
    "da_mh_gp": {"n_init": 6, "chain_length": 30, "noise": 1.0},
}


def space_of(name: str) -> Space:
    return Space(ONE_D if METHODS[name].one_parameter else TWO_D)


def bowl(space: Space, fail_every: int = 0):
    """A bowl on the scale of the search, centered mid-bounds, signed in one dimension."""
    center = 0.5 * (space.low + space.high)
    calls = 0

    def cost(values: dict[str, float]) -> Score:
        nonlocal calls
        calls += 1
        if fail_every and calls % fail_every == 0:
            raise RuntimeError("the model failed")
        point = space.point(values)
        value = float(np.sum((point - center) ** 2))
        signed = float(point[0] - center[0]) if space.size == 1 else None
        return Score(cost=value, signed=signed, log_likelihood=-value)

    return cost


def run(name: str, seed: int = 0, parallel: int = 1, fail_every: int = 0) -> Result:
    space = space_of(name)
    budget = BUDGET_1D if METHODS[name].one_parameter else BUDGET_2D
    return search(
        bowl(space, fail_every),
        space,
        method=name,
        max_trials=budget,
        seed=seed,
        parallel=parallel,
        **OPTIONS.get(name, {}),
    )


def points_of(result: Result) -> list[np.ndarray]:
    return [trial.point for trial in result.trials]


def same_points(first: list[np.ndarray], second: list[np.ndarray]) -> bool:
    return len(first) == len(second) and all(
        np.array_equal(a, b) for a, b in zip(first, second, strict=True)
    )


@pytest.mark.parametrize("name", sorted(METHODS))
def test_points_inside_the_bounds_and_never_more_than_the_budget(name: str) -> None:
    result = run(name)
    assert result.trials
    assert all(result.space.holds(trial.point) for trial in result.trials)
    assert len(result.trials) <= result.max_trials
    assert result.best is not None


@pytest.mark.parametrize("name", sorted(METHODS))
def test_same_seed_same_points(name: str) -> None:
    assert same_points(points_of(run(name, seed=42)), points_of(run(name, seed=42)))


@pytest.mark.parametrize("name", [n for n in sorted(METHODS) if not METHODS[n].streams])
def test_parallel_gives_the_same_points_when_the_method_does_not_stream(name: str) -> None:
    assert same_points(points_of(run(name, parallel=1)), points_of(run(name, parallel=4)))


@pytest.mark.parametrize("name", sorted(METHODS))
def test_a_cost_that_fails_one_time_in_four_does_not_stop_the_search(name: str) -> None:
    result = run(name, fail_every=4)
    assert result.status != "failures"
    assert any(trial.failed for trial in result.trials)
    assert result.best is not None


def test_da_mh_gp_finds_a_gaussian_of_known_mean_and_width() -> None:
    space = Space({"x": Parameter(-5.0, 5.0)})
    mean, width = 1.0, 0.5

    def cost(values: dict[str, float]) -> Score:
        x = values["x"]
        return Score(cost=abs(x - mean), log_likelihood=-0.5 * ((x - mean) / width) ** 2)

    result = search(
        cost,
        space,
        method="da_mh_gp",
        max_trials=500,
        seed=3,
        n_init=10,
        chain_length=400,
        burn_in=50,
        step=0.3,
    )
    sample = result.sample()["x"]
    effective = float(
        re.search(r"effective size of the worst parameter (\d+)", result.answer.says).group(1)
    )
    assert abs(float(sample.mean()) - mean) < 6 * width / math.sqrt(effective)
    assert abs(float(sample.std()) - width) < 6 * width / math.sqrt(2 * effective)


def test_simplex_takes_the_points_of_scipy_nelder_mead_one_by_one() -> None:
    from scipy.optimize import minimize

    space = Space({"a": Parameter(0.0, 1.0), "b": Parameter(0.0, 1.0)})
    target = np.array([0.3, 0.7])

    def cost_of_point(point: np.ndarray) -> float:
        return float(np.sum((np.asarray(point) - target) ** 2))

    # The same initial simplex the method builds: the start, then one step per parameter.
    start = space.start()
    corners = np.vstack([start, start + np.diag(0.1 * space.width)])
    outside = corners > space.high
    corners = space.clip(np.where(outside, 2 * start - corners, corners))
    scipy_points: list[np.ndarray] = []

    def record(point: np.ndarray) -> float:
        scipy_points.append(np.asarray(point, dtype=float).copy())
        return cost_of_point(point)

    minimize(
        record,
        start,
        method="Nelder-Mead",
        options={"adaptive": True, "initial_simplex": corners, "xatol": 1e-4, "fatol": 1e-4},
    )
    result = search(
        lambda values: cost_of_point(space.point(values)),
        space,
        method="scipy_nelder_mead",
        max_trials=300,
        seed=0,
        parallel=1,
    )
    assert len(result.trials) == len(scipy_points)
    for trial, expected in zip(result.trials, scipy_points, strict=True):
        assert np.allclose(trial.point, expected, atol=1e-10)
